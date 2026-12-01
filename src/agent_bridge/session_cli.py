"""`agent-bridge-session`: open a new, visible session that joins the Agent Bridge.

Claude Code and Codex sessions are started in a Windows Terminal window by this script; Antigravity App and
DeepSeek Harness sessions are opened by the Bridge itself (`start` only asks it and prints the answer).

Run by an agent (or a person) in its own shell. `start` refuses a name that is online, sends the task
as a Bridge message from the opener (it waits as pending until the new session registers), records the
launch in the Bridge's launch ledger, starts the session in a new Windows Terminal window with a cleaned
environment, and waits for the session to register. `list` prints the ledger. The rules this follows are
in docs/adr/0002-session-launch-and-relay-boundaries.md and skills/agent-bridge-sessions/SKILL.md.

Exit codes: 0 registered, 2 bad input / Bridge unreachable / launch failed, 3 name already online,
4 the session did not register in time.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://127.0.0.1:7788"
URL_ENV = "AGENT_BRIDGE_URL"
CODEX_BIN_ENV = "AGENT_BRIDGE_CODEX_BIN"
PEER_ENV = "AGENT_BRIDGE_PEER"
RUNTIMES = ("claude", "codex", "antigravity", "dsh")
RUNTIME_ALIASES = {"agy": "antigravity"}
BRIDGE_OPENED_RUNTIMES = ("antigravity", "dsh")  # the Bridge opens these; no window, no wait here
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_ONLINE = 3
EXIT_TIMEOUT = 4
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


def opening_line(opener: str) -> str:
    return f"[agent-bridge] 本会话由 {opener} 经 Agent Bridge 开启；任务见随附的 Bridge 消息。"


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
        if status >= 400:
            detail = raw.decode("utf-8", "replace")[:300]
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and "error" in parsed:  # the Bridge's {"error": code, "detail": ...}
                detail = str(parsed["error"]) + (f": {parsed['detail']}" if parsed.get("detail") else "")
            raise CliError(EXIT_USAGE, f"Agent Bridge answered {status} to {method} {path}: {detail}",
                           status=status)
        return json.loads(raw) if raw else None


def find_peer(bridge: BridgeClient, name: str) -> dict | None:
    for row in bridge.call("GET", "/api/peers")["peers"]:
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
    command = [codex_bin, "-C", cwd]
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


def wait_for_registration(bridge: BridgeClient, name: str, seen_before: tuple[Any, Any] | None,
                          wait: float) -> dict | None:
    """The peer row once it is online with a registration newer than `seen_before`; None on timeout."""
    deadline = time.monotonic() + wait
    while True:
        row = find_peer(bridge, name)
        if row is not None and row.get("status") != "offline" and registration_marker(row) != seen_before:
            return row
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
        "launch_id": launch["id"], "peer": launch.get("peer", name), "runtime": launch.get("runtime", args.runtime),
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

    bridge = BridgeClient(resolve_url(args.url))
    existing = find_peer(bridge, name)
    if existing is not None and existing.get("status") != "offline":
        raise CliError(
            EXIT_ONLINE,
            f"peer {name!r} is already online (status {existing.get('status')}); "
            "message it with send_message instead of opening a new session for it.",
        )
    seen_before = registration_marker(existing)

    task_id = None
    if args.task is not None:
        task = bridge.call("POST", "/api/messages",
                           {"from": args.sender, "to": name, "body": args.task, "kind": "request"})
        task_id = task["id"]
    fields: dict[str, Any] = {"opened_by": opener, "runtime": args.runtime, "peer": name, "cwd": cwd}
    if task_id is not None:
        fields["task_message_id"] = task_id
    launch_id = bridge.call("POST", "/api/launches", fields)["id"]
    launch_path = f"/api/launches/{urllib.parse.quote(str(launch_id), safe='')}"

    env = build_env(os.environ, name, persistent_env())
    try:
        start_window(window_argv(name, cwd, command), env)
    except OSError as exc:
        bridge.call("PATCH", launch_path, {"status": "failed"})
        raise CliError(EXIT_USAGE,
                       f"could not open the window ({exc.strerror or exc.__class__.__name__}); "
                       f"launch {launch_id} is marked failed") from None

    row = wait_for_registration(bridge, name, seen_before, args.wait)
    handle = row.get("handle") if row is not None else None
    pid = claude_pid(name, handle, env) if row is not None and args.runtime == "claude" else None
    patch: dict[str, Any] = {"status": "registered" if row is not None else "timeout"}
    if handle is not None:
        patch["handle"] = handle
    if pid is not None:
        patch["pid"] = pid
    bridge.call("PATCH", launch_path, patch)

    print(json.dumps({
        "launch_id": launch_id, "peer": name, "runtime": args.runtime, "handle": handle,
        "pid": pid, "registered": row is not None, "task_message_id": task_id,
    }))
    if row is None:
        print(f"{name!r} did not register within {args.wait:g} s. The window is left open and the launch "
              f"is marked timeout.", file=sys.stderr)
        return EXIT_TIMEOUT
    return EXIT_OK


def list_launches(args: argparse.Namespace) -> int:
    query: dict[str, str] = {}
    if args.sender:
        query["opened_by"] = args.sender
    if args.runtime:
        query["runtime"] = args.runtime
    path = "/api/launches" + ("?" + urllib.parse.urlencode(query) if query else "")
    print(json.dumps(BridgeClient(resolve_url(args.url)).call("GET", path), indent=2))
    return EXIT_OK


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
