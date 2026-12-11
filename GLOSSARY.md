# Agent Bridge

Machine-local messaging and observability infrastructure connecting autonomous coding assistants across workspaces without wrapping or hijacking their host CLIs.

## Language

**Bridge**:
The single machine-local messaging and observability backbone through which **Peers** discover each other, exchange **Messages**, and expose live status to a human operator.
_Avoid_: bus, hub, broker, server

**Peer**:
An addressable logical participant on the **Bridge** (for example `agy-myproject` or `claude-myproject`), identified by a stable logical name and bound at any moment to at most one active **Runtime Handle**.
_Avoid_: agent, session, bot, client

**Runtime Handle**:
The ephemeral host-CLI identifier currently attached to a **Peer** (such as an Antigravity `conversationId` or a Claude `session_id`), replaceable across restarts or context compactions without losing the **Peer**'s identity or unread **Messages**. While the holder is online, a different handle cannot register the same name unless it takes over (a same-process rebind) or asks for a derived name; the Bridge answers `409 peer_name_taken` instead of silently rebinding. When a **Peer** takes a new handle, the unacknowledged **Claims** of the old handle return to `pending` at once. A **Message** may be addressed to a handle instead of a **Peer** name; the **Bridge** resolves it to the **Peer** that holds it.
_Avoid_: session, conversation, instance

**Workspace**:
The local working directory in which a **Peer** is operating, carried as provenance metadata rather than a communication boundary.
_Avoid_: repo, project, directory

**Message**:
A single immutable communication record sent through the **Bridge** by a **Peer** or `human`, optionally pointing at the **Message** it answers (`reply_to`), with independent per-recipient delivery and acknowledgment state (`pending`, `delivered`, `acked`).
_Avoid_: event, packet, notification, prompt

**Pair**:
The two **Peers** of a conversation, unordered (a broadcast from X is the pair X and `*`). Loop prevention counts the **Messages** of a **Pair** within a time window; a **Pair** that exceeds the limit is paused until the human operator resumes it.
_Avoid_: thread, channel, room, topic, session

**Gateway**:
A dedicated Claude session that runs zero model turns, consumes all inbound native messages, and only forwards **Messages** to Claude sessions of the same **Integrity level**. Formerly called the relay (the Claude-side relay is renamed; the Antigravity `bridge_relay` sidecar keeps its name, it is the Antigravity App's push delivery and unrelated). It is started on demand by an ordinary session holding the **Launch lease**, not at boot; one started by hand works as well.
_Avoid_: relay (for the Claude side), forwarder

**Launch lease**:
The right, held by one Claude session per **Integrity level** for 90 s, to start the **Gateway** of that level. A session asks for it (`POST /api/gateways/ensure`) at registration and when it finds itself on the **Self-inject** path; the **Bridge** refuses while a gateway of the level is online or another session holds the lease. The lease ends when a gateway of that level registers or when it runs out. While it runs, the **Messages** of that level's Claude sessions stay pending instead of being **Self-injected**, so they go through the gateway once it is up.
_Avoid_: gateway lock

**Self-inject**:
Delivery where the receiving session's own waiter takes the **Message** and the plugin injects it into that session (`prompt.submit` when idle, `session.append` while a turn runs). It is the path whenever no same-level **Gateway** is available.
_Avoid_: direct delivery

**Claim**:
Taking a delivery from `pending` to `delivered` (by a waiter, a hook pull or a push) and opening its **Lease**. It counts one **Attempt**.
_Avoid_: lock, checkout

**Lease**:
The deadline (`lease_until`) by which a claimant must ack or **Nack** a claimed delivery. A delivery whose lease expires returns to `pending`. A claimant that is still working may renew it.
_Avoid_: timeout, ttl

**Nack**:
The claimant's explicit report that a claimed delivery was not delivered. The delivery returns to `pending` with a `last_error`, and the Bridge holds it back for 5 s, 15 s, 45 s, 2 min and then 5 min at most before offering it again. A nack may name the claim it is about (`attempt`); a late one for an older claim is ignored. A **Gateway** nack also blocks that gateway for that target for a while, so the target takes the next one itself.
_Avoid_: reject, fail

**Attempts**:
How many times a delivery has been **Claimed**. A nack or an expired lease at the attempt limit makes it a **Dead letter**. Delivery is at least once, so receivers deduplicate by message id.

**Dead letter**:
A delivery that exceeded the attempt limit, or an old unacked claim left from before leases existed. It is not delivered again and shows on the dashboard until a human requeues it (`POST /api/messages/{id}/requeue`, which resets attempts).
_Avoid_: failed, lost

**Integrity level**:
The mandatory label of a process (Windows `S-1-16-8192` medium, `S-1-16-12288` high; on POSIX `uid:<n>`), reported by each session as `meta.integrity`. Native messages cross only between sessions of the same level, so a **Gateway** serves only targets whose level equals its own; an unknown level means no gateway.
_Avoid_: privilege, admin

**Reply rerouting**:
When a model answers a **Gateway**'s forwarded message by replying to the gateway's address, the receiving plugin sends the reply to the **Bridge** addressed to the original sender (with `reply_to`) instead. If the sender cannot be determined it refuses and lists the candidates.

**Startup reclaim**:
On start, the **Bridge** settles claims left by its previous run: an expired lease is returned to `pending`, an unexpired one is kept, and a claim without a lease (from before 0.2.0) returns to `pending`, or becomes a **Dead letter** when older than 24 hours.
