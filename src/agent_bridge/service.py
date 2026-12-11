"""Canonical business logic for the Agent Bridge.

This module is the single seam every surface calls: REST (`api.py`), SSE, and the
thin MCP facade (`mcp_server.py`). Every function returns plain JSON-able dicts in
the canonical flat schema (peers, messages, deliveries, launches); surfaces
pass them through verbatim, never renaming fields.

Concurrency model: one asyncio event loop, one `Bridge` instance, one SQLite
connection used only from the loop thread (all SQL calls are short and sync).
Waiters are asyncio futures held in memory, one per peer.

The reasoning behind each rule is in the comment next to it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import inspect
import json
import locale
import logging
import math
import os
import re
import secrets
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal, get_args
from urllib.parse import urlsplit

from . import claude_sessions, codex_push, db

Runtime = Literal["antigravity", "claude", "codex", "dsh", "human", "other"]
Status = Literal["busy", "idle", "offline"]
Priority = Literal["normal", "urgent"]
StateFilter = Literal["pending", "delivered", "acked", "unacked", "dead"]
LaunchStatus = Literal["launched", "registered", "timeout", "failed"]

BODY_MAX_BYTES = 32768
SUMMARY_MAX = 200
SUMMARY_AUTO_MAX = 120

RUNTIMES: tuple[str, ...] = get_args(Runtime)
STATUSES: tuple[str, ...] = get_args(Status)
PRIORITIES: tuple[str, ...] = get_args(Priority)
STATE_FILTERS: tuple[str, ...] = get_args(StateFilter)
LAUNCH_STATUSES: tuple[str, ...] = get_args(LaunchStatus)
PAUSE_REASON = "rate_limit_exceeded"
# A pair key joins the two peer names, sorted, with this control character (peer names never contain one).
PAIR_SEP = "\x1f"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_UNSAFE_PEER_CHARS = frozenset('\\/:*?"<>|')
_WINDOWS_DEVICE_NAMES = frozenset(
    ["con", "prn", "aux", "nul"]
    + [f"com{i}" for i in range(1, 10)]
    + [f"lpt{i}" for i in range(1, 10)]
    + ["com¹", "com²", "com³", "lpt¹", "lpt²", "lpt³"]
)
# Wake-file replace retries while a reader holds the file (a reader without FILE_SHARE_DELETE
# makes os.replace fail with WinError 5). 25 x 20 ms is about half a second.
WAKE_REPLACE_ATTEMPTS = 25
WAKE_REPLACE_DELAY = 0.02
# Antigravity App conversation service (ADR 0002): the App's public ConnectRPC endpoint, reached with the
# address and CSRF token the App injected into this sidecar's environment.
ANTIGRAVITY_CREATE_PATH = "/product.v1.ConversationService/CreateConversation"
ANTIGRAVITY_CONNECT_TIMEOUT = 15
# DeepSeek Harness launcher (ADR 0002): a dsh process with the agent-bridge-dsh plugin long-polls the Bridge
# for launch requests and answers with the session it opened. Nothing is stored; a restart forgets it all.
DSH_LAUNCH_TIMEOUT = 30  # seconds a launch waits for the host's answer
DSH_HOST_STALE_SEC = 30  # a host with no open long-poll stays available this long after its last poll
HOLDER_SILENT_SEC = 12 * 3600  # a non-Claude peer silent this long no longer holds its derived name
DSH_DISCONNECT_CHECK_SEC = 1.0  # how often an idle launcher long-poll checks that its dsh is still connected
# Delivery leases (see Bridge._claim): a request may ask for its own lease, kept within these bounds.
LEASE_MIN_SEC = 30
LEASE_MAX_SEC = 3600
# A nacked delivery is held back nack_backoff_sec times these, one step per claim already made (see _backoff_seconds).
BACKOFF_STEPS = (1, 3, 9, 24, 60)
LAST_ERROR_MAX_BYTES = 500  # a nack reason is cut to this many UTF-8 bytes
EXPIRED_REASON = "lease expired"
LEGACY_REASON = "legacy unacked"
REBOUND_REASON = "peer rebound to a new handle"
# A gateway is a Claude session that runs no model turn and only forwards Bridge messages natively to Claude
# sessions of its own integrity level (ADR 0002). It is known by meta.role, never by its name; "relay" is the
# role's old name.
GATEWAY_ROLES = ("gateway", "relay")
GATEWAY_CLAIM_PREFIX = "gw:"  # claimed_by of a delivery a gateway took: "gw:<gateway peer name>"
# The default gateway name is agent-bridge-gateway-<level>, one per integrity level. The Claude mod spells it the
# same way (hooks/index.ts gatewayName); ensure_gateway answers with it.
GATEWAY_NAME_PREFIX = "agent-bridge-gateway"
INTEGRITY_LEVELS = {"4096": "low", "8192": "medium", "8448": "medium-plus", "12288": "high", "16384": "system"}
_log = logging.getLogger(__name__)

# Runtime text in English or Chinese (see lang()). The envelope, ids and error detail strings never change.
TEXT = {
    "en": {
        "opening": "[agent-bridge] This session was opened by {opened_by} through Agent Bridge, with peer name {peer} "
                   "and working directory {cwd}. This line is not typed by the user. The task arrives as a Bridge "
                   "message; when it does, handle it in this working directory and reply to the sender with send_message.",
    },
    "zh": {
        "opening": "[agent-bridge] 本会话由 {opened_by} 经 Agent Bridge 开启，Peer 名 {peer}，工作目录 {cwd}。"
                   "这一句不是用户本人输入的；任务会以 Bridge 消息送达，收到后在这个工作目录里处理，并用 send_message 回复发件人。",
    },
}


def lang() -> str:
    """"zh" or "en": AGENT_BRIDGE_LANG when set (starts with zh or en, regional forms like zh-CN accepted; any other value falls through), else the OS
    locale (zh when it starts with zh, on Windows also LANG_CHINESE as the UI language). Never raises."""
    value = os.environ.get("AGENT_BRIDGE_LANG", "").strip().lower()
    if value.startswith("zh"):
        return "zh"
    if value.startswith("en"):
        return "en"
    try:
        name = locale.getlocale()[0] or ""
    except Exception:
        name = ""
    if name.lower().startswith("zh"):
        return "zh"
    ui = _windows_ui_language()
    return "zh" if ui is not None and (ui & 0x3FF) == 0x04 else "en"  # 0x04 = primary language id of Chinese


def _windows_ui_language():
    """The Windows UI language id (LANGID), or None off Windows or when it cannot be read."""
    if os.name != "nt":
        return None
    try:
        import ctypes  # only on this fallback path
        return ctypes.windll.kernel32.GetUserDefaultUILanguage()
    except Exception:
        return None


class BridgeError(Exception):
    """Raised for client errors. `status` is the HTTP status the REST layer returns,
    `code` a stable machine string, e.g. ("body_too_large", 413)."""

    def __init__(self, code: str, status: int, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail or code


# Error codes used (code -> HTTP status):
#   invalid_argument        400  missing/invalid field, bad enum value, bad limit
#   body_too_large          413  body > 32768 UTF-8 bytes
#   summary_too_long        400  summary > 200 chars
#   message_not_found       404
#   peer_not_registered     409  wait() on a peer that never registered
#   peer_name_taken         409  register_peer(): the name is held by another handle that is online; detail is
#                                the JSON text {"holder_handle": ..., "status": "busy"|"idle"}
#   already_acked           409  requeue_message() on a delivery that was acked
#   launch_not_found        404  update_launch() on an unknown launch id
#   peer_online             409  launch_antigravity() / launch_dsh() / launch_session (MCP) for a peer name that is online now
#   antigravity_unavailable 503  launch_antigravity() when the Bridge is not the Antigravity App sidecar
#   antigravity_launch_failed 502  CreateConversation failed, or its answer had no conversation id
#   dsh_unavailable         503  launch_dsh() when no dsh process with the agent-bridge-dsh plugin polled recently
#   dsh_launch_failed       502  launch_dsh(): the dsh host answered ok:false, or did not answer within 30 s


@dataclass
class Settings:
    db_path: str                      # AGENT_BRIDGE_DB, default ~/.agent-bridge/bridge.db
    wake_dir: str                     # default <dir of db>\wake
    claude_dirs: list[str]            # AGENT_BRIDGE_CLAUDE_DIRS (os.pathsep-separated)
    offline_sec: int = 180            # AGENT_BRIDGE_OFFLINE_SEC
    thread_max_msgs: int = 12         # AGENT_BRIDGE_THREAD_MAX_MSGS: per peer pair (see send_message)
    thread_window_sec: int = 120      # AGENT_BRIDGE_THREAD_WINDOW_SEC: the per-pair window in seconds
    wait_max_sec: int = 600           # cap for wait(timeout)
    lease_sec: int = 300              # AGENT_BRIDGE_LEASE_SEC: a claim must be acked or nacked within this
    max_attempts: int = 8             # AGENT_BRIDGE_MAX_ATTEMPTS: a failure at this many claims makes a dead letter
    relay_block_sec: int = 600        # AGENT_BRIDGE_RELAY_BLOCK_SEC: a gateway that nacked a target is not used for it this long
    gateway_lease_sec: int = 90       # AGENT_BRIDGE_GATEWAY_LEASE_SEC: the session allowed to launch a gateway has this long
    legacy_dead_sec: int = 86400     # AGENT_BRIDGE_LEGACY_DEAD_SEC: at start, a lease-less claim older than this is dead
    reaper_interval_sec: float = 15   # AGENT_BRIDGE_REAPER_SEC: how often expired leases are reclaimed in the background
    nack_backoff_sec: float = 5       # a nacked delivery is held back this long after its 1st claim (BACKOFF_STEPS)
    nack_backoff_max_sec: float = 300  # the longest a nacked delivery is held back


# ------------------------------------------------------------------ helpers
def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(TIMESTAMP_FORMAT)


def _parse_stamp(text: str) -> datetime:
    return datetime.strptime(text, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)


def _age_seconds(now: str, earlier: str) -> float:
    return (_parse_stamp(now) - _parse_stamp(earlier)).total_seconds()


def _invalid(detail: str) -> BridgeError:
    return BridgeError("invalid_argument", 400, detail)


def _utf8_len(value: str, name: str) -> int:
    """UTF-8 byte length of a free-text value. A lone surrogate cannot be encoded; that is
    the caller's mistake (400), not a server fault."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise _invalid(f"{name} must be valid UTF-8 (lone surrogates are not allowed)") from None


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid(f"{name} must be a non-empty string")
    _utf8_len(value, name)
    return value


def _meta_json(meta: Any) -> str:
    try:
        text = json.dumps(meta, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:  # a value JSON cannot represent, NaN/Infinity, or a cycle
        raise _invalid(f"meta must be JSON-serialisable: {exc}") from None
    _utf8_len(text, "meta")
    return text


def _choice(value: Any, name: str, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise _invalid(f"{name} must be one of: {', '.join(choices)}")
    return value


def _peer_name(value: Any, name: str = "peer") -> str:
    """Peer names become wake-file names, so path separators and other unsafe characters
    are rejected here, before any path is built."""
    text = _text(value, name)
    if text in (".", "..") or any(ch in _UNSAFE_PEER_CHARS or ord(ch) < 32 for ch in text):
        raise _invalid(f"{name} {text!r} contains characters that are not allowed in a peer name")
    # Windows reserves these names with or without an extension, in any case, and ignores trailing spaces.
    if text.split(".", 1)[0].strip(" ").lower() in _WINDOWS_DEVICE_NAMES:
        raise _invalid(f"{name} {text!r} is a reserved Windows device name")
    return text


def _workspace(value: Any) -> str:
    if not isinstance(value, str):
        raise _invalid("workspace must be a string")
    _utf8_len(value, "workspace")
    return value


def _workspace_key(value: str) -> str:
    """Workspace folders compare equal after normalising: backslashes become slashes, a trailing
    slash is dropped (a bare "/" stays), and case is ignored (casefold)."""
    key = value.replace("\\", "/")
    return (key.rstrip("/") or key).casefold()


def _pid(value: Any) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
        raise _invalid("pid must be an integer")
    if value is not None and not (0 < value < 2**31):
        raise _invalid("pid out of range")


def _auto_summary(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:SUMMARY_AUTO_MAX]
    return ""


def _state_of(delivered_at: str | None, acked_at: str | None, dead_at: str | None = None) -> str:
    if acked_at is not None:
        return "acked"
    if dead_at is not None:
        return "dead"
    if delivered_at is not None:
        return "delivered"
    return "pending"


def _cut_utf8(text: str, limit: int) -> str:
    """`text` cut to at most `limit` UTF-8 bytes, never in the middle of a character."""
    raw = text.encode("utf-8", "replace")
    return text if len(raw) <= limit else raw[:limit].decode("utf-8", "ignore")


def _meta_of(row: Any) -> dict:
    meta = json.loads(row["meta"])
    return meta if isinstance(meta, dict) else {}


def _is_gateway(meta: dict) -> bool:
    return meta.get("role") in GATEWAY_ROLES


def gateway_name(integrity: str) -> str:
    """The default peer name of the gateway of an integrity level: agent-bridge-gateway-medium or -high (Windows
    mandatory labels), -il<rid> for another label, -uid1000 for "uid:1000"."""
    match = re.fullmatch(r"S-1-16-(\d+)", integrity)
    if match is not None:
        return f"{GATEWAY_NAME_PREFIX}-{INTEGRITY_LEVELS.get(match.group(1), 'il' + match.group(1))}"
    return f"{GATEWAY_NAME_PREFIX}-{re.sub('[^0-9a-zA-Z]+', '', integrity)}"


def _pair_key(a: str, b: str) -> str:
    """Circuit-breaker key of a conversation: the two peer names sorted and joined. A broadcast from X is (X, "*")."""
    return PAIR_SEP.join(sorted((a, b)))


def _delivery_view(d: Any) -> dict:
    return {
        "peer": d["peer"],
        "state": _state_of(d["delivered_at"], d["acked_at"], d["dead_at"]),
        "delivered_at": d["delivered_at"],
        "acked_at": d["acked_at"],
        "attempts": d["attempts"],
        "lease_until": d["lease_until"],
        "claimed_by": d["claimed_by"],
        "last_error": d["last_error"],
        "dead_at": d["dead_at"],
        "not_before": d["not_before"],
    }


def _message_view(row: Any, deliveries: list[Any]) -> dict:
    return {
        "id": row["id"],
        "client_msg_id": row["client_msg_id"],
        "from": row["from_peer"],
        "to": row["to_peer"],
        "reply_to": row["reply_to"],
        "priority": row["priority"],
        "summary": row["summary"],
        "body": row["body"],
        "refs": json.loads(row["refs"]),
        "created_at": row["created_at"],
        "deliveries": [_delivery_view(d) for d in deliveries],
    }


def _pair_view(key: str, row: Any | None) -> dict:
    """Pause state of a pair; `row` is its threads row, or None when it was never paused."""
    a, b = key.split(PAIR_SEP, 1)
    paused = row is not None and bool(row["paused"])
    return {
        "a": a,
        "b": b,
        "paused": paused,
        "paused_at": row["paused_at"] if paused else None,
        "paused_reason": row["paused_reason"] if paused else None,
    }


def _peer_dict(row: Any, unread: int, status: str, pid: int | None,
               waiter_active: bool, wake_seq: int, direct_unread: int = 0) -> dict:
    return {
        "peer": row["peer"],
        "runtime": row["runtime"],
        "handle": row["handle"],
        "workspace": row["workspace"],
        "status": status,
        "pid": pid,
        "last_seen_at": row["last_seen_at"],
        "unread_count": unread,
        "direct_unread_count": direct_unread,  # broadcasts left out: what a closed session would really miss
        "meta": json.loads(row["meta"]),
        "waiter_active": waiter_active,
        "wake_seq": wake_seq,
        # the STORED status is offline: explicitly closed or retired (not the computed "no waiter for a while" offline)
        "closed": row["status"] == "offline",
    }


def _live_session(sessions: list[dict], handle: str) -> dict | None:
    for session in sessions:
        if session.get("alive") and session.get("sessionId") == handle:
            return session
    return None


def _dead_session(sessions: list[dict], handle: str) -> bool:
    return any(s.get("sessionId") == handle and not s.get("alive") for s in sessions)


def _replace_with_retry(src: str, dst: str) -> None:
    """os.replace fails with PermissionError while a reader holds dst open without
    FILE_SHARE_DELETE. Retry for about half a second. This runs on the loop thread, but only
    in that case; a normal replace succeeds on the first attempt."""
    for attempt in range(WAKE_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == WAKE_REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(WAKE_REPLACE_DELAY)


def _write_wake_file(wake_dir: str, peer: str, seq: int, message_id: str, now: str) -> None:
    """Atomically replace <wake_dir>\\<peer>.json: a temp file in the same folder, then
    os.replace. `seq` comes from the database, so it never goes backwards even when the file
    is deleted or corrupted. A failure is logged, not raised: the message is already committed,
    and the next write carries the next seq."""
    final = os.path.join(wake_dir, f"{peer}.json")
    payload = json.dumps({"seq": seq, "last_message_id": message_id, "updated_at": now})
    tmp = None
    try:
        os.makedirs(wake_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=wake_dir, prefix=f".{peer}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        _replace_with_retry(tmp, final)
        tmp = None
    except OSError as exc:
        _log.warning("wake file for peer %r not written: %s", peer, exc)
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.remove(tmp)


def _antigravity_failure(detail: str) -> BridgeError:
    return BridgeError("antigravity_launch_failed", 502, detail)


def _create_conversation(addr: str, token: str, body: dict) -> str:
    """POST one CreateConversation to the Antigravity App and return the new conversation id.

    Blocking: Bridge.launch_antigravity runs it in a worker thread. Plain http.client, so no proxy
    is used. The token is sent in a header only and never logged or put in an error.
    """
    base = addr if addr.startswith(("http://", "https://")) else "http://" + addr
    parts = urlsplit(base)
    connect = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = connect(parts.netloc, timeout=ANTIGRAVITY_CONNECT_TIMEOUT)
    try:
        conn.request(
            "POST", ANTIGRAVITY_CREATE_PATH,
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                     "x-antigravity-csrf-token": token},
        )
        response = conn.getresponse()
        raw = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise _antigravity_failure(f"Antigravity did not answer: {type(exc).__name__}") from None
    finally:
        conn.close()
    if response.status != 200:
        raise _antigravity_failure(f"Antigravity answered HTTP {response.status}")
    try:
        data = json.loads(raw)
    except ValueError:
        raise _antigravity_failure("Antigravity answer is not JSON") from None
    conversation = data.get("conversation") if isinstance(data, dict) else None
    cid = conversation.get("id") if isinstance(conversation, dict) else None
    if not isinstance(cid, str) or not cid:
        raise _antigravity_failure("Antigravity answer has no conversation id")
    return cid


class _DshClientGone(Exception):
    """The dsh behind a launcher long-poll disconnected."""


@dataclass
class _DshHost:
    """A dsh process running the agent-bridge-dsh plugin: its queued launch requests, how many of its
    long-polls are open, and the Bridge clock (epoch seconds) of its last poll."""
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    open_waits: int = 0
    last_poll: float = 0.0


class _Waiter:
    """The single active waiter of a peer: a wake event plus a superseded flag."""

    def __init__(self, claude: bool = False, only: bool = False) -> None:
        self.event = asyncio.Event()
        self.superseded = False
        self.claude = claude  # the waiter of a Claude peer: it leaves its messages to a gateway when one is routed
        self.only = only  # a gateway's waiter (relay=only): forwards only, never takes messages of its own

    def wake(self) -> None:
        self.event.set()

    def supersede(self) -> None:
        self.superseded = True
        self.event.set()


class Bridge:
    """Owns the DB connection, the waiter registry and the SSE subscriber list.

    `clock` returns the current UTC time as a timezone-aware datetime; tests inject
    a fake clock to drive the circuit breaker and offline degradation.
    """

    def __init__(self, settings: Settings, clock: Callable[[], Any] | None = None) -> None:
        self.settings = settings
        self._clock = clock if clock is not None else _utc_now
        self._db = db.Store(settings.db_path)
        self._db.unpause_legacy_threads()  # pauses from before pair keys could never be resumed; release them
        self._waiters: dict[str, _Waiter] = {}
        self._subscriptions: list[Subscription] = []
        self._dsh_hosts: dict[str, _DshHost] = {}  # host id -> launcher state, in memory only
        self._dsh_requests: dict[str, tuple[str, asyncio.Future]] = {}  # request id -> (host id, answer future)
        self._push_tasks: dict[str, asyncio.Task] = {}  # peer -> its Codex push drain (at most one per peer)
        self._push_claims: dict[str, str] = {}  # peer -> message id claimed by a push still in flight
        self._push_blocked: dict[str, tuple[str, str]] = {}  # peer -> (handle, meta) of its last failed push
        # (gateway, target) -> (gateway handle, target handle, blocked through): a gateway that nacked a target
        # is not routed for it until then, or until either session is replaced. In memory only.
        self._relay_blocks: dict[tuple[str, str], tuple[str, str, datetime]] = {}
        self._held_timers: set[asyncio.TimerHandle] = set()  # one per held-back delivery: tells its peer when it is due
        self._closed = False
        self._reclaim_at_start()  # no claim of the previous run stays delivered-unacked for ever

    def close(self) -> None:
        """Close the DB connection; resolve every open waiter with status "superseded". Codex pushes in flight
        give their claimed messages back to pending first, so the hooks still deliver them."""
        if self._closed:
            return
        self._closed = True
        for peer, message_id in self._push_claims.items():
            self._db.release(message_id, peer, keep_error=True)
        self._push_claims.clear()
        for task in self._push_tasks.values():
            task.cancel()
        self._push_tasks.clear()
        for timer in self._held_timers:
            timer.cancel()
        self._held_timers.clear()
        for waiter in self._waiters.values():
            waiter.supersede()
        self._waiters.clear()
        self._db.close()

    # ---------------------------------------------------------------- events
    def subscribe(self) -> "Subscription":
        """Register an SSE subscriber. Returns an object with `async get() -> dict`
        (next event) and `close()`. Each event is {"event": <name>, "data": <dict>}.
        Event names: peer_updated, peer_rebound, message_created, message_delivered
        {"id", "peer", "delivered_at", "lease_until", "attempts"}, message_acked, message_nacked
        {"id", "peer", "reason", "attempts"} (a claim was given back: pending again, or dead when message_dead
        follows), message_dead {"id", "peer", "reason"}, message_requeued {"id", "peer"}, pair_paused,
        pair_resumed, launch_updated. (`snapshot` is built by the SSE route from `snapshot()` below, not pushed
        through here.)"""
        subscription = Subscription(self._unsubscribe)
        self._subscriptions.append(subscription)
        return subscription

    def _unsubscribe(self, subscription: "Subscription") -> None:
        if subscription in self._subscriptions:
            self._subscriptions.remove(subscription)

    def _emit(self, event: str, data: dict) -> None:
        for subscription in self._subscriptions:
            subscription._queue.put_nowait({"event": event, "data": data})

    def snapshot(self) -> dict:
        """{"peers": [...], "claude_sessions": [...], "pauses": [...], "stats": {...},
        "messages": [<latest 200 messages + older unacked direct/delivered messages, newest last>]}"""
        listing = self.list_peers()
        recent = self._db.snapshot_message_ids(200, 200)
        return {
            "peers": listing["peers"],
            "claude_sessions": listing["claude_sessions"],
            "pauses": self.list_pauses()["pauses"],
            "stats": self.stats(),
            "messages": self._messages(recent),
        }

    def stats(self) -> dict:
        """Bridge-wide counters: {"total_messages", "paused_pairs",
        "deliveries": {"pending", "delivered", "acked", "dead"}, "active_waiters", "sse_clients"}."""
        return {
            **self._db.stats_counts(),
            "active_waiters": len(self._waiters),
            "sse_clients": len(self._subscriptions),
        }

    # ----------------------------------------------------------------- peers
    def _derived_name(self, base: str, handle: str, now: str) -> str:
        """The final name of a derived (folder-based) peer name, so that two sessions in one folder do not take
        each other's name. Order: a name this handle already holds (base or base-<hex>) is kept, so a session keeps
        its choice across turns; else the base is taken when it is free or its holder is offline; else
        base-<first 4 hex of the handle>, widened to 8, 12, ... characters while that is held online by another
        handle. Hex digits are taken from the handle itself (a UUID gives its own first hex digits); a handle with
        fewer than 4 hex digits uses the first 4 of its sha256."""
        rows = self._db.list_peers()
        held = [row["peer"] for row in rows if row["handle"] == handle
                and (row["peer"] == base or row["peer"].startswith(base + "-"))]
        if base in held:
            return base
        if held:
            return sorted(held)[0]
        old = self._db.get_peer(base)
        if old is None or old["handle"] == handle or self._holder_gone(old, now):
            return base
        digits = "".join(ch for ch in handle.lower() if ch in "0123456789abcdef")
        if len(digits) < 4:
            digits = hashlib.sha256(handle.encode("utf-8")).hexdigest()
        for length in range(4, len(digits) + 1, 4):
            candidate = f"{base}-{digits[:length]}"
            other = self._db.get_peer(candidate)
            if other is None or other["handle"] == handle or self._holder_gone(other, now):
                return candidate
        return f"{base}-{digits[:len(digits) // 4 * 4]}"  # only reached when every length is held online

    def _holder_gone(self, row: Any, now: str) -> bool:
        """Whether a derived name held by `row` is free for a newcomer. A Claude holder: its computed status (its
        mod long-polls for as long as the session lives, so offline means gone). Any other: only a stored offline
        status, or silence past HOLDER_SILENT_SEC. The computed status alone is not enough there: an idle Codex
        peer reads offline after offline_sec and still takes its messages."""
        if row["runtime"] == "claude":
            return self._compute_peer(row, now)["status"] == "offline"
        return row["status"] == "offline" or _age_seconds(now, row["last_seen_at"]) > HOLDER_SILENT_SEC

    def _holder_online(self, row: Any, computed: dict) -> bool:
        """Whether the holder of a name still holds it against a newcomer (register_peer, 409). Not offline by
        _compute_peer, and for a Claude peer also an active waiter: the registry and last_seen_at alone keep an
        exited Claude session "online" for offline_sec."""
        if computed["status"] == "offline":
            return False
        return row["runtime"] != "claude" or row["peer"] in self._waiters

    def register_peer(self, peer: str, runtime: Runtime, handle: str, workspace: str,
                      status: Status | None = None, pid: int | None = None,
                      meta: dict | None = None, derived: bool = False, takeover: bool = False,
                      fresh: bool = False) -> dict:
        """Create or rebind a Peer. Returns the Peer dict (see list_peers).
        If the peer existed with a different handle: emit peer_rebound
        {"peer", "old_handle", "new_handle"}, resolve that peer's active waiter
        with "superseded", and give the old handle's unacked claims back to pending (_return_claims).
        Always emit peer_updated. Sets last_seen_at=now.
        Default status when omitted: "busy".
        derived=True means `peer` is a default name a hook computed from the folder (not one the user chose):
        the Bridge picks the final name (_derived_name) and the returned Peer carries it.
        A name is never taken from a live holder silently: when another handle holds `peer` and is online
        (_compute_peer), the call fails with peer_name_taken (409) and changes nothing, unless derived (a
        suffix is given instead) or takeover=True (the caller knows it replaces the holder: the same Claude
        process after /resume, /clear or a rename). An offline holder is replaced without asking.
        A gateway (meta.role, a known meta.integrity) that registers ends the launch lease of its level
        (ensure_gateway).
        A holder is online (_holder_online) when a non-Claude peer was heard from within offline_sec, or a Claude
        peer has an active waiter: a Claude mod long-polls for as long as its session lives, so one without a
        waiter has exited, and must not keep its name for minutes.
        fresh=True: this is the first registration of a new process of the session, which may carry the handle
        of a process that has died (a resumed Claude session keeps its id). What that handle had claimed and
        not acked goes back to pending now, as on a rebind, instead of after its lease.
        meta carries what the peer's integration reports about itself, among them integrity (the process's
        integrity level, e.g. "S-1-16-12288" or "uid:1000") and role ("gateway", old name "relay"); see
        _route_for. An omitted meta keeps the stored one, minus integrity when the handle changes: the new
        session may run at another level, and an older integration would otherwise inherit a level it never
        reported."""
        _peer_name(peer)
        _choice(runtime, "runtime", RUNTIMES)
        _text(handle, "handle")
        _workspace(workspace)
        status = "busy" if status is None else _choice(status, "status", STATUSES)
        _pid(pid)
        if not isinstance(takeover, bool):
            raise _invalid("takeover must be a boolean")
        if not isinstance(fresh, bool):
            raise _invalid("fresh must be a boolean")
        if meta is not None and not isinstance(meta, dict):
            raise _invalid("meta must be an object")
        if meta is not None and "push" in meta:
            why = codex_push.refusal(meta["push"])  # a bad push target is dropped; the registration itself stands
            if why is not None:
                _log.warning("meta.push of %r dropped: %s", peer, why)
                meta = {key: value for key, value in meta.items() if key != "push"}
        meta_text = None if meta is None else _meta_json(meta)  # validated before anything is written
        now = _stamp(self._clock())
        with self._db.tx():
            if derived:
                peer = self._derived_name(peer, handle, now)
            old = self._db.get_peer(peer)
            if old is not None and old["handle"] != handle and not takeover and not derived:
                holder = self._compute_peer(old, now)
                if self._holder_online(old, holder):  # raising here rolls the (still empty) transaction back
                    raise BridgeError("peer_name_taken", 409, json.dumps(
                        {"holder_handle": old["handle"], "status": holder["status"]}, ensure_ascii=False))
            if meta_text is None:  # an omitted meta keeps the stored one
                kept = _meta_of(old) if old is not None else {}
                if old is not None and old["handle"] != handle:
                    kept.pop("integrity", None)  # the level belongs to the old session's process
                meta_text = _meta_json(kept)
            self._db.upsert_peer({
                "peer": peer,
                "runtime": runtime,
                "handle": handle,
                "workspace": workspace,
                "status": status,
                "pid": pid,
                "last_seen_at": now,
                "meta": meta_text,
            })
            stored = json.loads(meta_text)
            if runtime == "claude" and _is_gateway(stored) and isinstance(stored.get("integrity"), str):
                self._db.clear_gateway_lease(stored["integrity"])  # the gateway being launched for this level is here
        self._announce_rebind(peer, old, handle)
        if fresh and old is not None and old["handle"] == handle:
            self._return_claims(peer, handle)  # a new process under the handle of one that is gone
        view = self._compute_peer(self._db.get_peer(peer), now)
        self._emit("peer_updated", view)
        self._schedule_push(peer)  # a Codex peer that registers again may take its pending messages now
        return view

    def update_status(self, peer: str, status: Status, handle: str | None = None,
                      workspace: str | None = None) -> dict:
        """Heartbeat/status update. Unknown peer -> BridgeError peer_not_registered (409).
        Sets last_seen_at=now, emits peer_updated, returns the Peer dict.
        A new handle rebinds as register_peer does (peer_rebound, waiter superseded, claims given back), but
        without the peer_name_taken check: only a hook that already holds the name sends its handle here.
        Except for "offline": a session that reports itself gone under a handle that no longer holds the name
        (another session took it) changes nothing, and does not rebind the name back to itself."""
        _text(peer, "peer")
        old = self._db.get_peer(peer)
        if old is None:
            raise BridgeError("peer_not_registered", 409, f"peer {peer!r} is not registered")
        _choice(status, "status", STATUSES)
        new_handle = old["handle"] if handle is None else _text(handle, "handle")
        if workspace is not None:
            _workspace(workspace)
        now = _stamp(self._clock())
        if status == "offline" and new_handle != old["handle"]:
            return self._compute_peer(old, now)  # a stale report: the name belongs to another session now
        self._db.update_peer(
            peer,
            handle=new_handle,
            workspace=old["workspace"] if workspace is None else workspace,
            status=status,
            last_seen_at=now,
        )
        self._announce_rebind(peer, old, new_handle)
        view = self._compute_peer(self._db.get_peer(peer), now)
        self._emit("peer_updated", view)
        return view

    def list_peers(self, runtime: str | None = None, workspace: str | None = None) -> dict:
        """{"peers": [<Peer, with computed status/pid/unread_count>],
            "claude_sessions": [<claude_sessions.scan() rows>]}
        Status computation (_compute_peer): a peer is online while it has an active waiter or the Bridge
        heard from it within offline_sec; Claude's session registry only refines busy/idle and pid, and
        reports a process that is gone.
        runtime and workspace (both optional) filter "peers" only; a workspace matches
        after _workspace_key normalising. "claude_sessions" is never filtered."""
        if runtime is not None:
            _choice(runtime, "runtime", RUNTIMES)
        if workspace is not None:
            _workspace(workspace)
        now = _stamp(self._clock())
        sessions = claude_sessions.scan(self.settings.claude_dirs)
        peers = [self._compute_peer(row, now, sessions) for row in self._db.list_peers()]
        if runtime is not None:
            peers = [p for p in peers if p["runtime"] == runtime]
        if workspace is not None:
            wanted = _workspace_key(workspace)
            peers = [p for p in peers if _workspace_key(p["workspace"]) == wanted]
        return {"peers": peers, "claude_sessions": sessions}

    def _compute_peer(self, row: Any, now: str, sessions: list[dict] | None = None) -> dict:
        """The Peer dict with its computed status. Online is decided by the Bridge's own signals, the same for
        every runtime: the peer has an active waiter, or the Bridge heard from it (last_seen_at: register,
        status, wait, pull, ack, nack, send) within offline_sec. On top of that:
        - a stored "offline" (the session was closed or retired) stays offline whatever else is known;
        - a Claude peer whose session registry row names a process that is gone is offline at once;
        - the registry row of a live Claude session refines busy/idle and gives the pid, but alone it never
          makes the peer online (the mod may not be loaded, or may have stopped receiving);
        - a non-Claude peer with a waiter whose "busy" was reported long ago (status_at; e.g. a turn that
          ended without a Stop hook) reads "idle"."""
        status, pid = row["status"], row["pid"]
        waiting = row["peer"] in self._waiters
        live, dead = None, False
        if row["runtime"] == "claude":
            if sessions is None:
                sessions = claude_sessions.scan(self.settings.claude_dirs)
            live = _live_session(sessions, row["handle"])
            dead = live is None and _dead_session(sessions, row["handle"])
        if live is not None:
            pid = live.get("pid")
        if status == "offline":
            pass  # closed: the status call that closed it also refreshed last_seen_at, which must not count
        elif dead:
            status, pid = "offline", None  # the registry still names this handle but its process is gone
        elif not waiting and _age_seconds(now, row["last_seen_at"]) > self.settings.offline_sec:
            status = "offline"  # no waiter and nothing heard for a while: busy or idle, it is not reachable
        elif live is not None:
            if live.get("status") in ("busy", "idle"):  # a native status that is not ours leaves the stored one
                status = live["status"]
        elif (row["runtime"] != "claude" and waiting and status == "busy"
              and _age_seconds(now, row["status_at"] or row["last_seen_at"]) > max(self.settings.offline_sec, 900)):
            status = "idle"  # waits keep last_seen_at fresh, so the age of the status report itself is used
        return _peer_dict(row, self._db.unread_count(row["peer"]), status, pid,
                          waiting, self._db.current_wake_seq(row["peer"]),
                          self._db.direct_unread_count(row["peer"]))

    def _touch(self, peer: str | None) -> None:
        """The Bridge heard from `peer` just now: refresh last_seen_at. No event (a long-poll would flood the
        dashboard); an unknown name is ignored."""
        if peer:
            self._db.touch_peer(peer, _stamp(self._clock()))

    def _announce_rebind(self, peer: str, old: Any, new_handle: str) -> None:
        if old is None or old["handle"] == new_handle:
            return
        self._emit("peer_rebound", {"peer": peer, "old_handle": old["handle"], "new_handle": new_handle})
        waiter = self._waiters.pop(peer, None)
        if waiter is not None:
            waiter.supersede()
        self._return_claims(peer, old["handle"])

    def _return_claims(self, peer: str, old_handle: str) -> None:
        """`peer` moved to a new handle: the unacked deliveries its old handle had claimed go back to pending at
        once, so the new session takes them (not a failure: attempts stay, no error is written). When the peer
        is a gateway, so do the deliveries it had claimed for its targets: the new process knows nothing of them."""
        held = list(self._db.deliveries_claimed_by(old_handle, peer))
        held += self._db.deliveries_claimed_by(GATEWAY_CLAIM_PREFIX + peer)
        for row in held:
            self._release(row["message_id"], row["peer"], REBOUND_REASON, failure=False)

    def _announce_peer(self, peer: str) -> None:
        """Emit peer_updated with the peer's current view; used when its waiter starts or ends.
        Best effort: a failure here must not turn a wait that already claimed messages into an error."""
        try:
            row = self._db.get_peer(peer)
            if row is not None:
                self._emit("peer_updated", self._compute_peer(row, _stamp(self._clock())))
        except Exception:
            _log.exception("peer_updated for %r not emitted", peer)

    # -------------------------------------------------------------- launches
    # The launch ledger (ADR 0002): who opened which session. The Bridge never starts a
    # session itself; `agent-bridge-session` (run in the opener's shell) records the launch.
    def record_launch(self, opened_by: str, runtime: Runtime, peer: str, cwd: str,
                      handle: str | None = None, pid: int | None = None,
                      task_message_id: str | None = None) -> dict:
        """Add a Launch with status "launched" (ADR 0002). Returns the Launch dict.
        Emits launch_updated with the Launch dict."""
        _peer_name(opened_by, "opened_by")
        _peer_name(peer, "peer")
        _choice(runtime, "runtime", RUNTIMES)
        _text(cwd, "cwd")
        if handle is not None:
            _text(handle, "handle")
        _pid(pid)
        if task_message_id is not None:
            _text(task_message_id, "task_message_id")
        row = {
            "id": "lch_" + secrets.token_hex(6),
            "opened_at": _stamp(self._clock()),
            "opened_by": opened_by,
            "runtime": runtime,
            "peer": peer,
            "cwd": cwd,
            "handle": handle,
            "pid": pid,
            "status": "launched",
            "task_message_id": task_message_id,
        }
        self._db.insert_launch(row)
        view = self._launch_views([self._db.get_launch(row["id"])])[0]
        self._emit("launch_updated", view)
        return view

    def update_launch(self, launch_id: str, handle: str | None = None, pid: int | None = None,
                      status: LaunchStatus | None = None, task_message_id: str | None = None) -> dict:
        """Change only the given fields of a Launch. Unknown id -> launch_not_found (404).
        task_message_id is set once the task was sent after the session registered (session_cli start).
        Emits launch_updated with the Launch dict and returns it."""
        _text(launch_id, "launch_id")
        if handle is not None:
            _text(handle, "handle")
        _pid(pid)
        if status is not None:
            _choice(status, "status", LAUNCH_STATUSES)
        if task_message_id is not None:
            _text(task_message_id, "task_message_id")
        if self._db.get_launch(launch_id) is None:
            raise BridgeError("launch_not_found", 404, f"launch {launch_id!r} not found")
        self._db.update_launch(launch_id, handle=handle, pid=pid, status=status, task_message_id=task_message_id)
        view = self._launch_views([self._db.get_launch(launch_id)])[0]
        self._emit("launch_updated", view)
        return view

    def list_launches(self, opened_by: str | None = None, runtime: str | None = None) -> dict:
        """{"launches": [<Launch dict>]}, newest first; both filters optional."""
        if opened_by is not None:
            _peer_name(opened_by, "opened_by")
        if runtime is not None:
            _choice(runtime, "runtime", RUNTIMES)
        rows = self._db.list_launches(opened_by, runtime)
        return {"launches": self._launch_views(rows)}

    async def launch_antigravity(self, opened_by: str, peer: str, cwd: str, task: str | None = None,
                                 model: str | None = None) -> dict:
        """Open an Antigravity App conversation for `peer` and return its Launch (status "registered").

        Only possible when the Bridge runs as the App's sidecar: the App injects ANTIGRAVITY_LS_ADDRESS
        and ANTIGRAVITY_CSRF_TOKEN. The conversation is created with a fixed opening line, because one
        created without a first prompt never runs a turn. The peer is then registered with handle = the
        conversation id (the App's new conversations have no workspace), the task goes as a Bridge message
        from opened_by, and the launch is recorded.

        Errors: peer_online 409 (checked first), antigravity_unavailable 503, antigravity_launch_failed 502,
        body_too_large 413 (checked before any conversation is created). On a 502 nothing is registered or
        recorded. The HTTP call runs in a worker thread; every database access stays on the loop thread.
        """
        _peer_name(opened_by, "opened_by")
        _peer_name(peer, "peer")
        _text(cwd, "cwd")
        if model is not None:
            _text(model, "model")
        if task is not None:
            size = _utf8_len(_text(task, "task"), "task")
            if size > BODY_MAX_BYTES:
                raise BridgeError("body_too_large", 413,
                                  f"task is {size} UTF-8 bytes; the limit is {BODY_MAX_BYTES}")
        self._refuse_if_online(peer)
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        if not addr or not token:
            raise BridgeError("antigravity_unavailable", 503,
                              "Antigravity sessions can be opened only when the Bridge runs as the Antigravity App sidecar")
        body: dict[str, Any] = {
            "prompt": [{"text": TEXT[lang()]["opening"].format(opened_by=opened_by, peer=peer, cwd=cwd)}],
            "title": peer,
        }
        project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID")
        if project_id:
            body["projectId"] = project_id
        if model is not None:
            body["model"] = model
        cid = await asyncio.to_thread(_create_conversation, addr, token, body)
        # takeover: the name was offline when checked above, and this conversation was opened for it.
        self.register_peer(peer, "antigravity", cid, cwd, status="idle", meta={"surface": "app"}, takeover=True)
        task_id = None
        if task is not None:
            message, _ = self.send_message(opened_by, peer, task)
            task_id = message["id"]
        launch = self.record_launch(opened_by, "antigravity", peer, cwd, handle=cid, task_message_id=task_id)
        return self.update_launch(launch["id"], status="registered")

    # ---------------------------------------------------------- dsh launcher
    # A dsh process with the agent-bridge-dsh plugin is a launcher host, not a Peer: it long-polls for launch
    # requests and answers with the session it opened through dsh's public agent API (ADR 0002). The host is
    # never listed, messaged or shown; its state lives only in self._dsh_hosts and self._dsh_requests.
    async def dsh_wait(self, host: str, timeout: float,
                       is_disconnected: Callable[[], Any] | None = None) -> dict:
        """Long-poll for the next launch request of `host`: {"request": {...}}, or {"request": None} on timeout.
        The request is {"request_id", "opened_by", "peer", "cwd", "model"}; the task is never in it.
        Timeout is clamped to 0..wait_max_sec like wait(). Requests whose launch has already given up are skipped.
        As in wait(), a client that is gone when a request arrives does not take it: the request goes back
        to the queue for the next poll, so an abandoned long-poll never swallows a launch."""
        _text(host, "host")
        try:
            requested = float(timeout)
        except (TypeError, ValueError):
            raise _invalid("timeout must be a number of seconds") from None
        if math.isnan(requested):
            raise _invalid("timeout must be a number, not NaN")
        budget = min(max(requested, 0.0), float(self.settings.wait_max_sec))
        state = self._dsh_hosts.get(host)
        if state is None:
            state = self._dsh_hosts[host] = _DshHost()
        state.open_waits += 1
        state.last_poll = self._clock().timestamp()
        request = gone = None
        try:
            request = await asyncio.wait_for(self._next_dsh_request(state, is_disconnected), budget)
        except TimeoutError:
            pass
        except _DshClientGone:
            gone = True
        finally:
            state.open_waits -= 1
            # A dsh that went away is unavailable at once (its next poll makes it available again),
            # so a launch fails fast with dsh_unavailable instead of waiting out DSH_LAUNCH_TIMEOUT.
            state.last_poll = 0.0 if gone else self._clock().timestamp()
        return {"request": request}

    async def _next_dsh_request(self, state: _DshHost, is_disconnected: Callable[[], Any] | None) -> dict:
        """The next live request for this poll. Checks the client every second while idle, so a dsh that
        went away ends its poll at once (raises _DshClientGone) instead of holding it open until the timeout."""
        async def client_gone() -> bool:
            gone = is_disconnected() if is_disconnected is not None else False
            return bool(await gone) if inspect.isawaitable(gone) else bool(gone)

        while True:
            try:
                request = await asyncio.wait_for(state.queue.get(), DSH_DISCONNECT_CHECK_SEC)
            except TimeoutError:
                if await client_gone():
                    raise _DshClientGone from None
                continue
            if request["request_id"] not in self._dsh_requests:  # its launch has already given up
                continue
            try:
                gone = await client_gone()
            except asyncio.CancelledError:  # the poll timed out right here: keep the request for the next poll
                state.queue.put_nowait(request)
                raise
            if not gone:
                return request
            state.queue.put_nowait(request)  # the client is gone: a live poll takes it instead
            raise _DshClientGone

    def dsh_result(self, host: str, request_id: str, ok: bool, session_id: str | None = None,
                   error: str | None = None) -> dict:
        """The host's answer to one launch request. {"accepted": true} when a launch is waiting for it.
        {"accepted": false} when the request is unknown, already answered, timed out, or came from another host:
        the host gets 200 either way, so a late answer never looks like a missing launcher route."""
        _text(host, "host")
        _text(request_id, "request_id")
        if not isinstance(ok, bool):
            raise _invalid("ok must be true or false")
        if ok:
            _text(session_id, "session_id")
        else:
            _text(error, "error")
        entry = self._dsh_requests.get(request_id)
        if entry is None or entry[0] != host or entry[1].done():
            return {"accepted": False}
        entry[1].set_result({"ok": ok, "session_id": session_id, "error": error})
        return {"accepted": True}

    def _pick_dsh_host(self) -> tuple[str, _DshHost] | None:
        """The host that most recently polled among the available ones; stale idle hosts are dropped here."""
        now = self._clock().timestamp()
        for host_id, state in list(self._dsh_hosts.items()):
            if not self._dsh_available(state, now) and state.queue.empty():
                del self._dsh_hosts[host_id]
        available = [(host_id, state) for host_id, state in self._dsh_hosts.items()
                     if self._dsh_available(state, now)]
        if not available:
            return None
        return max(available, key=lambda item: item[1].last_poll)

    @staticmethod
    def _dsh_available(state: _DshHost, now: float) -> bool:
        return state.open_waits > 0 or now - state.last_poll <= DSH_HOST_STALE_SEC

    async def launch_dsh(self, opened_by: str, peer: str, cwd: str, task: str | None = None,
                         model: str | None = None) -> dict:
        """Open a DeepSeek Harness session for `peer` in a running dsh and return its Launch (status "registered").

        A dsh with the agent-bridge-dsh plugin creates the session through its public agent API and registers
        the peer itself before it answers, so the Bridge registers nothing here. The task then goes as a Bridge
        message from opened_by and the launch is recorded with handle = the session id. Nothing is started when
        no dsh has polled within DSH_HOST_STALE_SEC: the Bridge never cold-starts a host.

        Errors: peer_online 409 (checked first), dsh_unavailable 503, dsh_launch_failed 502 (ok:false or no answer
        within DSH_LAUNCH_TIMEOUT), body_too_large 413 (checked before any request is queued). On a failure
        nothing is recorded and no message is sent.
        """
        _peer_name(opened_by, "opened_by")
        _peer_name(peer, "peer")
        _text(cwd, "cwd")
        if model is not None:
            _text(model, "model")
        if task is not None:
            size = _utf8_len(_text(task, "task"), "task")
            if size > BODY_MAX_BYTES:
                raise BridgeError("body_too_large", 413,
                                  f"task is {size} UTF-8 bytes; the limit is {BODY_MAX_BYTES}")
        self._refuse_if_online(peer)
        picked = self._pick_dsh_host()
        if picked is None:
            raise BridgeError("dsh_unavailable", 503,
                              "DeepSeek Harness sessions can be opened only while a dsh with the agent-bridge-dsh plugin is running")
        host_id, state = picked
        request_id = "dshreq_" + secrets.token_hex(6)
        answer = asyncio.get_running_loop().create_future()
        self._dsh_requests[request_id] = (host_id, answer)
        state.queue.put_nowait({"request_id": request_id, "opened_by": opened_by, "peer": peer,
                                "cwd": cwd, "model": model})
        try:
            outcome = await asyncio.wait_for(answer, DSH_LAUNCH_TIMEOUT)
        except TimeoutError:
            raise BridgeError("dsh_launch_failed", 502,
                              f"the dsh did not answer within {DSH_LAUNCH_TIMEOUT} s") from None
        finally:
            self._dsh_requests.pop(request_id, None)
        if not outcome["ok"]:
            raise BridgeError("dsh_launch_failed", 502, outcome["error"])
        session_id = outcome["session_id"]
        task_id = None
        if task is not None:
            message, _ = self.send_message(opened_by, peer, task)
            task_id = message["id"]
        launch = self.record_launch(opened_by, "dsh", peer, cwd, handle=session_id, task_message_id=task_id)
        return self.update_launch(launch["id"], status="registered")

    def _refuse_if_online(self, peer: str) -> None:
        row = self._db.get_peer(peer)
        if row is not None and self._compute_peer(row, _stamp(self._clock()))["status"] != "offline":
            raise BridgeError("peer_online", 409, f"peer {peer!r} is online; message it with send_message instead")

    def _launch_views(self, rows: list[Any]) -> list[dict]:
        """Launch dicts. `alive` is true when the launch's peer is registered, its computed status is
        not offline, and the launch handle is null or equals the peer's current handle."""
        now = _stamp(self._clock())
        sessions = claude_sessions.scan(self.settings.claude_dirs)
        out = []
        for row in rows:
            peer_row = self._db.get_peer(row["peer"])
            alive = False
            if peer_row is not None:
                peer_view = self._compute_peer(peer_row, now, sessions)
                alive = (peer_view["status"] != "offline"
                         and (row["handle"] is None or row["handle"] == peer_row["handle"]))
            out.append({
                "id": row["id"],
                "opened_at": row["opened_at"],
                "opened_by": row["opened_by"],
                "runtime": row["runtime"],
                "peer": row["peer"],
                "cwd": row["cwd"],
                "handle": row["handle"],
                "pid": row["pid"],
                "status": row["status"],
                "task_message_id": row["task_message_id"],
                "alive": alive,
            })
        return out

    # -------------------------------------------------------------- messages
    def _closed_for_broadcast(self, row: Any, now: str) -> bool:
        """A peer a broadcast should skip: stored as offline (session end, relay retire, launcher exit), or a Claude
        peer that is computed offline (its mod long-polls while the session lives, so that means gone). Not the
        computed status for the others: an idle Codex peer goes "offline" after offline_sec and still takes its
        messages at its next turn."""
        if row["status"] == "offline":
            return True
        return row["runtime"] == "claude" and self._compute_peer(row, now)["status"] == "offline"

    def _resolve_to(self, to: str, observe_only: bool) -> str:
        """The peer name a message addressed to `to` goes to. An exact peer name is used as is. Otherwise the
        peers whose handle (the session id) is `to`: one of them is taken; several are narrowed to the one
        online, and still several is 409 ambiguous_handle. No match is 404 peer_not_found, except for
        observe_only traffic, which keeps any name it is given."""
        if to == "human":  # the dashboard's sender: never registered, its messages wait in the feed as before
            return to
        if self._db.get_peer(to) is not None:
            return to
        by_handle = [row["peer"] for row in self._db.list_peers() if row["handle"] == to]
        if len(by_handle) == 1:
            return by_handle[0]
        if len(by_handle) > 1:
            now = _stamp(self._clock())
            online = [name for name in by_handle
                      if self._compute_peer(self._db.get_peer(name), now)["status"] != "offline"]
            if online:  # the most recently seen online peer wins (a /rename leaves two rows on one session)
                seen = {name: self._db.get_peer(name)["last_seen_at"] for name in online}
                newest = max(seen.values())
                if list(seen.values()).count(newest) == 1:
                    return next(name for name, at in seen.items() if at == newest)
                names = sorted(name for name, at in seen.items() if at == newest)
            else:
                names = sorted(by_handle)
            raise BridgeError("ambiguous_handle", 409,
                              f"session id {to!r} belongs to several peers: {', '.join(names)}. "
                              "Send to one of them by name instead.")
        if observe_only:
            return to
        raise BridgeError("peer_not_found", 404,
                          f"no peer is named {to!r}, and no peer has it as a session id. Call list_peers "
                          "(with include_offline: true for offline peers) to see the valid names; `to` accepts "
                          "a peer name or a session id.")

    def send_message(self, from_peer: str, to: str, body: str, reply_to: str | None = None,
                     priority: Priority = "normal", summary: str | None = None,
                     refs: list[str] | None = None,
                     client_msg_id: str | None = None,
                     observe_only: bool = False) -> tuple[dict, bool]:
        """Store a Message. Returns (message_dict, created).
        - observe_only=True records traffic that was already delivered elsewhere (a native
          Claude-to-Claude SendMessage reported by the mod): deliveries are stored delivered
          and acked at once, message_created is emitted for the dashboard, and the circuit
          breaker, wake files and waiters are all skipped.
        created=False means (from_peer, client_msg_id) already existed: return the
        stored message unchanged, no deliveries, no events, no wake (REST: 200;
        created=True -> 201).
        - to == "*": one delivery per registered peer except from_peer (snapshot at
          send time). Otherwise `to` is resolved by _resolve_to (exact peer name, else a peer whose handle
          is `to`), and one delivery goes to the resolved name. The stored message and the receipt carry it.
        - reply_to, when given, must name an existing message; otherwise invalid_argument.
        - Circuit breaker, per pair of peers (_pair_key; a broadcast counts as (from, "*")):
          count the pair's messages with from != "human" created within the last
          thread_window_sec, including this one; if > thread_max_msgs, pause the pair
          (paused_reason "rate_limit_exceeded", emit pair_paused). Only resume_pair un-pauses.
        - Unless the pair is paused after this message: for each recipient,
          write the wake file and wake that recipient's active waiter.
        - Emit message_created with the full message dict.
        """
        _peer_name(from_peer, "from")  # a sender is a peer name: no control characters, so pair keys stay unique
        _text(to, "to")
        if client_msg_id is not None:
            _text(client_msg_id, "client_msg_id")
            duplicate = self._db.find_by_client_id(from_peer, client_msg_id)
            if duplicate is not None:
                return self._messages([duplicate["id"]])[0], False
        if not isinstance(observe_only, bool):
            raise _invalid("observe_only must be a boolean")
        if not isinstance(body, str):
            raise _invalid("body must be a string")
        size = _utf8_len(body, "body")
        if size > BODY_MAX_BYTES:
            raise BridgeError("body_too_large", 413,
                              f"body is {size} UTF-8 bytes; the limit is {BODY_MAX_BYTES}")
        _choice(priority, "priority", PRIORITIES)
        if summary is not None and not isinstance(summary, str):
            raise _invalid("summary must be a string")
        if summary:
            _utf8_len(summary, "summary")
        if summary and len(summary) > SUMMARY_MAX:
            raise BridgeError("summary_too_long", 400,
                              f"summary is {len(summary)} characters; the limit is {SUMMARY_MAX}")
        summary = summary or _auto_summary(body)
        if refs is None:
            refs = []
        if not isinstance(refs, (list, tuple)) or not all(isinstance(r, str) for r in refs):
            raise _invalid("refs must be a list of strings")
        for ref in refs:
            _utf8_len(ref, "refs")
        if reply_to is not None:
            _text(reply_to, "reply_to")
            if self._db.get_message(reply_to) is None:
                raise _invalid(f"reply_to {reply_to!r} does not exist")
        if to != "*":
            _peer_name(to, "to")
            to = self._resolve_to(to, observe_only)
        if to == "*":
            now_for_broadcast = _stamp(self._clock())
            recipients = [row["peer"] for row in self._db.list_peers()
                          if row["peer"] != from_peer and not _is_gateway(_meta_of(row))  # by role, not by name
                          and not self._closed_for_broadcast(row, now_for_broadcast)]
        else:
            recipients = [to]
        pair = _pair_key(from_peer, to)

        moment = self._clock()
        now = _stamp(moment)
        message_id = "msg_" + secrets.token_hex(6)
        tripped = False
        try:
            with self._db.tx():
                self._db.ensure_thread(pair)
                self._db.insert_message({
                    "id": message_id,
                    "client_msg_id": client_msg_id,
                    "from_peer": from_peer,
                    "to_peer": to,
                    "thread": pair,
                    "reply_to": reply_to,
                    "kind": "observed" if observe_only else "message",  # observed traffic never counts for the breaker
                    "priority": priority,
                    "summary": summary,
                    "body": body,
                    "refs": json.dumps(list(refs), ensure_ascii=False),
                    "created_at": now,
                })
                for peer in recipients:
                    self._db.insert_delivery(message_id, peer)
                    if observe_only:
                        self._db.ack(message_id, peer, now)
                state = self._db.thread_state(pair)
                if from_peer != "human" and not state["paused"] and not observe_only:
                    since = _stamp(moment - timedelta(seconds=self.settings.thread_window_sec))
                    count = self._db.count_window(pair, state["breaker_reset_seq"], since)
                    if count > self.settings.thread_max_msgs:
                        self._db.set_paused(pair, now, PAUSE_REASON)
                        tripped = True
                paused = bool(self._db.thread_state(pair)["paused"])
        except sqlite3.IntegrityError:
            # The unique (from, client_msg_id) index rejected the insert: an identical send won the race
            # after our lookup. The transaction is rolled back; the stored message is the answer.
            duplicate = (self._db.find_by_client_id(from_peer, client_msg_id)
                         if client_msg_id is not None else None)
            if duplicate is None:
                raise
            return self._messages([duplicate["id"]])[0], False
        self._touch(from_peer)  # the sender is alive
        message = self._messages([message_id])[0]
        # Event order for one send: message_created, pair_paused.
        self._emit("message_created", message)
        if tripped:
            self._emit("pair_paused", self._pair_snapshot(pair))
        if not paused and not observe_only:
            for peer in recipients:
                self._notify(peer, message_id, now)
        return message, True

    def get_messages(self, to: str | None = None, from_peer: str | None = None,
                     peer: str | None = None, state: StateFilter | None = None,
                     limit: int = 50, mark_delivered: bool = False, deliverable: bool = False,
                     lease_sec: float | None = None) -> dict:
        """{"messages": [...]} oldest first (by insertion order), limit 1..200.
        `peer` keeps the messages that peer sent or received. `state` filters on the delivery of `to`
        (requires `to`; without `to`, invalid_argument). mark_delivered=True requires `to`; it claims the
        returned messages' deliveries for `to` that were pending (delivered, a lease of lease_sec, one more
        attempt: see _claim) and emits message_delivered for each. Returned dicts reflect the post-update state.
        With `to`, each message also carries that delivery's "attempts" and "lease_until" at the top level, and
        the call counts as `to` being alive (last_seen_at)."""
        if to is not None:
            _text(to, "to")
        if state is not None:
            _choice(state, "state", STATE_FILTERS)
            if to is None:
                raise _invalid("state requires to")
        if mark_delivered and to is None:
            raise _invalid("mark_delivered requires to")
        if from_peer is not None:
            _text(from_peer, "from")
        if peer is not None:
            _text(peer, "peer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise _invalid("limit must be an integer from 1 to 200")
        lease = self._lease_seconds(lease_sec)
        if to is not None:
            self._touch(to)
        if mark_delivered:
            self.reclaim_expired()  # a claim whose lease ran out is pending again before this pull looks
        # D10: with mark_delivered=True, messages on paused pairs are neither returned
        # nor marked (the hooks' pull path must not bypass the breaker). Plain reads keep them,
        # unless deliverable=True: the hooks' Stop check asks only for what a pull would deliver.
        # The same two calls leave out what a nack holds back for now (not_before): it is not claimable yet, and a
        # Stop check that counted it would keep a turn going for a message the next pull does not hand out.
        ids = self._db.select_message_ids(
            to=to, from_peer=from_peer, peer=peer, state=state,
            limit=limit, exclude_paused=mark_delivered or deliverable,
            exclude_held=_stamp(self._clock()) if mark_delivered or deliverable else None,
        )
        if mark_delivered:
            row = self._db.get_peer(to)
            self._claim(to, row["handle"] if row is not None else None, lease, ids)
        return {"messages": self._messages(ids, to)}

    def get_message(self, message_id: str) -> dict:
        """Full message dict with all deliveries, or message_not_found (404)."""
        _text(message_id, "message_id")
        if self._db.get_message(message_id) is None:
            raise BridgeError("message_not_found", 404, f"message {message_id!r} not found")
        return self._messages([message_id])[0]

    def _delivery(self, message_id: Any, peer: Any) -> Any:
        """The delivery row of (message_id, peer). Unknown message -> message_not_found (404);
        peer not a recipient -> invalid_argument (400)."""
        _text(message_id, "message_id")
        _text(peer, "peer")
        if self._db.get_message(message_id) is None:
            raise BridgeError("message_not_found", 404, f"message {message_id!r} not found")
        delivery = self._db.get_delivery(message_id, peer)
        if delivery is None:
            raise _invalid(f"peer {peer!r} is not a recipient of message {message_id!r}")
        return delivery

    def _touch_actor(self, delivery: Any, relay: str | None = None) -> None:
        """An ack or nack counts as a sign of life of whoever made it: the gateway that holds the claim (or is
        named in the nack), else the recipient itself. A gateway's work says nothing about its target."""
        claimed_by = delivery["claimed_by"] or ""
        if relay is not None:
            self._touch(relay)
        elif claimed_by.startswith(GATEWAY_CLAIM_PREFIX):
            self._touch(claimed_by[len(GATEWAY_CLAIM_PREFIX):])
        else:
            self._touch(delivery["peer"])

    def _stale_attempt(self, message_id: str, delivery: Any, attempt: Any) -> dict | None:
        """The message view with "ignored": <reason> when the caller names a claim (`attempt`, the delivery's
        attempts when it made the claim) that is not the current one, else None. A late ack, nack or renew of a
        claim already given back must not act on the claim that came after it. attempt=None: not checked."""
        if attempt is None:
            return None
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
            raise _invalid("attempt must be a non-negative integer")
        if attempt == delivery["attempts"]:
            return None
        view = self._messages([message_id])[0]
        view["ignored"] = (f"attempt {attempt} is not the current claim (attempts is {delivery['attempts']}): "
                           "nothing was changed")
        return view

    def ack_message(self, message_id: str, peer: str, attempt: int | None = None) -> dict:
        """Set acked_at (and delivered_at if null) on (message_id, peer) and end its lease. Idempotent:
        acking again returns the same message, no new event. Unknown message ->
        message_not_found; peer not a recipient -> invalid_argument. Emits
        message_acked {"id", "peer", "acked_at"} on first ack. Returns the message.
        Any state can be acked, a dead letter too (that closes it).
        attempt (optional): the claim being acked, i.e. the delivery's attempts when it was claimed. Another
        number than the current one is a no-op that returns the message with "ignored" saying why."""
        delivery = self._delivery(message_id, peer)
        stale = self._stale_attempt(message_id, delivery, attempt)
        if stale is not None:
            return stale
        self._touch_actor(delivery)
        if delivery["acked_at"] is None:
            now = _stamp(self._clock())
            self._db.ack(message_id, peer, now)
            if delivery["delivered_at"] is None:  # acking an undelivered message delivers it first
                self._emit("message_delivered", {"id": message_id, "peer": peer, "delivered_at": now,
                                                 "lease_until": None, "attempts": delivery["attempts"]})
            self._emit("message_acked", {"id": message_id, "peer": peer, "acked_at": now})
        return self._messages([message_id])[0]

    def nack_message(self, message_id: str, peer: str, reason: str | None = None,
                     relay: str | None = None, attempt: int | None = None) -> dict:
        """The claimer of (message_id, peer) reports that the message did not reach the session. A delivery that
        is delivered and not acked goes back to pending at once (delivered_at, lease and claimer cleared,
        last_error = reason cut to 500 bytes), or becomes a dead letter when this was its max_attempts-th
        claim. Emits message_nacked, then message_dead when it died. A pending, acked or dead delivery is left
        as it is: the call is idempotent.
        Unknown message -> message_not_found; peer not a recipient -> invalid_argument. Returns the message.
        Backoff: without `relay`, the pending delivery is held back (not_before, see _backoff_seconds: 2 s
        after the first claim, doubling with each one, 60 s at most). Until then no wait and no pull hands it
        out, so a client that nacks and asks again at once cannot spend all its attempts on one short fault.
        The recipient's waiter, wake file and routed gateway are told when the time has come.
        relay: the gateway peer that failed to forward. That gateway is then not routed for this recipient
        for relay_block_sec (while both keep their handles), so the recipient takes its messages itself; that
        is another path, so there is no backoff and the recipient is woken at once.
        A gateway's nack gives back only a claim that gateway holds: one that comes after its lease ran out
        must not undo a claim the recipient has made since. That check comes first: only a nack that is
        accepted blocks the gateway.
        attempt (optional): the claim being given back (the delivery's attempts when it was claimed). Another
        number than the current one means the claim is not the caller's any more (its lease ran out and the
        message was claimed again): a no-op that returns the message with "ignored" saying why."""
        delivery = self._delivery(message_id, peer)
        if reason is not None:
            if not isinstance(reason, str):
                raise _invalid("reason must be a string")
            _utf8_len(reason, "reason")
        if relay is not None:
            _peer_name(relay, "relay")
        stale = self._stale_attempt(message_id, delivery, attempt)
        if stale is not None:
            return stale
        self._touch_actor(delivery, relay)
        mine = relay is None or delivery["claimed_by"] == GATEWAY_CLAIM_PREFIX + relay
        if mine:
            if relay is not None:
                self._block_relay(relay, peer)
            self._release(message_id, peer, reason or "nack", backoff=relay is None)
        return self._messages([message_id])[0]

    def renew_message(self, message_id: str, peer: str, lease_sec: float | None = None,
                      attempt: int | None = None) -> dict:
        """The claimer of (message_id, peer) is still at work on it (the message is in a session whose turn has
        not sent a model request since): its lease now ends lease_sec from now (default settings.lease_sec,
        kept within 30..3600 s like a claim's), unless it already ends later. Attempts stay as they are.
        Only a delivered, unacked delivery has a lease: a pending, acked or dead one is left as it is, and the
        returned message shows that state (the caller lost its claim). Emits message_delivered with the new
        lease_until. Unknown message -> message_not_found; peer not a recipient -> invalid_argument.
        attempt (optional): the claim being renewed; another number than the current one is a no-op that
        returns the message with "ignored" saying why."""
        delivery = self._delivery(message_id, peer)
        lease = self._lease_seconds(lease_sec)
        stale = self._stale_attempt(message_id, delivery, attempt)
        if stale is not None:
            return stale
        self._touch_actor(delivery)
        lease_until = _stamp(self._clock() + timedelta(seconds=lease))
        if self._db.renew(message_id, peer, lease_until):
            self._emit("message_delivered", {"id": message_id, "peer": peer, "delivered_at": delivery["delivered_at"],
                                             "lease_until": lease_until, "attempts": delivery["attempts"]})
        return self._messages([message_id])[0]

    def requeue_message(self, message_id: str, peer: str) -> dict:
        """A person puts (message_id, peer) back in line: a dead letter or a claimed, unacked delivery becomes
        pending with attempts 0 and no error, lease or claimer, and its recipient's waiter and routed gateway
        are woken. Emits message_requeued {"id", "peer"}. A pending delivery only loses its attempts and error.
        An acked one -> already_acked (409). Unknown message -> message_not_found; peer not a recipient ->
        invalid_argument. Returns the message."""
        delivery = self._delivery(message_id, peer)
        if delivery["acked_at"] is not None:
            raise BridgeError("already_acked", 409, f"message {message_id!r} was already acked by {peer!r}")
        self._db.requeue(message_id, peer)
        self._emit("message_requeued", {"id": message_id, "peer": peer})
        self._renotify(peer, message_id)
        return self._messages([message_id])[0]

    # ---------------------------------------------------- leases and reclaim
    # Every claim has a lease. A delivery leaves "delivered" only by an ack, a nack, its lease running out,
    # its claimer being replaced, or a requeue: nothing stays delivered-unacked for ever.
    def _lease_seconds(self, requested: Any) -> int:
        """The lease of one claim: settings.lease_sec, or what the request asks, kept within 30..3600 s."""
        if requested is None:
            return int(self.settings.lease_sec)
        if isinstance(requested, bool) or not isinstance(requested, (int, float)) or math.isnan(requested):
            raise _invalid("lease_sec must be a number of seconds")
        return int(min(max(requested, LEASE_MIN_SEC), LEASE_MAX_SEC))

    def _backoff_seconds(self, attempts: int) -> float:
        """How long a delivery nacked after its `attempts`-th claim is held back: nack_backoff_sec times
        BACKOFF_STEPS[attempts - 1] (1, 3, 9, 24, 60), nack_backoff_max_sec at most: 5 s, 15 s, 45 s, 2 min, 5 min
        by default, then 5 min. With max_attempts 8 the seven holds add up to 18 minutes, so an outage of a
        target of some 20 minutes does not make dead letters."""
        base = max(float(self.settings.nack_backoff_sec), 0.0)
        step = BACKOFF_STEPS[min(max(attempts - 1, 0), len(BACKOFF_STEPS) - 1)]
        return min(base * step, max(float(self.settings.nack_backoff_max_sec), 0.0))

    def _release(self, message_id: str, peer: str, reason: str, failure: bool = True, backoff: bool = False) -> bool:
        """Give the claim on (message_id, peer) back. failure=True (nack, expired lease, failed push): the
        reason is stored as last_error, and a delivery already claimed max_attempts times becomes a dead
        letter instead of pending. failure=False (the claimer was replaced): pending, nothing else changes.
        backoff=True (a nack by the claimer itself): the pending delivery is held back for _backoff_seconds;
        its recipient is told when that is over (_renotify_when_due) instead of now.
        False when the delivery is not claimed (pending, acked or dead): nothing happens."""
        delivery = self._db.get_delivery(message_id, peer)
        if (delivery is None or delivery["delivered_at"] is None or delivery["acked_at"] is not None
                or delivery["dead_at"] is not None):
            return False
        now = _stamp(self._clock())
        reason = _cut_utf8(reason, LAST_ERROR_MAX_BYTES)
        dead = failure and delivery["attempts"] >= self.settings.max_attempts
        hold = self._backoff_seconds(delivery["attempts"]) if backoff and not dead else 0.0
        # Stamps have whole seconds: rounded up, so the delivery is never handed out earlier than the backoff says.
        not_before = _stamp(self._clock() + timedelta(seconds=hold, microseconds=999_999)) if hold > 0 else None
        self._db.release(message_id, peer, error=reason, dead_at=now if dead else None, keep_error=not failure,
                         not_before=not_before)
        self._emit("message_nacked", {"id": message_id, "peer": peer, "reason": reason,
                                      "attempts": delivery["attempts"]})
        if dead:
            self._emit("message_dead", {"id": message_id, "peer": peer, "reason": reason})
        elif not_before is not None:
            self._renotify_when_due(peer, message_id, not_before)
        else:
            self._renotify(peer, message_id)
        return True

    def _renotify_when_due(self, peer: str, message_id: str, not_before: str) -> None:
        """A delivery is pending but held back until `not_before`. The waiters concerned are woken now, only so
        that they time their sleep to it (wait); the full notification (_renotify: wake file, waiters, routed
        gateway, Codex push) is made when the time has come, by a timer on the running loop. Without a loop
        (a synchronous caller) there is no timer: the next wait or pull that comes after not_before takes it."""
        waiter = self._waiters.get(peer)
        if waiter is not None:
            waiter.wake()
        for other in self._waiters.values():
            if getattr(other, "only", False):
                other.wake()  # a gateway this peer is routed to (or will be, by then) times its sleep too
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max((_parse_stamp(not_before) - self._clock()).total_seconds(), 0.0) + 0.05
        timer: asyncio.TimerHandle | None = None

        def due() -> None:
            self._held_timers.discard(timer)
            if self._closed:
                return
            delivery = self._db.get_delivery(message_id, peer)
            if (delivery is not None and delivery["delivered_at"] is None and delivery["acked_at"] is None
                    and delivery["dead_at"] is None):
                self._renotify(peer, message_id)

        timer = loop.call_later(delay, due)
        self._held_timers.add(timer)

    def _until_due(self, peer: str | None) -> float | None:
        """Seconds until the next held-back delivery (of `peer`, or of anyone when None) may be handed out, by
        the Bridge clock; None when nothing is held back. A waiter sleeps no longer than this."""
        now = self._clock()
        not_before = self._db.next_not_before(_stamp(now), peer)
        if not_before is None:
            return None
        return max((_parse_stamp(not_before) - now).total_seconds(), 0.05)

    def _renotify(self, peer: str, message_id: str) -> None:
        """A delivery is pending again: tell its recipient as a new message would (wake file, waiter, routed
        gateway, Codex push), unless its pair is paused."""
        message = self._db.get_message(message_id)
        state = self._db.thread_state(message["thread"]) if message is not None else None
        if state is not None and not state["paused"]:
            self._notify(peer, message_id, _stamp(self._clock()))

    def reclaim_expired(self) -> int:
        """Give back every claim whose lease ran out, as a nack with reason "lease expired" would. Returns how
        many. Called by the background reaper (run_reaper) and before every wait and pull looks for messages."""
        expired = self._db.expired_deliveries(_stamp(self._clock()))
        given_back = 0
        for row in expired:
            claimed_by = row["claimed_by"] or ""
            if self._release(row["message_id"], row["peer"], EXPIRED_REASON):
                given_back += 1
                if claimed_by.startswith(GATEWAY_CLAIM_PREFIX):
                    # A gateway took the message and neither acked nor nacked in a whole lease: it is stuck or gone.
                    # Not routing that pair for a while sends the redelivery to the target itself.
                    self._block_relay(claimed_by[len(GATEWAY_CLAIM_PREFIX):], row["peer"])
        return given_back

    async def run_reaper(self) -> None:
        """Reclaim expired leases every reaper_interval_sec until cancelled (api.py runs this for the app's
        lifetime). The interval runs on loop time; whether a lease is over is decided by the Bridge clock."""
        while True:
            await asyncio.sleep(max(float(self.settings.reaper_interval_sec), 0.01))
            try:
                self.reclaim_expired()
            except Exception:
                _log.exception("reclaiming expired leases failed")

    def _reclaim_at_start(self) -> None:
        """Claims the previous run left behind. One with a lease: given back if the lease is over, else left to
        run. One without a lease was claimed before leases existed, and nothing would ever return it: older
        than legacy_dead_sec it becomes a dead letter ("legacy unacked"), else it is pending again with one
        attempt on record."""
        now = self._clock()
        stamp = _stamp(now)
        legacy_before = _stamp(now - timedelta(seconds=self.settings.legacy_dead_sec))
        for row in self._db.claimed_deliveries():
            message_id, peer = row["message_id"], row["peer"]
            if row["lease_until"] is not None:
                if row["lease_until"] < stamp:
                    self._release(message_id, peer, EXPIRED_REASON)
                continue
            if row["delivered_at"] < legacy_before:
                self._db.release(message_id, peer, error=LEGACY_REASON, dead_at=stamp)
                _log.warning("message %s for %r was claimed before leases and never acked: dead letter",
                             message_id, peer)
                continue
            self._db.release(message_id, peer, keep_error=True)
            self._db.set_attempts(message_id, peer, 1)
            self._renotify(peer, message_id)

    # ---------------------------------------------------------------- routing
    def _relay_blocked(self, gateway_row: Any, target_row: Any, now: datetime) -> bool:
        key = (gateway_row["peer"], target_row["peer"])
        block = self._relay_blocks.get(key)
        if block is None:
            return False
        gateway_handle, target_handle, through = block
        if now > through or gateway_handle != gateway_row["handle"] or target_handle != target_row["handle"]:
            del self._relay_blocks[key]  # over, or one of the two sessions was replaced: learn again
            return False
        return True

    def _block_relay(self, gateway: str, target: str) -> None:
        """`gateway` could not forward to `target`: do not route that pair for relay_block_sec."""
        gateway_row, target_row = self._db.get_peer(gateway), self._db.get_peer(target)
        if gateway_row is None or target_row is None:
            return
        through = self._clock() + timedelta(seconds=self.settings.relay_block_sec)
        self._relay_blocks[(gateway, target)] = (gateway_row["handle"], target_row["handle"], through)

    def _route_for(self, target: str, sessions: list[dict] | None = None) -> str | None:
        """The gateway peer that forwards `target`'s messages natively, or None: the target takes them itself
        (self-inject), which is always the safe path. Only Claude targets are routed. A gateway G qualifies when
        - G registered meta.role "gateway" (or the old "relay") and its waiter is active with relay=only;
        - meta.integrity is known on both G and the target and is equal: a native send does not cross
          integrity levels (an elevated session's pipe refuses a medium process), and an unknown level is
          never guessed;
        - G did not nack this target within relay_block_sec (the Bridge may not probe another session's
          pipe, ADR 0002, so it learns from failures instead);
        - the target is online: a gateway must not spend attempts on a session that is gone.
        Of several, the first by peer name. An ordinary Claude session never forwards for another.
        `sessions` is a claude_sessions.scan() result to reuse; it is read here when omitted and needed."""
        row = self._db.get_peer(target)
        if row is None or row["runtime"] != "claude":
            return None
        meta = _meta_of(row)
        integrity = meta.get("integrity")
        if not isinstance(integrity, str) or not integrity or _is_gateway(meta):
            return None
        now = self._clock()
        for gateway_row in self._live_gateways(integrity, exclude=target):
            if self._relay_blocked(gateway_row, row, now):
                continue
            # The costly check comes last and once: it reads Claude's session registry.
            if self._compute_peer(row, _stamp(now), sessions)["status"] == "offline":
                return None
            return gateway_row["peer"]
        return None

    def _live_gateways(self, integrity: str, exclude: str | None = None) -> list[Any]:
        """Peer rows of the gateways of `integrity` that are online, by peer name: a Claude peer with meta.role
        "gateway" (or the old "relay"), the same level, and an active waiter with relay=only."""
        rows = []
        for name in sorted(self._waiters):
            if name == exclude or not getattr(self._waiters[name], "only", False):
                continue
            row = self._db.get_peer(name)
            if row is None or row["runtime"] != "claude":
                continue
            meta = _meta_of(row)
            if _is_gateway(meta) and meta.get("integrity") == integrity:
                rows.append(row)
        return rows

    def ensure_gateway(self, peer: str, integrity: str) -> dict:
        """A Claude session asks whether it should start the gateway of its integrity level. One caller per level
        gets {"launch": True, "name", "cwd", "lease_sec"}: the gateway name to start, the working folder to start it
        in, and how long it has. Nobody else is answered {"launch": False, "reason"} until the gateway registers
        (register_peer clears the lease) or the lease runs out (settings.gateway_lease_sec), and then another caller
        may try again. "online": a gateway of that level has an active waiter. "lease": the lease is held.
        The grant is one SQLite statement, so two callers never both get it. While the lease runs, the Claude
        sessions of that level are not handed their own messages (_launch_hold): the gateway forwards them."""
        _peer_name(peer)
        integrity = _text(integrity, "integrity")
        if self._live_gateways(integrity):
            return {"launch": False, "reason": "online"}
        now = self._clock()
        until = _stamp(now + timedelta(seconds=max(int(self.settings.gateway_lease_sec), 1)))
        if not self._db.grant_gateway_lease(integrity, peer, _stamp(now), until):
            return {"launch": False, "reason": "lease"}
        return {"launch": True, "name": gateway_name(integrity),
                "cwd": os.path.join(os.path.dirname(os.path.abspath(self.settings.db_path)), "gateway"),
                "lease_sec": max(int(self.settings.gateway_lease_sec), 1)}

    def _launch_hold(self, peer: str) -> float | None:
        """Seconds left of the gateway launch lease that holds back `peer`'s own messages, or None when it is not
        held. This is the only place of that rule: a Claude session of a level whose gateway is being launched
        leaves its messages pending, so they go through the gateway once it is up instead of showing as a prompt
        of the plugin; when the lease runs out without a gateway the session takes them itself again. Applies to an
        ordinary Claude peer whose level is known (the one _route_for needs too)."""
        row = self._db.get_peer(peer)
        if row is None or row["runtime"] != "claude":
            return None
        meta = _meta_of(row)
        integrity = meta.get("integrity")
        if not isinstance(integrity, str) or not integrity or _is_gateway(meta):
            return None
        now = self._clock()
        until = self._db.gateway_lease_until(integrity, _stamp(now))
        if until is None:
            return None
        return max((_parse_stamp(until) - now).total_seconds(), 0.05)

    def _routed_to(self, gateway: str) -> list[tuple[str, str]]:
        """(peer, handle) of the Claude peers with pending messages that are routed to `gateway`."""
        out = []
        sessions = None  # the session registry is read once, and only when some Claude peer has pending messages
        for row in self._db.list_peers():
            if row["peer"] == gateway or row["runtime"] != "claude" or not row["handle"]:
                continue
            if not self._due_ids(row["peer"]):
                continue
            if sessions is None:
                sessions = claude_sessions.scan(self.settings.claude_dirs)
            if self._route_for(row["peer"], sessions) == gateway:
                out.append((row["peer"], row["handle"]))
        return out

    # ------------------------------------------------------------------ wait
    async def wait(self, peer: str, handle: str, timeout: float = 60,
                   is_disconnected: Callable[[], Any] | None = None,
                   peek: bool = False, relay: bool | str = False, lease_sec: float | None = None) -> dict:
        """Blocking long-poll.
        Returns {"status": "messages"|"superseded"|"timeout", "messages": [...]}.
        - peek=True: when eligible messages exist, return {"status": "pending", "messages": []}
          without marking anything (a wake-only waiter; the host's hooks deliver and ack).
        - Unregistered peer -> peer_not_registered (409).
        - handle != the peer's current handle -> immediately "superseded" (the current waiter is not evicted).
        - Otherwise this call becomes the peer's single active waiter; an earlier
          active waiter for the peer resolves "superseded".
        - Eligible messages: deliveries for `peer` that are pending (not dead), on pairs that
          are not paused. If any exist now, or when one
          arrives before `timeout` (clamped to 0..wait_max_sec), they are claimed (_claim: delivered, a
          lease of lease_sec, one more attempt; message_delivered events) and returned. Each returned
          message carries the claimed delivery's "attempts" and "lease_until" at the top level.
        - Before claiming, `await is_disconnected()` (if given); if the
          client is gone, return without marking anything, so the messages stay
          pending for the next waiter.
        - A claimed message is not returned again while its lease runs. The claimer acks it, or nacks it
          (nack_message); a lease that runs out gives it back as a nack would (reclaim_expired, also done here
          before looking).
        - A Claude peer's waiter (relay=True or not: the flag is accepted from older mods and means nothing
          more) leaves its messages to the gateway _route_for picks, when there is one, and takes them itself
          otherwise, except while a gateway launch lease holds them back (_launch_hold). It never takes another
          peer's messages.
        - relay="only" (a gateway's waiter): takes nothing of its own. It claims, as "gw:<peer>", the pending
          messages of the Claude peers routed to it and returns them under
          "relay": [{"peer", "handle", "message"}]; the caller forwards each to that session, then acks it
          as that peer, or nacks it with relay=<itself>.
        - The call refreshes the peer's last_seen_at when it starts and when it returns.
        - waiter_active is announced (peer_updated) only when the waiter actually blocks, and
          announced off when that blocking waiter ends; waits that return at once emit nothing.
        """
        _text(peer, "peer")
        row = self._db.get_peer(peer)
        if row is None:
            raise BridgeError("peer_not_registered", 409, f"peer {peer!r} is not registered")
        try:
            requested = float(timeout)
        except (TypeError, ValueError):
            raise _invalid("timeout must be a number of seconds") from None
        if math.isnan(requested):  # NaN compares false with everything, so the deadline would never pass
            raise _invalid("timeout must be a number, not NaN")
        # +inf and -inf are accepted and clamped to 0..wait_max_sec like any other value.
        lease = self._lease_seconds(lease_sec)
        if handle != row["handle"]:
            return {"status": "superseded", "messages": []}  # no eviction of the current waiter
        budget = min(max(requested, 0.0), float(self.settings.wait_max_sec))
        loop = asyncio.get_running_loop()  # the deadline runs on loop time, not on the injected clock
        deadline = loop.time() + budget
        claude = row["runtime"] == "claude"
        waiter = _Waiter(claude, claude and relay == "only")
        previous = self._waiters.get(peer)
        self._waiters[peer] = waiter
        if previous is not None:
            previous.supersede()
        self._touch(peer)
        announced = False
        try:
            while True:
                waiter.event.clear()
                if waiter.superseded:
                    return {"status": "superseded", "messages": []}
                hold = None  # seconds a gateway launch holds this peer's own messages back
                self.reclaim_expired()
                routed = self._routed_to(peer) if waiter.only else []
                mine = [] if waiter.only else self._due_ids(peer)
                if mine and claude and not peek:
                    gateway = self._route_for(peer)
                    if gateway is not None:
                        self._waiters[gateway].wake()
                        mine = []  # a gateway of this peer's integrity level forwards them natively
                    else:
                        hold = self._launch_hold(peer)
                        if hold is not None:
                            mine = []  # one is being launched: they stay pending for it (_launch_hold)
                if mine or routed:
                    gone = is_disconnected() if is_disconnected is not None else False
                    if inspect.isawaitable(gone):
                        gone = await gone
                    if gone:  # nothing is marked, the messages stay pending
                        return {"status": "timeout", "messages": []}
                    if waiter.superseded:
                        return {"status": "superseded", "messages": []}
                    if peek:
                        return {"status": "pending", "messages": []}
                    claimed = self._claim(peer, handle, lease) if mine else []
                    forwards = [{"peer": target, "handle": target_handle, "message": message}
                                for target, target_handle in routed
                                for message in self._messages(
                                    self._claim(target, GATEWAY_CLAIM_PREFIX + peer, lease), target)]
                    if claimed or forwards:
                        result = {"status": "messages", "messages": self._messages(claimed, peer)}
                        if forwards:
                            result["relay"] = forwards
                        return result
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return {"status": "timeout", "messages": []}
                if not announced:
                    announced = True
                    self._announce_peer(peer)  # waiter_active is on now
                # A delivery a nack holds back is not woken for by anything the waiter can rely on (the timer of
                # _renotify_when_due runs on real time, the hold on the Bridge clock): sleep no longer than to it.
                held = self._until_due(None if waiter.only else peer)
                if hold is not None:  # and when the launch lease runs out, the peer takes its messages itself
                    held = hold if held is None else min(held, hold)
                try:
                    await asyncio.wait_for(waiter.event.wait(), remaining if held is None else min(remaining, held))
                except TimeoutError:
                    if held is None or deadline - loop.time() <= 0:
                        return {"status": "timeout", "messages": []}
        finally:
            if self._waiters.get(peer) is waiter:
                del self._waiters[peer]
                with contextlib.suppress(Exception):  # the Bridge may be closing
                    self._touch(peer)
                if waiter.only:
                    # No gateway waits now: the Claude peers that left their messages to it look again, and
                    # take them themselves unless the gateway's next poll is there first.
                    for other in self._waiters.values():
                        if getattr(other, "claude", False):
                            other.wake()
                if announced:
                    self._announce_peer(peer)  # waiter_active is off now

    def _due_ids(self, peer: str) -> list[str]:
        """The peer's pending messages that may be handed out now: not on a paused pair, not held back by a nack."""
        return self._db.pending_message_ids(peer, _stamp(self._clock()))

    def _claim(self, peer: str, claimed_by: str | None, lease_sec: int, ids: list[str] | None = None) -> list[str]:
        """Claim pending deliveries of `peer` (all the eligible ones, or those among `ids`): delivered now, a
        lease until now + lease_sec, one more attempt, claimed_by recorded, the last error cleared. Returns the
        ids claimed and emits message_delivered {"id", "peer", "delivered_at", "lease_until", "attempts"} for each."""
        moment = self._clock()
        now, lease_until = _stamp(moment), _stamp(moment + timedelta(seconds=lease_sec))
        with self._db.tx():
            claimed = [mid for mid in (self._db.pending_message_ids(peer, now) if ids is None else ids)
                       if self._db.claim(mid, peer, now, lease_until, claimed_by)]
        for message_id in claimed:
            self._emit("message_delivered", {
                "id": message_id, "peer": peer, "delivered_at": now, "lease_until": lease_until,
                "attempts": self._db.get_delivery(message_id, peer)["attempts"]})
        return claimed

    # ---------------------------------------------------------------- pauses
    def list_pauses(self) -> dict:
        """{"pauses": [{"a", "b", "paused_at", "paused_reason"}]}: only the paused pairs."""
        pauses = []
        for row in self._db.paused_pairs():
            view = _pair_view(row["thread"], row)
            pauses.append({key: view[key] for key in ("a", "b", "paused_at", "paused_reason")})
        return {"pauses": pauses}

    def resume_pair(self, a: str, b: str) -> dict:
        """Un-pause the pair {a, b} (order-free), emit pair_resumed, wake the active waiters of peers that
        have pending deliveries on it, and return the pair view. Resuming a pair that is not paused changes
        nothing and returns its view with paused false. Also restarts the breaker window, so the pair is not
        re-paused by the messages that tripped it."""
        _text(a, "a")
        _text(b, "b")
        key = _pair_key(a, b)
        row = self._db.thread_state(key)
        if row is None or not row["paused"]:
            return _pair_view(key, None)
        now = _stamp(self._clock())
        with self._db.tx():
            self._clear_pause(key, now)
        view = self._pair_snapshot(key)
        self._emit("pair_resumed", view)
        self._notify_pending(key, now)
        return view

    # ------------------------------------------------------------- internals
    def _messages(self, ids: list[str], for_peer: str | None = None) -> list[dict]:
        """Message dicts for `ids`, in that order. With for_peer (a wait or a pull by that peer), each also
        carries "attempts" and "lease_until" of that peer's own delivery at the top level."""
        rows = self._db.messages_by_ids(ids)
        grouped: dict[str, list[Any]] = {}
        for delivery in self._db.deliveries_for(ids):
            grouped.setdefault(delivery["message_id"], []).append(delivery)
        views = []
        for mid in ids:
            if mid not in rows:
                continue
            view = _message_view(rows[mid], grouped.get(mid, []))
            if for_peer is not None:
                own = next((d for d in view["deliveries"] if d["peer"] == for_peer), None)
                view["attempts"] = own["attempts"] if own is not None else 0
                view["lease_until"] = own["lease_until"] if own is not None else None
            views.append(view)
        return views

    def _pair_snapshot(self, key: str) -> dict:
        return _pair_view(key, self._db.thread_state(key))

    def _clear_pause(self, key: str, now: str) -> None:
        # The window restarts after this point. The rowid high-water mark is what
        # separates old from new messages, since timestamps only have whole seconds.
        self._db.clear_pause(key, now, self._db.max_rowid())

    def _notify(self, peer: str, message_id: str, now: str) -> None:
        seq = self._db.next_wake_seq(peer)  # durable before the file is written, so seq never goes backwards
        _write_wake_file(self.settings.wake_dir, peer, seq, message_id, now)
        waiter = self._waiters.get(peer)
        if waiter is not None:
            waiter.wake()
        gateway = self._route_for(peer)  # whether or not the peer itself waits: the gateway forwards natively
        if gateway is not None:
            self._waiters[gateway].wake()
        self._schedule_push(peer)

    def _notify_pending(self, key: str, now: str) -> None:
        """Notify every peer with a pending delivery on pair `key`, once each, naming its newest pending message."""
        latest: dict[str, str] = {}
        for row in self._db.pending_on_pair(key):  # insertion order: the last one per peer is the newest
            latest[row["peer"]] = row["message_id"]
        for peer, message_id in latest.items():
            self._notify(peer, message_id, now)

    # ------------------------------------------------------------ codex push
    # A Codex peer registered with meta.push (its launcher-owned app-server, see codex_push.py) gets its pending
    # messages pushed with `codex queue`, one at a time per peer and in order. Each push claims its message first,
    # so the hook's pull does not take it too; success acks it, failure gives it back to pending. After a failure
    # the peer is left alone until its handle or meta changes (a new registration), because the hooks deliver it.
    def _push_target(self, peer: str) -> dict | None:
        """meta.push of a peer that is not stored as offline, else None. Stored status, not the computed one: an
        idle Codex session stops refreshing last_seen_at, and the computed status would call it offline."""
        row = self._db.get_peer(peer)
        if row is None or row["status"] == "offline":
            return None
        push = json.loads(row["meta"]).get("push")
        if not isinstance(push, dict) or not all(isinstance(push.get(k), str) and push[k]
                                                 for k in ("remote", "token_file", "codex")):
            return None
        if codex_push.refusal(push) is not None:  # rows stored before the check existed are not trusted either
            return None
        return push

    def _schedule_push(self, peer: str) -> None:
        """Start the push drain for `peer` if it has a push target and pending messages, no drain runs for it, and
        its last failed push was for another handle or meta. No running event loop (synchronous callers): nothing."""
        if peer in self._push_tasks:
            return
        row = self._db.get_peer(peer)
        if row is None:
            return
        if self._push_blocked.get(peer) == (row["handle"], row["meta"]):
            return
        self._push_blocked.pop(peer, None)
        if self._push_target(peer) is None or not self._due_ids(peer):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._push_tasks[peer] = loop.create_task(self._push_drain(peer))

    async def _push_drain(self, peer: str) -> None:
        try:
            while True:
                target = self._push_target(peer)
                pending = self._due_ids(peer) if target is not None else []
                if not pending:
                    return
                message_id = pending[0]  # oldest first; paused pairs are already excluded
                message = self._db.get_message(message_id)
                row = self._db.get_peer(peer)
                handle, meta = row["handle"], row["meta"]
                moment = self._clock()
                lease_until = _stamp(moment + timedelta(seconds=self._lease_seconds(None)))
                with self._db.tx():  # a claim like any other: if this process dies mid-push, the lease returns it
                    if not self._db.claim(message_id, peer, _stamp(moment), lease_until, handle):
                        return
                text = codex_push.envelope(message_id, message["from_peer"], message["body"], peer)
                self._push_claims[peer] = message_id
                try:
                    queued, detail = await asyncio.to_thread(codex_push.run_queue, target, handle, text)
                finally:
                    self._push_claims.pop(peer, None)
                if queued:
                    self._emit("message_delivered", {
                        "id": message_id, "peer": peer, "delivered_at": _stamp(self._clock()),
                        "lease_until": lease_until,
                        "attempts": self._db.get_delivery(message_id, peer)["attempts"]})
                    self.ack_message(message_id, peer)
                    continue
                self._push_blocked[peer] = (handle, meta)  # before the give-back, which notifies the peer again
                self._release(message_id, peer, f"codex push failed: {detail}")
                _log.warning("codex push to %s failed; the message stays pending for the hooks: %s", peer, detail)
                return
        finally:
            self._push_tasks.pop(peer, None)


class Subscription:
    def __init__(self, on_close: Callable[["Subscription"], None]) -> None:
        self._queue: asyncio.Queue = asyncio.Queue()
        self._on_close = on_close

    async def get(self) -> dict:
        return await self._queue.get()

    def close(self) -> None:
        self._on_close(self)
