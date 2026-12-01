"""agent-bridge-session codex: each run starts its own app-server (free port, fresh token, the peer name in its
environment), stops it when the TUI exits, and marks the peer offline. The server runs under codex_guard. The Codex
executable is replaced by tests/fake_codex_server.py; the TUI run by a recorder. No real Codex runs, and nothing
reaches a real Bridge (AGENT_BRIDGE_URL points at a closed port unless a test sets its own)."""

from __future__ import annotations

import json
import os
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

from agent_bridge import codex_guard, session_cli
from conftest_http import LiveServer, live, start_server  # noqa: F401 (live needs start_server)

FAKE_SERVER = Path(__file__).resolve().parent / "fake_codex_server.py"


def wait_dead(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while codex_guard.pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    state = tmp_path / "state"
    monkeypatch.setenv(session_cli.CODEX_STATE_ENV, str(state))
    monkeypatch.setenv(session_cli.URL_ENV, "http://127.0.0.1:9")  # nothing listens here: no real Bridge is reached
    monkeypatch.delenv(session_cli.PEER_ENV, raising=False)
    for name in session_cli.DROPPED_ENV:
        monkeypatch.delenv(name, raising=False)
    return state


@pytest.fixture
def codex_exe(tmp_path: Path) -> str:
    path = tmp_path / "codex.exe"
    path.write_bytes(b"MZ")
    path.chmod(0o755)  # POSIX: shutil.which only finds executable files
    return str(path)


@pytest.fixture
def fake_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The server argv becomes the fake server; `failing` makes it quit at once. Returns a dict of what it records."""
    record = {"failing": False, "pid_file": tmp_path / "server.pid", "env_file": tmp_path / "server-env.json"}

    def argv(codex: str, port: int, token_file: str) -> list[str]:
        extra = ["exit"] if record["failing"] else []
        return [sys.executable, str(FAKE_SERVER), str(port), str(record["pid_file"]), str(record["env_file"]), *extra]

    monkeypatch.setattr(session_cli, "server_argv", argv)
    return record


def recording_tui(monkeypatch: pytest.MonkeyPatch, exit_code: int = 7) -> list[dict]:
    """Replaces run_tui: records argv, env, the server's readiness and the token file while the 'TUI' runs."""
    runs: list[dict] = []

    def run(argv, env):
        url = argv[argv.index("--remote") + 1]
        token_file = env[session_cli.CODEX_TOKEN_FILE_ENV]
        runs.append({"argv": argv, "env": dict(env), "ready": session_cli.readyz_ok(url),
                     "token_on_disk": Path(token_file).read_text(encoding="utf-8").strip()})
        return exit_code

    monkeypatch.setattr(session_cli, "run_tui", run)
    return runs


def test_each_run_starts_its_own_server_and_the_tui_attaches_to_it(monkeypatch, codex_exe, fake_server, isolated):
    runs = recording_tui(monkeypatch)
    args = Namespace(codex=codex_exe, codex_args=["--", "-C", "K:/ws"], name="gamma")
    assert session_cli.codex_session(args) == 7  # the TUI's exit code is ours
    (run,) = runs
    assert run["ready"] is True  # the server answered while the TUI ran
    url = run["argv"][run["argv"].index("--remote") + 1]
    assert run["argv"] == [codex_exe, "--remote", url, "--remote-auth-token-env", "AGENT_BRIDGE_CODEX_TOKEN",
                           "-C", "K:/ws"]
    assert run["env"]["AGENT_BRIDGE_CODEX_TOKEN"] == run["token_on_disk"]
    assert run["env"]["AGENT_BRIDGE_CODEX_REMOTE"] == url
    assert run["env"]["AGENT_BRIDGE_CODEX_BIN"] == codex_exe
    assert run["token_on_disk"] not in json.dumps(run["argv"])  # the token is never on the command line

    server_env = json.loads(fake_server["env_file"].read_text(encoding="utf-8"))
    assert server_env["AGENT_BRIDGE_PEER"] == "gamma"  # hooks run in the server, so the name goes there
    assert server_env["AGENT_BRIDGE_CODEX_REMOTE"] == url
    assert server_env["AGENT_BRIDGE_CODEX_TOKEN_FILE"] == run["env"]["AGENT_BRIDGE_CODEX_TOKEN_FILE"]
    assert not (isolated / f"token-{os.getpid()}.txt").exists()  # the run's token is removed afterwards


def test_the_server_is_stopped_with_the_guard_when_the_tui_exits(monkeypatch, codex_exe, fake_server):
    recording_tui(monkeypatch)
    session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name=None))
    server_pid = int(fake_server["pid_file"].read_text(encoding="utf-8"))
    assert wait_dead(server_pid), "the app-server outlived its TUI"


def test_the_peer_is_set_offline_when_the_tui_exits(monkeypatch, codex_exe, fake_server, live: LiveServer):
    monkeypatch.setenv(session_cli.URL_ENV, live.base_url)
    recording_tui(monkeypatch)
    with live.client() as client:
        client.post("/api/peers/register", json={"peer": "gamma", "runtime": "codex", "handle": "thread-g",
                                                 "workspace": "K:/ws", "status": "idle"})
        session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name="gamma"))
        row = next(p for p in client.get("/api/peers").json()["peers"] if p["peer"] == "gamma")
    assert row["status"] == "offline"


def test_a_server_that_never_answers_is_stopped_and_refused(monkeypatch, codex_exe, fake_server):
    fake_server["failing"] = True
    runs = recording_tui(monkeypatch)
    with pytest.raises(session_cli.CliError) as caught:
        session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name=None))
    assert caught.value.code == 2 and "/readyz" in caught.value.message
    assert runs == []  # no TUI was started


def test_runs_get_distinct_servers(monkeypatch, codex_exe, fake_server):
    runs = recording_tui(monkeypatch)
    session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name=None))
    session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name=None))
    first, second = runs
    assert first["env"]["AGENT_BRIDGE_CODEX_REMOTE"] != second["env"]["AGENT_BRIDGE_CODEX_REMOTE"]
    assert first["token_on_disk"] != second["token_on_disk"]


def test_server_env_keeps_the_caller_and_drops_the_opener_session():
    base = {"PATH": "p", "CODEX_HOME": "h", "AGENT_BRIDGE_PEER": "alpha", "CODEX_THREAD_ID": "t-1", "CLAUDECODE": "1"}
    env = session_cli.server_env(base, "ws://127.0.0.1:1", "K:/tf.txt", "C:/c/codex.exe", peer="beta")
    assert env["PATH"] == "p" and env["CODEX_HOME"] == "h"
    assert env["AGENT_BRIDGE_PEER"] == "beta"
    assert env["AGENT_BRIDGE_CODEX_REMOTE"] == "ws://127.0.0.1:1"
    assert env["AGENT_BRIDGE_CODEX_TOKEN_FILE"] == "K:/tf.txt" and env["AGENT_BRIDGE_CODEX_BIN"] == "C:/c/codex.exe"
    assert "CODEX_THREAD_ID" not in env and "CLAUDECODE" not in env


def test_server_env_without_a_peer_name_sets_no_peer():
    env = session_cli.server_env({"AGENT_BRIDGE_PEER": "alpha"}, "ws://127.0.0.1:1", "K:/tf.txt", "c")
    assert "AGENT_BRIDGE_PEER" not in env


def test_server_argv_is_the_capability_token_app_server():
    assert session_cli.server_argv("C:/c/codex.exe", 17001, "K:/tf.txt") == [
        "C:/c/codex.exe", "app-server", "--listen", "ws://127.0.0.1:17001", "--ws-auth", "capability-token",
        "--ws-token-file", "K:/tf.txt"]


def test_token_is_64_hex_characters_and_written_to_its_file(tmp_path):
    token_file = tmp_path / "token.txt"
    token = session_cli.write_token(str(token_file))
    assert len(token) == 64 and all(c in "0123456789abcdef" for c in token)
    assert token_file.read_text(encoding="utf-8") == token
    if os.name != "nt":
        assert oct(token_file.stat().st_mode & 0o777) == "0o600"


def test_state_dir_defaults_under_the_bridge_home_and_follows_the_override(tmp_path):
    assert session_cli.codex_state_dir({}).endswith(os.path.join(".agent-bridge", "codex"))
    assert session_cli.codex_state_dir({session_cli.CODEX_STATE_ENV: str(tmp_path)}) == str(tmp_path)


def test_shim_without_a_native_exe_is_refused(tmp_path):
    shim = tmp_path / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    shim.chmod(0o755)
    with pytest.raises(session_cli.CliError) as caught:
        session_cli.resolve_codex(str(shim))
    assert caught.value.code == 2 and "no native codex.exe" in caught.value.message


def test_shim_is_swapped_for_the_native_exe_in_its_package(tmp_path):
    shim = tmp_path / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    shim.chmod(0o755)
    exe =tmp_path / "node_modules" / "@openai" / "codex" / "vendor" / "x86_64" / "codex" / "codex.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    assert Path(session_cli.resolve_codex(str(shim))) == exe


def test_missing_codex_is_refused(tmp_path):
    with pytest.raises(session_cli.CliError):
        session_cli.resolve_codex(str(tmp_path / "nope" / "codex.exe"))


def test_codex_subcommand_keeps_the_separator_and_takes_a_name():
    args = session_cli.build_parser().parse_args(
        ["codex", "--codex", "C:/c/codex.exe", "--name", "beta", "--", "--sandbox", "workspace-write"])
    assert (args.codex, args.name) == ("C:/c/codex.exe", "beta")
    assert args.codex_args == ["--", "--sandbox", "workspace-write"]
    assert args.handler is session_cli.codex_session


def test_codex_subcommand_name_is_checked(monkeypatch, codex_exe, fake_server):
    with pytest.raises(session_cli.CliError) as caught:
        session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name="bad/name"))
    assert caught.value.code == 2


@pytest.mark.parametrize("importable, caller_value, expected", [
    (True, "user/path", "user/path"),       # importable without PYTHONPATH: the caller's value passes through as is
    (False, "user/path", "user/path"),      # a src checkout: the guard gets the package path, the server gets back its own
    (False, None, None),                    # ... and no PYTHONPATH at all when the caller had none
])
def test_the_app_server_never_sees_the_guards_pythonpath(monkeypatch, codex_exe, fake_server, importable,
                                                         caller_value, expected):
    monkeypatch.setattr(session_cli, "_importable_by_python", lambda: importable)
    if caller_value is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", caller_value)
    recording_tui(monkeypatch)
    session_cli.codex_session(Namespace(codex=codex_exe, codex_args=[], name="gamma"))
    server_env = json.loads(fake_server["env_file"].read_text(encoding="utf-8"))
    assert server_env.get("PYTHONPATH") == expected
