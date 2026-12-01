"""codex_guard lifecycle, as the launcher relies on it: the token file goes when the guard ends, the child's PYTHONPATH
is the one the guard was told, stop_guard takes the server tree, and wait_ready sees a guard that died (a zombie
reads as alive to os.kill). Real processes throughout. The POSIX-only tests check the process-group rules by
reading them back from the process; they run on a POSIX host and are skipped on Windows."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_bridge import codex_guard, session_cli

PYTHON = sys.executable
SRC = str(Path(__file__).resolve().parents[1] / "src")
POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX-only")


def wait_for_file(path: Path, seconds: float = 10.0) -> str:
    deadline = time.monotonic() + seconds
    while not (path.exists() and path.read_text(encoding="utf-8").strip()):
        assert time.monotonic() < deadline, f"{path} was not written"
        time.sleep(0.05)
    return path.read_text(encoding="utf-8").strip()


def wait_dead(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while codex_guard.pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def tree_script(tmp_path: Path) -> Path:
    """A child that records its pid, starts a grandchild that records its pid, and sleeps."""
    script = tmp_path / "tree.py"
    script.write_text(
        "import os, subprocess, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        "open(sys.argv[2], 'w').write(str(grand.pid))\n"
        "time.sleep(300)\n",
        encoding="utf-8")
    return script


def start_guard(argv_tail: list[str], env: dict | None = None) -> subprocess.Popen:
    return subprocess.Popen([PYTHON, "-m", "agent_bridge.codex_guard", *argv_tail],
                            env={**os.environ, "PYTHONPATH": SRC} if env is None else env,
                            start_new_session=os.name != "nt")


def test_the_guard_removes_the_token_file_when_its_parent_dies(tmp_path):
    parent = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(300)"])
    token = tmp_path / "token-1.txt"
    token.write_text("secret", encoding="utf-8")
    guard = start_guard(["--parent", str(parent.pid), f"--token-file={token}", "--",
                         PYTHON, "-c", "import time; time.sleep(300)"])
    try:
        time.sleep(0.5)
        assert token.exists()
        parent.kill()
        parent.wait(timeout=10)
        assert guard.wait(timeout=2 * codex_guard.POLL_SEC + 10) == 0
        assert not token.exists(), "the token outlived its guard"
    finally:
        for proc in (parent, guard):
            if proc.poll() is None:
                proc.kill()


def test_the_guard_removes_the_token_file_when_the_child_finishes_first(tmp_path):
    token = tmp_path / "token-2.txt"
    token.write_text("secret", encoding="utf-8")
    code = codex_guard.run(os.getpid(), [PYTHON, "-c", "pass"], poll_sec=0.05, token_file=str(token))
    assert code == 0 and not token.exists()


def probe_script(tmp_path: Path) -> Path:
    """A child that writes the PYTHONPATH it sees ('<unset>' when none)."""
    script = tmp_path / "probe.py"
    out = tmp_path / "seen.txt"
    script.write_text(
        "import os\n"
        f"open({str(out)!r}, 'w').write(os.environ.get('PYTHONPATH', '<unset>'))\n",
        encoding="utf-8")
    return script


def test_the_child_gets_the_pythonpath_it_was_given(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "guard-only")  # what the guard itself was started with
    script = probe_script(tmp_path)
    codex_guard.run(os.getpid(), [PYTHON, str(script)], poll_sec=0.05, child_pythonpath="user/path")
    assert (tmp_path / "seen.txt").read_text(encoding="utf-8") == "user/path"


def test_an_empty_child_pythonpath_unsets_it_for_the_child(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "guard-only")
    script = probe_script(tmp_path)
    codex_guard.run(os.getpid(), [PYTHON, str(script)], poll_sec=0.05, child_pythonpath="")
    assert (tmp_path / "seen.txt").read_text(encoding="utf-8") == "<unset>"


def test_without_a_child_pythonpath_the_child_inherits_the_guards_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "guard-only")
    script = probe_script(tmp_path)
    codex_guard.run(os.getpid(), [PYTHON, str(script)], poll_sec=0.05)
    assert (tmp_path / "seen.txt").read_text(encoding="utf-8") == "guard-only"


def test_the_guard_argv_carries_the_token_file_and_the_child_pythonpath(tmp_path):
    token = str(tmp_path / "t.txt")
    argv = session_cli.guard_argv(42, ["srv", "--x"], token, "")
    assert argv[argv.index("--") + 1:] == ["srv", "--x"]
    assert f"--token-file={token}" in argv and "--child-pythonpath=" in argv
    assert "--child-pythonpath=" not in session_cli.guard_argv(42, ["srv"], token, None)


def test_guard_environment_sets_pythonpath_for_the_guard_only_when_the_package_is_not_importable(monkeypatch):
    base = {"PATH": "p", "PYTHONPATH": "user/path"}
    monkeypatch.setattr(session_cli, "_importable_by_python", lambda: True)
    assert session_cli.guard_environment(base) == (base, None)  # importable: nothing changes

    monkeypatch.setattr(session_cli, "_importable_by_python", lambda: False)
    guard_env, child_pythonpath = session_cli.guard_environment(base)
    assert child_pythonpath == "user/path"  # the server gets the caller's own value back
    assert guard_env["PYTHONPATH"].endswith("user/path") and guard_env["PYTHONPATH"] != "user/path"
    assert base == {"PATH": "p", "PYTHONPATH": "user/path"}  # the caller's mapping is not changed

    guard_env, child_pythonpath = session_cli.guard_environment({"PATH": "p"})
    assert child_pythonpath == "" and guard_env["PYTHONPATH"]  # no PYTHONPATH before: none after


def test_the_package_probe_passes_for_this_interpreter():
    # The test venv installs the package, so sys.executable imports it with no PYTHONPATH.
    assert session_cli._importable_by_python() is True


def test_stop_guard_takes_the_guard_and_its_server_tree(tmp_path):
    child_file, grand_file = tmp_path / "child.pid", tmp_path / "grand.pid"
    guard = start_guard(["--parent", str(os.getpid()), "--", PYTHON, str(tree_script(tmp_path)),
                         str(child_file), str(grand_file)])
    try:
        child, grand = int(wait_for_file(child_file)), int(wait_for_file(grand_file))
        assert codex_guard.pid_alive(child) and codex_guard.pid_alive(grand)
        session_cli.stop_guard(guard)
        assert guard.poll() is not None
        assert wait_dead(child, 10) and wait_dead(grand, 10), "the server tree outlived its guard"
    finally:
        if guard.poll() is None:
            guard.kill()


def test_stop_guard_of_a_guard_that_already_exited_is_a_no_op():
    proc = subprocess.Popen([PYTHON, "-c", "pass"])
    proc.wait()
    session_cli.stop_guard(proc)


@POSIX_ONLY
def test_posix_the_server_leads_its_own_group_apart_from_the_guard(tmp_path):
    child_file, grand_file = tmp_path / "child.pid", tmp_path / "grand.pid"
    guard = start_guard(["--parent", str(os.getpid()), "--", PYTHON, str(tree_script(tmp_path)),
                         str(child_file), str(grand_file)])
    try:
        child = int(wait_for_file(child_file))
        assert os.getpgid(child) == child, "the server must lead its own process group"
        assert os.getpgid(child) != os.getpgid(os.getpid()), "the server shares the launcher's group"
        assert os.getpgid(child) != guard.pid
    finally:
        session_cli.stop_guard(guard)


@POSIX_ONLY
def test_posix_sigterm_stops_the_guard_and_its_server_group(tmp_path):
    child_file, grand_file = tmp_path / "child.pid", tmp_path / "grand.pid"
    guard = start_guard(["--parent", str(os.getpid()), "--", PYTHON, str(tree_script(tmp_path)),
                         str(child_file), str(grand_file)])
    try:
        child, grand = int(wait_for_file(child_file)), int(wait_for_file(grand_file))
        guard.terminate()
        assert guard.wait(timeout=10) == 0
        assert wait_dead(child, 10) and wait_dead(grand, 10)
    finally:
        if guard.poll() is None:
            guard.kill()


def test_wait_ready_sees_a_guard_that_exited_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(session_cli, "CODEX_READY_SEC", 30)
    guard = subprocess.Popen([PYTHON, "-c", "pass"])
    started = time.monotonic()
    with pytest.raises(session_cli.CliError) as caught:
        session_cli.wait_ready("ws://127.0.0.1:9", guard, str(tmp_path / "server.log"))
    assert "did not answer /readyz" in caught.value.message
    assert time.monotonic() - started < 15  # it gave up when the guard died, not at the 30 s deadline


def test_a_failed_spawn_still_removes_the_token_file(tmp_path):
    token = tmp_path / "token-3.txt"
    token.write_text("secret", encoding="utf-8")
    with pytest.raises(OSError):
        codex_guard.run(os.getpid(), [str(tmp_path / "no-such-program")], poll_sec=0.05, token_file=str(token))
    assert not token.exists()
