"""Push one Bridge message into an idle Codex TUI through `codex queue` (the subprocess part of the Codex push).

service.Bridge decides when to push and does the bookkeeping (claim, ack, revert); this module only builds the
text and runs `codex queue` against the launcher-owned app-server (see integrations/codex/README.md). The token
travels in an environment variable, never in argv, and is read from the token file at push time.
"""

from __future__ import annotations

import locale
import os
import subprocess
import urllib.parse
from collections.abc import Mapping

TOKEN_ENV = "AGENT_BRIDGE_CODEX_TOKEN"
PUSH_TIMEOUT = 30.0  # seconds for one `codex queue` call
BODY_MAX = 8000  # characters of a message body pushed in full; the rest is cut and said so
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# The same tail_one as the codex hook's TEXT in integrations/codex/hooks/codex_hook.py (tests assert equality).
# A push is one message per queue call, so its reply line is concrete: the sender and the message id filled in.
TEXT = {
    "en": {
        "tail_one": "To reply, use the MCP tool send_message(from_peer='{peer}', to='{to}', body=..., reply_to='{id}'). "
                    "If no reply is needed, do not just say \"received\".",
        "truncated": "\n(the body is over {limit} characters; only the first part is here. "
                     "The full body is at the Bridge's /api/messages/{id})",
    },
    "zh": {
        "tail_one": "回复用 MCP 工具 send_message(from_peer='{peer}', to='{to}', body=..., reply_to='{id}')；不需要接话就不要回「收到」。",
        "truncated": "\n（正文超过 {limit} 字，这里只给了前面一段；完整正文见 Bridge 的 /api/messages/{id}）",
    },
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


def envelope(message_id: str, from_peer: str, body: str, peer: str) -> str:
    """The text Codex receives as a user turn: the hook's envelope, with the one-message reply line."""
    tx = TEXT[lang()]
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX] + tx["truncated"].format(limit=BODY_MAX, id=message_id)
    tail = tx["tail_one"].format(peer=peer, to=from_peer, id=message_id)
    return f"[agent-bridge] {from_peer} · {message_id}\n{body}\n{tail}"


def queue_argv(codex: str, remote: str, handle: str, text: str) -> list[str]:
    return [codex, "queue", "--remote", remote, "--remote-auth-token-env", TOKEN_ENV,
            "--thread", handle, "--message", text, "--resume"]


def run_queue(push: dict, handle: str, text: str) -> tuple[bool, str]:
    """Run `codex queue` for one message. Returns (queued, detail); detail is the error tail when not queued.

    `codex queue --resume` only warns when the resume fails and still exits 0, so success needs the
    printed `Queued message` line as well. Blocking: call it from a worker thread.
    """
    try:
        with open(push["token_file"], encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError as exc:
        return False, f"token file unreadable ({exc.__class__.__name__})"
    env = {**os.environ, TOKEN_ENV: token}
    argv = queue_argv(push["codex"], push["remote"], handle, text)
    try:
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=PUSH_TIMEOUT, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{exc.__class__.__name__}: {exc}"[-500:]
    if proc.returncode == 0 and "Queued message" in proc.stdout:
        return True, ""
    return False, (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-500:]


STATE_ENV = "AGENT_BRIDGE_CODEX_STATE_DIR"  # the same variable session_cli.codex_state_dir reads
PUSH_HOSTS = ("127.0.0.1", "localhost", "::1")


def state_dir(env: Mapping[str, str] = os.environ) -> str:
    return env.get(STATE_ENV) or os.path.join(os.path.expanduser("~"), ".agent-bridge", "codex")


def _is_unc(path: str) -> bool:
    """A UNC path: two backslashes or two slashes at the start, on any platform."""
    return path.startswith(("\\\\", "//"))


def refusal(push: object, env: Mapping[str, str] = os.environ) -> str | None:
    """Why a meta.push target is unusable, or None when it may be used. A bad target would make the Bridge run a
    chosen program and read a chosen file as the token, so every field is checked: `codex` is an absolute path to
    codex or codex.exe; `token_file` resolves (symlinks and `..` included) inside the Codex state dir; `remote` is
    ws://127.0.0.1:<port>, ws://localhost:<port> or ws://[::1]:<port>, with a port and no credentials."""
    if not isinstance(push, dict):
        return "meta.push is not an object"
    codex, token_file, remote = push.get("codex"), push.get("token_file"), push.get("remote")
    if not all(isinstance(v, str) and v for v in (codex, token_file, remote)):
        return "codex, token_file and remote must be non-empty strings"
    if _is_unc(codex):  # a network share is never the local program or a local state file
        return "codex must not be a UNC path"
    if _is_unc(token_file):
        return "token_file must not be a UNC path"
    if not os.path.isabs(codex) or os.path.basename(codex).lower() not in ("codex", "codex.exe"):
        return "codex must be an absolute path to codex or codex.exe"
    root = os.path.normcase(os.path.realpath(state_dir(env)))
    target = os.path.normcase(os.path.realpath(token_file))
    try:
        inside = target != root and os.path.commonpath([root, target]) == root
    except ValueError:  # another drive on Windows
        inside = False
    if not inside:
        return "token_file is not inside the Codex state dir"
    parts = urllib.parse.urlsplit(remote)
    try:
        port = parts.port
    except ValueError:
        port = None
    if (parts.scheme != "ws" or parts.hostname not in PUSH_HOSTS or port is None
            or parts.username is not None or parts.password is not None):
        return "remote must be ws://127.0.0.1:<port> or ws://localhost:<port>"
    return None
