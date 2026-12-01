# Agent Bridge for DeepSeek Harness

English | [简体中文](README.zh.md)

This folder is a plugin (package name `agent-bridge-dsh`) for [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (`dsh`). It connects dsh sessions to an [Agent Bridge](../..). Once installed:

- Each dsh session becomes a Bridge peer. The Bridge's messages to it arrive as follow-up turns, and the session answers through the Bridge's MCP tools (`mcp__agent-bridge__send_message`, `mcp__agent-bridge__list_peers`, and the Bridge's other tools).
- A running dsh can open new sessions on request from the Bridge. The session is created through dsh's public agent API, attached to the workspace of its directory, and titled with its peer name.

The plugin uses only dsh's public plugin API and the Bridge's HTTP API. It has no runtime dependencies. The prompt text it adds to sessions is in English or Chinese: `AGENT_BRIDGE_LANG=en|zh` picks it, and when that is unset the OS locale decides (Chinese if it starts with `zh`, else English).

## Requirements

- DeepSeek Harness `>= 0.2.2-rc.5 < 0.3.0` (the plugin declares this in `engines.dsh`; install refuses other versions).
- An Agent Bridge reachable from the dsh process. Its default address is `http://127.0.0.1:7788`.

## Install

Into the `web` profile, from a clone of this repository (keep the clone where it is):

    dsh plugin --profile web add <clone>/integrations/dsh

Then start dsh as usual, for example `dsh web`. The plugin is loaded at startup. Check it: run one session, then `curl http://127.0.0.1:7788/api/peers` lists a peer with `"runtime":"dsh"`, named `dsh-<first 8 characters of the session id>`.

`dsh plugin` hands its arguments to `pnpm` in the profile's folder, so `dsh plugin --profile web list` shows what is installed. Do not install the package by name from npm: the name `agent-bridge-dsh` there belongs to an unrelated package. An npm release of this plugin is planned under a scope.

Tested with dsh 0.2.2-rc.5 on Windows 11.

To remove it: `dsh plugin --profile web remove agent-bridge-dsh`, and delete its row from the profile's `cordis.patch.yml` if you added one.

## Configure

Defaults work for a Bridge on the same machine. To change them, add a row with the plugin's `id` to your profile's `cordis.patch.yml`. A row's `config` replaces the whole value, so restate every key you need:

```yaml
- id: agent-bridge
  name: agent-bridge-dsh
  config:
    bridgeUrl: http://127.0.0.1:7788
    peerPrefix: dsh
    launcher: true
```

| Key | Default | Meaning |
| --- | --- | --- |
| `bridgeUrl` | `AGENT_BRIDGE_URL` or `http://127.0.0.1:7788` | Bridge base URL. |
| `peerPrefix` | `dsh` | Prefix of the peer name of a session the user opened. It is `<prefix>-<first 8 characters of the session id>`. |
| `launcher` | `true` | Serve launch requests from the Bridge. Set `false` to keep sessions out of Bridge-driven launches. |

## How a session joins the Bridge

A session becomes a peer at its first run, not when the page loads. Its peer name goes into its system prompt, so the model knows who it is on the Bridge. Messages from the Bridge arrive as ordinary follow-up turns, tagged with the sender and with the reply tool call to use. Each delivered message is acknowledged on the Bridge after it has been handed to the session. The plugin mirrors the session's running and idle state to the Bridge.

Subagents of a session are never registered.

## Launches from the Bridge

When the Bridge asks for a session, a dsh with this plugin creates it in the requested directory, registers the peer under the requested name, and then answers the Bridge. The Bridge sends the task as a message after that. The Bridge never starts dsh on its own: if no dsh is running with the plugin, the launch fails with `dsh_unavailable`.

## Tests

From this directory, install the development dependency once, then run the unit tests:

    npm install
    npm test

The unit tests use a fake dsh context and a fake Bridge over HTTP. They need no running dsh.

The end-to-end test starts a real dsh, this repository's Bridge and a fake model server. It runs from the repository root, and is skipped unless a dsh executable is available:

    DSH_BIN=/path/to/dsh python -m pytest -q tests/test_dsh_integration.py -s

## Limits

- A launched session keeps the peer name the Bridge asked for only while this dsh process runs. After a dsh restart it comes back under its default `<prefix>-<id>` name, while the Bridge's launch record still names the requested peer.
- A launched session whose directory cannot be attached to a workspace still works; it appears under ungrouped sessions.
