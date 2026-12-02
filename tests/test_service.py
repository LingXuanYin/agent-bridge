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
        bridge.register_peer("b", "other", "h2", "ws")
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


def test_claude_peer_without_registry_row_uses_stored_rule(make_bridge, clock, tmp_path):
    bridge = make_bridge(offline_sec=180, claude_dirs=[str(tmp_path / "empty")])
    bridge.register_peer("cl-idle", "claude", "gone-1", "ws", status="idle")
    bridge.register_peer("cl-busy", "claude", "gone-2", "ws", status="busy")
    clock.advance(181)
    peers = {p["peer"]: p["status"] for p in bridge.list_peers()["peers"]}
    assert peers == {"cl-idle": "idle", "cl-busy": "offline"}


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
        {"peer": "ghost", "state": "pending", "delivered_at": None, "acked_at": None}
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
                         "data": {"id": msg["id"], "peer": "b", "delivered_at": "2026-11-29T08:00:00Z"}}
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
        "deliveries": {"pending": 14, "delivered": 1, "acked": 1},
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
    db_path = str(tmp_path / "custom" / "b.db")
    custom = config.load_settings({
        "AGENT_BRIDGE_DB": db_path,
        "AGENT_BRIDGE_CLAUDE_DIRS": os.pathsep.join(["dir-a", "dir-b"]),
        "AGENT_BRIDGE_OFFLINE_SEC": "5",
        "AGENT_BRIDGE_THREAD_MAX_MSGS": "3",
        "AGENT_BRIDGE_THREAD_WINDOW_SEC": "60",
    })
    assert custom.db_path == db_path
    assert custom.wake_dir == os.path.join(os.path.dirname(db_path), "wake")
    assert custom.claude_dirs == ["dir-a", "dir-b"]
    assert (custom.offline_sec, custom.thread_max_msgs, custom.thread_window_sec) == (5, 3, 60)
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
                         "data": {"id": msg["id"], "peer": "b", "delivered_at": "2026-11-29T08:00:00Z"}}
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


@pytest.mark.anyio
async def test_relay_hands_a_claude_peers_message_to_another_waiting_claude_peer(bridge):
    pair(bridge, "agy")
    for name in ("ca", "cb"):
        bridge.register_peer(name, "claude", f"{name}-sess", "/workspace/ws")
    results: dict[str, dict] = {}

    async def waiter(name):
        results[name] = await bridge.wait(name, f"{name}-sess", timeout=5, relay=True)

    async with anyio.create_task_group() as tg:
        tg.start_soon(waiter, "cb")
        await until(lambda: "cb" in bridge._waiters)
        tg.start_soon(waiter, "ca")
        await until(lambda: "ca" in bridge._waiters)
        msg, _ = bridge.send_message("agy", "cb", "for cb")
        await until(lambda: "ca" in results)
        bridge._waiters["cb"].supersede()  # end cb's wait: it must not have taken the message
    forwarded = results["ca"]["relay"]
    assert [(f["peer"], f["handle"], f["message"]["id"]) for f in forwarded] == [("cb", "cb-sess", msg["id"])]
    assert results["ca"]["messages"] == [] and results["cb"]["status"] == "superseded"
    assert bridge.get_message(msg["id"])["deliveries"][0]["state"] == "delivered"


@pytest.mark.anyio
async def test_a_lone_claude_peer_takes_its_own_messages(bridge):
    pair(bridge, "agy")
    bridge.register_peer("cb", "claude", "cb-sess", "/workspace/ws")
    msg, _ = bridge.send_message("agy", "cb", "only me")
    with anyio.fail_after(1):
        result = await bridge.wait("cb", "cb-sess", timeout=5, relay=True)
    assert [m["id"] for m in result["messages"]] == [msg["id"]] and "relay" not in result


@pytest.mark.anyio
async def test_the_dedicated_relay_is_preferred_and_takes_nothing_of_its_own(bridge):
    pair(bridge, "agy")
    for name in ("ca", "cb"):
        bridge.register_peer(name, "claude", f"{name}-sess", "/workspace/ws")
    bridge.register_peer("agent-bridge-relay", "claude", "relay-sess", "/workspace/ws", meta={"role": "relay"})
    results: dict[str, dict] = {}

    async def waiter(name, relay):
        results[name] = await bridge.wait(name, f"{name}-sess" if name != "agent-bridge-relay" else "relay-sess",
                                          timeout=5, relay=relay)

    async with anyio.create_task_group() as tg:
        for name, relay in (("cb", True), ("ca", True), ("agent-bridge-relay", "only")):
            tg.start_soon(waiter, name, relay)
            await until(lambda name=name: name in bridge._waiters)
        direct, _ = bridge.send_message("agy", "agent-bridge-relay", "to the relay itself")
        msg, _ = bridge.send_message("agy", "cb", "for cb")
        await until(lambda: "agent-bridge-relay" in results)
        for name in ("ca", "cb"):
            bridge._waiters[name].supersede()
    relay = results["agent-bridge-relay"]
    assert relay["messages"] == [] and [f["message"]["id"] for f in relay["relay"]] == [msg["id"]]
    assert results["ca"]["status"] == "superseded"  # the ordinary relay was not used
    assert bridge.get_message(direct["id"])["deliveries"][0]["state"] == "pending"


def test_broadcast_skips_the_relay_peer(bridge):
    pair(bridge, "a", "b")
    bridge.register_peer("agent-bridge-relay", "claude", "relay-sess", "/workspace/ws", meta={"role": "relay"})
    msg, _ = bridge.send_message("a", "*", "everyone")
    assert [d["peer"] for d in bridge.get_message(msg["id"])["deliveries"]] == ["b"]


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
    bridge.register_peer("cx-new", "codex", "thread-2", "ws", status="idle")  # the peer rebinds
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
