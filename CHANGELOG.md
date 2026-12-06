# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/) (still 0.x: minor versions may change behavior).

## [Unreleased]

### Added
- Dedicated `/mcp/claude` MCP endpoint for `claude-mod` that omits `list_peers` and `send_message` so Claude Code always uses native `ListAgents` and `SendMessage`.

### Removed
- Removed the `ask_advisor` / advisor feature completely (restoring the strict ADR-0001 boundary that the Bridge never spawns host CLIs headlessly).

### Fixed
- Antigravity `agy_hook.py` now registers top-level conversations without an active workspace (such as forked or Playground sessions) under a derived `agy-session` name, and lets concurrent derived-name sessions register under `-<4hex>` suffixes even while the first holder is busy.

## [0.1.10] - 2026-12-03

### Added
- `ask_advisor` runtime `antigravity` (CLI `agy`): a read-only advisor run in plan mode with inline permission rules (`--input-format stream-json --output-format stream-json`), plus `AGENT_BRIDGE_ADVISOR_CHILD` hook isolation so advisor runs never register ghost peers.
- Enabled `WebSearch` and `WebFetch` for the read-only `claude` advisor.

### Fixed
- Antigravity hook and `bridge_relay` now skip and retire both subagents (`parentConversationId`) and workflow child conversations (`rootConversationId != conversationId`), and widen the hook's `GetConversation` lookup timeout from 0.3 s to 1.0 s.
- Non-Claude peers with an active relay waiter now degrade stale `busy` status back to `idle` after 15 minutes of inactivity instead of staying stuck as busy indefinitely.
- Dashboard SSE `snapshot()` now includes older unacked direct/delivered messages alongside the latest 200 messages, keeping unread badges and "Needs attention" banners consistent with the message stream.
- Claude Code `claude-mod` no longer mirrors native sends targeting internal subagent IDs (`a<16 hex>`) as `observe_only` dashboard messages.

## [0.1.9] - 2026-12-02

### Added
- Full English and Simplified Chinese bilingual support across the repository:
  - Web dashboard i18n (`?lang=en|zh`, `localStorage`, browser language auto-detect, and header toggle) with matching English and Chinese README screenshots.
  - Simplified Chinese counterparts (`*.zh.md`) with top language switchers for `README`, `CONTRIBUTING`, and all four integration READMEs, plus bilingual GitHub issue templates.
  - `AGENT_BRIDGE_LANG=en|zh` (with OS locale fallback, including Windows UI language detection) for runtime-injected envelopes and hints across hooks, relay, Codex push, dsh, and Claude Code mod.
- `CHANGELOG.md`, `CONTRIBUTING.md`, and `.github/ISSUE_TEMPLATE/`.

### Changed
- CI expanded to Ubuntu + Windows (Python 3.11 & 3.13) plus dsh plugin Node 20 & 22 tests; fixed POSIX test permissions, Linux zombie PID detection, and Node 20 test discovery.

## [0.1.8] - 2026-12-01

### Added
- Addressing by session id (UUID) in `send_message`, next to peer names and `*`.
- Derived default peer names, and a `<name>-<4 hex characters>` suffix when two sessions of one runtime in one folder would collide.
- Documentation for open-source use: a README for each integration, `.agent-bridge.example.json` and `docs/advisors.example.json`.

### Changed
- Local security hardening: the Bridge refuses a foreign `Origin`, a `Host` other than its own loopback address and port, and request bodies that are not `application/json`.
- Cross-platform fixes: POSIX handling in the Antigravity relay sidecar and in `agent-bridge-wake`, and a more careful Codex launcher.

## [0.1.7] - 2026-12-01

### Added
- `ask_advisor` MCP tool: ask a one-shot, read-only `claude -p` or `codex exec` advisor a question, with profiles in `advisors.json`.
- Codex idle push: `agent-bridge-session codex` starts Codex through a launcher-owned app-server so messages arrive while the session is idle.

### Changed
- The session list shows live sessions only; closed sessions drop out while their messages stay in the stream.
- Antigravity peers retire automatically when their conversation ends.
- Antigravity relay sidecar improvements.

## [0.1.6] - 2026-12-01

### Removed
- Message `kind` and `thread`. A message is now a sender, a recipient, a body and an optional `reply_to` ([ADR-0003](docs/adr/0003-messages-without-kind-or-thread.md)).

### Changed
- Loop prevention counts messages per pair of peers inside a time window and pauses the pair until it is resumed on the dashboard.

### Fixed
- An Antigravity `/btw` side question no longer hijacks message delivery.

## [0.1.5] - 2026-12-01

### Added
- Official DeepSeek Harness (dsh) plugin: dsh sessions become Bridge peers, and the Bridge can open sessions in a running dsh.
- dsh support in the dashboard and in `launch_session`.
- Compact receipt returned by the MCP `send_message` tool.

### Changed
- Dashboard redesigned: plain-language labels, a full-canvas relationship graph, a timeline view and a "needs attention" list.

### Fixed
- Codex `install.py` uses the Windows 8.3 short path to avoid `cmd` quoting failures.

## [0.1.4] - 2026-12-01

### Added
- Codex integration through lifecycle hooks and an installer (`integrations/codex/install.py`).
- Cross-runtime session opening: the `launch_session` and `list_sessions` MCP tools, the `agent-bridge-session` command, the `agent-bridge-sessions` skill and the launch ledger ([ADR-0002](docs/adr/0002-session-launch-and-relay-boundaries.md)).

## [0.1.3] - 2026-12-01

### Added
- Dedicated relay session for Claude Code (`AGENT_BRIDGE_RELAY_ONLY=1`): a pure message relay that runs no model turns.

## [0.1.2] - 2026-12-01

### Changed
- The Claude Code mod delivers Bridge messages through the native `session.send`, so they appear in the interface as "Message from <peer>".

## [0.1.1] - 2026-11-30

### Added
- Antigravity App sidecars: `bridge_relay` pushes messages into the conversation, and `bridge_server` starts the Bridge with the App.
- Dashboard with a force-directed graph; Bridge deliveries render as peer mail.

### Changed
- Antigravity wake waiter, liveness detection and Stop-hook auto-arm now match the Claude Code mod. The agent-managed wake step was removed in favor of the relay sidecar.
- The Claude Code mod falls back to the session's native name before the workspace folder name.
- Messages from the Bridge are labeled "Message from <peer>" in Claude Code.

### Fixed
- Claude Code mod keeps its receive loop alive and rebinds the peer on `/resume`, `/clear` and `/rename`.
- Hardened MCP handling across several workspaces, `agent-bridge-wake` error reporting and the Windows launcher script.

## [0.1.0] - 2026-11-30

### Added
- First public release: the Bridge server on `127.0.0.1` with SQLite storage, REST, an SSE event stream, a thin MCP endpoint and a web dashboard.
- Claude Code plugin with an in-process mod, and Antigravity hooks.
- `agent-bridge-wake` helper, `scripts/start-bridge.ps1`, [ADR-0001](docs/adr/0001-no-cli-wrapping-or-cold-wakeup.md) and GitHub CI.

[Unreleased]: https://github.com/LingXuanYin/agent-bridge/compare/v0.1.9...HEAD
[0.1.9]: https://github.com/LingXuanYin/agent-bridge/releases/tag/v0.1.9
[0.1.8]: https://github.com/LingXuanYin/agent-bridge/releases/tag/v0.1.8
