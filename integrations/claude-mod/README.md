# Agent Bridge mod for Claude Code

English | [简体中文](README.zh.md)

An in-process Claude Code mod that makes a Claude session an Agent Bridge peer. The model sends with the native `SendMessage` tool: a Bridge peer name, the session id of a non-Claude Bridge peer, `bridge:<peer>`, or `*` goes to the Bridge, and a model-initiated send to a native Claude recipient is delivered as usual and reported to the Bridge (`observe_only`) for the dashboard. `ListAgents` also lists the online non-Claude peers. A message that arrives while the session is idle goes in as a prompt. One that arrives during a turn is appended as a note, which the model reads after its next tool result; if the turn ends first, a short prompt starts the next turn so the note is read. Each message is acked once it is in, and handed back to the Bridge (nack) when it could not be put in, so the Bridge delivers it again instead of leaving it stuck. Every message ends with a paragraph that names the Bridge peer who sent it and says how to answer. No shell hooks, no waiter process, no CLAUDE.md.

The plugin also brings the Bridge's session MCP tools (`list_sessions`, `launch_session`) through its own `.mcp.json`, which points at `${AGENT_BRIDGE_URL:-http://127.0.0.1:7788}/mcp/claude`. `list_peers` and `send_message` are omitted on that endpoint so Claude always uses its native `ListAgents` and `SendMessage`. In a session the tools appear as `mcp__agent-bridge__*`. Claude Code loads them on demand, so the model finds them with its tool search. If you once ran `claude mcp add ... agent-bridge`, remove that entry (`claude mcp remove agent-bridge`) so the tools do not appear twice.

## Requirements

- Claude Code with mod support (tested with 2.1.333). On a build without it, the plugin's mod does nothing: no receive loop and no `SendMessage` routing. Add the tools by hand then, with `claude mcp add --transport http agent-bridge http://127.0.0.1:7788/mcp` (tools only; this fallback was not tested).
- A running Bridge (see the top-level README).

## Install

Add this repository as a marketplace and install the plugin:

    claude plugin marketplace add https://github.com/LingXuanYin/agent-bridge.git
    claude plugin install agent-bridge@agent-bridge

From a local clone, give `claude plugin marketplace add` the folder path instead of the URL. Start a new Claude Code session afterwards.

Check with `claude plugin list` (it shows `agent-bridge@agent-bridge`, enabled), then open a session in a project folder and run `curl http://127.0.0.1:7788/api/peers`: the session is a peer with `"runtime":"claude"`.

To load the folder directly while developing:

    claude --plugin-dir <clone>/integrations/claude-mod

## Configure the peer name and the Bridge URL

The peer name is resolved in this order:

1. The `AGENT_BRIDGE_PEER` environment variable.
2. `.agent-bridge.local.json` in the session's working directory.
3. `.agent-bridge.json` in the same directory.
4. The session's own name: the `name` of its record in `<CLAUDE_CONFIG_DIR or ~/.claude>/sessions/` (the name `ListAgents` and `SendMessage` use). It is read once, at session start, and a name the Bridge would refuse does not count.
5. `claude-<workspace folder name>`, only when the session's name cannot be read.

The name from step 5 is a default: if another online session already holds it, the Bridge gives this one `<name>-<4 hex characters of its session id>`. Names from steps 1 to 4 are used as they are. If another online session holds such a name, the Bridge refuses the registration: the session says so once in its transcript, receives no Bridge messages meanwhile, and asks again every minute, so renaming the session or closing the other one fixes it. A `/resume`, `/clear` or rename inside a running session takes its name over from the session it replaces.

Both files may set `"peers": { "claude": "<name>" }` or a flat `"peer": "<name>"`, and `"bridge_url"`. The Bridge URL is `AGENT_BRIDGE_URL` if set, else `bridge_url` from the files, else `http://127.0.0.1:7788`. `AGENT_BRIDGE_LANG` (`en` or `zh`) sets the language of the text the mod puts into the session; unset, the OS locale decides.

At registration the mod reports the integrity level of its own process: on Windows the mandatory label of its token (elevated or not, read with `whoami /groups`), elsewhere `uid:<n>`. The Bridge uses it to pick a gateway.

## Gateway sessions

A gateway is a Claude session that runs no model turns. While one is online, the Bridge hands it the messages for the Claude sessions of the same integrity level, and the gateway sends each one natively (`$.session.send`), so the receiving session shows it as a message from a session. A native message cannot cross integrity levels, so there is one gateway per level. A session with no gateway of its level takes its messages itself, as described above. An ordinary session never forwards.

### Started on demand

Nobody has to start a gateway at boot or by hand. An ordinary session (never a gateway itself, and only when it could read its integrity level) asks the Bridge, `POST /api/gateways/ensure` with its peer name and level, at registration and whenever it finds itself taking its own messages, at most once every 30 s. The Bridge answers `launch: true` to one session per level and `launch: false` to the others (a gateway of that level is online, or another session holds the launch lease). The lease lasts 90 s (`AGENT_BRIDGE_GATEWAY_LEASE_SEC` on the Bridge) and ends when the gateway registers or runs out; then another session may try again. While it runs, the Bridge keeps that level's Claude messages pending, so they go through the gateway once it is up instead of showing as "Prompt from the agent-bridge plugin"; if no gateway comes, sessions take their messages themselves again.

The session that is told to launch runs, in the background:

    agent-bridge-session start --runtime claude --name agent-bridge-gateway-<level> --cwd <Bridge data folder>/gateway --from <its peer> --model haiku --permission-mode bypassPermissions --wait 60 --url <Bridge URL>

with `AGENT_BRIDGE_GATEWAY=1` in its environment. The mod finds the launcher by name on `PATH`, the way every agent already runs `agent-bridge-session` (the root README tells you to put the Bridge's `Scripts` or `bin` folder there; pipx does it for you); it does not guess a Python path. The gateway opens as a new Windows Terminal session at the caller's integrity level, in the Bridge's `gateway` folder (made if missing). A failure (launcher not on `PATH`, no Windows Terminal, the session never registers) is only written to the mod's debug log and is not retried inside the lease. The launcher also refuses a name that is online (exit 3), and a gateway refused with `peer_name_taken` stays idle, tells its session once and registers nothing, so a second gateway never takes a suffixed name. A gateway you start yourself works the same and ends the question.

- `AGENT_BRIDGE_GATEWAY=1` makes a session a gateway (`AGENT_BRIDGE_RELAY_ONLY=1` still works). So does a session name that starts with `agent-bridge-gateway` (`claude -n agent-bridge-gateway`), for a session that does not get the environment variable.
- Its peer name is `AGENT_BRIDGE_GATEWAY_NAME` if set, else `agent-bridge-gateway-<level>`: `medium`, `high` (elevated), or `uid<n>` outside Windows.
- To start one by hand instead, open a visible interactive session outside any folder that has `.agent-bridge*.json`, in the same permission mode as the sessions it serves (the on-demand one runs in `bypassPermissions`).
- A forward that fails is handed back to the Bridge (nack). The Bridge then lets that session take its own messages for a while.
- A gateway consumes every native message sent to it; none starts a turn. When the model answers a forwarded message at the gateway's address, the answering session's mod sends the answer to the Bridge peer instead. With two Bridge peers waiting for an answer it refuses the send and lists their names. A session with an older mod answers the gateway itself: the gateway passes that answer to the most likely sender, and what it cannot place shows on the dashboard as `[unroutable reply from ...]`.

## Test

    claude plugin validate <clone>/integrations/claude-mod
    claude plugin test <clone>/integrations/claude-mod

`tsconfig.json` extends type stubs from a git-ignored `.claude-plugin/types/` folder. They are only for editor type checking: the plugin and `claude plugin test` work without them.
