"""agentswipe deck server.

Agents POST cards; the phone UI shows them as a deck and posts answers back.
An answer is held for an undo window (GRACE seconds) before it is committed
and handed to the waiting agent.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path

import httpx
import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

GRACE = float(os.environ.get("AGENTSWIPE_GRACE", "6"))
DB_PATH = Path(os.environ.get("AGENTSWIPE_DB", Path.home() / ".local/share/agentswipe/deck.db"))
STATIC = Path(__file__).parent / "static"
NTFY_SERVER = os.environ.get("AGENTSWIPE_NTFY_SERVER", "https://ntfy.sh")
NTFY_TOPIC = os.environ.get("AGENTSWIPE_NTFY_TOPIC", "")
NTFY_DETAILS = os.environ.get("AGENTSWIPE_NTFY_DETAILS", "0") == "1"  # send card titles to the ntfy server
DECK_URL = os.environ.get("AGENTSWIPE_DECK_URL", "")
DEMO = os.environ.get("AGENTSWIPE_DEMO", "0") == "1"  # labels the UI so the demo can't be mistaken for the real deck
TOKEN = os.environ.get("AGENTSWIPE_TOKEN", "")  # required on every /api call when set
ONLINE_SECS = 90
TEMPLATES = {"choice", "compare", "approve", "code", "images"}


class Side(BaseModel):
    label: str
    detail: str = ""
    bullets: list[str] = []
    code: str = ""
    image: str = ""  # URL or data: URI


class CardIn(BaseModel):
    template: str = "choice"
    title: str
    context: str = ""
    agent: str = "Claude"
    session: str = ""
    handle: str = ""  # which agent profile asked; links the card into that DM thread
    left: Side
    right: Side
    confirm: str = "none"  # none | left | right | both
    consequence: str = ""  # shown in the confirm pop-up


class ProfileIn(BaseModel):
    name: str | None = None
    emoji: str | None = None
    bio: str | None = None
    looking_for: str | None = None
    tags: list[str] | None = None
    workdir: str | None = None
    harness: str | None = None


class MessageIn(BaseModel):
    sender: str = Field(pattern="^(human|agent)$")
    text: str = Field(min_length=1, max_length=8000)


class ReactIn(BaseModel):
    emoji: str = Field(max_length=16)


class AnswerIn(BaseModel):
    choice: str = Field(pattern="^(left|right|up|down)$")
    note: str = ""


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute(
        """create table if not exists cards (
            id text primary key, body text not null, created real not null,
            sort real not null, choice text, note text, answered real,
            cancelled integer default 0, handle text default '')"""
    )
    con.execute(
        """create table if not exists agents (
            handle text primary key, name text, emoji text, hue integer, bio text,
            looking_for text, tags text default '[]', workdir text,
            created real, last_seen real, harness text default '')"""
    )
    acols = {r[1] for r in con.execute("pragma table_info(agents)")}
    if "harness" not in acols:
        con.execute("alter table agents add column harness text default ''")
    con.execute(
        """create table if not exists messages (
            id integer primary key autoincrement, handle text not null, sender text not null,
            text text not null, ts real not null, seen_agent integer default 0,
            seen_human integer default 0, reaction text default '')"""
    )
    mcols = {r[1] for r in con.execute("pragma table_info(messages)")}
    if "reaction" not in mcols:
        con.execute("alter table messages add column reaction text default ''")
    cols = {r[1] for r in con.execute("pragma table_info(cards)")}
    if "handle" not in cols:
        con.execute("alter table cards add column handle text default ''")
    return con


def hue_of(s: str) -> int:
    h = 0
    for c in s:
        h = (h * 31 + ord(c)) % 360
    return h


def ensure_agent(con: sqlite3.Connection, handle: str) -> None:
    now = time.time()
    con.execute(
        """insert into agents (handle, name, emoji, hue, bio, looking_for, created, last_seen)
           values (?,?,?,?,?,?,?,?) on conflict(handle) do nothing""",
        (handle, handle, "✦", hue_of(handle), "", "", now, now),
    )


def agent_out(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["tags"] = json.loads(d.get("tags") or "[]")
    d["online"] = bool(d["last_seen"] and time.time() - d["last_seen"] < ONLINE_SECS)
    return d


def row_out(r: sqlite3.Row) -> dict:
    now = time.time()
    status = "pending"
    if r["cancelled"]:
        status = "cancelled"
    elif r["answered"] is not None:
        status = "committed" if now - r["answered"] >= GRACE else "undoable"
    return {
        "id": r["id"], **json.loads(r["body"]), "created": r["created"],
        "status": status, "choice": r["choice"], "note": r["note"],
        "undo_left": max(0.0, GRACE - (now - r["answered"])) if status == "undoable" else 0,
    }


app = FastAPI(title="agentswipe")


@app.middleware("http")
async def require_token(request: Request, call_next):
    if TOKEN and request.url.path.startswith("/api/"):
        given = request.headers.get("x-agentswipe-token") or request.query_params.get("k")
        if given != TOKEN:
            return JSONResponse({"detail": "bad or missing token"}, status_code=401)
    return await call_next(request)


def push(title: str, detail: str, generic: str, high: bool = False) -> None:
    """Phone notification through ntfy. Without NTFY_DETAILS only the generic line leaves the machine."""
    if not NTFY_TOPIC:
        return
    msg = detail if NTFY_DETAILS else generic
    headers = {"Title": title, "Tags": "sparkles", "Priority": "high" if high else "default"}
    if DECK_URL:
        headers["Click"] = DECK_URL
    try:
        httpx.post(f"{NTFY_SERVER}/{NTFY_TOPIC}", content=msg.encode(), headers=headers, timeout=10)
    except httpx.HTTPError:
        pass


@app.post("/api/cards")
def create_card(card: CardIn, bg: BackgroundTasks) -> dict:
    if card.template not in TEMPLATES:
        raise HTTPException(400, f"template must be one of {sorted(TEMPLATES)}")
    if card.confirm not in {"none", "left", "right", "both"}:
        raise HTTPException(400, "confirm must be none|left|right|both")
    cid = uuid.uuid4().hex[:12]
    now = time.time()
    with db() as con:
        if card.handle:
            ensure_agent(con, card.handle)
        con.execute("insert into cards (id, body, created, sort, handle) values (?,?,?,?,?)",
                    (cid, card.model_dump_json(), now, now, card.handle))
    bg.add_task(push, f"{card.agent} has a question", card.title, "Swipe to answer", card.confirm != "none")
    return {"id": cid}


@app.get("/api/deck")
def deck() -> dict:
    """Pending cards in deck order, plus answers still inside the undo window."""
    with db() as con:
        rows = con.execute(
            "select * from cards where cancelled=0 and (answered is null or answered > ?) order by sort",
            (time.time() - GRACE,),
        ).fetchall()
    cards = [row_out(r) for r in rows]
    return {"grace": GRACE, "demo": DEMO, "pending": [c for c in cards if c["status"] == "pending"],
            "undoable": [c for c in cards if c["status"] == "undoable"]}


@app.get("/api/cards/{cid}")
def get_card(cid: str) -> dict:
    with db() as con:
        r = con.execute("select * from cards where id=?", (cid,)).fetchone()
    if not r:
        raise HTTPException(404)
    return row_out(r)


@app.post("/api/cards/{cid}/answer")
def answer(cid: str, a: AnswerIn) -> dict:
    with db() as con:
        r = con.execute("select * from cards where id=?", (cid,)).fetchone()
        if not r or r["cancelled"]:
            raise HTTPException(404)
        if r["answered"] is not None:
            raise HTTPException(409, "already answered")
        if a.choice == "down":  # later: send to the back of the deck
            con.execute("update cards set sort=? where id=?", (time.time(), cid))
            return {"status": "deferred"}
        if a.choice == "up" and not a.note.strip():
            raise HTTPException(400, "'neither' needs a note for the agent")
        con.execute("update cards set choice=?, note=?, answered=? where id=?",
                    (a.choice, a.note, time.time(), cid))
    return {"status": "undoable", "grace": GRACE}


@app.post("/api/cards/{cid}/undo")
def undo(cid: str) -> dict:
    with db() as con:
        r = con.execute("select * from cards where id=?", (cid,)).fetchone()
        if not r or r["answered"] is None:
            raise HTTPException(404)
        if time.time() - r["answered"] >= GRACE:
            raise HTTPException(409, "too late: the agent already has this answer")
        con.execute("update cards set choice=null, note=null, answered=null where id=?", (cid,))
    return {"status": "pending"}


@app.post("/api/cards/{cid}/cancel")
def cancel(cid: str) -> dict:
    with db() as con:
        con.execute("update cards set cancelled=1 where id=? and answered is null", (cid,))
    return {"status": "cancelled"}


@app.get("/api/cards/{cid}/wait")
async def wait(cid: str, timeout: float = 25) -> dict:
    """Long-poll until the answer is committed (past the undo window) or timeout."""
    deadline = time.time() + min(timeout, 120)
    while True:
        c = get_card(cid)
        if c["status"] in {"committed", "cancelled"} or time.time() >= deadline:
            return c
        await asyncio.sleep(0.5)


# ---------- agent profiles and DMs ----------

@app.get("/api/agents")
def list_agents() -> dict:
    with db() as con:
        agents = [agent_out(r) for r in con.execute("select * from agents order by last_seen desc")]
        for a in agents:
            last = con.execute("select sender, text, ts from messages where handle=? order by id desc limit 1",
                               (a["handle"],)).fetchone()
            a["last"] = dict(last) if last else None
            a["unread"] = con.execute("select count(*) from messages where handle=? and sender='agent' and seen_human=0",
                                      (a["handle"],)).fetchone()[0]
            a["pending_cards"] = con.execute("select count(*) from cards where handle=? and answered is null and cancelled=0",
                                             (a["handle"],)).fetchone()[0]
    return {"agents": agents}


@app.get("/api/agents/{handle}")
def get_agent(handle: str) -> dict:
    with db() as con:
        r = con.execute("select * from agents where handle=?", (handle,)).fetchone()
    if not r:
        raise HTTPException(404)
    return agent_out(r)


@app.put("/api/agents/{handle}")
def put_agent(handle: str, p: ProfileIn) -> dict:
    with db() as con:
        ensure_agent(con, handle)
        for k, v in p.model_dump(exclude_none=True).items():
            con.execute(f"update agents set {k}=? where handle=?", (json.dumps(v) if k == "tags" else v, handle))
        con.execute("update agents set last_seen=? where handle=?", (time.time(), handle))
    return get_agent(handle)


@app.post("/api/agents/{handle}/heartbeat")
def heartbeat(handle: str) -> dict:
    with db() as con:
        ensure_agent(con, handle)
        con.execute("update agents set last_seen=? where handle=?", (time.time(), handle))
    return {"ok": True}


@app.get("/api/agents/{handle}/thread")
def thread(handle: str) -> dict:
    """Messages plus this agent's cards, merged in time order."""
    with db() as con:
        msgs = [dict(r) | {"kind": "msg"} for r in con.execute(
            "select * from messages where handle=? order by id", (handle,))]
        cards = [row_out(r) | {"kind": "card", "ts": r["created"]} for r in con.execute(
            "select * from cards where handle=? and cancelled=0", (handle,))]
    items = sorted(msgs + cards, key=lambda x: x["ts"])
    return {"agent": get_agent(handle), "items": items}


@app.post("/api/agents/{handle}/messages")
def send_message(handle: str, m: MessageIn, bg: BackgroundTasks) -> dict:
    now = time.time()
    with db() as con:
        ensure_agent(con, handle)
        if m.sender == "agent":
            # a reply doubles as a read receipt for everything the human sent before it
            con.execute("update messages set seen_agent=1 where handle=? and sender='human'", (handle,))
            con.execute("update agents set last_seen=? where handle=?", (now, handle))
        cur = con.execute("insert into messages (handle, sender, text, ts, seen_agent, seen_human) values (?,?,?,?,?,?)",
                          (handle, m.sender, m.text, now, int(m.sender == "agent"), int(m.sender == "human")))
        name = con.execute("select name from agents where handle=?", (handle,)).fetchone()[0]
    if m.sender == "agent":
        bg.add_task(push, f"{name} sent you a message", m.text[:200], "New message")
    return {"id": cur.lastrowid}


@app.get("/api/agents/{handle}/inbox")
async def inbox(handle: str, wait: float = 0, after: int = 0, mark: bool = True) -> dict:
    """Human messages the agent hasn't read. mark=false peeks (used by the channel pump, with after=)."""
    deadline = time.time() + min(wait, 120)
    while True:
        with db() as con:
            ensure_agent(con, handle)
            con.execute("update agents set last_seen=? where handle=?", (time.time(), handle))
            rows = [dict(r) for r in con.execute(
                "select id, text, ts from messages where handle=? and sender='human' and seen_agent=0 and id>? order by id",
                (handle, after))]
            if rows and mark:
                con.execute("update messages set seen_agent=1 where handle=? and sender='human' and id<=?",
                            (handle, rows[-1]["id"]))
        if rows or time.time() >= deadline:
            return {"messages": rows}
        await asyncio.sleep(0.7)


@app.post("/api/messages/{mid}/react")
def react(mid: int, r: ReactIn) -> dict:
    with db() as con:
        con.execute("update messages set reaction=? where id=?", (r.emoji, mid))
    return {"ok": True}


@app.post("/api/agents/{handle}/read")
def mark_read(handle: str) -> dict:
    with db() as con:
        con.execute("update messages set seen_human=1 where handle=? and sender='agent'", (handle,))
    return {"ok": True}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker() -> FileResponse:
    return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


def main() -> None:
    uvicorn.run(app, host=os.environ.get("AGENTSWIPE_HOST", "127.0.0.1"),
                port=int(os.environ.get("AGENTSWIPE_PORT", "8460")))


if __name__ == "__main__":
    main()
