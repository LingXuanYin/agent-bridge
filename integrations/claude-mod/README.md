# Agent Bridge mod for Claude Code

English | [简体中文](README.zh.md)

An in-process Claude Code mod that makes a Claude session an Agent Bridge peer. The model sends with the native `SendMessage` tool: a Bridge peer name, the session id of a non-Claude Bridge peer, `bridge:<peer>`, or `*` goes to the Bridge, and a model-initiated send to a native Claude recipient is delivered as usual and reported to the Bridge (`observe_only`) for the dashboard. `ListAgents` also lists the online non-Claude peers. Messages that arrive for this session go in as a prompt, and each one is acked after the prompt is in. No shell hooks, no waiter process, no CLAUDE.md.

The plugin also brings the Bridge's non-messaging MCP tools (`list_sessions`, `launch_session`, `ask_advisor`) through its own `.mcp.json`, which points at `${AGENT_BRIDGE_URL:-http://127.0.0.1:7788}/mcp/claude`. `list_peers` and `send_message` are omitted on that endpoint so Claude always uses its native `ListAgents` and `SendMessage`. In a session the tools appear as `mcp__agent-bridge__*`. Claude Code loads them on demand, so the model finds them with its tool search. If you once ran `claude mcp add ... agent-bridge`, remove that entry (`claude mcp remove agent-bridge`) so the tools do not appear twice.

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

Names from steps 4 and 5 are defaults. If another online session already holds the name, the Bridge gives this one `<name>-<4 hex characters of its session id>`. Names from steps 1 to 3 are used as they are.

Both files may set `"peers": { "claude": "<name>" }` or a flat `"peer": "<name>"`, and `"bridge_url"`. The Bridge URL is `AGENT_BRIDGE_URL` if set, else `bridge_url` from the files, else `http://127.0.0.1:7788`. `AGENT_BRIDGE_RELAY_ONLY=1` turns the session into a pure message relay (peer `agent-bridge-relay`) that runs no model turns.

## Test

    claude plugin validate <clone>/integrations/claude-mod
    claude plugin test <clone>/integrations/claude-mod

`tsconfig.json` extends type stubs from a git-ignored `.claude-plugin/types/` folder. They are only for editor type checking: the plugin and `claude plugin test` work without them.
