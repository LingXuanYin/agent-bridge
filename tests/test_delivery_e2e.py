"""The delivery chain end to end (spec bridge-delivery-redesign): the real clients against the real Bridge.

Nothing here is a fake Bridge: every test starts the Bridge app under uvicorn on a free port (conftest_http) and
talks to it over HTTP. The clients are the shipped ones: the Antigravity hook and the Codex hook run as
subprocesses, the Antigravity relay's Worker runs as it does in the sidecar, the dsh plugin runs under node in a
fake dsh context. Only what cannot run in a test is replaced, and each test names it: the Antigravity App's
`agentapi` (the relay's subprocess call) and the dsh session (its `followup`). The Claude Code mod cannot run under
pytest at all; what it sends and what the Bridge answers is pinned by tests/test_claude_mod_contract.py, and the
gateway and takeover tests below make the same calls over HTTP.

Time is real: the Bridge is started with a 2 s first nack backoff (the shipped one is 5 s), so a few tests wait 2-3 s for a redelivery."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest_http import parked, start_server, wait_until  # noqa: F401 (the live fixture below needs start_server)

ROOT = Path(__file__).resolve().parents[1]
AGY_PLUGIN = ROOT / ".agents" / "plugins" / "agent-bridge"
AGY_HOOK = AGY_PLUGIN / "scripts" / "agy_hook.py"
CODEX_HOOK = ROOT / "integrations" / "codex" / "hooks" / "codex_hook.py"
RELAY = AGY_PLUGIN / "sidecars" / "bridge_relay" / "relay.py"
DSH = ROOT / "integrations" / "dsh"
DSH_DRIVER = ROOT / "tests" / "dsh_e2e_driver.mjs"

AGY, CODEX, CLAUDE, SENDER = "agy-e2e", "codex-e2e", "claude-e2e", "sender-e2e"
GATEWAY = "agent-bridge-gateway-high"
HIGH = "S-1-16-12288"
CONV = "conv-e2e"
THREAD = "thread-e2e"
BACKOFF = 2  # Settings.nack_backoff_sec of these tests (the default is 5), the first hold


@pytest.fixture
def live(start_server):
    return start_server(nack_backoff_sec=BACKOFF)


# --------------------------------------------------------------------------- helpers

def register(client, peer, handle, runtime="other", **fields):
    response = client.post("/api/peers/register", json={
        "peer": peer, "runtime": runtime, "handle": handle, "workspace": "/workspace/app", "status": "idle", **fields})
    assert response.status_code == 200, response.text
    return response.json()


def send(client, to, body="hello") -> str:
    if not any(p["peer"] == SENDER for p in client.get("/api/peers").json()["peers"]):
        register(client, SENDER, "h-sender")
    response = client.post("/api/messages", json={"from": SENDER, "to": to, "body": body})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def delivery(client, msg_id) -> dict:
    (row,) = client.get(f"/api/messages/{msg_id}").json()["deliveries"]
    return row


def wait(client, peer, handle, timeout=0, **params):
    response = client.get(f"/api/peers/{peer}/wait", params={"handle": handle, "timeout": timeout, **params})
    assert response.status_code == 200, response.text
    return response.json()


def moment(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def seconds_until(stamp: str) -> float:
    return (moment(stamp) - datetime.now(timezone.utc)).total_seconds()


def sleep_past(stamp: str) -> None:
    """Sleeps until the Bridge's clock is past `stamp` (a delivery's not_before)."""
    time.sleep(max(0.0, seconds_until(stamp)) + 0.15)


def run_hook(script, event, payload, base_url, state_dir, cwd):
    """Runs a hook the way its host does: the payload on stdin, a bare environment, one JSON object on stdout."""
    env = {"PATH": os.environ.get("PATH", ""), "AGENT_BRIDGE_URL": base_url, "AGENT_BRIDGE_LANG": "en",
           "AGENT_BRIDGE_HOOK_STATE_DIR": str(state_dir)}
    proc = subprocess.run([sys.executable, str(script), event], input=json.dumps(payload).encode("utf-8"),
                          cwd=str(cwd), env=env, capture_output=True, timeout=30)
    assert proc.returncode == 0 and proc.stderr == b"", proc.stderr
    return json.loads(proc.stdout.decode("utf-8"))


@pytest.fixture
def agy(live, tmp_path):
    """Calls the Antigravity hook for one conversation in a workspace whose peer name is AGY."""
    ws = tmp_path / "agy-ws"
    ws.mkdir()
    (ws / ".agent-bridge.json").write_text(json.dumps({"peers": {"antigravity": AGY}}), encoding="utf-8")

    def call(event, conv=CONV) -> dict:
        payload = {"conversationId": conv, "workspacePaths": [str(ws)], "transcriptPath": "",
                   "artifactDirectoryPath": "", "modelName": "auto", "lastUserInput": "hello",
                   "hookEventName": event, "cwd": str(ws)}
        if event == "PreInvocation":
            payload |= {"invocationNum": 3, "initialNumSteps": 10}
        if event == "Stop":
            payload |= {"executionNum": 1, "terminationReason": "NO_TOOL_CALL", "error": "",
                        "fullyIdle": True, "continuationActive": False}
        return run_hook(AGY_HOOK, event, payload, live.base_url, tmp_path / "hook-state", AGY_PLUGIN)

    return call


@pytest.fixture
def codex(live, tmp_path):
    """Calls the Codex hook for one thread in a workspace whose peer name is CODEX."""
    ws = tmp_path / "codex-ws"
    ws.mkdir()
    (ws / ".agent-bridge.json").write_text(json.dumps({"peers": {"codex": CODEX}}), encoding="utf-8")

    def call(event, session=THREAD, **fields) -> dict:
        payload = {"session_id": session, "cwd": str(ws), "transcript_path": "", "hook_event_name": event}
        if event == "Stop":
            payload |= {"turn_id": "t", "stop_hook_active": False}
        return run_hook(CODEX_HOOK, event, payload | fields, live.base_url, tmp_path / "hook-state", ws)

    return call


def agy_text(data: dict) -> str:
    return data["injectSteps"][0]["systemMessage"]["systemMessage"]


def codex_text(data: dict) -> str:
    return data["reason"] if "decision" in data else data["hookSpecificOutput"]["additionalContext"]


def load_relay():
    spec = importlib.util.spec_from_file_location("relay_e2e", RELAY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- hooks: lease, inject, ack on the next call

def test_the_agy_hook_takes_a_lease_injects_and_the_next_call_acks(live, agy):
    """send -> the hook's pull claims with a 600 s lease -> injected -> the NEXT hook call acks.
    Red when: the hook acks in the pulling call again (a crash before the host shows it loses the message), or the
    next call does not confirm."""
    with live.client() as client:
        assert agy("SessionStart") == {}  # registers the conversation; nothing to show
        msg = send(client, AGY, "run the checks")
        text = agy_text(agy("PreInvocation"))
        claimed = delivery(client, msg)
        assert agy("PreInvocation") == {}  # the host went on: what the last call injected is confirmed now
        acked = delivery(client, msg)
    assert msg in text and SENDER in text and "run the checks" in text
    assert (claimed["state"], claimed["claimed_by"], claimed["attempts"]) == ("delivered", CONV, 1)
    assert 590 < seconds_until(claimed["lease_until"]) <= 600
    assert acked["state"] == "acked" and acked["acked_at"]


def test_the_codex_hook_takes_a_lease_injects_and_the_stop_of_the_turn_acks(live, codex):
    with live.client() as client:
        assert codex("SessionStart", source="startup") == {}
        msg = send(client, CODEX, "run the checks")
        text = codex_text(codex("UserPromptSubmit", prompt="hi"))
        claimed = delivery(client, msg)
        assert codex("Stop") == {}
        acked = delivery(client, msg)
    assert msg in text and "run the checks" in text
    assert (claimed["state"], claimed["claimed_by"], claimed["attempts"]) == ("delivered", THREAD, 1)
    assert 1790 < seconds_until(claimed["lease_until"]) <= 1800
    assert acked["state"] == "acked"


@pytest.mark.parametrize("runtime", ["antigravity", "codex"])
def test_a_session_start_gives_back_what_was_not_confirmed_and_it_is_injected_again_after_the_backoff(
        live, agy, codex, runtime):
    """Decision c: a session that starts again (a crash, a resume) nacks the ids its last run injected and never saw
    confirmed. The Bridge holds each back for its backoff, then hands it out again: seconds, not the 600 s / 1800 s
    lease. Red when: SessionStart only forgets the ids (the delivery stays `delivered` until the lease ends), or the
    Bridge hands a nacked message straight back."""
    if runtime == "antigravity":
        peer, start, turn, text_of = AGY, lambda: agy("SessionStart"), lambda: agy("PreInvocation"), agy_text
    else:
        peer, text_of = CODEX, codex_text
        start, turn = lambda: codex("SessionStart", source="resume"), lambda: codex("UserPromptSubmit", prompt="hi")
    with live.client() as client:
        assert start() == {}
        msg = send(client, peer, "do not lose me")
        assert msg in text_of(turn())
        assert start() == {}  # the session starts again: nacked, and held back, so this very call shows nothing
        returned = delivery(client, msg)
        hold = seconds_until(returned["not_before"])
        assert turn() == {}  # still held back
        sleep_past(returned["not_before"])
        again = text_of(turn())
        second = delivery(client, msg)
        assert turn() == {}  # ... and this time the injection is confirmed
        final = delivery(client, msg)
    assert (returned["state"], returned["claimed_by"], returned["lease_until"]) == ("pending", None, None)
    assert returned["last_error"] == "the session started again before the injection was confirmed"
    assert BACKOFF - 1 < hold <= BACKOFF + 1  # 2 s, rounded up to a whole second; read a moment after the nack
    assert msg in again and "do not lose me" in again
    assert (second["state"], second["attempts"], second["not_before"]) == ("delivered", 2, None)
    assert final["state"] == "acked"


def test_a_stop_does_not_keep_the_turn_going_for_a_message_that_is_held_back(live, agy):
    """The Stop hook asks the Bridge what is deliverable. A message in its backoff is not: continuing the turn for it
    would start an invocation whose pull gets nothing."""
    with live.client() as client:
        agy("SessionStart")
        msg = send(client, AGY)
        agy("PreInvocation")
        agy("SessionStart")  # gives it back: held for the backoff
        assert delivery(client, msg)["not_before"] is not None
        held = agy("Stop")
        sleep_past(delivery(client, msg)["not_before"])
        due = agy("Stop")
        state = delivery(client, msg)["state"]
    assert held == {}
    assert due["decision"] == "continue" and state == "pending"  # the next invocation's pull will get it


# --------------------------------------------------------------------------- relay: a failed push comes back after the backoff

def test_a_push_the_relay_could_not_make_is_nacked_and_made_again_after_the_bridges_backoff(live, monkeypatch):
    """The Antigravity relay's Worker against the real Bridge; `agentapi` (the App) is the one thing replaced.
    First push fails -> nack with the reason -> pending, held back -> the Worker's own long-poll gets it when the hold
    ends -> pushed -> acked. Red when: the relay leaves a failed push `delivered` until the lease ends, or the Bridge
    hands the nacked message straight back (the relay's own pause is set to 0 here, so the wait is the Bridge's)."""
    relay = load_relay()
    monkeypatch.setattr(relay, "BRIDGE", live.base_url)
    monkeypatch.setattr(relay, "WAIT_SEC", 10)
    monkeypatch.setattr(relay, "FAILURE_PAUSE_SEC", 0)
    pushes = []

    def agentapi(cmd, capture_output, timeout):
        pushes.append((time.monotonic(), cmd))
        failed = len(pushes) == 1
        return subprocess.CompletedProcess(cmd, 1 if failed else 0, b"", b"conversation is busy" if failed else b"")

    monkeypatch.setattr(relay.subprocess, "run", agentapi)
    with live.client() as client:
        register(client, AGY, CONV, runtime="antigravity", meta={"surface": "app"})
        msg = send(client, AGY, "push me")
        worker = relay.Worker(AGY, CONV, ["agentapi-exe", "agentapi"])
        worker.start()
        try:
            assert wait_until(lambda: delivery(client, msg)["last_error"] is not None, timeout=10), "never nacked"
            nacked = delivery(client, msg)
            assert wait_until(lambda: delivery(client, msg)["state"] == "acked", timeout=15), "never delivered"
        finally:
            worker.stopped.set()
        final = delivery(client, msg)
    assert (nacked["state"], nacked["attempts"]) == ("pending", 1) and nacked["not_before"] is not None
    assert "agentapi exit 1" in nacked["last_error"] and "conversation is busy" in nacked["last_error"]
    assert len(pushes) == 2 and all(msg in cmd[-1] for _, cmd in pushes)
    assert pushes[1][0] - pushes[0][0] >= BACKOFF - 0.1  # the Bridge held it back; the relay did not pause
    assert (final["state"], final["attempts"], final["not_before"]) == ("acked", 2, None)


# --------------------------------------------------------------------------- gateway: its nack hands the message to the target

def test_a_gateway_nack_hands_the_message_to_the_target_itself_at_once_and_a_busy_target_keeps_it_by_renewing(live):
    """The calls the Claude Code mod makes (pinned in integrations/claude-mod/tests/bridge-contract.ts), in one run:
    a gateway claims the message for a target, cannot push it and nacks with `relay`; the target's own wait then gets
    it at once (no backoff: the path changed) with the long lease of a busy session, renews it, and acks.
    Red when: a gateway nack is held back like a receiver's nack, the gateway is offered the message again, or
    /renew does not move the lease."""
    with live.client() as client:
        register(client, CLAUDE, "sess-c", runtime="claude", meta={"integrity": HIGH})
        register(client, GATEWAY, "sess-g", runtime="claude", meta={"integrity": HIGH, "role": "gateway"})
        with ThreadPoolExecutor(max_workers=1) as pool:
            parked_call = pool.submit(wait, client, GATEWAY, "sess-g", 5, relay="only")
            assert wait_until(lambda: parked(live, GATEWAY)), "gateway never parked"
            msg = send(client, CLAUDE, "through the gateway")
            taken = parked_call.result(timeout=5)
        by_gateway = delivery(client, msg)
        nacked = client.post(f"/api/messages/{msg}/nack",
                             json={"peer": CLAUDE, "relay": GATEWAY, "reason": "isDelivered:false"})
        returned = delivery(client, msg)
        assert wait(client, GATEWAY, "sess-g", 0, relay="only") == {"status": "timeout", "messages": []}  # blocked
        own = wait(client, CLAUDE, "sess-c", 0, relay=1, lease_sec=3600)
        by_target = delivery(client, msg)
        short = client.post(f"/api/messages/{msg}/renew", json={"peer": CLAUDE, "lease_sec": 30})
        clamped = client.post(f"/api/messages/{msg}/renew", json={"peer": CLAUDE, "lease_sec": 99999})
        stranger = client.post(f"/api/messages/{msg}/renew", json={"peer": "nobody"})
        unknown = client.post("/api/messages/msg_nope/renew", json={"peer": CLAUDE})
        acked = client.post(f"/api/messages/{msg}/ack", json={"peer": CLAUDE})
        late = client.post(f"/api/messages/{msg}/renew", json={"peer": CLAUDE, "lease_sec": 3600})
    assert [(f["peer"], f["handle"], f["message"]["id"], f["message"]["attempts"]) for f in taken["relay"]] == [
        (CLAUDE, "sess-c", msg, 1)]
    assert by_gateway["claimed_by"] == f"gw:{GATEWAY}"
    assert nacked.status_code == 200
    assert (returned["state"], returned["not_before"], returned["last_error"]) == ("pending", None, "isDelivered:false")
    assert [(m["id"], m["attempts"]) for m in own["messages"]] == [(msg, 2)] and "relay" not in own
    assert own["messages"][0]["lease_until"] == by_target["lease_until"]
    assert by_target["claimed_by"] == "sess-c" and 3590 < seconds_until(by_target["lease_until"]) <= 3600
    assert short.status_code == 200 and short.json()["deliveries"][0]["lease_until"] == by_target["lease_until"]
    assert clamped.status_code == 200  # asked for 99999 s: clamped to 3600, so at most a second later than before
    assert moment(clamped.json()["deliveries"][0]["lease_until"]) - moment(by_target["lease_until"]) < timedelta(seconds=5)
    assert (stranger.status_code, unknown.status_code) == (400, 404)  # as /ack and /nack answer them
    assert acked.status_code == 200 and acked.json()["deliveries"][0]["state"] == "acked"
    assert late.status_code == 200 and late.json()["deliveries"][0]["lease_until"] is None  # acked: nothing to renew


def test_a_target_that_refuses_a_message_gets_it_again_after_the_backoff_not_before(live):
    """A receiver's own nack (the mod's refused prompt.submit) is held back; its parked long-poll answers when the
    hold ends, with the attempt counted. Red when: the nacked message comes straight back (a hot loop)."""
    with live.client(timeout=15) as client:
        register(client, CLAUDE, "sess-c", runtime="claude", meta={"integrity": HIGH})
        msg = send(client, CLAUDE)
        assert [m["id"] for m in wait(client, CLAUDE, "sess-c", 0, relay=1)["messages"]] == [msg]
        nacked = client.post(f"/api/messages/{msg}/nack", json={"peer": CLAUDE, "reason": "prompt.submit refused"})
        held = nacked.json()["deliveries"][0]
        at_once = wait(client, CLAUDE, "sess-c", 0, relay=1)
        pulled = client.get("/api/messages", params={"to": CLAUDE, "state": "pending", "mark_delivered": "true"}).json()
        started = time.monotonic()
        later = wait(client, CLAUDE, "sess-c", 10, relay=1)
        waited = time.monotonic() - started
    assert (held["state"], held["attempts"]) == ("pending", 1) and held["not_before"] is not None
    assert at_once == {"status": "timeout", "messages": []} and pulled["messages"] == []
    assert [(m["id"], m["attempts"]) for m in later["messages"]] == [(msg, 2)]
    assert 0.5 < waited < BACKOFF + 2  # not at once, and not the whole 10 s of the long-poll


# --------------------------------------------------------------------------- a taken name: 409, then takeover

def test_a_taken_name_answers_409_with_the_holder_and_a_takeover_moves_the_name_and_the_claims(live):
    """Two sessions, one name. Without `takeover` the second is refused with the holder in `detail` (JSON text). With
    it (the mod's resume) the name moves: the first session's unconfirmed claim returns to pending at once, the new
    handle receives it, the old handle's wait is told it was superseded.
    Red when: a second session silently replaces the first, or the claim stays with a handle nobody listens on."""
    with live.client() as client:
        register(client, CLAUDE, "sess-1", runtime="claude", meta={"integrity": HIGH})
        msg = send(client, CLAUDE)
        assert [m["id"] for m in wait(client, CLAUDE, "sess-1", 0, relay=1)["messages"]] == [msg]
        # A Claude session holds its name only while it has a waiter (a session that has gone has none): park one.
        holder_wait = threading.Thread(target=lambda: wait(live.client(timeout=30), CLAUDE, "sess-1", 20), daemon=True)
        holder_wait.start()
        assert wait_until(lambda: parked(live, CLAUDE))
        fields = {"peer": CLAUDE, "runtime": "claude", "handle": "sess-2", "workspace": "/workspace/app",
                  "status": "idle", "meta": {"integrity": HIGH}}
        refused = client.post("/api/peers/register", json=fields)
        held_by_first = delivery(client, msg)
        taken = client.post("/api/peers/register", json={**fields, "takeover": True})
        returned = delivery(client, msg)
        old = wait(client, CLAUDE, "sess-1", 0, relay=1)
        new = wait(client, CLAUDE, "sess-2", 0, relay=1)
        client.post(f"/api/messages/{msg}/ack", json={"peer": CLAUDE}).raise_for_status()
        final = delivery(client, msg)
        holder_wait.join(10)
    assert refused.status_code == 409 and refused.json()["error"] == "peer_name_taken"
    assert json.loads(refused.json()["detail"]) == {"holder_handle": "sess-1", "status": "idle"}
    assert (held_by_first["state"], held_by_first["claimed_by"]) == ("delivered", "sess-1")
    assert taken.status_code == 200 and taken.json()["handle"] == "sess-2"
    assert taken.json()["meta"] == {"integrity": HIGH}  # sent again with the new handle: nothing is inherited
    assert (returned["state"], returned["claimed_by"], returned["not_before"]) == ("pending", None, None)
    assert old == {"status": "superseded", "messages": []}
    assert [(m["id"], m["attempts"]) for m in new["messages"]] == [(msg, 2)]
    assert final["state"] == "acked"


def test_the_agy_hook_meeting_a_busy_holder_of_its_name_takes_a_derived_name_and_leaves_the_holders_mail(live, agy):
    """Another conversation is working under the workspace's name. The hook neither takes the name nor the mail: it
    registers under a suffixed name, says so once, and the holder's message stays with the holder."""
    with live.client() as client:
        register(client, AGY, "conv-holder", runtime="antigravity", status="busy")
        msg = send(client, AGY, "for the holder")
        first = agy("PreInvocation", conv="conv-second")
        again = agy("PreInvocation", conv="conv-second")
        peers = {p["peer"]: p for p in client.get("/api/peers").json()["peers"]}
        untouched = delivery(client, msg)
    derived = [name for name in peers if name.startswith(AGY + "-")]
    assert len(derived) == 1 and peers[derived[0]]["handle"] == "conv-second"
    assert peers[AGY]["handle"] == "conv-holder"
    assert derived[0] in agy_text(first) and msg not in agy_text(first)
    assert again == {}  # said once
    assert (untouched["state"], untouched["attempts"]) == ("pending", 0)


# --------------------------------------------------------------------------- dsh plugin

@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.skipif(not (DSH / "node_modules").is_dir(), reason="integrations/dsh has no node_modules (npm ci)")
def test_the_dsh_plugin_nacks_a_refused_follow_up_and_delivers_it_once_after_the_backoff(live):
    """The dsh plugin under node against the real Bridge; the dsh session's `followup` is the one thing replaced (it
    throws once). register -> long-poll -> follow-up throws -> nack -> held back -> handed out again -> lands -> ack.
    Red when: the plugin's calls do not fit the Bridge (register, wait, nack, ack), or the message lands twice."""
    proc = subprocess.Popen(["node", str(DSH_DRIVER), live.base_url, "1"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT))
    try:
        with live.client() as client:
            def dsh_peer():
                return next((p for p in client.get("/api/peers").json()["peers"] if p["runtime"] == "dsh"), None)

            assert wait_until(lambda: dsh_peer() is not None, timeout=15), "the plugin never registered"
            peer = dsh_peer()
            msg = send(client, peer["peer"], "for the dsh session")
            assert wait_until(lambda: delivery(client, msg)["last_error"] is not None, timeout=10), "never nacked"
            nacked = delivery(client, msg)
            assert wait_until(lambda: delivery(client, msg)["state"] == "acked", timeout=15), "never delivered"
            final = delivery(client, msg)
        out, err = proc.communicate(input=b"", timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    seen = json.loads(out.decode("utf-8").strip().splitlines()[-1])
    assert proc.returncode == 0, err
    assert (peer["peer"], peer["handle"]) == ("dsh-abcdef12", "session-abcdef12-3456-7890-abcd-ef1234567890")
    assert (nacked["state"], nacked["attempts"]) == ("pending", 1) and nacked["not_before"] is not None
    assert "the session refused the follow-up" in nacked["last_error"]
    assert (seen["thrown"], seen["landed"]) == ([msg], [msg])
    assert (final["state"], final["attempts"]) == ("acked", 2)
