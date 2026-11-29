# Agent Bridge

Machine-local messaging and observability infrastructure connecting autonomous coding assistants across workspaces without wrapping or hijacking their host CLIs.

## Language

**Bridge**:
The single machine-local messaging and observability backbone through which **Peers** discover each other, exchange **Messages**, and expose live status to a human operator.
_Avoid_: bus, hub, broker, server

**Peer**:
An addressable logical participant on the **Bridge** (for example `agy-lead` or `claude-assistant`), identified by a stable logical name and bound at any moment to at most one active **Runtime Handle**.
_Avoid_: agent, session, bot, client

**Runtime Handle**:
The ephemeral host-CLI identifier currently attached to a **Peer** (such as an Antigravity `conversationId` or a Claude `session_id`), replaceable across restarts or context compactions without losing the **Peer**'s identity or unread **Messages**.
_Avoid_: session, conversation, instance

**Workspace**:
The local working directory in which a **Peer** is operating, carried as provenance metadata rather than a communication boundary.
_Avoid_: repo, project, directory

**Message**:
A single immutable communication record sent through the **Bridge** by a **Peer** or `human`, classified as `request`, `reply`, or `notice`, with independent per-recipient delivery and acknowledgment state (`pending`, `delivered`, `acked`).
_Avoid_: event, packet, notification, prompt

**Thread**:
A logical conversation chain grouping related **Messages** under one stable identifier so **Peers** and the human operator can track a topic and enforce loop-prevention limits.
_Avoid_: channel, room, topic, session
