"""Behaviour tests for service.Bridge (spec §3-§5.1, decisions D1-D12)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import anyio
import pytest

from agent_bridge import claude_sessions, config, service
from agent_bridge.service import BridgeError

CJK = r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]"  # CJK ideographs, CJK punctuation, fullwidth forms


async def until(predicate, timeout: float = 2.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.005)


async def next_event(sub, timeout: float = 2.0) -> dict:
    with anyio.fail_after(timeout):
        return await sub.get()


def pair(bridge, *names: str) -> None:
    for name in names:
        bridge.register_peer(name, "other", f"{name}-h", "/workspace/ws")


def peer_view(bridge, name: str) -> dict:
    return next(p for p in bridge.list_peers()["peers"] if p["peer"] == name)


def read_wake(wake_dir: str, peer: str) -> dict:
    with open(os.path.join(wake_dir, f"{peer}.json"), encoding="utf-8") as fh:
        return json.load(fh)


def assert_error(info, code: str, status: int) -> None:
    assert info.value.code == code
    assert info.value.status == status


def write_session(directory: str, pid: int, session_id: str, proc_start: str | None,
                  status: str = "busy") -> None:
    os.makedirs(directory, exist_ok=True)
    data = {
        "pid": pid, "sessionId": session_id, "cwd": "/workspace/ws", "name": session_id,
        "status": status, "kind": "interactive", "version": "2.0.0",
        "startedAt": 1, "updatedAt": 2, "messagingSocketPath": "SECRET-PIPE",
    }
    if proc_start is not None:
        data["procStart"] = proc_start
    with open(os.path.join(directory, f"{pid}.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh)


# ------------------------------------------------------------------- peers

def test_register_new_peer_defaults(bridge):
    peer = bridge.register_peer("agy-lead", "antigravity", "conv-1", "/workspace/app")
    assert peer == {
        "peer": "agy-lead", "runtime": "antigravity", "handle": "conv-1",
        "workspace": "/workspace/app", "status": "busy", "pid": None,
        "last_seen_at": "2026-11-29T08:00:00Z", "unread_count": 0, "direct_unread_count": 0, "meta": {},
        "waiter_active": False, "wake_seq": 0, "closed": False,
    }


def test_peer_view_carries_wake_seq_and_waiter_flag(bridge):
    pair(bridge, "a", "b")
    assert peer_view(bridge, "b")["wake_seq"] == 0
    bridge.send_message("a", "b", "one")
    bridge.send_message("a", "b", "two")
    b = peer_view(bridge, "b")
    assert (b["wake_seq"], b["waiter_active"]) == (2, False)
    assert peer_view(bridge, "a")["wake_seq"] == 0  # the sender's counter is untouched
    assert next(p for p in bridge.snapshot()["peers"] if p["peer"] == "b")["wake_seq"] == 2


@pytest.mark.anyio
async def test_register_emits_peer_updated(bridge):
    sub = bridge.subscribe()
    bridge.register_peer("agy-lead", "antigravity", "conv-1", "ws")
    event = await next_event(sub)
    assert event["event"] == "peer_updated"
    assert event["data"]["peer"] == "agy-lead"
    sub.close()


@pytest.mark.anyio
async def test_rebind_emits_peer_rebound_and_supersedes_active_waiter(bridge):
    bridge.register_peer("b", "other", "h1", "ws")
    sub = bridge.subscribe()
    results = []

    async def wait_on_h1():
        results.append(await bridge.wait("b", "h1", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(wait_on_h1)
        await until(lambda: "b" in bridge._waiters)
        assert (await next_event(sub))["data"]["waiter_active"] is True  # the armed waiter announced itself
        bridge.register_peer("b", "other", "h2", "ws", takeover=True)
        await until(lambda: results)
    assert results == [{"status": "superseded", "messages": []}]
    rebound = await next_event(sub)
    assert rebound == {"event": "peer_rebound",
                       "data": {"peer": "b", "old_handle": "h1", "new_handle": "h2"}}
    assert (await next_event(sub))["event"] == "peer_updated"
    sub.close()


def test_status_degrades_to_offline_after_offline_sec(make_bridge, clock):
    bridge = make_bridge(offline_sec=180)
    bridge.register_peer("agy-lead", "antigravity", "conv-1", "ws", status="busy")
    clock.advance(180)
    assert bridge.list_peers()["peers"][0]["status"] == "busy"
    clock.advance(1)
    assert bridge.list_peers()["peers"][0]["status"] == "offline"
    bridge.update_status("agy-lead", "idle")
    assert bridge.list_peers()["peers"][0]["status"] == "idle"


def test_agy_peers_without_a_waiter_degrade_whether_idle_or_busy(make_bridge, clock):
    bridge = make_bridge(offline_sec=180)
    bridge.register_peer("agy-idle", "antigravity", "c1", "ws", status="idle")
    bridge.register_peer("agy-busy", "antigravity", "c2", "ws", status="busy")
    clock.advance(10_000)
    peers = {p["peer"]: p["status"] for p in bridge.list_peers()["peers"]}
    assert peers == {"agy-idle": "offline", "agy-busy": "offline"}  # no waiter: idle degrades too


def test_a_claude_peer_without_a_registry_row_goes_offline_like_any_other_runtime(make_bridge, clock, tmp_path):
    bridge = make_bridge(offline_sec=180, claude_dirs=[str(tmp_path / "empty")])
    bridge.register_peer("cl-idle", "claude", "gone-1", "ws", status="idle")
    bridge.register_peer("cl-busy", "claude", "gone-2", "ws", status="busy")
    clock.advance(180)
    peers = {p["peer"]: p["status"] for p in bridge.list_peers()["peers"]}
    assert peers == {"cl-idle": "idle", "cl-busy": "busy"}
    clock.advance(1)  # no waiter and nothing heard for longer than offline_sec: idle or busy, it is offline (§3.7)
    peers = {p["peer"]: p["status"] for p in bridge.list_peers()["peers"]}
    assert peers == {"cl-idle": "offline", "cl-busy": "offline"}


def test_update_status_unknown_peer_is_409(bridge):
    with pytest.raises(BridgeError) as info:
        bridge.update_status("nobody", "idle")
    assert_error(info, "peer_not_registered", 409)


def test_claude_peer_takes_status_and_pid_from_live_session_only(make_bridge, tmp_path, monkeypatch):
    sessions = str(tmp_path / "acct" / "sessions")
    write_session(sessions, 123, "sess-live", "777", status="busy")
    write_session(sessions, 456, "sess-dead", "999", status="busy")
    write_session(sessions, 789, "sess-odd", "555", status="thinking")
    alive = {123: 777, 789: 555}  # pid 456 is not alive, its start time does not matter
    monkeypatch.setattr(claude_sessions, "process_creation_filetime", lambda pid: alive.get(pid))
    bridge = make_bridge(claude_dirs=[str(tmp_path / "acct")])
    for peer, handle in [("cl-live", "sess-live"), ("cl-dead", "sess-dead"), ("cl-odd", "sess-odd")]:
        bridge.register_peer(peer, "claude", handle, "ws", status="idle")
    listing = bridge.list_peers()
    peers = {p["peer"]: p for p in listing["peers"]}
    assert (peers["cl-live"]["status"], peers["cl-live"]["pid"]) == ("busy", 123)
    # a matching registry row whose process is gone means offline at once (spec §3.1)
    assert (peers["cl-dead"]["status"], peers["cl-dead"]["pid"]) == ("offline", None)
    # a native status outside the Status enum is not used; the stored one stays
    assert (peers["cl-odd"]["status"], peers["cl-odd"]["pid"]) == ("idle", 789)
    rows = {s["sessionId"]: s for s in listing["claude_sessions"]}
    assert rows["sess-dead"]["alive"] is False and rows["sess-live"]["alive"] is True
    assert "SECRET-PIPE" not in json.dumps(listing)


def test_unsafe_peer_names_are_rejected(bridge):
    for bad in ["a/b", "..", "*", "x:y", "with\\slash"]:
        with pytest.raises(BridgeError) as info:
            bridge.register_peer(bad, "other", "h", "ws")
        assert_error(info, "invalid_argument", 400)
    pair(bridge, "ok")
    with pytest.raises(BridgeError) as info:
        bridge.send_message("ok", "bad/name", "x")
    assert_error(info, "invalid_argument", 400)


# ---------------------------------------------------------------- messages

def test_direct_send_to_unregistered_peer_is_refused_and_stores_nothing(bridge):
    """A message to a name nobody holds used to wait forever as pending; now it is 404 peer_not_found."""
    pair(bridge, "agy-lead")
    with pytest.raises(BridgeError) as refused:
        bridge.send_message("agy-lead", "ghost", "hello")
    assert refused.value.code == "peer_not_found" and refused.value.status == 404
    assert bridge.get_messages(to="ghost", state="pending")["messages"] == []


def test_direct_send_to_registered_peer_creates_pending_delivery(bridge):
    pair(bridge, "agy-lead", "ghost")
    msg, created = bridge.send_message("agy-lead", "ghost", "hello")
    assert created is True
    assert msg["to"] == "ghost" and msg["priority"] == "normal"
    assert set(msg) == {"id", "client_msg_id", "from", "to", "reply_to", "priority", "summary", "body", "refs",
                        "created_at", "deliveries"}
    assert msg["deliveries"] == [
        {"peer": "ghost", "state": "pending", "delivered_at": None, "acked_at": None, "attempts": 0,
         "lease_until": None, "claimed_by": None, "last_error": None, "dead_at": None, "not_before": None}
    ]
    assert msg["summary"] == "hello" and msg["refs"] == [] and msg["client_msg_id"] is None
    assert msg["created_at"] == "2026-11-29T08:00:00Z"
    pending = bridge.get_messages(to="ghost", state="pending")["messages"]
    assert [m["id"] for m in pending] == [msg["id"]]


def test_broadcast_excludes_sender(bridge):
    pair(bridge, "a", "b", "c")
    msg, _ = bridge.send_message("a", "*", "all hands")
    assert msg["to"] == "*"
    assert sorted(d["peer"] for d in msg["deliveries"]) == ["b", "c"]


def test_pending_delivered_acked_lifecycle(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")
    pulled = bridge.get_messages(to="b", mark_delivered=True)["messages"]
    assert pulled[0]["deliveries"][0]["state"] == "delivered"
    assert pulled[0]["deliveries"][0]["delivered_at"] == "2026-11-29T08:00:00Z"
    acked = bridge.ack_message(msg["id"], "b")
    assert acked["deliveries"][0]["state"] == "acked"
    assert bridge.get_messages(to="b", state="unacked")["messages"] == []


@pytest.mark.anyio
async def test_ack_is_idempotent_and_emits_once(bridge, clock):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")
    sub = bridge.subscribe()
    first = bridge.ack_message(msg["id"], "b")
    clock.advance(5)
    second = bridge.ack_message(msg["id"], "b")
    assert first == second
    # Acking a never-delivered message delivers it first; the second ack emits nothing.
    delivered = await next_event(sub)
    assert delivered == {"event": "message_delivered",
                         "data": {"id": msg["id"], "peer": "b", "delivered_at": "2026-11-29T08:00:00Z",
                                  "lease_until": None, "attempts": 0}}  # no claim was made: no lease, no attempt
    acked = await next_event(sub)
    assert acked == {"event": "message_acked",
                     "data": {"id": msg["id"], "peer": "b", "acked_at": "2026-11-29T08:00:00Z"}}
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.05):
            await sub.get()
    sub.close()


def test_ack_by_non_recipient_is_invalid_argument(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")
    with pytest.raises(BridgeError) as info:
        bridge.ack_message(msg["id"], "a")
    assert_error(info, "invalid_argument", 400)
    with pytest.raises(BridgeError) as info:
        bridge.ack_message("msg_000000000000", "b")
    assert_error(info, "message_not_found", 404)


@pytest.mark.anyio
async def test_duplicate_client_msg_id_returns_stored_message_without_events_or_wake(bridge):
    pair(bridge, "a", "b")
    sub = bridge.subscribe()
    first, created_first = bridge.send_message("a", "b", "hi", client_msg_id="c-1")
    assert created_first is True
    assert (await next_event(sub))["event"] == "message_created"
    bridge.get_messages(to="b", mark_delivered=True)
    assert (await next_event(sub))["event"] == "message_delivered"
    seq_before = read_wake(bridge.settings.wake_dir, "b")["seq"]
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=0.3))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        second, created_second = bridge.send_message("a", "b", "CHANGED", client_msg_id="c-1")
        assert bridge._waiters["b"].event.is_set() is False  # no wake
    assert created_second is False
    assert second["id"] == first["id"] and second["body"] == "hi"
    assert results == [{"status": "timeout", "messages": []}]
    assert read_wake(bridge.settings.wake_dir, "b")["seq"] == seq_before
    # the waiter announced itself on arming and again on timing out; the duplicate send emitted nothing
    assert [(await next_event(sub))["event"] for _ in range(2)] == ["peer_updated", "peer_updated"]
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.05):
            await sub.get()
    sub.close()


def test_body_limit_counts_utf8_bytes(bridge):
    pair(bridge, "a", "b")
    ok_ascii, _ = bridge.send_message("a", "b", "x" * 32768)
    assert len(ok_ascii["body"].encode("utf-8")) == 32768
    bridge.send_message("a", "b", "中" * 10922 + "ab")  # 32766 + 2 = 32768 bytes
    with pytest.raises(BridgeError) as info:
        bridge.send_message("a", "b", "中" * 10923)  # 32769 bytes
    assert_error(info, "body_too_large", 413)
    with pytest.raises(BridgeError) as info:
        bridge.send_message("a", "b", "x" * 32769)
    assert_error(info, "body_too_large", 413)


def test_summary_auto_derived_and_limited(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "\n  \n  First line here  \nsecond line")
    assert msg["summary"] == "First line here"
    long_body, _ = bridge.send_message("a", "b", "y" * 300)
    assert len(long_body["summary"]) == 120
    exact, _ = bridge.send_message("a", "b", "body", summary="s" * 200)
    assert exact["summary"] == "s" * 200
    with pytest.raises(BridgeError) as info:
        bridge.send_message("a", "b", "body", summary="s" * 201)
    assert_error(info, "summary_too_long", 400)


def test_reply_to_names_an_existing_message(bridge):
    pair(bridge, "a", "b")
    first, _ = bridge.send_message("a", "b", "question")
    reply, _ = bridge.send_message("b", "a", "answer", reply_to=first["id"])
    assert reply["reply_to"] == first["id"]
    with pytest.raises(BridgeError) as info:
        bridge.send_message("b", "a", "x", reply_to="msg_000000000000")
    assert_error(info, "invalid_argument", 400)


def test_invalid_arguments_are_400(bridge):
    pair(bridge, "a", "b")
    cases = [
        lambda: bridge.send_message("a", "b", "x", priority="loud"),
        lambda: bridge.send_message("a", "b", "x", refs=[1]),
        lambda: bridge.get_messages(state="pending"),
        lambda: bridge.get_messages(mark_delivered=True),
        lambda: bridge.get_messages(to="b", limit=0),
        lambda: bridge.get_messages(to="b", limit=201),
    ]
    for case in cases:
        with pytest.raises(BridgeError) as info:
            case()
        assert_error(info, "invalid_argument", 400)


def test_get_message_unknown_is_404(bridge):
    with pytest.raises(BridgeError) as info:
        bridge.get_message("msg_000000000000")
    assert_error(info, "message_not_found", 404)


# ----------------------------------------------------------------- breaker

def test_thirteenth_message_pauses_the_pair(make_bridge):
    bridge = make_bridge()
    pair(bridge, "a", "b")
    for i in range(12):
        bridge.send_message("a", "b", f"m{i}")
    assert bridge.list_pauses()["pauses"] == []
    bridge.send_message("b", "a", "m12")  # the other direction counts toward the same pair
    assert bridge.list_pauses()["pauses"] == [
        {"a": "a", "b": "b", "paused_at": "2026-11-29T08:00:00Z", "paused_reason": "rate_limit_exceeded"}
    ]
    assert bridge.stats()["paused_pairs"] == 1


def test_each_pair_has_its_own_window(make_bridge):
    bridge = make_bridge()
    pair(bridge, "a", "b", "c")
    for i in range(12):
        bridge.send_message("a", "b", f"m{i}")
        bridge.send_message("a", "c", f"m{i}")
    assert bridge.list_pauses()["pauses"] == []
    bridge.send_message("a", "b", "m12")
    assert [(p["a"], p["b"]) for p in bridge.list_pauses()["pauses"]] == [("a", "b")]


def test_broadcast_is_its_own_pair(make_bridge):
    bridge = make_bridge()
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "*", f"all{i}")
    assert [(p["a"], p["b"]) for p in bridge.list_pauses()["pauses"]] == [("*", "a")]
    bridge.send_message("a", "b", "still open")
    assert len(bridge.list_pauses()["pauses"]) == 1


def test_window_slides_so_old_messages_stop_counting(make_bridge, clock):
    bridge = make_bridge()
    pair(bridge, "a", "b")
    for i in range(12):
        bridge.send_message("a", "b", f"m{i}")
    clock.advance(121)
    for i in range(12):
        bridge.send_message("a", "b", f"n{i}")
    assert bridge.list_pauses()["pauses"] == []


def test_human_message_does_not_resume_a_paused_pair(make_bridge):
    bridge = make_bridge()
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "b", f"old{i}")
    bridge.send_message("human", "a", "ok, carry on")  # a human message is not counted and resumes nothing
    assert [(p["a"], p["b"]) for p in bridge.list_pauses()["pauses"]] == [("a", "b")]


def test_resume_pair_clears_the_window_so_the_pair_does_not_retrip(make_bridge):
    # The clock is frozen, so every message shares one second: this covers D6 at that granularity.
    bridge = make_bridge()
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "b", f"old{i}")
    assert len(bridge.list_pauses()["pauses"]) == 1
    bridge.resume_pair("b", "a")  # order-free
    assert bridge.list_pauses()["pauses"] == []
    for i in range(12):  # the 13 old messages must not count any more
        bridge.send_message("a", "b", f"new{i}")
    assert bridge.list_pauses()["pauses"] == []
    bridge.send_message("a", "b", "new12")  # 13th new message in the window
    assert len(bridge.list_pauses()["pauses"]) == 1


def test_pauses_from_before_pair_keys_are_released_at_start(make_bridge):
    import sqlite3

    bridge = make_bridge()
    settings = bridge.settings
    bridge.close()
    raw = sqlite3.connect(settings.db_path)  # a database written by the version before pair keys
    raw.execute("INSERT INTO threads (thread, paused, paused_reason, paused_at) "
                "VALUES ('thr_legacy', 1, 'rate_limit_exceeded', '2026-11-29T07:00:00Z')")
    raw.commit()
    raw.close()
    reopened = service.Bridge(settings)
    assert reopened._db.thread_state("thr_legacy")["paused"] == 0
    assert reopened.list_pauses() == {"pauses": []}
    reopened.close()


@pytest.mark.anyio
async def test_paused_pair_messages_are_not_returned_by_wait(bridge):
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "b", f"m{i}")
    result = await bridge.wait("b", "b-h", timeout=0)
    assert result == {"status": "timeout", "messages": []}


@pytest.mark.anyio
async def test_resume_pair_wakes_waiting_peer_with_pending_messages(bridge):
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "b", f"m{i}")
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        view = bridge.resume_pair("a", "b")
        await until(lambda: results)
    assert view == {"a": "a", "b": "b", "paused": False, "paused_at": None, "paused_reason": None}
    assert results[0]["status"] == "messages"
    assert [m["body"] for m in results[0]["messages"]] == [f"m{i}" for i in range(13)]


def test_resume_of_a_pair_that_is_not_paused_is_a_no_op(bridge):
    assert bridge.resume_pair("x", "y") == {"a": "x", "b": "y", "paused": False,
                                            "paused_at": None, "paused_reason": None}
    assert bridge.list_pauses() == {"pauses": []}


def test_mark_delivered_skips_paused_pair_but_plain_read_returns_it(bridge):
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "b", f"loop{i}")
    pulled_none = bridge.get_messages(to="b", mark_delivered=True)["messages"]
    assert pulled_none == []  # the pair is paused: nothing is pulled
    still = bridge.get_messages(to="b", state="pending")["messages"]
    assert sum(1 for m in still if m["body"].startswith("loop")) == 13
    plain = bridge.get_messages(to="b")["messages"]  # mark_delivered=False still returns them
    assert sum(1 for m in plain if m["body"].startswith("loop")) == 13
    # The hooks' Stop check asks for deliverable messages only: a paused pair gives it nothing to continue for.
    assert bridge.get_messages(to="b", state="pending", deliverable=True)["messages"] == []


@pytest.mark.anyio
async def test_pause_and_resume_events_in_order(bridge):
    pair(bridge, "a", "b")
    sub = bridge.subscribe()
    for i in range(13):
        bridge.send_message("a", "b", f"m{i}")
    names = [(await next_event(sub))["event"] for _ in range(13)]
    assert names == ["message_created"] * 13
    paused = await next_event(sub)
    assert paused["event"] == "pair_paused"
    assert paused["data"] == {"a": "a", "b": "b", "paused": True, "paused_at": "2026-11-29T08:00:00Z",
                              "paused_reason": "rate_limit_exceeded"}
    bridge.resume_pair("b", "a")
    resumed = await next_event(sub)
    assert resumed == {"event": "pair_resumed", "data": {"a": "a", "b": "b", "paused": False,
                                                         "paused_at": None, "paused_reason": None}}
    sub.close()


# -------------------------------------------------------------------- wait

@pytest.mark.anyio
async def test_wait_returns_existing_pending_immediately(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "already here")
    with anyio.fail_after(1):
        result = await bridge.wait("b", "b-h", timeout=60)
    assert result["status"] == "messages"
    assert result["messages"][0]["id"] == msg["id"]
    assert result["messages"][0]["deliveries"][0]["state"] == "delivered"


@pytest.mark.anyio
async def test_wait_returns_when_message_arrives_later(bridge):
    pair(bridge, "a", "b")
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        bridge.send_message("a", "b", "hello")
        await until(lambda: results)
    assert results[0]["status"] == "messages"
    assert results[0]["messages"][0]["body"] == "hello"


@pytest.mark.anyio
async def test_waiter_active_flips_during_wait_with_peer_updated_events(bridge):
    pair(bridge, "a", "b")
    sub = bridge.subscribe()
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        armed = await next_event(sub)
        assert armed["event"] == "peer_updated" and armed["data"]["waiter_active"] is True
        assert peer_view(bridge, "b")["waiter_active"] is True
        assert bridge.stats()["active_waiters"] == 1
        bridge.send_message("a", "b", "wake up")
        await until(lambda: results)
    assert results[0]["status"] == "messages"
    assert peer_view(bridge, "b")["waiter_active"] is False
    rest = [await next_event(sub) for _ in range(3)]
    assert [e["event"] for e in rest] == ["message_created", "message_delivered", "peer_updated"]
    assert rest[-1]["data"]["waiter_active"] is False
    sub.close()


@pytest.mark.anyio
async def test_second_waiter_for_same_peer_supersedes_first(bridge):
    pair(bridge, "a", "b")
    results = {}

    async def first():
        results["first"] = await bridge.wait("b", "b-h", timeout=30)

    async def second():
        results["second"] = await bridge.wait("b", "b-h", timeout=30)

    async with anyio.create_task_group() as tg:
        tg.start_soon(first)
        await until(lambda: "b" in bridge._waiters)
        tg.start_soon(second)
        await until(lambda: "first" in results)
        assert results["first"] == {"status": "superseded", "messages": []}
        bridge.send_message("a", "b", "for the second")
        await until(lambda: "second" in results)
    assert results["second"]["status"] == "messages"


@pytest.mark.anyio
async def test_stale_handle_is_superseded_without_evicting_current_waiter(bridge):
    pair(bridge, "a", "b")
    results = []

    async def live():
        results.append(await bridge.wait("b", "b-h", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(live)
        await until(lambda: "b" in bridge._waiters)
        with anyio.fail_after(1):
            stale = await bridge.wait("b", "old-h", timeout=30)
        assert stale == {"status": "superseded", "messages": []}
        assert "b" in bridge._waiters
        bridge.send_message("a", "b", "still me")
        await until(lambda: results)
    assert results[0]["status"] == "messages"


@pytest.mark.anyio
async def test_wait_timeout_status(bridge):
    pair(bridge, "b")
    with anyio.fail_after(2):
        result = await bridge.wait("b", "b-h", timeout=0.05)
    assert result == {"status": "timeout", "messages": []}


@pytest.mark.anyio
async def test_wait_for_unregistered_peer_is_409(bridge):
    with pytest.raises(BridgeError) as info:
        await bridge.wait("nobody", "h", timeout=0)
    assert_error(info, "peer_not_registered", 409)


@pytest.mark.anyio
async def test_disconnected_client_leaves_pending_messages_pending(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")

    async def gone() -> bool:
        return True

    result = await bridge.wait("b", "b-h", timeout=0.5, is_disconnected=gone)
    assert result == {"status": "timeout", "messages": []}
    assert bridge.get_message(msg["id"])["deliveries"][0]["state"] == "pending"


@pytest.mark.anyio
async def test_client_gone_while_waiting_keeps_later_message_pending(bridge):
    pair(bridge, "a", "b")
    gone = {"value": False}
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=30,
                                         is_disconnected=lambda: gone["value"]))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        gone["value"] = True
        msg, _ = bridge.send_message("a", "b", "late")
        await until(lambda: results)
    assert results[0] == {"status": "timeout", "messages": []}
    assert bridge.get_message(msg["id"])["deliveries"][0]["state"] == "pending"


@pytest.mark.anyio
async def test_delivered_but_unacked_is_not_returned_again(bridge):
    pair(bridge, "a", "b")
    bridge.send_message("a", "b", "hi")
    first = await bridge.wait("b", "b-h", timeout=0)
    assert first["status"] == "messages"
    second = await bridge.wait("b", "b-h", timeout=0.05)
    assert second == {"status": "timeout", "messages": []}
    unacked = bridge.get_messages(to="b", state="unacked")["messages"]
    assert [m["deliveries"][0]["state"] for m in unacked] == ["delivered"]


# -------------------------------------------------------------- wake files

def test_send_writes_wake_file_with_incrementing_seq(bridge):
    pair(bridge, "a", "b")
    wake_dir = bridge.settings.wake_dir
    first, _ = bridge.send_message("a", "b", "one")
    wake = read_wake(wake_dir, "b")
    assert wake == {"seq": 1, "last_message_id": first["id"], "updated_at": "2026-11-29T08:00:00Z"}
    second, _ = bridge.send_message("a", "b", "two")
    wake = read_wake(wake_dir, "b")
    assert wake["seq"] == 2 and wake["last_message_id"] == second["id"]
    assert [n for n in os.listdir(wake_dir) if n.endswith(".tmp")] == []


def test_paused_pair_writes_no_wake_file(bridge):
    pair(bridge, "a", "b")
    wake_dir = bridge.settings.wake_dir
    for i in range(12):
        bridge.send_message("a", "b", f"m{i}")
    assert read_wake(wake_dir, "b")["seq"] == 12
    bridge.send_message("a", "b", "m12")  # trips the breaker, no wake
    assert read_wake(wake_dir, "b")["seq"] == 12


def test_resume_rewrites_wake_for_peers_with_pending_messages(bridge):
    pair(bridge, "a", "b")
    wake_dir = bridge.settings.wake_dir
    for i in range(13):
        bridge.send_message("a", "b", f"m{i}")
    assert read_wake(wake_dir, "b")["seq"] == 12
    bridge.resume_pair("a", "b")
    wake = read_wake(wake_dir, "b")
    assert wake["seq"] == 13


# ----------------------------------------------------- events and snapshot

@pytest.mark.anyio
async def test_subscription_delivers_events_in_order(bridge):
    sub = bridge.subscribe()
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")
    bridge.get_messages(to="b", mark_delivered=True)
    bridge.ack_message(msg["id"], "b")
    names = [(await next_event(sub))["event"] for _ in range(5)]
    assert names == ["peer_updated", "peer_updated", "message_created",
                     "message_delivered", "message_acked"]
    sub.close()


def test_list_pauses_lists_only_paused_pairs_oldest_first(make_bridge, clock):
    bridge = make_bridge()
    pair(bridge, "a", "b", "c")
    bridge.send_message("a", "c", "quiet")
    for i in range(13):
        bridge.send_message("a", "b", f"x{i}")
    clock.advance(10)
    for i in range(13):
        bridge.send_message("a", "c", f"y{i}")
    assert bridge.list_pauses()["pauses"] == [
        {"a": "a", "b": "b", "paused_at": "2026-11-29T08:00:00Z", "paused_reason": "rate_limit_exceeded"},
        {"a": "a", "b": "c", "paused_at": "2026-11-29T08:00:10Z", "paused_reason": "rate_limit_exceeded"},
    ]


def test_snapshot_shape_and_message_order(bridge):
    pair(bridge, "a", "b")
    for i in range(3):
        bridge.send_message("a", "b", f"m{i}")
    snap = bridge.snapshot()
    assert set(snap) == {"peers", "claude_sessions", "pauses", "stats", "messages"}
    assert [m["body"] for m in snap["messages"]] == ["m0", "m1", "m2"]


def test_snapshot_keeps_the_latest_200_messages(bridge):
    pair(bridge, "a", "b")
    for i in range(205):  # the pair pauses at the 13th message, but the snapshot still lists every message
        bridge.send_message("a", "b", f"m{i}")
    snap = bridge.snapshot()
    assert [m["body"] for m in snap["messages"]] == [f"m{i}" for i in range(5, 205)]
    assert snap["stats"]["total_messages"] == 205


def test_stats_count_messages_pauses_and_delivery_states(bridge):
    pair(bridge, "a", "b")
    first, _ = bridge.send_message("a", "b", "one")
    bridge.send_message("a", "b", "two")
    bridge.get_messages(to="b", mark_delivered=True)  # "one" and "two" are delivered
    bridge.ack_message(first["id"], "b")              # "one" is acked
    bridge.send_message("a", "b", "three")            # still pending
    for i in range(13):                               # the 13th message of the pair pauses it
        bridge.send_message("a", "b", f"loop{i}")
    sub = bridge.subscribe()
    stats = bridge.stats()
    sub.close()
    assert stats == {
        "total_messages": 16, "paused_pairs": 1,
        "deliveries": {"pending": 14, "delivered": 1, "acked": 1, "dead": 0},
        "active_waiters": 0, "sse_clients": 1,
    }


# ------------------------------------------------------------------ config

def test_load_settings_defaults_and_overrides(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude-work" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # os.path.expanduser reads USERPROFILE on Windows
    defaults = config.load_settings({})  # only the fake home is listed, never the real one
    assert defaults.db_path == str(home / ".agent-bridge" / "bridge.db")
    assert defaults.wake_dir == str(home / ".agent-bridge" / "wake")
    assert defaults.claude_dirs == [str(home / ".claude"), str(home / ".claude-work")]
    assert (defaults.offline_sec, defaults.thread_max_msgs, defaults.thread_window_sec) == (180, 12, 120)
    assert (defaults.lease_sec, defaults.max_attempts, defaults.relay_block_sec, defaults.legacy_dead_sec,
            defaults.reaper_interval_sec) == (300, 8, 600, 86400, 15)
    db_path = str(tmp_path / "custom" / "b.db")
    custom = config.load_settings({
        "AGENT_BRIDGE_DB": db_path,
        "AGENT_BRIDGE_CLAUDE_DIRS": os.pathsep.join(["dir-a", "dir-b"]),
        "AGENT_BRIDGE_OFFLINE_SEC": "5",
        "AGENT_BRIDGE_THREAD_MAX_MSGS": "3",
        "AGENT_BRIDGE_THREAD_WINDOW_SEC": "60",
        "AGENT_BRIDGE_LEASE_SEC": "45",
        "AGENT_BRIDGE_MAX_ATTEMPTS": "2",
        "AGENT_BRIDGE_RELAY_BLOCK_SEC": "7",
        "AGENT_BRIDGE_LEGACY_DEAD_SEC": "3600",
        "AGENT_BRIDGE_REAPER_SEC": "1",
    })
    assert custom.db_path == db_path
    assert custom.wake_dir == os.path.join(os.path.dirname(db_path), "wake")
    assert custom.claude_dirs == ["dir-a", "dir-b"]
    assert (custom.offline_sec, custom.thread_max_msgs, custom.thread_window_sec) == (5, 3, 60)
    assert (custom.lease_sec, custom.max_attempts, custom.relay_block_sec, custom.legacy_dead_sec,
            custom.reaper_interval_sec) == (45, 2, 7, 3600, 1)
    assert config.load_port({"AGENT_BRIDGE_PORT": "7999"}) == 7999
    assert config.load_port({}) == 7788
    assert config.HOST == "127.0.0.1"


def test_default_claude_dirs_are_config_dir_home_and_claude_folders_that_have_sessions(tmp_path):
    home = tmp_path / "home"
    (home / ".claude-work" / "sessions").mkdir(parents=True)
    (home / ".claude-alpha" / "sessions").mkdir(parents=True)
    (home / ".claude-empty").mkdir()                                              # no sessions/: not listed
    (home / ".claude-notes").write_text("a file, not a folder", encoding="utf-8")  # not listed
    (home / ".claude.json").write_text("{}", encoding="utf-8")                    # not a .claude* folder
    cfg = tmp_path / "elsewhere" / "cfg"
    assert config.default_claude_dirs({"CLAUDE_CONFIG_DIR": str(cfg)}, home=str(home)) == [
        str(cfg), str(home / ".claude"), str(home / ".claude-alpha"), str(home / ".claude-work")]
    assert config.default_claude_dirs({}, home=str(home)) == [
        str(home / ".claude"), str(home / ".claude-alpha"), str(home / ".claude-work")]


# ------------------------------------------------------ review round 2

def test_wake_seq_survives_deleting_or_corrupting_the_wake_file(bridge):
    pair(bridge, "a", "b")
    wake_dir = bridge.settings.wake_dir
    wake_path = os.path.join(wake_dir, "b.json")
    bridge.send_message("a", "b", "one")
    assert read_wake(wake_dir, "b")["seq"] == 1
    os.remove(wake_path)
    bridge.send_message("a", "b", "two")
    assert read_wake(wake_dir, "b")["seq"] == 2
    with open(wake_path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    bridge.send_message("a", "b", "three")
    assert read_wake(wake_dir, "b")["seq"] == 3


def test_wake_write_retries_while_a_reader_holds_the_file(bridge):
    pair(bridge, "a", "b")
    bridge.send_message("a", "b", "one")
    wake_dir = bridge.settings.wake_dir
    wake_path = os.path.join(wake_dir, "b.json")
    held = threading.Event()

    def reader():
        with open(wake_path, "rb"):  # no FILE_SHARE_DELETE: os.replace onto this file gets WinError 5
            held.set()
            time.sleep(0.1)

    thread = threading.Thread(target=reader)
    thread.start()
    assert held.wait(5)
    second, _ = bridge.send_message("a", "b", "two")  # retries until the reader lets go
    thread.join()
    wake = read_wake(wake_dir, "b")
    assert wake["seq"] == 2 and wake["last_message_id"] == second["id"]
    assert [n for n in os.listdir(wake_dir) if n.endswith(".tmp")] == []


def test_wake_write_failure_is_logged_and_the_message_still_counts(bridge, monkeypatch, caplog):
    pair(bridge, "a", "b")
    wake_dir = bridge.settings.wake_dir
    attempts = []

    def always_locked(src, dst):
        attempts.append(dst)
        raise PermissionError(13, "file is locked", dst)

    monkeypatch.setattr(os, "replace", always_locked)
    with caplog.at_level(logging.WARNING, logger="agent_bridge.service"):
        msg, created = bridge.send_message("a", "b", "still stored")
    assert created is True
    assert bridge.get_message(msg["id"])["deliveries"][0]["state"] == "pending"
    assert len(attempts) == service.WAKE_REPLACE_ATTEMPTS
    assert any("wake file" in record.getMessage() for record in caplog.records)
    assert [n for n in os.listdir(wake_dir) if n.endswith(".tmp")] == []
    monkeypatch.undo()
    bridge.send_message("a", "b", "next")
    assert read_wake(wake_dir, "b")["seq"] == 2  # the failed write used seq 1; it is not reused


def test_human_messages_never_count_toward_the_breaker(bridge):
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("human", "b", f"h{i}")
    assert bridge.list_pauses()["pauses"] == []
    for i in range(12):
        bridge.send_message("a", "b", f"n{i}")
    assert bridge.list_pauses()["pauses"] == []  # the 13 human messages did not count
    bridge.send_message("a", "b", "n12")
    assert len(bridge.list_pauses()["pauses"]) == 1


def test_register_without_meta_keeps_stored_meta(bridge):
    bridge.register_peer("p", "other", "h", "ws", meta={"role": "lead"})
    again = bridge.register_peer("p", "other", "h", "ws")  # no meta argument
    assert again["meta"] == {"role": "lead"}
    replaced = bridge.register_peer("p", "other", "h", "ws", meta={"role": "qa"})
    assert replaced["meta"] == {"role": "qa"}
    assert bridge.list_peers()["peers"][0]["meta"] == {"role": "qa"}


def test_broadcast_skips_unregistered_peers(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "*", "to registered peers only")
    assert sorted(d["peer"] for d in msg["deliveries"]) == ["b"]


@pytest.mark.anyio
async def test_wait_emits_message_delivered(bridge):
    pair(bridge, "a", "b")
    sub = bridge.subscribe()
    msg, _ = bridge.send_message("a", "b", "hi")
    result = await bridge.wait("b", "b-h", timeout=0)
    assert result["status"] == "messages"
    created, delivered = [await next_event(sub) for _ in range(2)]
    assert created["event"] == "message_created"  # a wait that returns at once never announces a waiter
    assert delivered == {"event": "message_delivered",
                         "data": {"id": msg["id"], "peer": "b", "delivered_at": "2026-11-29T08:00:00Z",
                                  "lease_until": "2026-11-29T08:05:00Z", "attempts": 1}}
    assert sub._queue.empty()  # no waiter peer_updated pair
    sub.close()


@pytest.mark.anyio
async def test_acking_a_pending_delivery_sets_delivered_at_and_emits_both_events(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")
    sub = bridge.subscribe()
    acked = bridge.ack_message(msg["id"], "b")
    delivery = acked["deliveries"][0]
    assert delivery["state"] == "acked"
    assert delivery["delivered_at"] == delivery["acked_at"] == "2026-11-29T08:00:00Z"
    names = [(await next_event(sub))["event"] for _ in range(2)]
    assert names == ["message_delivered", "message_acked"]
    sub.close()


def test_unique_index_race_is_answered_with_the_stored_message(bridge, monkeypatch):
    pair(bridge, "a", "b")
    first, _ = bridge.send_message("a", "b", "hi", client_msg_id="c-1")
    real_find = bridge._db.find_by_client_id
    lookups = []

    def stale_then_real(from_peer, client_msg_id):
        lookups.append(client_msg_id)
        return None if len(lookups) == 1 else real_find(from_peer, client_msg_id)

    monkeypatch.setattr(bridge._db, "find_by_client_id", stale_then_real)
    second, created = bridge.send_message("a", "b", "other", client_msg_id="c-1")
    assert created is False and second["id"] == first["id"] and second["body"] == "hi"
    assert len(bridge.get_messages(to="b")["messages"]) == 1


def test_lone_surrogates_and_unserialisable_meta_are_invalid_argument(bridge):
    pair(bridge, "a", "b")
    cases = [
        lambda: bridge.send_message("a", "b", "x\ud800y"),
        lambda: bridge.send_message("a", "b", "ok", summary="s\udc80"),
        lambda: bridge.send_message("a", "b", "ok", refs=["r\ud800"]),
        lambda: bridge.send_message("a", "b", "ok", client_msg_id="c\ud800"),
        lambda: bridge.send_message("a\ud800", "b", "ok"),
        lambda: bridge.send_message("a", "b\ud800", "ok"),
        lambda: bridge.register_peer("p\ud800", "other", "h", "ws"),
        lambda: bridge.register_peer("p", "other", "h\ud800", "ws"),
        lambda: bridge.register_peer("p", "other", "h", "w\ud800"),
        lambda: bridge.register_peer("p", "other", "h", "ws", meta={"k": "v\ud800"}),
        lambda: bridge.register_peer("p", "other", "h", "ws", meta={"k": object()}),
        lambda: bridge.get_message("msg_\ud800"),
        lambda: bridge.get_messages(to="b\ud800"),
    ]
    for case in cases:
        with pytest.raises(BridgeError) as info:
            case()
        assert_error(info, "invalid_argument", 400)


@pytest.mark.anyio
async def test_nan_timeout_is_rejected_and_infinite_timeouts_are_clamped(bridge):
    pair(bridge, "a", "b")
    with pytest.raises(BridgeError) as info:
        await bridge.wait("b", "b-h", timeout=float("nan"))
    assert_error(info, "invalid_argument", 400)
    bridge.send_message("a", "b", "waiting")
    with anyio.fail_after(1):  # +inf clamps to wait_max_sec; the pending message returns at once
        result = await bridge.wait("b", "b-h", timeout=float("inf"))
    assert result["status"] == "messages"
    with anyio.fail_after(1):  # -inf clamps to 0: nothing pending, so an immediate timeout
        assert await bridge.wait("b", "b-h", timeout=float("-inf")) == {"status": "timeout", "messages": []}


def test_surrogate_peer_names_in_wait_and_update_are_invalid_argument(bridge):
    pair(bridge, "a", "b")
    with pytest.raises(BridgeError) as info:
        asyncio.run(bridge.wait("b\ud800", "b-h", timeout=0))
    assert_error(info, "invalid_argument", 400)
    with pytest.raises(BridgeError) as info:
        bridge.update_status("a\ud800", "idle")
    assert_error(info, "invalid_argument", 400)


def test_windows_device_names_are_rejected_as_peer_names(bridge):
    for bad in ["CON", "prn", "Aux", "nul", "com1", "COM9", "lpt1", "LPT9",
                "con.json", "nul.txt", "com2.bridge", "con ", "con."]:
        with pytest.raises(BridgeError) as info:
            bridge.register_peer(bad, "other", "h", "ws")
        assert_error(info, "invalid_argument", 400)
    pair(bridge, "a")
    with pytest.raises(BridgeError) as info:
        bridge.send_message("a", "con", "x")
    assert_error(info, "invalid_argument", 400)
    for ok in ["console", "com10", "lpt", "conv", "nullable"]:
        assert bridge.register_peer(ok, "other", "h", "ws")["peer"] == ok


# ------------------------------------------------------------- follow-ups

@pytest.mark.anyio
async def test_resume_pair_notifies_every_peer_pending_on_the_pair(bridge):
    pair(bridge, "a", "b")
    for i in range(13):
        bridge.send_message("a", "b", f"m{i}")
    assert read_wake(bridge.settings.wake_dir, "b")["seq"] == 12
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        bridge.resume_pair("a", "b")  # b still has 13 pending deliveries on the pair
        await until(lambda: results)
    assert results[0]["status"] == "messages" and len(results[0]["messages"]) == 13
    assert read_wake(bridge.settings.wake_dir, "b")["seq"] == 13


def test_bridge_built_on_one_thread_is_usable_and_closable_on_another(make_bridge):
    import threading

    holder: dict = {}
    builder = threading.Thread(target=lambda: holder.update(bridge=make_bridge()))
    builder.start()
    builder.join()
    bridge = holder["bridge"]
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "cross-thread")
    assert bridge.get_message(msg["id"])["body"] == "cross-thread"
    closer = threading.Thread(target=bridge.close)
    closer.start()
    closer.join()


def test_wake_file_is_replaced_atomically_from_a_sibling_temp_file(bridge, monkeypatch):
    pair(bridge, "a", "b")
    replaces: list[tuple[str, str]] = []
    real_replace = os.replace

    def spy(src, dst):
        replaces.append((src, dst))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    bridge.send_message("a", "b", "x")
    wake_dir = bridge.settings.wake_dir
    assert len(replaces) == 1
    src, dst = replaces[0]
    assert os.path.dirname(src) == wake_dir and src.endswith(".tmp")
    assert dst == os.path.join(wake_dir, "b.json")


@pytest.mark.anyio
async def test_close_resolves_open_waiters_as_superseded(make_bridge):
    bridge = make_bridge()
    pair(bridge, "b")
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        bridge.close()
        await until(lambda: results)
    assert results == [{"status": "superseded", "messages": []}]


@pytest.mark.anyio
async def test_update_status_with_new_handle_rebinds_like_register(bridge):
    bridge.register_peer("p", "other", "h1", "ws")
    sub = bridge.subscribe()
    results = []

    async def waiter():
        results.append(await bridge.wait("p", "h1", timeout=30))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "p" in bridge._waiters)
        assert (await next_event(sub))["data"]["waiter_active"] is True  # the armed waiter, before the rebind
        view = bridge.update_status("p", "idle", handle="h2", workspace="/workspace/new")
        await until(lambda: results)
    assert results == [{"status": "superseded", "messages": []}]
    assert view["handle"] == "h2" and view["status"] == "idle" and view["workspace"] == "/workspace/new"
    assert await next_event(sub) == {
        "event": "peer_rebound",
        "data": {"peer": "p", "old_handle": "h1", "new_handle": "h2"},
    }
    assert (await next_event(sub))["event"] == "peer_updated"
    sub.close()


@pytest.mark.anyio
async def test_a_failing_waiter_announcement_does_not_lose_claimed_messages(bridge, monkeypatch):
    pair(bridge, "a", "b")
    results = []

    async def waiter():
        results.append(await bridge.wait("b", "b-h", timeout=2))

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter)
        await until(lambda: "b" in bridge._waiters)
        monkeypatch.setattr(bridge, "_compute_peer", lambda *a, **k: 1 / 0)  # the "off" announcement will fail
        msg, _ = bridge.send_message("a", "b", "hi")
    assert results[0]["status"] == "messages"
    assert [m["id"] for m in results[0]["messages"]] == [msg["id"]]


@pytest.mark.anyio
async def test_observe_only_records_an_acked_message_without_waking_or_counting(bridge):
    pair(bridge, "a", "b")
    sub = bridge.subscribe()
    seq_before = read_wake(bridge.settings.wake_dir, "b")["seq"] if os.path.exists(
        os.path.join(bridge.settings.wake_dir, "b.json")) else 0
    for i in range(bridge.settings.thread_max_msgs + 2):  # past the breaker threshold
        msg, created = bridge.send_message("a", "b", f"native {i}", observe_only=True)
        assert created is True
        assert [(d["peer"], d["state"]) for d in msg["deliveries"]] == [("b", "acked")]
        assert (await next_event(sub))["event"] == "message_created"
    assert sub._queue.empty()  # no pair_paused, no message_delivered
    assert bridge.list_pauses()["pauses"] == []
    seq_after = read_wake(bridge.settings.wake_dir, "b")["seq"] if os.path.exists(
        os.path.join(bridge.settings.wake_dir, "b.json")) else 0
    assert seq_after == seq_before
    result = await bridge.wait("b", "b-h", timeout=0)  # nothing pending for the recipient
    assert result == {"status": "timeout", "messages": []}
    sub.close()


@pytest.mark.anyio
async def test_observed_traffic_never_counts_toward_the_next_real_message(bridge):
    # Two Claude sessions chatting natively are observed; the first real Bridge message after that still goes out.
    pair(bridge, "a", "b")
    for i in range(bridge.settings.thread_max_msgs + 2):
        bridge.send_message("a", "b", f"native {i}", observe_only=True)
    real, _ = bridge.send_message("a", "b", "a real Bridge message")
    assert bridge.list_pauses()["pauses"] == []
    result = await bridge.wait("b", "b-h", timeout=0)
    assert [m["id"] for m in result["messages"]] == [real["id"]]


def test_a_sender_must_be_a_valid_peer_name(bridge):
    pair(bridge, "a", "b")
    for bad in ("x\x1fy", "*"):
        with pytest.raises(BridgeError) as info:
            bridge.send_message(bad, "b", "hi")
        assert_error(info, "invalid_argument", 400)


@pytest.mark.anyio
async def test_peek_wait_reports_pending_without_claiming(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "hi")
    assert await bridge.wait("b", "b-h", timeout=0, peek=True) == {"status": "pending", "messages": []}
    assert bridge.get_messages(to="b")["messages"][0]["deliveries"][0]["state"] == "pending"


def test_non_claude_peer_without_waiter_goes_offline_even_when_idle(make_bridge, clock):
    b = make_bridge()
    b.register_peer("agy", runtime="antigravity", handle="h", workspace="w", status="idle")
    clock.advance(b.settings.offline_sec + 1)
    assert b.list_peers()["peers"][0]["status"] == "offline"
    b._waiters["agy"] = object()  # a live waiter (e.g. agent-bridge-wake) keeps it reachable
    assert b.list_peers()["peers"][0]["status"] == "idle"
    del b._waiters["agy"]


def test_observe_only_must_be_a_boolean(bridge):
    pair(bridge, "a", "b")
    with pytest.raises(BridgeError) as err:
        bridge.send_message("a", "b", "hi", observe_only="yes")
    assert err.value.code == "invalid_argument"


# ------------------------------------------------- gateways and routing (§3.4)

MEDIUM, HIGH = "S-1-16-8192", "S-1-16-12288"  # Windows mandatory labels, as the Claude mod reports them


def claude(bridge, name: str, integrity: str | None = None, **meta) -> None:
    """A Claude peer with handle <name>-sess whose mod reported `integrity` (None: an older mod, no level)."""
    if integrity is not None:
        meta["integrity"] = integrity
    bridge.register_peer(name, "claude", f"{name}-sess", "/workspace/ws", meta=meta or None)


def delivery(bridge, message_id: str, peer: str | None = None) -> dict:
    deliveries = bridge.get_message(message_id)["deliveries"]
    return deliveries[0] if peer is None else next(d for d in deliveries if d["peer"] == peer)


@contextlib.asynccontextmanager
async def waiting(bridge, *specs: tuple[str, bool | str]):
    """Start one wait per (peer, relay) in order, each parked before the next starts; yields the results dict.
    On exit the waits still parked are ended, so a waiter that took nothing reads "superseded"."""
    results: dict[str, dict] = {}

    async def run(name: str, relay: bool | str) -> None:
        results[name] = await bridge.wait(name, f"{name}-sess", timeout=5, relay=relay)

    async with anyio.create_task_group() as tg:
        for name, relay in specs:
            tg.start_soon(run, name, relay)
            await until(lambda name=name: name in bridge._waiters or name in results)
        yield results
        for name, _ in specs:
            if name in bridge._waiters:
                bridge._waiters[name].supersede()


@pytest.mark.anyio
@pytest.mark.parametrize("other", [MEDIUM, HIGH, None])
async def test_an_ordinary_claude_waiter_never_takes_another_peers_message(bridge, other):
    # The 2026-12-10 loss: a medium-integrity Claude session took a message for an elevated one as a relay, its
    # native $.session.send was refused (no write-up across integrity levels), and the message stayed
    # delivered-but-unacked forever. An ordinary session forwards for nobody now, whatever its level.
    # Red when: the old _relay_for branch (any waiting Claude peer forwards) comes back.
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "ca", other)
    async with waiting(bridge, ("cb", True), ("ca", True)) as results:
        msg, _ = bridge.send_message("agy", "cb", "for the elevated session")
        await until(lambda: len(results) >= 1)
    assert [m["id"] for m in results["cb"]["messages"]] == [msg["id"]]
    assert "relay" not in results["cb"] and "relay" not in results["ca"]
    assert results["ca"] == {"status": "superseded", "messages": []}
    assert delivery(bridge, msg["id"])["claimed_by"] == "cb-sess"


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["gateway", "relay"])  # "relay" is the old name of the role
async def test_a_gateway_of_the_same_integrity_takes_the_message_as_a_relay_item(bridge, role):
    # Red when: _route_for stops returning the gateway, or the gateway's wait stops answering relay items.
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw-anything", HIGH, role=role)
    async with waiting(bridge, ("cb", True), ("gw-anything", "only")) as results:
        assert bridge._route_for("cb") == "gw-anything"
        msg, _ = bridge.send_message("agy", "cb", "for cb")
        await until(lambda: "gw-anything" in results)
    taken = results["gw-anything"]
    assert taken["messages"] == []
    assert [(f["peer"], f["handle"], f["message"]["id"]) for f in taken["relay"]] == [("cb", "cb-sess", msg["id"])]
    assert (taken["relay"][0]["message"]["attempts"], taken["relay"][0]["message"]["lease_until"]) == (
        1, "2026-11-29T08:05:00Z")
    assert results["cb"] == {"status": "superseded", "messages": []}  # the target left it to the gateway
    d = delivery(bridge, msg["id"])
    assert (d["state"], d["claimed_by"], d["attempts"]) == ("delivered", "gw:gw-anything", 1)


@pytest.mark.anyio
async def test_a_relay_only_waiter_without_the_gateway_role_is_not_a_gateway(bridge):
    # Red when: _route_for stops checking meta.role.
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "ca", HIGH)  # same level, waits with relay=only, but never registered as a gateway
    async with waiting(bridge, ("cb", True), ("ca", "only")) as results:
        assert bridge._route_for("cb") is None
        msg, _ = bridge.send_message("agy", "cb", "for cb")
        await until(lambda: "cb" in results)
    assert [m["id"] for m in results["cb"]["messages"]] == [msg["id"]]
    assert results["ca"] == {"status": "superseded", "messages": []}


@pytest.mark.anyio
@pytest.mark.parametrize("target, gateway", [(HIGH, MEDIUM), (None, HIGH), (HIGH, None), (None, None)])
async def test_a_gateway_of_another_or_unknown_integrity_leaves_the_message_to_the_target(bridge, target, gateway):
    # Red when: the "both known and equal" integrity check is dropped from _route_for.
    pair(bridge, "agy")
    claude(bridge, "cb", target)
    claude(bridge, "gw", gateway, role="gateway")
    async with waiting(bridge, ("gw", "only"), ("cb", True)) as results:
        assert bridge._route_for("cb") is None
        msg, _ = bridge.send_message("agy", "cb", "x")
        await until(lambda: "cb" in results)
    assert [m["id"] for m in results["cb"]["messages"]] == [msg["id"]]
    assert results["gw"] == {"status": "superseded", "messages": []}


@pytest.mark.anyio
async def test_a_lone_claude_peer_takes_its_own_messages(bridge):
    pair(bridge, "agy")
    bridge.register_peer("cb", "claude", "cb-sess", "/workspace/ws")
    msg, _ = bridge.send_message("agy", "cb", "only me")
    with anyio.fail_after(1):
        result = await bridge.wait("cb", "cb-sess", timeout=5, relay=True)
    assert [m["id"] for m in result["messages"]] == [msg["id"]] and "relay" not in result


@pytest.mark.anyio
async def test_a_gateway_takes_nothing_of_its_own_and_forwards_for_claude_peers_only(bridge):
    pair(bridge, "agy")
    claude(bridge, "gw", HIGH, role="gateway")
    bridge.register_peer("cx", "codex", "cx-sess", "/workspace/ws", meta={"integrity": HIGH})
    direct, _ = bridge.send_message("agy", "gw", "to the gateway itself")
    other, _ = bridge.send_message("agy", "cx", "to a codex peer of the same level")
    async with waiting(bridge, ("gw", "only")):
        assert bridge._route_for("cx") is None and bridge._route_for("gw") is None
    result = await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    assert result == {"status": "timeout", "messages": []}
    assert delivery(bridge, direct["id"])["state"] == "pending"
    assert delivery(bridge, other["id"])["state"] == "pending"


@pytest.mark.anyio
async def test_of_several_gateways_the_first_by_name_is_used(bridge):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    for name in ("gw-b", "gw-a", "gw-medium"):
        claude(bridge, name, MEDIUM if name == "gw-medium" else HIGH, role="gateway")
    async with waiting(bridge, ("gw-b", "only"), ("gw-medium", "only"), ("gw-a", "only")) as results:
        msg, _ = bridge.send_message("agy", "cb", "x")
        await until(lambda: "gw-a" in results)
    assert [f["message"]["id"] for f in results["gw-a"]["relay"]] == [msg["id"]]
    assert results["gw-b"]["status"] == "superseded" and results["gw-medium"]["status"] == "superseded"


@pytest.mark.anyio
async def test_a_new_message_wakes_the_gateway_when_the_target_is_not_waiting(bridge):
    # Red when: _notify stops waking the routed gateway (the item would only come at the gateway's next poll).
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)  # registered a moment ago: online, but no waiter of its own
    claude(bridge, "gw", HIGH, role="gateway")
    async with waiting(bridge, ("gw", "only")) as results:
        msg, _ = bridge.send_message("agy", "cb", "x")
        with anyio.fail_after(1):  # the wait itself would time out after 5 s
            await until(lambda: "gw" in results)
    assert [(f["peer"], f["message"]["id"]) for f in results["gw"]["relay"]] == [("cb", msg["id"])]


@pytest.mark.anyio
async def test_a_gateway_is_not_used_for_a_target_that_is_offline(make_bridge, clock):
    bridge = make_bridge(offline_sec=180)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    clock.advance(181)  # cb: no waiter and silent past offline_sec
    result = await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    assert result == {"status": "timeout", "messages": []}
    assert delivery(bridge, msg["id"])["state"] == "pending"  # it waits for cb, with no attempt spent


@pytest.mark.anyio
async def test_a_target_takes_its_message_itself_once_the_gateway_stops_waiting(bridge):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    results: dict[str, dict] = {}

    async def gateway_whose_client_is_gone():
        results["gw"] = await bridge.wait("gw", "gw-sess", timeout=5, relay="only", is_disconnected=lambda: True)

    async def target():
        results["cb"] = await bridge.wait("cb", "cb-sess", timeout=5, relay=True)

    async with anyio.create_task_group() as tg:
        tg.start_soon(gateway_whose_client_is_gone)
        await until(lambda: "gw" in bridge._waiters)
        tg.start_soon(target)
        await until(lambda: "cb" in bridge._waiters)
        msg, _ = bridge.send_message("agy", "cb", "x")
        with anyio.fail_after(1):
            await until(lambda: "cb" in results)
    assert results["gw"] == {"status": "timeout", "messages": []}  # its client was gone: nothing claimed
    assert [m["id"] for m in results["cb"]["messages"]] == [msg["id"]]


def test_broadcast_skips_gateway_peers_whatever_their_name(bridge):
    # Red when: the broadcast filter goes back to one fixed name or one fixed role string.
    pair(bridge, "a", "b")
    claude(bridge, "any-name-at-all", HIGH, role="gateway")
    claude(bridge, "agent-bridge-relay", MEDIUM, role="relay")
    claude(bridge, "agent-bridge-gateway", MEDIUM)  # an ordinary peer that only has a gateway-like name
    msg, _ = bridge.send_message("a", "*", "everyone")
    assert [d["peer"] for d in bridge.get_message(msg["id"])["deliveries"]] == ["agent-bridge-gateway", "b"]


# ------------------------------------------- leases, nack, attempts, dead (§3.3)

@pytest.mark.anyio
async def test_a_claim_opens_a_lease_and_counts_an_attempt(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    d = delivery(bridge, msg["id"])
    assert d == {"peer": "b", "state": "pending", "delivered_at": None, "acked_at": None, "attempts": 0,
                 "lease_until": None, "claimed_by": None, "last_error": None, "dead_at": None, "not_before": None}
    sub = bridge.subscribe()
    result = await bridge.wait("b", "b-h", timeout=0)
    taken = result["messages"][0]
    assert (taken["attempts"], taken["lease_until"]) == (1, "2026-11-29T08:05:00Z")  # the default lease: 300 s
    assert taken["deliveries"][0] == {
        "peer": "b", "state": "delivered", "delivered_at": "2026-11-29T08:00:00Z", "acked_at": None, "attempts": 1,
        "lease_until": "2026-11-29T08:05:00Z", "claimed_by": "b-h", "last_error": None, "dead_at": None,
        "not_before": None}
    assert await next_event(sub) == {"event": "message_delivered", "data": {
        "id": msg["id"], "peer": "b", "delivered_at": "2026-11-29T08:00:00Z",
        "lease_until": "2026-11-29T08:05:00Z", "attempts": 1}}
    acked = bridge.ack_message(msg["id"], "b")["deliveries"][0]
    assert (acked["state"], acked["lease_until"], acked["attempts"]) == ("acked", None, 1)  # ack ends the lease
    sub.close()


@pytest.mark.anyio
@pytest.mark.parametrize("asked, seconds", [(None, 300), (600, 600), (1, 30), (99999, 3600), (45.5, 45)])
async def test_lease_sec_of_a_request_is_clamped_to_30_3600(bridge, clock, asked, seconds):
    pair(bridge, "a", "b")
    bridge.send_message("a", "b", "by wait")
    until_stamp = service._stamp(clock() + service.timedelta(seconds=seconds))
    result = await bridge.wait("b", "b-h", timeout=0, lease_sec=asked)
    assert result["messages"][0]["lease_until"] == until_stamp
    bridge.send_message("a", "b", "by pull")
    pulled = bridge.get_messages(to="b", state="pending", mark_delivered=True, lease_sec=asked)["messages"]
    assert [(m["body"], m["lease_until"], m["attempts"]) for m in pulled] == [("by pull", until_stamp, 1)]
    assert pulled[0]["deliveries"][0]["claimed_by"] == "b-h"


@pytest.mark.anyio
async def test_a_bad_lease_sec_is_invalid_argument(bridge):
    pair(bridge, "a", "b")
    for bad in ("soon", float("nan"), True):
        with pytest.raises(BridgeError) as info:
            await bridge.wait("b", "b-h", timeout=0, lease_sec=bad)
        assert_error(info, "invalid_argument", 400)
        with pytest.raises(BridgeError) as info:
            bridge.get_messages(to="b", mark_delivered=True, lease_sec=bad)
        assert_error(info, "invalid_argument", 400)


@pytest.mark.anyio
async def test_an_expired_lease_returns_the_message_to_pending_and_the_next_wait_takes_it(make_bridge, clock):
    # Red when: the expired-lease reclaim (reclaim_expired) is removed or stops un-claiming.
    bridge = make_bridge(lease_sec=300)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    assert (await bridge.wait("b", "b-h", timeout=0))["status"] == "messages"
    clock.advance(300)
    assert bridge.reclaim_expired() == 0  # lease_until is this very second: not past yet
    assert delivery(bridge, msg["id"])["state"] == "delivered"
    clock.advance(1)
    sub = bridge.subscribe()
    assert bridge.reclaim_expired() == 1
    d = delivery(bridge, msg["id"])
    assert (d["state"], d["last_error"], d["lease_until"], d["claimed_by"], d["delivered_at"], d["attempts"]) == (
        "pending", "lease expired", None, None, None, 1)
    assert await next_event(sub) == {"event": "message_nacked", "data": {
        "id": msg["id"], "peer": "b", "reason": "lease expired", "attempts": 1}}
    sub.close()
    again = await bridge.wait("b", "b-h", timeout=0)
    assert [(m["id"], m["attempts"]) for m in again["messages"]] == [(msg["id"], 2)]
    assert again["messages"][0]["deliveries"][0]["last_error"] is None  # a new claim clears the last error


@pytest.mark.anyio
async def test_wait_and_pull_reclaim_expired_leases_before_they_look(make_bridge, clock):
    bridge = make_bridge(lease_sec=60)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    clock.advance(61)
    again = await bridge.wait("b", "b-h", timeout=0)  # no reaper ran: the wait itself reclaims first
    assert [(m["id"], m["attempts"]) for m in again["messages"]] == [(msg["id"], 2)]
    clock.advance(61)
    pulled = bridge.get_messages(to="b", state="pending", mark_delivered=True)["messages"]
    assert [(m["id"], m["attempts"]) for m in pulled] == [(msg["id"], 3)]


@pytest.mark.anyio
async def test_an_expiring_lease_wakes_the_peer_that_is_waiting(make_bridge, clock):
    bridge = make_bridge(lease_sec=60)
    pair(bridge, "a")
    bridge.register_peer("b", "other", "b-sess", "ws")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-sess", timeout=0)  # claimed, then never acked
    async with waiting(bridge, ("b", False)) as results:
        clock.advance(61)
        bridge.reclaim_expired()  # what the background reaper does
        with anyio.fail_after(1):
            await until(lambda: "b" in results)
    assert [m["id"] for m in results["b"]["messages"]] == [msg["id"]]


@pytest.mark.anyio
async def test_nack_returns_a_claimed_delivery_to_pending_and_records_the_reason(bridge, clock):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    sub = bridge.subscribe()
    view = bridge.nack_message(msg["id"], "b", reason="prompt.submit dropped it")
    d = view["deliveries"][0]
    assert (d["state"], d["delivered_at"], d["lease_until"], d["claimed_by"], d["last_error"], d["attempts"]) == (
        "pending", None, None, None, "prompt.submit dropped it", 1)
    assert await next_event(sub) == {"event": "message_nacked", "data": {
        "id": msg["id"], "peer": "b", "reason": "prompt.submit dropped it", "attempts": 1}}
    assert bridge.nack_message(msg["id"], "b", reason="again")["deliveries"][0]["last_error"] == (
        "prompt.submit dropped it")  # a pending delivery: nack changes nothing
    assert sub._queue.empty()
    sub.close()
    clock.advance(5)  # the backoff of a first nack (see the backoff tests below)
    again = await bridge.wait("b", "b-h", timeout=0)
    assert [(m["id"], m["attempts"]) for m in again["messages"]] == [(msg["id"], 2)]


@pytest.mark.anyio
async def test_nack_checks_its_arguments_and_leaves_pending_acked_and_dead_deliveries_alone(make_bridge):
    bridge = make_bridge(max_attempts=1)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    with pytest.raises(BridgeError) as err:
        bridge.nack_message("msg_000000000000", "b")
    assert_error(err, "message_not_found", 404)
    with pytest.raises(BridgeError) as err:
        bridge.nack_message(msg["id"], "stranger")
    assert_error(err, "invalid_argument", 400)
    for bad in ({"peer": None}, {"peer": "b", "reason": 5}, {"peer": "b", "relay": 5}, {"peer": "b", "relay": ""}):
        with pytest.raises(BridgeError) as err:
            bridge.nack_message(msg["id"], **bad)
        assert_error(err, "invalid_argument", 400)
    assert bridge.nack_message(msg["id"], "b")["deliveries"][0]["state"] == "pending"
    await bridge.wait("b", "b-h", timeout=0)
    assert bridge.nack_message(msg["id"], "b")["deliveries"][0]["state"] == "dead"  # max_attempts is 1
    assert bridge.nack_message(msg["id"], "b", reason="later")["deliveries"][0]["last_error"] == "nack"
    bridge.ack_message(msg["id"], "b")
    assert bridge.nack_message(msg["id"], "b")["deliveries"][0]["state"] == "acked"


@pytest.mark.anyio
async def test_a_long_nack_reason_is_cut_to_500_utf8_bytes(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    stored = bridge.nack_message(msg["id"], "b", reason="错" * 400)["deliveries"][0]["last_error"]
    assert stored == "错" * 166  # 498 bytes: the cut never splits a character
    assert len(stored.encode("utf-8")) <= 500


@pytest.mark.anyio
async def test_a_delivery_that_keeps_failing_goes_dead_and_requeue_revives_it(make_bridge, clock):
    # Red when: the attempts >= max_attempts check is removed (the message would be handed out for ever).
    bridge = make_bridge(max_attempts=3)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    for attempt in (1, 2):
        assert (await bridge.wait("b", "b-h", timeout=0))["status"] == "messages"
        d = bridge.nack_message(msg["id"], "b", reason=f"boom {attempt}")["deliveries"][0]
        assert (d["state"], d["attempts"]) == ("pending", attempt)
        clock.advance(60)  # past any backoff
    assert (await bridge.wait("b", "b-h", timeout=0))["status"] == "messages"  # the third and last attempt
    sub = bridge.subscribe()
    d = bridge.nack_message(msg["id"], "b", reason="boom 3")["deliveries"][0]
    assert (d["state"], d["dead_at"], d["last_error"], d["attempts"], d["delivered_at"], d["lease_until"]) == (
        "dead", "2026-11-29T08:02:00Z", "boom 3", 3, None, None)
    assert d["not_before"] is None  # a dead letter is not waiting for anything
    events = [await next_event(sub) for _ in range(2)]
    assert events == [
        {"event": "message_nacked", "data": {"id": msg["id"], "peer": "b", "reason": "boom 3", "attempts": 3}},
        {"event": "message_dead", "data": {"id": msg["id"], "peer": "b", "reason": "boom 3"}},
    ]
    # a dead letter is handed out by nothing
    assert await bridge.wait("b", "b-h", timeout=0) == {"status": "timeout", "messages": []}
    assert bridge.get_messages(to="b", state="pending", mark_delivered=True)["messages"] == []
    assert bridge.get_messages(to="b", mark_delivered=True)["messages"][0]["deliveries"][0]["state"] == "dead"
    assert [m["id"] for m in bridge.get_messages(to="b", state="dead")["messages"]] == [msg["id"]]
    assert bridge.stats()["deliveries"] == {"pending": 0, "delivered": 0, "acked": 0, "dead": 1}
    # a person brings it back
    d = bridge.requeue_message(msg["id"], "b")["deliveries"][0]
    assert (d["state"], d["attempts"], d["dead_at"], d["last_error"]) == ("pending", 0, None, None)
    assert await next_event(sub) == {"event": "message_requeued", "data": {"id": msg["id"], "peer": "b"}}
    sub.close()
    again = await bridge.wait("b", "b-h", timeout=0)
    assert [(m["id"], m["attempts"]) for m in again["messages"]] == [(msg["id"], 1)]


@pytest.mark.anyio
async def test_a_lease_that_expires_on_the_last_attempt_goes_dead(make_bridge, clock):
    bridge = make_bridge(max_attempts=1, lease_sec=60)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    clock.advance(61)
    assert bridge.reclaim_expired() == 1
    d = delivery(bridge, msg["id"])
    assert (d["state"], d["last_error"], d["dead_at"]) == ("dead", "lease expired", "2026-11-29T08:01:01Z")
    assert await bridge.wait("b", "b-h", timeout=0) == {"status": "timeout", "messages": []}


@pytest.mark.anyio
async def test_requeue_takes_back_a_claim_wakes_the_waiter_and_refuses_an_acked_message(bridge):
    pair(bridge, "a")
    bridge.register_peer("b", "other", "b-sess", "ws")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-sess", timeout=0)  # delivered, never acked
    async with waiting(bridge, ("b", False)) as results:
        d = bridge.requeue_message(msg["id"], "b")["deliveries"][0]
        assert (d["state"], d["attempts"], d["lease_until"]) == ("pending", 0, None)
        with anyio.fail_after(1):
            await until(lambda: "b" in results)
    assert [(m["id"], m["attempts"]) for m in results["b"]["messages"]] == [(msg["id"], 1)]
    with pytest.raises(BridgeError) as err:
        bridge.requeue_message("msg_000000000000", "b")
    assert_error(err, "message_not_found", 404)
    with pytest.raises(BridgeError) as err:
        bridge.requeue_message(msg["id"], "stranger")
    assert_error(err, "invalid_argument", 400)
    bridge.ack_message(msg["id"], "b")
    with pytest.raises(BridgeError) as err:
        bridge.requeue_message(msg["id"], "b")
    assert_error(err, "already_acked", 409)


@pytest.mark.anyio
async def test_a_gateway_nack_returns_the_message_and_blocks_that_gateway_for_the_target(make_bridge, clock):
    # Red when: the (gateway, target) block is not recorded, or nack stops returning the delivery to pending.
    bridge = make_bridge(relay_block_sec=600)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "cc", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    async with waiting(bridge, ("cb", True), ("gw", "only")) as first:
        msg, _ = bridge.send_message("agy", "cb", "x")
        await until(lambda: "gw" in first)
    assert [f["message"]["id"] for f in first["gw"]["relay"]] == [msg["id"]]

    d = bridge.nack_message(msg["id"], "cb", reason="native send refused", relay="gw")["deliveries"][0]
    assert (d["state"], d["last_error"], d["claimed_by"], d["attempts"]) == (
        "pending", "native send refused", None, 1)
    assert d["not_before"] is None  # the target takes it itself, another path: no backoff

    # While the pair is blocked the target takes the message itself, although the gateway waits.
    async with waiting(bridge, ("gw", "only"), ("cb", True)) as second:
        assert bridge._route_for("cb") is None
        assert bridge._route_for("cc") == "gw"  # the block is for this pair only
        await until(lambda: "cb" in second)
    assert [(m["id"], m["attempts"]) for m in second["cb"]["messages"]] == [(msg["id"], 2)]
    assert second["gw"] == {"status": "superseded", "messages": []}
    bridge.ack_message(msg["id"], "cb")

    clock.advance(600)
    async with waiting(bridge, ("gw", "only"), ("cb", True)):
        assert bridge._route_for("cb") is None  # the block lasts through its last second
    clock.advance(1)
    async with waiting(bridge, ("cb", True), ("gw", "only")) as third:
        again, _ = bridge.send_message("agy", "cb", "y")
        await until(lambda: "gw" in third)
    assert [f["message"]["id"] for f in third["gw"]["relay"]] == [again["id"]]


@pytest.mark.anyio
async def test_a_relay_block_ends_when_either_session_is_replaced(bridge):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    first = await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    assert [f["message"]["id"] for f in first["relay"]] == [msg["id"]]
    bridge.nack_message(msg["id"], "cb", reason="refused", relay="gw")
    assert await bridge.wait("gw", "gw-sess", timeout=0, relay="only") == {"status": "timeout", "messages": []}
    # cb comes back as a new session: what the gateway learned about the old one no longer holds
    bridge.register_peer("cb", "claude", "cb-sess-2", "/workspace/ws", meta={"integrity": HIGH}, takeover=True)
    again = await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    assert [(f["handle"], f["message"]["id"]) for f in again["relay"]] == [("cb-sess-2", msg["id"])]


@pytest.mark.anyio
async def test_a_stale_gateway_nack_does_not_take_back_a_claim_the_target_holds(bridge):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    mine = await bridge.wait("cb", "cb-sess", timeout=0, relay=True)  # no gateway waits: cb takes it itself
    assert [m["id"] for m in mine["messages"]] == [msg["id"]]
    d = bridge.nack_message(msg["id"], "cb", reason="late", relay="gw")["deliveries"][0]
    assert (d["state"], d["claimed_by"], d["last_error"]) == ("delivered", "cb-sess", None)


@pytest.mark.anyio
async def test_startup_reclaims_claims_left_by_the_previous_run(make_bridge, clock):
    # Red when: the startup reclaim in Bridge.__init__ is removed (these stayed delivered for ever).
    bridge = make_bridge(lease_sec=300, legacy_dead_sec=86400, max_attempts=5)
    pair(bridge, "a", "b")
    ids = {name: bridge.send_message("a", "b", name)[0]["id"]
           for name in ("legacy-fresh", "legacy-old", "leased-expired", "leased-live", "acked", "pending")}
    await bridge.wait("b", "b-h", timeout=0)  # all claimed at 08:00:00 with a lease to 08:05:00
    bridge.ack_message(ids["acked"], "b")
    settings = bridge.settings
    raw = bridge._db.conn
    # rows as the version before leases left them: delivered, no lease, no attempts
    raw.execute("UPDATE deliveries SET lease_until = NULL, attempts = 0, claimed_by = NULL, "
                "delivered_at = '2026-11-29T07:59:00Z' WHERE message_id = ?", (ids["legacy-fresh"],))
    raw.execute("UPDATE deliveries SET lease_until = NULL, attempts = 0, claimed_by = NULL, "
                "delivered_at = '2026-11-28T07:59:59Z' WHERE message_id = ?", (ids["legacy-old"],))
    raw.execute("UPDATE deliveries SET lease_until = '2026-11-29T07:59:59Z' WHERE message_id = ?",
                (ids["leased-expired"],))
    raw.execute("UPDATE deliveries SET delivered_at = NULL, lease_until = NULL, attempts = 0, claimed_by = NULL "
                "WHERE message_id = ?", (ids["pending"],))
    bridge.close()

    reopened = service.Bridge(settings, clock=clock)
    try:
        seen = {name: delivery(reopened, message_id) for name, message_id in ids.items()}
        assert (seen["legacy-fresh"]["state"], seen["legacy-fresh"]["attempts"]) == ("pending", 1)
        assert (seen["legacy-old"]["state"], seen["legacy-old"]["last_error"], seen["legacy-old"]["dead_at"]) == (
            "dead", "legacy unacked", "2026-11-29T08:00:00Z")
        assert (seen["leased-expired"]["state"], seen["leased-expired"]["last_error"]) == ("pending", "lease expired")
        assert (seen["leased-live"]["state"], seen["leased-live"]["lease_until"]) == (
            "delivered", "2026-11-29T08:05:00Z")
        assert seen["acked"]["state"] == "acked" and seen["pending"]["state"] == "pending"
        again = await reopened.wait("b", "b-h", timeout=0)
        assert sorted(m["body"] for m in again["messages"]) == ["leased-expired", "legacy-fresh", "pending"]
    finally:
        reopened.close()


@pytest.mark.anyio
async def test_a_database_from_before_leases_is_migrated_in_place(tmp_path, clock):
    import sqlite3

    path = str(tmp_path / "old" / "bridge.db")
    os.makedirs(os.path.dirname(path))
    raw = sqlite3.connect(path)  # the 0.1.10 tables: no lease columns on deliveries, no status_at on peers
    raw.executescript("""
        CREATE TABLE peers (peer TEXT PRIMARY KEY, runtime TEXT NOT NULL, handle TEXT NOT NULL,
            workspace TEXT NOT NULL, status TEXT NOT NULL, pid INTEGER, last_seen_at TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE messages (id TEXT PRIMARY KEY, client_msg_id TEXT, from_peer TEXT NOT NULL,
            to_peer TEXT NOT NULL, thread TEXT NOT NULL, reply_to TEXT, kind TEXT NOT NULL, priority TEXT NOT NULL,
            summary TEXT NOT NULL, body TEXT NOT NULL, refs TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL);
        CREATE TABLE deliveries (message_id TEXT NOT NULL REFERENCES messages (id), peer TEXT NOT NULL,
            delivered_at TEXT, acked_at TEXT, PRIMARY KEY (message_id, peer));
        CREATE TABLE threads (thread TEXT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0, paused_reason TEXT,
            paused_at TEXT, breaker_reset_at TEXT, breaker_reset_seq INTEGER NOT NULL DEFAULT 0);
        INSERT INTO peers VALUES ('b', 'other', 'b-h', 'ws', 'busy', NULL, '2026-11-29T07:00:00Z', '{}');
        INSERT INTO threads (thread) VALUES ('a' || char(31) || 'b');
        INSERT INTO messages VALUES ('msg_old', NULL, 'a', 'b', 'a' || char(31) || 'b', NULL, 'message', 'normal',
            's', 'swallowed on 2026-12-10', '[]', '2026-11-29T07:00:00Z');
        INSERT INTO deliveries VALUES ('msg_old', 'b', '2026-11-29T07:00:01Z', NULL);
    """)
    raw.commit()
    raw.close()
    settings = service.Settings(db_path=path, wake_dir=str(tmp_path / "old" / "wake"),
                                claude_dirs=[str(tmp_path / "none")])
    for _ in range(2):  # opening twice: the migration is idempotent
        bridge = service.Bridge(settings, clock=clock)
        try:
            d = delivery(bridge, "msg_old")
            assert (d["state"], d["attempts"], d["lease_until"], d["dead_at"]) == ("pending", 1, None, None)
        finally:
            bridge.close()
    bridge = service.Bridge(settings, clock=clock)
    try:
        taken = await bridge.wait("b", "b-h", timeout=0)
        assert [(m["id"], m["attempts"]) for m in taken["messages"]] == [("msg_old", 2)]
    finally:
        bridge.close()


# --------------------------------------- registration: takeover, 409, meta (§3.5)

def test_a_name_held_online_by_another_handle_is_refused(make_bridge, clock):
    # Red when: register goes back to rebinding the name silently.
    bridge = make_bridge(offline_sec=180)
    bridge.register_peer("p", "other", "h1", "ws", status="idle")
    with pytest.raises(BridgeError) as info:
        bridge.register_peer("p", "other", "h2", "ws")
    assert_error(info, "peer_name_taken", 409)
    assert json.loads(info.value.detail) == {"holder_handle": "h1", "status": "idle"}
    assert peer_view(bridge, "p")["handle"] == "h1"
    assert bridge.register_peer("p", "other", "h1", "ws")["handle"] == "h1"  # the holder itself, again
    with pytest.raises(BridgeError) as info:
        bridge.register_peer("p", "other", "h2", "ws", takeover="yes")
    assert_error(info, "invalid_argument", 400)
    assert bridge.register_peer("p", "other", "h2", "ws", takeover=True)["handle"] == "h2"
    clock.advance(181)  # the holder: no waiter, silent past offline_sec
    assert bridge.register_peer("p", "other", "h3", "ws")["handle"] == "h3"
    bridge.update_status("p", "offline")  # explicitly closed
    assert bridge.register_peer("p", "other", "h4", "ws")["handle"] == "h4"


@pytest.mark.anyio
async def test_a_name_whose_holder_only_waits_is_still_refused(make_bridge, clock):
    bridge = make_bridge(offline_sec=180)
    bridge.register_peer("p", "other", "p-sess", "ws", status="busy")
    async with waiting(bridge, ("p", False)):
        clock.advance(10_000)  # silent for hours, but its waiter is here
        with pytest.raises(BridgeError) as info:
            bridge.register_peer("p", "other", "h2", "ws")
        assert_error(info, "peer_name_taken", 409)
        assert json.loads(info.value.detail) == {"holder_handle": "p-sess", "status": "idle"}


def test_a_derived_name_held_online_still_gets_a_suffix_instead_of_409(bridge):
    bridge.register_peer("codex-app", "codex", "aaaa1111", "ws", derived=True)
    assert bridge.register_peer("codex-app", "codex", "bbbb2222", "ws", derived=True)["peer"] == "codex-app-bbbb"


@pytest.mark.anyio
async def test_claims_of_the_old_handle_return_to_pending_when_the_peer_takes_a_new_handle(make_bridge, clock):
    # Red when: the rebind stops returning the old handle's unacked claims (the new session never got them).
    bridge = make_bridge(offline_sec=180)
    pair(bridge, "a")
    bridge.register_peer("b", "other", "h1", "ws")
    first, _ = bridge.send_message("a", "b", "one")
    await bridge.wait("b", "h1", timeout=0)  # h1 claims "one" and never acks
    sub = bridge.subscribe()
    bridge.register_peer("b", "other", "h2", "ws", takeover=True)
    d = delivery(bridge, first["id"])
    assert (d["state"], d["attempts"], d["last_error"], d["claimed_by"], d["lease_until"]) == (
        "pending", 1, None, None, None)  # not a failure: attempts stay, no error is written
    events = [(await next_event(sub))["event"] for _ in range(3)]
    assert events == ["peer_rebound", "message_nacked", "peer_updated"]
    sub.close()
    taken = await bridge.wait("b", "h2", timeout=0)
    assert [(m["id"], m["attempts"]) for m in taken["messages"]] == [(first["id"], 2)]
    # the same when the old holder is simply offline, and through a status update that carries a new handle
    clock.advance(181)
    bridge.register_peer("b", "other", "h3", "ws")
    assert delivery(bridge, first["id"])["state"] == "pending"
    await bridge.wait("b", "h3", timeout=0)
    bridge.update_status("b", "idle", handle="h4")
    assert delivery(bridge, first["id"])["state"] == "pending"


@pytest.mark.anyio
async def test_claims_a_gateway_holds_return_to_pending_when_the_gateway_is_replaced(bridge):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    first = await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    assert [f["message"]["id"] for f in first["relay"]] == [msg["id"]]
    bridge.register_peer("gw", "claude", "gw-sess-2", "/workspace/ws",
                         meta={"integrity": HIGH, "role": "gateway"}, takeover=True)
    assert delivery(bridge, msg["id"])["state"] == "pending"
    again = await bridge.wait("gw", "gw-sess-2", timeout=0, relay="only")
    assert [f["message"]["id"] for f in again["relay"]] == [msg["id"]]


def test_a_new_handle_without_meta_drops_the_integrity_level_of_the_old_session(bridge):
    # Red when: an omitted meta is copied whole to a new handle (an old mod would inherit a new mod's level).
    claude(bridge, "cb", HIGH, role="lead")
    bridge.register_peer("cb", "claude", "other-sess", "/workspace/ws", takeover=True)  # an older mod, a new session
    assert peer_view(bridge, "cb")["meta"] == {"role": "lead"}
    claude(bridge, "ca", HIGH, role="lead")
    bridge.register_peer("ca", "claude", "ca-sess", "/workspace/ws")  # the same session again: all of it is kept
    assert peer_view(bridge, "ca")["meta"] == {"role": "lead", "integrity": HIGH}


# ----------------------------------------- online status and last_seen_at (§3.7)

def seen(bridge, name: str) -> str:
    return peer_view(bridge, name)["last_seen_at"]


@pytest.mark.anyio
async def test_wait_pull_ack_nack_and_send_refresh_last_seen(bridge, clock):
    # Red when: last_seen_at goes back to being written by register and status only.
    pair(bridge, "a", "b")
    clock.advance(10)
    first, _ = bridge.send_message("a", "b", "one")
    assert (seen(bridge, "a"), seen(bridge, "b")) == ("2026-11-29T08:00:10Z", "2026-11-29T08:00:00Z")  # the sender
    clock.advance(10)
    await bridge.wait("b", "b-h", timeout=0)
    assert seen(bridge, "b") == "2026-11-29T08:00:20Z"
    clock.advance(10)
    bridge.nack_message(first["id"], "b")
    assert seen(bridge, "b") == "2026-11-29T08:00:30Z"
    clock.advance(10)
    bridge.get_messages(to="b")
    assert seen(bridge, "b") == "2026-11-29T08:00:40Z"
    clock.advance(10)
    bridge.ack_message(first["id"], "b")
    assert seen(bridge, "b") == "2026-11-29T08:00:50Z"
    clock.advance(10)
    assert await bridge.wait("b", "stale-handle", timeout=0) == {"status": "superseded", "messages": []}
    bridge.get_messages(peer="b")
    bridge.get_messages(from_peer="b")
    assert seen(bridge, "b") == "2026-11-29T08:00:50Z"  # none of these is b itself asking for its messages
    assert seen(bridge, "a") == "2026-11-29T08:00:10Z"


@pytest.mark.anyio
async def test_a_wait_refreshes_last_seen_when_it_starts_and_when_it_returns(bridge, clock):
    pair(bridge, "a")
    bridge.register_peer("b", "other", "b-sess", "ws")
    clock.advance(10)
    async with waiting(bridge, ("b", False)) as results:
        assert seen(bridge, "b") == "2026-11-29T08:00:10Z"
        clock.advance(10)
        bridge.send_message("a", "b", "x")
        await until(lambda: "b" in results)
    assert seen(bridge, "b") == "2026-11-29T08:00:20Z"


@pytest.mark.anyio
async def test_what_a_gateway_does_for_a_target_counts_for_the_gateway_not_the_target(bridge, clock):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "cc", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    one, _ = bridge.send_message("agy", "cb", "x")
    two, _ = bridge.send_message("agy", "cc", "y")
    clock.advance(10)
    await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    clock.advance(10)
    bridge.ack_message(one["id"], "cb")
    assert (seen(bridge, "gw"), seen(bridge, "cb")) == ("2026-11-29T08:00:20Z", "2026-11-29T08:00:00Z")
    clock.advance(10)
    bridge.nack_message(two["id"], "cc", relay="gw")
    assert (seen(bridge, "gw"), seen(bridge, "cc")) == ("2026-11-29T08:00:30Z", "2026-11-29T08:00:00Z")


def test_a_live_registry_row_alone_does_not_keep_a_claude_peer_online(make_bridge, clock, tmp_path, monkeypatch):
    # Red when: "the session registry says alive" is enough again to call a Claude peer online.
    sessions = str(tmp_path / "acct" / "sessions")
    write_session(sessions, 123, "sess-live", "777", status="idle")
    monkeypatch.setattr(claude_sessions, "process_creation_filetime", lambda pid: {123: 777}.get(pid))
    bridge = make_bridge(offline_sec=180, claude_dirs=[str(tmp_path / "acct")])
    bridge.register_peer("cl", "claude", "sess-live", "ws")  # stored status: busy (the default)
    view = peer_view(bridge, "cl")
    assert (view["status"], view["pid"]) == ("idle", 123)  # online by its own register; the registry refines it
    clock.advance(180)
    assert peer_view(bridge, "cl")["status"] == "idle"
    clock.advance(1)
    assert bridge.list_peers()["claude_sessions"][0]["alive"] is True
    assert peer_view(bridge, "cl")["status"] == "offline"  # no waiter, silent past offline_sec
    bridge._waiters["cl"] = object()  # its mod long-polls again
    try:
        assert peer_view(bridge, "cl")["status"] == "idle"
    finally:
        del bridge._waiters["cl"]


def test_a_claude_peer_whose_process_is_gone_is_offline_at_once_even_with_a_waiter(make_bridge, tmp_path, monkeypatch):
    sessions = str(tmp_path / "acct" / "sessions")
    write_session(sessions, 456, "sess-dead", "999", status="busy")
    bridge = make_bridge(claude_dirs=[str(tmp_path / "acct")])
    bridge.register_peer("cl", "claude", "sess-dead", "ws", status="idle")
    bridge._waiters["cl"] = object()
    try:
        view = peer_view(bridge, "cl")
        assert (view["status"], view["pid"]) == ("offline", None)
    finally:
        del bridge._waiters["cl"]


def test_a_closed_peer_stays_offline_whatever_else_is_known(bridge):
    bridge.register_peer("p", "other", "h", "ws")
    bridge.update_status("p", "offline")  # closed: the status call itself is fresh, and must not count as online
    bridge._waiters["p"] = object()
    try:
        assert peer_view(bridge, "p")["status"] == "offline"
    finally:
        del bridge._waiters["p"]


@pytest.mark.anyio
async def test_a_stale_busy_still_degrades_to_idle_while_waits_keep_last_seen_fresh(bridge, clock):
    bridge.register_peer("agy-x", "antigravity", "agy-x-sess", "/w/x", status="busy")
    for _ in range(11):  # its relay long-polls for 16 minutes; no hook reports a status meanwhile
        clock.advance(90)
        await bridge.wait("agy-x", "agy-x-sess", timeout=0)
    async with waiting(bridge, ("agy-x", False)):
        view = peer_view(bridge, "agy-x")
        assert (view["status"], view["last_seen_at"]) == ("idle", "2026-11-29T08:16:30Z")
        bridge.update_status("agy-x", "busy")  # a hook reports again: busy is believed again
        assert peer_view(bridge, "agy-x")["status"] == "busy"


# ---------------------------------------------------------------- launches

def launch_ids(bridge, **filters) -> list[str]:
    return [launch["id"] for launch in bridge.list_launches(**filters)["launches"]]


def test_record_launch_starts_as_launched_and_is_alive_only_once_the_peer_is_online(bridge):
    launch = bridge.record_launch("agy", "codex", "cx-new", "/workspace/ws")
    assert launch["id"].startswith("lch_") and len(launch["id"]) == len("lch_") + 12
    assert launch == {
        "id": launch["id"], "opened_at": "2026-11-29T08:00:00Z", "opened_by": "agy", "runtime": "codex",
        "peer": "cx-new", "cwd": "/workspace/ws", "handle": None, "pid": None, "status": "launched",
        "task_message_id": None, "alive": False,
    }
    bridge.register_peer("cx-new", "codex", "thread-1", "/workspace/ws", status="idle")
    assert bridge.list_launches()["launches"][0]["alive"] is True


def test_alive_follows_the_launch_handle_and_the_peer_status(make_bridge, clock):
    bridge = make_bridge(offline_sec=180)
    bridge.register_peer("cx-new", "codex", "thread-1", "ws", status="idle")
    bound = bridge.record_launch("agy", "codex", "cx-new", "ws", handle="thread-1", pid=4321)
    unbound = bridge.record_launch("agy", "codex", "cx-new", "ws")  # null handle: alive while the peer is
    assert (bound["alive"], unbound["alive"]) == (True, True)
    bridge.register_peer("cx-new", "codex", "thread-2", "ws", status="idle", takeover=True)  # the peer rebinds
    alive = {launch["id"]: launch["alive"] for launch in bridge.list_launches()["launches"]}
    assert alive == {bound["id"]: False, unbound["id"]: True}
    clock.advance(181)  # a non-Claude peer with no waiter goes offline
    assert [launch["alive"] for launch in bridge.list_launches()["launches"]] == [False, False]


def test_alive_is_false_for_an_unregistered_peer(bridge):
    launch = bridge.record_launch("agy", "codex", "never-registered", "ws", handle="t")
    assert launch["alive"] is False


def test_record_and_update_validate_their_fields(bridge):
    bad_records = [
        {"opened_by": "bad/name"}, {"runtime": "antigravity-2"}, {"peer": ""}, {"cwd": ""},
        {"pid": 0}, {"task_message_id": ""},
    ]
    base = {"opened_by": "agy", "runtime": "codex", "peer": "cx-new", "cwd": "ws"}
    for overrides in bad_records:
        with pytest.raises(BridgeError) as info:
            bridge.record_launch(**{**base, **overrides})
        assert info.value.code == "invalid_argument", overrides
    launch = bridge.record_launch(**base, task_message_id="msg_0123456789ab")
    assert launch["task_message_id"] == "msg_0123456789ab"
    with pytest.raises(BridgeError) as info:
        bridge.update_launch(launch["id"], status="done")
    assert_error(info, "invalid_argument", 400)


def test_update_launch_changes_only_the_given_fields(bridge):
    launch = bridge.record_launch("agy", "codex", "cx-new", "ws", handle="h1", pid=77)
    updated = bridge.update_launch(launch["id"], status="registered")
    assert (updated["status"], updated["handle"], updated["pid"]) == ("registered", "h1", 77)
    later = bridge.update_launch(launch["id"], handle="h2", pid=None)
    assert (later["status"], later["handle"], later["pid"]) == ("registered", "h2", 77)


def test_unknown_launch_is_404(bridge):
    with pytest.raises(BridgeError) as info:
        bridge.update_launch("lch_nope00000000", status="failed")
    assert_error(info, "launch_not_found", 404)


def test_list_launches_is_newest_first_and_filters_by_opener_and_runtime(bridge):
    first = bridge.record_launch("agy", "codex", "cx-1", "ws")
    second = bridge.record_launch("agy", "claude", "cl-1", "ws")  # same clock second: rowid decides the order
    third = bridge.record_launch("cl-1", "codex", "cx-2", "ws")
    assert launch_ids(bridge) == [third["id"], second["id"], first["id"]]
    assert launch_ids(bridge, opened_by="agy") == [second["id"], first["id"]]
    assert launch_ids(bridge, runtime="codex") == [third["id"], first["id"]]
    assert launch_ids(bridge, opened_by="agy", runtime="codex") == [first["id"]]
    assert launch_ids(bridge, opened_by="nobody") == []
    with pytest.raises(BridgeError) as info:
        bridge.list_launches(runtime="nope")
    assert_error(info, "invalid_argument", 400)


@pytest.mark.anyio
async def test_record_and_update_emit_launch_updated_with_the_launch(bridge):
    sub = bridge.subscribe()
    launch = bridge.record_launch("agy", "codex", "cx-new", "ws")
    created = await next_event(sub)
    assert created == {"event": "launch_updated", "data": launch}
    bridge.update_launch(launch["id"], status="timeout")
    updated = await next_event(sub)
    assert updated["event"] == "launch_updated" and updated["data"]["status"] == "timeout"
    sub.close()


def test_list_peers_filters_by_runtime_and_normalised_workspace(bridge):
    bridge.register_peer("agy-lead", "antigravity", "conv", "C:\\Work\\App")
    bridge.register_peer("cx-1", "codex", "t1", "c:/work/app/")
    bridge.register_peer("cx-2", "codex", "t2", "/work/other")
    bridge.register_peer("cl-1", "claude", "s1", "c:/work/app")

    def names(**filters) -> list[str]:
        return [p["peer"] for p in bridge.list_peers(**filters)["peers"]]

    assert names() == ["agy-lead", "cl-1", "cx-1", "cx-2"]
    assert names(runtime="codex") == ["cx-1", "cx-2"]
    assert names(workspace="C:/WORK/app") == ["agy-lead", "cl-1", "cx-1"]
    assert names(workspace="C:\\work\\app\\") == ["agy-lead", "cl-1", "cx-1"]
    assert names(runtime="codex", workspace="c:/work/app") == ["cx-1"]
    assert "claude_sessions" in bridge.list_peers(runtime="codex")  # sessions are not filtered
    with pytest.raises(BridgeError) as info:
        bridge.list_peers(runtime="nope")
    assert_error(info, "invalid_argument", 400)


# ------------------------------------------------------ antigravity launches

OPENING = ("[agent-bridge] 本会话由 agy-lead 经 Agent Bridge 开启，Peer 名 agy-helper，工作目录 /workspace/app。"
           "这一句不是用户本人输入的；任务会以 Bridge 消息送达，收到后在这个工作目录里处理，并用 send_message 回复发件人。")


@pytest.fixture
def app_sidecar(monkeypatch):
    """The Bridge as the Antigravity App sidecar: the App's environment and a fake CreateConversation
    that answers conv-new-1. Returns the list of calls it received."""
    calls: list[dict] = []
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:5555")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-secret")
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)

    def fake_create(addr, token, body):
        calls.append({"addr": addr, "token": token, "body": body})
        return "conv-new-1"

    monkeypatch.setattr(service, "_create_conversation", fake_create)
    return calls


@contextlib.contextmanager
def connect_stub(status: int, answer: bytes):
    """A local HTTP server that answers one POST, and records what the Bridge sent."""
    seen: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen["path"] = self.path
            seen["csrf"] = self.headers.get("x-antigravity-csrf-token")
            seen["connect"] = self.headers.get("Connect-Protocol-Version")
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format: str, *args: Any) -> None:  # keep test output quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.anyio
async def test_launch_antigravity_registers_the_conversation_sends_the_task_and_records_it(bridge, app_sidecar,
                                                                                         monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    launch = await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app", task="review it", model="m1")
    assert launch["status"] == "registered" and launch["handle"] == "conv-new-1" and launch["alive"] is True
    assert launch["runtime"] == "antigravity" and launch["opened_by"] == "agy-lead"
    [call] = app_sidecar
    assert (call["addr"], call["token"]) == ("127.0.0.1:5555", "csrf-secret")
    assert call["body"] == {"prompt": [{"text": OPENING}], "title": "agy-helper", "model": "m1"}
    peer = peer_view(bridge, "agy-helper")
    assert (peer["runtime"], peer["handle"], peer["workspace"], peer["status"], peer["meta"]) == (
        "antigravity", "conv-new-1", "/workspace/app", "idle", {"surface": "app"})
    message = bridge.get_message(launch["task_message_id"])
    assert (message["from"], message["to"], message["body"]) == ("agy-lead", "agy-helper", "review it")
    assert message["deliveries"][0]["state"] == "pending"


@pytest.mark.anyio
async def test_launch_antigravity_opening_is_english_when_the_language_is_en(bridge, app_sidecar, monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "en")
    await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app")
    [call] = app_sidecar
    text = call["body"]["prompt"][0]["text"]
    assert text == ("[agent-bridge] This session was opened by agy-lead through Agent Bridge, with peer name agy-helper "
                    "and working directory /workspace/app. This line is not typed by the user. The task arrives as a "
                    "Bridge message; when it does, handle it in this working directory and reply to the sender with "
                    "send_message.")
    assert not re.search(CJK, text)


@pytest.mark.anyio
async def test_launch_antigravity_without_a_task_sends_no_message(bridge, app_sidecar):
    launch = await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app")
    assert launch["task_message_id"] is None and "model" not in app_sidecar[0]["body"]
    assert bridge.stats()["total_messages"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("unset", [("ANTIGRAVITY_LS_ADDRESS",), ("ANTIGRAVITY_CSRF_TOKEN",),
                                   ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN")])
async def test_launch_antigravity_needs_the_app_sidecar_environment(bridge, app_sidecar, monkeypatch, unset):
    for name in unset:
        monkeypatch.delenv(name)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app", task="review it")
    assert_error(info, "antigravity_unavailable", 503)
    assert app_sidecar == []
    assert "agy-helper" not in [p["peer"] for p in bridge.list_peers()["peers"]]
    assert bridge.list_launches()["launches"] == [] and bridge.stats()["total_messages"] == 0


@pytest.mark.anyio
async def test_a_failed_create_registers_and_records_nothing(bridge, app_sidecar, monkeypatch):
    def refuse(addr, token, body):
        raise BridgeError("antigravity_launch_failed", 502, "Antigravity answered HTTP 500")

    monkeypatch.setattr(service, "_create_conversation", refuse)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app", task="review it")
    assert_error(info, "antigravity_launch_failed", 502)
    assert "agy-helper" not in [p["peer"] for p in bridge.list_peers()["peers"]]
    assert bridge.list_launches()["launches"] == [] and bridge.stats()["total_messages"] == 0


@pytest.mark.anyio
async def test_an_oversized_task_is_refused_before_any_conversation_exists(bridge, app_sidecar):
    with pytest.raises(BridgeError) as info:
        await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app", task="x" * 40000)
    assert_error(info, "body_too_large", 413)
    assert app_sidecar == []


@pytest.mark.anyio
async def test_an_online_peer_name_is_refused_before_any_conversation_is_created(bridge, app_sidecar):
    bridge.register_peer("agy-helper", "antigravity", "conv-old", "/workspace/app", status="busy")
    with pytest.raises(BridgeError) as info:
        await bridge.launch_antigravity("agy-lead", "agy-helper", "/workspace/app")
    assert_error(info, "peer_online", 409)
    assert app_sidecar == []


@pytest.mark.parametrize("prefix", ["", "http://"])
def test_create_conversation_posts_the_connect_request_and_returns_the_id(prefix):
    body = {"prompt": "hi", "title": "p"}
    answer = json.dumps({"conversation": {"id": "conv-9"}}).encode("utf-8")
    with connect_stub(200, answer) as (port, seen):
        cid = service._create_conversation(f"{prefix}127.0.0.1:{port}", "tok", body)
    assert cid == "conv-9"
    assert seen == {"path": "/product.v1.ConversationService/CreateConversation", "csrf": "tok",
                    "connect": "1", "body": body}


@pytest.mark.parametrize("status, answer", [
    (500, b"boom"), (200, b"not json"), (200, b'{"conversation": {}}'), (200, b'{"conversation": {"id": ""}}'),
])
def test_create_conversation_failures_are_502(status, answer):
    with connect_stub(status, answer) as (port, _):
        with pytest.raises(BridgeError) as info:
            service._create_conversation(f"127.0.0.1:{port}", "tok", {})
    assert_error(info, "antigravity_launch_failed", 502)


def test_an_unreachable_app_is_502():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # nothing listens here once the probe closes
    with pytest.raises(BridgeError) as info:
        service._create_conversation(f"127.0.0.1:{port}", "tok", {})
    assert_error(info, "antigravity_launch_failed", 502)


# ------------------------------------------------------------ dsh launches (ADR 0002: launcher host, not a Peer)

async def dsh_host(bridge, host: str, seen: list, session_id: str = "session-new-1", ok: bool = True,
                   error: str | None = None) -> dict:
    """Plays the agent-bridge-dsh plugin on the loop: one long-poll, then register the peer and answer."""
    request = (await bridge.dsh_wait(host, 5))["request"]
    seen.append(request)
    if ok:
        bridge.register_peer(request["peer"], "dsh", session_id, request["cwd"], status="idle")
    return bridge.dsh_result(host, request["request_id"], ok, session_id=session_id if ok else None, error=error)


def test_dsh_is_a_runtime_for_peers(bridge):
    assert "dsh" in service.RUNTIMES
    bridge.register_peer("dsh-1", "dsh", "session-1", "/workspace/ws", status="idle")
    assert [p["peer"] for p in bridge.list_peers(runtime="dsh")["peers"]] == ["dsh-1"]


@pytest.mark.anyio
async def test_dsh_wait_answers_null_on_timeout_and_checks_its_arguments(bridge):
    assert await bridge.dsh_wait("host-1", 0) == {"request": None}
    with pytest.raises(BridgeError) as info:
        await bridge.dsh_wait("", 0)
    assert_error(info, "invalid_argument", 400)
    with pytest.raises(BridgeError) as info:
        await bridge.dsh_wait("host-1", float("nan"))
    assert_error(info, "invalid_argument", 400)


@pytest.mark.anyio
async def test_a_dsh_that_disconnects_ends_its_poll_and_is_unavailable_at_once(bridge):
    # The poll would last 30 s; the client is gone, so it ends at the next disconnect check (about 1 s)...
    started = asyncio.get_running_loop().time()
    assert await bridge.dsh_wait("host-gone", 30, is_disconnected=lambda: True) == {"request": None}
    assert asyncio.get_running_loop().time() - started < 5
    # ...and a launch right after fails fast instead of waiting for the vanished host's answer.
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/ws")
    assert_error(info, "dsh_unavailable", 503)


@pytest.mark.anyio
async def test_launch_dsh_without_a_running_dsh_is_unavailable(bridge):
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/ws", task="review it")
    assert_error(info, "dsh_unavailable", 503)
    assert "dsh-helper" not in [p["peer"] for p in bridge.list_peers()["peers"]]
    assert bridge.list_launches()["launches"] == [] and bridge.stats()["total_messages"] == 0


@pytest.mark.anyio
async def test_a_host_that_stopped_polling_is_unavailable_after_30_seconds(bridge, clock):
    await bridge.dsh_wait("host-1", 0)  # one poll, now returned
    clock.advance(31)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/ws")
    assert_error(info, "dsh_unavailable", 503)


@pytest.mark.anyio
async def test_a_host_that_polled_29_seconds_ago_still_takes_the_request(bridge, clock):
    await bridge.dsh_wait("host-1", 0)
    clock.advance(29)
    launch = asyncio.create_task(bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app"))
    request = (await bridge.dsh_wait("host-1", 5))["request"]
    bridge.register_peer("dsh-helper", "dsh", "session-late-host", "/workspace/app", status="idle")
    assert bridge.dsh_result("host-1", request["request_id"], True, session_id="session-late-host") == {"accepted": True}
    assert (await launch)["handle"] == "session-late-host"


@pytest.mark.anyio
async def test_launch_dsh_round_trip_registers_the_peer_sends_the_task_and_records_it(bridge):
    seen: list = []
    host = asyncio.create_task(dsh_host(bridge, "host-1", seen))
    await until(lambda: "host-1" in bridge._dsh_hosts)
    launch = await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app", task="review it", model="m1")
    assert await host == {"accepted": True}
    assert launch["status"] == "registered" and launch["runtime"] == "dsh" and launch["opened_by"] == "agy-lead"
    assert launch["handle"] == "session-new-1" and launch["alive"] is True
    [request] = seen
    assert request["peer"] == "dsh-helper" and request["opened_by"] == "agy-lead"
    assert request["cwd"] == "/workspace/app" and request["model"] == "m1"
    assert "task" not in request and "review it" not in json.dumps(request)
    peer = peer_view(bridge, "dsh-helper")
    assert (peer["runtime"], peer["handle"], peer["workspace"]) == ("dsh", "session-new-1", "/workspace/app")
    message = bridge.get_message(launch["task_message_id"])
    assert (message["from"], message["to"], message["body"]) == ("agy-lead", "dsh-helper", "review it")
    assert message["deliveries"][0]["state"] == "pending"
    assert bridge._dsh_requests == {}


@pytest.mark.anyio
async def test_launch_dsh_without_a_task_sends_no_message(bridge):
    seen: list = []
    host = asyncio.create_task(dsh_host(bridge, "host-1", seen))
    await until(lambda: "host-1" in bridge._dsh_hosts)
    launch = await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app")
    await host
    assert launch["task_message_id"] is None and seen[0]["model"] is None
    assert bridge.stats()["total_messages"] == 0


@pytest.mark.anyio
async def test_a_host_error_is_dsh_launch_failed_and_records_nothing(bridge):
    seen: list = []
    host = asyncio.create_task(dsh_host(bridge, "host-1", seen, ok=False, error="dsh refused the agent"))
    await until(lambda: "host-1" in bridge._dsh_hosts)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app", task="review it")
    assert_error(info, "dsh_launch_failed", 502)
    assert info.value.detail == "dsh refused the agent"
    await host
    assert "dsh-helper" not in [p["peer"] for p in bridge.list_peers()["peers"]]
    assert bridge.list_launches()["launches"] == [] and bridge.stats()["total_messages"] == 0


@pytest.mark.anyio
async def test_a_host_that_never_answers_times_out_and_its_late_answer_is_not_accepted(bridge, monkeypatch):
    monkeypatch.setattr(service, "DSH_LAUNCH_TIMEOUT", 0.05)
    taken: list = []

    async def take_and_stay_silent() -> None:
        taken.append((await bridge.dsh_wait("host-1", 5))["request"])

    host = asyncio.create_task(take_and_stay_silent())
    await until(lambda: "host-1" in bridge._dsh_hosts)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app")
    assert_error(info, "dsh_launch_failed", 502)
    await host
    assert bridge._dsh_requests == {}
    assert bridge.dsh_result("host-1", taken[0]["request_id"], True, session_id="session-late") == {"accepted": False}
    assert "dsh-helper" not in [p["peer"] for p in bridge.list_peers()["peers"]]


@pytest.mark.anyio
async def test_a_request_whose_launch_gave_up_is_never_handed_to_the_host(bridge, monkeypatch):
    monkeypatch.setattr(service, "DSH_LAUNCH_TIMEOUT", 0.05)
    await bridge.dsh_wait("host-1", 0)  # the host polled and returned: it is available for 30 s
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app")
    assert_error(info, "dsh_launch_failed", 502)
    assert (await bridge.dsh_wait("host-1", 0.2)) == {"request": None}


@pytest.mark.anyio
async def test_an_online_peer_name_is_refused_before_any_host_is_asked(bridge):
    bridge.register_peer("dsh-helper", "dsh", "session-old", "/workspace/app", status="busy")
    await bridge.dsh_wait("host-1", 0)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app")
    assert_error(info, "peer_online", 409)
    assert bridge._dsh_requests == {}


@pytest.mark.anyio
async def test_an_oversized_task_is_refused_before_a_request_is_queued(bridge):
    await bridge.dsh_wait("host-1", 0)
    with pytest.raises(BridgeError) as info:
        await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app", task="x" * 40000)
    assert_error(info, "body_too_large", 413)
    assert bridge._dsh_requests == {}


def test_dsh_result_is_accepted_only_for_a_pending_request_from_its_host(bridge):
    assert bridge.dsh_result("host-1", "dshreq_unknown", True, session_id="s") == {"accepted": False}
    with pytest.raises(BridgeError) as info:
        bridge.dsh_result("host-1", "dshreq_unknown", "yes")
    assert_error(info, "invalid_argument", 400)
    with pytest.raises(BridgeError) as info:
        bridge.dsh_result("host-1", "dshreq_unknown", True)  # ok needs a session id
    assert_error(info, "invalid_argument", 400)
    with pytest.raises(BridgeError) as info:
        bridge.dsh_result("host-1", "dshreq_unknown", False)  # not ok needs the error text
    assert_error(info, "invalid_argument", 400)


@pytest.mark.anyio
async def test_the_launcher_host_is_never_a_peer_and_never_in_the_snapshot(bridge):
    await bridge.dsh_wait("host-1", 0)
    assert bridge.list_peers()["peers"] == []
    assert "host-1" not in json.dumps(bridge.snapshot())


@pytest.mark.anyio
async def test_a_long_poll_whose_client_is_gone_does_not_take_the_request(bridge):
    dead = asyncio.create_task(bridge.dsh_wait("host-1", 5, is_disconnected=lambda: True))  # first in line
    await until(lambda: "host-1" in bridge._dsh_hosts)
    seen: list = []
    live_poll = asyncio.create_task(dsh_host(bridge, "host-1", seen))
    await until(lambda: bridge._dsh_hosts["host-1"].open_waits == 2)
    launch = await bridge.launch_dsh("agy-lead", "dsh-helper", "/workspace/app")
    assert (await dead) == {"request": None}
    assert await live_poll == {"accepted": True}
    assert seen[0]["peer"] == "dsh-helper" and launch["handle"] == "session-new-1"


def test_direct_unread_count_leaves_broadcasts_out(bridge):
    # A closed session shows in 需要处理 only for messages sent to it by name, not for broadcasts.
    pair(bridge, "a", "b")
    bridge.send_message("a", "*", "to everyone")
    bridge.send_message("a", "b", "to b by name")
    view = next(p for p in bridge.list_peers()["peers"] if p["peer"] == "b")
    assert view["unread_count"] == 2 and view["direct_unread_count"] == 1


def test_snapshot_includes_older_unacked_direct_messages_beyond_recent_200(bridge):
    pair(bridge, "a", "b")
    bridge.register_peer("c", "other", "hc", "/w/c")
    old_direct, _ = bridge.send_message("a", "b", "unread for b before 205 other msgs")
    for i in range(205):
        msg, _ = bridge.send_message("a", "c", f"msg {i}", observe_only=True)
    snap_ids = [m["id"] for m in bridge.snapshot()["messages"]]
    assert old_direct["id"] in snap_ids
    assert snap_ids[0] == old_direct["id"]  # chronological order preserved
    assert len(snap_ids) == 201


def test_stale_busy_non_claude_peer_with_waiter_degrades_to_idle(bridge, clock):
    bridge.register_peer("agy-x", "antigravity", "h1", "/w/x", status="busy")
    bridge._waiters["agy-x"] = object()  # simulate an active relay waiter
    try:
        clock.advance(1000)  # > 900s stale busy threshold
        view = next(p for p in bridge.list_peers()["peers"] if p["peer"] == "agy-x")
        assert view["status"] == "idle" and view["waiter_active"] is True
    finally:
        bridge._waiters.pop("agy-x", None)


# ------------------------------------------- nack backoff (coordinator decision a) and lease renewal (decision b)

@pytest.mark.anyio
async def test_a_nacked_delivery_is_held_back_and_no_wait_or_pull_hands_it_out_before_its_time(make_bridge, clock):
    # Red when: _release stops setting not_before for a nack, or wait / pull stop honouring it. Without the hold a
    # client that nacks and asks again at once spends all its attempts within a second (WP-A report, Q1).
    bridge = make_bridge(nack_backoff_sec=2)  # a 2 s first hold keeps the loop below short; the default is 5 s
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    d = bridge.nack_message(msg["id"], "b", reason="agentapi is down")["deliveries"][0]
    assert (d["state"], d["attempts"], d["not_before"]) == ("pending", 1, "2026-11-29T08:00:02Z")
    pull = {"to": "b", "state": "pending", "mark_delivered": True}
    for _ in range(2):  # at 08:00:00 and at 08:00:01
        assert await bridge.wait("b", "b-h", timeout=0) == {"status": "timeout", "messages": []}
        assert await bridge.wait("b", "b-h", timeout=0, peek=True) == {"status": "timeout", "messages": []}
        assert bridge.get_messages(**pull)["messages"] == []
        # the hooks' Stop check asks what a pull would deliver: nothing yet, so no turn is kept going for it
        assert bridge.get_messages(to="b", state="pending", deliverable=True)["messages"] == []
        assert [m["id"] for m in bridge.get_messages(to="b", state="pending")["messages"]] == [msg["id"]]  # a plain read
        assert delivery(bridge, msg["id"])["attempts"] == 1  # nothing claimed it meanwhile
        clock.advance(1)
    assert await bridge.wait("b", "b-h", timeout=0, peek=True) == {"status": "pending", "messages": []}
    assert [m["id"] for m in bridge.get_messages(to="b", state="pending", deliverable=True)["messages"]] == [msg["id"]]
    again = bridge.get_messages(**pull)["messages"]
    assert [(m["id"], m["attempts"]) for m in again] == [(msg["id"], 2)]
    assert again[0]["deliveries"][0]["not_before"] is None  # a claim ends the hold


@pytest.mark.anyio
async def test_the_hold_never_ends_before_the_backoff_when_the_clock_is_between_seconds(make_bridge, clock):
    bridge = make_bridge(nack_backoff_sec=2)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    clock.advance(0.7)  # stamps have whole seconds: the hold is rounded up, never down
    assert bridge.nack_message(msg["id"], "b")["deliveries"][0]["not_before"] == "2026-11-29T08:00:03Z"


@pytest.mark.anyio
async def test_only_a_nack_by_the_claimer_itself_is_held_back(make_bridge, clock):
    # An expired lease already waited its lease out; a peer that took a new handle and a requeue by a person are
    # not failures of this path. Red when: the hold is applied to every give-back.
    bridge = make_bridge(lease_sec=60)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    clock.advance(61)
    bridge.reclaim_expired()
    assert delivery(bridge, msg["id"])["not_before"] is None
    await bridge.wait("b", "b-h", timeout=0)
    bridge.register_peer("b", "other", "b-h2", "/workspace/ws", takeover=True)
    assert delivery(bridge, msg["id"])["not_before"] is None
    await bridge.wait("b", "b-h2", timeout=0)
    assert bridge.nack_message(msg["id"], "b")["deliveries"][0]["not_before"] is not None
    d = bridge.requeue_message(msg["id"], "b")["deliveries"][0]  # a person asks for it now
    assert (d["state"], d["attempts"], d["not_before"]) == ("pending", 0, None)
    assert (await bridge.wait("b", "b-h2", timeout=0))["status"] == "messages"


@pytest.mark.anyio
async def test_a_parked_waiter_gets_a_held_back_message_when_its_time_comes(make_bridge, clock):
    # Red when: a nack no longer wakes the waiter to time its sleep to the hold (wait: _until_due) and the timer of
    # _renotify_when_due is gone too. Either one alone is enough here; the next test pins the timer.
    bridge = make_bridge(nack_backoff_sec=0.2)  # rounded up to the next whole second
    pair(bridge, "a")
    bridge.register_peer("b", "other", "b-sess", "ws")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-sess", timeout=0)
    async with waiting(bridge, ("b", False)) as results:
        d = bridge.nack_message(msg["id"], "b", reason="not now")["deliveries"][0]
        assert d["not_before"] == "2026-11-29T08:00:01Z"
        await anyio.sleep(0.2)
        assert "b" not in results  # woken to time its sleep, but handed nothing
        clock.advance(1)
        with anyio.fail_after(4):
            await until(lambda: "b" in results, timeout=4)
    assert [(m["id"], m["attempts"]) for m in results["b"]["messages"]] == [(msg["id"], 2)]


@pytest.mark.anyio
async def test_the_wake_file_of_a_held_back_message_is_written_when_its_time_comes(make_bridge, clock):
    # Nobody waits: a hook-driven peer learns of the message from its wake file (and a Codex peer from a push), so
    # the notification is made when the hold is over, not at the nack, when a pull would still find nothing.
    # Red when: the timer of _renotify_when_due is removed.
    bridge = make_bridge(nack_backoff_sec=0.2)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    bridge.get_messages(to="b", state="pending", mark_delivered=True)
    bridge.nack_message(msg["id"], "b", reason="not now")
    clock.advance(1)
    await anyio.sleep(0.3)
    assert read_wake(bridge.settings.wake_dir, "b")["seq"] == 1  # not at the nack
    with anyio.fail_after(4):
        await until(lambda: read_wake(bridge.settings.wake_dir, "b")["seq"] == 2, timeout=4)
    assert read_wake(bridge.settings.wake_dir, "b") == {
        "seq": 2, "last_message_id": msg["id"], "updated_at": "2026-11-29T08:00:01Z"}


@pytest.mark.anyio
async def test_a_held_back_message_that_was_acked_meanwhile_is_not_announced_again(make_bridge, clock):
    bridge = make_bridge(nack_backoff_sec=0.2)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    bridge.get_messages(to="b", state="pending", mark_delivered=True)
    bridge.nack_message(msg["id"], "b")
    bridge.ack_message(msg["id"], "b")  # e.g. the session had it after all (a duplicate it acks)
    await anyio.sleep(1.4)
    assert read_wake(bridge.settings.wake_dir, "b")["seq"] == 1


@pytest.mark.anyio
async def test_a_held_back_message_of_a_routed_target_reaches_the_gateway_when_its_time_comes(make_bridge, clock):
    bridge = make_bridge(nack_backoff_sec=0.2)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    assert (await bridge.wait("cb", "cb-sess", timeout=0, relay=True))["status"] == "messages"  # no gateway yet
    async with waiting(bridge, ("gw", "only")) as results:
        bridge.nack_message(msg["id"], "cb", reason="prompt refused")
        await anyio.sleep(0.2)
        assert "gw" not in results
        clock.advance(1)
        with anyio.fail_after(4):
            await until(lambda: "gw" in results, timeout=4)
    assert [(f["peer"], f["message"]["id"]) for f in results["gw"]["relay"]] == [("cb", msg["id"])]


@pytest.mark.anyio
async def test_renew_moves_the_lease_of_a_claim_and_counts_no_attempt(make_bridge, clock):
    # Red when: renew_message stops moving lease_until: a message appended to a busy Claude session would be
    # handed out again every lease, and after max_attempts leases become a dead letter while it sits in the session.
    bridge = make_bridge(lease_sec=300)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-h", timeout=0)
    clock.advance(200)
    sub = bridge.subscribe()
    d = bridge.renew_message(msg["id"], "b", lease_sec=3600)["deliveries"][0]
    assert (d["state"], d["attempts"], d["claimed_by"], d["delivered_at"], d["lease_until"]) == (
        "delivered", 1, "b-h", "2026-11-29T08:00:00Z", "2026-11-29T09:03:20Z")
    assert await next_event(sub) == {"event": "message_delivered", "data": {
        "id": msg["id"], "peer": "b", "delivered_at": "2026-11-29T08:00:00Z",
        "lease_until": "2026-11-29T09:03:20Z", "attempts": 1}}
    clock.advance(600)
    assert bridge.reclaim_expired() == 0  # the first lease would have run out long ago
    # a renewal never shortens a lease, and its length is kept within 30..3600 s like a claim's
    assert bridge.renew_message(msg["id"], "b", lease_sec=30)["deliveries"][0]["lease_until"] == "2026-11-29T09:03:20Z"
    assert bridge.renew_message(msg["id"], "b")["deliveries"][0]["lease_until"] == "2026-11-29T09:03:20Z"
    assert sub._queue.empty()
    assert bridge.renew_message(msg["id"], "b", lease_sec=99999)["deliveries"][0]["lease_until"] == "2026-11-29T09:13:20Z"
    sub.close()
    clock.advance(3601)
    assert bridge.reclaim_expired() == 1  # a renewed lease still ends
    assert delivery(bridge, msg["id"])["state"] == "pending"


@pytest.mark.anyio
async def test_renew_checks_its_arguments_and_leaves_what_is_not_claimed_alone(make_bridge, clock):
    bridge = make_bridge(max_attempts=1)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    with pytest.raises(BridgeError) as err:
        bridge.renew_message("msg_000000000000", "b")
    assert_error(err, "message_not_found", 404)
    with pytest.raises(BridgeError) as err:
        bridge.renew_message(msg["id"], "stranger")
    assert_error(err, "invalid_argument", 400)
    for bad in ("long", float("nan"), True):
        with pytest.raises(BridgeError) as err:
            bridge.renew_message(msg["id"], "b", lease_sec=bad)
        assert_error(err, "invalid_argument", 400)
    pending = bridge.renew_message(msg["id"], "b", lease_sec=600)["deliveries"][0]
    assert (pending["state"], pending["lease_until"]) == ("pending", None)  # nothing claimed: no lease to move
    await bridge.wait("b", "b-h", timeout=0)
    bridge.nack_message(msg["id"], "b")  # max_attempts is 1: dead
    dead = bridge.renew_message(msg["id"], "b", lease_sec=600)["deliveries"][0]
    assert (dead["state"], dead["lease_until"]) == ("dead", None)
    bridge.ack_message(msg["id"], "b")
    acked = bridge.renew_message(msg["id"], "b", lease_sec=600)["deliveries"][0]
    assert (acked["state"], acked["lease_until"]) == ("acked", None)


def test_renew_counts_as_a_sign_of_life_of_the_recipient(bridge, clock):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    bridge.get_messages(to="b", state="pending", mark_delivered=True)
    clock.advance(100)
    bridge.renew_message(msg["id"], "b")
    assert peer_view(bridge, "b")["last_seen_at"] == "2026-11-29T08:01:40Z"


# ------------------------------------- review fixes: backoff schedule, gateway expiry, fresh, stale claims (1-11)

@pytest.mark.anyio
async def test_the_backoff_schedule_is_5_15_45_120_300_and_then_stays_at_300(make_bridge, clock):
    # Red when: _backoff_seconds goes back to doubling from 2 s capped at 60 s: a fault of a minute would use up
    # every attempt (review item 2).
    bridge = make_bridge(max_attempts=10)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    held = []
    for _ in range(7):
        assert (await bridge.wait("b", "b-h", timeout=0))["status"] == "messages"
        not_before = bridge.nack_message(msg["id"], "b")["deliveries"][0]["not_before"]
        held.append((service._parse_stamp(not_before) - clock()).total_seconds())
        clock.advance(held[-1])
    assert held == [5, 15, 45, 120, 300, 300, 300]


def test_a_delivery_is_dead_only_after_eight_failures_which_span_about_twenty_minutes(make_bridge, tmp_path):
    # Red when: max_attempts goes back to 5 (a 5-minute outage of a target would kill the message).
    loaded = config.load_settings({"AGENT_BRIDGE_DB": str(tmp_path / "b.db")})
    bridge = make_bridge()
    assert (loaded.max_attempts, bridge.settings.max_attempts) == (8, 8)
    # failures 1..7 are held back, the 8th is dead: seven holds
    assert sum(bridge._backoff_seconds(n) for n in range(1, 8)) >= 18 * 60


@pytest.mark.anyio
async def test_a_gateway_whose_lease_ran_out_is_blocked_for_that_target(make_bridge, clock):
    # Red when: reclaim_expired stops blocking (gateway, target) for a "gw:" claim: the same dead gateway would be
    # picked again for every redelivery, each costing a whole lease (review item 3).
    bridge = make_bridge(lease_sec=60, relay_block_sec=600)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    first = await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    assert [f["message"]["id"] for f in first["relay"]] == [msg["id"]]
    clock.advance(61)
    assert bridge.reclaim_expired() == 1
    async with waiting(bridge, ("gw", "only"), ("cb", True)) as results:
        assert bridge._route_for("cb") is None  # blocked: the target takes it itself
        await until(lambda: "cb" in results)
    assert [(m["id"], m["attempts"]) for m in results["cb"]["messages"]] == [(msg["id"], 2)]


@pytest.mark.anyio
async def test_a_target_lease_that_ran_out_does_not_block_any_gateway(make_bridge, clock):
    bridge = make_bridge(lease_sec=60)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    await bridge.wait("cb", "cb-sess", timeout=0, relay=True)  # no gateway waits yet: self-injected
    clock.advance(61)
    assert bridge.reclaim_expired() == 1
    assert bridge._relay_blocks == {}


@pytest.mark.anyio
async def test_a_fresh_registration_gives_back_what_the_same_handle_claimed_before(bridge):
    # Red when: `fresh` is ignored. A new process of a session has the same handle as the one that died, so the
    # rebind rule never fires and the dead process's claims sat out their whole lease (review item 4).
    pair(bridge, "a")
    bridge.register_peer("b", "claude", "b-sess", "ws")
    msg, _ = bridge.send_message("a", "b", "x")
    await bridge.wait("b", "b-sess", timeout=0)
    bridge.register_peer("b", "claude", "b-sess", "ws")  # the same process asks again: the claim stays
    assert delivery(bridge, msg["id"])["state"] == "delivered"
    bridge.register_peer("b", "claude", "b-sess", "ws", fresh=True)
    d = delivery(bridge, msg["id"])
    assert (d["state"], d["attempts"], d["last_error"], d["claimed_by"]) == ("pending", 1, None, None)
    assert (await bridge.wait("b", "b-sess", timeout=0))["messages"][0]["attempts"] == 2


def test_fresh_must_be_a_boolean(bridge):
    with pytest.raises(BridgeError) as err:
        bridge.register_peer("b", "claude", "b-sess", "ws", fresh="yes")
    assert_error(err, "invalid_argument", 400)


@pytest.mark.anyio
async def test_a_claude_holder_without_a_waiter_does_not_hold_its_name(make_bridge, clock):
    # Red when: the 409 check goes back to "not offline" for Claude holders: a session that exited keeps its name
    # for offline_sec (review item 6). A Claude mod long-polls for as long as it lives.
    bridge = make_bridge(offline_sec=180)
    bridge.register_peer("p", "claude", "h1", "ws", status="idle")
    assert bridge.register_peer("p", "claude", "p-sess", "ws")["handle"] == "p-sess"  # h1 never waited: gone
    async with waiting(bridge, ("p", False)):
        with pytest.raises(BridgeError) as info:
            bridge.register_peer("p", "claude", "h3", "ws")
        assert_error(info, "peer_name_taken", 409)
    # another runtime is online while it was heard from within the window, waiter or not
    bridge.register_peer("q", "other", "h1", "ws", status="idle")
    with pytest.raises(BridgeError) as info:
        bridge.register_peer("q", "other", "h2", "ws")
    assert_error(info, "peer_name_taken", 409)


def test_a_late_ack_nack_or_renew_of_an_earlier_claim_is_a_no_op_with_a_reason(make_bridge, clock):
    # Red when: `attempt` is ignored: the late nack of claim 1 would undo claim 2 (review item 7).
    bridge = make_bridge(lease_sec=60)
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    bridge.get_messages(to="b", mark_delivered=True)  # claim 1
    bridge.nack_message(msg["id"], "b", attempt=1, reason="first")
    clock.advance(10)
    bridge.get_messages(to="b", mark_delivered=True)  # claim 2
    assert delivery(bridge, msg["id"])["attempts"] == 2
    for late in (lambda: bridge.nack_message(msg["id"], "b", attempt=1, reason="late"),
                 lambda: bridge.renew_message(msg["id"], "b", attempt=1, lease_sec=3600),
                 lambda: bridge.ack_message(msg["id"], "b", attempt=1)):
        view = late()
        assert view["deliveries"][0]["state"] == "delivered", view
        assert "attempt 1" in view["ignored"] and "2" in view["ignored"]
        assert view["deliveries"][0]["lease_until"] == "2026-11-29T08:01:10Z"  # not renewed
    assert "ignored" not in bridge.renew_message(msg["id"], "b", attempt=2, lease_sec=3600)
    assert delivery(bridge, msg["id"])["lease_until"] == "2026-11-29T09:00:10Z"
    assert delivery(bridge, msg["id"])["last_error"] is None
    assert bridge.ack_message(msg["id"], "b", attempt=2)["deliveries"][0]["state"] == "acked"


def test_attempt_must_be_a_non_negative_integer(bridge):
    pair(bridge, "a", "b")
    msg, _ = bridge.send_message("a", "b", "x")
    for call in (bridge.ack_message, bridge.nack_message, bridge.renew_message):
        for bad in ("1", 1.5, True, -1):
            with pytest.raises(BridgeError) as err:
                call(msg["id"], "b", attempt=bad)
            assert_error(err, "invalid_argument", 400)


@pytest.mark.anyio
async def test_a_stale_gateway_nack_neither_gives_back_the_claim_nor_blocks_the_gateway(make_bridge, clock):
    # Red when: _block_relay runs before the claimed_by / attempt check: a late nack from a gateway whose lease had
    # run out would block it for a target it did not fail to reach (review item 7, the ordering).
    bridge = make_bridge(lease_sec=60)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    msg, _ = bridge.send_message("agy", "cb", "x")
    await bridge.wait("gw", "gw-sess", timeout=0, relay="only")
    clock.advance(61)
    bridge.reclaim_expired()  # the gateway lost the claim (and is blocked by item 3; forget that block here)
    bridge._relay_blocks.clear()
    await bridge.wait("cb", "cb-sess", timeout=0, relay=True)  # cb claims it itself: attempt 2
    view = bridge.nack_message(msg["id"], "cb", relay="gw", attempt=1, reason="late")  # the old gateway's nack
    assert view["deliveries"][0]["state"] == "delivered" and bridge._relay_blocks == {}
    view = bridge.nack_message(msg["id"], "cb", relay="gw", reason="no attempt given")  # claimed_by is cb, not gw
    assert view["deliveries"][0]["state"] == "delivered" and bridge._relay_blocks == {}


def test_an_offline_report_of_a_handle_that_no_longer_holds_the_name_changes_nothing(bridge):
    # Red when: update_status treats the stale handle as a rebind: a session that exited after another had taken its
    # name over would close the live session's name, and take it back for itself (review item 6, client side).
    bridge.register_peer("p", "claude", "h1", "ws")
    bridge.register_peer("p", "claude", "h2", "ws", takeover=True)
    view = bridge.update_status("p", "offline", handle="h1")
    assert (view["handle"], view["closed"]) == ("h2", False)
    assert (peer_view(bridge, "p")["handle"], peer_view(bridge, "p")["closed"]) == ("h2", False)
    assert bridge.update_status("p", "offline", handle="h2")["closed"] is True  # its own: closes
    assert bridge.register_peer("p", "claude", "h3", "ws")["handle"] == "h3"  # and the name is free at once


# ------------------------------------------- gateway on demand: ensure_gateway and the launch lease

def test_the_gateway_name_follows_the_level_as_the_claude_mod_spells_it():
    # Red when: the table drifts from gatewayName() in integrations/claude-mod/hooks/index.ts.
    assert [service.gateway_name(level) for level in (MEDIUM, HIGH, "S-1-16-4096", "S-1-16-16384", "S-1-16-99", "uid:1000")] == [
        "agent-bridge-gateway-medium", "agent-bridge-gateway-high", "agent-bridge-gateway-low",
        "agent-bridge-gateway-system", "agent-bridge-gateway-il99", "agent-bridge-gateway-uid1000"]


def test_ensure_grants_the_launch_to_one_caller_per_level(bridge, tmp_path):
    # Red when: the lease is not kept, or is kept for all levels together.
    first = bridge.ensure_gateway("ca", HIGH)
    assert first == {"launch": True, "name": "agent-bridge-gateway-high",
                     "cwd": str(tmp_path / "data" / "gateway"), "lease_sec": 90}
    assert bridge.ensure_gateway("cb", HIGH) == {"launch": False, "reason": "lease"}
    assert bridge.ensure_gateway("ca", HIGH) == {"launch": False, "reason": "lease"}  # not even the holder again
    assert bridge.ensure_gateway("cm", MEDIUM)["launch"] is True  # another level has its own lease
    assert bridge.ensure_gateway("cm2", MEDIUM)["launch"] is False


def test_two_bridge_connections_never_both_get_the_lease(make_bridge):
    # Red when: the grant is a read followed by a write instead of one statement. Two Bridge objects on one database
    # file stand for two connections racing for the level.
    one, two = make_bridge(), make_bridge()
    answers = [one.ensure_gateway("ca", HIGH)["launch"], two.ensure_gateway("cb", HIGH)["launch"]]
    assert answers == [True, False]
    assert two.ensure_gateway("cb", MEDIUM)["launch"] is True


@pytest.mark.anyio
async def test_ensure_denies_while_a_gateway_of_that_level_waits(bridge):
    # Red when: an online gateway no longer ends the question: a second gateway would be started.
    claude(bridge, "gw", HIGH, role="gateway")
    assert bridge.ensure_gateway("ca", HIGH)["launch"] is True  # registered but not waiting: not online
    bridge._db.clear_gateway_lease(HIGH)
    async with waiting(bridge, ("gw", "only")):
        assert bridge.ensure_gateway("ca", HIGH) == {"launch": False, "reason": "online"}
        assert bridge.ensure_gateway("ca", MEDIUM)["launch"] is True  # the gateway is of another level
    assert bridge.ensure_gateway("cb", HIGH)["launch"] is True  # it stopped waiting


@pytest.mark.anyio
async def test_a_waiting_peer_that_is_no_gateway_does_not_count(bridge):
    claude(bridge, "other", HIGH)
    async with waiting(bridge, ("other", "only")):
        assert bridge.ensure_gateway("ca", HIGH)["launch"] is True


def test_the_lease_ends_at_its_expiry_and_another_caller_may_try(make_bridge, clock):
    bridge = make_bridge(gateway_lease_sec=90)
    assert bridge.ensure_gateway("ca", HIGH)["launch"] is True
    clock.advance(89)
    assert bridge.ensure_gateway("cb", HIGH)["launch"] is False
    clock.advance(1)
    again = bridge.ensure_gateway("cb", HIGH)
    assert again["launch"] is True
    assert bridge._db.gateway_lease_until(HIGH, "2026-11-29T08:01:30Z") == "2026-11-29T08:03:00Z"  # the new holder's term


def test_the_lease_length_is_a_setting(make_bridge, clock, tmp_path):
    loaded = config.load_settings({"AGENT_BRIDGE_DB": str(tmp_path / "b.db"), "AGENT_BRIDGE_GATEWAY_LEASE_SEC": "20"})
    assert loaded.gateway_lease_sec == 20
    assert config.load_settings({"AGENT_BRIDGE_DB": str(tmp_path / "b.db")}).gateway_lease_sec == 90
    bridge = make_bridge(gateway_lease_sec=20)
    assert bridge.ensure_gateway("ca", HIGH)["lease_sec"] == 20
    clock.advance(20)
    assert bridge.ensure_gateway("cb", HIGH)["launch"] is True


def test_a_gateway_that_registers_ends_the_lease_of_its_level_only(bridge):
    # Red when: register_peer leaves the lease behind: messages would stay held for the rest of its term.
    bridge.ensure_gateway("ca", HIGH)
    bridge.ensure_gateway("ca", MEDIUM)
    claude(bridge, "ordinary", HIGH)  # an ordinary session of the level ends nothing
    assert bridge._db.gateway_lease_until(HIGH, "2026-11-29T08:00:00Z") is not None
    claude(bridge, "gw", HIGH, role="gateway")
    assert bridge._db.gateway_lease_until(HIGH, "2026-11-29T08:00:00Z") is None
    assert bridge._db.gateway_lease_until(MEDIUM, "2026-11-29T08:00:00Z") is not None


def test_ensure_checks_its_arguments(bridge):
    for peer, integrity in ((None, HIGH), ("ca", None), ("ca", ""), ("a/b", HIGH)):
        with pytest.raises(BridgeError) as err:
            bridge.ensure_gateway(peer, integrity)
        assert_error(err, "invalid_argument", 400)


@pytest.mark.anyio
async def test_messages_of_a_level_stay_pending_while_its_gateway_is_launched(bridge, clock):
    # Red when: the hold is gone: the first message would be self-injected (a plugin prompt) while the gateway starts.
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    assert bridge.ensure_gateway("cb", HIGH)["launch"] is True
    msg, _ = bridge.send_message("agy", "cb", "x")
    assert await bridge.wait("cb", "cb-sess", timeout=0) == {"status": "timeout", "messages": []}
    d = delivery(bridge, msg["id"])
    assert (d["state"], d["attempts"]) == ("pending", 0)


@pytest.mark.anyio
async def test_the_held_messages_go_through_the_gateway_once_it_is_up(bridge):
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    bridge.ensure_gateway("cb", HIGH)
    msg, _ = bridge.send_message("agy", "cb", "x")
    assert (await bridge.wait("cb", "cb-sess", timeout=0))["messages"] == []
    claude(bridge, "agent-bridge-gateway-high", HIGH, role="gateway")  # the gateway registers: the lease is over
    taken = await bridge.wait("agent-bridge-gateway-high", "agent-bridge-gateway-high-sess", timeout=0, relay="only")
    assert [(f["peer"], f["message"]["id"]) for f in taken["relay"]] == [("cb", msg["id"])]
    assert delivery(bridge, msg["id"])["claimed_by"] == "gw:agent-bridge-gateway-high"


@pytest.mark.anyio
async def test_self_inject_resumes_when_the_lease_runs_out_without_a_gateway(make_bridge, clock):
    # Red when: the hold has no end: with the gateway never coming, the messages would wait for ever.
    bridge = make_bridge(gateway_lease_sec=90)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    bridge.ensure_gateway("cb", HIGH)
    msg, _ = bridge.send_message("agy", "cb", "x")
    clock.advance(89)
    assert (await bridge.wait("cb", "cb-sess", timeout=0))["messages"] == []
    clock.advance(1)
    result = await bridge.wait("cb", "cb-sess", timeout=0)
    assert [(m["id"], m["attempts"]) for m in result["messages"]] == [(msg["id"], 1)]
    assert delivery(bridge, msg["id"])["claimed_by"] == "cb-sess"


@pytest.mark.anyio
async def test_a_parked_waiter_wakes_when_the_lease_runs_out(make_bridge, clock):
    # Red when: a waiter sleeping on held messages is not timed to the end of the lease: it would sleep through
    # its whole long poll before taking them.
    bridge = make_bridge(gateway_lease_sec=1)
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    bridge.ensure_gateway("cb", HIGH)
    msg, _ = bridge.send_message("agy", "cb", "x")
    async with waiting(bridge, ("cb", True)) as results:
        await anyio.sleep(0.2)
        assert results == {}  # held
        clock.advance(2)
        await until(lambda: "cb" in results, timeout=3.0)
    assert [m["id"] for m in results["cb"]["messages"]] == [msg["id"]]


@pytest.mark.anyio
async def test_the_hold_is_for_ordinary_claude_sessions_of_that_level_only(bridge):
    pair(bridge, "agy")
    claude(bridge, "same", HIGH)
    claude(bridge, "other", MEDIUM)
    claude(bridge, "unknown", None)
    bridge.register_peer("codex-app", "codex", "cx", "ws")
    bridge.ensure_gateway("same", HIGH)
    for name in ("same", "other", "unknown", "codex-app"):
        bridge.send_message("agy", name, "x")
    assert (await bridge.wait("same", "same-sess", timeout=0))["messages"] == []
    for name, handle in (("other", "other-sess"), ("unknown", "unknown-sess"), ("codex-app", "cx")):
        assert len((await bridge.wait(name, handle, timeout=0))["messages"]) == 1, name


@pytest.mark.anyio
async def test_a_gateway_that_is_up_beats_the_hold(bridge):
    # The lease is gone once a gateway registers, but even a stale one never holds a message a live gateway routes.
    pair(bridge, "agy")
    claude(bridge, "cb", HIGH)
    claude(bridge, "gw", HIGH, role="gateway")
    bridge._db.grant_gateway_lease(HIGH, "cb", "2026-11-29T08:00:00Z", "2026-11-29T08:10:00Z")  # set after the register
    async with waiting(bridge, ("cb", True), ("gw", "only")) as results:
        msg, _ = bridge.send_message("agy", "cb", "x")
        await until(lambda: "gw" in results)
    assert [f["message"]["id"] for f in results["gw"]["relay"]] == [msg["id"]]
