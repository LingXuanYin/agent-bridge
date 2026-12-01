"""Ties a Codex app-server to the launcher that started it (`agent-bridge-session codex`).

    python -m agent_bridge.codex_guard --parent <launcher pid> [--token-file F] [--child-pythonpath P] -- <server argv>

The guard starts the server as its child and polls the launcher's pid every POLL_SEC seconds. When the launcher is
gone (its window was closed, or it was killed), the server's process tree is killed and the token file is removed;
when the server exits first, the guard exits with the server's exit code. SIGTERM (POSIX; the launcher sends it when
the TUI exits) stops the server the same way. Stdlib only. Windows: taskkill /T for the tree, OpenProcess for pid
liveness. POSIX: the guard and its server each lead their own session (start_new_session), so a group kill reaches
the server's tree and never the guard's or the launcher's group.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import subprocess
import sys
import time

POLL_SEC = 2.0
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
STOP_WAIT_SEC = 5


def pid_alive(pid: int) -> bool:
    """Whether a process with this pid runs. On Linux a zombie (exited, not yet reaped) counts as gone; on other
    POSIX systems it still counts as alive, so a parent that started the process should ask its Popen.poll()."""
    if os.name == "nt":
        import ctypes  # Windows only
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # POSIX only: on Windows os.kill would terminate the process
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:  # Linux: the state letter follows the ")" of the name
            return stat.read().rsplit(b")", 1)[1].split()[0] != b"Z"
    except (OSError, IndexError):
        return True


def kill_tree(pid: int) -> None:
    """Kill a process and everything under it. A process that is already gone is not an error.
    POSIX: `pid` must lead its own session (the guard and the server are both started that way), so its process
    group is exactly its tree."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15,
                       creationflags=CREATE_NO_WINDOW)
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class Terminated(Exception):
    """Raised by the SIGTERM handler so run() unwinds and stops its child."""


def _on_sigterm(signum, frame) -> None:
    raise Terminated()


def child_env(pythonpath: str | None) -> dict[str, str] | None:
    """The server's environment: None inherits ours. `pythonpath` is what PYTHONPATH must be for the server ("" means
    unset), so the guard's own PYTHONPATH (set only to import this module) does not reach the server."""
    if pythonpath is None:
        return None
    env = dict(os.environ)
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    else:
        env.pop("PYTHONPATH", None)
    return env


def _stop(child: subprocess.Popen) -> None:
    kill_tree(child.pid)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=STOP_WAIT_SEC)


def run(parent: int, child_argv: list[str], poll_sec: float = POLL_SEC, token_file: str | None = None,
        child_pythonpath: str | None = None) -> int:
    previous = None
    child: subprocess.Popen | None = None
    try:  # everything from here on, the spawn included, leaves the token file removed
        if os.name == "nt":
            child = subprocess.Popen(child_argv, env=child_env(child_pythonpath), creationflags=CREATE_NO_WINDOW)
        else:
            previous = signal.signal(signal.SIGTERM, _on_sigterm)  # installed before the child can exist
            child = subprocess.Popen(child_argv, env=child_env(child_pythonpath), start_new_session=True)
        while True:
            code = child.poll()
            if code is not None:
                return code
            if not pid_alive(parent):
                _stop(child)
                return 0
            time.sleep(poll_sec)
    except Terminated:
        if child is not None:
            if previous is not None:  # a second SIGTERM must not cut the teardown short
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            _stop(child)
        return 0
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        if token_file:
            with contextlib.suppress(OSError):
                os.remove(token_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex_guard", description="Kill a child process tree when its parent dies.")
    parser.add_argument("--parent", type=int, required=True, help="pid of the process that must outlive the child")
    parser.add_argument("--token-file", help="removed when the guard ends, so no token outlives its server")
    parser.add_argument("--child-pythonpath", help="PYTHONPATH for the child; an empty value unsets it")
    parser.add_argument("child", nargs=argparse.REMAINDER, help="-- followed by the child's argv")
    args = parser.parse_args(argv)
    child = args.child[1:] if args.child[:1] == ["--"] else args.child
    if not child:
        parser.error("no child command after --")
    return run(args.parent, child, token_file=args.token_file, child_pythonpath=args.child_pythonpath)


if __name__ == "__main__":
    sys.exit(main())
