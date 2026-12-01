# 0001: Native-First Delivery Without CLI Wrapping or Cold Session Wakeup

Status: accepted

The **Bridge** never spawns, backgrounds, or wraps host CLI processes (`claude -p --resume`, `claude --bg`, or third-party CLI harnesses) and never reads or writes host-internal IPC credentials (`messagingSocketPath`, `*.key`), because external CLI wrapping risks account suspension and violates host security boundaries. Instead, each runtime wakes and receives **Messages** strictly through its own native, sanctioned primitives.

*Amended 2026-12-01 (see [ADR-0002](0002-session-launch-and-relay-boundaries.md)): an explicit `ask_advisor` call may start one read-only advisor CLI process, not registered as a Peer and discarded when it answers.*

- Claude Code: an in-process mod (`integrations/claude-mod`) loaded by Claude Code itself. Its background receive loop long-polls the Bridge, submits received **Messages** into the running session as a prompt, and acks each one after the prompt is accepted. Its `session.send` hook (the `SendMessage` tool) routes sends to Bridge **Peers** through the Bridge. The mod runs no shell hooks and no helper process, and it does not edit `CLAUDE.md`. Separately, the Bridge reads Claude Code's native `sessions/*.json` registry read-only (whitelisted fields only) to show live sessions on the dashboard.
- Antigravity: native `hooks.json` lifecycle hooks (`SessionStart`, `PreInvocation`, `Stop`) inject pending **Messages** and register the **Peer**, a background wake waiter (`agent-bridge-wake`) that polls the Peer's wake file while the session is idle (superseded for the Antigravity App by the `bridge_relay` sidecar of [ADR-0002](0002-session-launch-and-relay-boundaries.md); it remains a manual helper), and a thin pass-through Streamable HTTP MCP facade (`/mcp`) only where the Antigravity command sandbox blocks direct localhost HTTP access.

## Consequences

- Offline **Peers** (with no open host window) are never auto-launched; their **Messages** remain durably `pending` in the **Bridge** and are highlighted on the Web dashboard for the human operator.
- A Claude session receives Bridge **Messages** only while its mod is loaded in that session; a session that has ended stops its receive loop.
- All layers (SQLite, REST/SSE, the mod, Hooks, Web dashboard, and the thin MCP facade) share one canonical flat JSON schema with zero unnecessary data transformation or intermediate protocol converters (specifically excluding stdio MCP Channels for MVP).
