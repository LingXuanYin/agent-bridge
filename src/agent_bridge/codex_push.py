"""Push one Bridge message into an idle Codex TUI through `codex queue` (the subprocess part of the Codex push).

service.Bridge decides when to push and does the bookkeeping (claim, ack, revert); this module only builds the
text and runs `codex queue` against the launcher-owned app-server (see integrations/codex/README.md). The token
travels in an environment variable, never in argv, and is read from the token file at push time.
"""

from __future__ import annotations

import os
import subprocess

TOKEN_ENV = "AGENT_BRIDGE_CODEX_TOKEN"
PUSH_TIMEOUT = 30.0  # seconds for one `codex queue` call
BODY_MAX = 8000  # characters of a message body pushed in full; the rest is cut and said so
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# The same strings as TAIL and TAIL_ONE in integrations/codex/hooks/codex_hook.py (tests assert equality).
# A push is one message per queue call, so its reply line is concrete: the sender and the message id filled in.
TAIL = "回复用 MCP 工具 send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>)；不需要接话就不要回「收到」。"
TAIL_ONE = ("回复用 MCP 工具 send_message(from_peer='{peer}', to='{to}', body=..., reply_to='{id}')；"
            "不需要接话就不要回「收到」。")


def envelope(message_id: str, from_peer: str, body: str, peer: str) -> str:
    """The text Codex receives as a user turn: the hook's envelope, with the one-message reply line."""
    if len(body) > BODY_MAX:
        body = (body[:BODY_MAX]
                + f"\n（正文超过 {BODY_MAX} 字，这里只给了前面一段；完整正文见 Bridge 的 /api/messages/{message_id}）")
    tail = TAIL_ONE.format(peer=peer, to=from_peer, id=message_id)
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
