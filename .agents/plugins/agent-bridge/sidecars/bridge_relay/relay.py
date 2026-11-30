"""Agent Bridge relay: an Antigravity App sidecar that pushes Bridge messages into App conversations.

For every Antigravity peer registered from the App (meta.surface == "app") it holds the peer's Bridge
waiter (GET /api/peers/<peer>/wait), and delivers each message it takes with
`agentapi send-message`, then acks it. A failed delivery is logged and not acked.

Stdlib only. Logs go to stderr (the App keeps them in the sidecar log).
"""
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

BRIDGE = os.environ.get("AGENT_BRIDGE_URL") or "http://127.0.0.1:7788"
DISCOVER_SEC = 5
WAIT_SEC = 25
BODY_MAX = 5500  # keeps the whole command line well inside Windows' limit


def log(text):
    sys.stderr.write(time.strftime("%H:%M:%S ") + text + "\n")
    sys.stderr.flush()


def call(method, path, body=None, timeout=10.0):
    """(status, parsed JSON or None). Plain http.client: no proxy variables."""
    parts = urllib.parse.urlsplit(BRIDGE.rstrip("/"))
    conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    conn.request(method, parts.path + path, body=data, headers={"Content-Type": "application/json; charset=utf-8"})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, None


def agentapi_argv():
    """The agentapi command as an argument vector that never passes through cmd.exe.

    On Windows `agentapi.bat` is a one-line wrapper around language_server.exe; message text passed
    through a .bat would be parsed by cmd (`&`, `|`, `%`, quotes), so the exe is called directly."""
    if os.name != "nt":
        found = shutil.which("agentapi")
        return [found] if found else None
    bat = shutil.which("agentapi.bat") or shutil.which("agentapi")
    if not bat:
        guess = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity", "bin", "agentapi.bat")
        bat = guess if os.path.isfile(guess) else None
    if not bat:
        return None
    if bat.lower().endswith(".exe"):
        return [bat]
    try:
        with open(bat, encoding="utf-8", errors="replace") as fh:
            match = re.search(r'"([^"]+\.exe)"\s+agentapi\b', fh.read(), re.IGNORECASE)
    except OSError:
        return None
    return [match.group(1), "agentapi"] if match and os.path.isfile(match.group(1)) else None


def one(value):
    return " ".join(str(value or "").split())


def format_message(m, peer):
    body = str(m.get("body") or "")
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX] + f"\n…（正文共 {len(body)} 字，已截断）"
    lines = [f"[agent-bridge] {one(m.get('from'))} · {m.get('kind')} · {m.get('id')}"]
    refs = ", ".join(one(r) for r in m.get("refs") or [])
    if refs:
        lines.append(f"refs: {refs[:300]}")
    lines.append(body)
    if m.get("kind") == "request":
        lines.append(f"（回复用 MCP send_message(from_peer='{peer}', to='{one(m.get('from'))}', "
                     f"kind='reply', reply_to='{m.get('id')}')）")
    return "\n".join(lines)


def deliver(argv, handle, m, peer):
    title = f"⇄ {one(m.get('from'))} · {m.get('kind')}"
    cmd = argv + ["send-message", f"--title={title}", handle, format_message(m, peer)]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"{peer}: agentapi failed for {m.get('id')}: {exc}")
        return False
    if done.returncode != 0:
        log(f"{peer}: agentapi exit {done.returncode} for {m.get('id')}: "
            f"{done.stderr.decode('utf-8', 'replace').strip()[:300]}")
        return False
    return True


class Worker(threading.Thread):
    """Holds one peer's waiter for one handle; ends on superseded, on a stop request, or a rebind."""

    def __init__(self, peer, handle, argv):
        super().__init__(daemon=True, name=f"relay-{peer}")
        self.peer, self.handle, self.argv, self.stopped = peer, handle, argv, threading.Event()

    def run(self):
        backoff = 1
        quoted = urllib.parse.quote(self.peer, safe="")
        query = urllib.parse.urlencode({"handle": self.handle, "timeout": WAIT_SEC})
        while not self.stopped.is_set():
            try:
                code, res = call("GET", f"/api/peers/{quoted}/wait?{query}", timeout=WAIT_SEC + 15)
            except OSError as exc:
                log(f"{self.peer}: bridge unreachable ({exc}); retry in {backoff}s")
                self.stopped.wait(backoff)
                backoff = min(backoff * 2, 30)
                continue
            if code != 200 or not isinstance(res, dict):
                log(f"{self.peer}: wait answered {code}; retry in {backoff}s")
                self.stopped.wait(backoff)
                backoff = min(backoff * 2, 30)
                continue
            backoff = 1
            if res.get("status") == "superseded":
                log(f"{self.peer}: handle {self.handle[:8]} superseded; worker ends")
                return
            for m in res.get("messages") or []:
                if deliver(self.argv, self.handle, m, self.peer):
                    try:
                        call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack",
                             {"peer": self.peer})
                    except OSError as exc:
                        log(f"{self.peer}: ack of {m.get('id')} failed: {exc}")
                else:  # left delivered-unacked; it shows on the dashboard for the human
                    self.stopped.wait(5)


def app_peers(board):
    """{peer: handle} for Antigravity peers registered from the App."""
    out = {}
    for p in (board or {}).get("peers", []):
        meta = p.get("meta") if isinstance(p.get("meta"), dict) else {}
        if p.get("runtime") == "antigravity" and meta.get("surface") == "app" and p.get("handle"):
            out[p["peer"]] = p["handle"]
    return out


def main():
    argv = agentapi_argv()
    if not argv:
        log("agentapi not found; relay idle")
    workers = {}
    log(f"relay started against {BRIDGE}")
    while True:
        try:
            code, board = call("GET", "/api/peers")
        except OSError:
            code, board = 0, None
        if code == 200 and argv:
            wanted = app_peers(board)
            for peer, worker in list(workers.items()):
                if not worker.is_alive() or wanted.get(peer) != worker.handle:
                    worker.stopped.set()
                    del workers[peer]
            for peer, handle in wanted.items():
                if peer not in workers:
                    workers[peer] = Worker(peer, handle, argv)
                    workers[peer].start()
                    log(f"{peer}: relaying for handle {handle[:8]}")
        time.sleep(DISCOVER_SEC)


if __name__ == "__main__":
    main()
