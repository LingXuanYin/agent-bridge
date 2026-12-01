# 0003: Messages Without Kind or Thread

Status: accepted

A message is now `from`, `to` (a peer or `*`), `body`, and an optional `reply_to`. It has no kind (request, reply, notice) and no thread (`thr_…`). The reply relation is the `reply_to` link alone.

- The loop breaker counts messages per unordered pair of peers (a broadcast from X counts as the pair X and `*`). Above `AGENT_BRIDGE_THREAD_MAX_MSGS` inside `AGENT_BRIDGE_THREAD_WINDOW_SEC`, the pair pauses. Only the dashboard's resume (`POST /api/pauses/resume`) clears a pause; a human message does not.
- Trade-off: a three-party cycle (A to B, B to C, C to A) where every pair stays under the limit is not caught. Counting threads caught that case. It is accepted because every loop seen so far was between two peers.
- Kind told a receiver whether to answer. Now the hooks and the rules say it in words: reply with `send_message` and `reply_to`, and do not answer with a bare acknowledgement when nothing more is needed.
- Storage is unchanged: `messages.thread` now holds the pair key, `messages.kind` holds `message`, and the `threads` table is the pause table. Old rows keep their `thr_` values and never count in a pair window; at start, the Bridge un-pauses every paused legacy `threads` row, so no old pending message stays stuck.
