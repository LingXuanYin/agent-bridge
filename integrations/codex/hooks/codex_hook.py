"""Codex lifecycle hook for the Agent Bridge. Stdlib only, fail-open.

`python codex_hook.py <SessionStart|UserPromptSubmit|Stop>`, the event's JSON on stdin. stdout is one JSON
object: `{}` unless there is something to inject (SessionStart, UserPromptSubmit: pending Bridge messages as
additionalContext) or a request to keep the turn going (Stop: a block whose reason is the rendered request).
A sibling of .agents/plugins/agent-bridge/scripts/agy_hook.py; the helpers are copied, not imported.
"""

import http.client
import json
import locale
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
# Runtime text in English or Chinese (see lang()). The envelope and the ids never change.
# tail_one: the reply line when the batch is one message (the one that names it); tail: several messages.
TEXT = {
    "en": {
        "head": "[agent-bridge] You (peer {peer}) received {n} new message(s). This is delivery from the Bridge, not user input.",
        "tail": "To reply, use the MCP tool send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>). If no reply is needed, do not just say \"received\".",
        "tail_one": "To reply, use the MCP tool send_message(from_peer='{peer}', to='{to}', body=..., reply_to='{id}'). If no reply is needed, do not just say \"received\".",
        "meta": "--- {id} · from {sender} · summary: {summary}",
        "not_inlined": "\n(body not inlined)",
    },
    "zh": {
        "head": "[agent-bridge] 你（Peer {peer}）收到 {n} 条新消息。这是 Bridge 的投递，不是用户输入。",
        "tail": "回复用 MCP 工具 send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>)；不需要接话就不要回「收到」。",
        "tail_one": "回复用 MCP 工具 send_message(from_peer='{peer}', to='{to}', body=..., reply_to='{id}')；不需要接话就不要回「收到」。",
        "meta": "--- {id} · 来自 {sender} · 摘要: {summary}",
        "not_inlined": "\n（正文未内联）",
    },
}


def windows_ui_language():
    """The Windows UI language id (LANGID), or None off Windows or when it cannot be read."""
    if os.name != "nt":
        return None
    try:
        import ctypes  # only on this fallback path
        return ctypes.windll.kernel32.GetUserDefaultUILanguage()
    except Exception:
        return None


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
    ui = windows_ui_language()
    return "zh" if ui is not None and (ui & 0x3FF) == 0x04 else "en"  # 0x04 = primary language id of Chinese


PUSH_ENV = ("AGENT_BRIDGE_CODEX_REMOTE", "AGENT_BRIDGE_CODEX_TOKEN_FILE", "AGENT_BRIDGE_CODEX_BIN")


def push_meta(env):
    """The register call's meta. Inside a launcher-owned Codex (see integrations/codex/README.md) the push target
    the Bridge needs to `codex queue` into this session; the token itself is never sent. Elsewhere {}, which
    replaces any target an earlier launcher session left behind."""
    remote, token_file, codex = (str(env.get(name) or "").strip() for name in PUSH_ENV)
    if not (remote and token_file and codex):
        return {}
    return {"push": {"remote": remote, "token_file": token_file, "codex": codex}}


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def explicit_peer(env, configs):
    """AGENT_BRIDGE_PEER, then peers.codex (or a flat peer) per config; None when the user named none."""
    candidates = [env.get("AGENT_BRIDGE_PEER")]
    for cfg in configs:
        peers = cfg.get("peers") if isinstance(cfg.get("peers"), dict) else {}
        candidates += [peers.get("codex"), cfg.get("peer")]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def resolve_peer(cwd, env, configs):
    """The explicit name, else codex-<basename of cwd>. The default is derived: the Bridge may give it a suffix."""
    explicit = explicit_peer(env, configs)
    if explicit is not None:
        return explicit
    name = UNSAFE.sub("-", os.path.basename(os.path.normpath(cwd))).strip(" .")
    return "codex-" + (name or "workspace")


def one(value):
    return " ".join(str(value or "").split())


def block(m, tx, body=None):
    """Meta line and refs, then the body when given (a short block has no body)."""
    refs = ", ".join(one(ref) for ref in m.get("refs") or [])[:200]
    lines = [tx["meta"].format(id=m.get("id"), sender=one(m.get("from")), summary=one(m.get("summary")))]
    if refs:
        lines.append(f"refs: {refs}")
    return "\n".join(lines + ([body] if body is not None else []))


def tail(peer, msgs, tx):
    """The reply line: concrete when the batch is one message, generic for several."""
    if len(msgs) == 1:
        return tx["tail_one"].format(peer=peer, to=one(msgs[0].get("from")), id=one(msgs[0].get("id")))
    return tx["tail"].format(peer=peer)


def render(msgs, peer):
    """Header, then one block per message: its full body while the whole text fits LIMIT, else a short block."""
    tx = TEXT[lang()]
    shorts = [block(m, tx) + (tx["not_inlined"] if m.get("body") else "") for m in msgs]
    blocks = list(shorts)

    def text():
        return "\n".join([tx["head"].format(peer=peer, n=len(msgs)), *blocks, tail(peer, msgs, tx)])

    for i, m in enumerate(msgs):
        blocks[i] = block(m, tx, str(m.get("body") or ""))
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
    derived = explicit_peer(env, configs) is None  # the Bridge picks the final name for a folder-based default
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

    # Isolation: a peer held busy by another conversation (a parent mid-turn, or a subagent thread) is not ours to touch.
    # For a derived name the session that already holds a name of this folder is exempt (it is ours, not a stranger).
    code, board = call("GET", "/api/peers")
    if code != 200:
        return {}
    mine = next((r for r in board.get("peers", []) if r.get("peer") == peer), None)
    held_by_us = derived and any(
        r.get("handle") == session and (r.get("peer") == peer or str(r.get("peer")).startswith(peer + "-"))
        for r in board.get("peers", []))
    if mine and mine.get("handle") != session and mine.get("status") == "busy" and not held_by_us:
        return {}
    fields = {"peer": peer, "runtime": "codex", "handle": session, "workspace": cwd,
              "status": "idle" if stop else "busy", "meta": push_meta(env)}
    if derived:
        fields["derived"] = True
    code, view = call("POST", "/api/peers/register", fields)
    if code != 200:
        return {}
    peer = (view or {}).get("peer") or peer  # the final name: every later call and the prompt use it
    fields["peer"] = peer
    if stop:
        if payload.get("stop_hook_active") is True:  # this Stop follows our own block: never block twice
            return {}
        # A pending message keeps the turn going; what the turn-start pull took is already acked.
        query = {"to": peer, "state": "pending", "deliverable": "true", "limit": 1}  # not on paused pairs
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
