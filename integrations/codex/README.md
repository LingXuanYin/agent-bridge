# Codex integration

English | [简体中文](README.zh.md)

Lets an OpenAI Codex CLI session join the Agent Bridge (`http://127.0.0.1:7788` by default) through Codex lifecycle hooks.

- At session start and at each prompt, the hook registers the session as a Peer (runtime `codex`, handle = the Codex session id), and injects pending Bridge messages into the model's context. The injected text is in English or Chinese: `AGENT_BRIDGE_LANG=en|zh` picks it, and when that is unset the OS locale decides (Chinese if it starts with `zh`, else English).
- At the end of a turn, if any Bridge message is waiting, the hook keeps the turn going with that message.
- Sending goes through the Bridge's MCP endpoint, which you add once (below).

Tested with codex-cli 0.171.0-alpha.13.2 on Windows 11. The hook uses only the Python standard library.

## Install

With the Bridge running, from a clone of this repository (`python3`; on Windows `python`):

```
python3 <clone>/integrations/codex/install.py
```

This merges three hook entries (SessionStart, UserPromptSubmit, Stop) into `~/.codex/hooks.json` (or `$CODEX_HOME/hooks.json`), keeping your other hooks, and copies the `agent-bridge-sessions` skill to `~/.codex/skills/`. The hook entries run `<clone>/integrations/codex/hooks/codex_hook.py` with the Python that ran the installer (`--python EXE` picks another), so keep the clone where it is. After you move it, or change the Python, rerun the installer: it replaces its own entries and leaves the rest. Use `--codex-home DIR` to target another folder.

Then do the two manual steps the installer prints:

1. `codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp` (the installer prints the URL from `AGENT_BRIDGE_URL` if you set it).
2. Open Codex and approve the new hooks once in `/hooks`.

It also prints an optional block for `~/.codex/config.toml`, so that Bridge tools need no approval prompt and `ask_advisor` may run for minutes:

```
[mcp_servers.agent-bridge]
tool_timeout_sec = 600
default_tools_approval_mode = "approve"
```

The approval setting covers all five tools: `list_peers`, `send_message`, `list_sessions`, `launch_session`, `ask_advisor`. Raise `tool_timeout_sec` above the advisor's `timeout_sec` if you raise that (see the top-level README).

To check it: send one prompt in Codex, then `curl http://127.0.0.1:7788/api/peers`. A peer with `"runtime":"codex"` should be listed. Codex sessions show up in `list_peers` while they are online, or with `include_offline` after a few idle minutes.

## Receive while idle: the launcher

Run Codex through the launcher instead of plain `codex`, in the terminal you want it in:

```
agent-bridge-session codex [--codex PATH] [--name PEER] -- [codex arguments]
```

- Each run starts its own Codex app-server on a free local port with a fresh token, runs the TUI attached to it, and stops that server when the TUI exits. The peer is then set `offline` (when the name is known). Messages for the session are pushed in with `codex queue` as a new turn, one at a time and in order, even while it is idle. If a push fails, the message stays pending for the hooks.
- A `codex_guard` process starts the server and kills the server's process tree if the launcher dies first, for example when the window is closed with its X button. The server then goes within a few seconds (the guard polls every 2 s), and the guard removes the token file.
- Plain `codex` keeps working with hooks only: it receives messages at its next turn.
- Elevation (Windows): the server belongs to one terminal. Run the launcher from an elevated terminal and Codex's commands run elevated; a normal terminal never reaches that server.
- The peer name: `--name`, else `AGENT_BRIDGE_PEER`, else the workspace files and folder name below. The hooks run inside the server, so the name is passed to the server's environment.
- The state lives in `~/.agent-bridge/codex/`: `token-<launcher pid>.txt` (removed when the run ends; readable by your user only, on Windows it inherits the profile's permissions) and `server-<launcher pid>.log`. The token is never sent to the Bridge; the Bridge reads the token file when it pushes, and only from this folder. `AGENT_BRIDGE_CODEX_STATE_DIR` moves the folder; set it for the Bridge and the launcher alike.
- `agent-bridge-session start --runtime codex` opens the same launcher in a new Windows Terminal window, with `--name` (Windows only). The launcher itself was written for Windows; on macOS and Linux it is expected to work but was not tested.

## Peer name

`--name` or `AGENT_BRIDGE_PEER` (launcher), else `peers.codex` (or a flat `peer`) in `.agent-bridge.local.json` or `.agent-bridge.json` in the working directory, else `codex-<folder name>`. If another online session holds that default name, this one gets `codex-<folder name>-<4 hex characters of its session id>`. A name you set is used as it is.

## Limits

- Codex only fires SessionStart when the first turn starts, so a session registers with the Bridge at its first prompt.
- A message pushed after the window was closed does not wait for anyone: the server is gone, the push fails, and the message stays pending for the hooks of the next Codex session with that name.

## Uninstall

Delete the three entries whose command names `codex_hook.py` from `~/.codex/hooks.json`, run `codex mcp remove agent-bridge`, delete `~/.codex/skills/agent-bridge-sessions`, and remove `[mcp_servers.agent-bridge]` from `~/.codex/config.toml` if you added it.
