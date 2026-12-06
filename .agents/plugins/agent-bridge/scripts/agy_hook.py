"""Antigravity lifecycle hook for the Agent Bridge. Stdlib only, fail-open.

`python scripts/agy_hook.py <SessionStart|PreInvocation|Stop>`, cwd = plugin root. stdout is one JSON
object: `{}` unless there is something new to inject (Stop: a request to continue).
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
LIMIT = 6000     # cap on the injected text
PULL_LIMIT = 10  # one pull marks at most this many delivered; each gets a block, so each is shown and acked
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
TEXT = {
    "en": {
        "head": "[agent-bridge] You (peer {peer}) received {n} new message(s). This is delivery from the Bridge, not user input.",
        "tail": "To reply, use the MCP tool send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>). If no reply is needed, do not just say \"received\".",
        "meta": "--- {id} · from {sender} · summary: {summary}",
        "not_inlined": "\n(body not inlined)",
        "continue": "[agent-bridge] New Bridge messages arrived. Read the next injected message and handle it.",
    },
    "zh": {
        "head": "[agent-bridge] 你（Peer {peer}）收到 {n} 条新消息。这是 Bridge 的投递，不是用户输入。",
        "tail": "回复用 MCP 工具 send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>)；不需要接话就不要回「收到」。",
        "meta": "--- {id} · 来自 {sender} · 摘要: {summary}",
        "not_inlined": "\n（正文未内联）",
        "continue": "[agent-bridge] 收到新的 Bridge 消息，请查看下一条注入消息并处理。",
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


def read_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def explicit_peer(env, configs):
    """AGENT_BRIDGE_PEER, then peers.antigravity (or a flat peer) per config; None when the user named none."""
    candidates = [env.get("AGENT_BRIDGE_PEER")]
    for cfg in configs:
        peers = cfg.get("peers") if isinstance(cfg.get("peers"), dict) else {}
        candidates += [peers.get("antigravity"), cfg.get("peer")]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def resolve_peer(cwd, env, configs):
    """The explicit name, else agy-<basename>. The default is derived: the Bridge may give it a suffix."""
    explicit = explicit_peer(env, configs)
    if explicit is not None:
        return explicit
    name = UNSAFE.sub("-", os.path.basename(os.path.normpath(cwd))).strip(" .")
    return "agy-" + (name or "workspace")


def one(value):
    return " ".join(str(value or "").split())


def block(m, tx, body=None):
    """Meta line and refs, then the body when given (a short block has no body)."""
    refs = ", ".join(one(ref) for ref in m.get("refs") or [])[:200]
    lines = [tx["meta"].format(id=m.get("id"), sender=one(m.get("from")), summary=one(m.get("summary")))]
    if refs:
        lines.append(f"refs: {refs}")
    return "\n".join(lines + ([body] if body is not None else []))


def render(msgs, peer):
    """Header, then one block per message: its full body while the whole text fits LIMIT, else a short block."""
    tx = TEXT[lang()]
    shorts = [block(m, tx) + (tx["not_inlined"] if m.get("body") else "") for m in msgs]
    blocks = list(shorts)

    def text():
        return "\n".join([tx["head"].format(peer=peer, n=len(msgs)), *blocks, tx["tail"].format(peer=peer)])

    for i, m in enumerate(msgs):
        blocks[i] = block(m, tx, str(m.get("body") or ""))
        if len(text()) > LIMIT:
            blocks[i] = shorts[i]
    return text()[:LIMIT]


def _skip_non_peer_conversation(conv, payload, env, deadline):
    """Return True when `conv` is a subagent or ephemeral (/btw) conversation that must never claim a Peer."""
    if payload.get("parentConversationId"):
        return True
    addr, token = env.get("ANTIGRAVITY_LS_ADDRESS"), env.get("ANTIGRAVITY_CSRF_TOKEN")
    if not (addr and token):
        return False
    left = deadline - time.monotonic()
    if left <= 0:
        return False
    base = addr if addr.startswith(("http://", "https://")) else "http://" + addr
    parts = urllib.parse.urlsplit(base)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = None
    try:
        conn = conn_cls(parts.netloc, timeout=min(1.0, left))
        conn.request(
            "POST",
            "/product.v1.ConversationService/GetConversation",
            body=json.dumps({"conversationId": conv}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                     "x-antigravity-csrf-token": token},
        )
        resp = conn.getresponse()
        raw = resp.read()
    except Exception:
        return False  # fail-open if LS is unreachable
    finally:
        if conn is not None:
            conn.close()
    if resp.status == 404:  # ephemeral (/btw) conversation not addressable via ConversationService
        return True
    if resp.status != 200:
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    meta = data.get("metadata") if isinstance(data, dict) else None
    if not isinstance(meta, dict):
        return False
    if meta.get("parentConversationId"):
        return True
    # Workflow child conversations omit parentConversationId but point rootConversationId at their parent.
    root = meta.get("rootConversationId")
    return bool(isinstance(root, str) and root and root != conv)


def handle(event, payload, env):
    wp = payload.get("workspacePaths")
    cwd = payload.get("cwd") or (wp[0] if isinstance(wp, list) and wp else "")  # SessionStart's list omits cwd
    conv = payload.get("conversationId")
    if not (isinstance(conv, str) and conv):
        return {}
    cwd = cwd if isinstance(cwd, str) else ""
    names = (".agent-bridge.local.json", ".agent-bridge.json")
    configs = [read_json(os.path.join(cwd, name)) for name in names] if cwd else []
    urls = [env.get("AGENT_BRIDGE_URL"), *(cfg.get("bridge_url") for cfg in configs)]
    url = next((u.strip() for u in urls if isinstance(u, str) and u.strip()), "http://127.0.0.1:7788")
    host, stop = urllib.parse.urlsplit(url.rstrip("/")), event == "Stop"
    per_call, budget = (2.0, 4.0) if event == "SessionStart" else (0.5, 1.5)
    deadline = time.monotonic() + budget
    if _skip_non_peer_conversation(conv, payload, env, deadline):
        return {}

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

    # Isolation: a peer held busy by another conversation (a subagent, or a parent mid-turn) is not ours to touch.
    code, board = call("GET", "/api/peers")
    if code != 200:
        return {}
    # A session opened by agent-bridge-session was registered in advance under its chosen name, bound to this
    # conversation; it may have no workspace of its own (an App conversation outside any project).
    bound = next((r for r in board.get("peers", [])
                  if r.get("handle") == conv and r.get("runtime") == "antigravity"), None)
    derived = False  # a folder-based default: the Bridge picks the final name (a session in the folder may hold it)
    if bound is not None:
        peer, cwd = bound["peer"], cwd or str(bound.get("workspace") or "")
    elif cwd:
        peer = resolve_peer(cwd, env, configs)
        derived = explicit_peer(env, configs) is None
    else:
        # Top-level conversation without an active workspace (e.g. forked or Playground session):
        # _skip_non_peer_conversation already filtered out subagents, workflow children, and /btw.
        explicit = explicit_peer(env, configs)
        peer = explicit if explicit is not None else "agy-session"
        derived = explicit is None
    mine = next((r for r in board.get("peers", []) if r.get("peer") == peer), None)
    # Explicit names never hijack a busy holder; derived names get a unique -<4hex> suffix on the Bridge instead.
    if not derived and mine and mine.get("handle") != conv and mine.get("status") == "busy":
        return {}
    fields = {"peer": peer, "runtime": "antigravity", "handle": conv, "workspace": cwd, "status": "idle" if stop else "busy"}
    where = " ".join(str(payload.get(k) or "") for k in ("transcriptPath", "artifactDirectoryPath"))
    if where.strip():  # the App's sidecar relays only to App conversations
        fields["meta"] = {"surface": "cli" if "antigravity-cli" in where else "app"}
    if derived:
        fields["derived"] = True
    registered = call("POST", "/api/peers/register", fields)
    if registered[0] != 200:
        return {}
    peer = (registered[1] or {}).get("peer") or peer  # the final name: the pull, the acks and the prompt use it
    if stop:
        if payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("continuationActive"):
            return {}
        # Hand pending messages to the next PreInvocation so all message injection goes through one path.
        query = {"to": peer, "state": "pending", "deliverable": "true", "limit": 1}  # not on paused pairs
        code, waiting = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
        if code == 200 and waiting.get("messages"):
            return {"decision": "continue", "reason": TEXT[lang()]["continue"]}
        return {}
    query = {"to": peer, "state": "pending", "mark_delivered": "true", "limit": PULL_LIMIT}
    code, pulled = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
    msgs = pulled.get("messages") if code == 200 else None
    if not msgs:
        return {}
    text = render(msgs, peer)
    result = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    for m in msgs:  # best effort, after the text is built: a failed ack must not cost the injection
        try:
            call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack", {"peer": peer})
        except Exception:
            break
    return result


def main():
    result = {}
    try:
        text = sys.stdin.buffer.read().decode("utf-8-sig")
        if os.environ.get("AGENT_BRIDGE_AGY_DUMP_HOOK"):  # sample switch: stdin as one line per call
            import tempfile  # imported only for this switch, so a normal hook start does not pay for it
            dump = os.path.join(tempfile.gettempdir(), "agent-bridge-agy-hook-samples.jsonl")
            with open(dump, "a", encoding="utf-8") as fh:
                fh.write(text.replace("\r", "").replace("\n", " ") + "\n")
        payload = json.loads(text) if text.strip() else {}
        payload = payload if isinstance(payload, dict) else {}
        event = sys.argv[1] if len(sys.argv) > 1 else payload.get("hookEventName")
        if event in ("SessionStart", "PreInvocation", "Stop"):
            result = handle(event, payload, os.environ)
    except Exception:  # fail-open: any failure looks like an absent Bridge
        if os.environ.get("AGENT_BRIDGE_DEBUG"):
            import traceback  # imported only here: it costs ~25 ms at every hook start

            traceback.print_exc()
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))  # one object, no newline
    sys.stdout.flush()


if __name__ == "__main__":
    main()
