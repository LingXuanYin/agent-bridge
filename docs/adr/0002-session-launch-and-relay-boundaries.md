# 0002: Session Launch and Relay Boundaries

Status: accepted
Amends: [0001](0001-no-cli-wrapping-or-cold-wakeup.md)

ADR-0001 forbade the **Bridge** from spawning or wrapping host CLIs and from waking offline sessions. Three things have since needed a precise boundary: agents opening sessions for other agents, a session that only forwards messages, and new runtimes (Codex) whose only push channels are hooks or host APIs. These invariants replace the absolute wording of ADR-0001 where they differ:

1. **Deliver only to a registered, live Peer.** The Bridge, a relay or a sidecar never starts, resumes or wakes a session that is not running. Messages to an offline Peer stay `pending` and show on the dashboard.
2. **A session is opened explicitly, as a new, visible, interactive session.** A person or an agent may open one through the `agent-bridge-session` script (run in the opener's own shell) or a host's public API (for Antigravity, its App's conversation service through the plugin sidecar). The Bridge process itself never spawns a host CLI (except the advisor exception recorded below). A launched session carries no task in its first prompt; the task arrives as a Bridge message from the opener, so the new session never mistakes the opener for its human. Where a host creates or wakes its session only on a first prompt (Codex and Antigravity App), that prompt is a fixed, neutral opening line that names the opener; the task still comes as a Bridge message.
3. **Only public host interfaces and credentials the host gives this process.** Host CLIs and documented APIs (`agentapi`, the App conversation service, `codex queue`, hooks, plugin hooks), and credentials the host injected into this process's environment. One addition: a session opened by `agent-bridge-session` gets the user's own persistent environment (Windows registry) back where the opener's tool subprocess lost it, because Claude Code strips its login token from tool subprocesses and a new session would otherwise start logged out. Never another process's or the disk's internal IPC keys or sockets (`messagingSocketPath`, `*.key`, Codex's app-server control socket).

No headless wrapping drives a model turn: `claude -p`, `claude --bg`, `codex exec` and similar are not used to run turns on a Peer's behalf.

*Amended 2026-12-01 (the "never spawns a host CLI" sentence in rule 2, and the paragraph above):* one exception. An explicit `ask_advisor` call may start a one-shot, read-only advisor process (`claude -p`, `codex exec` or `agy`, with the read-only flags the advisor module passes). It is not registered as a Peer, gets no Bridge tools, and is discarded when it answers. Delivery to interactive sessions still never starts, resumes or drives them headlessly, and offline sessions are never woken.

## Exceptions and changes recorded here

- **Dedicated relay session** (`agent-bridge-relay`, mod 0.1.3): a Claude session that runs zero model turns and only forwards Bridge messages to other live Claude sessions with `$.session.send`. How it is hosted (its launch mode) is still open; the earlier headless `claude -p` test conflicts with the rule above and is not adopted by this ADR.
- **Antigravity App**: the plugin sidecar `bridge_relay` (push with `agentapi send-message`) replaced the agent-run `agent-bridge-wake` waiter of ADR-0001.
- **DeepSeek Harness (dsh)**: a native plugin (`integrations/dsh/`, package name `agent-bridge-dsh`, installed from a local path) that pushes Bridge messages through dsh's public agent API (`agent.followup`) and mounts the Bridge's MCP tools through `ctx.mcpManager`. A session is opened only by a running dsh, through its public `ctx.agents.create`, when the Bridge asks: a dsh process with the plugin is a launcher host, polled over `GET /api/dsh/launcher/wait` and answering on `POST /api/dsh/launcher/result`. The host is not a Peer and is kept only in memory. There is no cold start: when no dsh has polled within 30 s the launch fails with `dsh_unavailable` (503), and the Bridge never starts dsh.
- **Codex**: lifecycle hooks (`SessionStart`, `UserPromptSubmit`, `Stop` in the user's `~/.codex/hooks.json`), and for a session started by `agent-bridge-session codex` also a push: the Bridge runs `codex queue` against that session's app-server, which the launcher starts for that run behind a token and stops when the session ends (a guard process stops it if the launcher dies first), so an idle session receives a message as a new turn. Codex started without the launcher keeps the hooks only: an idle session receives its messages at its next turn.

## Consequences

- Sessions opened by a script inherit the opener's Windows integrity level. An elevated session and a non-elevated one cannot message each other natively, which limits Claude-to-Claude relaying across levels.
- The launch ledger records who opened which session (opener, runtime, peer, handle, pid, cwd) so that sessions can be found and closed later.
