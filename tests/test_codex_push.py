"""The Codex push: the Bridge runs `codex queue` for a message to a Codex peer with meta.push, one message at a time per
peer and in order; success acks, failure gives the message back to the hooks. A fake codex (a Python script that
records its argv and env) stands in for the real binary; the real argv is kept and only its program is swapped."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from agent_bridge import codex_push
from agent_bridge.service import _pair_key

CJK = r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]"  # CJK ideographs, CJK punctuation, fullwidth forms
ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "integrations" / "codex" / "hooks" / "codex_hook.py"
PEER = "codex-a"
TOKEN = "t" * 64

FAKE = '''\
import json, os, sys
with open(os.environ["FAKE_CODEX_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "token": os.environ.get("AGENT_BRIDGE_CODEX_TOKEN")}) + "\\n")
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
if mode == "fail":
    print("error: thread not found", file=sys.stderr)
    sys.exit(1)
if mode == "warn":  # `queue --resume` failed: exit 0, no Queued line
    print("warning: could not resume thread")
    sys.exit(0)
print("Queued message q-1 for thread " + sys.argv[sys.argv.index("--thread") + 1] + ".")
'''


def load_hook():
    spec = importlib.util.spec_from_file_location("codex_hook_for_push_test", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    """Route codex_push.queue_argv through the fake script; returns the list the fake appends its calls to."""
    script = tmp_path / "fake_codex.py"
    script.write_text(FAKE, encoding="utf-8")
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    real = codex_push.queue_argv
    monkeypatch.setattr(codex_push, "queue_argv",
                        lambda codex, remote, handle, text: [sys.executable, str(script),
                                                             *real(codex, remote, handle, text)])

    def calls() -> list[dict]:
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return calls


@pytest.fixture
def push_meta(tmp_path, monkeypatch) -> dict:
    """A push target the Bridge accepts: codex is an absolute codex.exe path, the token file is in the Codex state dir."""
    state = tmp_path / "codex-state"
    state.mkdir()
    monkeypatch.setenv(codex_push.STATE_ENV, str(state))
    token_file = state / "token.txt"
    token_file.write_text(TOKEN, encoding="utf-8")
    return {"push": {"remote": "ws://127.0.0.1:17799", "token_file": str(token_file),
                     "codex": str(tmp_path / "bin" / "codex.exe")}}


def register(bridge, tmp_path, *, handle="thread-1", meta=None, status="idle", peer=PEER, takeover=False):
    return bridge.register_peer(peer, "codex", handle, str(tmp_path), status=status, meta=meta, takeover=takeover)


def run(coro):
    return asyncio.run(coro)


async def settle(bridge) -> None:
    """Wait until no push drain is running (a drain may start another while it runs)."""
    while bridge._push_tasks:
        await asyncio.gather(*list(bridge._push_tasks.values()), return_exceptions=True)


def delivery(bridge, message_id, peer=PEER) -> str:
    return next(d["state"] for d in bridge.get_message(message_id)["deliveries"] if d["peer"] == peer)


def test_push_argv_is_exact_token_only_in_env_and_the_message_is_acked(make_bridge, tmp_path, push_meta, fake_codex,
                                                                       monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)

    async def main():
        message, _ = bridge.send_message("alpha", PEER, "请看 spec 第 6 节")
        await settle(bridge)
        return message["id"]

    message_id = run(main())
    (call,) = fake_codex()
    text = f"[agent-bridge] alpha · {message_id}\n请看 spec 第 6 节\n" + codex_push.TEXT["zh"]["tail_one"].format(
        peer=PEER, to="alpha", id=message_id)
    assert call["argv"] == [push_meta["push"]["codex"], "queue", "--remote", "ws://127.0.0.1:17799", "--remote-auth-token-env",
                            "AGENT_BRIDGE_CODEX_TOKEN", "--thread", "thread-1", "--message", text, "--resume"]
    assert call["token"] == TOKEN and TOKEN not in json.dumps(call["argv"])
    assert delivery(bridge, message_id) == "acked"


def test_failure_gives_the_message_back_and_the_hook_pull_gets_it(make_bridge, tmp_path, push_meta, fake_codex,
                                                                 monkeypatch):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)
    monkeypatch.setenv("FAKE_CODEX_MODE", "fail")

    async def first():
        message, _ = bridge.send_message("alpha", PEER, "one")
        await settle(bridge)
        return message["id"]

    first_id = run(first())
    assert delivery(bridge, first_id) == "pending"
    # The hook's pull (turn start) takes it: it is still pending and marks it delivered.
    pulled = bridge.get_messages(to=PEER, state="pending", mark_delivered=True)["messages"]
    assert [m["id"] for m in pulled] == [first_id]
    failed = pulled[0]["deliveries"][0]
    assert (failed["attempts"], failed["claimed_by"]) == (2, "thread-1")  # the push was a claim too; the pull is the second
    bridge.ack_message(first_id, PEER)  # the hook acks what it injected; unacked, a new handle would get it again

    async def repeat():
        # Hook events re-register with the same handle and meta: no push is retried for this peer.
        register(bridge, tmp_path, meta=push_meta)
        bridge.send_message("alpha", PEER, "two")
        await settle(bridge)

    monkeypatch.setenv("FAKE_CODEX_MODE", "ok")
    run(repeat())
    assert len(fake_codex()) == 1  # only the failed attempt so far

    async def new_handle():
        # a new session takes the name over (the old one is still online): the push resumes
        register(bridge, tmp_path, handle="thread-2", meta=push_meta, takeover=True)
        await settle(bridge)

    run(new_handle())
    (_, second) = fake_codex()
    assert second["argv"][second["argv"].index("--thread") + 1] == "thread-2"
    assert "two" in second["argv"][second["argv"].index("--message") + 1]


def test_warning_without_the_queued_line_is_a_failure(make_bridge, tmp_path, push_meta, fake_codex, monkeypatch):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)
    monkeypatch.setenv("FAKE_CODEX_MODE", "warn")

    async def main():
        message, _ = bridge.send_message("alpha", PEER, "resume may fail")
        await settle(bridge)
        return message["id"]

    message_id = run(main())
    assert len(fake_codex()) == 1
    assert delivery(bridge, message_id) == "pending"


def test_paused_pair_is_not_pushed(make_bridge, tmp_path, push_meta, fake_codex, clock):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)
    bridge._db.ensure_thread(_pair_key("alpha", PEER))
    bridge._db.set_paused(_pair_key("alpha", PEER), "2026-12-01T00:00:00Z", "rate_limit_exceeded")

    async def main():
        message, _ = bridge.send_message("alpha", PEER, "held")
        await settle(bridge)
        return message["id"]

    message_id = run(main())
    assert fake_codex() == []
    assert delivery(bridge, message_id) == "pending"


def test_resume_pushes_what_the_pause_held(make_bridge, tmp_path, push_meta, fake_codex):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)
    bridge._db.ensure_thread(_pair_key("alpha", PEER))
    bridge._db.set_paused(_pair_key("alpha", PEER), "2026-12-01T00:00:00Z", "rate_limit_exceeded")

    async def main():
        bridge.send_message("alpha", PEER, "held")
        await settle(bridge)
        bridge.resume_pair("alpha", PEER)
        await settle(bridge)

    run(main())
    (call,) = fake_codex()
    assert "held" in call["argv"][call["argv"].index("--message") + 1]


def test_messages_are_pushed_one_at_a_time_in_order(make_bridge, tmp_path, push_meta, fake_codex):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)

    async def main():
        for body in ("first", "second", "third"):
            bridge.send_message("alpha", PEER, body)  # all three before any push has run
        await settle(bridge)

    run(main())
    bodies = [call["argv"][call["argv"].index("--message") + 1].split("\n")[1] for call in fake_codex()]
    assert bodies == ["first", "second", "third"]


def test_recipient_without_meta_push_is_untouched(make_bridge, tmp_path, push_meta, fake_codex):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)
    register(bridge, tmp_path, handle="thread-plain", peer="codex-plain")  # no meta: never pushed

    async def main():
        message, _ = bridge.send_message("alpha", "codex-plain", "quiet")
        await settle(bridge)
        return message["id"]

    message_id = run(main())
    assert fake_codex() == []
    assert delivery(bridge, message_id, "codex-plain") == "pending"


def test_idle_peer_past_the_offline_window_is_still_pushed(make_bridge, tmp_path, push_meta, fake_codex, clock):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta, status="idle")
    clock.advance(181)  # an idle Codex session does not refresh last_seen_at; the computed status says offline

    async def main():
        bridge.send_message("alpha", PEER, "wake up")
        await settle(bridge)

    run(main())
    assert len(fake_codex()) == 1


def test_no_running_loop_means_no_push_and_the_message_stays_pending(make_bridge, tmp_path, push_meta, fake_codex):
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)
    message, _ = bridge.send_message("alpha", PEER, "sync caller")
    assert fake_codex() == [] and delivery(bridge, message["id"]) == "pending"


def test_push_text_names_the_sender_and_the_message_in_its_reply_line(make_bridge, tmp_path, push_meta, fake_codex,
                                                                     monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    bridge = make_bridge()
    register(bridge, tmp_path, meta=push_meta)

    async def main():
        message, _ = bridge.send_message("alpha", PEER, "ping")
        await settle(bridge)
        return message["id"]

    message_id = run(main())
    (call,) = fake_codex()
    text = call["argv"][call["argv"].index("--message") + 1]
    assert "to='alpha'" in text and f"reply_to='{message_id}'" in text and f"from_peer='{PEER}'" in text


def test_envelope_cuts_a_long_body_and_says_so(monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    body = "x" * 9000
    text = codex_push.envelope("msg_1", "alpha", body, PEER)
    assert "x" * 8000 in text and "x" * 8001 not in text
    assert "/api/messages/msg_1" in text
    assert text.endswith(codex_push.TEXT["zh"]["tail_one"].format(peer=PEER, to="alpha", id="msg_1"))


def test_envelope_is_english_when_the_language_is_en(monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "en")
    text = codex_push.envelope("msg_1", "alpha", "x" * 9000, PEER)
    assert text.startswith("[agent-bridge] alpha · msg_1\n" + "x" * 8000 + "\n(the body is over 8000 characters")
    assert "/api/messages/msg_1" in text
    assert text.endswith(f"To reply, use the MCP tool send_message(from_peer='{PEER}', to='alpha', body=..., "
                         "reply_to='msg_1'). If no reply is needed, do not just say \"received\".")
    assert not re.search(CJK, text)


def test_tail_matches_the_hook_tail_in_both_languages():
    hook = load_hook()
    for language in ("en", "zh"):
        assert codex_push.TEXT[language]["tail_one"] == hook.TEXT[language]["tail_one"]


def test_run_queue_reports_an_unreadable_token_without_running_codex(tmp_path, fake_codex):
    ok, detail = codex_push.run_queue({"remote": "ws://x", "token_file": str(tmp_path / "missing"), "codex": "c"},
                                      "thread-1", "hi")
    assert ok is False and "token file unreadable" in detail
    assert fake_codex() == []
