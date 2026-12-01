"""Wait until <peer> has a pending Bridge message, then exit (stdlib only).

Main path: long-poll GET /api/peers/<peer>/wait?handle=<h>&peek=1, which counts as the peer's
waiter on the Bridge (waiter_active) without taking the messages; the host's hooks deliver them.
Without --handle, or when the Bridge cannot be reached over HTTP, it watches the wake file
<wake-dir>/<peer>.json instead.

Exit 0: a message is waiting. 1: --timeout passed. 2: the wake file stays unreadable, or the URL answers but is not
an Agent Bridge. 3: another waiter for this peer took over, or the parent process ended. When HTTP is unreachable
the wake file is watched, and HTTP is retried after a backoff (HTTP_RETRY_MIN_SEC doubling to HTTP_RETRY_MAX_SEC).

Run as `agent-bridge-wake <peer> --handle <conversationId>` (or `python -m agent_bridge.wake_wait`).
"""
import argparse, http.client, json, os, sys, time, urllib.parse


def default_wake_dir() -> str:
    """The folder the Bridge writes wake files to: <dir of AGENT_BRIDGE_DB>/wake (same rule as config.load_settings)."""
    from agent_bridge.config import default_db_path
    return os.path.join(os.path.dirname(os.environ.get("AGENT_BRIDGE_DB") or default_db_path()), "wake")


def parent_alive(ppid: int) -> bool:
    """Whether the process that started us still runs, so a closed host leaves no orphan waiter."""
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x00100000, False, ppid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: it has exited
        finally:
            kernel.CloseHandle(handle)
    return os.getppid() == ppid


def host_pid() -> int:
    """The pid to watch: our parent, or its parent when the parent is a console-script launcher
    (agent-bridge-wake.exe from pip/pipx lives exactly as long as we do)."""
    ppid = os.getppid()
    if os.name != "nt":
        return ppid
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return ppid
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = kernel.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.th32ProcessID == ppid:
                if entry.szExeFile.lower().startswith("agent-bridge-wake"):
                    return entry.th32ParentProcessID
                return ppid
            ok = kernel.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snap)
    return ppid


HTTP_RETRY_MIN_SEC = 1.0  # after HTTP fails: the wake file is watched, and HTTP is tried again after this backoff
HTTP_RETRY_MAX_SEC = 30.0
CONNECT_TIMEOUT_SEC = 5.0


class NotABridge(Exception):
    """The server at the URL answered, but not with the Bridge's JSON."""


def poll_http(url, peer, handle, timeout):
    """One /wait round: 'pending', 'superseded', 'timeout', or None when the server cannot be reached or answers with
    a Bridge error status. Raises NotABridge when the answer is not the Bridge's JSON."""
    parts = urllib.parse.urlsplit(url.rstrip("/"))
    query = urllib.parse.urlencode({"handle": handle, "timeout": timeout, "peek": 1})
    try:
        # A short connect, so a blackholed address does not hold the wake-file watch; the long poll gets the read time.
        conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=CONNECT_TIMEOUT_SEC)
        conn.connect()
        conn.sock.settimeout(timeout + 15)
        conn.request("GET", f"{parts.path}/api/peers/{urllib.parse.quote(peer, safe='')}/wait?{query}")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
    except (OSError, http.client.HTTPException):
        return None
    if resp.status >= 500:  # the server is failing, whatever it sent: retry later
        return None
    try:
        data = json.loads(body)
    except ValueError:
        raise NotABridge("the answer is not JSON") from None
    if not isinstance(data, dict):
        raise NotABridge("the answer is not a JSON object")
    if resp.status == 200 and "status" in data:
        return data["status"]
    if resp.status == 200 or "error" not in data:  # a 200 without status, or an error without the Bridge's shape
        raise NotABridge("the answer has none of the Bridge's fields")
    return None  # the Bridge answered with an error (e.g. no such peer yet): retry later


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("peer")
    parser.add_argument("--handle", help="the session's conversationId; enables the Bridge waiter")
    parser.add_argument("--url", default=os.environ.get("AGENT_BRIDGE_URL") or "http://127.0.0.1:7788")
    parser.add_argument("--timeout", type=float, default=0.0, help="give up after this many seconds (0: never)")
    parser.add_argument("--wake-dir", default=default_wake_dir())
    args = parser.parse_args()
    if any(ch in args.peer for ch in '\\/:*?"<>|') or args.peer in ("", ".", ".."):
        parser.error(f"not a usable peer name: {args.peer!r}")
    ppid = host_pid()
    end = time.monotonic() + args.timeout if args.timeout > 0 else None
    path, base, denied, use_http = os.path.join(args.wake_dir, args.peer + ".json"), None, 0, bool(args.handle)
    retry_at, backoff = 0.0, HTTP_RETRY_MIN_SEC  # while HTTP is off: when to try it again, and how long after that
    while True:
        if not parent_alive(ppid):
            line, code = "agent-bridge: parent process ended", 3
            break
        if end is not None and time.monotonic() >= end:
            line, code = f"agent-bridge: no new message within {args.timeout:g}s", 1
            break
        if args.handle and (use_http or time.monotonic() >= retry_at):
            try:
                status = poll_http(args.url, args.peer, args.handle, 20)
            except NotABridge as exc:
                line, code = (f"agent-bridge: {args.url} is not an Agent Bridge ({exc}). Check AGENT_BRIDGE_URL "
                              "or --url, or open that address in a browser and look for the Bridge page."), 2
                break
            if status == "pending":
                line, code = f"agent-bridge: new message for {args.peer}", 0
                break
            if status == "superseded":
                line, code = "agent-bridge: superseded by a newer waiter for this peer; nothing to do", 3
                break
            if status is None:  # unreachable (e.g. a sandbox): watch the wake file, and try HTTP again after a backoff
                use_http = False
                retry_at = time.monotonic() + backoff
                backoff = min(backoff * 2, HTTP_RETRY_MAX_SEC)
            else:  # the Bridge answered (a poll that timed out is fine too)
                use_http, backoff = True, HTTP_RETRY_MIN_SEC
            continue
        try:  # a missing file is seq 0; an unreadable one (mid-replace) is retried on the next poll
            with open(path, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            seq, last, denied = int(data["seq"]), str(data.get("last_message_id", "")), 0
        except FileNotFoundError:
            seq, last, denied = 0, "", 0
        except PermissionError:  # can be refused for a moment mid-replace; three in a row means no access
            seq, denied = None, denied + 1
            if denied == 3:
                line, code = f"agent-bridge: cannot read {path}: permission denied", 2
                break
        except (OSError, ValueError, KeyError, TypeError):
            seq, denied = None, 0
        if seq is not None and base is None:
            base = seq
        elif seq is not None and seq > base:
            line, code = f"agent-bridge: new message for {args.peer} (seq {seq}, last {last})", 0
            break
        time.sleep(0.5)
    sys.stdout.buffer.write((line + "\n").encode("utf-8"))  # "\n", not CRLF
    return code


if __name__ == "__main__":
    sys.exit(main())
