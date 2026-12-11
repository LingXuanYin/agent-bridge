"""Agent Bridge relay: an Antigravity App sidecar that pushes Bridge messages into App conversations.

For every Antigravity peer registered from the App (meta.surface == "app") it holds the peer's Bridge
waiter (GET /api/peers/<peer>/wait), and delivers each message it takes with
`agentapi send-message`, then acks it. A failed delivery is logged and nacked (POST /api/messages/<id>/nack): the
Bridge puts it back to pending at once, instead of leaving it taken-but-unacked until the lease runs out.

Stdlib only. Logs go to stderr (the App keeps them in the sidecar log).
"""
import http.client
import json
import locale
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
FAILURE_PAUSE_SEC = 5  # after a failed push: the nacked message is pending again, so do not take it straight back
PUSHED_MAX = 500  # (peer, message id) pairs remembered, so a message handed out twice is not pushed twice
# Runtime text in English or Chinese (see lang()). The envelope and the ids never change.
TEXT = {
    "en": {
        "truncated": "\n…(body is {total} characters; truncated)",
        "hint": "(This is a Bridge message, not typed by the user. To reply, call MCP send_message(from_peer='{peer}', "
                "to='{sender}', reply_to='{id}'). If no reply is needed, do not just say \"received\".)",
    },
    "zh": {
        "truncated": "\n…（正文共 {total} 字，已截断）",
        "hint": "（这是 Bridge 消息，不是用户本人输入。回复请调用 MCP send_message(from_peer='{peer}', "
                "to='{sender}', reply_to='{id}')；不需要接话就不要回「收到」。）",
    },
}


def lang():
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


def posix_agentapi(which=shutil.which, home=None):
    """POSIX: agentapi on PATH, else the install folder the Windows branch falls back to (~/.gemini/antigravity/bin)."""
    found = which("agentapi")
    if found:
        return [found]
    guess = os.path.join(home or os.path.expanduser("~"), ".gemini", "antigravity", "bin", "agentapi")
    return [guess] if os.path.isfile(guess) and os.access(guess, os.X_OK) else None


def agentapi_argv():
    """The agentapi command as an argument vector that never passes through cmd.exe.

    On Windows `agentapi.bat` is a one-line wrapper around language_server.exe; message text passed
    through a .bat would be parsed by cmd (`&`, `|`, `%`, quotes), so the exe is called directly."""
    if os.name != "nt":
        return posix_agentapi()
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


def ls_endpoint():
    """(address, CSRF token) of the Language Server from the sidecar environment, or None."""
    addr, token = os.environ.get("ANTIGRAVITY_LS_ADDRESS"), os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    return (addr, token) if addr and token else None


def get_conversation(addr, token, conv_id, timeout=2.0):
    """(HTTP status, parsed JSON or None) of ConversationService/GetConversation, the call agy_hook.py makes.
    Raises OSError or http.client.HTTPException when the Language Server cannot be reached."""
    base = addr if addr.startswith(("http://", "https://")) else "http://" + addr
    parts = urllib.parse.urlsplit(base)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(parts.hostname, parts.port, timeout=timeout)
    try:
        conn.request("POST", "/product.v1.ConversationService/GetConversation",
                     body=json.dumps({"conversationId": conv_id}).encode("utf-8"),
                     headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                              "x-antigravity-csrf-token": token})
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, None


def gone_reason(ls, conv_id):
    """"deleted" (404), "archived" (annotations.archived is true), "subagent" (child/workflow conversation),
    or None. Fail open: any other answer, an unreachable Language Server or a timeout counts as None, so the
    peer stays as it is."""
    try:
        status, data = get_conversation(*ls, conv_id)
    except (OSError, ValueError, http.client.HTTPException):  # ValueError: a malformed address or port
        return None
    if status == 404:
        return "deleted"
    if status != 200 or not isinstance(data, dict):
        return None
    annotations = data.get("annotations")
    if isinstance(annotations, dict) and annotations.get("archived") is True:
        return "archived"
    meta = data.get("metadata")
    if isinstance(meta, dict):
        if meta.get("parentConversationId"):
            return "subagent"
        root = meta.get("rootConversationId")
        if isinstance(root, str) and root and root != conv_id:
            return "subagent"
    return None


def retire_gone(wanted, ls, workers, gone):
    """Drop the AGY peers whose conversation was deleted or archived from `wanted`: stop their Worker, mark the
    peer offline on the Bridge, and remember the (peer, handle) pair in `gone` so no new Worker starts for it."""
    for peer, handle in list(wanted.items()):
        reason = gone_reason(ls, handle)
        if reason is None:
            continue
        del wanted[peer]
        gone.add((peer, handle))
        worker = workers.pop(peer, None)
        if worker is not None:
            worker.stopped.set()
        try:
            code, _ = call("POST", f"/api/peers/{urllib.parse.quote(peer, safe='')}/status", {"status": "offline"})
        except OSError as exc:
            code = f"unreachable ({exc})"
        log(f"{peer}: conversation {handle[:8]} is {reason}; relay stops, peer offline (status {code})")


def one(value):
    return " ".join(str(value or "").split())


def format_message(m, peer):
    tx = TEXT[lang()]
    body = str(m.get("body") or "")
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX] + tx["truncated"].format(total=len(body))
    lines = [f"[agent-bridge] {one(m.get('from'))} · {m.get('id')}"]
    refs = ", ".join(one(r) for r in m.get("refs") or [])
    if refs:
        lines.append(f"refs: {refs[:300]}")
    lines.append(body)
    lines.append(tx["hint"].format(peer=peer, sender=one(m.get("from")), id=m.get("id")))
    return "\n".join(lines)


def deliver(argv, handle, m, peer):
    """None when the message was pushed, else the reason it was not (also logged)."""
    title = f"⇄ {one(m.get('from'))}"
    cmd = argv + ["send-message", f"--title={title}", handle, format_message(m, peer)]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = f"agentapi failed: {exc}"
        log(f"{peer}: {reason} for {m.get('id')}")
        return reason
    if done.returncode != 0:
        reason = f"agentapi exit {done.returncode}: {done.stderr.decode('utf-8', 'replace').strip()[:300]}"
        log(f"{peer}: {reason} for {m.get('id')}")
        return reason
    return None


class Pushed:
    """The (peer, message id) pairs this relay pushed, the most recent PUSHED_MAX. Delivery is at least once: the
    Bridge hands a message out again when its ack was lost or its lease ran out, and a conversation must not get
    it twice. One instance for the process: a peer's Worker is replaced when its handle changes."""

    def __init__(self, limit):
        self.limit, self.keys, self.lock = limit, {}, threading.Lock()

    def has(self, peer, message_id):
        with self.lock:
            return (peer, message_id) in self.keys

    def add(self, peer, message_id):
        with self.lock:
            self.keys.pop((peer, message_id), None)
            self.keys[(peer, message_id)] = True
            while len(self.keys) > self.limit:
                del self.keys[next(iter(self.keys))]


PUSHED = Pushed(PUSHED_MAX)


def nack(peer, m, reason):
    """Tell the Bridge this delivery did not happen. Best effort: when it fails (an older Bridge without /nack, a
    transport error) the lease expiry still returns the message."""
    try:
        attempts = m.get("attempts")  # the claim being given back: a late nack of an older claim is ignored by the Bridge
        code, _ = call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/nack",
                       {"peer": peer, "reason": reason[:500],
                        **({"attempt": attempts} if isinstance(attempts, int) and not isinstance(attempts, bool) else {})})
    except OSError as exc:
        log(f"{peer}: nack of {m.get('id')} failed: {exc}")
        return
    if code != 200:
        log(f"{peer}: nack of {m.get('id')} answered {code}")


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
                again = PUSHED.has(self.peer, str(m.get("id")))  # pushed before: ack it again, never push it twice
                failure = None if again else deliver(self.argv, self.handle, m, self.peer)
                if failure is None:
                    PUSHED.add(self.peer, str(m.get("id")))
                    try:
                        call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack",
                             {"peer": self.peer})
                    except OSError as exc:
                        log(f"{self.peer}: ack of {m.get('id')} failed: {exc}")
                else:  # back to pending at once; the Bridge counts the attempt and finally parks it as dead
                    nack(self.peer, m, failure)
                    self.stopped.wait(FAILURE_PAUSE_SEC)


def app_peers(board):
    """{peer: handle} for Antigravity peers registered from the App."""
    out = {}
    for p in (board or {}).get("peers", []):
        meta = p.get("meta") if isinstance(p.get("meta"), dict) else {}
        # closed = the STORED status is offline (set explicitly, or retired as gone), not the computed one: a peer with
        # no waiter for a while computes offline and must keep its worker. A closed peer's worker stops on the next round.
        if p.get("runtime") == "antigravity" and meta.get("surface") == "app" and p.get("handle") \
                and not p.get("closed"):
            out[p["peer"]] = p["handle"]
    return out


def main():
    argv = agentapi_argv()
    if not argv:
        log("agentapi not found; relay idle")
    ls = ls_endpoint()
    if ls is None:
        log("no ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN in the environment; deleted or archived "
            "conversations are not checked")
    workers = {}
    gone = set()  # (peer, handle) pairs whose conversation was deleted or archived
    log(f"relay started against {BRIDGE}")
    while True:
        try:
            code, board = call("GET", "/api/peers")
        except OSError:
            code, board = 0, None
        if code == 200:
            sync_round(board, ls, argv, workers, gone)
        time.sleep(DISCOVER_SEC)


def sync_round(board, ls, argv, workers, gone):
    """One discovery pass over the Bridge board: retire the AGY peers whose conversation is gone, then keep one
    Worker per wanted App peer. A pair in `gone` is checked again once the Bridge shows its peer not closed
    (a hook re-registered it, or the mark-offline call failed), so a stale answer does not stick."""
    closed = {p.get("peer"): bool(p.get("closed")) for p in board.get("peers", [])}
    for pair in list(gone):
        if not closed.get(pair[0]):
            gone.discard(pair)
    wanted = {p: h for p, h in app_peers(board).items() if (p, h) not in gone}
    if ls is not None:
        retire_gone(wanted, ls, workers, gone)
    if not argv:
        return
    for peer, worker in list(workers.items()):
        if not worker.is_alive() or wanted.get(peer) != worker.handle:
            worker.stopped.set()
            del workers[peer]
    for peer, handle in wanted.items():
        if peer not in workers:
            workers[peer] = Worker(peer, handle, argv)
            workers[peer].start()
            log(f"{peer}: relaying for handle {handle[:8]}")


if __name__ == "__main__":
    main()
