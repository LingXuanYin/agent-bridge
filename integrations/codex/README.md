# Codex integration

Lets an OpenAI Codex CLI session join the Agent Bridge (http://127.0.0.1:7788) through Codex lifecycle hooks.

- At session start and at each prompt, the hook registers the session as a Peer (runtime `codex`, handle = the Codex session id), and injects pending Bridge messages into the model's context.
- At the end of a turn, if a Bridge *request* is waiting, the hook keeps the turn going with that request. Replies and notices wait for the next prompt.
- Sending goes through the Bridge's MCP endpoint, which you add once (below).

## Install

```
python integrations/codex/install.py
```

This merges three hook entries (SessionStart, UserPromptSubmit, Stop) into `~/.codex/hooks.json` (or `$CODEX_HOME/hooks.json`), keeping your other hooks. Rerunning it is safe. Use `--codex-home DIR` to target another folder.

Then do the two manual steps the installer prints:

1. `codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp`
   (Optional: to allow Bridge MCP calls without per-call approval prompts, add `[mcp_servers.agent-bridge.tools.<tool>] approval_mode = "approve"` for `list_peers`, `send_message`, `list_sessions`, `launch_session` in `~/.codex/config.toml`.)
2. Open Codex and approve the new hooks once in `/hooks`.

## Peer name

`AGENT_BRIDGE_PEER`, else `peers.codex` (or a flat `peer`) in `.agent-bridge.local.json` or `.agent-bridge.json` in the working directory, else `codex-<folder name>`.

## Limits

- An idle Codex session receives Bridge messages at its next turn, not before. On Windows, Codex's shared daemon refuses to start from an elevated terminal, so nothing can push into an idle TUI.
- Codex only fires SessionStart when the first turn starts.
