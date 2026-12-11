"""Addressing (W1 item 2): how `to` resolves to a peer; broadcasts skip closed peers (W1 addressing follow-up);
derived peer names (W1 item 4): two sessions in one folder get two names, the same session keeps its name, an
explicit name is refused while another session holds it online. Service level first, then the HTTP answers the hooks
and the MCP tool see."""

from __future__ import annotations

import json

import pytest

from agent_bridge.service import BridgeError
from conftest_http import LiveServer, live, start_server  # noqa: F401 (fixtures)

SESSION_1 = "9c4e1f20-aaaa-4bbb-8ccc-000000000001"
SESSION_2 = "3f2ab0c5-aaaa-4bbb-8ccc-000000000002"  # first hex digits: 3f2a
SESSION_3 = "00aa11bb-aaaa-4bbb-8ccc-000000000003"


def reg(bridge, peer, handle, runtime="codex", status="idle", **kw):
    return bridge.register_peer(peer, runtime, handle, "/work/app", status=status, **kw)


def pending_on(bridge, peer):
    return [m["id"] for m in bridge.get_messages(to=peer, state="pending")["messages"]]


# ------------------------------------------------------------------ to: resolution

def test_an_exact_peer_name_is_used_as_is(bridge):
    reg(bridge, "codex-a", "thread-a")
    message, _ = bridge.send_message("human", "codex-a", "hi")
    assert message["to"] == "codex-a"


def test_a_handle_resolves_to_its_only_peer_and_the_receipt_carries_the_name(bridge):
    reg(bridge, "codex-a", "thread-a")
    message, created = bridge.send_message("human", "thread-a", "by session id")
    assert created is True
    assert message["to"] == "codex-a"
    assert [d["peer"] for d in message["deliveries"]] == ["codex-a"]
    assert pending_on(bridge, "codex-a") == [message["id"]]


def test_several_peers_with_one_handle_take_the_only_online_one(bridge):
    reg(bridge, "codex-a", "shared-h", status="idle")
    reg(bridge, "codex-b", "shared-h", status="offline")
    message, _ = bridge.send_message("human", "shared-h", "one of two")
    assert message["to"] == "codex-a"


def test_several_online_peers_with_one_handle_are_ambiguous(bridge):
    reg(bridge, "codex-a", "shared-h", status="idle")
    reg(bridge, "codex-b", "shared-h", status="busy")
    with pytest.raises(BridgeError) as refused:
        bridge.send_message("human", "shared-h", "which one?")
    error = refused.value
    assert error.code == "ambiguous_handle" and error.status == 409
    assert "codex-a" in error.detail and "codex-b" in error.detail
    assert "by name" in error.detail  # the message tells the sender to name one of them
    assert bridge.get_messages(to="codex-a", state="pending")["messages"] == []


def test_an_unknown_name_is_refused_with_a_message_that_points_to_list_peers(bridge):
    with pytest.raises(BridgeError) as refused:
        bridge.send_message("human", "ghost", "nobody home")
    error = refused.value
    assert error.code == "peer_not_found" and error.status == 404
    assert "ghost" in error.detail
    assert "list_peers" in error.detail and "include_offline" in error.detail
    assert "session id" in error.detail and "peer name" in error.detail


def test_observe_only_keeps_accepting_any_name_it_is_given(bridge):
    message, created = bridge.send_message("claude-a", "claude-unregistered", "native traffic", observe_only=True)
    assert created is True and message["to"] == "claude-unregistered"


def test_observe_only_still_resolves_a_handle(bridge):
    reg(bridge, "codex-a", "thread-a")
    message, _ = bridge.send_message("claude-a", "thread-a", "native traffic", observe_only=True)
    assert message["to"] == "codex-a"


def test_the_resolved_name_is_the_one_the_hooks_see(bridge):
    reg(bridge, "codex-a", "thread-a")
    message, _ = bridge.send_message("human", "thread-a", "x")
    assert bridge.get_message(message["id"])["to"] == "codex-a"


# ------------------------------------------------------------------ broadcast: closed peers are skipped

def test_a_broadcast_skips_a_peer_stored_offline(bridge):
    reg(bridge, "codex-a", "thread-a")
    reg(bridge, "codex-b", "thread-b", status="offline")  # session end, relay retire or launcher exit
    message, _ = bridge.send_message("human", "*", "all hands")
    assert [d["peer"] for d in message["deliveries"]] == ["codex-a"]


def test_a_broadcast_still_reaches_an_idle_codex_peer_past_the_offline_window(bridge, clock):
    reg(bridge, "codex-idle", "thread-idle", status="idle")
    clock.advance(400)  # past offline_sec (180): computed offline, but it takes its messages at its next turn
    message, _ = bridge.send_message("human", "*", "still there")
    assert [d["peer"] for d in message["deliveries"]] == ["codex-idle"]


def test_a_broadcast_skips_a_claude_peer_that_went_silent(bridge, clock):
    reg(bridge, "claude-dead", "sess-dead", runtime="claude", status="busy")
    reg(bridge, "codex-live", "thread-live", status="idle")
    clock.advance(400)  # the busy Claude peer has been silent past the offline window: computed offline
    message, _ = bridge.send_message("human", "*", "anyone?")
    assert [d["peer"] for d in message["deliveries"]] == ["codex-live"]


def test_a_broadcast_still_skips_relay_peers(bridge):
    reg(bridge, "relay", "sess-relay", runtime="claude", meta={"role": "relay"})
    reg(bridge, "codex-a", "thread-a")
    message, _ = bridge.send_message("human", "*", "all")
    assert [d["peer"] for d in message["deliveries"]] == ["codex-a"]


# ------------------------------------------------------------------ derived names

def test_two_handles_in_one_folder_get_two_names(bridge):
    assert reg(bridge, "codex-app", SESSION_1, derived=True)["peer"] == "codex-app"
    second = reg(bridge, "codex-app", SESSION_2, derived=True)["peer"]
    assert second == "codex-app-3f2a"


def test_the_same_handle_keeps_its_derived_name_across_registers(bridge):
    reg(bridge, "codex-app", SESSION_1, derived=True)
    first = reg(bridge, "codex-app", SESSION_2, derived=True)["peer"]
    again = reg(bridge, "codex-app", SESSION_2, derived=True)["peer"]
    assert again == first == "codex-app-3f2a"
    assert reg(bridge, "codex-app", SESSION_1, derived=True)["peer"] == "codex-app"


def test_a_derived_name_is_free_again_once_its_holder_is_offline(bridge):
    reg(bridge, "codex-app", SESSION_1, derived=True)
    bridge.update_status("codex-app", "offline")
    assert reg(bridge, "codex-app", SESSION_2, derived=True)["peer"] == "codex-app"


def test_an_explicit_name_held_online_is_refused_and_rebinds_only_on_takeover_or_once_the_holder_is_offline(
        bridge, clock):
    reg(bridge, "codex-app", SESSION_1)
    with pytest.raises(BridgeError) as info:
        reg(bridge, "codex-app", SESSION_2)  # no derived flag, an online holder: never rebound silently
    assert (info.value.code, info.value.status) == ("peer_name_taken", 409)
    assert json.loads(info.value.detail) == {"holder_handle": SESSION_1, "status": "idle"}
    view = reg(bridge, "codex-app", SESSION_2, takeover=True)
    assert view["peer"] == "codex-app" and view["handle"] == SESSION_2
    clock.advance(bridge.settings.offline_sec + 1)  # the holder went silent: the name is free again
    assert reg(bridge, "codex-app", SESSION_1)["handle"] == SESSION_1


def test_a_derived_name_held_by_an_offline_peer_is_taken_over(bridge):
    reg(bridge, "codex-app", SESSION_1, status="offline")
    assert reg(bridge, "codex-app", SESSION_2, derived=True)["peer"] == "codex-app"


# ------------------------------------------------------------------ HTTP: the answers the clients get

def test_http_unknown_name_is_404_with_the_guidance(live: LiveServer):
    with live.client() as client:
        response = client.post("/api/messages", json={"from": "human", "to": "ghost", "body": "x"})
    assert response.status_code == 404 and response.json()["error"] == "peer_not_found"
    assert "list_peers" in response.json()["detail"]


def test_http_handle_resolves_and_the_register_answer_carries_the_derived_name(live: LiveServer):
    with live.client() as client:
        first = client.post("/api/peers/register", json={"peer": "codex-app", "runtime": "codex",
                                                         "handle": SESSION_1, "workspace": "/w", "derived": True})
        second = client.post("/api/peers/register", json={"peer": "codex-app", "runtime": "codex",
                                                          "handle": SESSION_2, "workspace": "/w", "derived": True})
        assert first.json()["peer"] == "codex-app"
        assert second.json()["peer"] == "codex-app-3f2a"
        sent = client.post("/api/messages", json={"from": "human", "to": SESSION_2, "body": "by handle"})
    assert sent.status_code == 201 and sent.json()["to"] == "codex-app-3f2a"


# ------------------------------------------------------------------ review fixes

def computed_status(bridge, peer):
    return next(p for p in bridge.list_peers()["peers"] if p["peer"] == peer)["status"]

def test_a_reply_to_human_is_accepted_and_waits_in_the_dashboard_feed(live: LiveServer):
    """`human` is the dashboard's side of the conversation and is never registered. A reply to it succeeds (it was
    refused as peer_not_found before), it is stored with a pending delivery to human, and it is in the feed."""
    with live.client() as client:
        client.post("/api/peers/register", json={"peer": "codex-rep", "runtime": "codex", "handle": "thread-rep",
                                                 "workspace": "/w"}).raise_for_status()
        sent = client.post("/api/messages", json={"from": "codex-rep", "to": "human", "body": "done"})
        assert sent.status_code == 201, sent.text
        assert sent.json()["to"] == "human"
        assert [d["state"] for d in sent.json()["deliveries"]] == ["pending"]
        feed = client.get("/api/messages", params={"limit": 10}).json()["messages"]
        assert any(m["id"] == sent.json()["id"] and m["to"] == "human" for m in feed)


def test_a_direct_send_to_a_registered_peer_named_human_is_unchanged(bridge):
    message, created = bridge.send_message("codex-rep", "human", "to the dashboard")
    assert created is True and message["to"] == "human"


def test_an_idle_holder_past_the_offline_window_keeps_its_default_name(make_bridge, clock):
    """offline_sec=1: the idle Codex holder reads offline at once, but its stored status is idle, so it keeps the
    name; the newcomer gets the suffix."""
    bridge = make_bridge(offline_sec=1)
    reg(bridge, "codex-app", SESSION_1, derived=True, status="idle")
    clock.advance(5)
    assert computed_status(bridge, "codex-app") == "offline"  # the computed status says so
    assert reg(bridge, "codex-app", SESSION_2, derived=True)["peer"] == "codex-app-3f2a"


def test_a_holder_silent_for_more_than_twelve_hours_loses_the_default_name(bridge, clock):
    reg(bridge, "codex-app", SESSION_1, derived=True, status="idle")
    clock.advance(12 * 3600)  # exactly twelve hours: still held
    assert reg(bridge, "codex-app", SESSION_2, derived=True)["peer"] == "codex-app-3f2a"
    reg(bridge, "codex-other", SESSION_3, derived=True, status="idle")
    clock.advance(12 * 3600 + 1)
    assert reg(bridge, "codex-other", SESSION_2, derived=True)["peer"] == "codex-other"


def test_a_handle_with_two_rows_after_a_rename_resolves_to_the_most_recently_seen(bridge, clock):
    """A Claude /rename leaves the old and the new row on one session: the one seen last wins, not a 409."""
    reg(bridge, "claude-old", "sess-same", runtime="claude", status="idle")
    clock.advance(10)
    reg(bridge, "claude-new", "sess-same", runtime="claude", status="idle")
    message, _ = bridge.send_message("human", "sess-same", "after the rename")
    assert message["to"] == "claude-new"


def test_two_online_rows_seen_at_the_same_moment_are_still_ambiguous(bridge):
    reg(bridge, "claude-old", "sess-same", runtime="claude", status="idle")
    reg(bridge, "claude-new", "sess-same", runtime="claude", status="idle")  # same fake-clock instant
    with pytest.raises(BridgeError) as refused:
        bridge.send_message("human", "sess-same", "which one?")
    assert refused.value.code == "ambiguous_handle" and refused.value.status == 409
    assert "claude-old" in refused.value.detail and "claude-new" in refused.value.detail
