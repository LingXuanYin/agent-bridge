"""SQLite schema and queries for the Agent Bridge.

`service.Bridge` owns the single connection and calls these methods from the event
loop thread only. The journal is WAL and foreign keys are enforced. Timestamps are
text supplied by the caller (`YYYY-MM-DDTHH:MM:SSZ`); message ordering uses the
SQLite rowid of `messages`, never the timestamp (two messages can share one second).
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS peers (
    peer          TEXT PRIMARY KEY,
    runtime       TEXT NOT NULL,
    handle        TEXT NOT NULL,
    workspace     TEXT NOT NULL,
    status        TEXT NOT NULL,
    pid           INTEGER,
    last_seen_at  TEXT NOT NULL,
    meta          TEXT NOT NULL DEFAULT '{}',
    status_at     TEXT                -- when `status` was last reported (register, status); NULL: use last_seen_at
);
CREATE TABLE IF NOT EXISTS messages (
    id             TEXT PRIMARY KEY,
    client_msg_id  TEXT,
    from_peer      TEXT NOT NULL,
    to_peer        TEXT NOT NULL,
    thread         TEXT NOT NULL,
    reply_to       TEXT,
    kind           TEXT NOT NULL,
    priority       TEXT NOT NULL,
    summary        TEXT NOT NULL,
    body           TEXT NOT NULL,
    refs           TEXT NOT NULL DEFAULT '[]',
    created_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS messages_idempotency
    ON messages (from_peer, client_msg_id) WHERE client_msg_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_thread ON messages (thread);
CREATE TABLE IF NOT EXISTS deliveries (
    message_id    TEXT NOT NULL REFERENCES messages (id),
    peer          TEXT NOT NULL,
    delivered_at  TEXT,               -- the current claim; NULL again once the claim is given back
    acked_at      TEXT,
    lease_until   TEXT,               -- the claim must be acked or nacked by then; NULL when not claimed
    attempts      INTEGER NOT NULL DEFAULT 0,  -- claims so far
    claimed_by    TEXT,               -- the claimer: the peer's handle, or "gw:<gateway peer>"
    last_error    TEXT,               -- reason of the last nack or expiry
    dead_at       TEXT,               -- dead letter: handed out by nothing until a person requeues it
    not_before    TEXT,               -- held back after a nack: pending, but handed out by nothing before this
    PRIMARY KEY (message_id, peer)
);
CREATE INDEX IF NOT EXISTS deliveries_peer ON deliveries (peer, delivered_at);
CREATE TABLE IF NOT EXISTS wake_seq (
    peer  TEXT PRIMARY KEY,
    seq   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS threads (
    thread             TEXT PRIMARY KEY,  -- pair key (peers sorted, joined by char 31); legacy rows: thr_ ids
    paused             INTEGER NOT NULL DEFAULT 0,
    paused_reason      TEXT,
    paused_at          TEXT,
    breaker_reset_at   TEXT,
    -- rowid high-water mark at the last resume; messages with a larger rowid are new
    breaker_reset_seq  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS launches (
    id               TEXT PRIMARY KEY,
    opened_at        TEXT NOT NULL,
    opened_by        TEXT NOT NULL,
    runtime          TEXT NOT NULL,
    peer             TEXT NOT NULL,
    cwd              TEXT NOT NULL,
    handle           TEXT,
    pid              INTEGER,
    status           TEXT NOT NULL,
    task_message_id  TEXT
);
CREATE TABLE IF NOT EXISTS gateway_leases (
    integrity   TEXT PRIMARY KEY,       -- the integrity level a gateway is being launched for: one lease per level
    holder      TEXT NOT NULL,          -- the peer that was allowed to launch it
    granted_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
"""

# Columns added after the first release. An older database gets them through ALTER TABLE at start
# (Store._migrate); a new one has them from SCHEMA. Both lists must stay the same.
_ADDED_COLUMNS = {
    "peers": (("status_at", "TEXT"),),
    "deliveries": (
        ("lease_until", "TEXT"),
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("claimed_by", "TEXT"),
        ("last_error", "TEXT"),
        ("dead_at", "TEXT"),
        ("not_before", "TEXT"),
    ),
}
# Indexes on added columns: created after the migration, because SCHEMA runs before the columns exist.
_LATE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS deliveries_lease ON deliveries (lease_until) WHERE lease_until IS NOT NULL",
)

# A delivery is in exactly one of pending / delivered / acked / dead (service._state_of: acked > dead > delivered).
_CLAIMED = "d.delivered_at IS NOT NULL AND d.acked_at IS NULL AND d.dead_at IS NULL"
_STATE_SQL = {
    "pending": "d.delivered_at IS NULL AND d.acked_at IS NULL AND d.dead_at IS NULL",
    "delivered": _CLAIMED,
    "acked": "d.acked_at IS NOT NULL",
    "dead": "d.dead_at IS NOT NULL AND d.acked_at IS NULL",
    "unacked": "d.acked_at IS NULL",
}


def _marks(count: int) -> str:
    return ",".join("?" * count)


class Store:
    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # The Bridge may be built on one thread and run on another; access is still serialized by the loop.
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add the columns an older database lacks. Idempotent: a column that is already there is left alone."""
        for table, columns in _ADDED_COLUMNS.items():
            have = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, definition in columns:
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        for statement in _LATE_INDEXES:
            self.conn.execute(statement)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    # -------------------------------------------------------- gateway leases
    def grant_gateway_lease(self, integrity: str, holder: str, now: str, expires_at: str) -> bool:
        """Take the launch lease of `integrity` for `holder`, in one statement: it is granted when nobody holds the
        level or the earlier lease ran out (expires_at <= now), and refused otherwise. True when granted."""
        cursor = self.conn.execute(
            "INSERT INTO gateway_leases (integrity, holder, granted_at, expires_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(integrity) DO UPDATE SET holder = excluded.holder, granted_at = excluded.granted_at, "
            "expires_at = excluded.expires_at WHERE gateway_leases.expires_at <= excluded.granted_at",
            (integrity, holder, now, expires_at),
        )
        return cursor.rowcount == 1

    def gateway_lease_until(self, integrity: str, now: str) -> str | None:
        """When the lease of `integrity` ends, or None when none is running."""
        row = self.conn.execute(
            "SELECT expires_at FROM gateway_leases WHERE integrity = ? AND expires_at > ?", (integrity, now)
        ).fetchone()
        return None if row is None else row[0]

    def clear_gateway_lease(self, integrity: str) -> None:
        self.conn.execute("DELETE FROM gateway_leases WHERE integrity = ?", (integrity,))

    # ----------------------------------------------------------------- peers
    def get_peer(self, peer: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM peers WHERE peer = ?", (peer,)).fetchone()

    def list_peers(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM peers ORDER BY peer").fetchall()

    def upsert_peer(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO peers (peer, runtime, handle, workspace, status, pid, last_seen_at, meta, status_at) "
            "VALUES (:peer, :runtime, :handle, :workspace, :status, :pid, :last_seen_at, :meta, :last_seen_at) "
            "ON CONFLICT(peer) DO UPDATE SET runtime = excluded.runtime, handle = excluded.handle, "
            "workspace = excluded.workspace, status = excluded.status, pid = excluded.pid, "
            "last_seen_at = excluded.last_seen_at, meta = excluded.meta, status_at = excluded.status_at",
            row,
        )

    def update_peer(self, peer: str, *, handle: str, workspace: str, status: str,
                    last_seen_at: str) -> None:
        self.conn.execute(
            "UPDATE peers SET handle = ?, workspace = ?, status = ?, last_seen_at = ?, status_at = ? WHERE peer = ?",
            (handle, workspace, status, last_seen_at, last_seen_at, peer),
        )

    def touch_peer(self, peer: str, at: str) -> None:
        """The Bridge heard from this peer (wait, pull, ack, nack, send): last_seen_at only, the status stays."""
        self.conn.execute("UPDATE peers SET last_seen_at = ? WHERE peer = ?", (at, peer))

    def next_wake_seq(self, peer: str) -> int:
        """Increment the peer's wake sequence in one statement and return the new value."""
        rows = self.conn.execute(
            "INSERT INTO wake_seq (peer, seq) VALUES (?, 1) "
            "ON CONFLICT(peer) DO UPDATE SET seq = seq + 1 RETURNING seq",
            (peer,),
        ).fetchall()  # fetch all rows so the statement completes and autocommits
        return int(rows[0][0])

    def current_wake_seq(self, peer: str) -> int:
        row = self.conn.execute("SELECT seq FROM wake_seq WHERE peer = ?", (peer,)).fetchone()
        return int(row[0]) if row is not None else 0

    def unread_count(self, peer: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM deliveries WHERE peer = ? AND acked_at IS NULL", (peer,)
        ).fetchone()
        return int(row[0])

    def direct_unread_count(self, peer: str) -> int:
        """Unread messages sent to this peer by name, broadcasts left out."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM deliveries d JOIN messages m ON m.id = d.message_id "
            "WHERE d.peer = ? AND d.acked_at IS NULL AND m.to_peer = ?", (peer, peer)
        ).fetchone()
        return int(row[0])

    # -------------------------------------------------------------- messages
    def insert_message(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO messages (id, client_msg_id, from_peer, to_peer, thread, reply_to, kind, "
            "priority, summary, body, refs, created_at) "
            "VALUES (:id, :client_msg_id, :from_peer, :to_peer, :thread, :reply_to, :kind, "
            ":priority, :summary, :body, :refs, :created_at)",
            row,
        )

    def get_message(self, message_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def find_by_client_id(self, from_peer: str, client_msg_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM messages WHERE from_peer = ? AND client_msg_id = ?",
            (from_peer, client_msg_id),
        ).fetchone()

    def messages_by_ids(self, ids: Sequence[str]) -> dict[str, sqlite3.Row]:
        if not ids:
            return {}
        rows = self.conn.execute(
            f"SELECT * FROM messages WHERE id IN ({_marks(len(ids))})", list(ids)
        ).fetchall()
        return {row["id"]: row for row in rows}

    def latest_message_ids(self, limit: int) -> list[str]:
        rows = self.conn.execute("SELECT id FROM messages ORDER BY rowid DESC LIMIT ?", (limit,))
        return [row[0] for row in rows]

    def snapshot_message_ids(self, recent_limit: int = 200, unacked_limit: int = 200) -> list[str]:
        """Latest `recent_limit` messages plus up to `unacked_limit` older messages that still have an unacked
        direct delivery to a registered peer or a delivered-unacked delivery, ordered oldest-first."""
        rows = self.conn.execute(
            "SELECT id FROM ("
            "  SELECT id, rowid FROM ("
            "    SELECT id, rowid FROM messages ORDER BY rowid DESC LIMIT ?"
            "  ) "
            "  UNION "
            "  SELECT id, rowid FROM ("
            "    SELECT m.id AS id, m.rowid AS rowid FROM messages m "
            "    WHERE EXISTS ("
            "      SELECT 1 FROM deliveries d "
            "      WHERE d.message_id = m.id AND d.acked_at IS NULL "
            "        AND (d.delivered_at IS NOT NULL "
            "             OR (m.to_peer != '*' AND EXISTS (SELECT 1 FROM peers p WHERE p.peer = d.peer)))"
            "    ) ORDER BY m.rowid DESC LIMIT ?"
            "  )"
            ") ORDER BY rowid ASC",
            (recent_limit, unacked_limit),
        ).fetchall()
        return [row[0] for row in rows]

    def max_rowid(self) -> int:
        return int(self.conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM messages").fetchone()[0])

    def select_message_ids(self, *, to: str | None, from_peer: str | None, peer: str | None,
                           state: str | None, limit: int, exclude_paused: bool,
                           exclude_held: str | None = None) -> list[str]:
        """exclude_held (a time stamp; needs `to`): leave out the messages whose delivery to `to` is pending but
        held back past that time (not_before, set by a nack), as a claim would."""
        clauses: list[str] = []
        params: list[Any] = []
        if to is not None:
            predicate = "d.peer = ?"
            params.append(to)
            if state is not None:
                predicate += " AND " + _STATE_SQL[state]
            clauses.append(f"EXISTS (SELECT 1 FROM deliveries d WHERE d.message_id = m.id AND {predicate})")
        if from_peer is not None:
            clauses.append("m.from_peer = ?")
            params.append(from_peer)
        if peer is not None:
            clauses.append("(m.from_peer = ? OR EXISTS (SELECT 1 FROM deliveries d "
                           "WHERE d.message_id = m.id AND d.peer = ?))")
            params.extend([peer, peer])
        if exclude_paused:
            clauses.append("NOT EXISTS (SELECT 1 FROM threads t WHERE t.thread = m.thread AND t.paused = 1)")
        if exclude_held is not None and to is not None:
            clauses.append("NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.message_id = m.id AND d.peer = ? "
                           f"AND {_STATE_SQL['pending']} AND d.not_before > ?)")
            params.extend([to, exclude_held])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self.conn.execute(f"SELECT m.id FROM messages m{where} ORDER BY m.rowid LIMIT ?", params)
        return [row[0] for row in rows.fetchall()]

    # ------------------------------------------------------------ deliveries
    def insert_delivery(self, message_id: str, peer: str) -> None:
        self.conn.execute("INSERT INTO deliveries (message_id, peer) VALUES (?, ?)", (message_id, peer))

    def get_delivery(self, message_id: str, peer: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM deliveries WHERE message_id = ? AND peer = ?", (message_id, peer)
        ).fetchone()

    def deliveries_for(self, ids: Sequence[str]) -> list[sqlite3.Row]:
        if not ids:
            return []
        return self.conn.execute(
            f"SELECT * FROM deliveries WHERE message_id IN ({_marks(len(ids))}) ORDER BY message_id, peer",
            list(ids),
        ).fetchall()

    def claim(self, message_id: str, peer: str, at: str, lease_until: str, claimed_by: str | None) -> bool:
        """Claim a pending delivery: delivered now, a lease, one more attempt, and the last error forgotten.
        One held back past `at` (not_before) is not claimed."""
        cur = self.conn.execute(
            "UPDATE deliveries SET delivered_at = ?, lease_until = ?, attempts = attempts + 1, claimed_by = ?, "
            "last_error = NULL, not_before = NULL WHERE message_id = ? AND peer = ? "
            "AND delivered_at IS NULL AND acked_at IS NULL AND dead_at IS NULL "
            "AND (not_before IS NULL OR not_before <= ?)",
            (at, lease_until, claimed_by, message_id, peer, at),
        )
        return cur.rowcount == 1

    def renew(self, message_id: str, peer: str, lease_until: str) -> bool:
        """Move the lease of a claimed, unacked delivery to `lease_until`, when that is later than it has now."""
        cur = self.conn.execute(
            "UPDATE deliveries SET lease_until = ? WHERE message_id = ? AND peer = ? "
            "AND delivered_at IS NOT NULL AND acked_at IS NULL AND dead_at IS NULL "
            "AND (lease_until IS NULL OR lease_until < ?)",
            (lease_until, message_id, peer, lease_until),
        )
        return cur.rowcount == 1

    def release(self, message_id: str, peer: str, *, error: str | None = None, dead_at: str | None = None,
                keep_error: bool = False, not_before: str | None = None) -> bool:
        """Give a claimed, unacked delivery back: pending again, or a dead letter when dead_at is given.
        `error` becomes last_error, unless keep_error (a give-back that is not a failure) leaves it as it is.
        `not_before`: the delivery is pending but handed out by nothing before that time (the backoff of a nack)."""
        cur = self.conn.execute(
            "UPDATE deliveries SET delivered_at = NULL, lease_until = NULL, claimed_by = NULL, dead_at = ?, "
            "not_before = ?, last_error = CASE WHEN ? THEN last_error ELSE ? END "
            "WHERE message_id = ? AND peer = ? "
            "AND delivered_at IS NOT NULL AND acked_at IS NULL AND dead_at IS NULL",
            (dead_at, not_before, 1 if keep_error else 0, error, message_id, peer),
        )
        return cur.rowcount == 1

    def requeue(self, message_id: str, peer: str) -> bool:
        """An unacked delivery (claimed, dead or pending) starts over: pending, no attempts, no error."""
        cur = self.conn.execute(
            "UPDATE deliveries SET delivered_at = NULL, lease_until = NULL, claimed_by = NULL, dead_at = NULL, "
            "last_error = NULL, not_before = NULL, attempts = 0 WHERE message_id = ? AND peer = ? AND acked_at IS NULL",
            (message_id, peer),
        )
        return cur.rowcount == 1

    def set_attempts(self, message_id: str, peer: str, attempts: int) -> None:
        self.conn.execute("UPDATE deliveries SET attempts = ? WHERE message_id = ? AND peer = ?",
                          (attempts, message_id, peer))

    def claimed_deliveries(self) -> list[sqlite3.Row]:
        """Every claimed, unacked delivery (the startup reclaim looks at each one)."""
        return self.conn.execute(
            f"SELECT d.* FROM deliveries d WHERE {_CLAIMED} ORDER BY d.rowid"
        ).fetchall()

    def expired_deliveries(self, now: str) -> list[sqlite3.Row]:
        """Claimed, unacked deliveries whose lease ended before `now` (the stamps compare as text)."""
        return self.conn.execute(
            f"SELECT d.* FROM deliveries d WHERE {_CLAIMED} AND d.lease_until IS NOT NULL AND d.lease_until < ? "
            "ORDER BY d.rowid",
            (now,),
        ).fetchall()

    def deliveries_claimed_by(self, claimed_by: str, peer: str | None = None) -> list[sqlite3.Row]:
        """Claimed, unacked deliveries held by `claimed_by`; with `peer`, only that recipient's."""
        sql = f"SELECT d.* FROM deliveries d WHERE {_CLAIMED} AND d.claimed_by = ?"
        params: list[Any] = [claimed_by]
        if peer is not None:
            sql += " AND d.peer = ?"
            params.append(peer)
        return self.conn.execute(sql + " ORDER BY d.rowid", params).fetchall()

    def ack(self, message_id: str, peer: str, at: str) -> None:
        self.conn.execute(
            "UPDATE deliveries SET acked_at = ?, delivered_at = COALESCE(delivered_at, ?), lease_until = NULL "
            "WHERE message_id = ? AND peer = ? AND acked_at IS NULL",
            (at, at, message_id, peer),
        )

    def pending_message_ids(self, peer: str, now: str | None = None) -> list[str]:
        """The peer's pending deliveries on pairs that are not paused, oldest first. With `now`, only those that
        may be handed out at that time: one held back by a nack (not_before later than `now`) is left out."""
        held = "" if now is None else " AND (d.not_before IS NULL OR d.not_before <= ?)"
        rows = self.conn.execute(
            "SELECT m.id FROM deliveries d "
            "JOIN messages m ON m.id = d.message_id "
            "JOIN threads t ON t.thread = m.thread "
            f"WHERE d.peer = ? AND d.delivered_at IS NULL AND d.dead_at IS NULL AND t.paused = 0{held} "
            "ORDER BY m.rowid",
            (peer,) if now is None else (peer, now),
        ).fetchall()
        return [row[0] for row in rows]

    def next_not_before(self, now: str, peer: str | None = None) -> str | None:
        """The earliest time a pending delivery held back past `now` may be handed out again (of `peer`, or of
        anyone), or None when nothing is held back."""
        sql = (f"SELECT MIN(d.not_before) FROM deliveries d WHERE {_STATE_SQL['pending']} AND d.not_before > ?")
        params: list[Any] = [now]
        if peer is not None:
            sql += " AND d.peer = ?"
            params.append(peer)
        return self.conn.execute(sql, params).fetchone()[0]

    def pending_on_pair(self, pair: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT d.peer AS peer, m.id AS message_id FROM deliveries d "
            "JOIN messages m ON m.id = d.message_id "
            "WHERE m.thread = ? AND d.delivered_at IS NULL AND d.dead_at IS NULL ORDER BY m.rowid",
            (pair,),
        ).fetchall()

    # ----------------------------------------------------------------- pauses
    # The threads table is the pause table: its key is a pair key (service._pair_key), or a legacy thr_ id.
    def ensure_thread(self, key: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO threads (thread) VALUES (?)", (key,))

    def thread_state(self, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM threads WHERE thread = ?", (key,)).fetchone()

    def paused_pairs(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM threads WHERE paused = 1 ORDER BY paused_at, thread"
        ).fetchall()

    def unpause_legacy_threads(self) -> None:
        """Un-pause the paused rows whose key is not a pair key (no char 31): pauses from before pair keys."""
        self.conn.execute(
            "UPDATE threads SET paused = 0, paused_reason = NULL, paused_at = NULL "
            "WHERE paused = 1 AND instr(thread, char(31)) = 0"
        )

    def set_paused(self, key: str, at: str, reason: str) -> None:
        self.conn.execute(
            "UPDATE threads SET paused = 1, paused_reason = ?, paused_at = ? WHERE thread = ?",
            (reason, at, key),
        )

    def clear_pause(self, key: str, at: str, reset_seq: int) -> None:
        self.conn.execute(
            "UPDATE threads SET paused = 0, paused_reason = NULL, paused_at = NULL, "
            "breaker_reset_at = ?, breaker_reset_seq = ? WHERE thread = ?",
            (at, reset_seq, key),
        )

    def count_window(self, key: str, after_seq: int, since: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE thread = ? AND from_peer != 'human' AND kind != 'observed' "
            "AND rowid > ? AND created_at >= ?",
            (key, after_seq, since),
        ).fetchone()
        return int(row[0])

    # -------------------------------------------------------------- launches
    def insert_launch(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO launches (id, opened_at, opened_by, runtime, peer, cwd, handle, pid, status, "
            "task_message_id) VALUES (:id, :opened_at, :opened_by, :runtime, :peer, :cwd, :handle, :pid, "
            ":status, :task_message_id)",
            row,
        )

    def get_launch(self, launch_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM launches WHERE id = ?", (launch_id,)).fetchone()

    def update_launch(self, launch_id: str, *, handle: str | None, pid: int | None,
                      status: str | None, task_message_id: str | None = None) -> None:
        """A None argument leaves that column as it is."""
        self.conn.execute(
            "UPDATE launches SET handle = COALESCE(?, handle), pid = COALESCE(?, pid), "
            "status = COALESCE(?, status), task_message_id = COALESCE(?, task_message_id) WHERE id = ?",
            (handle, pid, status, task_message_id, launch_id),
        )

    def list_launches(self, opened_by: str | None, runtime: str | None) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if opened_by is not None:
            clauses.append("opened_by = ?")
            params.append(opened_by)
        if runtime is not None:
            clauses.append("runtime = ?")
            params.append(runtime)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # rowid, not opened_at: timestamps only have whole seconds, so two launches can share one
        return self.conn.execute(f"SELECT * FROM launches{where} ORDER BY rowid DESC", params).fetchall()

    # ----------------------------------------------------------------- stats
    def stats_counts(self) -> dict[str, Any]:
        """Database-wide COUNT(*) figures for Bridge.stats(). The delivery states use the
        same predicates as the message filters (_STATE_SQL)."""
        def count(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()[0])

        return {
            "total_messages": count("SELECT COUNT(*) FROM messages"),
            "paused_pairs": count("SELECT COUNT(*) FROM threads WHERE paused = 1"),
            "deliveries": {
                state: count(f"SELECT COUNT(*) FROM deliveries d WHERE {_STATE_SQL[state]}")
                for state in ("pending", "delivered", "acked", "dead")
            },
        }
