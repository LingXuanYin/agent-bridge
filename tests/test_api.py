"""REST, SSE and dashboard surfaces over a real uvicorn server (spec §5.1; decisions D2, D4)."""

from __future__ import annotations

import http.client
import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from agent_bridge import api, service
from conftest_http import LiveServer, live, parked, play_dsh_host, start_server, wait_until  # noqa: F401 (fixtures)

AGY = "agy-lead"
CLAUDE = "claude-assistant"


def register(client: httpx.Client, peer: str, handle: str, runtime: str = "antigravity", **extra) -> dict:
    payload = {"peer": peer, "runtime": runtime, "handle": handle, "workspace": "/workspace/app", **extra}
    response = client.post("/api/peers/register", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def send(client: httpx.Client, sender: str, to: str, body: str = "hello", **extra) -> httpx.Response:
    return client.post("/api/messages", json={"from": sender, "to": to, "body": body, **extra})


def wait_call(live: LiveServer, peer: str, handle: str, timeout: float, **params) -> httpx.Response:
    with live.client(timeout=timeout + 5) as client:
        return client.get(f"/api/peers/{peer}/wait", params={"handle": handle, "timeout": timeout, **params})


def read_sse(response: httpx.Response) -> Iterator[tuple[str, dict]]:
    name, data_lines = "message", []
    for line in response.iter_lines():
        if line == "":  # a blank line ends one event
            if data_lines:
                yield name, json.loads("\n".join(data_lines))
            name, data_lines = "message", []
        elif line.startswith("event:"):
            name = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:"):].strip())
        # ":" comment lines (keep-alive pings) are skipped


def test_health_reports_ok_version_and_uptime(live):
    with live.client() as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["version"] == "0.2.1"
    assert isinstance(body["uptime_sec"], int) and body["uptime_sec"] >= 0


def test_stats_endpoint_and_health_body_carry_the_same_stats(live):
    with live.client() as client:
        fresh = client.get("/api/stats")  # empty tables: every count is zero
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        send(client, AGY, CLAUDE, body="hi")
        stats = client.get("/api/stats")
        health = client.get("/api/health")
    assert fresh.status_code == 200
    assert fresh.json() == {
        "total_messages": 0, "paused_pairs": 0,
        "deliveries": {"pending": 0, "delivered": 0, "acked": 0, "dead": 0},
        "active_waiters": 0, "sse_clients": 0,
    }
    assert stats.json() == {
        "total_messages": 1, "paused_pairs": 0,
        "deliveries": {"pending": 1, "delivered": 0, "acked": 0, "dead": 0},
        "active_waiters": 0, "sse_clients": 0,
    }
    assert health.status_code == 200 and health.json()["stats"] == stats.json()


def test_register_status_and_list_peers_return_service_dicts(live):
    with live.client() as client:
        view = register(client, AGY, "h-agy", meta={"lane": "review"})
        status = client.post(f"/api/peers/{AGY}/status", json={"status": "idle"})
        missing = client.post("/api/peers/ghost/status", json={"status": "idle"})
        listing = client.get("/api/peers").json()
    assert view["peer"] == AGY and view["status"] == "busy" and view["unread_count"] == 0
    assert status.status_code == 200 and status.json()["status"] == "idle"
    assert missing.status_code == 409 and missing.json()["error"] == "peer_not_registered"
    assert listing["claude_sessions"] == []  # the fixture account folder is empty
    [peer] = listing["peers"]
    assert set(peer) == {"peer", "runtime", "handle", "workspace", "status", "pid",
                         "last_seen_at", "unread_count", "direct_unread_count", "meta", "waiter_active", "wake_seq",
                         "closed"}
    assert peer["status"] == "idle" and peer["meta"] == {"lane": "review"}


def test_send_is_201_then_200_for_a_duplicate_client_msg_id(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        first = send(client, AGY, CLAUDE, client_msg_id="dup-1")
        second = send(client, AGY, CLAUDE, client_msg_id="dup-1")
        other = send(client, AGY, CLAUDE, client_msg_id="dup-2")
        inbox = client.get("/api/messages", params={"to": CLAUDE}).json()["messages"]
    assert first.status_code == 201 and second.status_code == 200 and other.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    assert first.json()["from"] == AGY and first.json()["deliveries"][0]["state"] == "pending"
    assert sorted(m["client_msg_id"] for m in inbox) == ["dup-1", "dup-2"]  # the duplicate added nothing


def test_body_limit_is_32768_utf8_bytes_and_413_beyond(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        at_limit = send(client, AGY, CLAUDE, body="a" * 32768)
        over = send(client, AGY, CLAUDE, body="a" * 32769)
        over_multibyte = send(client, AGY, CLAUDE, body="中" * 10923)  # 32769 UTF-8 bytes
    assert at_limit.status_code == 201
    assert over.status_code == 413 and over.json()["error"] == "body_too_large"
    assert over_multibyte.status_code == 413


def test_malformed_json_non_object_and_missing_sender_are_400(live):
    with live.client() as client:
        broken = client.post("/api/messages", content=b"{not json", headers={"content-type": "application/json"})
        as_list = client.post("/api/messages", json=["not", "an", "object"])
        no_sender = client.post("/api/messages", json={"to": CLAUDE, "body": "hi"})
    for response in (broken, as_list, no_sender):
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_argument"


def test_unknown_message_is_404(live):
    with live.client() as client:
        read = client.get("/api/messages/msg_000000000000")
        ack = client.post("/api/messages/msg_000000000000/ack", json={"peer": CLAUDE})
    assert read.status_code == 404 and read.json()["error"] == "message_not_found"
    assert ack.status_code == 404 and ack.json()["error"] == "message_not_found"


def test_get_messages_filters_and_mark_delivered(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        register(client, AGY, "h-agy")  # the Bridge refuses a message to a name nobody holds
        first = send(client, AGY, CLAUDE, body="one").json()
        # An old client still sends kind and thread: they are accepted and ignored.
        second = send(client, AGY, CLAUDE, body="two", kind="notice", thread="thr_b")
        assert second.status_code == 201 and "kind" not in second.json() and "thread" not in second.json()
        second = second.json()
        reply = send(client, CLAUDE, AGY, body="three").json()

        def ids(params: dict) -> list[str]:
            response = client.get("/api/messages", params=params)
            assert response.status_code == 200, response.text
            return [m["id"] for m in response.json()["messages"]]

        assert ids({"to": CLAUDE, "from": AGY}) == [first["id"], second["id"]]
        assert ids({"to": CLAUDE, "kind": "notice", "thread": "thr_a"}) == [first["id"], second["id"]]
        assert ids({"peer": CLAUDE}) == [first["id"], second["id"], reply["id"]]
        assert ids({"to": AGY, "state": "pending"}) == [reply["id"]]
        assert ids({"to": CLAUDE, "state": "pending", "mark_delivered": "false"}) == [first["id"], second["id"]]

        marked = client.get("/api/messages", params={"to": CLAUDE, "state": "pending", "mark_delivered": "true"})
        assert [m["id"] for m in marked.json()["messages"]] == [first["id"], second["id"]]
        assert all(m["deliveries"][0]["state"] == "delivered" for m in marked.json()["messages"])
        assert ids({"to": CLAUDE, "state": "pending"}) == []
        assert ids({"to": CLAUDE, "state": "delivered"}) == [first["id"], second["id"]]

        for bad in ({"mark_delivered": "true"}, {"to": CLAUDE, "limit": "0"},
                    {"to": CLAUDE, "limit": "many"}, {"to": CLAUDE, "mark_delivered": "yes"}):
            assert client.get("/api/messages", params=bad).status_code == 400, bad


def test_ack_is_idempotent_and_only_recipients_may_ack(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        msg = send(client, AGY, CLAUDE, body="please review").json()
        first = client.post(f"/api/messages/{msg['id']}/ack", json={"peer": CLAUDE})
        again = client.post(f"/api/messages/{msg['id']}/ack", json={"peer": CLAUDE})
        stranger = client.post(f"/api/messages/{msg['id']}/ack", json={"peer": "someone-else"})
        fetched = client.get(f"/api/messages/{msg['id']}").json()
    assert first.status_code == 200 and first.json()["deliveries"][0]["state"] == "acked"
    assert again.status_code == 200
    assert again.json()["deliveries"][0]["acked_at"] == first.json()["deliveries"][0]["acked_at"]
    assert stranger.status_code == 400 and stranger.json()["error"] == "invalid_argument"
    assert fetched["deliveries"][0]["state"] == "acked"


def test_wait_returns_pending_messages_at_once_and_marks_them_delivered(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        msg = send(client, AGY, CLAUDE, body="already here").json()
    started = time.monotonic()
    response = wait_call(live, CLAUDE, "h-claude", timeout=5)
    elapsed = time.monotonic() - started
    body = response.json()
    assert response.status_code == 200 and body["status"] == "messages"
    assert [m["id"] for m in body["messages"]] == [msg["id"]]
    assert body["messages"][0]["deliveries"][0]["state"] == "delivered"
    assert elapsed < 2.0


def test_parked_waiter_wakes_when_another_request_sends(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        with ThreadPoolExecutor(max_workers=1) as pool:
            parked_call = pool.submit(wait_call, live, CLAUDE, "h-claude", 5)
            assert wait_until(lambda: parked(live, CLAUDE)), "waiter never parked"
            sent = send(client, AGY, CLAUDE, body="wake up").json()
            body = parked_call.result(timeout=5).json()
    assert body["status"] == "messages" and [m["id"] for m in body["messages"]] == [sent["id"]]


def test_a_second_waiter_supersedes_the_first(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(wait_call, live, CLAUDE, "h-claude", 5)
            assert wait_until(lambda: parked(live, CLAUDE)), "first waiter never parked"
            second = pool.submit(wait_call, live, CLAUDE, "h-claude", 5)
            old = first.result(timeout=5).json()
            sent = send(client, AGY, CLAUDE, body="for the newest waiter").json()
            new = second.result(timeout=5).json()
    assert old == {"status": "superseded", "messages": []}
    assert new["status"] == "messages" and [m["id"] for m in new["messages"]] == [sent["id"]]


def test_stale_handle_is_superseded_without_evicting_the_current_waiter(live):
    with live.client() as client:
        register(client, CLAUDE, "h-new", runtime="claude")
        with ThreadPoolExecutor(max_workers=2) as pool:
            current = pool.submit(wait_call, live, CLAUDE, "h-new", 5)
            assert wait_until(lambda: parked(live, CLAUDE)), "current waiter never parked"
            stale = wait_call(live, CLAUDE, "h-old", 5).json()
            assert stale == {"status": "superseded", "messages": []}
            assert parked(live, CLAUDE)  # still registered after the stale call
            sent = send(client, AGY, CLAUDE, body="still for the current handle").json()
            body = current.result(timeout=5).json()
    assert body["status"] == "messages" and [m["id"] for m in body["messages"]] == [sent["id"]]


def test_wait_times_out_with_timeout_status(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
    assert wait_call(live, CLAUDE, "h-claude", timeout=0.3).json() == {"status": "timeout", "messages": []}


def test_wait_unregistered_peer_is_409_and_bad_parameters_are_400(live):
    with live.client() as client:
        unknown = client.get("/api/peers/ghost/wait", params={"handle": "h", "timeout": 0.1})
        register(client, CLAUDE, "h-claude", runtime="claude")
        no_handle = client.get(f"/api/peers/{CLAUDE}/wait", params={"timeout": 0.1})
        not_a_number = client.get(f"/api/peers/{CLAUDE}/wait", params={"handle": "h-claude", "timeout": "soon"})
        not_finite = client.get(f"/api/peers/{CLAUDE}/wait", params={"handle": "h-claude", "timeout": "nan"})
    assert unknown.status_code == 409 and unknown.json()["error"] == "peer_not_registered"
    for response in (no_handle, not_a_number, not_finite):
        assert response.status_code == 400 and response.json()["error"] == "invalid_argument"


def test_wait_ignores_the_retired_kinds_parameter(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
        first = send(client, AGY, CLAUDE, body="do it", kind="request").json()
        second = send(client, AGY, CLAUDE, body="fyi", kind="notice").json()
    old_client = wait_call(live, CLAUDE, "h-claude", timeout=0.5, kinds="notice")
    assert old_client.status_code == 200
    assert [m["id"] for m in old_client.json()["messages"]] == [first["id"], second["id"]]


def test_waiter_that_disconnects_before_a_send_leaves_the_message_pending(live):
    """D2: the parked waiter sees its client is gone when the message arrives, so it marks nothing."""
    with live.client() as client:
        register(client, "carol", "h-carol", runtime="other")
        baseline = live.open_connections
        raw = http.client.HTTPConnection("127.0.0.1", live.port, timeout=5)
        raw.request("GET", "/api/peers/carol/wait?handle=h-carol&timeout=5")
        assert wait_until(lambda: parked(live, "carol")), "waiter never parked"
        raw.close()  # the caller goes away while its waiter is parked
        assert wait_until(lambda: live.open_connections <= baseline), "server did not notice the disconnect"
        sent = send(client, AGY, "carol", body="sent after the caller left").json()
        assert wait_until(lambda: not parked(live, "carol")), "dead waiter did not finish"
        state = client.get(f"/api/messages/{sent['id']}").json()["deliveries"][0]["state"]
    assert state == "pending"
    with live.client() as client:
        body = client.get("/api/peers/carol/wait", params={"handle": "h-carol", "timeout": 2}).json()
    assert body["status"] == "messages" and [m["id"] for m in body["messages"]] == [sent["id"]]


def test_breaker_pauses_a_pair_and_resume_clears_it(start_server):
    live = start_server(thread_max_msgs=2)
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        statuses = [send(client, AGY, CLAUDE, body=f"loop {i}").status_code for i in range(3)]
        pauses = client.get("/api/pauses").json()["pauses"]
        resumed = client.post("/api/pauses/resume", json={"a": CLAUDE, "b": AGY})  # order-free
        again = client.post("/api/pauses/resume", json={"a": AGY, "b": CLAUDE})  # not paused: no-op
        missing = client.post("/api/pauses/resume", json={"a": AGY})
        after = client.get("/api/pauses").json()
    assert statuses == [201, 201, 201]
    [pause] = pauses
    assert set(pause) == {"a", "b", "paused_at", "paused_reason"}
    assert {pause["a"], pause["b"]} == {AGY, CLAUDE} and pause["paused_reason"] == "rate_limit_exceeded"
    assert resumed.status_code == 200 and resumed.json()["paused"] is False
    assert again.status_code == 200 and again.json()["paused"] is False
    assert missing.status_code == 400 and missing.json()["error"] == "invalid_argument"
    assert after == {"pauses": []}


def test_events_stream_opens_with_a_snapshot_then_pushes_live_events(live):
    with live.client() as client:
        register(client, CLAUDE, "h-claude", runtime="claude")
    stream_client = httpx.Client(base_url=live.base_url, trust_env=False, timeout=httpx.Timeout(5, read=3))
    with stream_client, stream_client.stream("GET", "/api/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = read_sse(response)
        name, snapshot = next(events)
        assert name == "snapshot"
        assert {"peers", "claude_sessions", "pauses", "messages"} <= set(snapshot)
        assert [p["peer"] for p in snapshot["peers"]] == [CLAUDE]
        with live.client() as client:
            sent = send(client, AGY, CLAUDE, body="pushed live").json()
        for name, data in events:
            if name == "message_created":
                break
        else:
            pytest.fail("no message_created event arrived")
    assert data["id"] == sent["id"] and data["body"] == "pushed live"
    # the client has gone: the server must release its subscription
    assert wait_until(lambda: not live.bridge._subscriptions), "SSE subscription was not closed"  # noqa: SLF001


def test_root_serves_a_placeholder_until_the_dashboard_file_exists(live, tmp_path, monkeypatch):
    page = tmp_path / "web" / "index.html"
    monkeypatch.setattr(api, "INDEX_PATH", page)
    with live.client() as client:
        placeholder = client.get("/")
        page.parent.mkdir(parents=True)
        page.write_text("<h1>board</h1>", encoding="utf-8")
        served = client.get("/")
    assert placeholder.status_code == 200
    assert placeholder.headers["content-type"].startswith("text/html")
    assert "dashboard pending" in placeholder.text
    assert served.text == "<h1>board</h1>"



def test_deeply_nested_json_is_400(live: LiveServer) -> None:
    with live.client(timeout=10) as c:
        r = c.post("/api/messages", content="[" * 200000, headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_argument"


def test_out_of_range_pid_is_400(live: LiveServer) -> None:
    with live.client() as c:
        for pid in (99999999999999999999, -1, 0):
            r = c.post("/api/peers/register",
                       json={"peer": "p", "runtime": "other", "handle": "h", "workspace": "w", "pid": pid})
            assert r.status_code == 400, pid


def test_observe_only_message_is_stored_acked(live):
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        r = client.post("/api/messages", json={"from": CLAUDE, "to": "claude-other", "body": "native", "observe_only": True})
        bad = client.post("/api/messages", json={"from": CLAUDE, "to": AGY, "body": "x", "observe_only": "yes"})
    assert r.status_code == 201
    assert [(d["peer"], d["state"]) for d in r.json()["deliveries"]] == [("claude-other", "acked")]
    assert bad.status_code == 400


def test_launch_routes_create_update_and_list(live):
    with live.client() as client:
        register(client, "cx-new", "thread-1", runtime="codex")
        created = client.post("/api/launches", json={
            "opened_by": AGY, "runtime": "codex", "peer": "cx-new", "cwd": "/workspace/app",
            "handle": "thread-1", "pid": 4321,
        })
        launch = created.json()
        patched = client.patch(f"/api/launches/{launch['id']}", json={"status": "registered"})
        missing = client.patch("/api/launches/lch_nope00000000", json={"status": "failed"})
        listing = client.get("/api/launches", params={"opened_by": AGY, "runtime": "codex"})
        empty = client.get("/api/launches", params={"opened_by": "nobody"})
        unfiltered = client.get("/api/launches?opened_by=&runtime=")
    assert unfiltered.status_code == 200 and len(unfiltered.json()["launches"]) == 1
    assert created.status_code == 201
    assert launch["status"] == "launched" and launch["pid"] == 4321 and launch["alive"] is True
    assert patched.status_code == 200 and patched.json()["status"] == "registered"
    assert patched.json()["handle"] == "thread-1"  # only status was sent
    assert missing.status_code == 404 and missing.json()["error"] == "launch_not_found"
    assert listing.status_code == 200 and [item["id"] for item in listing.json()["launches"]] == [launch["id"]]
    assert empty.status_code == 200 and empty.json() == {"launches": []}


def test_antigravity_launch_route_is_201_and_503_without_the_sidecar(live, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:5555")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-secret")
    monkeypatch.setattr(service, "_create_conversation", lambda addr, token, body: "conv-rest-1")
    with live.client() as client:
        created = client.post("/api/launches/antigravity", json={
            "opened_by": AGY, "peer": "agy-helper", "cwd": "/workspace/app", "task": "hello"})
        monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS")
        unavailable = client.post("/api/launches/antigravity", json={
            "opened_by": AGY, "peer": "agy-two", "cwd": "/workspace/app"})
        bad = client.post("/api/launches/antigravity", json={"opened_by": AGY, "peer": "agy-three"})
    assert created.status_code == 201
    launch = created.json()
    assert launch["status"] == "registered" and launch["handle"] == "conv-rest-1"
    assert launch["task_message_id"] is not None and launch["alive"] is True
    assert unavailable.status_code == 503 and unavailable.json()["error"] == "antigravity_unavailable"
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_argument"


def test_launch_routes_reject_bad_input_with_400(live):
    with live.client() as client:
        register(client, "cx-new", "thread-1", runtime="codex")
        launch = client.post("/api/launches", json={
            "opened_by": AGY, "runtime": "codex", "peer": "cx-new", "cwd": "/workspace/app"}).json()
        responses = [
            client.post("/api/launches", json={"opened_by": AGY, "peer": "cx-new", "cwd": "/workspace/app"}),
            client.post("/api/launches", json=[]),
            client.patch(f"/api/launches/{launch['id']}", json={"status": "done"}),
            client.patch(f"/api/launches/{launch['id']}", json={"pid": 0}),
            client.get("/api/launches", params={"runtime": "nope"}),
        ]
    for response in responses:
        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_argument"


def test_dsh_launch_round_trip_over_http_is_201(live):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(play_dsh_host, live, "dsh-host-rest", "session-rest-1")
        assert wait_until(lambda: "dsh-host-rest" in live.bridge._dsh_hosts)  # noqa: SLF001
        with live.client(timeout=15) as client:
            created = client.post("/api/launches/dsh", json={
                "opened_by": AGY, "peer": "dsh-rest", "cwd": "/workspace/app", "task": "hello"})
        assert future.result(timeout=15) == {"accepted": True}
    assert created.status_code == 201
    launch = created.json()
    assert launch["status"] == "registered" and launch["runtime"] == "dsh" and launch["handle"] == "session-rest-1"
    assert launch["task_message_id"] is not None and launch["alive"] is True


def test_dsh_launcher_routes_answer_as_documented(live):
    with live.client() as client:
        # Before any host has polled: no launcher, so the launch is refused at once (a poll would make a host available).
        unavailable = client.post("/api/launches/dsh", json={"opened_by": AGY, "peer": "dsh-one", "cwd": "/w"})
        bad_launch = client.post("/api/launches/dsh", json={"opened_by": AGY, "peer": "dsh-two"})
        idle = client.get("/api/dsh/launcher/wait", params={"host": "dsh-host-idle", "timeout": 0})
        no_host = client.get("/api/dsh/launcher/wait", params={"timeout": 0})
        unknown = client.post("/api/dsh/launcher/result", json={
            "host": "dsh-host-idle", "request_id": "dshreq_gone", "ok": True, "session_id": "s"})
        bad_result = client.post("/api/dsh/launcher/result", json={"host": "dsh-host-idle", "request_id": "x"})
        not_object = client.post("/api/dsh/launcher/result", content=b"[]",
                                 headers={"Content-Type": "application/json"})
    assert unavailable.status_code == 503 and unavailable.json()["error"] == "dsh_unavailable"
    assert bad_launch.status_code == 400 and bad_launch.json()["error"] == "invalid_argument"
    assert idle.status_code == 200 and idle.json() == {"request": None}
    assert no_host.status_code == 400 and no_host.json()["error"] == "invalid_argument"
    assert unknown.status_code == 200 and unknown.json() == {"accepted": False}
    assert bad_result.status_code == 400 and bad_result.json()["error"] == "invalid_argument"
    assert not_object.status_code == 400


# ------------------------------------------------ leases, nack, requeue, gateways (delivery redesign §3.6)

MEDIUM, HIGH = "S-1-16-8192", "S-1-16-12288"


def state_of(client: httpx.Client, message_id: str) -> dict:
    return client.get(f"/api/messages/{message_id}").json()["deliveries"][0]


def test_wait_and_pull_answer_attempts_and_lease_until_and_take_lease_sec(live):
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        one = send(client, AGY, CLAUDE, body="one").json()
        assert state_of(client, one["id"]) == {
            "peer": CLAUDE, "state": "pending", "delivered_at": None, "acked_at": None, "attempts": 0,
            "lease_until": None, "claimed_by": None, "last_error": None, "dead_at": None, "not_before": None}
        waited = wait_call(live, CLAUDE, "h-claude", timeout=2, lease_sec=120).json()["messages"]
        two = send(client, AGY, CLAUDE, body="two").json()
        pulled = client.get("/api/messages", params={"to": CLAUDE, "state": "pending", "mark_delivered": "true",
                                                     "lease_sec": 99999}).json()["messages"]
        bad_wait = client.get(f"/api/peers/{CLAUDE}/wait", params={"handle": "h-claude", "lease_sec": "long"})
        bad_pull = client.get("/api/messages", params={"to": CLAUDE, "mark_delivered": "true", "lease_sec": "nan"})

    def lease_seconds(message: dict) -> float:
        delivery = message["deliveries"][0]
        assert (message["attempts"], message["lease_until"]) == (delivery["attempts"], delivery["lease_until"])
        assert (delivery["state"], delivery["attempts"], delivery["claimed_by"]) == ("delivered", 1, "h-claude")
        return (service._parse_stamp(delivery["lease_until"]) - service._parse_stamp(delivery["delivered_at"])
                ).total_seconds()

    assert [m["id"] for m in waited] == [one["id"]] and [m["id"] for m in pulled] == [two["id"]]
    assert lease_seconds(waited[0]) == 120
    assert lease_seconds(pulled[0]) == 3600  # clamped to the one-hour ceiling
    for response in (bad_wait, bad_pull):
        assert response.status_code == 400 and response.json()["error"] == "invalid_argument"


def test_nack_route_returns_the_delivery_to_pending_and_checks_its_arguments(start_server):
    live = start_server(nack_backoff_sec=2)  # the shipped first hold is 5 s: the test would wait that long
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        msg = send(client, AGY, CLAUDE, body="x").json()
        path = f"/api/messages/{msg['id']}/nack"
        wait_call(live, CLAUDE, "h-claude", timeout=2)
        nacked = client.post(path, json={"peer": CLAUDE, "reason": "prompt.submit dropped it"})
        again = client.post(path, json={"peer": CLAUDE})  # already pending: unchanged
        missing = client.post("/api/messages/msg_000000000000/nack", json={"peer": CLAUDE})
        stranger = client.post(path, json={"peer": "someone-else"})
        no_peer = client.post(path, json={"reason": "who?"})
        bad_reason = client.post(path, json={"peer": CLAUDE, "reason": 7})
        held = wait_call(live, CLAUDE, "h-claude", timeout=0).json()
        started = time.monotonic()
        redelivered = wait_call(live, CLAUDE, "h-claude", timeout=10).json()  # parked until the backoff is over
        waited = time.monotonic() - started
    assert nacked.status_code == 200
    delivery = nacked.json()["deliveries"][0]
    assert (delivery["state"], delivery["last_error"], delivery["attempts"], delivery["lease_until"]) == (
        "pending", "prompt.submit dropped it", 1, None)
    # The backoff of a first nack is 2 s (rounded up to a whole second): nothing hands the message out before.
    assert 2 <= (service._parse_stamp(delivery["not_before"]) - service._parse_stamp(nacked.json()["created_at"])
                 ).total_seconds() <= 4
    assert held == {"status": "timeout", "messages": []}
    assert 0.5 < waited < 6, waited  # the parked wait answered when the hold ended, not at its own timeout
    assert again.status_code == 200 and again.json()["deliveries"][0] == delivery
    assert missing.status_code == 404 and missing.json()["error"] == "message_not_found"
    for response in (stranger, no_peer, bad_reason):
        assert response.status_code == 400 and response.json()["error"] == "invalid_argument"
    assert [(m["id"], m["attempts"]) for m in redelivered["messages"]] == [(msg["id"], 2)]


def test_a_dead_letter_is_listed_counted_and_requeued_over_http(start_server):
    live = start_server(max_attempts=1)
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        msg = send(client, AGY, CLAUDE, body="x").json()
        path = f"/api/messages/{msg['id']}"
        wait_call(live, CLAUDE, "h-claude", timeout=2)
        dead = client.post(f"{path}/nack", json={"peer": CLAUDE, "reason": "gone"}).json()["deliveries"][0]
        not_handed_out = wait_call(live, CLAUDE, "h-claude", timeout=0.2).json()
        listed = client.get("/api/messages", params={"to": CLAUDE, "state": "dead"}).json()["messages"]
        stats = client.get("/api/stats").json()["deliveries"]
        health = client.get("/api/health").json()["stats"]["deliveries"]
        missing = client.post("/api/messages/msg_000000000000/requeue", json={"peer": CLAUDE})
        stranger = client.post(f"{path}/requeue", json={"peer": "someone-else"})
        no_peer = client.post(f"{path}/requeue", json={})
        requeued = client.post(f"{path}/requeue", json={"peer": CLAUDE})
        twice = client.post(f"{path}/requeue", json={"peer": CLAUDE})  # idempotent: the deploy notes rely on it
        taken = wait_call(live, CLAUDE, "h-claude", timeout=2).json()
        client.post(f"{path}/ack", json={"peer": CLAUDE}).raise_for_status()
        acked = client.post(f"{path}/requeue", json={"peer": CLAUDE})
    assert (dead["state"], dead["last_error"], dead["attempts"]) == ("dead", "gone", 1) and dead["dead_at"]
    assert not_handed_out == {"status": "timeout", "messages": []}
    assert [m["id"] for m in listed] == [msg["id"]]
    assert stats == health == {"pending": 0, "delivered": 0, "acked": 0, "dead": 1}
    assert missing.status_code == 404 and missing.json()["error"] == "message_not_found"
    for response in (stranger, no_peer):
        assert response.status_code == 400 and response.json()["error"] == "invalid_argument"
    for response in (requeued, twice):
        assert response.status_code == 200
        revived = response.json()["deliveries"][0]
        assert (revived["state"], revived["attempts"], revived["dead_at"], revived["last_error"]) == (
            "pending", 0, None, None)
    assert [(m["id"], m["attempts"]) for m in taken["messages"]] == [(msg["id"], 1)]
    assert acked.status_code == 409 and acked.json()["error"] == "already_acked"


def test_register_answers_409_peer_name_taken_with_the_holder_and_takeover_replaces_it(live):
    with live.client() as client:
        register(client, CLAUDE, "sess-1", runtime="claude", status="idle", meta={"integrity": HIGH})
        fields = {"peer": CLAUDE, "runtime": "claude", "handle": "sess-2", "workspace": "/workspace/app"}
        with ThreadPoolExecutor(max_workers=1) as pool:  # a Claude holder holds its name while its mod long-polls
            parked_call = pool.submit(wait_call, live, CLAUDE, "sess-1", 5)
            assert wait_until(lambda: parked(live, CLAUDE)), "holder never parked"
            refused = client.post("/api/peers/register", json=fields)
            not_true = client.post("/api/peers/register", json={**fields, "takeover": "yes"})  # only JSON true counts
            still = client.get("/api/peers").json()["peers"][0]
            taken = client.post("/api/peers/register", json={**fields, "takeover": True})
            parked_call.result(timeout=5)
    for response in (refused, not_true):
        assert response.status_code == 409 and response.json()["error"] == "peer_name_taken"
        assert json.loads(response.json()["detail"]) == {"holder_handle": "sess-1", "status": "idle"}
    assert still["handle"] == "sess-1"
    assert taken.status_code == 200 and taken.json()["handle"] == "sess-2"
    assert taken.json()["meta"] == {}  # no meta sent with the new handle: the old session's integrity is not inherited


def test_a_gateway_gets_relay_items_over_http_and_its_nack_hands_the_message_to_the_target(live):
    gateway = "agent-bridge-gateway-high"
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "sess-c", runtime="claude", meta={"integrity": HIGH})
        register(client, gateway, "sess-g", runtime="claude", meta={"integrity": HIGH, "role": "gateway"})
        peers = {p["peer"]: p for p in client.get("/api/peers").json()["peers"]}
        with ThreadPoolExecutor(max_workers=1) as pool:
            parked_call = pool.submit(wait_call, live, gateway, "sess-g", 5, relay="only")
            assert wait_until(lambda: parked(live, gateway)), "gateway never parked"
            msg = send(client, AGY, CLAUDE, body="through the gateway").json()
            taken = parked_call.result(timeout=5).json()
        claimed = state_of(client, msg["id"])
        nacked = client.post(f"/api/messages/{msg['id']}/nack",
                             json={"peer": CLAUDE, "relay": gateway, "reason": "isDelivered:false"})
        with ThreadPoolExecutor(max_workers=1) as pool:  # the gateway polls again; the pair is blocked now
            parked_call = pool.submit(wait_call, live, gateway, "sess-g", 5, relay="only")
            assert wait_until(lambda: parked(live, gateway)), "gateway never parked again"
            own = wait_call(live, CLAUDE, "sess-c", timeout=2, relay=1).json()
            client.post(f"/api/messages/{msg['id']}/ack", json={"peer": CLAUDE}).raise_for_status()
            broadcast = send(client, AGY, "*", body="everyone").json()
            # the gateway's next poll replaces the parked one, which had nothing to forward
            next_poll = wait_call(live, gateway, "sess-g", timeout=0, relay="only").json()
            idle_gateway = parked_call.result(timeout=5).json()
    assert peers[gateway]["meta"] == {"integrity": HIGH, "role": "gateway"}  # meta comes back as it was sent
    assert taken["messages"] == []
    assert [(f["peer"], f["handle"], f["message"]["id"], f["message"]["attempts"]) for f in taken["relay"]] == [
        (CLAUDE, "sess-c", msg["id"], 1)]
    assert taken["relay"][0]["message"]["lease_until"] == claimed["lease_until"] is not None
    assert claimed["claimed_by"] == f"gw:{gateway}"
    assert nacked.status_code == 200 and nacked.json()["deliveries"][0]["state"] == "pending"
    assert nacked.json()["deliveries"][0]["last_error"] == "isDelivered:false"
    assert [(m["id"], m["attempts"]) for m in own["messages"]] == [(msg["id"], 2)] and "relay" not in own
    assert idle_gateway == {"status": "superseded", "messages": []}
    assert next_poll == {"status": "timeout", "messages": []}
    assert [d["peer"] for d in broadcast["deliveries"]] == [CLAUDE]  # a gateway gets no broadcast


def test_the_background_reaper_returns_an_expired_claim_without_any_request(start_server):
    live = start_server(lease_sec=1, reaper_interval_sec=0.05)
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, "carol", "h-carol", runtime="other")
        msg = send(client, AGY, "carol", body="x").json()
        assert wait_call(live, "carol", "h-carol", timeout=2).json()["status"] == "messages"
        assert state_of(client, msg["id"])["state"] == "delivered"
        # No wait and no pull from here on: only the reaper can give the claim back.
        assert wait_until(lambda: state_of(client, msg["id"])["state"] == "pending", timeout=10)
        delivery = state_of(client, msg["id"])
    assert (delivery["last_error"], delivery["attempts"], delivery["lease_until"]) == ("lease expired", 1, None)


def test_sse_carries_nack_dead_and_requeue_events(start_server):
    live = start_server(max_attempts=1)
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        seen: list[tuple[str, dict]] = []
        with client.stream("GET", "/api/events") as stream:
            events = read_sse(stream)
            assert next(events)[0] == "snapshot"
            msg = send(client, AGY, CLAUDE, body="x").json()
            wait_call(live, CLAUDE, "h-claude", timeout=2)
            client.post(f"/api/messages/{msg['id']}/nack", json={"peer": CLAUDE, "reason": "boom"})
            client.post(f"/api/messages/{msg['id']}/requeue", json={"peer": CLAUDE})
            for name, data in events:
                if name.startswith("message_"):
                    seen.append((name, data))
                if name == "message_requeued":
                    break
    assert [name for name, _ in seen] == ["message_created", "message_delivered", "message_nacked", "message_dead",
                                          "message_requeued"]
    delivered, nacked, dead, requeued = (data for _, data in seen[1:])
    assert set(delivered) == {"id", "peer", "delivered_at", "lease_until", "attempts"} and delivered["attempts"] == 1
    assert nacked == {"id": msg["id"], "peer": CLAUDE, "reason": "boom", "attempts": 1}
    assert dead == {"id": msg["id"], "peer": CLAUDE, "reason": "boom"}
    assert requeued == {"id": msg["id"], "peer": CLAUDE}


def test_renew_route_moves_the_lease_and_checks_its_arguments(live):
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        msg = send(client, AGY, CLAUDE, body="x").json()
        path = f"/api/messages/{msg['id']}/renew"
        not_claimed = client.post(path, json={"peer": CLAUDE, "lease_sec": 3600})
        taken = wait_call(live, CLAUDE, "h-claude", timeout=2, lease_sec=30).json()["messages"][0]
        renewed = client.post(path, json={"peer": CLAUDE, "lease_sec": 3600})
        default = client.post(path, json={"peer": CLAUDE})  # the default lease is shorter: nothing changes
        missing = client.post("/api/messages/msg_000000000000/renew", json={"peer": CLAUDE})
        stranger = client.post(path, json={"peer": "someone-else"})
        no_peer = client.post(path, json={"lease_sec": 60})
        bad_lease = client.post(path, json={"peer": CLAUDE, "lease_sec": "long"})
    assert not_claimed.status_code == 200 and not_claimed.json()["deliveries"][0]["state"] == "pending"
    assert renewed.status_code == 200
    delivery = renewed.json()["deliveries"][0]
    assert (delivery["state"], delivery["attempts"], delivery["claimed_by"]) == ("delivered", 1, "h-claude")
    seconds = (service._parse_stamp(delivery["lease_until"]) - service._parse_stamp(taken["lease_until"])).total_seconds()
    assert 3565 <= seconds <= 3575  # from a 30 s lease to a one-hour lease
    assert default.status_code == 200 and default.json()["deliveries"][0] == delivery
    assert missing.status_code == 404 and missing.json()["error"] == "message_not_found"
    for response in (stranger, no_peer, bad_lease):
        assert response.status_code == 400 and response.json()["error"] == "invalid_argument"


def test_ack_nack_and_renew_take_attempt_and_register_takes_fresh_over_http(live):
    # Red when: the routes stop passing `attempt` / `fresh` on (review items 4 and 7).
    with live.client() as client:
        register(client, AGY, "h-agy")
        register(client, CLAUDE, "h-claude", runtime="claude")
        msg = send(client, AGY, CLAUDE, body="x").json()
        wait_call(live, CLAUDE, "h-claude", timeout=2)  # claim 1
        base = f"/api/messages/{msg['id']}"
        stale = [client.post(f"{base}/{verb}", json={"peer": CLAUDE, "attempt": 7}) for verb in ("ack", "nack", "renew")]
        bad = client.post(f"{base}/nack", json={"peer": CLAUDE, "attempt": "1"})
        assert state_of(client, msg["id"])["state"] == "delivered"
        renewed = client.post(f"{base}/renew", json={"peer": CLAUDE, "attempt": 1, "lease_sec": 600})
        # a new process under the same handle: its first registration gives the old claim back
        fresh = client.post("/api/peers/register", json={
            "peer": CLAUDE, "runtime": "claude", "handle": "h-claude", "workspace": "/workspace/app", "fresh": True})
        assert state_of(client, msg["id"])["state"] == "pending"
    for response in stale:
        assert response.status_code == 200 and "attempt 7" in response.json()["ignored"], response.text
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_argument"
    assert renewed.status_code == 200 and "ignored" not in renewed.json()
    assert fresh.status_code == 200


def test_gateways_ensure_grants_once_and_rejects_bad_bodies(live):
    with live.client() as client:
        body = {"peer": CLAUDE, "integrity": "S-1-16-12288"}
        first = client.post("/api/gateways/ensure", json=body)
        assert first.status_code == 200
        assert first.json()["launch"] is True
        assert first.json()["name"] == "agent-bridge-gateway-high"
        assert first.json()["lease_sec"] == 90
        again = client.post("/api/gateways/ensure", json={**body, "peer": "someone-else"})
        assert again.json() == {"launch": False, "reason": "lease"}
        bad = client.post("/api/gateways/ensure", json={"peer": CLAUDE})
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid_argument"
