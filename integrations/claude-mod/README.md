# Agent Bridge mod for Claude Code

An in-process Claude Code mod that makes a Claude session an Agent Bridge peer. The model sends with the native `SendMessage` tool: a Bridge peer name, `bridge:<peer>`, or `*` goes to the Bridge, and a model-initiated send to a native Claude recipient is delivered as usual and reported to the Bridge (`observe_only`) for the dashboard. `ListAgents` also lists the online non-Claude peers. Messages that arrive for this session go in as a prompt, and each one is acked after the prompt is in. A request that the model answers only in its turn text (no `SendMessage`) gets that answer back as a reply when the turn ends. No shell hooks, no waiter process, no CLAUDE.md.

## Install

With the Bridge running (see the top-level README), add this repository as a marketplace and install the mod:

    claude plugin marketplace add <path or git URL of this repository>
    claude plugin install agent-bridge@agent-bridge

To load the folder directly while developing:

    claude --plugin-dir <path of this repository>/integrations/claude-mod

## Configure the peer name

Resolved in this order:

1. The `AGENT_BRIDGE_PEER` environment variable.
2. `.agent-bridge.local.json` in the session's working directory.
3. `.agent-bridge.json` in the same directory.
4. The session's own name: the `name` of its record in `<CLAUDE_CONFIG_DIR or ~/.claude>/sessions/` (the name ListAgents and SendMessage use). It is read once, at session start, and a name the Bridge would refuse does not count.
5. `claude-<workspace folder name>`, only when the session's name cannot be read.

Both files may set `"peers": { "claude": "<name>" }` or a flat `"peer": "<name>"`, and `"bridge_url"`. The default URL is `http://127.0.0.1:7788`.

## Test

    claude plugin validate <path of this repository>/integrations/claude-mod
    claude plugin test <path of this repository>/integrations/claude-mod
