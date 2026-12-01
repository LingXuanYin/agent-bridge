# Codex integration

Lets an OpenAI Codex CLI session join the Agent Bridge (http://127.0.0.1:7788) through Codex lifecycle hooks.

- At session start and at each prompt, the hook registers the session as a Peer (runtime `codex`, handle = the Codex session id), and injects pending Bridge messages into the model's context.
- At the end of a turn, if any Bridge message is waiting, the hook keeps the turn going with that message.
- Sending goes through the Bridge's MCP endpoint, which you add once (below).

## Install

```
python integrations/codex/install.py
```

This merges three hook entries (SessionStart, UserPromptSubmit, Stop) into `~/.codex/hooks.json` (or `$CODEX_HOME/hooks.json`), keeping your other hooks. Rerunning it is safe. Use `--codex-home DIR` to target another folder.

Then do the two manual steps the installer prints:

1. `codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp`
   (Optional: to allow Bridge MCP calls without per-call approval prompts, add `[mcp_servers.agent-bridge.tools.<tool>] approval_mode = "approve"` for `list_peers`, `send_message`, `list_sessions`, `launch_session`, `ask_advisor` in `~/.codex/config.toml`, and raise `tool_timeout_sec` on `[mcp_servers.agent-bridge]` if you call `ask_advisor`.)
2. Open Codex and approve the new hooks once in `/hooks`.

## Receive while idle: the launcher

Run Codex through the launcher instead of plain `codex`, in the terminal you want it in:

```
agent-bridge-session codex [--codex PATH] [--name PEER] -- [codex arguments]
```

- Each run starts its own Codex app-server on a free local port with a fresh token, runs the TUI attached to it, and stops that server when the TUI exits. The peer is then set `offline` (when the name is known). Messages for the session are pushed in with `codex queue` as a new turn, one at a time and in order, even while it is idle. If a push fails, the message stays pending for the hooks.
- A `codex_guard` process starts the server and kills the server's process tree if the launcher dies first, for example when the window is closed with its X button. The server then goes within a few seconds (the guard polls every 2 s).
- Plain `codex` keeps working with hooks only: it receives messages at its next turn.
- Elevation: the server belongs to one terminal. Run the launcher from an elevated terminal and Codex's commands run elevated; a normal terminal never reaches that server.
- The peer name: `--name`, else `AGENT_BRIDGE_PEER`, else the workspace files and folder name below. The hooks run inside the server, so the name is passed to the server's environment.
- The state lives in `~/.agent-bridge/codex/`: `token-<launcher pid>.txt` (removed when the run ends; readable by your user only, on Windows it inherits the profile's permissions) and `server-<launcher pid>.log`. The token is never sent to the Bridge; the Bridge reads the token file when it pushes. `AGENT_BRIDGE_CODEX_STATE_DIR` moves the folder.
- `agent-bridge-session start --runtime codex` opens the same launcher in its new window, with `--name`.

## Peer name

`--name` or `AGENT_BRIDGE_PEER` (launcher), else `peers.codex` (or a flat `peer`) in `.agent-bridge.local.json` or `.agent-bridge.json` in the working directory, else `codex-<folder name>`.

## Limits

- Codex only fires SessionStart when the first turn starts, so a session registers with the Bridge at its first prompt.
- A message pushed after the window was closed does not wait for anyone: the server is gone, the push fails, and the message stays pending for the hooks of the next Codex session with that name.
