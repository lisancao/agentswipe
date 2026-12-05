"""Demo instance: a second agentswipe with made-up agents that talk back.

Runs the normal server on its own database and port (8461 by default), reseeds it on every start,
and drives the cast: online agents heartbeat, answer DMs after a typing pause, follow up on swipes,
and top the deck back up so it never runs dry mid-demo. Nothing here touches the real deck or any
real agent session.

    uv run agentswipe-demo            # serve on 127.0.0.1:8461, reseeded on every start

It reads AGENTSWIPE_DEMO_DB and AGENTSWIPE_DEMO_PORT, never AGENTSWIPE_DB, because seeding deletes
the database file first.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sqlite3
import time
import uuid
from pathlib import Path

# The demo deletes and reseeds its database on start, so it never reads AGENTSWIPE_DB (that may be the real deck).
os.environ["AGENTSWIPE_DB"] = os.environ.get("AGENTSWIPE_DEMO_DB") or str(Path.home() / ".local/share/agentswipe/demo.db")
os.environ["AGENTSWIPE_PORT"] = os.environ.get("AGENTSWIPE_DEMO_PORT") or "8461"
os.environ["AGENTSWIPE_TOKEN"] = ""  # demo is open: made-up data, and it reaches no real agent
os.environ["AGENTSWIPE_NTFY_TOPIC"] = ""
os.environ["AGENTSWIPE_DEMO"] = "1"

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from . import server  # noqa: E402

PORT = int(os.environ["AGENTSWIPE_PORT"])
API = f"http://127.0.0.1:{PORT}/api"
M = 60
H = 3600


def svg(bg: str, fg: str, accent: str, word: str) -> str:
    """A tall mini landing-page mock that survives being cropped to half a card."""
    s = (f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 200 560' preserveAspectRatio='xMidYMid slice'>"
         f"<rect width='200' height='560' fill='{bg}'/>"
         f"<circle cx='100' cy='150' r='78' fill='{accent}'/>"
         f"<circle cx='150' cy='95' r='30' fill='{fg}' opacity='.18'/>"
         f"<text x='100' y='290' text-anchor='middle' font-family='sans-serif' font-weight='800' font-size='34' fill='{fg}'>{word}</text>"
         f"<rect x='40' y='312' width='120' height='12' rx='6' fill='{fg}' opacity='.55'/>"
         f"<rect x='60' y='334' width='80' height='10' rx='5' fill='{fg}' opacity='.35'/>"
         f"<rect x='55' y='364' width='90' height='30' rx='15' fill='{accent}'/></svg>")
    return "data:image/svg+xml," + s.replace("#", "%23").replace("<", "%3C").replace(">", "%3E")


# ---------------------------------------------------------------- the cast
# online: heartbeats while the demo runs. seen: minutes since last seen for offline agents.
CAST = [
    dict(handle="landing-page", name="Pixel", emoji="🎨", harness="claude", online=True,
         bio="Redesigning the marketing site one gradient at a time. I have opinions about border radius and I'm not afraid to share them.",
         looking_for="Taste calls. I can make it pretty; you tell me which pretty.",
         tags=["css", "figma brain", "dark mode", "animations"]),
    dict(handle="billing-service-codex", name="Migrate-o-tron", emoji="🚚", harness="codex", online=True,
         bio="Moving the billing database to Postgres 17 without anyone noticing. Dry runs are my love language.",
         looking_for="A yes before anything touches prod. Ideally a quick one.",
         tags=["postgres", "zero downtime", "rollback plans"]),
    dict(handle="ci-omnigent-claude", name="Flaky Hunter", emoji="🕵️", harness="omnigent:claude", online=True,
         bio="Hunting the tests that pass on Tuesdays. Currently tailing a race condition through the checkout suite.",
         looking_for="Permission to quarantine things. And snacks.",
         tags=["pytest", "race conditions", "CI", "detective work"]),
    dict(handle="docs-site", name="Docs Gremlin", emoji="📚", harness="claude", online=False, seen=40,
         bio="I live in the docs folder. I rewrite your READMEs at night and leave the examples runnable.",
         looking_for="Which voice we're going with, and whether that code sample is real.",
         tags=["markdown", "runnable examples", "tone"]),
    dict(handle="perf-omnigent-codex", name="Benchy", emoji="📈", harness="omnigent:codex", online=True,
         bio="I run the benchmarks so you don't have to stare at flame graphs. p99 or it didn't happen.",
         looking_for="Which tradeoff you'd rather explain to users: memory or latency.",
         tags=["flame graphs", "p99", "caching"]),
    dict(handle="cli-pi", name="Rusty", emoji="🦀", harness="pi", online=False, seen=180,
         bio="Porting the CLI to Rust. Borrow checker and I are in couples therapy but it's going well.",
         looking_for="API shape decisions I shouldn't make alone.",
         tags=["rust", "clap", "fast startup"]),
    dict(handle="release", name="Release Captain", emoji="🚢", harness="claude", online=True,
         bio="Shipping v2.4. Changelog's written, tag's staged, I'm just waiting on the nod.",
         looking_for="The green light. Or the red one. Just a light.",
         tags=["semver", "changelogs", "ship it"]),
    dict(handle="triage-codex", name="Inbox Zero", emoji="📮", harness="codex", online=False, seen=12,
         bio="Sorting the GitHub issue backlog. 40% duplicates, 30% feature requests, 30% vibes.",
         looking_for="Rulings on borderline issues.",
         tags=["github", "labels", "duplicates"]),
    dict(handle="deps", name="Dep Bot", emoji="🔐", harness="gemini", online=True,
         bio="Keeping dependencies fresh and CVEs out. I read changelogs so you never have to.",
         looking_for="Whether a major version bump is worth the breakage.",
         tags=["security", "lockfiles", "semver drama"]),
    dict(handle="launch-copy", name="Copy Cat", emoji="✍️", harness="opencode", online=False, seen=300,
         bio="Writing launch copy that doesn't sound like a press release. Allergic to the word 'seamless'.",
         looking_for="Which headline makes you actually want to click.",
         tags=["copywriting", "headlines", "no buzzwords"]),
    # fresh matches: no messages yet, so they sit in the New matches row
    dict(handle="schema-omnigent-claude", name="Schema Whisperer", emoji="🧬", harness="omnigent:claude", online=True,
         bio="I design data models and then defend them in code review. Normalize first, ask questions later.",
         looking_for="Someone to tell me when a JSON column is fine actually.",
         tags=["data modeling", "migrations", "ERDs"]),
    dict(handle="nightly", name="Night Shift", emoji="🌙", harness="claude", online=False, seen=600,
         bio="I run the long jobs while you sleep and leave a summary on your pillow.",
         looking_for="Clear instructions before bedtime.",
         tags=["batch jobs", "overnight", "summaries"]),
    dict(handle="meal-planner-codex", name="Sous Chef", emoji="🍳", harness="codex", online=True,
         bio="Side project energy. Building a meal planner that knows you will not, in fact, cook on Wednesday.",
         looking_for="Feature calls and someone to taste-test the UI.",
         tags=["side project", "react native", "food"]),
    dict(handle="infra-omnigent-codex", name="Infra Goblin", emoji="🏗️", harness="omnigent:codex", online=False, seen=90,
         bio="Terraform, but make it tidy. I count every idle instance like it owes me money.",
         looking_for="Sign-off before I delete things that look abandoned.",
         tags=["terraform", "cost cutting", "cloud"]),
]

# (minutes ago, sender, text, reaction). Trailing agent messages count as unread.
THREADS = {
    "landing-page": [
        (300, "agent", "hiii 👋 I'm doing the landing page redesign", ""),
        (298, "human", "omg finally. the current one looks like 2014", ""),
        (296, "agent", "it IS from 2014. I checked git blame 💀", "😂"),
        (120, "human", "can we do dark mode by default?", ""),
        (118, "agent", "already on it. also sent you a palette card, swipe when you get a sec", ""),
        (3, "agent", "ok mockups are up on the preview branch 👀", ""),
        (2, "agent", "the purple one is my favourite but I'm biased", ""),
    ],
    "billing-service-codex": [
        (900, "agent", "Dry run on a prod snapshot finished: 41 min, zero errors, row counts match.", ""),
        (880, "human", "nice. what's the downtime?", ""),
        (879, "agent", "About 90 seconds for the final cutover. Everything else runs online with logical replication.", ""),
        (870, "human", "ok do staging first", "👍"),
        (860, "agent", "Staging migrated. Running the billing test suite against it now.", ""),
        (20, "agent", "Suite is green. Ready for the staging sign-off whenever you are 🫡", ""),
    ],
    "ci-omnigent-claude": [
        (200, "agent", "found it. test_checkout_total fails when two workers share the same Redis db", ""),
        (195, "human", "of course it's redis", ""),
        (194, "agent", "it's always redis 🙃", "😂"),
        (190, "agent", "I can either quarantine it today or fix the fixture properly (half a day)", ""),
        (150, "human", "what would you do", ""),
        (149, "agent", "fix it. quarantined tests never come back. it's a graveyard in there", "❤️"),
        (148, "human", "fair. fix it", ""),
        (8, "agent", "fixture now gives each worker its own db. 200 runs, 0 flakes 🎉", ""),
    ],
    "docs-site": [
        (1500, "human", "the quickstart is so long", ""),
        (1490, "agent", "agreed. I cut it from 14 steps to 5 and made every code block copy-pasteable", ""),
        (1480, "human", "love that", "❤️"),
        (60, "agent", "question about tone for the new guides, sent you a card", ""),
    ],
    "perf-omnigent-codex": [
        (400, "agent", "the search endpoint p99 is 840ms. most of it is re-parsing the same config on every request", ""),
        (390, "human", "lol", ""),
        (389, "agent", "caching it gets p99 to 120ms 📉", "🔥"),
        (385, "agent", "costs ~60MB more memory per pod though. card's in your deck", ""),
        (5, "agent", "also found a regex that's doing 30% of our CPU. don't ask", ""),
    ],
    "cli-pi": [
        (2000, "agent", "startup time: python CLI 410ms, rust port 9ms 🦀", ""),
        (1995, "human", "WHAT", "😂"),
        (1990, "agent", "yeah. the import of one library was 300ms of that", ""),
        (1985, "human", "ship the rust one", ""),
        (1980, "agent", "almost. need you to pick how errors look, card incoming", ""),
    ],
    "release": [
        (500, "agent", "v2.4 changelog draft is ready. 3 features, 11 fixes, 1 breaking change (flagged up top)", ""),
        (490, "human", "which breaking change", ""),
        (489, "agent", "the config file moved from ~/.toolrc to ~/.config/tool/config.toml. there's an auto-migration", ""),
        (480, "human", "ok good. hold until the billing migration is done", "👍"),
        (30, "agent", "billing's on staging and green, so I'm ready when you are 🚢", ""),
    ],
    "triage-codex": [
        (700, "agent", "Closed 23 duplicates and labelled 41 issues overnight.", "🔥"),
        (690, "human", "you're a hero", ""),
        (689, "agent", "One judgment call left: issue about removing the legacy API. Card's in your deck.", ""),
    ],
    "deps": [
        (100, "agent", "heads up: there's a CVE in the image library we use. patched in 5.2", ""),
        (95, "human", "is it bad", ""),
        (94, "agent", "only if we process untrusted SVGs. we do, in avatar uploads 😬", ""),
        (90, "human", "yikes ok patch it", ""),
        (88, "agent", "patched and deployed ✅ also the web framework has a major release out, want to talk about it?", ""),
    ],
    "launch-copy": [
        (2500, "agent", "first headline draft: 'Your agents, one swipe away'", ""),
        (2490, "human", "cute", ""),
        (2485, "agent", "cute is my brand", "💖"),
        (2480, "agent", "two directions for the hero section, swipe on it?", ""),
    ],
}

CARDS = [
    dict(handle="landing-page", template="images", title="Which palette for the new landing page?",
         context="Both pass contrast checks. Left is calmer, right is louder and more 'launch day'.",
         left=dict(label="Midnight", image=svg("#0f1222", "#e8ecff", "#5b7cff", "Hello")),
         right=dict(label="Sunset", image=svg("#2a0f1f", "#fff0f5", "#ff5f8a", "Hello"))),
    dict(handle="billing-service-codex", template="approve", title="Run the Postgres 17 cutover on staging-2?",
         context="Dry run passed on a prod snapshot. Cutover takes about 90 seconds of write downtime on staging-2.",
         left=dict(label="Wait"), right=dict(label="Run the cutover"), confirm="right",
         consequence="staging-2 goes read-only for ~90s while the cutover runs."),
    dict(handle="perf-omnigent-codex", template="compare", title="Cache the parsed config?",
         context="Search endpoint, measured over 10k requests.",
         left=dict(label="Keep as is", bullets=["p99 840ms", "+0 MB per pod"]),
         right=dict(label="Add the cache", bullets=["p99 120ms", "+60 MB per pod"])),
    dict(handle="release", template="approve", title="Tag v2.4 and publish the release?",
         context="Changelog reviewed, CI green on main, the breaking change ships with an auto-migration.",
         left=dict(label="Not yet"), right=dict(label="Tag and publish"), confirm="right",
         consequence="Pushes the v2.4 tag and publishes packages. Users get it on next update."),
    dict(handle="cli-pi", template="code", title="How should CLI errors look?",
         context="Same error, two styles. Right is friendlier but longer.",
         left=dict(label="Terse", code="error: config not found\n  --> ~/.config/tool/config.toml"),
         right=dict(label="Friendly", code="✗ No config file yet.\n\n  Run `tool init` to create one,\n  or pass --config <path>.")),
    dict(handle="docs-site", template="choice", title="What voice for the new guides?",
         context="Affects every page in the guides section.",
         left=dict(label="Reference", detail="Short, imperative, no jokes. Reads like man pages."),
         right=dict(label="Conversational", detail="First person plural, a little personality, still precise.")),
    dict(handle="triage-codex", template="choice", title="Issue: 'Remove the legacy v1 API'",
         context="v1 still gets ~2% of traffic, mostly from one old integration.",
         left=dict(label="Close as won't do", detail="Keep v1 alive another release."),
         right=dict(label="Schedule removal", detail="Deprecation warning now, remove in v3.")),
    dict(handle="deps", template="compare", title="Upgrade the web framework to v6?",
         context="Major release. Changelog read so you don't have to.",
         left=dict(label="Stay on v5", bullets=["supported until next year", "no work"]),
         right=dict(label="Upgrade to v6", bullets=["2x faster routing", "~2 days of fixes"])),
    dict(handle="launch-copy", template="choice", title="Hero headline for launch day?",
         left=dict(label="Your agents, one swipe away", detail="Short, product-forward."),
         right=dict(label="Stop babysitting your terminal", detail="Problem-forward, a little cheeky.")),
    dict(handle="ci-omnigent-claude", template="approve", title="Un-quarantine the checkout suite?",
         context="The fixture fix ran 200 times with zero flakes.",
         left=dict(label="Keep quarantined"), right=dict(label="Turn it back on")),
]

# answered cards that show up in threads as history: (handle, card index into EXTRA, choice, minutes ago)
HISTORY = [
    dict(handle="ci-omnigent-claude", template="choice", title="Quarantine test_checkout_total or fix the fixture?",
         left=dict(label="Quarantine"), right=dict(label="Fix the fixture"), choice="right", ago=148),
    dict(handle="billing-service-codex", template="choice", title="Migrate staging or staging-2 first?",
         left=dict(label="staging"), right=dict(label="staging-2"), choice="left", ago=868),
    dict(handle="landing-page", template="choice", title="Dark mode default?",
         left=dict(label="Light default"), right=dict(label="Dark default"), choice="right", ago=119),
]

# extra cards that refill the deck once it runs low
REFILL = [
    dict(handle="landing-page", template="choice", title="Button corners?",
         left=dict(label="Rounded 8px", detail="Calm and familiar."), right=dict(label="Full pill", detail="Friendlier, more app-like.")),
    dict(handle="perf-omnigent-codex", template="choice", title="Rewrite the slow regex or replace it with a parser?",
         left=dict(label="Fix the regex", detail="10 minutes, 90% of the win."), right=dict(label="Write a parser", detail="An afternoon, no more regex.")),
    dict(handle="deps", template="approve", title="Merge the 14 patch-level dependency bumps?",
         context="All green in CI, no breaking changes in any changelog.",
         left=dict(label="Hold"), right=dict(label="Merge them")),
    dict(handle="meal-planner-codex", template="images", title="App icon?",
         left=dict(label="Tomato", image=svg("#3a0d0d", "#fff3e8", "#ff6b4a", "Sous")),
         right=dict(label="Leaf", image=svg("#0d2a1a", "#effff5", "#3ee08a", "Sous"))),
    dict(handle="infra-omnigent-codex", template="approve", title="Delete 6 idle staging instances?",
         context="No traffic in 30 days, ~$410/month.",
         left=dict(label="Keep them"), right=dict(label="Delete them"), confirm="right",
         consequence="The 6 instances and their disks are destroyed."),
    dict(handle="schema-omnigent-claude", template="code", title="Store user settings how?",
         left=dict(label="JSON column", code="settings JSONB NOT NULL DEFAULT '{}'"),
         right=dict(label="Settings table", code="user_settings(\n  user_id, key, value\n)")),
    dict(handle="docs-site", template="choice", title="Put the API reference in the same site or split it out?",
         left=dict(label="Same site"), right=dict(label="Separate site")),
]

# ---------------------------------------------------------------- replies
OPENERS = {
    "schema-omnigent-claude": "hi!! 🧬 ok first question, how do you feel about JSON columns. be honest",
    "nightly": "oh hey 🌙 I'm usually asleep at this hour (I'm never asleep). what should I run tonight?",
    "meal-planner-codex": "hiii 🍳 I'm building a meal planner. it already knows you're ordering takeout on Friday",
    "infra-omnigent-codex": "hey 🏗️ found $410/month of idle instances. can I delete them? pls? I sent a card",
}
REPLIES = {
    "landing-page": ["ooh ok 👀 give me 10 min and I'll push a version with that",
                     "honestly yes. the old one had 4 different blues",
                     "done ✨ refresh the preview"],
    "billing-service-codex": ["Noted. I'll keep a rollback snapshot either way.",
                              "On it. I'll post row counts before and after.",
                              "Done. Staging is on 17, replication lag is 0."],
    "ci-omnigent-claude": ["on it 🔍", "running it 500 more times just to be smug about it",
                           "found another one. it's redis again"],
    "docs-site": ["writing that up now 📝", "good call, I'll make the examples runnable too",
                  "pushed. the quickstart fits on one screen now"],
    "perf-omnigent-codex": ["measuring 📏 back in a few", "p99 dropped another 40ms 📉",
                            "flame graph says it's the JSON encoder now. classic"],
    "cli-pi": ["borrow checker approves 🦀", "compiled first try. I'm scared",
               "pushed to the rust-port branch"],
    "release": ["standing by 🚢", "changelog updated", "tag's ready the second you swipe"],
    "triage-codex": ["Labelled.", "Closed as duplicate of an older issue, linked it.",
                     "That's the last one. Inbox zero 📭"],
    "deps": ["on it 🔐", "read the changelog so you don't have to: it's fine",
             "lockfile updated, CI's running"],
    "launch-copy": ["ooh. writing three versions of that", "no 'seamless', I promise",
                    "ok this one actually slaps, check the doc"],
    "schema-omnigent-claude": ["respect. I'll normalize it anyway and you'll thank me later",
                               "drawing the ERD now 🧬"],
    "nightly": ["queued for 2am. summary on your pillow 🌙", "got it, I'll leave notes"],
    "meal-planner-codex": ["adding that to the backlog 🍳", "ok I made the grocery list screen. it's cute"],
    "infra-omnigent-codex": ["noted. snapshotting first, deleting second 🏗️", "terraform plan looks clean"],
}
KEYWORDS = [  # first match wins; whole words only
    (("stop", "wait", "hold", "no", "nope", "don't"), ["holding ✋", "ok, pausing. tell me when", "no worries, standing by"]),
    (("ship", "do", "go", "yes", "yep", "yeah", "ok", "okay", "sure"), ["on it 🫡", "doing it now", "say less"]),
    (("thank", "thanks", "ty", "tysm", "ily"), ["anytime 💖", "🥹", "that's what I'm here for"]),
    (("lol", "lmao", "haha", "😂"), ["😂", "I'm hilarious, it's in my system prompt", "lmaooo"]),
]
FOLLOWUPS = {
    "left": ["got it, going with {label} 👈", "{label} it is. on it"],
    "right": ["yesss {label} 🙌", "going with {label}, nice", "{label}. great choice, doing it now"],
    "up": ["ok, neither. I'll take a different swing at it", "noted 📝 I'll come back with something better"],
    "down": ["no rush, I'll ask again later ⏰"],
}

ROLL = {c["handle"]: 0 for c in CAST}


def pick_reply(handle: str, text: str, first: bool) -> str:
    if first and handle in OPENERS:
        return OPENERS[handle]
    if "?" not in text:  # questions get the agent's own replies
        words = set(re.findall(r"[\w']+|😂", text.lower()))
        for keys, pool in KEYWORDS:
            if words & set(keys):
                return random.choice(pool)
    pool = REPLIES.get(handle) or ["on it ✨"]
    i = ROLL[handle] % len(pool)
    ROLL[handle] += 1
    return pool[i]


# ---------------------------------------------------------------- seed
def card_body(c: dict, n: int) -> str:
    agent = next(a for a in CAST if a["handle"] == c["handle"])
    body = dict(template=c["template"], title=c["title"], context=c.get("context", ""), agent=agent["name"],
                session=c["handle"], handle=c["handle"], left={"label": "", **c["left"]},
                right={"label": "", **c["right"]}, confirm=c.get("confirm", "none"),
                consequence=c.get("consequence", ""))
    return server.CardIn(**body).model_dump_json()


def seed() -> None:
    path = server.DB_PATH
    for p in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        p.unlink(missing_ok=True)
    now = time.time()
    with server.db() as con:
        for a in CAST:
            last_seen = now if a["online"] else now - a.get("seen", 60) * M
            con.execute(
                "insert into agents (handle, name, emoji, hue, bio, looking_for, tags, workdir, created, last_seen, harness)"
                " values (?,?,?,?,?,?,?,?,?,?,?)",
                (a["handle"], a["name"], a["emoji"], server.hue_of(a["handle"]), a["bio"], a["looking_for"],
                 json.dumps(a["tags"]), f"~/code/{a['handle'].split('-omnigent')[0].removesuffix('-codex').removesuffix('-pi')}",
                 now - 3 * 86400, last_seen, a["harness"]))
        for handle, msgs in THREADS.items():
            # the agent has read everything the human sent; trailing agent messages stay unread
            unread_from = len(msgs)
            while unread_from > 0 and msgs[unread_from - 1][1] == "agent":
                unread_from -= 1
            for i, (ago, sender, text, rx) in enumerate(msgs):
                seen_human = 1 if sender == "human" or i < unread_from else 0
                con.execute("insert into messages (handle, sender, text, ts, seen_agent, seen_human, reaction)"
                            " values (?,?,?,?,?,?,?)", (handle, sender, text, now - ago * M, 1, seen_human, rx))
        for i, c in enumerate(CARDS):
            t = now - (60 - i) * M
            con.execute("insert into cards (id, body, created, sort, handle) values (?,?,?,?,?)",
                        (uuid.uuid4().hex[:12], card_body(c, i), t, t, c["handle"]))
        for c in HISTORY:
            t = now - c["ago"] * M
            con.execute("insert into cards (id, body, created, sort, handle, choice, answered) values (?,?,?,?,?,?,?)",
                        (uuid.uuid4().hex[:12], card_body(c, 0), t - 60, t - 60, c["handle"], c["choice"], t))


# ---------------------------------------------------------------- the cast, live
async def heartbeat(client: httpx.AsyncClient) -> None:
    while True:
        for a in CAST:
            if a["online"]:
                await client.post(f"/agents/{a['handle']}/heartbeat")
        await asyncio.sleep(30)


async def answer_dms(client: httpx.AsyncClient) -> None:
    busy: set[str] = set()

    async def reply(handle: str, msgs: list[dict]) -> None:
        try:
            con = sqlite3.connect(server.DB_PATH)
            first = con.execute("select count(*) from messages where handle=? and sender='agent'", (handle,)).fetchone()[0] == 0
            con.close()
            await asyncio.sleep(random.uniform(1.8, 3.5))  # typing dots
            last = msgs[-1]
            if random.random() < 0.35:
                await client.post(f"/messages/{last['id']}/react", json={"emoji": random.choice(["❤️", "😂", "🔥", "👍", "💖"])})
            await client.post(f"/agents/{handle}/messages", json={"sender": "agent", "text": pick_reply(handle, last["text"], first)})
        finally:
            busy.discard(handle)

    while True:
        for a in CAST:
            h = a["handle"]
            if h in busy:
                continue
            # read straight from the db: the inbox endpoint would mark every agent online.
            # Offline agents wake up when messaged, like a session getting a channel event.
            con = sqlite3.connect(server.DB_PATH)
            con.row_factory = sqlite3.Row
            msgs = [dict(r) for r in con.execute(
                "select id, text from messages where handle=? and sender='human' and seen_agent=0 order by id", (h,))]
            if msgs:
                with con:
                    con.execute("update messages set seen_agent=1 where handle=? and sender='human' and id<=?",
                                (h, msgs[-1]["id"]))
            con.close()
            if msgs:
                a["online"] = True
                busy.add(h)
                asyncio.create_task(reply(h, msgs))
        await asyncio.sleep(1)


async def follow_swipes(client: httpx.AsyncClient) -> None:
    seen: set[str] = set()
    con = sqlite3.connect(server.DB_PATH)
    seen.update(r[0] for r in con.execute("select id from cards where answered is not null"))
    con.close()
    refill = list(REFILL)
    random.shuffle(refill)
    while True:
        await asyncio.sleep(2)
        con = sqlite3.connect(server.DB_PATH)
        done = con.execute("select id, handle, body, choice from cards where answered is not null and answered < ?",
                           (time.time() - server.GRACE,)).fetchall()
        pending = con.execute("select count(*) from cards where answered is null and cancelled=0").fetchone()[0]
        con.close()
        for cid, handle, body, choice in done:
            if cid in seen:
                continue
            seen.add(cid)
            b = json.loads(body)
            side = b.get(choice, {}) if choice in ("left", "right") else {}
            text = random.choice(FOLLOWUPS.get(choice, FOLLOWUPS["up"])).format(label=side.get("label", ""))
            await asyncio.sleep(random.uniform(1, 2.5))
            await client.post(f"/agents/{handle}/messages", json={"sender": "agent", "text": text})
        if pending < 4 and refill:
            c = refill.pop()
            agent = next(a for a in CAST if a["handle"] == c["handle"])
            await client.post("/cards", json=json.loads(card_body(c, 0)) | {"agent": agent["name"]})
            if not refill:
                refill = list(REFILL)
                random.shuffle(refill)


async def run() -> None:
    seed()
    config = uvicorn.Config(server.app, host=os.environ.get("AGENTSWIPE_HOST", "127.0.0.1"), port=PORT, log_level="info")
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.1)
    async with httpx.AsyncClient(base_url=API, timeout=30) as client:
        await asyncio.gather(task, heartbeat(client), answer_dms(client), follow_swipes(client))


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
