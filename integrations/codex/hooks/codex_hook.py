"""Codex lifecycle hook for the Agent Bridge. Stdlib only, fail-open.

`python codex_hook.py <SessionStart|UserPromptSubmit|Stop>`, the event's JSON on stdin. stdout is one JSON
object: `{}` unless there is something to inject (SessionStart, UserPromptSubmit: pending Bridge messages as
additionalContext) or a request to keep the turn going (Stop: a block whose reason is the rendered request).
A sibling of .agents/plugins/agent-bridge/scripts/agy_hook.py; the helpers are copied, not imported.

Delivery contract (spec bridge-delivery-redesign, WP-C): a pull only takes a lease (lease_sec). The ids it injected go
to a state file; the NEXT hook call of the same session (UserPromptSubmit or Stop) acks them first, so a message the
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
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
LIMIT = 6000     # cap on the injected text
PULL_LIMIT = 10  # one pull marks at most this many delivered; each gets a block, so each is shown and acked
LEASE_SEC = 1800  # the claim lease asked of the Bridge; the next hook call confirms inside it, or the Bridge takes it back
STATE_MAX_AGE_SEC = 7 * 86400  # a state file untouched this long is deleted (prune_state_dir)
PRUNE_MAX = 10                # state files one hook run deletes at most
PRUNE_BUDGET_SEC = 0.2        # the time it may spend on that, after its answer is written
SEEN_MAX = 500    # confirmed ids kept per session, for dedupe
RUNTIME = "codex"
ACK_RESERVE = 0.5  # the confirming acks leave this much of the budget for the registration and the pull
NACK_REASON = "the session started again before the injection was confirmed"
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
        "notice": "[agent-bridge] The peer name {wanted} is {why}, so this session is registered as {final}. "
                  "Messages addressed to {wanted} go to the other holder, not here; reply from this session with "
                  "send_message(from_peer='{final}', ...). (Shown once.)",
        "why_busy": "held by another busy session", "why_taken": "already taken by an online session",
    },
    "zh": {
        "head": "[agent-bridge] 你（Peer {peer}）收到 {n} 条新消息。这是 Bridge 的投递，不是用户输入。",
        "tail": "回复用 MCP 工具 send_message(from_peer='{peer}', to=<from>, body=..., reply_to=<id>)；不需要接话就不要回「收到」。",
        "tail_one": "回复用 MCP 工具 send_message(from_peer='{peer}', to='{to}', body=..., reply_to='{id}')；不需要接话就不要回「收到」。",
        "meta": "--- {id} · 来自 {sender} · 摘要: {summary}",
        "not_inlined": "\n（正文未内联）",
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
    path = state_path(env, session)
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

    def ack(msgs):
        for m in msgs:  # best effort: a failed ack costs nothing the lease does not give back
            try:
                call("POST", f"/api/messages/{urllib.parse.quote(str(m.get('id')), safe='')}/ack", {"peer": peer})
            except Exception:
                break

    def pull():
        """The pending messages for the peer on a lease (not acked here), minus the ids injected before: those are
        acked and dropped (a lease that expired, an ack that failed). The rest are the ones to inject."""
        query = {"to": peer, "state": "pending", "mark_delivered": "true", "limit": PULL_LIMIT,
                 "lease_sec": LEASE_SEC}
        code, pulled = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
        msgs = (pulled.get("messages") if code == 200 else None) or []
        known = set(state["seen"]) | {e["id"] for e in state["pending"]}
        ack([m for m in msgs if str(m.get("id")) in known])
        return [m for m in msgs if str(m.get("id")) not in known]

    def remember(fresh, notice):
        """Record what is about to be injected; the next call acks it. False when it cannot be recorded: then the
        fresh ones are acked now (nothing could confirm them later), as the hook always did."""
        if notice is not None:
            state["notified"] = peer
        state["pending"] += [pending_entry(m, peer) for m in fresh]
        if save_state(path, state):
            return True
        ack(fresh)
        return False

    def with_notice(text, notice):
        return text if notice is None else notice + ("\n" + text if text else "")

    # What the previous call injected is confirmed now (UserPromptSubmit, Stop: the host went on, so it was shown). A
    # SessionStart may follow a crash: it confirms nothing and hands the ids back, so the Bridge delivers them again.
    if event == "SessionStart":
        if give_back(state, call, deadline):
            save_state(path, state)
    elif state["pending"] and confirm(state, call, deadline):
        save_state(path, state)
    # Isolation: a peer held busy by another conversation (a parent mid-turn, or a subagent thread) is not ours to touch.
    # For a derived name the session that already holds a name of this folder is exempt (it is ours, not a stranger).
    code, board = call("GET", "/api/peers")
    if code != 200:
        return {}
    mine = next((r for r in board.get("peers", []) if r.get("peer") == peer), None)
    held_by_us = derived and any(
        r.get("handle") == session and (r.get("peer") == peer or str(r.get("peer")).startswith(peer + "-"))
        for r in board.get("peers", []))
    wanted, why = peer, None  # why: set when an explicit name could not be had and a suffixed one is used instead
    if mine and mine.get("handle") != session and mine.get("status") == "busy" and not held_by_us:
        if derived:
            return {}  # a default folder name: this is a stranger in our folder (a subagent thread), left alone
        derived, why = True, "why_busy"  # an explicit name is no longer dropped silently: a suffix, and a notice
    fields = {"peer": peer, "runtime": "codex", "handle": session, "workspace": cwd,
              "status": "idle" if stop else "busy", "meta": push_meta(env)}
    if derived:
        fields["derived"] = True
    code, view = call("POST", "/api/peers/register", fields)
    if code == 409 and not fields.get("derived"):  # peer_name_taken: the same answer as a busy holder
        fields["derived"], why = True, "why_taken"
        code, view = call("POST", "/api/peers/register", fields)
    if code != 200:
        return {}
    peer = (view or {}).get("peer") or peer  # the final name: every later call and the prompt use it
    fields["peer"] = peer
    notice = None
    if why and peer != wanted and state["notified"] != peer:
        tx = TEXT[lang()]
        notice = tx["notice"].format(wanted=wanted, final=peer, why=tx[why])
    if stop:
        if payload.get("stop_hook_active") is True:  # this Stop follows our own block: never block twice
            return {}
        # A pending message keeps the turn going; what the turn-start pull took was confirmed at the top of this call.
        query = {"to": peer, "state": "pending", "deliverable": "true", "limit": 1}  # not on paused pairs
        code, waiting = call("GET", "/api/messages?" + urllib.parse.urlencode(query))
        if code != 200 or not waiting.get("messages"):
            return {}
        msgs = pull()
        if not msgs:
            return {}
        text = with_notice(render(msgs, peer), notice)
        remember(msgs, notice)
        try:  # the messages are leased and recorded already: never let this lose them
            call("POST", "/api/peers/register", {**fields, "status": "busy"})  # the turn goes on
        except Exception:
            pass
        return {"decision": "block", "reason": text}
    msgs = pull()
    if not msgs and notice is None:
        return {}
    text = with_notice(render(msgs, peer) if msgs else "", notice)
    if not remember(msgs, notice) and not msgs:
        return {}  # a notice that cannot be remembered would repeat on every call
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
    prune_state_dir(state_dir(os.environ))  # after the answer, within its own small budget


if __name__ == "__main__":
    main()
