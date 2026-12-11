"""`agent-bridge-session`: open a new, visible session that joins the Agent Bridge.

Claude Code and Codex sessions are started in a Windows Terminal window by this script; Antigravity App and
DeepSeek Harness sessions are opened by the Bridge itself (`start` only asks it and prints the answer).
`codex` runs Codex in the current terminal attached to a launcher-owned app-server, so the Bridge can push
messages into it while it is idle (see integrations/codex/README.md).

Run by an agent (or a person) in its own shell. `start` refuses a name that is online, sends the task
as a Bridge message from the opener (it waits as pending until the new session registers), records the
launch in the Bridge's launch ledger, starts the session in a new Windows Terminal window with a cleaned
environment, and waits for the session to register. `list` prints the ledger. The rules this follows are
in docs/adr/0002-session-launch-and-relay-boundaries.md and skills/agent-bridge-sessions/SKILL.md.

Exit codes: 0 registered, 2 bad input / Bridge unreachable / launch failed, 3 name already online,
4 the session process is alive but did not register in time, 5 the session process never started or exited
before registering (usually a non-elevated caller with a Windows Terminal profile set to `elevate: true`).
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import locale
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_bridge.codex_guard import kill_tree

DEFAULT_URL = "http://127.0.0.1:7788"
URL_ENV = "AGENT_BRIDGE_URL"
CODEX_BIN_ENV = "AGENT_BRIDGE_CODEX_BIN"
# Codex launcher (`codex` subcommand): the app-server it starts and the variables it hands to Codex and its hooks.
# codex_push.py reads the same names on the Bridge side (TOKEN_ENV there, the same string).
CODEX_STATE_ENV = "AGENT_BRIDGE_CODEX_STATE_DIR"  # overrides ~/.agent-bridge/codex (tests, a second Bridge)
CODEX_REMOTE_ENV = "AGENT_BRIDGE_CODEX_REMOTE"
CODEX_TOKEN_FILE_ENV = "AGENT_BRIDGE_CODEX_TOKEN_FILE"
CODEX_TOKEN_ENV = "AGENT_BRIDGE_CODEX_TOKEN"
CODEX_READY_SEC = 15
STOP_WAIT_SEC = 10  # how long a stopped guard gets to stop its server before it is killed outright
PEER_ENV = "AGENT_BRIDGE_PEER"
RUNTIMES = ("claude", "codex", "antigravity", "dsh")
RUNTIME_ALIASES = {"agy": "antigravity"}
BRIDGE_OPENED_RUNTIMES = ("antigravity", "dsh")  # the Bridge opens these; no window, no wait here
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_ONLINE = 3
EXIT_TIMEOUT = 4
EXIT_FAILED = 5
START_GRACE_SEC = 15.0  # how long a cold Windows Terminal start may take to show the session process
ALIVE_CHECK_SEC = 2.5  # the process query is slow (a PowerShell start); ask this often at most
ALIVE_QUERY_TIMEOUT = 20
POLL_SECONDS = 1.0
REQUEST_TIMEOUT = 10
# The Bridge answers a Bridge-opened launch only after the host has answered (dsh: up to 30 s), so it gets more.
LAUNCH_REQUEST_TIMEOUT = 40

# Variables that make a child believe it is the opener's own child session, so it would never register.
# Compared case-insensitively.
DROPPED_ENV = frozenset({
    "AI_AGENT", "CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_EFFORT", "CLAUDE_PID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
})
UNSAFE_NAME_CHARS = frozenset('\\/:*?"<>|')
WINDOWS_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)
PERSISTENT_ENV_KEYS = (
    ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ("HKEY_CURRENT_USER", "Environment"),
)


class CliError(Exception):
    def __init__(self, code: int, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status  # HTTP status when the Bridge answered with an error


def _windows() -> bool:
    return sys.platform == "win32"


# Runtime text in English or Chinese (see lang()).
TEXT = {
    "en": {"opening": "[agent-bridge] This session was opened by {opener} through Agent Bridge. The task is in the attached Bridge message."},
    "zh": {"opening": "[agent-bridge] 本会话由 {opener} 经 Agent Bridge 开启；任务见随附的 Bridge 消息。"},
}


def lang() -> str:
    """"zh" or "en": AGENT_BRIDGE_LANG when set (starts with zh or en, regional forms like zh-CN accepted; any other value falls through), else the OS
    locale (zh when it starts with zh, on Windows also LANG_CHINESE as the UI language). Never raises."""
    value = os.environ.get("AGENT_BRIDGE_LANG", "").strip().lower()
    if value.startswith("zh"):
        return "zh"
    if value.startswith("en"):
        return "en"
    try:
        name = locale.getlocale()[0] or ""
    except Exception:
        name = ""
    if name.lower().startswith("zh"):
        return "zh"
    ui = _windows_ui_language()
    return "zh" if ui is not None and (ui & 0x3FF) == 0x04 else "en"  # 0x04 = primary language id of Chinese


def _windows_ui_language():
    """The Windows UI language id (LANGID), or None off Windows or when it cannot be read."""
    if os.name != "nt":
        return None
    try:
        import ctypes  # only on this fallback path
        return ctypes.windll.kernel32.GetUserDefaultUILanguage()
    except Exception:
        return None


def opening_line(opener: str) -> str:
    return TEXT[lang()]["opening"].format(opener=opener)


def check_peer_name(name: str) -> str:
    """Mirrors the Bridge's peer-name rule, plus the Windows device names the Bridge also refuses."""
    if not name or not name.strip() or name in (".", ".."):
        raise CliError(EXIT_USAGE, f"--name {name!r} is not a usable peer name")
    if any(ch in UNSAFE_NAME_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise CliError(EXIT_USAGE, f"--name {name!r} contains characters that are not allowed in a peer name")
    if name.startswith("-") or ";" in name:  # an option to claude/wt, or wt's command separator
        raise CliError(EXIT_USAGE, f"--name {name!r} may not start with '-' or contain ';'")
    if name.split(".", 1)[0].strip(" ").upper() in WINDOWS_DEVICE_NAMES:
        raise CliError(EXIT_USAGE, f"--name {name!r} is a reserved Windows device name")
    return name


def resolve_url(url: str | None) -> str:
    return url or os.environ.get(URL_ENV) or DEFAULT_URL


class BridgeClient:
    """Plain http.client to the Bridge. http.client never uses proxy settings."""

    def __init__(self, base_url: str) -> None:
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise CliError(EXIT_USAGE, f"not an Agent Bridge URL: {base_url!r}")
        self.base_url = base_url
        self._scheme = parts.scheme
        self._host = parts.hostname
        self._port = parts.port

    def call(self, method: str, path: str, body: Mapping[str, Any] | None = None,
             timeout: float = REQUEST_TIMEOUT) -> Any:
        conn_class = http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
        conn = conn_class(self._host, self._port, timeout=timeout)
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise CliError(
                EXIT_USAGE,
                f"Agent Bridge is not reachable at {self.base_url} ({exc.__class__.__name__}). "
                "Start the Bridge or pass --url.",
            ) from None
        finally:
            conn.close()
        not_bridge = (f"{self.base_url} answered {status} to {method} {path} without the Agent Bridge's JSON; "
                      "is it an Agent Bridge? Check AGENT_BRIDGE_URL or --url.")
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            raise CliError(EXIT_USAGE, not_bridge) from None
        if status >= 400:
            if not isinstance(parsed, dict) or "error" not in parsed:
                raise CliError(EXIT_USAGE, not_bridge, status=status)
            detail = str(parsed["error"]) + (f": {parsed['detail']}" if parsed.get("detail") else "")
            raise CliError(EXIT_USAGE, f"Agent Bridge answered {status} to {method} {path}: {detail}",
                           status=status)
        return parsed


def bridge_field(bridge: BridgeClient, data: Any, key: str) -> Any:
    """A field of a Bridge answer. A server that answers with JSON lacking it is not an Agent Bridge: a plain error."""
    if not isinstance(data, dict) or key not in data:
        raise CliError(EXIT_USAGE, f"{bridge.base_url} answered without the Agent Bridge field {key!r}; is it an "
                                   "Agent Bridge? Check AGENT_BRIDGE_URL or --url.")
    return data[key]


def find_peer(bridge: BridgeClient, name: str) -> dict | None:
    for row in bridge_field(bridge, bridge.call("GET", "/api/peers"), "peers"):
        if row.get("peer") == name:
            return row
    return None


def persistent_env() -> dict[str, str]:
    """Variables from the machine and user registry environment, user wins. Empty off Windows.
    Claude Code strips its login token from tool subprocesses, so the new session needs these."""
    if not _windows():
        return {}
    import winreg  # Windows only

    found: dict[str, tuple[str, str]] = {}  # upper-case name -> (name, value)
    for hive_name, subkey in PERSISTENT_ENV_KEYS:
        try:
            key = winreg.OpenKey(getattr(winreg, hive_name), subkey)
        except OSError:
            continue
        with key:
            index = 0
            while True:
                try:
                    name, value, kind = winreg.EnumValue(key, index)
                except OSError:  # no more values
                    break
                index += 1
                if kind == winreg.REG_EXPAND_SZ:
                    value = winreg.ExpandEnvironmentStrings(value)
                elif kind != winreg.REG_SZ:
                    continue
                if name:
                    found[name.upper()] = (name, value)
    return dict(found.values())


def build_env(base: Mapping[str, str], peer: str, persistent: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child environment: `base` minus the opener's session variables, plus any persistent variable
    `base` lacks (never a dropped one), plus the peer name. Values are never printed."""
    dropped = {name.upper() for name in DROPPED_ENV} | {PEER_ENV}
    env = {key: value for key, value in base.items() if key.upper() not in dropped}
    present = {key.upper() for key in env}
    for key, value in (persistent or {}).items():
        if key.upper() not in present and key.upper() not in dropped:
            env[key] = value
            present.add(key.upper())
    env[PEER_ENV] = peer
    return env


def build_session_command(runtime: str, name: str, cwd: str, *, opener: str, model: str | None,
                          effort: str | None, permission_mode: str | None, codex_bin: str,
                          codex_args: list[str]) -> list[str]:
    if runtime == "claude":
        command = ["claude", "-n", name]
        if model is not None:
            command += ["--model", model]
        if effort is not None:
            command += ["--effort", effort]
        if permission_mode is not None:
            command += ["--permission-mode", permission_mode]
        return command
    # The launcher runs Codex attached to its app-server; the window runs the same launcher as this script.
    command = [sys.executable, "-m", "agent_bridge.session_cli", "codex", "--codex", codex_bin, "--name", name,
               "--", "-C", cwd]
    if model is not None:
        command += ["-m", model]
    if effort is not None:
        command += ["-c", f'model_reasoning_effort="{effort}"']
    command += list(codex_args)
    command.append(opening_line(opener))  # Codex creates its session only on a first prompt
    return command


def window_argv(name: str, cwd: str, command: list[str]) -> list[str]:
    # wt splits its own command line at ';' (its subcommand separator) unless it is escaped.
    return [arg.replace(";", "\\;") for arg in ["wt", "-w", "new", "--title", name, "-d", cwd, *command]]


def windows_terminal_found() -> bool:
    """Whether `wt` (Windows Terminal) is on PATH. Tests replace this."""
    return shutil.which("wt") is not None


def start_window(argv: list[str], env: Mapping[str, str]) -> None:
    """The one place a session process is started. Tests replace this."""
    subprocess.Popen(argv, env=dict(env))  # no shell


def claude_pid(name: str, handle: str | None, env: Mapping[str, str]) -> int | None:
    """pid of the Claude Code session that registered as `name`, from the sessions/*.json records of the
    account folder the child runs with (CLAUDE_CONFIG_DIR in the built env). A record whose sessionId is
    the registered handle wins; otherwise the newest record with that name (a reused name can leave old files)."""
    root = env.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    try:
        files = list((Path(root) / "sessions").glob("*.json"))
    except OSError:
        return None

    def newest(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    fallback: int | None = None
    for path in sorted(files, key=newest, reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not (isinstance(record, dict) and record.get("name") == name and isinstance(record.get("pid"), int)):
            continue
        if handle is not None and record.get("sessionId") == handle:
            return record["pid"]
        if fallback is None:
            fallback = record["pid"]
    return fallback


def registration_marker(row: dict | None) -> tuple[Any, Any] | None:
    """(last_seen_at, handle) of a peer row. Timestamps have one-second resolution, so the handle is
    part of the marker: a re-registration within the same second under a new handle still counts."""
    return None if row is None else (row.get("last_seen_at"), row.get("handle"))


def cmdline_matches_session(runtime: str, name: str, cmdline: str) -> bool:
    """Whether a process command line is the session process of `runtime` named `name` (never `start` itself)."""
    if "session_cli start" in cmdline or "agent-bridge-session start" in cmdline:
        return False
    quoted = re.escape(name)
    if runtime == "claude":  # build_session_command: claude -n NAME ...
        return re.search(rf'(?<!\S)-n\s+"?{quoted}"?(?!\S)', cmdline) is not None
    if runtime == "codex":  # python -m agent_bridge.session_cli codex ... --name NAME
        return ("agent_bridge.session_cli codex" in cmdline
                and re.search(rf'(?<!\S)--name\s+"?{quoted}"?(?!\S)', cmdline) is not None)
    return False


def session_process_alive(runtime: str, name: str) -> bool | None:
    """Whether a process of the session started for `name` exists; None when that cannot be told (not Windows, the
    query failed). One PowerShell CIM query. Tests replace this."""
    if not _windows():
        return None
    script = 'Get-CimInstance Win32_Process | ForEach-Object { "$($_.ProcessId)`t$($_.CommandLine)" }'
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                              capture_output=True, timeout=ALIVE_QUERY_TIMEOUT, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    own = str(os.getpid())
    for line in done.stdout.splitlines():
        pid, _, cmdline = line.partition("\t")
        if pid.strip() != own and cmdline_matches_session(runtime, name, cmdline):
            return True
    return False


class SessionGone(Exception):
    """The session process never appeared, or died before it registered."""

    def __init__(self, exited: bool) -> None:
        super().__init__("exited" if exited else "never started")
        self.exited = exited


def wait_for_registration(bridge: BridgeClient, name: str, seen_before: tuple[Any, Any] | None,
                          wait: float, runtime: str | None = None) -> dict | None:
    """The peer row once it is online with a registration newer than `seen_before`; None on timeout. With `runtime`,
    also watches the session process (when session_process_alive can tell): raises SessionGone when none appears
    within START_GRACE_SEC or the one seen is gone before registration."""
    began = time.monotonic()
    deadline = began + wait
    next_check = began
    watching = runtime is not None
    seen_alive = False
    while True:
        row = find_peer(bridge, name)
        if row is not None and row.get("status") != "offline" and registration_marker(row) != seen_before:
            return row
        now = time.monotonic()
        if watching and now >= next_check:
            alive = session_process_alive(runtime, name)
            next_check = time.monotonic() + ALIVE_CHECK_SEC
            if alive is None:
                watching = False
            elif alive:
                seen_alive = True
            elif seen_alive or now - began >= START_GRACE_SEC:
                raise SessionGone(exited=seen_alive)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(POLL_SECONDS, remaining))


def canonical_runtime(value: str) -> str:
    return RUNTIME_ALIASES.get(value, value)


def start_bridge_opened(args: argparse.Namespace, name: str, cwd: str, opener: str) -> int:
    """The Bridge opens the session (Antigravity App conversation, or a session in a running dsh), registers
    the peer and sends the task itself. No window, no environment and no wait here. Codex/Claude-only options
    (--effort, --permission-mode, --codex-*) do not apply and are ignored."""
    bridge = BridgeClient(resolve_url(args.url))
    body: dict[str, Any] = {"opened_by": opener, "peer": name, "cwd": cwd}
    if args.task is not None:
        body["task"] = args.task
    if args.model is not None:
        body["model"] = args.model
    try:
        launch = bridge.call("POST", f"/api/launches/{args.runtime}", body, timeout=LAUNCH_REQUEST_TIMEOUT)
    except CliError as exc:
        if exc.status == 409:  # peer_online
            raise CliError(EXIT_ONLINE, exc.message) from None
        raise
    print(json.dumps({
        "launch_id": bridge_field(bridge, launch, "id"), "peer": launch.get("peer", name),
        "runtime": launch.get("runtime", args.runtime),
        "handle": launch.get("handle"), "pid": launch.get("pid"), "registered": True,
        "task_message_id": launch.get("task_message_id"),
    }))
    return EXIT_OK


def start(args: argparse.Namespace) -> int:
    name = check_peer_name(args.name)
    cwd = os.path.abspath(args.cwd)
    if not os.path.isdir(cwd):
        raise CliError(EXIT_USAGE, f"--cwd {args.cwd!r} is not an existing directory")
    if args.task is not None and not args.sender:
        raise CliError(EXIT_USAGE, "--task needs --from: the task is sent as a Bridge message from that Peer")
    if args.sender:  # checked before anything is sent, so a refused opener leaves no queued task behind
        check_peer_name(args.sender)
    opener = args.sender or "human"
    if args.runtime in BRIDGE_OPENED_RUNTIMES:
        return start_bridge_opened(args, name, cwd, opener)
    if args.wait < 0:
        raise CliError(EXIT_USAGE, "--wait must not be negative")
    codex_bin = args.codex_bin or os.environ.get(CODEX_BIN_ENV) or "codex"
    command = build_session_command(
        args.runtime, name, cwd, opener=opener, model=args.model, effort=args.effort,
        permission_mode=args.permission_mode, codex_bin=codex_bin, codex_args=args.codex_args)
    if not _windows():
        raise CliError(
            EXIT_USAGE,
            "agent-bridge-session starts sessions in Windows Terminal only for now. "
            "On this system run the session yourself:\n" + shlex.join(command),
        )
    if not windows_terminal_found():  # before anything is sent or recorded
        raise CliError(EXIT_USAGE, "Windows Terminal (wt) was not found on PATH. Install Windows Terminal "
                                   "(winget install Microsoft.WindowsTerminal, or from the Microsoft Store) "
                                   "and run this again.")

    bridge = BridgeClient(resolve_url(args.url))
    existing = find_peer(bridge, name)
    if existing is not None and existing.get("status") != "offline":
        raise CliError(
            EXIT_ONLINE,
            f"peer {name!r} is already online (status {existing.get('status')}); "
            "message it with send_message instead of opening a new session for it.",
        )
    seen_before = registration_marker(existing)

    # The task is sent once the session has registered (below): the Bridge refuses a message to a name nobody holds.
    task_id = None
    fields: dict[str, Any] = {"opened_by": opener, "runtime": args.runtime, "peer": name, "cwd": cwd}
    launch_id = bridge_field(bridge, bridge.call("POST", "/api/launches", fields), "id")
    launch_path = f"/api/launches/{urllib.parse.quote(str(launch_id), safe='')}"

    env = build_env(os.environ, name, persistent_env())
    try:
        start_window(window_argv(name, cwd, command), env)
    except OSError as exc:
        bridge.call("PATCH", launch_path, {"status": "failed"})
        raise CliError(EXIT_USAGE,
                       f"could not open the window ({exc.strerror or exc.__class__.__name__}); "
                       f"launch {launch_id} is marked failed") from None

    try:
        row = wait_for_registration(bridge, name, seen_before, args.wait, args.runtime)
    except SessionGone as gone:
        bridge.call("PATCH", launch_path, {"status": "failed"})
        print(json.dumps({"launch_id": launch_id, "peer": name, "runtime": args.runtime, "handle": None,
                          "pid": None, "registered": False, "task_message_id": None}))
        if gone.exited:
            hint = "Check the session's own output: run its command by hand in a terminal."
        else:
            hint = ("Likely cause: this caller is not elevated and the Windows Terminal profile has `elevate: true`, "
                    "so wt hands the command to an admin window and the tab closes at once. Run the caller "
                    "elevated, or remove `elevate` from the Windows Terminal profile.")
        print(f"The session process for {name!r} {'exited before it registered' if gone.exited else 'never started'}; "
              f"launch {launch_id} is marked failed. {hint}", file=sys.stderr)
        return EXIT_FAILED
    handle = row.get("handle") if row is not None else None
    pid = claude_pid(name, handle, env) if row is not None and args.runtime == "claude" else None
    task_error: str | None = None
    if row is not None and args.task is not None:
        try:
            task = bridge.call("POST", "/api/messages", {"from": args.sender, "to": name, "body": args.task})
            task_id = bridge_field(bridge, task, "id")
        except CliError as exc:  # the session is up: the launch is still recorded as registered, without the task
            task_error = exc.message
    patch: dict[str, Any] = {"status": "registered" if row is not None else "timeout"}
    if handle is not None:
        patch["handle"] = handle
    if pid is not None:
        patch["pid"] = pid
    if task_id is not None:
        patch["task_message_id"] = task_id
    bridge.call("PATCH", launch_path, patch)

    print(json.dumps({
        "launch_id": launch_id, "peer": name, "runtime": args.runtime, "handle": handle,
        "pid": pid, "registered": row is not None, "task_message_id": task_id,
    }))
    if row is None:
        print(f"{name!r} did not register within {args.wait:g} s. The window is left open and the launch "
              f"is marked timeout." + (" The task was not sent: send it with send_message once the session is "
                                       "online." if args.task is not None else ""), file=sys.stderr)
        return EXIT_TIMEOUT
    if task_error is not None:
        print(f"{name!r} registered, but the task was not sent ({task_error}). Send it with send_message; "
              "task_message_id is null in the output above.", file=sys.stderr)
    return EXIT_OK


def list_launches(args: argparse.Namespace) -> int:
    query: dict[str, str] = {}
    if args.sender:
        query["opened_by"] = args.sender
    if args.runtime:
        query["runtime"] = args.runtime
    path = "/api/launches" + ("?" + urllib.parse.urlencode(query) if query else "")
    bridge = BridgeClient(resolve_url(args.url))
    data = bridge.call("GET", path)
    bridge_field(bridge, data, "launches")  # the whole answer is printed, as before; this only refuses a non-Bridge one
    print(json.dumps(data, indent=2))
    return EXIT_OK


# ------------------------------------------------------------------ codex launcher
# Each run starts its own app-server for the TUI it runs: a free port, a fresh token, and the peer name when it is
# known. A codex_guard process starts the server and kills it if this launcher dies first (window closed). When the
# TUI exits, the server is stopped and the peer is set offline. A server serves one terminal only, so its commands
# keep that terminal's elevation level.

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def codex_state_dir(env: Mapping[str, str] = os.environ) -> str:
    return env.get(CODEX_STATE_ENV) or os.path.join(os.path.expanduser("~"), ".agent-bridge", "codex")


def resolve_codex(path: str | None) -> str:
    """The Codex executable to run. An npm `.cmd` shim is swapped for the native codex.exe in its package, because a
    batch file would pass the message text through cmd.exe. Refused when no native exe is found next to it."""
    found = shutil.which(path) if path else shutil.which("codex")
    if found is None:
        raise CliError(EXIT_USAGE, f"Codex was not found ({path or 'codex on PATH'}); pass --codex PATH")
    if found.lower().endswith((".cmd", ".bat")):
        package = Path(os.path.dirname(os.path.abspath(found)), "node_modules", "@openai", "codex")
        exes = sorted(package.rglob("codex.exe")) if package.is_dir() else []
        if not exes:
            raise CliError(EXIT_USAGE, f"{found} is a batch shim and no native codex.exe was found under its npm "
                                       "package; pass --codex with the codex.exe path")
        found = str(exes[0])
    return found


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def readyz_ok(ws_url: str, timeout: float = 2.0) -> bool:
    """GET /readyz on the server's HTTP side (same host and port as its ws:// URL)."""
    parts = urllib.parse.urlsplit("http://" + ws_url.split("://", 1)[-1])
    try:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
        conn.request("GET", "/readyz")
        status = conn.getresponse().status
        conn.close()
    except (OSError, http.client.HTTPException, ValueError):
        return False
    return status == 200


def server_argv(codex: str, port: int, token_file: str) -> list[str]:
    return [codex, "app-server", "--listen", f"ws://127.0.0.1:{port}", "--ws-auth", "capability-token",
            "--ws-token-file", token_file]


def server_env(base: Mapping[str, str], url: str, token_file: str, codex: str,
               peer: str | None = None) -> dict[str, str]:
    """The server's environment. Hooks run inside the server, so the peer name goes here, and the opener's session
    variables stay out. The caller's other variables are kept (CODEX_HOME in particular)."""
    dropped = {name.upper() for name in DROPPED_ENV}
    env = {key: value for key, value in base.items() if key.upper() not in dropped and key.upper() != PEER_ENV}
    env.update({CODEX_REMOTE_ENV: url, CODEX_TOKEN_FILE_ENV: token_file, CODEX_BIN_ENV: codex})
    if peer:
        env[PEER_ENV] = peer
    return env


def write_token(path: str) -> str:
    """A new random token, written where only the current user can read it (POSIX 0600; on Windows the file
    inherits the user-profile ACL)."""
    token = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    return token


def guard_argv(parent: int, server: list[str], token_file: str, child_pythonpath: str | None) -> list[str]:
    argv = [sys.executable, "-m", "agent_bridge.codex_guard", "--parent", str(parent), f"--token-file={token_file}"]
    if child_pythonpath is not None:
        argv.append(f"--child-pythonpath={child_pythonpath}")
    return [*argv, "--", *server]


def _importable_by_python() -> bool:
    """Whether sys.executable imports agent_bridge without PYTHONPATH. -I ignores PYTHONPATH, the working folder and
    user settings; the probe runs in a temp folder so the checkout is not on the path by accident."""
    try:
        done = subprocess.run([sys.executable, "-I", "-c", "import agent_bridge"], cwd=tempfile.gettempdir(),
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def guard_environment(env: Mapping[str, str]) -> tuple[dict[str, str], str | None]:
    """(environment of the guard process, PYTHONPATH the server gets back from the guard; None leaves the server's
    environment alone). The guard runs as `-m agent_bridge.codex_guard`, so it must import the package. Only when
    sys.executable cannot do that without PYTHONPATH (a src checkout) is PYTHONPATH set, and only for the guard: the
    server gets the caller's own value back (or none), so the app-server never sees the checkout's path."""
    if _importable_by_python():
        return dict(env), None
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the folder holding agent_bridge
    original = env.get("PYTHONPATH", "")
    guard_env = dict(env)
    guard_env["PYTHONPATH"] = os.pathsep.join(p for p in (package_root, original) if p)
    return guard_env, original


def spawn_guard(argv: list[str], env: Mapping[str, str], log_path: str) -> subprocess.Popen:
    """Start codex_guard detached from this terminal and return its Popen (pid, and poll() for liveness). Its output,
    and the server's, go to the log. Tests replace this."""
    try:
        with open(log_path, "ab") as log:
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                return subprocess.Popen(argv, env=dict(env), stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
            return subprocess.Popen(argv, env=dict(env), stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        raise CliError(EXIT_USAGE, "could not start the Codex app-server guard "
                                   f"({exc.strerror or exc.__class__.__name__})") from None


def stop_guard(proc: subprocess.Popen) -> None:
    """Stop the guard and the server it runs. Windows: taskkill /T takes the whole tree. POSIX: SIGTERM makes the
    guard kill its server's process group and exit (the server is in its own session, so this is the only way)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        kill_tree(proc.pid)
    else:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=STOP_WAIT_SEC)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)


def run_tui(argv: list[str], env: Mapping[str, str]) -> int:
    """Run Codex in this terminal, inheriting it, and return its exit code. Tests replace this."""
    return subprocess.call(argv, env=dict(env))


def wait_ready(url: str, guard: subprocess.Popen, log_path: str) -> None:
    deadline = time.monotonic() + CODEX_READY_SEC
    while not readyz_ok(url):
        # poll() reaps a guard that exited; a zombie would still read as alive to os.kill(pid, 0).
        if guard.poll() is not None or time.monotonic() >= deadline:
            raise CliError(EXIT_USAGE, f"the Codex app-server did not answer /readyz; see {log_path}")
        time.sleep(0.2)


def set_offline(peer: str) -> None:
    """Best effort: tell the Bridge the peer is offline. No Bridge, or no such peer, changes nothing."""
    try:
        BridgeClient(resolve_url(None)).call(
            "POST", f"/api/peers/{urllib.parse.quote(peer, safe='')}/status", {"status": "offline"}, timeout=3)
    except CliError:
        pass


def codex_session(args: argparse.Namespace) -> int:
    """Run Codex in this terminal, attached to an app-server that lives as long as this run."""
    peer = check_peer_name(args.name) if args.name else (os.environ.get(PEER_ENV) or None)
    codex = resolve_codex(args.codex)
    state = codex_state_dir()
    os.makedirs(state, exist_ok=True)
    run_id = os.getpid()
    port = free_port()
    url = f"ws://127.0.0.1:{port}"
    token_file = os.path.join(state, f"token-{run_id}.txt")
    log_path = os.path.join(state, f"server-{run_id}.log")
    token = write_token(token_file)
    guard: subprocess.Popen | None = None
    try:
        server = server_argv(codex, port, token_file)
        guard_env, child_pythonpath = guard_environment(server_env(os.environ, url, token_file, codex, peer))
        guard = spawn_guard(guard_argv(run_id, server, token_file, child_pythonpath), guard_env, log_path)
        wait_ready(url, guard, log_path)
        extra = list(args.codex_args)
        if extra[:1] == ["--"]:  # argparse keeps the separator in REMAINDER
            extra = extra[1:]
        env = {**os.environ, CODEX_REMOTE_ENV: url, CODEX_TOKEN_FILE_ENV: token_file, CODEX_BIN_ENV: codex,
               CODEX_TOKEN_ENV: token}
        return run_tui([codex, "--remote", url, "--remote-auth-token-env", CODEX_TOKEN_ENV, *extra], env)
    finally:
        if guard is not None:
            stop_guard(guard)  # the guard's server goes with it
        with contextlib.suppress(OSError):
            os.remove(token_file)
        if peer is not None:
            set_offline(peer)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-bridge-session",
                                     description="Open and list Agent Bridge sessions opened by agents or people.")
    commands = parser.add_subparsers(dest="command", required=True)

    start_cmd = commands.add_parser("start", help="open a new visible session and wait for it to register")
    start_cmd.add_argument("--runtime", required=True, type=canonical_runtime, choices=RUNTIMES,
                           help="claude, codex, antigravity (alias agy), or dsh")
    start_cmd.add_argument("--cwd", required=True, help="working directory of the new session")
    start_cmd.add_argument("--name", required=True, help="peer name the new session registers under")
    start_cmd.add_argument("--from", dest="sender", metavar="PEER", help="your peer name (opener)")
    start_cmd.add_argument("--task", help="task sent as a Bridge message from --from; needs --from")
    start_cmd.add_argument("--model")
    start_cmd.add_argument("--effort")
    start_cmd.add_argument("--permission-mode")
    start_cmd.add_argument("--codex-bin", help=f"Codex executable (default: ${CODEX_BIN_ENV}, else codex)")
    start_cmd.add_argument("--codex-arg", action="append", default=[], dest="codex_args", metavar="ARG",
                           help="extra Codex argument, repeatable; write --codex-arg=--flag for flags")
    start_cmd.add_argument("--wait", type=float, default=90.0, help="seconds to wait for registration")
    start_cmd.add_argument("--url", help=f"Bridge URL (default: ${URL_ENV}, else {DEFAULT_URL})")
    start_cmd.set_defaults(handler=start)

    codex_cmd = commands.add_parser(
        "codex", help="run Codex here, attached to a launcher-owned app-server (idle sessions can receive pushes)")
    codex_cmd.add_argument("--codex", help="Codex executable (default: codex on PATH)")
    codex_cmd.add_argument("--name", help="peer name of this session (default: AGENT_BRIDGE_PEER, else the workspace)")
    codex_cmd.add_argument("codex_args", nargs=argparse.REMAINDER, metavar="-- ARG...",
                           help="arguments for Codex, after --")
    codex_cmd.set_defaults(handler=codex_session)

    list_cmd = commands.add_parser("list", help="print the launch ledger as JSON")
    list_cmd.add_argument("--from", dest="sender", metavar="PEER", help="only sessions this peer opened")
    list_cmd.add_argument("--runtime", type=canonical_runtime, choices=RUNTIMES)
    list_cmd.add_argument("--url", help=f"Bridge URL (default: ${URL_ENV}, else {DEFAULT_URL})")
    list_cmd.set_defaults(handler=list_launches)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse usage error (2) or --help (0)
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    try:
        return args.handler(args)
    except CliError as exc:
        print(exc.message, file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
