"""codex_guard: the child dies with its parent, the guard passes the child's exit code through, and kill_tree takes
the whole tree. Real processes: a fake parent (a sleeping Python process), a fake child that records its pid."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_bridge import codex_guard

PYTHON = sys.executable
ROOT = Path(__file__).resolve().parents[1]
SRC = str(ROOT / "src")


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


def child_script(tmp_path: Path) -> Path:
    """A child that records its pid and sleeps; it also starts a grandchild that records its pid."""
    script = tmp_path / "child.py"
    script.write_text(
        "import os, subprocess, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        "open(sys.argv[2], 'w').write(str(grand.pid))\n"
        "time.sleep(300)\n",
        encoding="utf-8")
    return script


def guard_env() -> dict:
    return {**os.environ, "PYTHONPATH": SRC}


def test_the_child_tree_dies_with_its_parent_and_the_guard_exits(tmp_path):
    parent = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(300)"])
    child_pid_file, grand_pid_file = tmp_path / "child.pid", tmp_path / "grand.pid"
    guard = subprocess.Popen(
        [PYTHON, "-m", "agent_bridge.codex_guard", "--parent", str(parent.pid), "--",
         PYTHON, str(child_script(tmp_path)), str(child_pid_file), str(grand_pid_file)],
        env=guard_env(), start_new_session=os.name != "nt")
    try:
        child, grand = int(wait_for_file(child_pid_file)), int(wait_for_file(grand_pid_file))
        assert codex_guard.pid_alive(child) and codex_guard.pid_alive(grand)
        parent.kill()  # the launcher is gone
        parent.wait(timeout=10)
        # The guard polls every POLL_SEC (2 s) and then kills the tree.
        assert wait_dead(child, 2 * codex_guard.POLL_SEC + 6), "the child outlived its parent"
        assert wait_dead(grand, 2 * codex_guard.POLL_SEC + 6), "the grandchild outlived its parent"
        assert guard.wait(timeout=10) == 0
    finally:
        for proc in (parent, guard):
            if proc.poll() is None:
                proc.kill()


def test_the_guard_exits_with_the_childs_exit_code_when_the_child_finishes_first(tmp_path):
    code = codex_guard.run(os.getpid(), [PYTHON, "-c", "import sys; sys.exit(3)"], poll_sec=0.05)
    assert code == 3


def test_kill_tree_takes_a_process_and_its_children(tmp_path):
    child_pid_file, grand_pid_file = tmp_path / "child.pid", tmp_path / "grand.pid"
    # POSIX: kill_tree signals the process group, so the process must lead its own session (as the guard does).
    proc = subprocess.Popen([PYTHON, str(child_script(tmp_path)), str(child_pid_file), str(grand_pid_file)],
                            start_new_session=os.name != "nt")
    try:
        child, grand = int(wait_for_file(child_pid_file)), int(wait_for_file(grand_pid_file))
        codex_guard.kill_tree(proc.pid)
        proc.wait(10)  # reap our own child; the grandchild is reparented to init, which reaps it
        assert wait_dead(child, 10) and wait_dead(grand, 10)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_kill_tree_of_a_gone_process_is_not_an_error(tmp_path):
    proc = subprocess.Popen([PYTHON, "-c", "pass"])
    proc.wait()
    codex_guard.kill_tree(proc.pid)  # nothing to kill: no exception


@pytest.mark.skipif(os.name != "nt", reason="pid liveness through OpenProcess is Windows-specific")
def test_pid_alive_sees_a_finished_process_as_gone():
    proc = subprocess.Popen([PYTHON, "-c", "pass"])
    proc.wait()
    assert codex_guard.pid_alive(proc.pid) is False
    assert codex_guard.pid_alive(os.getpid()) is True
