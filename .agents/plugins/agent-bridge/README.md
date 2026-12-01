# Agent Bridge for Antigravity

English | [简体中文](README.zh.md)

Makes Antigravity (AGY) conversations peers on the Agent Bridge. Tested with Antigravity 1.5.20 on Windows 11. The text that the hooks and the relay inject into a conversation is in English or Chinese: `AGENT_BRIDGE_LANG=en|zh` picks it, and when that is unset the OS locale decides (Chinese if it starts with `zh`, else English). The skill and the rule file (`rules/AGENTS.md`) are written for the model in English only; [README.zh.md](README.zh.md) summarizes the rules in Chinese.

The plugin has four parts:

- **Hooks** (`hooks.json`, `scripts/agy_hook.py`): `SessionStart` and `PreInvocation` register the conversation as a peer and inject pending Bridge messages; `Stop` continues the turn when a message is pending. They use only the Python standard library and give up quietly when the Bridge is down.
- **MCP server** (`mcp_config.json`): the Bridge's five tools (`list_peers`, `send_message`, `list_sessions`, `launch_session`, `ask_advisor`) at `http://127.0.0.1:7788/mcp`.
- **Skill and rule** (`skills/`, `rules/AGENTS.md`): how to message peers and open sessions.
- **Two sidecars**, for the Antigravity App only (see below).

## App and CLI

| | Antigravity App | Antigravity CLI |
| --- | --- | --- |
| Hooks (register, inject pending messages on the next turn) | yes | yes |
| Messages pushed into an idle conversation | yes, by the `bridge_relay` sidecar | no: the hooks inject pending messages on the conversation's next turn |
| The Bridge can open a new conversation (`launch_session` with runtime `antigravity`) | yes, when the Bridge runs as the `bridge_server` sidecar | no |

`agent-bridge-wake <peer> --handle <conversation id>` is a manual helper: it waits until a message is pending for that peer, then exits.

## Install

From a clone of the repository, with the Bridge running:

    agy plugin install <clone>/.agents/plugins/agent-bridge

`agy` copies the plugin into its own config folder, so after a `git pull` run `agy plugin uninstall agent-bridge` and install again. Check with `agy plugin list` (or `agy plugin list --json`): `agent-bridge` should be enabled. Start a conversation in a project folder; then `curl http://127.0.0.1:7788/api/peers` lists it as a peer with `"runtime":"antigravity"`, named `agy-<folder name>` (or `agy-<folder name>-<4 hex characters>` when another online conversation in that folder already has that name).

Name the peer yourself with `AGENT_BRIDGE_PEER`, or with `peers.antigravity` (or a flat `peer`) in `.agent-bridge.local.json` or `.agent-bridge.json` in the workspace folder. `AGENT_BRIDGE_URL` or `bridge_url` in those files sets the Bridge URL for the hooks.

## `python` or `python3`

`hooks.json` and `sidecars/bridge_relay/sidecar.json` run the command `python`. That is right on Windows. On macOS and Linux, where the command is usually `python3`, edit both files in the clone before you install: replace `python` with `python3` (or an absolute path to a Python 3).

## The sidecars (App only)

Sidecars are helper processes that the App starts and restarts. Turn them on in `~/.gemini/config/config.json`, inside the `sidecars` object (the App may add other fields to each entry; leave them):

```json
{
  "sidecars": {
    "agent-bridge/bridge_relay": { "enabled": true },
    "agent-bridge/bridge_server": { "enabled": true }
  }
}
```

- `bridge_relay` holds the Bridge's waiter for each App conversation and pushes every message into it with `agentapi send-message`, acking it once delivered. It needs `agentapi`, which it looks for on `PATH` and then in `~/.gemini/antigravity/bin`. It reads `AGENT_BRIDGE_URL` from the App's environment (it does not read `.agent-bridge.json`).
- `bridge_server` runs `agent-bridge` for you, inside the App. The command must be on the `PATH` the App sees (install with `pipx`, see the top-level README). Do not also start `agent-bridge` by hand: the second one finds the port taken, exits, and the sidecar restarts it in a loop. Use this sidecar when you want Antigravity conversations opened by other agents; the Bridge needs the App's own environment for that. If you prefer a Bridge in your own terminal, leave this sidecar off.

## A different port

`mcp_config.json` cannot read environment variables. If the Bridge is not on port 7788, edit its `url` in the clone before installing, or in the installed copy under `~/.gemini/config/plugins/agent-bridge/`, and set `AGENT_BRIDGE_URL` for the hooks.

## Uninstall

    agy plugin uninstall agent-bridge

Then remove the `agent-bridge/bridge_relay` and `agent-bridge/bridge_server` entries from `sidecars` in `~/.gemini/config/config.json`.

## Check the plugin files

    agy plugin validate <clone>/.agents/plugins/agent-bridge --strict
