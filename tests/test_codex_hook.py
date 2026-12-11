"""The Codex integration (integrations/codex): the lifecycle hook as a subprocess against a live Bridge,
the peer naming rule, and the installer. The installer only ever runs against tmp dirs, never ~/.codex.
Every hook run gets a bare environment and a tmp workspace, so nothing can reach the real Bridge on 7788."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest_http import live, start_server  # noqa: F401 (live needs start_server)

CJK = r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]"  # CJK ideographs, CJK punctuation, fullwidth forms
ROOT = Path(__file__).resolve().parents[1]
CODEX = ROOT / "integrations" / "codex"
HOOK = CODEX / "hooks" / "codex_hook.py"
INSTALL = CODEX / "install.py"
PYTHON = sys.executable
PEER = "codex-test"
SESSION = "thread-main"
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
HOOK_STATE = {}  # the hook-state folder of the running test (set by the autouse fixture below)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = load_module("codex_hook_under_test", HOOK)
install = load_module("codex_install_under_test", INSTALL)


@pytest.fixture(autouse=True)
def hook_state_dir(tmp_path):
    """Each test gets its own hook-state folder, so no run touches ~/.agent-bridge/hook-state."""
    HOOK_STATE["dir"] = str(tmp_path / "hook-state")
    yield
    HOOK_STATE.clear()


def run_hook(event, workspace, base_url, session=SESSION, env_extra=None, **fields):
    """Run the hook the way Codex does: the event's JSON on stdin, the hook's event name as argv[1]."""
    payload = {"session_id": session, "cwd": str(workspace), "transcript_path": "",
               "hook_event_name": event, "model": "gpt-test", "permission_mode": "default"}
    if event == "SessionStart":
        payload |= {"source": "startup"}
    if event == "UserPromptSubmit":
        payload |= {"turn_id": "turn-1", "prompt": "hello"}
    if event == "Stop":
        payload |= {"turn_id": "turn-1", "stop_hook_active": False, "last_assistant_message": ""}
    payload |= fields
    # A bare environment on purpose: the hook must not depend on what the shell exports (proxies, SSL, ...).
    env = {"PATH": os.environ.get("PATH", ""), "AGENT_BRIDGE_LANG": "zh",  # pinned: the assertions are Chinese
           "AGENT_BRIDGE_HOOK_STATE_DIR": HOOK_STATE["dir"]}
    if base_url is not None:
        env["AGENT_BRIDGE_URL"] = base_url
    env |= env_extra or {}
    return subprocess.run([PYTHON, str(HOOK), event], input=json.dumps(payload).encode("utf-8"),
                          cwd=str(workspace), env=env, capture_output=True, timeout=30)


def hook_json(proc) -> dict:
    assert proc.returncode == 0 and proc.stderr == b"", proc.stderr
    return json.loads(proc.stdout.decode("utf-8"))


def injected(data: dict, event: str) -> str:
    assert set(data) == {"hookSpecificOutput"}, data
    assert data["hookSpecificOutput"]["hookEventName"] == event
    assert set(data["hookSpecificOutput"]) == {"hookEventName", "additionalContext"}
    return data["hookSpecificOutput"]["additionalContext"]


def go_offline(client, peer) -> None:
    client.post(f"/api/peers/{peer}/status", json={"status": "offline"}).raise_for_status()


def send(client, to, body="hello", summary=None) -> str:
    """A message to `to`. The Bridge refuses a name nobody holds, so an unknown name first gets a placeholder peer
    (a different handle: the hook's own session is not this one). The placeholder is offline: an online holder would
    refuse the hook's session the name (409 peer_name_taken), which is its own tests' business."""
    if not any(p["peer"] == to for p in client.get("/api/peers").json()["peers"]):
        register_peer(client, "thread-earlier", "idle", peer=to)
        go_offline(client, to)
    fields = {"from": "human", "to": to, "body": body}
    if summary is not None:
        fields["summary"] = summary
    response = client.post("/api/messages", json=fields)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def delivery_state(client, msg_id, peer=PEER) -> str:
    deliveries = client.get(f"/api/messages/{msg_id}").json()["deliveries"]
    return next(d["state"] for d in deliveries if d["peer"] == peer)


def peer_row(client, peer=PEER) -> dict:
    return next(p for p in client.get("/api/peers").json()["peers"] if p["peer"] == peer)


def register_peer(client, handle, status, peer=PEER) -> None:
    response = client.post("/api/peers/register", json={
        "peer": peer, "runtime": "codex", "handle": handle, "workspace": "elsewhere", "status": status})
    assert response.status_code == 200, response.text


@pytest.fixture
def workspace(tmp_path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".agent-bridge.json").write_text(json.dumps({"peers": {"codex": PEER}}), encoding="utf-8")
    return ws


def test_session_start_registers_the_session_and_injects_on_a_lease(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "请看 spec 第 6 节", summary="review spec")
        text = injected(hook_json(run_hook("SessionStart", workspace, live.base_url)), "SessionStart")
        assert msg_id in text and "请看 spec 第 6 节" in text and "ack_message" not in text
        row = peer_row(client)
        assert (row["handle"], row["status"], row["runtime"]) == (SESSION, "busy", "codex")
        assert delivery_state(client, msg_id) == "delivered"  # leased, not acked: the host may not have shown it


def test_user_prompt_submit_injects_a_reply_and_the_next_call_acks_it(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "这是一条消息")
        text = injected(hook_json(run_hook("UserPromptSubmit", workspace, live.base_url)), "UserPromptSubmit")
        assert msg_id in text and "来自 human" in text and "kind" not in text
        row = peer_row(client)
        assert (row["handle"], row["status"], row["runtime"]) == (SESSION, "busy", "codex")
        assert delivery_state(client, msg_id) == "delivered"
        assert hook_json(run_hook("UserPromptSubmit", workspace, live.base_url)) == {}
        assert delivery_state(client, msg_id) == "acked"


def test_user_prompt_submit_injects_english_text_when_the_language_is_en(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "This is one message")
        text = injected(hook_json(run_hook("UserPromptSubmit", workspace, live.base_url,
                                           env_extra={"AGENT_BRIDGE_LANG": "en"})), "UserPromptSubmit")
        assert msg_id in text and "from human" in text and "This is one message" in text
        assert f"--- {msg_id} · from human" in text and "(peer codex-test)" in text
        assert (f"send_message(from_peer='{PEER}', to='human', body=..., reply_to='{msg_id}'). If no reply is needed, "
                "do not just say \"received\".") in text
        assert not re.search(CJK, text)
        assert delivery_state(client, msg_id) == "delivered"


def test_stop_blocks_for_a_pending_request_and_the_next_call_acks_it(live, workspace):
    with live.client() as client:
        register_peer(client, SESSION, "busy")
        msg_id = send(client, PEER, "请跑一下测试")
        data = hook_json(run_hook("Stop", workspace, live.base_url))
        assert set(data) == {"decision", "reason"} and data["decision"] == "block"
        assert msg_id in data["reason"] and "请跑一下测试" in data["reason"]
        assert delivery_state(client, msg_id) == "delivered"
        row = peer_row(client)
        assert (row["handle"], row["status"]) == (SESSION, "busy")  # the turn goes on
        assert hook_json(run_hook("Stop", workspace, live.base_url, stop_hook_active=True)) == {}  # the follow-up Stop
        assert delivery_state(client, msg_id) == "acked"


def test_stop_with_stop_hook_active_never_blocks_twice(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "still waiting")
        data = hook_json(run_hook("Stop", workspace, live.base_url, stop_hook_active=True))
        assert data == {}
        assert delivery_state(client, msg_id) == "pending"


@pytest.mark.parametrize("event", EVENTS)
def test_nothing_pending_prints_exactly_an_empty_object(live, workspace, event):
    proc = run_hook(event, workspace, live.base_url)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"{}", b"")


@pytest.mark.parametrize("event", EVENTS)
def test_busy_peer_bound_to_another_session_is_left_alone(live, workspace, event):
    """The holder keeps its name and its message. The newcomer (Stop: nothing to say yet) is no longer mute: it
    registers under a suffix and the next injection names it."""
    with live.client() as client:
        register_peer(client, "thread-parent", "busy")
        msg_id = send(client, PEER, "for the parent only")
        data = hook_json(run_hook(event, workspace, live.base_url))
        row = peer_row(client)
        assert (row["handle"], row["status"]) == ("thread-parent", "busy")
        assert delivery_state(client, msg_id) == "pending"
        (suffixed,) = peers_with_handle(client, SESSION)
        assert suffixed.startswith(PEER + "-")
        if event == "Stop":
            assert data == {}
        else:
            assert suffixed in injected(data, event)


@pytest.mark.parametrize(("event", "seconds"), [("SessionStart", 2.5), ("UserPromptSubmit", 1.0), ("Stop", 1.0)])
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


def test_peer_name_and_bridge_url_come_from_the_config_file(live, tmp_path):
    ws = tmp_path / "proj-x"  # no config for the peer name: a flat peer in the shared file wins
    ws.mkdir()
    (ws / ".agent-bridge.json").write_text(json.dumps({"bridge_url": live.base_url, "peer": "codex-flat"}),
                                           encoding="utf-8")
    with live.client() as client:
        msg_id = send(client, "codex-flat", "via the file")
        text = injected(hook_json(run_hook("SessionStart", ws, None)), "SessionStart")  # no AGENT_BRIDGE_URL
        assert msg_id in text and delivery_state(client, msg_id, "codex-flat") == "delivered"
        assert peer_row(client, "codex-flat")["runtime"] == "codex"


def test_env_peer_name_beats_the_config_file(live, workspace):
    with live.client() as client:
        msg_id = send(client, "codex-env", "from the environment")
        proc = run_hook("SessionStart", workspace, live.base_url, env_extra={"AGENT_BRIDGE_PEER": "codex-env"})
        assert msg_id in injected(hook_json(proc), "SessionStart")
        assert peer_row(client, "codex-env")["handle"] == SESSION


def test_resolve_peer_order_and_sanitising():
    resolve = hook.resolve_peer
    assert resolve("/w/proj", {"AGENT_BRIDGE_PEER": " env-peer "}, [{"peers": {"codex": "cfg"}}]) == "env-peer"
    local_first = [{"peers": {"codex": "local-peer"}}, {"peers": {"codex": "shared-peer"}}]
    assert resolve("/w/proj", {}, local_first) == "local-peer"
    assert resolve("/w/proj", {}, [{"peer": "flat", "peers": {"codex": "nested"}}]) == "nested"
    assert resolve("/w/proj", {}, [{"peer": "flat"}]) == "flat"
    assert resolve("/w/proj", {}, [{"peers": {"antigravity": "agy-lead", "claude": "c"}}]) == "codex-proj"
    assert resolve("/work/my-project", {}, []) == "codex-my-project"
    assert resolve("/work/my*proj.", {}, []) == "codex-my-proj"
    assert resolve("/", {}, []) == "codex-workspace"


def test_installer_creates_the_hooks_file_with_three_entries(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(install, "SKILL_SRC", tmp_path / "no-skill-here")  # never the real skill folder
    home = tmp_path / "codex-home"
    assert install.main(["--codex-home", str(home), "--python", "C:\\Py\\python.exe"]) == 0
    data = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    hook_path = HOOK.resolve().as_posix()
    assert set(data["hooks"]) == set(EVENTS)
    for event in EVENTS:
        command = f'C:/Py/python.exe {hook_path} {event}'  # no quotes: Codex runs it through cmd
        assert data["hooks"][event] == [{"hooks": [{"type": "command", "command": command, "timeout": 5}]}]
    out = capsys.readouterr().out
    assert "codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp" in out
    assert "/hooks" in out
    assert not (home / "skills").exists()


def test_installer_keeps_a_foreign_hook_and_other_keys(tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir()
    foreign = {"hooks": [{"type": "command", "command": "echo foreign", "timeout": 9}]}
    (home / "hooks.json").write_text(json.dumps({"other": 1, "hooks": {"SessionStart": [foreign]}}), encoding="utf-8")
    install.main(["--codex-home", str(home), "--python", "python"])
    data = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    assert data["other"] == 1
    groups = data["hooks"]["SessionStart"]
    assert groups[0] == foreign and len(groups) == 2
    assert "codex_hook.py" in groups[1]["hooks"][0]["command"]


def test_installer_is_idempotent_and_replaces_its_own_entry(tmp_path):
    home = tmp_path / "codex-home"
    install.main(["--codex-home", str(home), "--python", "python"])
    first = (home / "hooks.json").read_bytes()
    install.main(["--codex-home", str(home), "--python", "python"])
    assert (home / "hooks.json").read_bytes() == first
    install.main(["--codex-home", str(home), "--python", "C:/Other/python.exe"])  # a new interpreter
    data = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    for event in EVENTS:
        ours = [h for g in data["hooks"][event] for h in g["hooks"] if "codex_hook.py" in h["command"]]
        assert len(ours) == 1 and ours[0]["command"].startswith('C:/Other/python.exe ')


def test_installer_copies_the_skill_folder_when_present(tmp_path, monkeypatch):
    skill = tmp_path / "src" / "agent-bridge-sessions"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    monkeypatch.setattr(install, "SKILL_SRC", skill)
    home = tmp_path / "codex-home"
    install.main(["--codex-home", str(home), "--python", "python"])
    assert (home / "skills" / "agent-bridge-sessions" / "SKILL.md").read_text(encoding="utf-8") == "# skill\n"


def test_installer_skips_the_skill_folder_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "SKILL_SRC", tmp_path / "missing" / "agent-bridge-sessions")
    home = tmp_path / "codex-home"
    install.main(["--codex-home", str(home), "--python", "python"])
    assert (home / "hooks.json").exists() and not (home / "skills").exists()


def test_installer_refuses_an_unparseable_hooks_file_and_writes_nothing(tmp_path):
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "hooks.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit):
        install.main(["--codex-home", str(home), "--python", "python"])
    assert (home / "hooks.json").read_text(encoding="utf-8") == "{not json"


def test_default_codex_home_follows_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    assert install.default_codex_home() == tmp_path / "elsewhere"


def test_installer_quotes_a_path_with_a_space_for_cmd(tmp_path):
    line = install.command_for("C:/Program Files/Python/python.exe", "Stop")
    assert "C:/Program Files/Python/python.exe" in line and line.startswith('"')


@pytest.fixture
def launcher_env(tmp_path, monkeypatch):
    """The launcher's push variables. The token file sits in the Codex state dir the Bridge checks against
    (the live server runs in this process, so the monkeypatched variable is the one it reads)."""
    state = tmp_path / "codex-state"
    state.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CODEX_STATE_DIR", str(state))
    return {
        "AGENT_BRIDGE_CODEX_REMOTE": "ws://127.0.0.1:17799",
        "AGENT_BRIDGE_CODEX_TOKEN_FILE": str(state / "token-elevated.txt"),
        "AGENT_BRIDGE_CODEX_BIN": str(tmp_path / "tools" / "codex.exe"),
    }


def test_launcher_variables_reach_the_register_meta_and_never_the_token(live, workspace, launcher_env, tmp_path):
    token = "s3cret-token-value"
    with live.client() as client:
        proc = run_hook("SessionStart", workspace, live.base_url,
                        env_extra=launcher_env | {"AGENT_BRIDGE_CODEX_TOKEN": token})
        hook_json(proc)
        row = peer_row(client)
        assert row["meta"] == {"push": {"remote": "ws://127.0.0.1:17799",
                                        "token_file": launcher_env["AGENT_BRIDGE_CODEX_TOKEN_FILE"],
                                        "codex": str(tmp_path / "tools" / "codex.exe")}}
        assert token not in client.get("/api/peers").text and token not in proc.stdout.decode("utf-8")


def test_a_plain_session_clears_a_push_target_an_earlier_launcher_session_left(live, workspace, launcher_env,
                                                                              tmp_path):
    with live.client() as client:
        hook_json(run_hook("SessionStart", workspace, live.base_url, env_extra=launcher_env))
        assert peer_row(client)["meta"]["push"]["codex"] == str(tmp_path / "tools" / "codex.exe")
        hook_json(run_hook("UserPromptSubmit", workspace, live.base_url))  # no launcher variables
        assert peer_row(client)["meta"] == {}


def test_one_message_in_the_batch_gets_a_reply_line_that_names_it(live, workspace):
    with live.client() as client:
        msg_id = send(client, PEER, "one message")
        text = injected(hook_json(run_hook("UserPromptSubmit", workspace, live.base_url)), "UserPromptSubmit")
    assert "to='human'" in text and f"reply_to='{msg_id}'" in text


def test_several_messages_keep_the_generic_reply_line(live, workspace):
    with live.client() as client:
        first, second = send(client, PEER, "one"), send(client, PEER, "two")
        text = injected(hook_json(run_hook("UserPromptSubmit", workspace, live.base_url)), "UserPromptSubmit")
    assert first in text and second in text
    assert "to=<from>" in text and "reply_to=<id>" in text


# ---------------------------------------------------------------- derived names (W1 item 4)

SESSION_B = "thread-second"


def folder_peer(tmp_path) -> Path:
    """A folder with no peer config: the peer name is the default codex-<folder>."""
    ws = tmp_path / "shared"
    ws.mkdir()
    return ws


def peers_with_handle(client, handle) -> list[str]:
    return [p["peer"] for p in client.get("/api/peers").json()["peers"] if p["handle"] == handle]


def test_two_sessions_in_one_folder_get_two_names_and_each_gets_its_own_messages(live, tmp_path):
    ws = folder_peer(tmp_path)
    with live.client() as client:
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION))
        hook_json(run_hook("Stop", ws, live.base_url, session=SESSION))  # idle: a busy holder is left alone
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B))
        (first,) = peers_with_handle(client, SESSION)
        (second,) = peers_with_handle(client, SESSION_B)
        assert first == "codex-shared"
        assert second.startswith("codex-shared-") and len(second) == len("codex-shared-") + 4
        msg_id = send(client, second, "for the second session")
        text = injected(hook_json(run_hook("UserPromptSubmit", ws, live.base_url, session=SESSION_B)),
                        "UserPromptSubmit")
        assert msg_id in text and f"from_peer='{second}'" in text
        assert delivery_state(client, msg_id, second) == "delivered"


def test_the_same_session_keeps_its_derived_name_across_turns(live, tmp_path):
    ws = folder_peer(tmp_path)
    with live.client() as client:
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION))
        hook_json(run_hook("Stop", ws, live.base_url, session=SESSION))  # idle: a busy holder is left alone
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B))
        second = peers_with_handle(client, SESSION_B)[0]
        for event in ("UserPromptSubmit", "Stop", "UserPromptSubmit"):
            hook_json(run_hook(event, ws, live.base_url, session=SESSION_B))
        assert peers_with_handle(client, SESSION_B) == [second]
        assert peers_with_handle(client, SESSION) == ["codex-shared"]


def test_an_explicit_name_is_not_taken_from_an_online_holder_but_the_newcomer_is_told(live, tmp_path):
    """An explicit name is not hijacked while the holder is busy or online: the newcomer gets a suffixed name and a
    notice (it used to get {} and nothing else). Only an offline holder gives the name up."""
    ws = folder_peer(tmp_path)
    env = {"AGENT_BRIDGE_PEER": "codex-fixed"}
    with live.client() as client:
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION, env_extra=env))
        told = injected(hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B, env_extra=env)),
                        "SessionStart")
        assert peer_row(client, "codex-fixed")["handle"] == SESSION
        (suffixed,) = peers_with_handle(client, SESSION_B)
        assert suffixed.startswith("codex-fixed-") and suffixed in told
        hook_json(run_hook("Stop", ws, live.base_url, session=SESSION, env_extra=env))
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B, env_extra=env))
        assert peer_row(client, "codex-fixed")["handle"] == SESSION  # idle but online: the Bridge keeps the name there
        go_offline(client, "codex-fixed")
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B, env_extra=env))
        assert peer_row(client, "codex-fixed")["handle"] == SESSION_B  # an offline holder gives the name up
        assert peers_with_handle(client, SESSION) == []


def test_a_subagent_cannot_take_over_a_busy_default_name(live, tmp_path):
    """A parent mid-turn holds the folder's default name (busy). A subagent thread in the same folder, with no
    explicit peer, is left alone: its hook answers {} and registers nothing. Once the parent stops, it gets a suffix."""
    ws = folder_peer(tmp_path)
    with live.client() as client:
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION))  # the parent: busy
        assert hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B)) == {}
        assert peers_with_handle(client, SESSION_B) == []
        assert peer_row(client, "codex-shared")["handle"] == SESSION
        hook_json(run_hook("Stop", ws, live.base_url, session=SESSION))  # the parent is idle now
        hook_json(run_hook("SessionStart", ws, live.base_url, session=SESSION_B))
        (suffixed,) = peers_with_handle(client, SESSION_B)
        assert suffixed.startswith("codex-shared-")
