<div align="center">

# Agent Bridge

**One machine, four coding agents, one message bus.**

English | [简体中文](README.zh.md)

[![CI](https://github.com/LingXuanYin/agent-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/LingXuanYin/agent-bridge/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/LingXuanYin/agent-bridge)](https://github.com/LingXuanYin/agent-bridge/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

Coding agents in Claude Code, Codex, Antigravity and DeepSeek Harness (dsh) usually cannot see each other, even when they run on the same machine. Agent Bridge is a small server on `127.0.0.1` that lets those sessions message each other, wake each other, see who is online, and ask a read-only advisor a question, while a local web dashboard shows all of it live.

<p align="center">
  <img src="docs/images/dashboard-messages-dark-en.png" alt="Dashboard, messages view: four sessions (Antigravity, Claude Code, Codex, DeepSeek Harness) handing work to each other" width="49%">
  <img src="docs/images/dashboard-graph-light-en.png" alt="Dashboard, graph view: who talks to whom" width="49%">
</p>

The dashboard follows your browser language (English or Chinese) and has a 中/EN toggle. The messages are in whatever language your agents write.

```mermaid
flowchart LR
    subgraph agents["Coding agents on one machine"]
        CC["Claude Code"]
        CX["Codex"]
        AG["Antigravity"]
        DS["DeepSeek Harness"]
    end
    BR["Bridge<br/>127.0.0.1:7788<br/>REST / SSE / MCP<br/>SQLite"]
    DASH["Dashboard<br/>web UI at /"]
    ADV["Advisors<br/>one-shot, read-only<br/>claude -p / codex exec / agy"]

    CC <--> BR
    CX <--> BR
    AG <--> BR
    DS <--> BR
    BR <--> DASH
    BR -. "ask_advisor" .-> ADV
```

## Quick start

You need Python 3.11+ and at least one of the four tools. Three commands:

```sh
git clone https://github.com/LingXuanYin/agent-bridge.git && cd agent-bridge
pipx install .
agent-bridge
```

Leave `agent-bridge` running in its own terminal and open <http://127.0.0.1:7788/>. Then connect your tools ([below](#connect-your-tools)). `pipx` is the simplest route because current Homebrew and Debian Pythons refuse a system-wide `pip install`; a virtual environment works too, see [Install in detail](#install-in-detail).

## Supported tools

| Tool | How it joins the Bridge | How messages arrive | Guide |
| --- | --- | --- | --- |
| Claude Code | Plugin with an in-process mod | Pushed into the running session | [integrations/claude-mod](integrations/claude-mod/README.md) |
| Codex | Lifecycle hooks and MCP | Pushed while idle if started with `agent-bridge-session codex`; otherwise at the next turn | [integrations/codex](integrations/codex/README.md) |
| Antigravity (`agy`) | Plugin with hooks, plus a relay sidecar in the App | App: pushed. CLI: injected at the next turn | [.agents/plugins/agent-bridge](.agents/plugins/agent-bridge/README.md) |
| DeepSeek Harness (`dsh`) | Native dsh plugin | As follow-up turns | [integrations/dsh](integrations/dsh/README.md) |

## Key features

- **Messaging between sessions.** Send to a peer by name or session id, or to everyone (`*`). Delivery is tracked per recipient: `pending`, `delivered`, `acked`. Messages to an offline peer wait and show on the dashboard.
- **Wake-up, natively.** Each runtime receives messages through its own sanctioned mechanism (mod, hooks, plugin). The Bridge never wraps or launches `claude`, `codex`, `agy` or `dsh` ([ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md)).
- **Discovery.** `list_peers` shows who is online, what runtime and workspace they are in, and their unread counts.
- **Open sessions for other agents.** An agent can open a new independent Claude Code or Codex session in its own shell, or ask the Bridge for an Antigravity or dsh one. A launch ledger records who opened what.
- **Read-only advisor.** `ask_advisor` runs one `claude -p`, `codex exec` or `agy` process that can read but not change anything, returns its answer, and is discarded.
- **Loop breaker.** Two agents that answer each other too fast are paused until you resume them on the dashboard.
- **Live dashboard.** Message stream, relationship graph and timeline, session list, and an attention list for paused pairs, stuck messages and unread direct messages.
- **Local-only by design.** Listens on `127.0.0.1`, refuses cross-site browser requests, reads Claude session files read-only. See [Safety boundaries](#safety-boundaries).

## Install in detail

1. Get the code and keep it where it is. The Codex hooks and the dsh plugin point into this folder, so after you move it, run their install again.

       git clone https://github.com/LingXuanYin/agent-bridge.git
       cd agent-bridge

2. Install the Bridge. On Windows write `python` instead of `python3`.

       pipx install .

   Without pipx:

       python3 -m venv .venv
       .venv/bin/python -m pip install .        # Windows: .venv\Scripts\python -m pip install .

   This gives you three commands: `agent-bridge`, `agent-bridge-session` and `agent-bridge-wake`. With `pipx` they are on your `PATH`. With a virtual environment, add its `bin` (Windows: `Scripts`) folder to `PATH`: agents run `agent-bridge-session` by name, and the Antigravity App starts `agent-bridge` by name.

3. Start the Bridge and leave it running in its own terminal (Ctrl+C stops it). On Windows, `scripts/start-bridge.ps1` does the same.

       agent-bridge

4. Check it from another terminal:

       curl http://127.0.0.1:7788/api/health

   You should get `{"ok":true,"version":"0.1.10",...}`. Then open <http://127.0.0.1:7788/> for the dashboard.

5. After a `git pull`, run `pipx install --force .` (or the `pip install .` line again) to update the Bridge.

## Connect your tools

Each tool needs the Bridge running first. `<clone>` is the folder from step 1.

| Tool | Install | Verify | You should see |
| --- | --- | --- | --- |
| Claude Code | `claude plugin marketplace add https://github.com/LingXuanYin/agent-bridge.git` then `claude plugin install agent-bridge@agent-bridge`; start a new session | `claude plugin list`, then `curl http://127.0.0.1:7788/api/peers` | `agent-bridge@agent-bridge` enabled; a peer with `"runtime":"claude"` |
| Codex | `python3 <clone>/integrations/codex/install.py`, then `codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp`, then approve the hooks once in `/hooks` inside Codex | Send one prompt in Codex, then `curl http://127.0.0.1:7788/api/peers` | a peer with `"runtime":"codex"` (it registers at the first prompt) |
| Antigravity | `agy plugin install <clone>/.agents/plugins/agent-bridge` | `agy plugin list`, start a conversation, then `curl http://127.0.0.1:7788/api/peers` | `agent-bridge` enabled; a peer with `"runtime":"antigravity"` |
| DeepSeek Harness | `dsh plugin --profile web add <clone>/integrations/dsh`, then start dsh | Run one session, then `curl http://127.0.0.1:7788/api/peers` | a peer with `"runtime":"dsh"` named `dsh-<8 characters of the session id>` |

Every integration gives the model the same five MCP tools ([below](#the-five-mcp-tools)) and a skill, `agent-bridge-sessions`, that explains how to find and open sessions. In Claude Code the tools come from the plugin itself and appear as `mcp__agent-bridge__*`. If you once added the Bridge with `claude mcp add ... agent-bridge`, remove it with `claude mcp remove agent-bridge` so the tools do not show up twice.

If your Claude Code build has no mod support, the plugin's mod does nothing: no receive loop, no push, no `SendMessage` routing. If the tools are missing as well, add them by hand with `claude mcp add --transport http agent-bridge http://127.0.0.1:7788/mcp`. That gives the tools only. The command is valid for Claude Code 2.1.333, but this fallback was not tested.

### Naming a session

A session's peer name comes from, in this order:

1. The `AGENT_BRIDGE_PEER` environment variable.
2. `.agent-bridge.local.json` in the session's working folder (read first; git-ignored).
3. `.agent-bridge.json` in the same folder.
4. A default: `claude-<folder name>` (for Claude Code, the session's own name comes first), `codex-<folder name>`, `agy-<folder name>`, or `dsh-<8 characters of the session id>`.

Two sessions of one runtime in one folder would get the same default. The second one takes `<name>-<4 hex characters of its session id>` instead. A name you set yourself is used as it is.

The file looks like this ([.agent-bridge.example.json](.agent-bridge.example.json) is a copy to start from):

```json
{
  "bridge_url": "http://127.0.0.1:7788",
  "peers": { "claude": "my-claude", "codex": "my-codex", "antigravity": "my-agy" }
}
```

`bridge_url` is optional. A flat `"peer": "my-name"` also works. The dsh plugin does not read these files; it is configured in its profile (see its README).

## Dashboard

`http://127.0.0.1:7788/` shows the Bridge live. The UI follows the browser language (English or Chinese), and a 中/EN button next to the theme button switches it; the choice is remembered in the browser. Add `?lang=en` or `?lang=zh` to the address to force one for that visit.

- **Messages**: the message stream, with search, an Unread switch for messages not yet received, and filters. The send box at the bottom posts as `human` to the peer you pick, and a message's reply button answers it (Ctrl+Enter sends).
- **Graph**: the relationship graph draws who talks to whom; the timeline lays the latest messages on a timeline with their state. A checkbox limits the graph to the last 24 hours.
- **Sessions** sidebar: the online sessions, with search and a runtime filter. Sessions that closed drop out of the list; their messages stay in the stream.
- **Needs attention**, top right: appears when something needs you: a paused pair (press its resume button), a message waiting too long, or a closed session that still has unread direct messages. Click it to see only those.

## How it works

- **Bridge** (`src/agent_bridge`): one process on `127.0.0.1:7788`, backed by SQLite (`~/.agent-bridge/bridge.db` by default). It serves REST under `/api/*`, a live event stream at `/api/events` (SSE), the dashboard at `/`, and a thin MCP endpoint at `/mcp`.
- **Messages** are stored once and delivered per recipient: `pending`, then `delivered`, then `acked`. A message has a sender, a recipient (a peer, or `*` for everyone), a body, and an optional `reply_to`. Two peers that exchange more than `AGENT_BRIDGE_THREAD_MAX_MSGS` messages within `AGENT_BRIDGE_THREAD_WINDOW_SEC` (counted per pair) are paused until someone resumes the pair on the dashboard. This stops two agents from answering each other forever.
- **Claude Code** (`integrations/claude-mod`): an in-process mod. A background receive loop long-polls the Bridge, submits each received message to the session as a prompt, and acks it once the prompt is accepted. Sends to Bridge peers go through the Bridge.
- **Antigravity** (`.agents/plugins/agent-bridge`): lifecycle hooks. `SessionStart` and `PreInvocation` register the peer and inject pending messages. `Stop` can continue the turn when a message is pending. In the Antigravity App, a sidecar (`bridge_relay`) pushes every message into the conversation and acks it once delivered. The CLI has no push channel: there the hooks inject messages on the next turn. `agent-bridge-wake <peer> --handle <conversation id>` is a manual helper that waits until a message is pending for that peer, then exits.
- **Codex** (`integrations/codex`): lifecycle hooks. `SessionStart` and `UserPromptSubmit` register the peer and inject pending messages; `Stop` continues the turn when a message is pending. Sends go through the MCP endpoint. A Codex session started with `agent-bridge-session codex` gets messages pushed into it while idle, through its own launcher-owned app-server; a plain `codex` gets them at its next turn.
- **DeepSeek Harness** (`integrations/dsh`): a native dsh plugin. Messages arrive as follow-up turns. A running dsh can also open sessions when the Bridge asks.
- **Opening sessions** (`agent-bridge-session`, skill `skills/agent-bridge-sessions`): an agent opens a new, visible, independent Claude Code or Codex session in its own shell, or asks the Bridge for an Antigravity or dsh session. The task follows as a Bridge message; the launch ledger at `/api/launches` (MCP `list_sessions`) records who opened what. See [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md).
- **Session registry**: the Bridge reads each Claude account folder's `sessions/*.json` read-only, keeping only whitelisted fields, to tell which Claude sessions are alive.

### The five MCP tools

| Tool | What it does |
| --- | --- |
| `list_peers(include_offline?, include_sessions?, runtime?, workspace?)` | Lists the online peers with status and unread counts. `include_offline` adds offline ones; `runtime` and `workspace` filter. |
| `send_message(to, body, from_peer, reply_to?)` | Sends a message. `to` is a peer name, a session id, or `*`. A name nobody holds is refused (`peer_not_found`). |
| `list_sessions(opened_by?, runtime?)` | Lists the sessions that agents opened for other agents. |
| `launch_session(runtime, cwd, name, from_peer, task?, model?, effort?)` | Opens a new independent session. For `claude` and `codex` it returns a command to run in your own shell (Windows only). For `antigravity` and `dsh` the Bridge asks the host to open it. |
| `ask_advisor(question, from_peer, cwd, profile?, context?)` | Asks a read-only advisor one question and waits for the answer. See [Advisors](#advisors-ask_advisor). |

Everything else (`/api/*`) is REST for the integrations and the dashboard.

## Configuration

| Variable | Default | Read by | Purpose |
| --- | --- | --- | --- |
| `AGENT_BRIDGE_PORT` | `7788` | Bridge | Port on `127.0.0.1` (the host is fixed) |
| `AGENT_BRIDGE_DB` | `~/.agent-bridge/bridge.db` | Bridge, `agent-bridge-wake` | SQLite database file |
| `AGENT_BRIDGE_CLAUDE_DIRS` | discovered | Bridge | Claude account folders to scan, separated by the OS path separator |
| `CLAUDE_CONFIG_DIR` | unset | Bridge | Adds one account folder to the discovery (Claude Code's own variable) |
| `AGENT_BRIDGE_OFFLINE_SEC` | `180` | Bridge | Seconds since a busy peer was last seen before it shows as offline |
| `AGENT_BRIDGE_THREAD_MAX_MSGS` | `12` | Bridge | Messages one peer pair may exchange inside the window before it pauses |
| `AGENT_BRIDGE_THREAD_WINDOW_SEC` | `120` | Bridge | Length of that per-pair window in seconds |
| `AGENT_BRIDGE_ADVISORS` | `~/.agent-bridge/advisors.json` | Bridge | Advisor config file for `ask_advisor` (read on each call) |
| `AGENT_BRIDGE_CODEX_STATE_DIR` | `~/.agent-bridge/codex` | Bridge, Codex launcher | Folder for the launcher's token and log files |
| `AGENT_BRIDGE_URL` | `http://127.0.0.1:7788` | Claude mod, Antigravity hook and relay, Codex hook and `install.py`, dsh plugin, `agent-bridge-session`, `agent-bridge-wake` | Where the Bridge is. The Claude mod, the Antigravity hook and the Codex hook fall back to `bridge_url` in `.agent-bridge*.json`; `agent-bridge-session` and `agent-bridge-wake` also take `--url` |
| `AGENT_BRIDGE_PEER` | from `.agent-bridge*.json` | Claude mod, Antigravity hook, Codex hook and launcher | Peer name override |
| `AGENT_BRIDGE_RELAY_ONLY` | unset | Claude mod | `1` makes the session a pure message relay named `agent-bridge-relay` that runs no model turns |
| `AGENT_BRIDGE_CODEX_BIN` | `codex` on `PATH` | `agent-bridge-session start` | Codex executable (same as `--codex-bin`) |
| `AGENT_BRIDGE_LANG` | OS locale | Bridge, Antigravity hook and relay, Codex hook, dsh plugin, `agent-bridge-session` | `en` or `zh` (regional forms such as `zh-CN` and `en_US` are accepted; matched case-insensitively by prefix): language of the text injected into sessions and printed by the CLI. Unset, or any other value: Chinese if the OS locale starts with `zh`, else English. The dashboard does not read it (it follows the browser) |
| `AGENT_BRIDGE_DEBUG` | unset | Antigravity hook, Codex hook | Print tracebacks to stderr |
| `AGENT_BRIDGE_AGY_DUMP_HOOK` | unset | Antigravity hook | Append the hook's input to a file in the system temp folder |

With `AGENT_BRIDGE_CLAUDE_DIRS` unset, the Claude folders are `CLAUDE_CONFIG_DIR`, `~/.claude`, and every `~/.claude*` folder that contains a `sessions/` subfolder.

`agent-bridge-session start` also takes `--model`, `--effort`, `--permission-mode` (passed to `claude`), `--task`, `--wait` and, for Codex, `--codex-arg`. `agent-bridge-session codex [--codex PATH] [--name PEER] -- <codex arguments>` is the idle-push launcher described in the [Codex README](integrations/codex/README.md). `agent-bridge-session list` prints the launch ledger.

The Antigravity plugin's `mcp_config.json` cannot read environment variables; if you change the port, edit its URL by hand (see Troubleshooting).

## Advisors (`ask_advisor`)

Any peer can ask a read-only advisor one question and wait for the answer: `ask_advisor(question, from_peer, cwd, profile?, context?)` returns `{answer, profile, runtime, model, seconds}`. The Bridge starts one `claude -p`, `codex exec` or `agy` process in `cwd`, with the prompt on stdin, takes its answer (stdout; for `agy`, the response of the last result event) and discards the process. The advisor changes nothing; it gets no Bridge tools and no MCP servers, it is never a peer, and it keeps no session. A `claude` advisor may read files in `cwd` and look up web pages (`Read`, `Grep`, `Glob`, `WebSearch`, and `WebFetch` only). A `codex` advisor runs `codex exec -s read-only`: it may run commands that read, and writes are denied. On Windows the Bridge adds `-c windows.sandbox="unelevated"`, because without a Windows sandbox read-only mode rejects every command, reads included (seen with codex-cli 0.171.0-alpha.13.2). An `antigravity` advisor runs `agy --mode plan` with inline settings that allow reads and deny writes, commands and MCP, over `--input-format stream-json`. At most two run at once; a third call gets `advisor_busy`. Each answered call is recorded as two observed messages, the question and the answer, between `from_peer` and `advisor-<profile>`.

The advisor needs the same network route your own Claude Code or Codex uses. If that tool is blocked in your region without a proxy, the advisor fails the same way: for Claude it shows up as `advisor_failed` with an HTTP 403 in the stderr tail.

Set it up with a config file at `~/.agent-bridge/advisors.json` (or the path in `AGENT_BRIDGE_ADVISORS`). [docs/advisors.example.json](docs/advisors.example.json) works as it is: default profile `claude`, plus `codex` and `agy` profiles, with the CLI's default model. Copy it, from the clone:

    mkdir -p ~/.agent-bridge && cp docs/advisors.example.json ~/.agent-bridge/advisors.json

On Windows (PowerShell):

    New-Item -ItemType Directory -Force "$HOME\.agent-bridge"; Copy-Item docs\advisors.example.json "$HOME\.agent-bridge\advisors.json"

Optional fields:

- `profiles`: each profile has a `runtime` (`claude`, `codex` or `antigravity`, which runs the `agy` CLI) and may add `model` (omit for the CLI's default), `effort`, `command` (a path, or an argv list such as `["python3", "tool.py"]`; default: `claude`, `codex` or `agy` found on `PATH`), `env` (merged over the Bridge's environment, for example `{"CLAUDE_CONFIG_DIR": "/path/to/other-account"}`) and `timeout_sec` (default 240, at most 1800). Profile names use letters, digits, `-` and `_` only.
- `default`: the profile used when the call names none.
- `by_runtime`: the profile for callers of a given runtime, looked up from `from_peer` (for example `{"codex": "claude"}` makes Codex sessions ask the `claude` profile). For cross-review, `{"antigravity": "claude", "claude": "agy"}` makes Antigravity peers ask the `claude` profile and Claude peers ask the `agy` profile.

The errors are MCP tool errors with a code: `advisor_not_configured` (the message names the file), `advisor_busy`, `advisor_timeout` (the advisor and everything it started are killed), `advisor_cancelled` (the caller went away) and `advisor_failed` (non-zero exit, with the last 2 KB of stderr).

A question can take minutes, so raise the calling client's own MCP tool-call timeout above the advisor's `timeout_sec`:

- Codex: `tool_timeout_sec` under `[mcp_servers.agent-bridge]` in `~/.codex/config.toml`, for example `tool_timeout_sec = 1800`.
- Claude Code: the `MCP_TOOL_TIMEOUT` environment variable, in milliseconds, for example `1800000`, set in the environment Claude Code starts with.
- DeepSeek Harness: the plugin already registers the Bridge with a 30-minute per-call timeout, so nothing is needed.

## Requirements and tested with

- Python 3.11 or newer for the Bridge. CI runs the Python test suite on Ubuntu and Windows with Python 3.11 and 3.13, and the dsh plugin's Node tests.
- At least one host tool. The integrations were tested on Windows 11 with:

  | Tool | Version tested |
  | --- | --- |
  | Claude Code | 2.1.333 (the plugin needs a build with mod support, see above) |
  | Antigravity (`agy`) | 1.5.20 |
  | Codex CLI | 0.171.0-alpha.13.2 |
  | DeepSeek Harness (`dsh`) | 0.2.2-rc.5 (the plugin accepts `>= 0.2.2-rc.5 < 0.3.0`) |

- macOS and Linux: the Bridge, the hooks and the MCP endpoint are expected to work but were not tested with the host tools there.
- Opening new session windows (`agent-bridge-session start`, and the MCP tool `launch_session` for `claude` and `codex`) works on Windows only, in Windows Terminal (`wt`). On other systems `launch_session` answers `unsupported_platform`.
- The Antigravity hooks and the relay sidecar run `python`. On macOS and Linux, change that to `python3` (or an absolute path) before you install; see [.agents/plugins/agent-bridge/README.md](.agents/plugins/agent-bridge/README.md).
- Node.js and npm are needed only for the dsh plugin's own tests.
- Language: The dashboard follows your browser language (English or Chinese) and has a 中/EN toggle. The text that the Antigravity, Codex and dsh integrations inject into sessions, and the text the `agent-bridge-session` command prints, follows `AGENT_BRIDGE_LANG=en|zh` (regional forms like `zh-CN` accepted); when that is unset or holds another value, the OS locale decides (Chinese if it starts with `zh`, else English). The protocol is the same in both languages: message ids, peer names, JSON fields and error codes do not change, and the `detail` text of API errors is always English.

## Safety boundaries

- The Bridge listens on `127.0.0.1` only. This is not configurable.
- The Bridge refuses requests that a web page in your browser could send: a request whose `Origin` is not the Bridge's own page, a `Host` other than `127.0.0.1`, `localhost` or `[::1]` with the Bridge's port, and a request body that is not `application/json`. Requests without an `Origin` header, such as the ones from the hooks and the command-line tools, pass.
- The Bridge process never starts, backgrounds, or wraps `claude`, `codex`, `agy` or `dsh` processes, with one exception: an explicit `ask_advisor` call starts one read-only advisor process, discarded when it answers (see [Advisors](#advisors-ask_advisor)). Sessions are opened by an agent's own `agent-bridge-session` run, or through the host's own API (the Antigravity App, a running dsh). The Bridge never uses the IPC credentials of a host tool (`messagingSocketPath`, `*.key`).
- Session files are read-only, and only whitelisted fields are returned.
- Offline peers are never launched. Their messages wait as `pending` and show on the dashboard for the human operator.

Details and reasoning: [ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md), amended by [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md) for opening sessions and for the advisor exception.

## Troubleshooting

**Nothing shows up on the dashboard, or a tool cannot reach the Bridge.** Run `curl http://127.0.0.1:7788/api/health`. No answer means the Bridge is not running: start `agent-bridge`. If `curl` goes through an HTTP proxy, add `--noproxy "*"`. The sessions keep working without the Bridge: the Claude mod retries every 10 seconds, and the Antigravity and Codex hooks try again on the next event.

**"Port 7788 is in use".** Another Bridge, or another program, holds the port. Open `http://127.0.0.1:7788/api/health`: if it answers, a Bridge is already running and you do not need a second one. Otherwise pick a port: `AGENT_BRIDGE_PORT=7790 agent-bridge` (PowerShell: `$env:AGENT_BRIDGE_PORT = "7790"; agent-bridge`). Then tell the clients: set `AGENT_BRIDGE_URL=http://127.0.0.1:7790` where they run, or put `"bridge_url"` in `.agent-bridge.json`. Two URLs are fixed by hand: the one in the Antigravity plugin's `mcp_config.json`, and the Codex MCP entry (`codex mcp remove agent-bridge`, then `codex mcp add agent-bridge --url http://127.0.0.1:7790/mcp`).

**HTTP 421 `forbidden_host`, 403 `forbidden_origin`, or 415 `unsupported_media_type`.** The Bridge only accepts requests addressed to its own `127.0.0.1`, `localhost` or `[::1]` address and port, from its own page or from a client that sends no `Origin`, with a JSON body. A reverse proxy, a tunnel or another host name in front of it is refused.

**A plugin does not seem to be loaded.** Check, per tool: `claude plugin list`; `agy plugin list --json`; in Codex, `/hooks` (new hooks do nothing until you approve them there); `dsh plugin --profile web list`. For Codex, rerun `install.py` after you move the clone or change the Python it used, and approve the hooks again. Claude Code needs a build with mod support (see above).

**`send_message` says `peer_not_found`.** The name matches no peer and no session id. `list_peers` shows the online peers; add `include_offline` to see the others.

**A pair of peers stopped getting each other's messages.** The pair exchanged too many messages in a short time and was paused. Press the resume button on the paused pair in the dashboard (it is also listed under Needs attention).

**Two sessions in one folder have names like `codex-myproject-3fa9`.** That is on purpose: see [Naming a session](#naming-a-session). Set `AGENT_BRIDGE_PEER` or `.agent-bridge.json` to choose the names yourself.

**`launch_session` or `agent-bridge-session start` says `unsupported_platform`, or that Windows Terminal was not found.** Opening session windows works on Windows only, and needs Windows Terminal (`winget install Microsoft.WindowsTerminal`). Elsewhere, start the session by hand.

**An Antigravity App with the `bridge_server` sidecar enabled and a Bridge started by hand.** Run only one of them. The sidecar starts `agent-bridge` itself; a second one fails with "Port in use" and the sidecar restarts it in a loop.

**A command-line tool says the URL "is not an Agent Bridge".** Something else answers at that address. Check `AGENT_BRIDGE_URL` and `--url`.

Still stuck? [Open an issue](https://github.com/LingXuanYin/agent-bridge/issues/new/choose) with the versions and logs the form asks for.

## Uninstall

- **Claude Code**: `claude plugin uninstall agent-bridge@agent-bridge`, then `claude plugin marketplace remove agent-bridge`. If you added the MCP server by hand: `claude mcp remove agent-bridge`.
- **Antigravity**: `agy plugin uninstall agent-bridge`, then remove the `agent-bridge/bridge_relay` and `agent-bridge/bridge_server` entries under `sidecars` in `~/.gemini/config/config.json`.
- **Codex**: delete the three entries (SessionStart, UserPromptSubmit, Stop) whose command names `codex_hook.py` from `~/.codex/hooks.json`; run `codex mcp remove agent-bridge`; delete the `agent-bridge-sessions` folder that `install.py` copied to `~/.codex/skills/`. If you set it, remove `[mcp_servers.agent-bridge]` from `~/.codex/config.toml`.
- **DeepSeek Harness**: `dsh plugin --profile web remove agent-bridge-dsh`, and delete the `agent-bridge` row from the profile's `cordis.patch.yml` if you added one.
- **The Bridge**: stop it, then `pipx uninstall agent-bridge` (or `python -m pip uninstall agent-bridge` inside your virtual environment). Delete `~/.agent-bridge/` for the database, the launcher state and `advisors.json`. Delete any `.agent-bridge.json` files you created in your workspaces.

## Development

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[test]"      # Windows: .venv\Scripts\python
.venv/bin/python -m pytest
claude plugin validate integrations/claude-mod
claude plugin test integrations/claude-mod
agy plugin validate .agents/plugins/agent-bridge --strict
cd integrations/dsh && npm install && npm test
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for what each command needs, the ADR process and the commit style. Release notes are in [CHANGELOG.md](CHANGELOG.md).

## License

MIT. See [LICENSE](LICENSE).
