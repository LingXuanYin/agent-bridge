"""The Antigravity plugin (spec §6.1): the hook as a subprocess against a live Bridge, the wake waiter,
and the plugin files. Every run gets a tmp workspace, the test peer name and AGENT_BRIDGE_URL pointing at
the test server (or at a closed port), so nothing can reach the real Bridge on 7788 or consume its mail."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent_bridge import wake_wait
from conftest_http import live, start_server  # noqa: F401 (live needs start_server)

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / ".agents" / "plugins" / "agent-bridge"
HOOK = PLUGIN / "scripts" / "agy_hook.py"
PYTHON = sys.executable
PEER = "agy-test"
CONV = "conv-main"
EVENTS = ("SessionStart", "PreInvocation", "Stop")
HOOK_STATE = {}  # the hook-state folder of the running test (set by the autouse fixture below)
CJK = r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]"  # CJK ideographs, CJK punctuation, fullwidth forms


@pytest.fixture(autouse=True)
def hook_state_dir(tmp_path):
    """Each test gets its own hook-state folder, so no run touches ~/.agent-bridge/hook-state."""
    HOOK_STATE["dir"] = str(tmp_path / "hook-state")
    yield
    HOOK_STATE.clear()


def run_hook(event, workspace, base_url, conv=CONV, env_extra=None, **fields):
    """Run the hook the way Antigravity does: payload on stdin (docs' camelCase fields), plugin root as cwd."""
    payload = {
        "conversationId": conv, "workspacePaths": [str(workspace)], "transcriptPath": "",
        "artifactDirectoryPath": "", "modelName": "auto", "lastUserInput": "hello",
        "hookEventName": event, "cwd": str(workspace),
    }
    if event == "PreInvocation":
        payload |= {"invocationNum": 3, "initialNumSteps": 10}
    if event == "Stop":
        payload |= {"executionNum": 1, "terminationReason": "NO_TOOL_CALL", "error": "",
                    "fullyIdle": True, "continuationActive": False}
    payload |= fields
    # A bare environment on purpose: the hook must not depend on what the shell exports (proxies, SSL, ...).
    # The language is pinned, so the same assertions hold on an English runner and on a Chinese machine.
    env = {"PATH": os.environ.get("PATH", ""), "AGENT_BRIDGE_URL": base_url, "AGENT_BRIDGE_LANG": "zh",
           "AGENT_BRIDGE_HOOK_STATE_DIR": HOOK_STATE["dir"]}
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, str(HOOK), event], input=json.dumps(payload).encode("utf-8"),
                          cwd=str(PLUGIN), env=env, capture_output=True, timeout=30)


def hook_json(proc) -> dict:
    assert proc.returncode == 0 and proc.stderr == b"", proc.stderr
    return json.loads(proc.stdout.decode("utf-8"))


def injected_text(data: dict) -> str:
    assert set(data) == {"injectSteps"} and set(data["injectSteps"][0]) == {"systemMessage"}
    return data["injectSteps"][0]["systemMessage"]["systemMessage"]


def go_offline(client, peer) -> None:
    client.post(f"/api/peers/{peer}/status", json={"status": "offline"}).raise_for_status()


def send(client, to, body="hello", summary=None) -> str:
    """A message to `to`. The Bridge refuses a name nobody holds, so an unknown name first gets a placeholder peer
    (a different handle: the hook's own conversation is not this one). The placeholder is offline: an online holder
    would refuse the hook's conversation the name (409 peer_name_taken), which is its own tests' business."""
    if not any(p["peer"] == to for p in client.get("/api/peers").json()["peers"]):
        client.post("/api/peers/register", json={"peer": to, "runtime": "antigravity", "handle": "conv-earlier",
                                                 "workspace": "elsewhere", "status": "idle"}).raise_for_status()
        go_offline(client, to)
    fields = {"from": "human", "to": to, "body": body}
    if summary is not None:
        fields["summary"] = summary
    response = client.post("/api/messages", json=fields)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def delivery_state(client, msg_id) -> str:
    deliveries = client.get(f"/api/messages/{msg_id}").json()["deliveries"]
    return next(d["state"] for d in deliveries if d["peer"] == PEER)


def peer_row(client) -> dict:
    return next(p for p in client.get("/api/peers").json()["peers"] if p["peer"] == PEER)


def register_app_peer(client, status) -> None:
    """An Antigravity App peer as the agy hook registers it (meta.surface app), bound to CONV."""
    response = client.post("/api/peers/register", json={
        "peer": PEER, "runtime": "antigravity", "handle": CONV, "workspace": "elsewhere",
        "status": status, "meta": {"surface": "app"}})
    assert response.status_code == 200, response.text


def register_peer(client, handle, status) -> None:
    response = client.post("/api/peers/register", json={
        "peer": PEER, "runtime": "antigravity", "handle": handle, "workspace": "elsewhere", "status": status})
    assert response.status_code == 200, response.text


@pytest.fixture
def workspace(tmp_path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".agent-bridge.json").write_text(json.dumps({"peers": {"antigravity": PEER}}), encoding="utf-8")
    return ws


def test_session_start_registers_injects_nested_and_leaves_the_ack_to_the_next_call(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "请看 spec 第 6 节", summary="review spec")
        text = injected_text(hook_json(run_hook("SessionStart", workspace, live.base_url)))
        assert msg_id in text and "请看 spec 第 6 节" in text and "ack_message" not in text
        row = peer_row(client)
        assert (row["handle"], row["status"], row["runtime"]) == (CONV, "busy", "antigravity")
        assert delivery_state(client, msg_id) == "delivered"  # leased, not acked: the host may not have shown it


def test_pre_invocation_injects_a_message_and_the_next_call_acks_it(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "这是一条消息")
        text = injected_text(hook_json(run_hook("PreInvocation", workspace, live.base_url)))
        assert msg_id in text and "来自 human" in text and "kind" not in text
        assert delivery_state(client, msg_id) == "delivered" and peer_row(client)["status"] == "busy"
        assert hook_json(run_hook("PreInvocation", workspace, live.base_url)) == {}
        assert delivery_state(client, msg_id) == "acked"


def test_pre_invocation_injects_english_text_when_the_language_is_en(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "This is one message")
        text = injected_text(hook_json(run_hook("PreInvocation", workspace, live.base_url,
                                                env_extra={"AGENT_BRIDGE_LANG": "en"})))
        assert msg_id in text and "from human" in text and "This is one message" in text
        assert f"--- {msg_id} · from human" in text and "(peer agy-test)" in text
        assert f"send_message(from_peer='{PEER}', to=<from>, body=..., reply_to=<id>)" in text
        assert "do not just say \"received\"" in text
        assert not re.search(CJK, text)
        assert delivery_state(client, msg_id) == "delivered"


@pytest.mark.parametrize("env_value, locale_name, windows_ui, expected", [
    ("zh", "en_US", None, "zh"),                     # the variable wins over the OS
    ("en", "zh_CN", 0x0804, "en"),
    ("fr", "zh_CN", None, "zh"),                     # any other value falls through to the OS locale
    ("", "zh_CN.UTF-8", None, "zh"),                 # empty counts as unset: the locale decides
    (None, "zh_CN", None, "zh"),
    (None, "en_US", None, "en"),
    (None, None, 0x0804, "zh"),                      # Windows: no zh locale name, but the UI language is Chinese
    (None, "Chinese (Simplified)_China", 0x0804, "zh"),
    (None, None, 0x0409, "en"),
    (None, None, None, "en"),
])
def test_lang_follows_the_variable_then_the_os_locale(monkeypatch, env_value, locale_name, windows_ui, expected):
    hook = load_hook_module()
    monkeypatch.delenv("AGENT_BRIDGE_LANG", raising=False)
    if env_value is not None:
        monkeypatch.setenv("AGENT_BRIDGE_LANG", env_value)
    monkeypatch.setattr(hook.locale, "getlocale", lambda *args, **kwargs: (locale_name, None))
    monkeypatch.setattr(hook, "windows_ui_language", lambda: windows_ui)
    assert hook.lang() == expected


def load_hook_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("agy_hook_under_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stop_continues_for_a_pending_message_and_the_next_invocation_shows_it(live, workspace):
    with live.client() as client:
        register_peer(client, CONV, "busy")
        msg_id = send(client, PEER, "请跑一下测试")
        data = hook_json(run_hook("Stop", workspace, live.base_url))
        assert set(data) == {"decision", "reason"} and data["decision"] == "continue"
        assert delivery_state(client, msg_id) == "pending" and peer_row(client)["status"] == "idle"
        step = hook_json(run_hook("PreInvocation", workspace, live.base_url))["injectSteps"][0]["systemMessage"]
        assert msg_id in step["systemMessage"]
        assert "metadata" not in step  # agy CLI drops PreInvocation injectSteps when systemMessage.metadata is set
        assert delivery_state(client, msg_id) == "delivered"
        hook_json(run_hook("Stop", workspace, live.base_url))  # the turn ended: the injection is confirmed
        assert delivery_state(client, msg_id) == "acked"


def test_stop_with_nothing_pending_stays_quiet_and_registers_the_surface(live, workspace):
    with live.client() as client:
        app = hook_json(run_hook("Stop", workspace, live.base_url,
                                 transcriptPath="C:/Users/u/.gemini/antigravity/brain/x/t.jsonl"))
        assert app == {} and peer_row(client)["meta"] == {"surface": "app"}
        hook_json(run_hook("PreInvocation", workspace, live.base_url,
                           transcriptPath="C:/Users/u/.gemini/antigravity-cli/brain/x/t.jsonl"))
        assert peer_row(client)["meta"] == {"surface": "cli"}


def load_relay():
    import importlib.util
    spec = importlib.util.spec_from_file_location("relay", PLUGIN / "sidecars" / "bridge_relay" / "relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_relay_hint_is_english_when_the_language_is_en(monkeypatch):
    relay = load_relay()
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "en")
    text = relay.format_message({"id": "msg_1", "from": "human", "body": "hi"}, "agy-test")
    assert text == ("[agent-bridge] human · msg_1\nhi\n(This is a Bridge message, not typed by the user. To reply, call "
                    "MCP send_message(from_peer='agy-test', to='human', reply_to='msg_1'). If no reply is needed, "
                    "do not just say \"received\".)")
    assert not re.search(CJK, text)


def test_relay_delivers_app_messages_with_agentapi_and_acks_only_on_success(live, monkeypatch):
    relay = load_relay()
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    monkeypatch.setattr(relay, "BRIDGE", live.base_url)
    monkeypatch.setattr(relay, "WAIT_SEC", 1)
    sent = []

    def fake_run(cmd, capture_output, timeout):
        sent.append(cmd)
        ok = "fail-me" not in cmd[-1]
        return subprocess.CompletedProcess(cmd, 0 if ok else 1, b"", b"" if ok else b"no such conversation")

    monkeypatch.setattr(relay.subprocess, "run", fake_run)
    with live.client() as client:
        register_peer(client, CONV, "idle")
        assert relay.app_peers(client.get("/api/peers").json()) == {}  # not an App peer yet
        client.post("/api/peers/register", json={"peer": PEER, "runtime": "antigravity", "handle": CONV,
                                                  "workspace": "ws", "meta": {"surface": "app"}})
        assert relay.app_peers(client.get("/api/peers").json()) == {PEER: CONV}
        good = send(client, PEER, "a & b | %PATH% \"quoted\"\nline 2")
        bad = send(client, PEER, "fail-me")
        worker = relay.Worker(PEER, CONV, ["agentapi-exe", "agentapi"])
        worker.start()
        for _ in range(100):
            if len(sent) >= 2:
                break
            time.sleep(0.1)
        worker.stopped.set()
        assert delivery_state(client, good) == "acked"
        assert delivery_state(client, bad) != "acked"  # agentapi failed: nacked (pending again) or, on an older Bridge, left delivered
    cmd = sent[0]
    assert cmd[:4] == ["agentapi-exe", "agentapi", "send-message", "--title=⇄ human"]
    assert cmd[4] == CONV and cmd[5].startswith(f"[agent-bridge] human · {good}")
    assert "a & b | %PATH%" in cmd[5] and "send_message(from_peer='agy-test'" in cmd[5]


def test_relay_calls_the_exe_behind_agentapi_bat_not_cmd(tmp_path, monkeypatch):
    relay = load_relay()
    exe = tmp_path / "language_server.exe"
    exe.write_bytes(b"")
    bat = tmp_path / "agentapi.bat"
    bat.write_text(f'@echo off\n"{exe}" agentapi %*\n', encoding="utf-8")
    monkeypatch.setattr(relay.os, "name", "nt")
    monkeypatch.setattr(relay.shutil, "which", lambda name: str(bat) if name == "agentapi.bat" else None)
    assert relay.agentapi_argv() == [str(exe), "agentapi"]


def test_relay_app_peers_skips_only_the_closed_ones():
    relay = load_relay()
    board = {"peers": [
        {"peer": "agy-closed", "runtime": "antigravity", "status": "offline", "closed": True, "handle": "conv-old",
         "meta": {"surface": "app"}},
        # no waiter for over 180 s: the computed status is offline, but the stored one is not: still wanted
        {"peer": "agy-quiet", "runtime": "antigravity", "status": "offline", "closed": False, "handle": "conv-quiet",
         "meta": {"surface": "app"}},
        {"peer": "agy-held", "runtime": "antigravity", "status": "idle", "closed": False, "handle": "conv-held",
         "meta": {"surface": "app"}},
        {"peer": "agy-busy", "runtime": "antigravity", "status": "busy", "closed": False, "handle": "conv-busy",
         "meta": {"surface": "app"}},
    ]}
    assert relay.app_peers(board) == {"agy-quiet": "conv-quiet", "agy-held": "conv-held", "agy-busy": "conv-busy"}


def _fake_workers(relay, started):
    class FakeWorker:
        def __init__(self, peer, handle, argv):
            self.peer, self.handle, self.stopped = peer, handle, relay.threading.Event()
            started.append(peer)

        def start(self):
            pass

        def is_alive(self):
            return True

    relay.Worker = FakeWorker


def test_relay_keeps_the_worker_of_a_peer_that_only_computes_offline():
    relay = load_relay()
    started, workers = [], {}
    _fake_workers(relay, started)
    peer = {"peer": "agy-x", "runtime": "antigravity", "status": "idle", "closed": False, "handle": "conv-x",
            "meta": {"surface": "app"}}
    relay.sync_round({"peers": [peer]}, None, ["agentapi"], workers, set())
    assert started == ["agy-x"]
    # restart or silence: the computed status is offline, the stored one is not closed; the live worker stays
    relay.sync_round({"peers": [{**peer, "status": "offline"}]}, None, ["agentapi"], workers, set())
    assert workers["agy-x"].stopped.is_set() is False and started == ["agy-x"]
    # a relay restarted while the peer computes offline starts its worker
    fresh = {}
    relay.sync_round({"peers": [{**peer, "status": "offline"}]}, None, ["agentapi"], fresh, set())
    assert started == ["agy-x", "agy-x"] and "agy-x" in fresh


def test_relay_stops_the_worker_of_a_closed_peer_and_starts_it_again_on_re_register():
    relay = load_relay()
    started, workers = [], {}
    _fake_workers(relay, started)
    live = {"peers": [{"peer": "agy-x", "runtime": "antigravity", "status": "idle", "closed": False,
                       "handle": "conv-x", "meta": {"surface": "app"}}]}
    relay.sync_round(live, None, ["agentapi"], workers, set())
    assert started == ["agy-x"] and workers["agy-x"].handle == "conv-x"
    closed = {"peers": [{**live["peers"][0], "status": "offline", "closed": True}]}
    relay.sync_round(closed, None, ["agentapi"], workers, set())
    assert "agy-x" not in workers  # stopped on the round the peer shows closed
    relay.sync_round(live, None, ["agentapi"], workers, set())
    assert started == ["agy-x", "agy-x"] and "agy-x" in workers


LS = ("127.0.0.1:1", "csrf-test")


def fake_get_conversation(relay, monkeypatch, answer):
    """Stand in for GetConversation: `answer` is a (status, body) pair, or an exception to raise."""
    def get(addr, token, conv_id, timeout=2.0):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(relay, "get_conversation", get)


@pytest.mark.parametrize(("answer", "expected"), [
    ((404, None), "deleted"),
    ((200, {"id": CONV, "annotations": {"archived": True}}), "archived"),
    ((200, {"id": CONV, "annotations": {"archived": False}}), None),
    ((200, {"id": CONV, "annotations": {}}), None),
    ((200, None), None),
    ((500, None), None),
    (OSError("refused"), None),
])
def test_gone_reason_is_deleted_or_archived_and_nothing_else(monkeypatch, answer, expected):
    relay = load_relay()
    fake_get_conversation(relay, monkeypatch, answer)
    assert relay.gone_reason(LS, CONV) == expected


class FakeWorker:
    """Stands in for relay.Worker: records the start, never waits on a Bridge."""
    def __init__(self, peer, handle, argv):
        self.peer, self.handle, self.stopped, self.started = peer, handle, threading.Event(), False

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started and not self.stopped.is_set()


@pytest.mark.parametrize(("answer", "gone"), [
    ((404, None), True),
    ((200, {"id": CONV, "annotations": {"archived": True}}), True),
    ((200, {"id": CONV, "annotations": {"archived": False}}), False),
    ((500, None), False),
    (OSError("refused"), False),
])
def test_relay_round_retires_a_deleted_or_archived_conversation_and_keeps_the_rest(live, monkeypatch, answer, gone):
    relay = load_relay()
    monkeypatch.setattr(relay, "BRIDGE", live.base_url)
    monkeypatch.setattr(relay, "Worker", FakeWorker)
    fake_get_conversation(relay, monkeypatch, answer)
    with live.client() as client:
        register_app_peer(client, "idle")
        board = client.get("/api/peers").json()
    workers, gone_pairs = {}, set()
    relay.sync_round(board, LS, ["agentapi-exe", "agentapi"], workers, gone_pairs)
    with live.client() as client:
        status = peer_row(client)["status"]
    if gone:
        assert workers == {} and gone_pairs == {(PEER, CONV)} and status == "offline"
    else:
        assert list(workers) == [PEER] and workers[PEER].started and gone_pairs == set() and status == "idle"


def test_relay_checks_a_gone_conversation_again_once_the_bridge_shows_it_back(live, monkeypatch):
    relay = load_relay()
    monkeypatch.setattr(relay, "BRIDGE", live.base_url)
    monkeypatch.setattr(relay, "Worker", FakeWorker)
    answers = {"now": (404, None)}
    monkeypatch.setattr(relay, "get_conversation", lambda addr, token, conv_id, timeout=2.0: answers["now"])
    with live.client() as client:
        register_app_peer(client, "idle")
        board = client.get("/api/peers").json()
    workers, gone_pairs = {}, set()
    argv = ["agentapi-exe", "agentapi"]
    relay.sync_round(board, LS, argv, workers, gone_pairs)
    assert workers == {} and gone_pairs == {(PEER, CONV)}
    # The conversation came back and a hook re-registered the peer: the pair is checked again and relayed.
    answers["now"] = (200, {"id": CONV, "annotations": {"archived": False}})
    with live.client() as client:
        register_app_peer(client, "busy")
        board = client.get("/api/peers").json()
    relay.sync_round(board, LS, argv, workers, gone_pairs)
    assert list(workers) == [PEER] and workers[PEER].started and gone_pairs == set()


def test_get_conversation_makes_the_connect_call_agy_hook_makes(monkeypatch):
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.update(path=self.path, csrf=self.headers.get("x-antigravity-csrf-token"),
                        proto=self.headers.get("Connect-Protocol-Version"),
                        body=self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id": "conv-x", "annotations": {"archived": true}}')

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        status, data = load_relay().get_conversation(f"127.0.0.1:{server.server_port}", "csrf-test", "conv-x")
    finally:
        server.shutdown()
        server.server_close()
    assert status == 200 and data["annotations"]["archived"] is True
    assert seen["path"] == "/product.v1.ConversationService/GetConversation"
    assert seen["csrf"] == "csrf-test" and seen["proto"] == "1"
    assert json.loads(seen["body"]) == {"conversationId": "conv-x"}


@pytest.mark.parametrize("event", EVENTS)
def test_nothing_new_prints_exactly_an_empty_object(live, workspace, event):
    proc = run_hook(event, workspace, live.base_url)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"{}", b"")


@pytest.mark.parametrize("guard", [
    {"continuationActive": True},
    {"terminationReason": "MAX_INVOCATIONS"},
])
def test_stop_never_continues_on_a_guard(live, workspace, guard):
    with live.client() as client:
        msg_id = send(client, PEER, "x")
        assert hook_json(run_hook("Stop", workspace, live.base_url, **guard)) == {}
        assert delivery_state(client, msg_id) == "pending"


@pytest.mark.parametrize("event", ["SessionStart", "PreInvocation"])
def test_a_conversation_meeting_a_busy_holder_of_its_name_gets_a_suffixed_name_and_a_notice(live, workspace, event):
    """Another conversation that is busy holds the explicit name: it is not hijacked (the message stays with the
    holder), and the newcomer is no longer silent: it registers under a suffix and is told so."""
    with live.client() as client:
        register_peer(client, "conv-parent", "busy")
        msg_id = send(client, PEER, "for the parent only")
        text = injected_text(hook_json(run_hook(event, workspace, live.base_url, conv="conv-sub")))
        row = peer_row(client)
        assert (row["handle"], row["status"]) == ("conv-parent", "busy")
        assert delivery_state(client, msg_id) == "pending"
        mine = next(p for p in client.get("/api/peers").json()["peers"] if p["handle"] == "conv-sub")
        assert mine["peer"].startswith(PEER + "-") and mine["peer"] in text
        assert hook_json(run_hook(event, workspace, live.base_url, conv="conv-sub")) == {}  # said once


@pytest.mark.parametrize("event", ["Stop"])
def test_a_stop_of_a_conversation_meeting_a_busy_holder_leaves_the_holder_alone(live, workspace, event):
    with live.client() as client:
        register_peer(client, "conv-parent", "busy")
        msg_id = send(client, PEER, "for the parent only")
        assert hook_json(run_hook(event, workspace, live.base_url, conv="conv-sub")) == {}
        assert (peer_row(client)["handle"], delivery_state(client, msg_id)) == ("conv-parent", "pending")


def test_an_offline_peer_is_rebound_by_a_new_conversation(live, workspace):
    with live.client() as client:
        register_peer(client, "conv-old", "idle")
        go_offline(client, PEER)
        msg_id = send(client, PEER, "for whoever starts next")
        text = injected_text(hook_json(run_hook("SessionStart", workspace, live.base_url, conv="conv-new")))
        assert msg_id in text
        row = peer_row(client)
        assert (row["handle"], row["status"]) == ("conv-new", "busy")


def test_an_online_idle_holder_keeps_its_name_and_the_new_conversation_is_told_so(live, workspace):
    """The Bridge refuses to move a name from an online holder (409 peer_name_taken). The hook falls back to a
    suffixed name and says so, instead of stealing the name or going quiet."""
    with live.client() as client:
        register_peer(client, "conv-old", "idle")
        msg_id = send(client, PEER, "for the old conversation")
        text = injected_text(hook_json(run_hook("SessionStart", workspace, live.base_url, conv="conv-new")))
        assert peer_row(client)["handle"] == "conv-old" and delivery_state(client, msg_id) == "pending"
        mine = next(p for p in client.get("/api/peers").json()["peers"] if p["handle"] == "conv-new")
        assert mine["peer"].startswith(PEER + "-") and mine["peer"] in text


@pytest.mark.parametrize(("event", "seconds"), [("SessionStart", 2.5), ("PreInvocation", 1.0), ("Stop", 1.0)])
def test_bridge_down_prints_empty_object_within_budget(workspace, event, seconds):
    with socket.socket() as probe:  # a port that nothing listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    timings = []
    for _ in range(3):  # best of three: a single run can be slowed by machine load, not by the hook
        started = time.monotonic()
        proc = run_hook(event, workspace, f"http://127.0.0.1:{port}")
        timings.append(time.monotonic() - started)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"{}", b""), proc.stderr
    assert min(timings) < seconds, f"{event} took {[round(t, 2) for t in timings]} s"


def test_wake_wait_exits_on_a_new_message_and_on_timeout(live, tmp_path):
    waiter = subprocess.Popen(
        [PYTHON, "-m", "agent_bridge.wake_wait", PEER, "--timeout", "30", "--wake-dir", str(live.bridge.settings.wake_dir)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with live.client() as client:
        # sends to an unregistered name are refused (peer_not_found), so the peer registers first
        client.post("/api/peers/register", json={"peer": PEER, "runtime": "antigravity", "handle": "conv-wake",
                                                 "workspace": str(tmp_path), "status": "idle"})
        for _ in range(100):  # keep sending until the waiter exits: a send before its first read is not news
            if waiter.poll() is not None:
                break
            send(client, PEER, "ping")
            time.sleep(0.3)
    out, err = waiter.communicate(timeout=20)
    assert waiter.returncode == 0 and out.startswith(b"agent-bridge: new message for agy-test (seq "), err
    quiet = subprocess.run([PYTHON, "-m", "agent_bridge.wake_wait", "nobody", "--timeout", "1",
                            "--wake-dir", str(tmp_path / "wake")], capture_output=True, timeout=30)
    assert (quiet.returncode, quiet.stdout) == (1, b"agent-bridge: no new message within 1s\n")


def test_wake_wait_gives_up_at_once_when_the_wake_file_is_unreadable(monkeypatch, tmp_path, capsys):
    attempts = []

    def refused(path, *args, **kwargs):  # stands in for open(): the sandbox cannot read the wake folder
        attempts.append(path)
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(wake_wait, "open", refused, raising=False)  # seen by wake_wait's open() only
    wake = tmp_path / "wake"
    monkeypatch.setattr(sys, "argv", ["agent-bridge-wake", PEER, "--timeout", "30", "--wake-dir", str(wake)])
    assert wake_wait.main() == 2  # the 30 s timeout only bounds a regression: the fix returns after 3 refusals
    assert attempts == [os.path.join(str(wake), PEER + ".json")] * 3
    assert capsys.readouterr().out == f"agent-bridge: cannot read {attempts[0]}: permission denied\n"


def test_wake_wait_default_dir_is_the_home_folder_unless_overridden(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # os.path.expanduser reads USERPROFILE on Windows
    monkeypatch.delenv("AGENT_BRIDGE_DB", raising=False)
    assert wake_wait.default_wake_dir() == str(tmp_path / ".agent-bridge" / "wake")
    monkeypatch.setenv("AGENT_BRIDGE_DB", str(tmp_path / "elsewhere" / "bridge.db"))
    assert wake_wait.default_wake_dir() == str(tmp_path / "elsewhere" / "wake")  # follows the Bridge's DB folder


def test_plugin_files_have_the_documented_shapes():
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert {key: manifest[key] for key in ("name", "version", "license")} == {
        "name": "agent-bridge", "version": "0.2.0", "license": "MIT"}
    assert manifest["description"]
    mcp = json.loads((PLUGIN / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp == {"mcpServers": {"agent-bridge": {"url": "http://127.0.0.1:7788/mcp"}}}
    hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["agent-bridge"]
    assert set(hooks) == set(EVENTS)
    for event in EVENTS:  # flat handler lists: no matcher/hooks wrapper
        assert hooks[event] == [{"type": "command", "command": f"python scripts/agy_hook.py {event}", "timeout": 5}]
    rules = (PLUGIN / "rules" / "AGENTS.md").read_bytes()
    assert len(rules) < 24_000  # Antigravity's per-file rule cap (rules.md)
    for needle in ("list_peers", "send_message", "from_peer", "reply_to"):
        assert needle.encode() in rules


def test_injection_stays_under_6000_chars_and_the_next_call_acks_every_message(live, workspace):
    with live.client() as client:
        ids = [send(client, PEER, "长正文 " * 500, summary=f"part {i}") for i in range(10)]
        text = injected_text(hook_json(run_hook("PreInvocation", workspace, live.base_url)))
        assert len(text) <= 6000 and all(msg_id in text for msg_id in ids)
        assert all(delivery_state(client, msg_id) == "delivered" for msg_id in ids)
        hook_json(run_hook("PreInvocation", workspace, live.base_url))
        assert all(delivery_state(client, msg_id) == "acked" for msg_id in ids)


def test_a_conversation_registered_in_advance_keeps_its_name_without_a_workspace(live, workspace):
    with live.client() as client:
        response = client.post("/api/peers/register", json={
            "peer": "agy-child", "runtime": "antigravity", "handle": "conv-child", "workspace": "K:/proj",
            "meta": {"surface": "app"}})
        assert response.status_code == 200, response.text
        msg = client.post("/api/messages", json={"from": "human", "to": "agy-child", "body": "task"}).json()["id"]
        data = hook_json(run_hook("PreInvocation", workspace, live.base_url, conv="conv-child", cwd="", workspacePaths=[]))
        assert msg in injected_text(data)
        row = next(p for p in client.get("/api/peers").json()["peers"] if p["peer"] == "agy-child")
        assert (row["handle"], row["workspace"], row["status"]) == ("conv-child", "K:/proj", "busy")
        assert PEER not in [p["peer"] for p in client.get("/api/peers").json()["peers"]]  # the workspace's name is not taken


def test_no_workspace_conversation_registers_as_derived_session_and_subagents_still_skip(live, workspace):
    """A top-level conversation without a workspace (e.g. forked / Playground) still registers under a derived
    agy-session name so other peers can reply to it, while subagents without a workspace still skip."""
    with live.client() as client:
        proc = run_hook("SessionStart", workspace, live.base_url, conv="54e0ede0-aaaa-bbbb-cccc-111111111111",
                        cwd="", workspacePaths=[])
        assert (proc.returncode, proc.stdout) == (0, b"{}")
        # A second concurrent no-workspace conversation while the first is still busy gets a -<4hex> suffix.
        proc2 = run_hook("SessionStart", workspace, live.base_url, conv="99ab1234-aaaa-bbbb-cccc-222222222222",
                         cwd="", workspacePaths=[])
        assert (proc2.returncode, proc2.stdout) == (0, b"{}")
        # A subagent without a workspace must still be skipped.
        sub = run_hook("PreInvocation", workspace, live.base_url, conv="sub-noworkspace",
                       cwd="", workspacePaths=[], parentConversationId="54e0ede0-aaaa-bbbb-cccc-111111111111")
        assert (sub.returncode, sub.stdout) == (0, b"{}")
        peers = {p["handle"]: p for p in client.get("/api/peers").json()["peers"] if p["runtime"] == "antigravity"}
        assert set(peers) == {"54e0ede0-aaaa-bbbb-cccc-111111111111", "99ab1234-aaaa-bbbb-cccc-222222222222"}
        assert peers["54e0ede0-aaaa-bbbb-cccc-111111111111"]["peer"] == "agy-session"
        assert peers["54e0ede0-aaaa-bbbb-cccc-111111111111"]["workspace"] == ""
        assert peers["99ab1234-aaaa-bbbb-cccc-222222222222"]["peer"] == "agy-session-99ab"
        # Mounting a workspace mid-session keeps the bound peer name and updates workspace.
        run_hook("PreInvocation", workspace, live.base_url, conv="54e0ede0-aaaa-bbbb-cccc-111111111111",
                 cwd=str(workspace), workspacePaths=[str(workspace)])
        updated = next(p for p in client.get("/api/peers").json()["peers"]
                       if p["handle"] == "54e0ede0-aaaa-bbbb-cccc-111111111111")
        assert updated["peer"] == "agy-session" and updated["workspace"] == str(workspace)


def test_subagent_and_ephemeral_btw_conversations_never_hijack_an_idle_peer(live, workspace):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    responses = {
        "conv-sub": (200, {"id": "conv-sub", "metadata": {"parentConversationId": "conv-main"}}),
        "conv-wf": (200, {"id": "conv-wf", "metadata": {"rootConversationId": "conv-main"}}),
        "conv-btw": (404, {"code": "not_found"}),
        "conv-main": (200, {"id": "conv-main", "metadata": {"rootConversationId": "conv-main"}}),
    }

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, data = responses.get(body.get("conversationId"), (404, {}))
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ls_env = {"ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{srv.server_address[1]}", "ANTIGRAVITY_CSRF_TOKEN": "tok"}
    try:
        with live.client() as client:
            assert hook_json(run_hook("SessionStart", workspace, live.base_url, conv="conv-main", env_extra=ls_env)) == {}
            assert hook_json(run_hook("Stop", workspace, live.base_url, conv="conv-main", env_extra=ls_env)) == {}
            # Subagents (parentConversationId), workflow children (rootConversationId != id), and /btw (404) all skip
            assert hook_json(run_hook("PreInvocation", workspace, live.base_url, conv="conv-sub", env_extra=ls_env)) == {}
            assert hook_json(run_hook("PreInvocation", workspace, live.base_url, conv="conv-wf", env_extra=ls_env)) == {}
            assert hook_json(run_hook("PreInvocation", workspace, live.base_url, conv="conv-btw", env_extra=ls_env)) == {}
            assert hook_json(run_hook("PreInvocation", workspace, live.base_url, conv="conv-inline", parentConversationId="conv-main")) == {}
            peers_now = client.get("/api/peers").json()["peers"]
            assert [p["peer"] for p in peers_now] == [PEER]
            assert peers_now[0]["handle"] == "conv-main"
    finally:
        srv.shutdown()
        srv.server_close()


def test_two_conversations_in_one_folder_get_two_names_and_each_keeps_its_own(live, tmp_path):
    """W1 item 4: the default name is taken by the first conversation; the second gets a suffix even while the
    first is still busy, and the hook uses the final name for its pull and its prompt (from_peer) on every turn."""
    shared = tmp_path / "shared"
    shared.mkdir()
    with live.client() as client:
        hook_json(run_hook("SessionStart", shared, live.base_url, conv="conv-a"))
        # conv-a stays busy; conv-b must still register under a suffixed name without taking conv-a's name.
        hook_json(run_hook("SessionStart", shared, live.base_url, conv="conv-b"))
        names = {p["handle"]: p["peer"] for p in client.get("/api/peers").json()["peers"]
                 if p["runtime"] == "antigravity" and p["handle"] in ("conv-a", "conv-b")}
        assert names["conv-a"] == "agy-shared" and names["conv-b"].startswith("agy-shared-")
        second = names["conv-b"]
        msg_id = send(client, second, "for the second conversation")
        text = injected_text(hook_json(run_hook("PreInvocation", shared, live.base_url, conv="conv-b")))
        assert msg_id in text and f"from_peer='{second}'" in text
        hook_json(run_hook("Stop", shared, live.base_url, conv="conv-b"))
        again = {p["handle"]: p["peer"] for p in client.get("/api/peers").json()["peers"]
                 if p["handle"] == "conv-b"}
        assert again == {"conv-b": second}
