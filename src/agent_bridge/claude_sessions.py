"""Read-only scanner for Claude Code's native session registry.

Each account directory has a `sessions` folder with one `<pid>.json` per running
Claude process. Only files named `<digits>.json` are opened (anything else in that
folder, such as `*.key` credentials, is never touched), only whitelisted fields are
returned, and `alive` compares the live process creation time with `procStart` (on POSIX
only the pid's existence is checked).
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable

WHITELIST = ("pid", "sessionId", "cwd", "name", "status", "kind", "version", "startedAt", "updatedAt")
_SESSION_FILE = re.compile(r"[0-9]+\.json")
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x00000102
_win32_api: tuple[Any, Any, Any] | None = None
# scan() is called on the event loop by every wait, registration and listing: its result is kept this many seconds
# (0 turns the cache off). A session that starts or ends is seen within that time, which the Bridge tolerates: it
# only refines busy/idle and reports exited processes, and its other signals (waiters, last_seen_at) are live.
CACHE_SEC = 1.5
_monotonic = time.monotonic
_cache: dict[tuple[str, ...], tuple[float, list[dict]]] = {}


def _win32() -> tuple[Any, Any, Any]:
    """(kernel32, ctypes, wintypes), loaded on first use so this module imports anywhere."""
    global _win32_api
    if _win32_api is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        _win32_api = (kernel32, ctypes, wintypes)
    return _win32_api


START_UNKNOWN = -1  # POSIX answer for a live pid: existence is checked, the start time is not read


def _posix_alive(pid: int, kill: Callable[[int, int], object] = os.kill) -> bool:
    """Existence check with signal 0, which sends nothing. Only used when os.name != "nt": there
    signal 0 is CTRL_C_EVENT, so process_creation_filetime never reaches this on Windows."""
    try:
        kill(pid, 0)
    except PermissionError:  # the pid exists but belongs to another user
        return True
    except (OSError, OverflowError):  # ProcessLookupError, or a pid the OS cannot represent: gone
        return False
    return True


def process_creation_filetime(pid: int) -> int | None:
    """Creation time of `pid` as a FILETIME integer on Windows; None when the process cannot be
    opened or has exited. An exited process object stays open while any handle to it exists, and
    GetProcessTimes still answers for it, so the exit has to be checked explicitly. On POSIX a live
    pid answers START_UNKNOWN (see _posix_alive)."""
    if os.name != "nt":
        return START_UNKNOWN if _posix_alive(pid) else None
    kernel32, ctypes, wintypes = _win32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        return None
    try:
        # Timeout 0: WAIT_TIMEOUT while the process runs, WAIT_OBJECT_0 once it has exited (or failure).
        if kernel32.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
            return None
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        ok = kernel32.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        )
        return (created.dwHighDateTime << 32 | created.dwLowDateTime) if ok else None
    finally:
        kernel32.CloseHandle(handle)


def _is_alive(data: dict[str, Any], probe: Callable[[int], int | None]) -> bool:
    pid = data.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= 0xFFFFFFFF:
        return False
    created = probe(pid)
    if created is None:
        return False
    proc_start = data.get("procStart")
    if proc_start is None or created == START_UNKNOWN:  # no start time recorded, or POSIX: the pid existing is all we can check
        return True
    return str(created) == str(proc_start)  # pids get reused; a different start time means a different process


def scan(dirs: list[str], creation_filetime: Callable[[int], int | None] | None = None) -> list[dict]:
    """One row per readable `<digits>.json` across the account dirs, whitelisted fields
    plus `account_dir` and `alive`. Rows with alive=False are returned too. Account dirs
    whose `sessions` folder resolves to the same real path are scanned once.
    `creation_filetime` replaces the Windows probe (tests inject one); such a call is never cached. Otherwise
    the result of the same `dirs` is reused for CACHE_SEC seconds (callers get copies of the rows)."""
    key = tuple(dirs)
    if creation_filetime is None and CACHE_SEC > 0:
        hit = _cache.get(key)
        if hit is not None and 0 <= _monotonic() - hit[0] < CACHE_SEC:
            return [dict(row) for row in hit[1]]
    rows = _scan(dirs, creation_filetime if creation_filetime is not None else process_creation_filetime)
    if creation_filetime is None and CACHE_SEC > 0:
        _cache[key] = (_monotonic(), [dict(row) for row in rows])
    return rows


def clear_cache() -> None:
    _cache.clear()


def _scan(dirs: list[str], probe: Callable[[int], int | None]) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    for account_dir in dirs:
        sessions_dir = os.path.join(account_dir, "sessions")
        key = os.path.normcase(os.path.realpath(sessions_dir))
        if key in seen:
            continue
        seen.add(key)
        try:
            names = sorted(os.listdir(sessions_dir))
        except OSError:
            continue
        for name in names:
            if not _SESSION_FILE.fullmatch(name):
                continue
            try:
                with open(os.path.join(sessions_dir, name), encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):  # half-written or unreadable: skip
                continue
            if not isinstance(data, dict):
                continue
            row = {field: data.get(field) for field in WHITELIST}
            row["account_dir"] = account_dir
            row["alive"] = _is_alive(data, probe)
            rows.append(row)
    return rows
