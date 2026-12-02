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
    meta          TEXT NOT NULL DEFAULT '{}'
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
    delivered_at  TEXT,
    acked_at      TEXT,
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
"""

_STATE_SQL = {
    "pending": "d.delivered_at IS NULL",
    "delivered": "d.delivered_at IS NOT NULL AND d.acked_at IS NULL",
    "acked": "d.acked_at IS NOT NULL",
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

    # ----------------------------------------------------------------- peers
    def get_peer(self, peer: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM peers WHERE peer = ?", (peer,)).fetchone()

    def list_peers(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM peers ORDER BY peer").fetchall()

    def upsert_peer(self, row: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO peers (peer, runtime, handle, workspace, status, pid, last_seen_at, meta) "
            "VALUES (:peer, :runtime, :handle, :workspace, :status, :pid, :last_seen_at, :meta) "
            "ON CONFLICT(peer) DO UPDATE SET runtime = excluded.runtime, handle = excluded.handle, "
            "workspace = excluded.workspace, status = excluded.status, pid = excluded.pid, "
            "last_seen_at = excluded.last_seen_at, meta = excluded.meta",
            row,
        )

    def update_peer(self, peer: str, *, handle: str, workspace: str, status: str,
                    last_seen_at: str) -> None:
        self.conn.execute(
            "UPDATE peers SET handle = ?, workspace = ?, status = ?, last_seen_at = ? WHERE peer = ?",
            (handle, workspace, status, last_seen_at, peer),
        )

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
                           state: str | None, limit: int, exclude_paused: bool) -> list[str]:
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

    def mark_delivered(self, message_id: str, peer: str, at: str) -> bool:
        cur = self.conn.execute(
            "UPDATE deliveries SET delivered_at = ? WHERE message_id = ? AND peer = ? AND delivered_at IS NULL",
            (at, message_id, peer),
        )
        return cur.rowcount == 1

    def unmark_delivered(self, message_id: str, peer: str) -> bool:
        """Undo a claim made by mark_delivered for a delivery that was not handed over: pending again."""
        cur = self.conn.execute(
            "UPDATE deliveries SET delivered_at = NULL WHERE message_id = ? AND peer = ? "
            "AND delivered_at IS NOT NULL AND acked_at IS NULL",
            (message_id, peer),
        )
        return cur.rowcount == 1

    def ack(self, message_id: str, peer: str, at: str) -> None:
        self.conn.execute(
            "UPDATE deliveries SET acked_at = ?, delivered_at = COALESCE(delivered_at, ?) "
            "WHERE message_id = ? AND peer = ? AND acked_at IS NULL",
            (at, at, message_id, peer),
        )

    def pending_message_ids(self, peer: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT m.id FROM deliveries d "
            "JOIN messages m ON m.id = d.message_id "
            "JOIN threads t ON t.thread = m.thread "
            "WHERE d.peer = ? AND d.delivered_at IS NULL AND t.paused = 0 ORDER BY m.rowid",
            (peer,),
        ).fetchall()
        return [row[0] for row in rows]

    def pending_on_pair(self, pair: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT d.peer AS peer, m.id AS message_id FROM deliveries d "
            "JOIN messages m ON m.id = d.message_id "
            "WHERE m.thread = ? AND d.delivered_at IS NULL ORDER BY m.rowid",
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
                for state in ("pending", "delivered", "acked")
            },
        }
