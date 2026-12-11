"""agent-bridge-session against a live Bridge. No window opens: the process start is replaced by a fake that
can register the new peer through the API, the way the new session would. Tests that need the launch ledger
(/api/launches) are the ones that run `main` through a successful or timed-out start.

Each test gets its own Claude account folder and a clean set of the opener's session variables, so nothing
reads the real ~/.claude or sends anything to the real Bridge on 7788."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import service as bridge_service
from agent_bridge import session_cli
from conftest_http import LiveServer, live, play_dsh_host, start_server, wait_until  # noqa: F401 (fixtures)

REAL_PERSISTENT_ENV = session_cli.persistent_env  # captured before the autouse fixture replaces it
ROOT = Path(__file__).resolve().parents[1]
SKILL_SOURCE = ROOT / "skills" / "agent-bridge-sessions" / "SKILL.md"
SKILL_COPIES = (
    ROOT / "integrations" / "claude-mod" / "skills" / "agent-bridge-sessions" / "SKILL.md",
    ROOT / ".agents" / "plugins" / "agent-bridge" / "skills" / "agent-bridge-sessions" / "SKILL.md",
    ROOT / "integrations" / "codex" / "skills" / "agent-bridge-sessions" / "SKILL.md",
    ROOT / "integrations" / "dsh" / "skills" / "agent-bridge-sessions" / "SKILL.md",
)
OPENER = "alpha"
NEW_PEER = "beta"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Pretend to be Windows, use an empty Claude account folder, and add no registry variables."""
    claude_config = tmp_path / "claude-config"
    (claude_config / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_config))
    monkeypatch.delenv(session_cli.URL_ENV, raising=False)
    monkeypatch.delenv(session_cli.CODEX_BIN_ENV, raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    for name in session_cli.DROPPED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(session_cli, "_windows", lambda: True)
    monkeypatch.setattr(session_cli, "windows_terminal_found", lambda: True)
    monkeypatch.setattr(session_cli, "persistent_env", lambda: {})
    monkeypatch.setattr(session_cli, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(session_cli, "session_process_alive", lambda runtime, name: None)  # no real PowerShell
    monkeypatch.setattr(session_cli, "START_GRACE_SEC", 0.3)
    monkeypatch.setattr(session_cli, "ALIVE_CHECK_SEC", 0.05)
    return claude_config


class FakeStart:
    """Stands in for session_cli.start_window. `on_start` plays the new session's side (it may register)."""

    def __init__(self, on_start=None) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.on_start = on_start

    def __call__(self, argv: list[str], env: dict[str, str]) -> None:
        self.calls.append((list(argv), dict(env)))
        if self.on_start is not None:
            self.on_start()


@pytest.fixture
def fake_start(monkeypatch: pytest.MonkeyPatch) -> FakeStart:
    fake = FakeStart()
    monkeypatch.setattr(session_cli, "start_window", fake)
    return fake


def register(live_server: LiveServer, peer: str, runtime: str, handle: str, workspace: str,
             status: str = "idle") -> None:
    response = live_server.client().post("/api/peers/register", json={
        "peer": peer, "runtime": runtime, "handle": handle, "workspace": workspace, "status": status})
    assert response.status_code == 200, response.text


def peer_names(live_server: LiveServer) -> list[str]:
    return [p["peer"] for p in live_server.client().get("/api/peers").json()["peers"]]


def run(live_server: LiveServer, *extra: str) -> int:
    return session_cli.main([*extra, "--url", live_server.base_url])


def start_args(cwd: Path, *extra: str, runtime: str = "claude", name: str = NEW_PEER,
               sender: str | None = OPENER, task: str | None = None, wait: str = "1") -> list[str]:
    args = ["start", "--runtime", runtime, "--cwd", str(cwd), "--name", name, "--wait", wait]
    if sender is not None:
        args += ["--from", sender]
    if task is not None:
        args += ["--task", task]
    return [*args, *extra]


def ledger(live_server: LiveServer, **query: str) -> list[dict[str, Any]]:
    response = live_server.client().get("/api/launches", params=query)
    assert response.status_code == 200, response.text
    return response.json()["launches"]


def read_stdout_json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def make_session_record(claude_config: Path, name: str, pid: int, session_id: str) -> None:
    (claude_config / "sessions" / f"{session_id}.json").write_text(
        json.dumps({"name": name, "pid": pid, "sessionId": session_id}), encoding="utf-8")


def register_as_session(live_server: LiveServer, tmp_path: Path, runtime: str = "claude", handle: str = "sess-1"):
    """What the new session does once it is up: it registers under the peer name from AGENT_BRIDGE_PEER."""
    def _on_start() -> None:
        register(live_server, NEW_PEER, runtime, handle, str(tmp_path), status="idle")
    return _on_start


# ----------------------------------------------------------------- refusals (no launch)

def test_online_name_exits_3_and_points_to_send_message(live, tmp_path, fake_start, capsys):
    register(live, "alpha-busy", "claude", "sess-busy", str(tmp_path), status="busy")
    code = run(live, "start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", "alpha-busy",
               "--from", OPENER, "--task", "hi")
    assert code == 3
    assert "send_message" in capsys.readouterr().err
    assert fake_start.calls == []
    assert ledger(live) == []


@pytest.mark.parametrize("bad", [
    "", " ", ".", "..", "a/b", "a\\b", "a:b", "a*b", 'a"b', "a<b", "a>b", "a|b", "a?b", "a\x01b", "CON",
    "nul.txt", "com1", "LPT9",
])
def test_bad_peer_name_exits_2(live, tmp_path, fake_start, capsys, bad):
    code = run(live, "start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", bad)
    assert code == 2
    assert capsys.readouterr().err.strip() != ""
    assert fake_start.calls == []
    assert peer_names(live) == []


def test_task_without_from_exits_2(live, tmp_path, fake_start, capsys):
    code = run(live, "start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", NEW_PEER,
               "--task", "do it")
    assert code == 2
    assert "--from" in capsys.readouterr().err
    assert fake_start.calls == []
    assert ledger(live) == []


def test_missing_cwd_exits_2(live, tmp_path, fake_start, capsys):
    code = run(live, "start", "--runtime", "claude", "--cwd", str(tmp_path / "nope"), "--name", NEW_PEER)
    assert code == 2
    assert fake_start.calls == []


def test_unreachable_bridge_exits_2(tmp_path, fake_start, capsys):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    code = session_cli.main(["start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", NEW_PEER,
                             "--url", f"http://127.0.0.1:{closed_port}"])
    assert code == 2
    assert "not reachable" in capsys.readouterr().err
    assert fake_start.calls == []


def test_non_windows_exits_2_without_side_effects(live, tmp_path, fake_start, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "_windows", lambda: False)
    code = run(live, "start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", NEW_PEER,
               "--from", OPENER, "--task", "hi")
    assert code == 2
    err = capsys.readouterr().err
    assert "Windows Terminal" in err and "claude -n beta" in err
    assert fake_start.calls == []
    assert ledger(live) == []
    assert peer_names(live) == []


def test_missing_windows_terminal_exits_2_before_anything_is_recorded(live, tmp_path, fake_start, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "windows_terminal_found", lambda: False)
    code = run(live, "start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", NEW_PEER,
               "--from", OPENER, "--task", "hi")
    assert code == 2
    err = capsys.readouterr().err
    assert "Windows Terminal" in err and "install" in err.lower() and "wt" in err
    assert fake_start.calls == []
    assert ledger(live) == []
    assert peer_names(live) == []


def test_offline_name_may_be_reused(live, tmp_path, fake_start, capsys):
    register(live, NEW_PEER, "claude", "old-sess", str(tmp_path), status="offline")
    fake_start.on_start = register_as_session(live, tmp_path)
    assert run(live, *start_args(tmp_path)) == 0
    assert len(fake_start.calls) == 1
    assert read_stdout_json(capsys)["handle"] == "sess-1"


# ----------------------------------------------------------------- the task and the environment

def test_task_is_sent_after_the_session_registers_and_recorded_on_the_launch(live, tmp_path, fake_start, capsys):
    """The Bridge refuses a message to a name nobody holds, so the task goes out once the session has registered:
    before that there is no message, and afterwards it is pending for the new session and on the launch record."""

    def register_then_check() -> None:
        assert live.client().get("/api/messages", params={"to": NEW_PEER}).json()["messages"] == []
        register_as_session(live, tmp_path)()

    fake_start.on_start = register_then_check
    code = run(live, *start_args(tmp_path, task="Review the diff in src/"))
    assert code == 0
    listed = live.client().get("/api/messages", params={"to": NEW_PEER, "state": "pending"}).json()["messages"]
    assert len(listed) == 1, listed
    task = listed[0]
    assert task["from"] == OPENER and task["to"] == NEW_PEER and task["body"] == "Review the diff in src/"
    assert read_stdout_json(capsys)["task_message_id"] == task["id"]
    launches = ledger(live, opened_by=OPENER)
    assert launches[0]["task_message_id"] == task["id"]


def test_real_persistent_env_reads_the_registry_without_values_leaking(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("registry environment is Windows only")
    monkeypatch.setattr(session_cli, "persistent_env", REAL_PERSISTENT_ENV)
    found = session_cli.persistent_env()
    assert isinstance(found, dict) and found, "no persistent variables read from the registry"
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in found.items())


def test_env_drops_session_variables_and_sets_peer_name(monkeypatch):
    base = {name: f"value-of-{name}" for name in session_cli.DROPPED_ENV}
    base |= {"claude_code_session_id": "lower-case", "PATH": "C:/bin", "AGENT_BRIDGE_URL": "http://x",
             "AGENT_BRIDGE_PEER": "old-name", "USERPROFILE": "C:/Users/me"}
    env = session_cli.build_env(base, NEW_PEER, persistent={})
    for name in session_cli.DROPPED_ENV:
        assert name not in env
    assert "claude_code_session_id" not in env
    assert env["AGENT_BRIDGE_PEER"] == NEW_PEER
    assert env["PATH"] == "C:/bin" and env["AGENT_BRIDGE_URL"] == "http://x"
    assert env["USERPROFILE"] == "C:/Users/me"


def test_env_adds_persistent_variables_only_when_missing(monkeypatch):
    base = {"PATH": "C:/bin", "CLAUDE_CONFIG_DIR": "C:/from-process"}
    persistent = {"CLAUDE_CONFIG_DIR": "C:/from-registry", "CLAUDE_CODE_OAUTH_TOKEN": "t",
                  "AI_AGENT": "dropped-even-if-registered", "Path": "C:/registry"}
    env = session_cli.build_env(base, NEW_PEER, persistent=persistent)
    assert env["CLAUDE_CONFIG_DIR"] == "C:/from-process"  # the process value wins
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "t"  # missing from the process, so added
    assert "AI_AGENT" not in env
    assert "Path" not in env  # PATH is present under another case; no second copy


def test_env_reaches_the_window_start(live, tmp_path, fake_start, monkeypatch, capsys):
    for name in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_TOKEN", "CODEX_THREAD_ID"):
        monkeypatch.setenv(name, "opener-secret")
    monkeypatch.setenv("KEEP_ME", "yes")
    monkeypatch.setattr(session_cli, "persistent_env", lambda: {"CLAUDE_CODE_OAUTH_TOKEN": "registry"})
    fake_start.on_start = register_as_session(live, tmp_path)
    assert run(live, *start_args(tmp_path)) == 0
    _argv, env = fake_start.calls[0]
    assert "CLAUDE_CODE_SESSION_ID" not in env and "CLAUDE_CODE_MESSAGING_TOKEN" not in env
    assert "CODEX_THREAD_ID" not in env
    assert env["AGENT_BRIDGE_PEER"] == NEW_PEER
    assert env["KEEP_ME"] == "yes" and env["CLAUDE_CODE_OAUTH_TOKEN"] == "registry"


# ----------------------------------------------------------------- command lines

def test_claude_command_line(live, tmp_path, fake_start, capsys):
    fake_start.on_start = register_as_session(live, tmp_path)
    code = run(live, *start_args(tmp_path, "--model", "opus", "--effort", "high",
                                 "--permission-mode", "plan"))
    assert code == 0
    argv, _env = fake_start.calls[0]
    cwd = os.path.abspath(tmp_path)
    assert argv == ["wt", "-w", "new", "--title", NEW_PEER, "-d", cwd,
                    "claude", "-n", NEW_PEER, "--model", "opus", "--effort", "high",
                    "--permission-mode", "plan"]


def test_claude_command_line_has_no_optional_flags_when_not_given(live, tmp_path, fake_start, capsys):
    fake_start.on_start = register_as_session(live, tmp_path)
    assert run(live, *start_args(tmp_path)) == 0
    argv, _env = fake_start.calls[0]
    assert argv[7:] == ["claude", "-n", NEW_PEER]


def test_codex_command_line_and_opening_line(live, tmp_path, fake_start, capsys, monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    fake_start.on_start = register_as_session(live, tmp_path, runtime="codex", handle="codex-thread-1")
    code = run(live, *start_args(tmp_path, "--codex-bin", "C:/tools/codex.exe", "--model", "gpt-test",
                                 "--codex-arg=--sandbox", "--codex-arg", "workspace-write",
                                 runtime="codex", task="hello codex"))
    assert code == 0
    argv, _env = fake_start.calls[0]
    expected_opening = "[agent-bridge] 本会话由 alpha 经 Agent Bridge 开启；任务见随附的 Bridge 消息。"
    assert argv[:6] == ["wt", "-w", "new", "--title", NEW_PEER, "-d"]
    # The window runs the launcher (session_cli codex), which runs Codex attached to its app-server.
    assert argv[7:] == [sys.executable, "-m", "agent_bridge.session_cli", "codex", "--codex", "C:/tools/codex.exe",
                        "--name", NEW_PEER, "--", "-C", os.path.abspath(tmp_path), "-m", "gpt-test",
                        "--sandbox", "workspace-write", expected_opening]


def test_codex_bin_comes_from_environment(live, tmp_path, fake_start, monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    monkeypatch.setenv(session_cli.CODEX_BIN_ENV, "D:/codex/codex.exe")
    fake_start.on_start = register_as_session(live, tmp_path, runtime="codex", handle="codex-thread-2")
    assert run(live, *start_args(tmp_path, runtime="codex")) == 0
    argv, _env = fake_start.calls[0]
    assert argv[7:13] == [sys.executable, "-m", "agent_bridge.session_cli", "codex", "--codex", "D:/codex/codex.exe"]
    assert argv[-1].startswith("[agent-bridge] 本会话由 alpha 经 Agent Bridge 开启")


def test_codex_without_opener_names_human(live, tmp_path, fake_start, capsys, monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    fake_start.on_start = register_as_session(live, tmp_path, runtime="codex", handle="codex-thread-3")
    assert run(live, *start_args(tmp_path, runtime="codex", sender=None)) == 0
    argv, _env = fake_start.calls[0]
    assert "本会话由 human 经" in argv[-1]


def test_opening_line_is_english_when_the_language_is_en(monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "en")
    assert session_cli.opening_line("alpha") == ("[agent-bridge] This session was opened by alpha through Agent Bridge. "
                                                 "The task is in the attached Bridge message.")
    assert session_cli.opening_line("human").startswith("[agent-bridge] This session was opened by human through")


def test_build_session_command_pure():
    cmd = session_cli.build_session_command(
        "claude", NEW_PEER, "K:/x", opener="alpha", model=None, effort=None, permission_mode=None,
        codex_bin="codex", codex_args=[])
    assert cmd == ["claude", "-n", NEW_PEER]
    cmd = session_cli.build_session_command(
        "codex", NEW_PEER, "K:/x", opener="human", model=None, effort="high", permission_mode="plan",
        codex_bin="codex", codex_args=["--x"])
    # Effort goes in as a config override; Codex has no permission mode flag; the opening line comes last.
    assert cmd == [sys.executable, "-m", "agent_bridge.session_cli", "codex", "--codex", "codex", "--name", NEW_PEER,
                   "--", "-C", "K:/x", "-c", 'model_reasoning_effort="high"', "--x", session_cli.opening_line("human")]


def test_wt_separators_are_escaped_and_bad_names_refused():
    argv = session_cli.window_argv("p", "K:/a;b", ["claude", "-n", "p"])
    assert argv[argv.index("-d") + 1] == "K:/a\\;b"
    for bad in ("-x", "a;b"):
        try:
            session_cli.check_peer_name(bad)
        except session_cli.CliError as exc:
            assert exc.code == session_cli.EXIT_USAGE
        else:
            raise AssertionError(bad)


# ----------------------------------------------------------------- ledger and registration

def test_registered_session_gets_pid_handle_and_ledger_patch(live, tmp_path, fake_start, capsys):
    claude_config = Path(os.environ["CLAUDE_CONFIG_DIR"])

    def start_and_register() -> None:
        make_session_record(claude_config, NEW_PEER, 4242, "sess-1")
        register_as_session(live, tmp_path, handle="sess-1")()

    fake_start.on_start = start_and_register
    code = run(live, *start_args(tmp_path, task="go"))
    assert code == 0
    out = read_stdout_json(capsys)
    assert out["peer"] == NEW_PEER and out["runtime"] == "claude"
    assert out["handle"] == "sess-1" and out["pid"] == 4242 and out["registered"] is True
    assert out["task_message_id"] is not None and out["launch_id"] is not None

    records = ledger(live, opened_by=OPENER)
    assert len(records) == 1
    record = records[0]
    assert record["id"] == out["launch_id"]
    assert record["status"] == "registered" and record["handle"] == "sess-1" and record["pid"] == 4242
    assert record["peer"] == NEW_PEER and record["runtime"] == "claude"
    assert record["cwd"] == str(tmp_path.resolve()) and record["task_message_id"] == out["task_message_id"]


def test_timeout_exits_4_and_marks_launch_timeout(live, tmp_path, fake_start, capsys):
    code = run(live, *start_args(tmp_path, wait="1"))
    assert code == 4
    out = read_stdout_json(capsys)
    assert out["registered"] is False and out["handle"] is None and out["pid"] is None
    records = ledger(live, opened_by=OPENER)
    assert [r["status"] for r in records] == ["timeout"]


def test_no_session_process_fails_fast_with_exit_5(live, tmp_path, fake_start, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "session_process_alive", lambda runtime, name: False)
    started = time.monotonic()
    code = run(live, *start_args(tmp_path, wait="30"))
    assert code == session_cli.EXIT_FAILED == 5
    assert time.monotonic() - started < 10
    captured = capsys.readouterr()
    out = json.loads(captured.out.strip().splitlines()[-1])
    assert out["registered"] is False and out["pid"] is None
    assert "elevate" in captured.err
    assert [r["status"] for r in ledger(live, opened_by=OPENER)] == ["failed"]


def test_process_seen_then_gone_before_registration_exits_5(live, tmp_path, fake_start, monkeypatch, capsys):
    answers = iter([True, True])
    monkeypatch.setattr(session_cli, "session_process_alive", lambda runtime, name: next(answers, False))
    assert run(live, *start_args(tmp_path, wait="30")) == 5
    assert "exited" in capsys.readouterr().err
    assert [r["status"] for r in ledger(live)] == ["failed"]


def test_process_appears_then_registers_succeeds(live, tmp_path, fake_start, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "session_process_alive", lambda runtime, name: True)
    fake_start.on_start = register_as_session(live, tmp_path)
    assert run(live, *start_args(tmp_path)) == 0
    assert [r["status"] for r in ledger(live)] == ["registered"]


def test_unknown_process_state_falls_back_to_plain_timeout(live, tmp_path, fake_start, capsys):
    assert run(live, *start_args(tmp_path, wait="1")) == 4  # the fixture's helper answers None
    assert [r["status"] for r in ledger(live)] == ["timeout"]


def test_live_process_that_never_registers_is_a_timeout(live, tmp_path, fake_start, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "session_process_alive", lambda runtime, name: True)
    assert run(live, *start_args(tmp_path, wait="1")) == 4
    assert [r["status"] for r in ledger(live)] == ["timeout"]


@pytest.mark.parametrize("runtime, cmdline, expected", [
    ("claude", "C:/bin/claude.exe -n beta --model x", True),
    ("claude", 'node cli.js -n "beta"', True),
    ("claude", "claude -n beta2", False),
    ("claude", "agent-bridge-session start --runtime claude --cwd C:/w --name beta --wait 90", False),
    ("claude", "python -m agent_bridge.session_cli start --runtime claude --name beta -n beta", False),
    ("claude", "claude --resume", False),
    ("codex", "python -m agent_bridge.session_cli codex --codex codex.exe --name beta -- -C C:/w", True),
    ("codex", "python -m agent_bridge.session_cli codex --name beta2 -- x", False),
    ("codex", "python -m agent_bridge.session_cli start --runtime codex --name beta", False),
    ("codex", "claude -n beta", False),
])
def test_cmdline_matches_session(runtime, cmdline, expected):
    assert session_cli.cmdline_matches_session(runtime, "beta", cmdline) is expected


def test_failed_window_start_marks_launch_failed(live, tmp_path, monkeypatch, capsys):
    def broken(argv, env):
        raise OSError(2, "wt not found")

    monkeypatch.setattr(session_cli, "start_window", broken)
    assert run(live, *start_args(tmp_path)) == 2
    assert [r["status"] for r in ledger(live)] == ["failed"]


def test_list_prints_ledger_filtered_by_opener_and_runtime(live, tmp_path, fake_start, capsys):
    fake_start.on_start = register_as_session(live, tmp_path, runtime="codex", handle="codex-thread-9")
    assert run(live, *start_args(tmp_path, runtime="codex")) == 0
    capsys.readouterr()

    assert run_list(live, "--from", OPENER) == 0
    listed = json.loads(capsys.readouterr().out)["launches"]
    assert [(r["peer"], r["runtime"], r["status"]) for r in listed] == [(NEW_PEER, "codex", "registered")]

    assert run_list(live, "--from", "someone-else") == 0
    assert json.loads(capsys.readouterr().out)["launches"] == []

    assert run_list(live, "--runtime", "claude") == 0
    assert json.loads(capsys.readouterr().out)["launches"] == []


def run_list(live_server: LiveServer, *extra: str) -> int:
    return session_cli.main(["list", *extra, "--url", live_server.base_url])


# ----------------------------------------------------------------- skill copies

def test_claude_pid_prefers_the_registered_handle_then_newest_name(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "other-config")}
    (tmp_path / "other-config" / "sessions").mkdir(parents=True)
    old = tmp_path / "other-config" / "sessions" / "old.json"
    new = tmp_path / "other-config" / "sessions" / "new.json"
    old.write_text(json.dumps({"name": NEW_PEER, "pid": 11, "sessionId": "stale-handle"}), encoding="utf-8")
    new.write_text(json.dumps({"name": NEW_PEER, "pid": 22, "sessionId": "live-handle"}), encoding="utf-8")
    os.utime(old, (1_000_000_000, 1_000_000_000))  # clearly older
    assert session_cli.claude_pid(NEW_PEER, "live-handle", env) == 22
    assert session_cli.claude_pid(NEW_PEER, "stale-handle", env) == 11
    assert session_cli.claude_pid(NEW_PEER, "unknown-handle", env) == 22  # newest with that name
    assert session_cli.claude_pid("someone-else", "live-handle", env) is None


# ----------------------------------------------------------------- antigravity (the Bridge opens the App session)

@pytest.fixture
def antigravity_bridge(monkeypatch: pytest.MonkeyPatch, start_server) -> LiveServer:
    """A Bridge that runs as if inside the Antigravity App. The live server is in-process, so the environment
    and the patched conversation factory are the ones the Bridge sees. The env is set before the server starts."""
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "test-token")
    monkeypatch.setattr(bridge_service, "_create_conversation", lambda *args, **kwargs: "conv-fake-1")
    return start_server()


def test_antigravity_launch_posts_route_and_prints_result(antigravity_bridge, tmp_path, fake_start, capsys):
    code = run(antigravity_bridge, *start_args(tmp_path, runtime="antigravity", name="gamma",
                                               task="hello gamma"))
    assert code == 0
    assert fake_start.calls == []  # no window for this runtime
    out = read_stdout_json(capsys)
    assert out["peer"] == "gamma" and out["runtime"] == "antigravity" and out["registered"] is True
    assert out["launch_id"] and out["task_message_id"]
    detail = antigravity_bridge.client().get(f"/api/messages/{out['task_message_id']}").json()
    assert detail["from"] == OPENER and detail["to"] == "gamma" and detail["body"] == "hello gamma"
    records = ledger(antigravity_bridge, runtime="antigravity")
    assert [(r["id"], r["peer"], r["opened_by"]) for r in records] == [(out["launch_id"], "gamma", OPENER)]


def test_agy_alias_is_antigravity_and_opener_defaults_to_human(antigravity_bridge, tmp_path, fake_start, capsys):
    code = session_cli.main(["start", "--runtime", "agy", "--cwd", str(tmp_path), "--name", "delta",
                             "--url", antigravity_bridge.base_url])
    assert code == 0
    assert read_stdout_json(capsys)["runtime"] == "antigravity"
    assert [(r["peer"], r["opened_by"]) for r in ledger(antigravity_bridge)] == [("delta", "human")]
    capsys.readouterr()
    assert session_cli.main(["list", "--runtime", "agy", "--url", antigravity_bridge.base_url]) == 0
    assert [r["peer"] for r in json.loads(capsys.readouterr().out)["launches"]] == ["delta"]


def test_antigravity_online_peer_exits_3(antigravity_bridge, tmp_path, fake_start, capsys):
    register(antigravity_bridge, "gamma", "antigravity", "conv-old", str(tmp_path), status="idle")
    code = run(antigravity_bridge, *start_args(tmp_path, runtime="antigravity", name="gamma"))
    assert code == 3
    assert "gamma" in capsys.readouterr().err
    assert ledger(antigravity_bridge) == []


def test_antigravity_unavailable_outside_the_app_exits_2(live, tmp_path, fake_start, capsys):
    code = run(live, *start_args(tmp_path, runtime="antigravity", name="gamma"))
    assert code == 2
    assert "antigravity_unavailable" in capsys.readouterr().err
    assert fake_start.calls == []


def test_antigravity_does_not_need_windows(antigravity_bridge, tmp_path, fake_start, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "_windows", lambda: False)
    assert run(antigravity_bridge, *start_args(tmp_path, runtime="agy", name="epsilon")) == 0


@pytest.mark.parametrize("args_extra, bad_name", [
    ({"name": "a/b"}, True),
    ({"name": "gamma", "task": "x", "sender": None}, False),
    ({"name": "gamma", "cwd_missing": True}, False),
])
def test_antigravity_input_errors_exit_2_without_a_post(antigravity_bridge, tmp_path, fake_start, capsys,
                                                       args_extra, bad_name):
    cwd = tmp_path / "missing" if args_extra.get("cwd_missing") else tmp_path
    args = start_args(cwd, runtime="agy", name=args_extra["name"], sender=args_extra.get("sender", OPENER),
                      task=args_extra.get("task"))
    assert run(antigravity_bridge, *args) == 2
    assert ledger(antigravity_bridge) == []


def test_skill_copies_are_byte_identical_to_source():
    source = SKILL_SOURCE.read_bytes()
    for copy in SKILL_COPIES:
        assert copy.read_bytes() == source, f"{copy} differs from {SKILL_SOURCE}"


# ----------------------------------------------------------------- dsh (the Bridge opens the session in a running dsh)

def test_dsh_launch_posts_route_and_prints_result(live, tmp_path, fake_start, capsys):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(play_dsh_host, live, "dsh-host-cli", "session-cli-1")
        assert wait_until(lambda: "dsh-host-cli" in live.bridge._dsh_hosts)  # noqa: SLF001
        code = run(live, *start_args(tmp_path, runtime="dsh", name="epsilon", task="hello epsilon"))
        assert future.result(timeout=15) == {"accepted": True}
    assert code == 0
    assert fake_start.calls == []  # no window for this runtime
    out = read_stdout_json(capsys)
    assert out["peer"] == "epsilon" and out["runtime"] == "dsh" and out["registered"] is True
    assert out["handle"] == "session-cli-1" and out["launch_id"] and out["task_message_id"]
    detail = live.client().get(f"/api/messages/{out['task_message_id']}").json()
    assert detail["from"] == OPENER and detail["to"] == "epsilon" and detail["body"] == "hello epsilon"
    assert [(r["peer"], r["runtime"], r["opened_by"]) for r in ledger(live, runtime="dsh")] == [
        ("epsilon", "dsh", OPENER)]


def test_dsh_without_a_running_dsh_exits_2(live, tmp_path, fake_start, capsys):
    code = run(live, *start_args(tmp_path, runtime="dsh", name="zeta"))
    assert code == 2
    assert "dsh_unavailable" in capsys.readouterr().err
    assert fake_start.calls == [] and ledger(live) == []


def test_dsh_online_peer_exits_3(live, tmp_path, fake_start, capsys):
    register(live, "zeta", "dsh", "session-old", str(tmp_path), status="idle")
    code = run(live, *start_args(tmp_path, runtime="dsh", name="zeta"))
    assert code == 3
    assert "zeta" in capsys.readouterr().err
    assert ledger(live) == []


def test_dsh_failed_answer_exits_2_and_records_nothing(live, tmp_path, fake_start, capsys):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(play_dsh_host, live, "dsh-host-cli-fail", "unused", False)
        assert wait_until(lambda: "dsh-host-cli-fail" in live.bridge._dsh_hosts)  # noqa: SLF001
        code = run(live, *start_args(tmp_path, runtime="dsh", name="eta"))
        future.result(timeout=15)
    assert code == 2
    assert "dsh_launch_failed" in capsys.readouterr().err
    assert ledger(live) == []


def test_a_task_that_cannot_be_sent_after_registration_still_records_the_launch_as_registered(
        live, tmp_path, fake_start, monkeypatch, capsys):
    claude_config = Path(os.environ["CLAUDE_CONFIG_DIR"])
    real_call = session_cli.BridgeClient.call

    def failing_task(self, method, path, body=None, timeout=session_cli.REQUEST_TIMEOUT):
        if method == "POST" and path == "/api/messages":
            raise session_cli.CliError(session_cli.EXIT_USAGE, "Agent Bridge answered 500 to POST /api/messages")
        return real_call(self, method, path, body, timeout)

    monkeypatch.setattr(session_cli.BridgeClient, "call", failing_task)

    def start_and_register() -> None:
        make_session_record(claude_config, NEW_PEER, 4242, "sess-1")
        register_as_session(live, tmp_path, handle="sess-1")()

    fake_start.on_start = start_and_register
    code = run(live, *start_args(tmp_path, task="go"))
    assert code == 0  # the session is up
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["registered"] is True and out["task_message_id"] is None
    (launch,) = ledger(live)
    assert launch["status"] == "registered" and launch.get("task_message_id") in (None, "")
    assert "task was not sent" in captured.err
