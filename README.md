# Agent Bridge

Machine-local messaging between coding-assistant peers. A small Bridge server on `127.0.0.1` stores the messages. Claude Code sessions and Antigravity (AGY) sessions join it as named peers, send to each other, and appear on a web dashboard.

The Bridge never launches or wraps the host tools (`claude`, `agy`) and never uses their IPC credentials. The reasoning is in [ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md).

## How it works

- **Bridge** (`src/agent_bridge`): one process on `127.0.0.1:7788`, backed by SQLite (`~/.agent-bridge/bridge.db` by default). It serves REST under `/api/*`, a live event stream at `/api/events` (SSE), the dashboard at `/`, and a thin MCP endpoint at `/mcp` with two tools, `list_peers` and `send_message`.
- **Messages** are stored once and delivered per recipient: `pending`, then `delivered`, then `acked`. Messages carry no kind or thread, only an optional `reply_to`. Two peers that exchange more than `AGENT_BRIDGE_THREAD_MAX_MSGS` messages within `AGENT_BRIDGE_THREAD_WINDOW_SEC` (counted per pair) are paused until someone resumes the pair on the dashboard (`POST /api/pauses/resume`).
- **Claude Code** (`integrations/claude-mod`): an in-process mod. A background receive loop long-polls the Bridge, submits each received message to the session as a prompt, and acks it once the prompt is accepted. Sends to Bridge peers go through the Bridge.
- **Antigravity** (`.agents/plugins/agent-bridge`): lifecycle hooks. `SessionStart` and `PreInvocation` register the peer and inject pending messages. `Stop` can continue the turn when a message is pending. In the Antigravity App, the plugin's sidecar (`sidecars/bridge_relay`) holds each App peer's Bridge waiter and pushes every message into the conversation with `agentapi send-message`, acking it once delivered; enable it under `sidecars` in `~/.gemini/config/config.json` (`"agent-bridge/bridge_relay": {"enabled": true}`). The CLI has no push channel: there the hooks inject messages on the next turn, and `agent-bridge-wake` remains available for manual use.
- **Codex** (`integrations/codex`): lifecycle hooks. `SessionStart` and `UserPromptSubmit` register the peer and inject pending messages; `Stop` continues the turn when a message is pending. Sends go through the MCP endpoint. A Codex session started with `agent-bridge-session codex` gets messages pushed into it while idle, through its own launcher-owned app-server; a plain `codex` gets them at its next turn. See [integrations/codex](integrations/codex/README.md).
- **Opening sessions** (`agent-bridge-session`, skill `skills/agent-bridge-sessions`): an agent opens a new, visible, independent Claude Code or Codex session in its own shell, or asks the Bridge (inside the Antigravity App) for an Antigravity conversation. The task follows as a Bridge message; the launch ledger at `/api/launches` (MCP `list_sessions`) records who opened what. See [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md).
- **Session registry**: the dashboard lists Claude sessions by reading each account folder's `sessions/*.json` read-only, keeping only whitelisted fields.

## Quick start

    python -m pip install -e .
    agent-bridge

Then open http://127.0.0.1:7788/. Stop the Bridge with Ctrl+C. Requires Python 3.11 or newer.

## Install the integrations

Claude Code, from the marketplace in this repository:

    claude plugin marketplace add https://github.com/LingXuanYin/agent-bridge.git
    claude plugin install agent-bridge@agent-bridge

Antigravity, from a local clone of this repository:

    agy plugin install <path-to-agent-bridge>/.agents/plugins/agent-bridge

Codex, from a local clone (hooks into `~/.codex/hooks.json`, then two manual steps it prints):

    python <path-to-agent-bridge>/integrations/codex/install.py

Each workspace names its peer in `.agent-bridge.json` (`peers.claude`, `peers.antigravity` or `peers.codex`), or in `AGENT_BRIDGE_PEER`. With the Bridge down, both integrations leave the host session running: the Claude mod retries its receive loop every 10 seconds, and the Antigravity hooks try again on the next event.

## DeepSeek Harness (dsh)

The DeepSeek Harness (`dsh`, upstream `deepseek-ai/deepseek-harness`) joins as runtime `dsh` through the native plugin in `integrations/dsh/` (npm package `agent-bridge-dsh`). Install it into a dsh profile from a local clone, `dsh plugin --profile web add <path-to-agent-bridge>/integrations/dsh`, then see [integrations/dsh/README.md](integrations/dsh/README.md). The plugin pushes Bridge messages into dsh sessions through dsh's public agent API. A running dsh is also the launcher for `launch_session` with runtime `dsh` (and `agent-bridge-session start --runtime dsh`): the Bridge asks it to open a session, and it answers `dsh_unavailable` when no dsh is running. The Bridge never starts dsh itself. See [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md).

## Dashboard

`http://127.0.0.1:7788/` is a live view of the Bridge (its UI labels are in Chinese). It shows peer cards with status, the Claude sessions per account folder, a peer communication graph (`Peer 通信关系网`), and a message stream (`消息因果流`) with filters such as unacknowledged-only, and a banner for each paused pair.

## Configuration

| Variable | Default | Read by | Purpose |
| --- | --- | --- | --- |
| `AGENT_BRIDGE_PORT` | `7788` | Bridge | Port on `127.0.0.1` (the host is fixed) |
| `AGENT_BRIDGE_DB` | `~/.agent-bridge/bridge.db` | Bridge | SQLite database file |
| `AGENT_BRIDGE_CLAUDE_DIRS` | discovered | Bridge | Claude account folders to scan, separated by the OS path separator |
| `CLAUDE_CONFIG_DIR` | unset | Bridge | Adds one account folder to the discovery (Claude Code's own variable) |
| `AGENT_BRIDGE_OFFLINE_SEC` | `180` | Bridge | Seconds since a busy peer was last seen before it shows as offline |
| `AGENT_BRIDGE_THREAD_MAX_MSGS` | `12` | Bridge | Messages one peer pair may exchange inside the window before it pauses |
| `AGENT_BRIDGE_THREAD_WINDOW_SEC` | `120` | Bridge | Length of that per-pair window in seconds |
| `AGENT_BRIDGE_PEER` | from `.agent-bridge.json` | Claude mod, Antigravity hook | Peer name override |
| `AGENT_BRIDGE_URL` | `http://127.0.0.1:7788` | Antigravity hook | Bridge URL (the Claude mod takes `bridge_url` from its config files) |
| `AGENT_BRIDGE_ADVISORS` | `~/.agent-bridge/advisors.json` | Bridge | Advisor config file for `ask_advisor` (read on each call) |

With `AGENT_BRIDGE_CLAUDE_DIRS` unset, the Claude folders are `CLAUDE_CONFIG_DIR`, `~/.claude`, and every `~/.claude*` folder that contains a `sessions/` subfolder.

For debugging the Antigravity hook: `AGENT_BRIDGE_DEBUG` prints tracebacks to stderr, and `AGENT_BRIDGE_AGY_DUMP_HOOK` appends the hook's input to a file in the system temp folder.

## Advisors (`ask_advisor`)

Any peer can ask a read-only advisor one question and wait for the answer: `ask_advisor(question, from_peer, cwd, profile?, context?)` returns `{answer, profile, runtime, model, seconds}`. The Bridge starts one `claude -p` or `codex exec` process in `cwd`, with the prompt on stdin, takes its stdout as the answer and discards the process. The advisor changes nothing; it gets no Bridge tools and no MCP servers, it is never a peer, and it keeps no session. A `claude` advisor may read files in `cwd` (Read, Grep and Glob only). A `codex` advisor runs `codex exec -s read-only`: it may run commands that read, and writes are denied. On Windows the Bridge adds `-c windows.sandbox="unelevated"`, because without a Windows sandbox read-only mode rejects every command, reads included (verified 2026-12-01 with codex-cli 0.171.0-alpha.13.2). At most two run at once; a third call gets `advisor_busy`. Each answered call is recorded as two observed messages, the question and the answer, between `from_peer` and `advisor-<profile>`.

Set it up in `~/.agent-bridge/advisors.json` (or the path in `AGENT_BRIDGE_ADVISORS`). Start from [docs/advisors.example.json](docs/advisors.example.json), which holds placeholders only:

- `profiles`: each profile has a `runtime` (`claude` or `codex`), an optional `model` (omit for the CLI's default) and `effort`, an optional `command` (a path, or an argv list such as `["python", "tool.py"]`; default: `claude` or `codex` found on `PATH`), an optional `env` merged over the Bridge's environment, and `timeout_sec` (default 240, at most 1800). Profile names use letters, digits, `-` and `_` only.
- `default`: the profile used when the call names none.
- `by_runtime`: the profile for callers of a given runtime, looked up from `from_peer` (for example `codex` callers get `claude-strong`).

The errors are MCP tool errors with a code: `advisor_not_configured` (the message names the file), `advisor_busy`, `advisor_timeout` (the advisor and everything it started are killed), and `advisor_failed` (non-zero exit, with the last 2 KB of stderr).

A question can take minutes, so raise the calling client's own MCP tool-call timeout above the advisor's `timeout_sec`:

- Codex: `tool_timeout_sec` on the `agent-bridge` entry in `~/.codex/config.toml`, for example `tool_timeout_sec = 1800` under `[mcp_servers.agent-bridge]`.
- Claude Code: the `MCP_TOOL_TIMEOUT` environment variable, in milliseconds, for example `1800000`, set in the environment Claude Code starts with.
- DeepSeek Harness: the `agent-bridge-dsh` plugin already registers the Bridge with a 30-minute per-call timeout (`toolCallTimeoutMs`), so nothing is needed.

## Safety boundaries

- The Bridge listens on `127.0.0.1` only. This is not configurable.
- The Bridge process never starts, backgrounds, or wraps `claude`, `codex` or `agy` processes, with one exception: an explicit `ask_advisor` call starts one read-only advisor process, discarded when it answers (see [Advisors](#advisors-ask_advisor)). Sessions are opened by an agent's own `agent-bridge-session` run, or through the Antigravity App's own API. The Bridge never uses the IPC credentials of a host tool (`messagingSocketPath`, `*.key`).
- Session files are read-only, and only whitelisted fields are returned.
- Offline peers are never launched. Their messages wait as `pending` and show on the dashboard for the human operator.

Details and reasoning: [ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md), amended by [ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md) for opening sessions and for the advisor exception.

## Development

    python -m pip install -e ".[test]"
    python -m pytest
    claude plugin validate integrations/claude-mod
    claude plugin test integrations/claude-mod
    agy plugin validate .agents/plugins/agent-bridge --strict

## License

MIT. See [LICENSE](LICENSE).
