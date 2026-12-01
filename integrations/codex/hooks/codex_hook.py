"""Codex lifecycle hook for the Agent Bridge. Stdlib only, fail-open.

`python codex_hook.py <SessionStart|UserPromptSubmit|Stop>`, the event's JSON on stdin. stdout is one JSON
object: `{}` unless there is something to inject (SessionStart, UserPromptSubmit: pending Bridge messages as
additionalContext) or a request to keep the turn going (Stop: a block whose reason is the rendered request).
A sibling of .agents/plugins/agent-bridge/scripts/agy_hook.py; the helpers are copied, not imported.
"""

import http.client
import json
import os
import re
import sys
import time
import urllib.parse

if os.name == "nt":
    os.environ.setdefault("SYSTEMROOT", r"C:\Windows")  # without it Winsock cannot load (WinError 10106)
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
LIMIT = 6000     # cap on the injected text
PULL_LIMIT = 10  # one pull marks at most this many delivered; each gets a block, so each is shown and acked
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
HEAD = "[agent-bridge] 你（Peer {peer}）收到 {n} 条新消息。这是 Bridge 的投递，不是用户输入。"
TAIL = "需要回复的用 MCP 工具 send_message(from_peer='{peer}', to=<from>, body=..., kind='reply', reply_to=<id>)；reply/notice 不要回复。"


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve_peer(cwd, env, configs):
    """AGENT_BRIDGE_PEER, then peers.codex (or a flat peer) per config, then codex-<basename of cwd>."""
    candidates = [env.get("AGENT_BRIDGE_PEER")]
    for cfg in configs:
        peers = cfg.get("peers") if isinstance(cfg.get("peers"), dict) else {}
        candidates += [peers.get("codex"), cfg.get("peer")]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    name = UNSAFE.sub("-", os.path.basename(os.path.normpath(cwd))).strip(" .")
    return "codex-" + (name or "workspace")


def one(value):
    return " ".join(str(value or "").split())


def block(m, body=None):
    """Meta line and refs, then the body when given (a short block has no body)."""
    refs = ", ".join(one(ref) for ref in m.get("refs") or [])[:200]
    lines = [f"--- {m.get('id')} · 来自 {one(m.get('from'))} · kind {m.get('kind')} · 摘要: {one(m.get('summary'))}"]
    if refs:
        lines.append(f"refs: {refs}")
    return "\n".join(lines + ([body] if body is not None else []))


def render(msgs, peer):
    """Header, then one block per message: its full body while the whole text fits LIMIT, else a short block."""
    shorts = [block(m) + ("\n（正文未内联）" if m.get("body") else "") for m in msgs]
    blocks = list(shorts)

    def text():
        return "\n".join([HEAD.format(peer=peer, n=len(msgs)), *blocks, TAIL.format(peer=peer)])

    for i, m in enumerate(msgs):
        blocks[i] = block(m, str(m.get("body") or ""))
        if len(text()) > LIMIT:
            blocks[i] = shorts[i]
    return text()[:LIMIT]


def handle(event, payload, env):
    cwd = payload.get("cwd")
    session = payload.get("session_id")  # the thread's stable uuid: the Bridge handle
    if not (isinstance(cwd, str) and cwd and isinstance(session, str) and session):
        return {}
    configs = [read_json(os.path.join(cwd, name)) for name in (".agent-bridge.local.json", ".agent-bridge.json")]
    urls = [env.get("AGENT_BRIDGE_URL"), *(cfg.get("bridge_url") for cfg in configs)]
    url = next((u.strip() for u in urls if isinstance(u, str) and u.strip()), "http://127.0.0.1:7788")
    host, peer, stop = urllib.parse.urlsplit(url.rstrip("/")), resolve_peer(cwd, env, configs), event == "Stop"
    per_call, budget = (2.0, 4.0) if event == "SessionStart" else (0.5, 1.5)
    deadline = time.monotonic() + budget

    def call(method, path, body=None):
        """(status, JSON body for 200). Plain http.client: no proxy variables, no SSL context."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("hook budget spent")
        conn = http.client.HTTPConnection(host.hostname, host.port or 80, timeout=min(per_call, left))
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request(method, host.path + path, body=data,
                     headers={"Content-Type": "application/json; charset=utf-8"})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, (json.loads(raw) if resp.status == 200 else None)

    def pull():
        """Pending messages for the peer, each marked delivered (the caller acks them after rendering)."""
        query = {"to": peer, "state": "pending", "mark_delivered": "true", "limit": PULL_LIMIT}
        code, pulled = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
        return (pulled.get("messages") if code == 200 else None) or []

    def ack(msgs):
        for m in msgs:  # best effort, after the text is built: a failed ack must not cost the injection
            try:
                call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack", {"peer": peer})
            except Exception:
                break

    # Isolation: a peer held busy by another conversation (a parent mid-turn, or another session) is not ours to touch.
    code, board = call("GET", "/api/peers")
    if code != 200:
        return {}
    mine = next((r for r in board.get("peers", []) if r.get("peer") == peer), None)
    if mine and mine.get("handle") != session and mine.get("status") == "busy":
        return {}
    fields = {"peer": peer, "runtime": "codex", "handle": session, "workspace": cwd, "status": "idle" if stop else "busy"}
    if call("POST", "/api/peers/register", fields)[0] != 200:
        return {}
    if stop:
        if payload.get("stop_hook_active") is True:  # this Stop follows our own block: never block twice
            return {}
        # Only a request keeps the turn going; replies and notices wait for the next UserPromptSubmit.
        query = {"to": peer, "state": "pending", "kind": "request", "limit": 1}
        code, waiting = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
        if code != 200 or not waiting.get("messages"):
            return {}
        msgs = pull()
        if not msgs:
            return {}
        text = render(msgs, peer)
        ack(msgs)
        try:  # the messages are acked already: never let this lose them
            call("POST", "/api/peers/register", {**fields, "status": "busy"})  # the turn goes on
        except Exception:
            pass
        return {"decision": "block", "reason": text}
    msgs = pull()
    if not msgs:
        return {}
    text = render(msgs, peer)
    ack(msgs)
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def main():
    result = {}
    try:
        text = sys.stdin.buffer.read().decode("utf-8-sig")
        payload = json.loads(text) if text.strip() else {}
        payload = payload if isinstance(payload, dict) else {}
        event = sys.argv[1] if len(sys.argv) > 1 else payload.get("hook_event_name")
        if event in EVENTS:
            result = handle(event, payload, os.environ)
    except Exception:  # fail-open: any failure looks like an absent Bridge
        if os.environ.get("AGENT_BRIDGE_DEBUG"):
            import traceback  # imported only here: it costs ~25 ms at every hook start

            traceback.print_exc()
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))  # one object, no newline
    sys.stdout.flush()


if __name__ == "__main__":
    main()
