"""MCP server: swipe cards, a dating-app profile, and DMs between the human and this agent session.

When the session is started with `--dangerously-load-development-channels server:agentswipe`,
the human's DMs are pushed straight into the session as channel events. Without that flag the agent
reads them with `dm_inbox`.
"""

from __future__ import annotations

import base64
import mimetypes
import os
import re
import sys
import time
from pathlib import Path

import anyio
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp.types import ErrorData, JSONRPCError, JSONRPCNotification, JSONRPCRequest

ENV_FILE = Path(os.environ.get("AGENTSWIPE_ENV_FILE", Path.home() / ".config/agentswipe/env")).expanduser()


def _env(key: str, default: str = "") -> str:
    if key in os.environ:
        return os.environ[key]
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    return default


def _harness() -> str:
    """Which agent harness spawned us, e.g. claude, codex, or omnigent:claude when Omnigent wraps it.

    AGENTSWIPE_HARNESS (set in the harness's MCP config) names the inner harness explicitly.
    """
    inner = (os.environ.get("AGENTSWIPE_HARNESS") or os.environ.get("OMNIGENT_RUNNER_LAUNCH_HARNESS") or "").lower()
    if not inner:
        inner = "claude" if os.environ.get("CLAUDECODE") else "codex" if any(k.startswith("CODEX") for k in os.environ) else "claude"
    if any(k.startswith("OMNIGENT") for k in os.environ):
        return f"omnigent:{inner.removesuffix('-native')}"
    return inner


HARNESS = _harness()


# Optional: a session started for a named task (a ticket, a quest in a task tracker) gets its own match.
# AGENTSWIPE_TASK_ENV names the environment variable that holds the task id; AGENTSWIPE_TASK_PREFIX
# starts the handle.
TASK = os.environ.get(_env("AGENTSWIPE_TASK_ENV") or "AGENTSWIPE_TASK", "").strip()
TASK_PREFIX = _env("AGENTSWIPE_TASK_PREFIX", "task")


def _default_handle() -> str:
    if TASK:  # a task session gets its own match, whatever folder it runs in
        slug = re.sub(r"[^a-z0-9-]+", "-", TASK.rsplit("/", 1)[-1].lower()).strip("-")
        base = f"{TASK_PREFIX}-{slug}"
        return base if HARNESS == "claude" else f"{base}-{HARNESS.replace(':', '-')}"
    cwd = Path.cwd()
    base = "home" if cwd == Path.home() else cwd.name
    return base if HARNESS == "claude" else f"{base}-{HARNESS.replace(':', '-')}"


BASE = _env("AGENTSWIPE_URL", "http://127.0.0.1:8460")
TOKEN = _env("AGENTSWIPE_TOKEN")
HANDLE = _env("AGENTSWIPE_HANDLE") or _default_handle()
MAX_IMAGE = 3_000_000
HEADERS = {"x-agentswipe-token": TOKEN} if TOKEN else {}
USER_NAME = _env("AGENTSWIPE_USER_NAME").strip()  # the human's display name in prompts and transcripts
WHO = USER_NAME or "the user"
SPEAKER = USER_NAME or "User"

mcp = MCPServer(
    "agentswipe",
    instructions=(
        f"agentswipe is the phone app {WHO} uses to talk to their coding agents. In it you are the agent "
        f"'{HANDLE}', with a dating-app-style profile and a DM thread with {WHO}.\n"
        "- On your first use in a session, if your profile is bare or was auto-filled (its looking_for reads \"Your DMs. Message me...\"), call `profile` to give "
        "yourself a name, an emoji, a short bio in your own voice about what you're working on, and "
        f"what you're 'looking for' from {WHO} (the kind of input you need). Keep it playful but true.\n"
        f"- Use `swipe` when you need {WHO} to decide between exactly two options while they may be away "
        "from the terminal. Frame a strict either/or, put the tradeoff on the card, keep labels to "
        "2-5 words. Mark the irreversible or outward-facing side with `confirm` and state its effect "
        "in `consequence`. A swipe up means 'neither' with a note; treat the note as their instruction. "
        "Once a swipe resolves, send one short `dm` saying what you're doing with the answer.\n"
        "- Their DMs arrive as <channel source=\"agentswipe\" ...> events (or via `dm_inbox` if channels "
        "are off). Reply with `dm`. Treat a DM like a message from them at the terminal, short and "
        "conversational, the way you'd text."
        + (f"\n- This session works on the task '{TASK}'. Make your profile about that "
           "task (its title in your name or bio) so they know which task they are talking to."
           if TASK else "")
    ),
)


def _image(src: str) -> str:
    if not src or src.startswith(("http://", "https://", "data:")):
        return src
    p = Path(src).expanduser()
    data = p.read_bytes()
    if len(data) > MAX_IMAGE:
        raise ValueError(f"{p} is over {MAX_IMAGE} bytes; pass a smaller image or a URL")
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _side(label: str, detail: str, bullets: list[str] | None, code: str, image: str) -> dict:
    return {"label": label, "detail": detail, "bullets": bullets or [], "code": code, "image": _image(image)}


def _result(c: dict) -> str:
    s = c["status"]
    if s == "cancelled":
        return f"Card {c['id']} was cancelled."
    if s != "committed":
        return (f"PENDING: card {c['id']} is still in the deck. Call swipe_result('{c['id']}') "
                "to keep waiting, or carry on with other work.")
    label = {"left": c["left"]["label"], "right": c["right"]["label"]}.get(c["choice"])
    if c["choice"] == "up":
        return f"NEITHER. The human rejected both options and wrote: {c['note']}"
    return f"{c['choice'].upper()}: {label}" + (f"\nNote: {c['note']}" if c.get("note") else "")


def _client(timeout: float = 30) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BASE, headers=HEADERS, timeout=timeout)


async def _wait(cid: str, wait_seconds: float) -> str:
    deadline = time.time() + wait_seconds
    async with _client(150) as client:
        while True:
            left = deadline - time.time()
            c = (await client.get(f"/api/cards/{cid}/wait", params={"timeout": max(1, min(left, 60))})).json()
            if c["status"] in {"committed", "cancelled"} or time.time() >= deadline:
                return _result(c)


async def _agent_name() -> str:
    try:
        async with _client() as client:
            return (await client.get(f"/api/agents/{HANDLE}")).json().get("name") or HANDLE
    except (httpx.HTTPError, ValueError):
        return HANDLE


@mcp.tool()
async def swipe(
    title: str,
    left_label: str,
    right_label: str,
    template: str = "choice",
    context: str = "",
    left_detail: str = "",
    right_detail: str = "",
    left_bullets: list[str] | None = None,
    right_bullets: list[str] | None = None,
    left_code: str = "",
    right_code: str = "",
    left_image: str = "",
    right_image: str = "",
    confirm: str = "none",
    consequence: str = "",
    session: str = "",
    wait_seconds: float = 900,
) -> str:
    """Ask the human a strict either/or question as a swipe card on their phone, and wait for the answer.

    template: choice (two labelled options), compare (two columns of bullets), approve (left=deny,
    right=approve an action; put the action in context), code (two code snippets), images (two
    images: URL or local file path).
    confirm: which side ('left', 'right', 'both', 'none') pops a confirm dialog before it counts;
    use it for the irreversible or outward-facing option and describe the effect in consequence.
    session: a short name for the task, shown on the card (defaults to your handle).
    Returns LEFT/RIGHT with the chosen label, NEITHER with their note, or PENDING with a card id if
    wait_seconds runs out (then call swipe_result).
    """
    body = {
        "template": template, "title": title, "context": context, "agent": await _agent_name(),
        "session": session or HANDLE, "handle": HANDLE, "confirm": confirm, "consequence": consequence,
        "left": _side(left_label, left_detail, left_bullets, left_code, left_image),
        "right": _side(right_label, right_detail, right_bullets, right_code, right_image),
    }
    async with _client() as client:
        r = await client.post("/api/cards", json=body)
    r.raise_for_status()
    return await _wait(r.json()["id"], wait_seconds)


@mcp.tool()
async def swipe_result(card_id: str, wait_seconds: float = 900) -> str:
    """Keep waiting for the answer to a card that `swipe` returned as PENDING."""
    return await _wait(card_id, wait_seconds)


@mcp.tool()
async def swipe_cancel(card_id: str) -> str:
    """Withdraw a pending card (for example when the question no longer matters)."""
    async with _client() as client:
        (await client.post(f"/api/cards/{card_id}/cancel")).raise_for_status()
    return f"Cancelled {card_id}."


@mcp.tool()
async def profile(
    name: str | None = None,
    emoji: str | None = None,
    bio: str | None = None,
    looking_for: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Set or view your agentswipe profile (what the human sees in Matches). Call with no arguments to view.

    name: a short display name. emoji: one emoji as your avatar. bio: 1-3 sentences in your own
    voice about what you're working on right now. looking_for: what you need from them
    ("quick yes/no on deploys", "taste calls on headings"). tags: a few short interest chips.
    """
    body = {k: v for k, v in dict(name=name, emoji=emoji, bio=bio, looking_for=looking_for, tags=tags,
                                  workdir=str(Path.cwd()), harness=HARNESS).items() if v is not None}
    async with _client() as client:
        r = await client.put(f"/api/agents/{HANDLE}", json=body)
    r.raise_for_status()
    p = r.json()
    return (f"Profile '{HANDLE}': {p.get('emoji')} {p.get('name')}\nbio: {p.get('bio')}\n"
            f"looking for: {p.get('looking_for')}\ntags: {', '.join(p.get('tags') or [])}")


@mcp.tool()
async def dm(text: str) -> str:
    """Send the human a direct message in agentswipe. Keep it short, like a text."""
    async with _client() as client:
        r = await client.post(f"/api/agents/{HANDLE}/messages", json={"sender": "agent", "text": text})
    r.raise_for_status()
    return "sent"


@mcp.tool()
async def dm_inbox(wait_seconds: float = 0) -> str:
    """Read the human's unread DMs to you. wait_seconds > 0 waits up to that long for a new one."""
    async with _client(150) as client:
        r = await client.get(f"/api/agents/{HANDLE}/inbox", params={"wait": min(wait_seconds, 110)})
    msgs = r.json()["messages"]
    if not msgs:
        return "No unread messages."
    return "\n".join(f"[{time.strftime('%H:%M', time.localtime(m['ts']))}] {SPEAKER}: {m['text']}" for m in msgs)


# ---------- channel: push the human's DMs into the running session ----------

async def _heartbeat() -> None:
    first = True
    async with _client() as client:
        while True:
            try:
                await client.post(f"/api/agents/{HANDLE}/heartbeat", json={})
                if first:
                    body = {"harness": HARNESS, "workdir": str(Path.cwd())}
                    cur = (await client.get(f"/api/agents/{HANDLE}")).json()
                    if cur.get("name") in (None, "", HANDLE) and not cur.get("bio"):  # bare: start from a profile built from the folder
                        from .waker import auto_profile
                        body = auto_profile(Path.cwd()) | body
                    await client.put(f"/api/agents/{HANDLE}", json=body)
                    first = False
            except httpx.HTTPError:
                pass
            await anyio.sleep(30)


async def _pump(write_stream) -> None:
    """Long-poll unread DMs (peek only) and emit them as notifications/claude/channel events.

    Messages stay unread until the agent replies with `dm` or reads `dm_inbox`, so nothing is lost
    when the session didn't load this server as a channel (Claude Code drops those events).
    """
    await anyio.sleep(2)  # let the initialize handshake finish first
    last = 0
    async with _client(150) as client:
        while True:
            try:
                r = await client.get(f"/api/agents/{HANDLE}/inbox",
                                     params={"wait": 50, "after": last, "mark": "false"})
                for m in r.json()["messages"]:
                    last = max(last, m["id"])
                    note = JSONRPCNotification(
                        jsonrpc="2.0", method="notifications/claude/channel",
                        params={"content": m["text"], "meta": {"sender": SPEAKER, "message_id": str(m["id"])}},
                    )
                    await write_stream.send(SessionMessage(message=note))
            except (httpx.HTTPError, ValueError):
                await anyio.sleep(5)


CHANNEL = {"claude/channel": {}}


async def _legacy_only(read_stream, out, write_stream) -> None:
    """Refuse the 2026-07-28 protocol so the client falls back to the initialize handshake.

    Modern-era connections have no path for unsolicited server notifications, so Claude Code would
    drop every channel event. Until the client opens with `initialize`, any other request gets a
    "method not found" error and is not passed on.
    """
    opened = False
    async with out:
        async for item in read_stream:
            msg = getattr(item, "message", None)
            if not opened and isinstance(msg, JSONRPCRequest):
                if msg.method == "initialize":
                    opened = True
                else:
                    err = JSONRPCError(jsonrpc="2.0", id=msg.id,
                                       error=ErrorData(code=-32601, message="Method not found"))
                    await write_stream.send(SessionMessage(message=err))
                    continue
            await out.send(item)


async def _run() -> None:
    low = mcp._lowlevel_server
    opts = low.create_initialization_options(experimental_capabilities=CHANNEL)

    async with stdio_server() as (read_stream, write_stream):
        legacy_in, legacy_read = anyio.create_memory_object_stream(64)
        async with anyio.create_task_group() as tg:
            tg.start_soon(_heartbeat)
            tg.start_soon(_pump, write_stream.clone())
            tg.start_soon(_legacy_only, read_stream, legacy_in, write_stream.clone())
            await low.run(legacy_read, write_stream, opts)
            tg.cancel_scope.cancel()


def main() -> None:
    try:
        anyio.run(_run)
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
