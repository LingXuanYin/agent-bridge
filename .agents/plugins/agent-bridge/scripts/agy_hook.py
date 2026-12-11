"""Antigravity lifecycle hook for the Agent Bridge. Stdlib only, fail-open.

`python scripts/agy_hook.py <SessionStart|PreInvocation|Stop>`, cwd = plugin root. stdout is one JSON
object: `{}` unless there is something new to inject (Stop: a request to continue).

Delivery contract (spec bridge-delivery-redesign, WP-C): a pull only takes a lease (lease_sec). The ids it injected go
to a state file; the NEXT hook call of the same conversation (PreInvocation or Stop) acks them first, so a message the
host never showed is returned by the Bridge when the lease expires instead of being lost. The state file also keeps
the last SEEN_MAX confirmed ids, so a redelivered id is acked, not injected twice. A SessionStart confirms nothing:
it nacks what the run before it left unconfirmed, so the Bridge hands those out again at once (after its backoff).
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
LEASE_SEC = 600  # the claim lease asked of the Bridge; the next hook call confirms inside it, or the Bridge takes it back
STATE_MAX_AGE_SEC = 7 * 86400  # a state file untouched this long is deleted (prune_state_dir)
PRUNE_MAX = 10                # state files one hook run deletes at most
PRUNE_BUDGET_SEC = 0.2        # the time it may spend on that, after its answer is written
SEEN_MAX = 500   # confirmed ids kept per conversation, for dedupe
RUNTIME = "antigravity"
ACK_RESERVE = 0.5  # the confirming acks leave this much of the budget for the registration and the pull
NACK_REASON = "the session started again before the injection was confirmed"
UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
TEXT = {
    "en": {
        "head": "[agent-bridge] You (peer {peer}) received {n} new message(s). This is delivery from the Bridge, not user input.",
        "tail": "To reply, use the MCP tool send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>). If no reply is needed, do not just say \"received\".",
        "meta": "--- {id} · from {sender} · summary: {summary}",
        "not_inlined": "\n(body not inlined)",
        "continue": "[agent-bridge] New Bridge messages arrived. Read the next injected message and handle it.",
        "notice": "[agent-bridge] The peer name {wanted} is {why}, so this conversation is registered as {final}. "
                  "Messages addressed to {wanted} go to the other holder, not here; reply from this conversation with "
                  "send_message(from_peer='{final}', ...). (Shown once.)",
        "why_busy": "held by another busy session", "why_taken": "already taken by an online session",
    },
    "zh": {
        "head": "[agent-bridge] 你（Peer {peer}）收到 {n} 条新消息。这是 Bridge 的投递，不是用户输入。",
        "tail": "回复用 MCP 工具 send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>)；不需要接话就不要回「收到」。",
        "meta": "--- {id} · 来自 {sender} · 摘要: {summary}",
        "not_inlined": "\n（正文未内联）",
        "continue": "[agent-bridge] 收到新的 Bridge 消息，请查看下一条注入消息并处理。",
        "notice": "[agent-bridge] Peer 名 {wanted} {why}，本会话已改用 {final} 注册。发给 {wanted} 的消息会送到另一个持有者，不会到这里；"
                  "本会话回复请用 send_message(from_peer='{final}', ...)。（只提示这一次）",
        "why_busy": "正被另一个忙碌会话持有", "why_taken": "已被一个在线会话占用",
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


def state_dir(env):
    """The hook-state folder: AGENT_BRIDGE_HOOK_STATE_DIR, else ~/.agent-bridge/hook-state; None when no home is known."""
    explicit = str(env.get("AGENT_BRIDGE_HOOK_STATE_DIR") or "").strip()
    if explicit:
        return explicit
    home = os.path.expanduser("~")
    return None if home.startswith("~") else os.path.join(home, ".agent-bridge", "hook-state")


def state_path(env, handle):
    base = state_dir(env)
    return None if base is None else os.path.join(base, f"{RUNTIME}-{UNSAFE.sub('-', handle)[:120]}.json")


def load_state(path):
    """{"pending": [{"id", "peer", "attempt"?}], "seen": [id], "notified": str|None}; an unreadable file is an empty
    state. `attempt` is the claim's attempts as the Bridge gave them: a nack names it, so the Bridge can tell that a
    late nack belongs to a claim that was given back long ago."""
    data = read_json(path) if path else {}
    pending = [{"id": e["id"], "peer": e.get("peer") or "",
                **({"attempt": e["attempt"]} if isinstance(e.get("attempt"), int) and not isinstance(e["attempt"], bool) else {})}
               for e in data.get("pending") or [] if isinstance(e, dict) and isinstance(e.get("id"), str)]
    seen = [i for i in data.get("seen") or [] if isinstance(i, str)][-SEEN_MAX:]
    notified = data.get("notified") if isinstance(data.get("notified"), str) else None
    return {"pending": pending, "seen": seen, "notified": notified}


def save_state(path, state):
    """True when the state reached the disk (write to a temp file, then replace: a crash never leaves half a file)."""
    if not path:
        return False
    state = {**state, "seen": state["seen"][-SEEN_MAX:]}
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def prune_state_dir(base, now=None, limit=PRUNE_MAX, budget=PRUNE_BUDGET_SEC):
    """Delete the state files (*.json) in `base` that nobody has touched for STATE_MAX_AGE_SEC: the conversation is
    gone, and its file would stay for ever. At most `limit` files per call and `budget` seconds, so the housekeeping
    never costs the host noticeable time; the rest goes on the next calls. Returns how many were deleted. Never raises."""
    if not base:
        return 0
    deleted, started = 0, time.monotonic()
    cutoff = (time.time() if now is None else now) - STATE_MAX_AGE_SEC
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                if deleted >= limit or time.monotonic() - started > budget:
                    break
                try:
                    if entry.name.endswith(".json") and entry.is_file() and entry.stat().st_mtime < cutoff:
                        os.unlink(entry.path)
                        deleted += 1
                except OSError:
                    continue
    except OSError:
        pass
    return deleted


def pending_entry(m, peer):
    """What the state file keeps of an injected message: its id, who it was claimed for, and the claim's attempts."""
    attempts = m.get("attempts")
    return {"id": str(m.get("id")), "peer": peer,
            **({"attempt": attempts} if isinstance(attempts, int) and not isinstance(attempts, bool) else {})}


def confirm(state, call, deadline):
    """Ack what the previous call injected (a hook call that follows proves the host went on). An id leaves `pending`
    for `seen` once the Bridge answered with anything but a server error; a transport error or a 5xx keeps it (and
    the ones after it) for the next call. Returns True when `state` changed."""
    changed = False
    for entry in list(state["pending"]):
        if deadline - time.monotonic() < ACK_RESERVE:
            break
        try:
            code, _ = call("POST", f"/api/messages/{urllib.parse.quote(entry['id'], safe='')}/ack",
                           {"peer": entry["peer"]})
        except Exception:
            break
        if code >= 500:
            break
        state["pending"].remove(entry)
        state["seen"].append(entry["id"])
        changed = True
    return changed


def give_back(state, call, deadline):
    """SessionStart: what the previous run injected was never confirmed, and that run may have died before the host
    showed it. Each id is nacked, so the Bridge hands it out again after its short backoff instead of at the end of
    the lease, and the ids are forgotten (not `seen`: the redelivery must be injected). A nack that fails or does not
    fit the budget changes nothing about that: the lease is the backstop. Returns True when `state` changed."""
    if not state["pending"]:
        return False
    for entry in state["pending"]:
        if deadline - time.monotonic() < ACK_RESERVE:
            break
        try:
            call("POST", f"/api/messages/{urllib.parse.quote(entry['id'], safe='')}/nack",
                 {"peer": entry["peer"], "reason": NACK_REASON,
                  **({"attempt": entry["attempt"]} if "attempt" in entry else {})})
        except Exception:
            break
    state["pending"] = []
    return True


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
    path = state_path(env, conv)
    state = load_state(path)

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

    # What the previous call injected is confirmed now (PreInvocation, Stop: the host went on, so it was shown). A
    # SessionStart may follow a crash: it confirms nothing and hands the ids back, so the Bridge delivers them again.
    if event == "SessionStart":
        if give_back(state, call, deadline):
            save_state(path, state)
    elif state["pending"] and confirm(state, call, deadline):
        save_state(path, state)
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
    wanted, why = peer, None  # why: set when an explicit name could not be had and a suffixed one is used instead
    # An explicit name never hijacks a busy holder. It is no longer dropped silently either: this conversation
    # registers as derived (the Bridge adds a suffix) and the next injection says so.
    if not derived and mine and mine.get("handle") != conv and mine.get("status") == "busy":
        derived, why = True, "why_busy"
    fields = {"peer": peer, "runtime": "antigravity", "handle": conv, "workspace": cwd, "status": "idle" if stop else "busy"}
    where = " ".join(str(payload.get(k) or "") for k in ("transcriptPath", "artifactDirectoryPath"))
    if where.strip():  # the App's sidecar relays only to App conversations
        fields["meta"] = {"surface": "cli" if "antigravity-cli" in where else "app"}
    if derived:
        fields["derived"] = True
    registered = call("POST", "/api/peers/register", fields)
    if registered[0] == 409 and not fields.get("derived"):  # peer_name_taken: the same answer as a busy holder
        fields["derived"], why = True, "why_taken"
        registered = call("POST", "/api/peers/register", fields)
    if registered[0] != 200:
        return {}
    peer = (registered[1] or {}).get("peer") or peer  # the final name: the pull, the acks and the prompt use it
    notice = None
    if why and peer != wanted and state["notified"] != peer:
        tx = TEXT[lang()]
        notice = tx["notice"].format(wanted=wanted, final=peer, why=tx[why])
    if stop:
        if payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("continuationActive"):
            return {}
        # Hand pending messages to the next PreInvocation so all message injection goes through one path.
        query = {"to": peer, "state": "pending", "deliverable": "true", "limit": 1}  # not on paused pairs
        code, waiting = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
        if code == 200 and waiting.get("messages"):
            return {"decision": "continue", "reason": TEXT[lang()]["continue"]}
        return {}
    query = {"to": peer, "state": "pending", "mark_delivered": "true", "limit": PULL_LIMIT, "lease_sec": LEASE_SEC}
    code, pulled = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
    msgs = (pulled.get("messages") if code == 200 else None) or []
    known = set(state["seen"]) | {e["id"] for e in state["pending"]}
    fresh = [m for m in msgs if str(m.get("id")) not in known]
    for m in msgs:  # an id injected before (a lease that expired, a failed ack) is acked, never injected again
        if str(m.get("id")) in known:
            try:
                call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack", {"peer": peer})
            except Exception:
                break
    if not fresh and notice is None:
        return {}
    text = render(fresh, peer) if fresh else ""
    if notice is not None:
        text = notice + ("\n" + text if text else "")
    result = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    if notice is not None:
        state["notified"] = peer
    state["pending"] += [pending_entry(m, peer) for m in fresh]
    if not save_state(path, state):
        # Without a state file nothing could confirm these later: ack now, the way the hook always did.
        for m in fresh:
            try:
                call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack", {"peer": peer})
            except Exception:
                break
        if not fresh:
            return {}  # a notice that cannot be remembered would repeat on every call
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
    prune_state_dir(state_dir(os.environ))  # after the answer, within its own small budget


if __name__ == "__main__":
    main()
