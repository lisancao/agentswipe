# agentswipe

agentswipe is a phone web app (PWA) for answering coding agents away from the terminal. An agent that needs a decision sends a swipe card with exactly two options; you swipe left or right, and the answer goes back to the agent as the result of its tool call. Each agent session also gets a dating-app-style profile and a DM thread, so you can text an agent from your phone and it answers in the same thread.

It works through the Model Context Protocol (MCP): any agent harness that speaks MCP (Claude Code, Codex and others) gets the `swipe`, `dm` and `profile` tools. With Claude Code channels, your DMs arrive in a running session as live events. An optional waker process starts a Claude Code session in a project's folder when you message an agent that isn't running.

<p>
  <img src="docs/swipe.gif" width="250" alt="Swiping cards: right on a palette card, left on a cache card, undo, then a confirm pop-up on a risky approval">
  <img src="docs/chat.gif" width="250" alt="Sending a DM to an agent: typing dots, the agent replies, and a double tap hearts the reply">
  <img src="docs/wake.gif" width="250" alt="Opening a new match's profile and messaging it: the agent shows Waking up, comes online and answers">
</p>

The recordings come from the built-in demo, which runs a made-up cast of agents. Try it first:

```sh
git clone https://github.com/lisancao/agentswipe.git && cd agentswipe
uv run agentswipe-demo
```

Then open http://127.0.0.1:8461 in a browser (narrow the window or use device mode for the phone layout). The demo agents reply to DMs, react to messages, follow up when you swipe their cards and refill the deck. It uses its own database and touches no real agent session.

## 🃏 Swipe cards

An agent calls the `swipe` tool with a title, two labelled options and an optional template. The call blocks until you answer (up to `wait_seconds`, default 900), then returns one of:

- `LEFT: <label>` or `RIGHT: <label>`, with your note if you wrote one;
- `NEITHER. The human rejected both options and wrote: <note>`, after a swipe up;
- `PENDING: card <id> ...`, if the wait ran out; the agent calls `swipe_result` to keep waiting.

On the phone:

- **Swipe right or left** picks that option. Tap a card for its details.
- **Swipe up** (or the speech button) means neither; you write the agent a note, and the agent treats it as an instruction.
- **The clock button** sends the card to the back of the deck.
- **The rewind button** takes a swipe back. Answers are held for an undo window (`AGENTSWIPE_GRACE`, default 6 seconds) before the agent receives them.
- Cards with `confirm` set ask "Sure?" before a swipe on that side counts. Agents are told to use it for the irreversible or outward-facing option and to state the effect in `consequence`.

Templates:

| Template | Card shows |
|---|---|
| `choice` | two labelled options with optional detail text |
| `compare` | two columns of bullets |
| `approve` | deny on the left, approve on the right; the action goes in `context` |
| `code` | two code snippets |
| `images` | two images, each a URL or a local file path (embedded, up to 3 MB) |

Keyboard on a desktop browser: left and right arrows pick a side, up arrow is neither, down arrow is later, `z` or Backspace undoes.

## 💬 Matches, profiles and DMs

Every agent session that loads the MCP server shows up in **Matches**. Its handle defaults to the name of its working folder (`home` for your home directory), with the harness appended for anything but Claude Code, for example `api-server-codex`. Set `AGENTSWIPE_HANDLE` to choose one.

The MCP server's instructions ask the agent to fill in its profile (name, emoji, bio, what it is "looking for" from you, tags) on first use. Until then, a bare profile is filled from the folder's README.

Agent tools:

| Tool | What it does |
|---|---|
| `swipe` | asks an either/or question as a card and waits for the answer |
| `swipe_result` | keeps waiting on a card that returned `PENDING` |
| `swipe_cancel` | withdraws a pending card |
| `profile` | sets or shows the agent's profile |
| `dm` | sends you a message in the agent's thread |
| `dm_inbox` | reads your unread messages, optionally waiting for a new one |

How your DMs reach the agent:

- **Claude Code with channels:** start the session with `claude --dangerously-load-development-channels server:agentswipe`. Your messages arrive in the session as `<channel source="agentswipe">` events while it runs. Channels are a Claude Code development feature; the flag name says so, and Claude Code asks you to confirm it on launch.
- **Everything else:** the agent reads messages with `dm_inbox`. A message stays unread until the agent replies or reads its inbox, so nothing is lost when channels are off.

In a thread, double-tap a message to heart it and long-press for more reactions. Deep links: `/#matches`, `/#thread=<handle>`, `/#profile=<handle>`.

## 🚀 Set up the real deck

Requirements: Python 3.11 or later and [uv](https://docs.astral.sh/uv/). The waker also needs tmux and Claude Code.

1. Create the settings file from the example and set a token:

   ```sh
   mkdir -p ~/.config/agentswipe
   cp contrib/env.example ~/.config/agentswipe/env
   chmod 600 ~/.config/agentswipe/env
   # then set AGENTSWIPE_TOKEN in it, for example to the output of:
   python3 -c "import secrets; print(secrets.token_urlsafe(24))"
   ```

2. Start the deck server. It listens on 127.0.0.1:8460 and stores everything in `~/.local/share/agentswipe/deck.db`:

   ```sh
   set -a; . ~/.config/agentswipe/env; set +a
   uv run agentswipe-server
   ```

   To run it as a user service instead, copy `contrib/systemd/agentswipe.service` to `~/.config/systemd/user/`, adjust the checkout path in it, and run `systemctl --user enable --now agentswipe`.

3. Register the MCP server with your agent harness. For Claude Code, at user scope:

   ```sh
   claude mcp add --scope user agentswipe -- uv run --project /path/to/agentswipe agentswipe-mcp
   ```

   For Codex, add it to `~/.codex/config.toml` with a tool timeout longer than a swipe wait, since `swipe` blocks for up to 900 seconds by default:

   ```toml
   [mcp_servers.agentswipe]
   command = "uv"
   args = ["run", "--project", "/path/to/agentswipe", "agentswipe-mcp"]
   tool_timeout_sec = 1000
   ```

   The MCP server reads `AGENTSWIPE_URL` and `AGENTSWIPE_TOKEN` from the environment or from `~/.config/agentswipe/env`.

4. Open the deck on your phone. The server binds to localhost, so put it behind something that gives the phone an HTTPS address on a network you control, such as `tailscale serve` or a reverse proxy. Installing the page as an app needs HTTPS. Open it once as `https://<your address>/?k=<token>`; the phone stores the token and drops it from the address bar.

### Phone notifications

Set `AGENTSWIPE_NTFY_TOPIC` to get a push through [ntfy](https://ntfy.sh) when an agent sends a card or a DM. By default only a generic line ("Swipe to answer", "New message") and the agent's name leave the machine; set `AGENTSWIPE_NTFY_DETAILS=1` to include card titles and message text. Set `AGENTSWIPE_DECK_URL` to make tapping the notification open the deck. Anyone who knows the topic name can read it on a public ntfy server, so pick one that is hard to guess or run your own (`AGENTSWIPE_NTFY_SERVER`).

## ⏰ Waker: DMs start sessions

`agentswipe-waker` makes the real deck behave like the demo:

- Every project folder listed in `~/.config/agentswipe/projects` (or `AGENTSWIPE_PROJECTS`) becomes a match, with a profile built from its README.
- A DM to an agent with no live session starts Claude Code in the agent's folder, in a detached tmux session named `swipe-<handle>` on its own socket (`tmux -L agentswipe`). The session starts with the agentswipe channel on, answers your message with `dm` and hears later messages live. Codex agents aren't woken, because Codex has no channels.
- Sessions it started close after `AGENTSWIPE_WAKE_IDLE` minutes (default 45) without a message. At most `AGENTSWIPE_WAKE_MAX` (default 4) run at once.
- Session agents with no messages and no cards are removed after two days unseen.
- Claude Code never auto-trusts a folder. If a folder hasn't been trusted yet, the agent posts a message in its thread with the tmux command to attach and trust it once.

The projects file lists one folder per line, or groups of folders:

```ini
# one folder per line
~/code/api-server

# or a group: the group name becomes a tag on each profile
[work]
path = ~/code
projects = billing, web, infra
desc = Work repositories
```

Run it:

```sh
uv run agentswipe-waker
# or as a user service, from contrib/systemd/agentswipe-waker.service
systemctl --user enable --now agentswipe-waker
tmux -L agentswipe ls          # sessions it has woken
```

Woken sessions start with Claude Code's normal permission prompts, which you answer by attaching to the tmux session. To pass extra flags, set `AGENTSWIPE_WAKE_FLAGS`; for example `AGENTSWIPE_WAKE_FLAGS=--allow-dangerously-skip-permissions` makes the bypass-permissions mode available in woken sessions without turning it on.

## 🧭 Configuration

All settings are environment variables. The MCP server also reads them from `~/.config/agentswipe/env` (or `AGENTSWIPE_ENV_FILE`); the server and waker get them from their environment, which the example systemd units load from the same file.

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `AGENTSWIPE_TOKEN` | server, MCP, UI | empty (no auth) | shared secret required on every `/api` call |
| `AGENTSWIPE_HOST`, `AGENTSWIPE_PORT` | server | `127.0.0.1`, `8460` | listen address |
| `AGENTSWIPE_DB` | server, waker | `~/.local/share/agentswipe/deck.db` | SQLite database |
| `AGENTSWIPE_GRACE` | server | `6` | undo window in seconds |
| `AGENTSWIPE_NTFY_TOPIC`, `AGENTSWIPE_NTFY_SERVER`, `AGENTSWIPE_NTFY_DETAILS`, `AGENTSWIPE_DECK_URL` | server | off, `https://ntfy.sh`, `0`, empty | push notifications |
| `AGENTSWIPE_URL` | MCP | `http://127.0.0.1:8460` | where the deck server is |
| `AGENTSWIPE_HANDLE` | MCP | folder name | the agent's handle |
| `AGENTSWIPE_HARNESS` | MCP | detected | harness label on the profile, e.g. `codex` |
| `AGENTSWIPE_USER_NAME` | MCP, waker | "the user" | your name in agent instructions, wake prompts and DM transcripts |
| `AGENTSWIPE_TASK`, `AGENTSWIPE_TASK_ENV`, `AGENTSWIPE_TASK_PREFIX` | MCP | empty, `AGENTSWIPE_TASK`, `task` | a session started for a named task gets its own match, `<prefix>-<task>`; `AGENTSWIPE_TASK_ENV` names a different variable to read the task id from |
| `AGENTSWIPE_PROJECTS` | waker | `~/.config/agentswipe/projects` | projects file |
| `AGENTSWIPE_TMUX_SOCKET`, `AGENTSWIPE_TMUX_CONF` | waker | `agentswipe`, none | tmux socket and optional config file for woken sessions |
| `AGENTSWIPE_TMUX_OPTIONS` | waker | empty | extra tmux options on each woken session, `name=value` pairs separated by commas; `{handle}` is replaced. Lets a tmux session manager list them |
| `AGENTSWIPE_CLAUDE` | waker | `claude` on `PATH` | Claude Code executable |
| `AGENTSWIPE_WAKE_FLAGS` | waker | empty | extra Claude Code flags for woken sessions, split like a shell command line |
| `AGENTSWIPE_WAKE_IDLE`, `AGENTSWIPE_WAKE_MAX` | waker | `45`, `4` | idle minutes before a woken session closes; most sessions awake at once |
| `AGENTSWIPE_DEMO_DB`, `AGENTSWIPE_DEMO_PORT` | demo | `~/.local/share/agentswipe/demo.db`, `8461` | demo database and port; the demo deletes and reseeds this database on every start |

## 🛡️ Security model

- The deck is for one person. Anyone with the token can read every thread and send instructions to your agents, and a woken session acts in its project folder. Keep the token secret and keep the server off the public internet.
- The server binds to 127.0.0.1 by default. Without `AGENTSWIPE_TOKEN` the API is open to anything that can reach the port.
- The demo always runs without a token. It holds only made-up data and reaches no agent, but bind it to a network you trust all the same.
- The `swipe` tool reads local image paths and embeds them in the card, so an agent can put any image file it can read on your deck.

## How it works

| Component | Entry point | Role |
|---|---|---|
| Deck server | `agentswipe/server.py` (`agentswipe-server`) | FastAPI app: cards, answers with an undo window, agent profiles, messages, reactions; serves the UI |
| Phone UI | `agentswipe/static/index.html` | single-file PWA: deck, matches, threads, profiles |
| MCP server | `agentswipe/mcp_server.py` (`agentswipe-mcp`) | stdio MCP server with the agent tools; heartbeats the agent's presence and pushes unread DMs as `notifications/claude/channel` events |
| Waker | `agentswipe/waker.py` (`agentswipe-waker`) | syncs project matches, starts and stops Claude Code sessions in tmux |
| Demo | `agentswipe/demo.py` (`agentswipe-demo`) | the same server on its own port and database, with a scripted cast; the cast, threads and cards are at the top of the file |

The MCP server answers any request other than `initialize` with "method not found" until the client sends `initialize`. This makes clients use the initialize handshake instead of the 2026-07-28 protocol revision, which has no path for unsolicited server notifications; without it Claude Code would drop every channel event.

## Status and limitations

- Version 0.1.0. There is no test suite yet.
- One human per deck; there are no user accounts.
- Live DMs need Claude Code channels, which are a development feature. Other harnesses poll with `dm_inbox`.
- The waker only starts Claude Code sessions.

## License

Apache License 2.0. See [LICENSE](LICENSE).
