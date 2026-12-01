"""Ties a Codex app-server to the launcher that started it (`agent-bridge-session codex`).

    python -m agent_bridge.codex_guard --parent <launcher pid> -- <server argv>

The guard starts the server as its child and polls the launcher's pid every POLL_SEC seconds. When the launcher is
gone (its window was closed, or it was killed), the server's process tree is killed; when the server exits first,
the guard exits with the server's exit code. Stdlib only. Windows: taskkill /T for the tree, OpenProcess for pid
liveness. POSIX: the guard and its server share one process group, which kill_tree signals.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time

POLL_SEC = 2.0
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def pid_alive(pid: int) -> bool:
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
    return True


def kill_tree(pid: int) -> None:
    """Kill a process and everything under it. A process that is already gone is not an error."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15,
                       creationflags=CREATE_NO_WINDOW)
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run(parent: int, child_argv: list[str], poll_sec: float = POLL_SEC) -> int:
    kwargs = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}
    child = subprocess.Popen(child_argv, **kwargs)
    while True:
        code = child.poll()
        if code is not None:
            return code
        if not pid_alive(parent):
            kill_tree(child.pid)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            return 0
        time.sleep(poll_sec)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codex_guard", description="Kill a child process tree when its parent dies.")
    parser.add_argument("--parent", type=int, required=True, help="pid of the process that must outlive the child")
    parser.add_argument("child", nargs=argparse.REMAINDER, help="-- followed by the child's argv")
    args = parser.parse_args(argv)
    child = args.child[1:] if args.child[:1] == ["--"] else args.child
    if not child:
        parser.error("no child command after --")
    return run(args.parent, child)


if __name__ == "__main__":
    sys.exit(main())
