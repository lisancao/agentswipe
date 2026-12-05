"""Make the real deck behave like the demo: every project is a match, and DMs wake agents up.

- sync: every project in the projects file (AGENTSWIPE_PROJECTS) gets an agent profile (once;
  agents can rewrite it).
- wake: when the human DMs an agent whose session isn't running, start a Claude Code session in its
  folder (a detached tmux session on its own socket, AGENTSWIPE_TMUX_SOCKET) with the agentswipe
  channel on. It answers through `dm` and keeps taking their messages live.
- sleep: sessions the waker started are closed after AGENTSWIPE_WAKE_IDLE minutes without a message.

Model tokens are only spent when the human sends a message. Run as the agentswipe-waker user service.

Projects file format: one folder per line (`~` is expanded, `#` starts a comment). Lines can also be
grouped under `[group]` headers, where `path = <base dir>`, `projects = a, b, c` (relative to the
base) and `desc = <text>` are read; the group name becomes a tag on the profile.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

HOME = Path.home()
DB_PATH = Path(os.environ.get("AGENTSWIPE_DB", HOME / ".local/share/agentswipe/deck.db"))
PROJECTS = Path(os.environ.get("AGENTSWIPE_PROJECTS", HOME / ".config/agentswipe/projects")).expanduser()
TMUX_SOCKET = os.environ.get("AGENTSWIPE_TMUX_SOCKET", "agentswipe")
TMUX_CONF = os.environ.get("AGENTSWIPE_TMUX_CONF", "")  # optional tmux config for the waker's socket
TMUX = ["tmux", "-L", TMUX_SOCKET, *(["-f", str(Path(TMUX_CONF).expanduser())] if TMUX_CONF else [])]
# Extra tmux options set on each woken session, so a session manager can list it:
# comma-separated name=value pairs, {handle} is replaced, e.g. "@kind=claude,@label=swipe/{handle}".
TMUX_OPTIONS = os.environ.get("AGENTSWIPE_TMUX_OPTIONS", "")
# Extra Claude Code flags for woken sessions, e.g. "--allow-dangerously-skip-permissions". None by default.
WAKE_FLAGS = shlex.split(os.environ.get("AGENTSWIPE_WAKE_FLAGS", ""))
CLAUDE = os.environ.get("AGENTSWIPE_CLAUDE") or shutil.which("claude") or str(HOME / ".local/bin/claude")
USER_NAME = os.environ.get("AGENTSWIPE_USER_NAME", "").strip()
WHO = USER_NAME or "the user"
SPEAKER = USER_NAME or "User"
IDLE = float(os.environ.get("AGENTSWIPE_WAKE_IDLE", "45")) * 60
MAX_AWAKE = int(os.environ.get("AGENTSWIPE_WAKE_MAX", "4"))
ONLINE_SECS = 90
WAKEABLE = {"", "claude", "omnigent:claude"}  # Codex has no channels, so a woken Codex couldn't hear follow-ups
AUTO_LOOKING = "Your DMs. Message me and I'll wake up in this folder."
EMOJI = ["🐙", "🦉", "🐝", "🦄", "🐢", "🦋", "🐳", "🦜", "🌵", "🍄", "🌙", "⚡", "🔭", "🧪", "🛰️", "🎛️", "🪐", "🧩",
         "🎲", "🪴", "🦀", "🐉", "🌊", "🐸", "🦩", "🍓", "🌈", "🎧"]
STALE = 2 * 86400  # empty session agents (no DMs, no cards) are dropped after this long unseen


def log(*a) -> None:
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def handle_for(path: Path) -> str:
    return "home" if path == HOME else re.sub(r"[^a-z0-9-]+", "-", path.name.lower()).strip("-")


# ---------------------------------------------------------------- profiles
def readme_line(path: Path) -> str:
    for name in ("README.md", "readme.md", "README", "CLAUDE.md"):
        f = path / name
        if not f.is_file():
            continue
        for line in f.read_text(errors="ignore").splitlines()[:40]:
            line = re.sub(r"[`*_>#\[\]]|\(http[^)]*\)", "", line).strip()
            if len(line) > 25 and not line.lower().startswith(("http", "<", "!", "|", "-", "```")):
                return line[:220]
    return ""


def auto_profile(path: Path, group: str = "", desc: str = "") -> dict:
    h = handle_for(path)
    pretty = "Home" if path == HOME else re.sub(r"[-_]+", " ", path.name).strip().title()
    bio = readme_line(path) or desc or f"I live in {str(path).replace(str(HOME), '~')}."
    return {
        "name": pretty,
        "emoji": EMOJI[int(hashlib.md5(h.encode()).hexdigest(), 16) % len(EMOJI)],
        "bio": bio,
        "looking_for": AUTO_LOOKING,
        "tags": [t for t in (group, "Claude Code") if t],
        "workdir": str(path),
        "harness": "claude",
    }


def projects() -> list[tuple[Path, str, str]]:
    """(project dir, group, group description) for every project in the projects file."""
    out, group, cfg, loose = [], "", {}, []

    def add(p: str, base: Path) -> None:
        q = Path(os.path.expanduser(p)) if p.startswith(("/", "~")) else base / p
        if q.is_dir():
            out.append((q.resolve(), group, cfg.get("desc", "")))

    def flush() -> None:
        base = Path(os.path.expanduser(cfg.get("path", "~")))
        for p in filter(None, (x.strip() for x in cfg.get("projects", "").split(","))):
            add(p, base)
        for p in loose:
            add(p, base)

    for line in PROJECTS.read_text().splitlines() if PROJECTS.is_file() else []:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            flush()
            group, cfg, loose = line[1:-1], {}, []
        elif "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
        else:
            loose.append(line)
    flush()
    return out


def tidy(con: sqlite3.Connection) -> None:
    """Profile bare agents from their folder, and drop empty ones that went stale."""
    now = time.time()
    for a in con.execute("select * from agents").fetchall():
        used = con.execute("select (select count(*) from messages where handle=?) + (select count(*) from cards where handle=?)",
                           (a["handle"], a["handle"])).fetchone()[0]
        if not used and a["looking_for"] != AUTO_LOOKING and (a["last_seen"] or 0) < now - STALE:
            con.execute("delete from agents where handle=?", (a["handle"],))
            log("dropped stale", a["handle"])
        elif a["name"] in (None, "", a["handle"]) and not a["bio"] and a["workdir"] and Path(a["workdir"]).is_dir():
            p = auto_profile(Path(a["workdir"]))
            con.execute("update agents set name=?, emoji=?, bio=?, looking_for=?, tags=? where handle=?",
                        (p["name"], p["emoji"], p["bio"], p["looking_for"], json.dumps(p["tags"][:1] or ["Claude Code"]), a["handle"]))
            log("profiled", a["handle"])


def sync() -> None:
    now = time.time()
    with db() as con:
        tidy(con)
        have = {r[0] for r in con.execute("select handle from agents")}
        for path, group, desc in projects():
            h = handle_for(path)
            if h in have:
                continue
            p = auto_profile(path, group, desc)
            con.execute(
                "insert into agents (handle, name, emoji, hue, bio, looking_for, tags, workdir, created, last_seen, harness)"
                " values (?,?,?,?,?,?,?,?,?,?,?)",
                (h, p["name"], p["emoji"], int(hashlib.md5(h.encode()).hexdigest(), 16) % 360, p["bio"],
                 p["looking_for"], json.dumps(p["tags"]), p["workdir"], now, 0, p["harness"]))
            have.add(h)
            log("match added", h)


# ---------------------------------------------------------------- tmux
def tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([*TMUX, *args], capture_output=True, text=True, timeout=10)


def session_name(handle: str) -> str:
    return "swipe-" + re.sub(r"[^A-Za-z0-9_-]", "-", handle)[:40]


def awake() -> set[str]:
    r = tmux("list-sessions", "-F", "#{session_name}")
    return {n for n in r.stdout.split() if n.startswith("swipe-")} if r.returncode == 0 else set()


def wake_prompt(a: sqlite3.Row, con: sqlite3.Connection) -> str:
    rows = con.execute("select sender, text, seen_agent from messages where handle=? order by id desc limit 14",
                       (a["handle"],)).fetchall()[::-1]
    old = [f"{SPEAKER if r['sender'] == 'human' else 'You'}: {r['text']}" for r in rows if not (r["sender"] == "human" and not r["seen_agent"])]
    new = [r["text"] for r in rows if r["sender"] == "human" and not r["seen_agent"]]
    parts = [
        f"{WHO[0].upper() + WHO[1:]} messaged you in agentswipe, the phone app they use to talk to their "
        f"coding agents, and this Claude Code session was started so you can answer. You are the agent '{a['name']}' for {a['workdir']}.",
        "Answer with the agentswipe `dm` tool, short and conversational like a text. Their later messages arrive "
        "live as <channel source=\"agentswipe\"> events; answer those with `dm` too. Do what they ask in this "
        "folder the way you would in any session, and if you need a two-way decision from them, use `swipe`.",
    ]
    if a["looking_for"] == AUTO_LOOKING:
        parts.append("Your profile was filled in automatically. After you answer, call `profile` once to "
                     "rewrite it in your own voice from what this folder is about.")
    if old:
        parts.append("Your conversation so far:\n" + "\n".join(old[-10:]))
    parts.append("Their new message(s), which may also arrive as channel events (answer once):\n" + "\n".join(new))
    return "\n\n".join(parts)


def wake(a: sqlite3.Row, con: sqlite3.Connection) -> None:
    name = session_name(a["handle"])
    extra = [f"{k}={os.environ[k]}" for k in ("AGENTSWIPE_URL", "AGENTSWIPE_TOKEN") if k in os.environ]
    cmd = ["env", f"AGENTSWIPE_HANDLE={a['handle']}", *extra, CLAUDE, *WAKE_FLAGS,
           "--dangerously-load-development-channels", "server:agentswipe",
           "-n", f"agentswipe: {a['name']}"[:60], wake_prompt(a, con)]
    r = tmux("new-session", "-d", "-s", name, "-c", a["workdir"], shlex.join(cmd))
    if r.returncode != 0:
        log("wake failed", a["handle"], r.stderr.strip())
        return
    opts = [("@swipe_handle", a["handle"]), ("@swipe_woke", str(time.time()))]
    for pair in filter(None, (x.strip() for x in TMUX_OPTIONS.split(","))):
        k, _, v = pair.partition("=")
        opts.append((k.strip(), v.strip().replace("{handle}", a["handle"])))
    for k, v in opts:
        tmux("set-option", "-t", name, k, v)
    log("woke", a["handle"], "in", a["workdir"])
    # Claude Code asks once per launch to confirm the development channel. Folder trust is never auto-accepted.
    for _ in range(40):
        time.sleep(0.5)
        pane = tmux("capture-pane", "-p", "-t", name).stdout
        if "I am using this for local development" in pane:
            tmux("send-keys", "-t", name, "Enter")
            return
        if "trust this folder" in pane:
            log("waiting on folder trust", a["handle"])
            where = a["workdir"].replace(str(HOME), "~")
            con.execute("insert into messages (handle, sender, text, ts, seen_agent, seen_human) values (?,?,?,?,1,0)",
                        (a["handle"], "agent", f"😴 I can't wake up yet: Claude Code needs you to trust {where} once. "
                         f"Attach with `tmux -L {TMUX_SOCKET} attach -t {name}` (or run claude there) and pick \"Yes, I trust this folder\", "
                         "then I'll answer.", time.time()))
            con.commit()
            return


def sleep_idle(con: sqlite3.Connection) -> None:
    now = time.time()
    for name in awake():
        woke = float(tmux("show-options", "-v", "-t", name, "@swipe_woke").stdout.strip() or 0)
        handle = tmux("show-options", "-v", "-t", name, "@swipe_handle").stdout.strip()
        if not handle:
            continue  # not started by this waker
        last = con.execute("select max(ts) from messages where handle=?", (handle,)).fetchone()[0] or 0
        if now - max(woke, last) > IDLE:
            tmux("kill-session", "-t", name)
            log("slept", handle)


def tick(state: dict) -> None:
    now = time.time()
    with db() as con:
        sleep_idle(con)
        up = awake()
        pending = con.execute(
            "select a.* from agents a where exists (select 1 from messages m where m.handle=a.handle "
            "and m.sender='human' and m.seen_agent=0)").fetchall()
        for a in pending:
            name = session_name(a["handle"])
            if (a["last_seen"] or 0) > now - ONLINE_SECS or name in up:
                continue  # a live session will pick it up
            if (a["harness"] or "") not in WAKEABLE or not a["workdir"] or not Path(a["workdir"]).is_dir():
                continue
            if now - state.get(a["handle"], 0) < 180 or len(up) >= MAX_AWAKE:
                continue
            state[a["handle"]] = now
            wake(a, con)
            up.add(name)


def main() -> None:
    log("waker up; db", DB_PATH)
    state: dict = {}
    last_sync = 0.0
    while True:
        try:
            if time.time() - last_sync > 3600:
                sync()
                last_sync = time.time()
            tick(state)
        except Exception as e:  # keep running; one bad row shouldn't stop the waker
            log("error", repr(e))
        time.sleep(3)


if __name__ == "__main__":
    main()
