"""Delivery reliability of the Codex hook (spec bridge-delivery-redesign §4 WP-C items 2-4): the hook takes a lease
and does not ack in the same call; the NEXT hook call of the same session acks what it injected; a message id is
never injected twice; an explicit name held by someone else's busy session is reported, not silently dropped.

The hook runs as a subprocess against a scripted fake Bridge (tests/fake_delivery_bridge.py), so the order of the
calls it makes is what the tests assert."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fake_delivery_bridge import FakeDeliveryBridge, msg

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "integrations" / "codex" / "hooks" / "codex_hook.py"
PEER = "codex-test"
SESSION = "thread-main"


@pytest.fixture
def bridge():
    fake = FakeDeliveryBridge()
    yield fake
    fake.close()


@pytest.fixture
def state_dir(tmp_path) -> Path:
    return tmp_path / "hook-state"


@pytest.fixture
def workspace(tmp_path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".agent-bridge.json").write_text(json.dumps({"peers": {"codex": PEER}}), encoding="utf-8")
    return ws


def run_hook(event, workspace, bridge, state_dir, session=SESSION, env_extra=None, **fields):
    payload = {"session_id": session, "cwd": str(workspace), "transcript_path": "", "hook_event_name": event}
    if event == "Stop":
        payload |= {"turn_id": "t", "stop_hook_active": False}
    payload |= fields
    env = {"PATH": os.environ.get("PATH", ""), "AGENT_BRIDGE_URL": bridge.url, "AGENT_BRIDGE_LANG": "en",
           "AGENT_BRIDGE_HOOK_STATE_DIR": str(state_dir)}
    env |= env_extra or {}
    proc = subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(payload).encode("utf-8"),
                          cwd=str(workspace), env=env, capture_output=True, timeout=30)
    assert proc.returncode == 0 and proc.stderr == b"", proc.stderr
    return json.loads(proc.stdout.decode("utf-8"))


def text_of(data) -> str:
    if "decision" in data:
        assert data["decision"] == "block"
        return data["reason"]
    return data["hookSpecificOutput"]["additionalContext"]


def state_file(state_dir, session=SESSION) -> Path:
    return state_dir / f"codex-{session}.json"


def pending_of(state_dir, session=SESSION):
    return json.loads(state_file(state_dir, session).read_text(encoding="utf-8"))["pending"]


# --------------------------------------------------------------------------- lease first, ack next call

def test_the_pulling_call_injects_with_a_lease_and_does_not_ack(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")]]
    data = run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert "msg_1" in text_of(data)
    assert not [label for label in bridge.seq() if label.startswith("ACK")]  # restoring the same-call ack turns this red
    (pull,) = bridge.where("PULL")
    assert pull["query"]["lease_sec"] == "1800"
    assert pending_of(state_dir) == [{"id": "msg_1", "peer": PEER}]


def test_the_next_call_acks_what_the_last_one_injected_before_it_pulls_again(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_2")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    first_calls = len(bridge.calls)
    data = run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    second = bridge.seq()[first_calls:]
    assert second.index("ACK msg_1") < second.index("PULL")  # the confirmation comes first
    assert "msg_2" in text_of(data)
    assert pending_of(state_dir) == [{"id": "msg_2", "peer": PEER}]


def test_a_stop_confirms_the_turn_start_injection_and_blocks_with_a_new_message(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_2")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    bridge.waiting = [msg("msg_2")]
    data = run_hook("Stop", workspace, bridge, state_dir)
    assert data["decision"] == "block" and "msg_2" in data["reason"] and "msg_1" not in data["reason"]
    seq = bridge.seq()
    assert seq.count("ACK msg_1") == 1 and "ACK msg_2" not in seq  # msg_2 waits for the next call
    assert pending_of(state_dir) == [{"id": "msg_2", "peer": PEER}]


def test_a_stop_hook_active_stop_still_confirms(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert run_hook("Stop", workspace, bridge, state_dir, stop_hook_active=True) == {}
    assert "ACK msg_1" in bridge.seq() and pending_of(state_dir) == []


def test_a_session_start_does_not_confirm_it_nacks_the_unconfirmed_ids_so_the_bridge_hands_them_out_again(bridge, workspace, state_dir):
    """Red when: SessionStart acks what the run before it injected, or only drops the ids and waits for the lease."""
    bridge.pulls = [[msg("msg_1")], [], [msg("msg_1")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    before = len(bridge.calls)
    assert run_hook("SessionStart", workspace, bridge, state_dir, source="resume") == {}
    assert bridge.seq()[before:][0] == "NACK msg_1"
    assert not [label for label in bridge.seq() if label.startswith("ACK")]
    (nack,) = bridge.where("NACK")
    assert nack["body"] == {"peer": PEER, "reason": "the session started again before the injection was confirmed"}
    data = run_hook("UserPromptSubmit", workspace, bridge, state_dir)  # the redelivery is injected, not swallowed
    assert "msg_1" in text_of(data)
    assert not [label for label in bridge.seq() if label.startswith("ACK")]


def test_a_session_start_whose_nack_is_refused_still_forgets_the_ids_and_leaves_them_to_the_lease(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_1")]]
    bridge.nack_status = 404  # an older Bridge
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    data = run_hook("SessionStart", workspace, bridge, state_dir, source="resume")
    assert "NACK msg_1" in bridge.seq() and not [label for label in bridge.seq() if label.startswith("ACK")]
    assert "msg_1" in text_of(data)


# --------------------------------------------------------------------------- dedupe by id

def test_a_redelivered_id_is_acked_not_injected_again_when_its_ack_failed(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_1")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    bridge.ack_status = 500
    data = run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert data == {}  # deleting the id check turns this into a second injection
    assert bridge.seq().count("ACK msg_1") == 2


def test_a_redelivered_id_that_was_confirmed_is_acked_not_injected_again(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_1"), msg("msg_2")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    text = text_of(run_hook("UserPromptSubmit", workspace, bridge, state_dir))
    assert "msg_2" in text and "msg_1" not in text
    assert bridge.seq().count("ACK msg_1") == 2


def test_the_seen_list_keeps_the_last_500_ids(bridge, workspace, state_dir):
    state_dir.mkdir()
    state_file(state_dir).write_text(json.dumps({"peer": PEER, "pending": [],
                                                 "seen": [f"msg_{i}" for i in range(520)]}), encoding="utf-8")
    bridge.pulls = [[msg("msg_new")]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    seen = json.loads(state_file(state_dir).read_text(encoding="utf-8"))["seen"]
    assert len(seen) == 500 and seen[-1] == "msg_new" and "msg_0" not in seen


def test_without_a_writable_state_folder_the_hook_acks_at_once_as_before(bridge, workspace, tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    bridge.pulls = [[msg("msg_1")]]
    data = run_hook("UserPromptSubmit", workspace, bridge, blocker / "sub")
    assert "msg_1" in text_of(data) and "ACK msg_1" in bridge.seq()


# --------------------------------------------------------------------------- the busy name is reported

def busy_holder_board():
    return [{"peer": PEER, "runtime": "codex", "handle": "thread-parent", "status": "busy"}]


def suffixing(body):
    return 200, {**body, "peer": "codex-test-9f3a" if body.get("derived") else body["peer"]}


def test_an_explicit_name_held_by_a_busy_session_registers_as_derived_and_says_so_once(bridge, workspace, state_dir):
    bridge.peers = busy_holder_board()
    bridge.register_handler = suffixing
    first = run_hook("UserPromptSubmit", workspace, bridge, state_dir, session="thread-sub")
    (register,) = bridge.where("POST register")
    assert register["body"]["derived"] is True and register["body"]["peer"] == PEER  # restoring `return {}` turns this red
    text = text_of(first)
    assert "codex-test-9f3a" in text and PEER in text and "busy" in text
    assert run_hook("UserPromptSubmit", workspace, bridge, state_dir, session="thread-sub") == {}


def test_a_409_peer_name_taken_falls_back_to_a_derived_name_and_says_so(bridge, workspace, state_dir):
    def register(body):
        if body.get("derived"):
            return 200, {**body, "peer": "codex-test-1c2d"}
        return 409, {"error": "peer_name_taken", "detail": json.dumps({"holder_handle": "t-other", "status": "idle"})}

    bridge.register_handler = register
    data = run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert [r["body"].get("derived") for r in bridge.where("POST register")] == [None, True]
    assert "codex-test-1c2d" in text_of(data)
    assert run_hook("UserPromptSubmit", workspace, bridge, state_dir) == {}


def test_the_notice_and_the_messages_arrive_in_one_injection_under_the_final_name(bridge, workspace, state_dir):
    bridge.peers = busy_holder_board()
    bridge.register_handler = suffixing
    bridge.pulls = [[msg("msg_1", "do the thing")]]
    text = text_of(run_hook("UserPromptSubmit", workspace, bridge, state_dir, session="thread-sub"))
    assert "codex-test-9f3a" in text and "msg_1" in text and "do the thing" in text
    assert bridge.where("PULL")[0]["query"]["to"] == "codex-test-9f3a"


def test_a_stop_without_messages_does_not_use_up_the_notice(bridge, workspace, state_dir):
    bridge.peers = busy_holder_board()
    bridge.register_handler = suffixing
    assert run_hook("Stop", workspace, bridge, state_dir, session="thread-sub") == {}
    assert "codex-test-9f3a" in text_of(run_hook("UserPromptSubmit", workspace, bridge, state_dir, session="thread-sub"))


def test_a_default_folder_name_held_by_a_busy_session_is_still_left_alone(bridge, tmp_path, state_dir):
    """The subagent-thread guard for a derived (folder) name stays: that is a stranger in our folder, not a name the
    user chose, so it neither registers nor injects anything."""
    ws = tmp_path / "plain"
    ws.mkdir()
    bridge.peers = [{"peer": "codex-plain", "runtime": "codex", "handle": "thread-parent", "status": "busy"}]
    assert run_hook("UserPromptSubmit", ws, bridge, state_dir, session="thread-sub") == {}
    assert not bridge.where("POST register")


# --------------------------------------------------------------------------- review fixes: attempt (7), aging (10)

def test_a_session_start_nack_names_the_claim_it_gives_back(bridge, workspace, state_dir):
    """Red when: the attempt is not kept in the state file or not sent (review item 7)."""
    bridge.pulls = [[msg("msg_1", attempts=2)]]
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert pending_of(state_dir) == [{"id": "msg_1", "peer": PEER, "attempt": 2}]
    run_hook("SessionStart", workspace, bridge, state_dir, source="resume")
    (nack,) = bridge.where("NACK")
    assert nack["body"] == {"peer": PEER, "reason": "the session started again before the injection was confirmed",
                            "attempt": 2}


def age(path: Path, days: float) -> None:
    moment = path.stat().st_mtime - days * 86400
    os.utime(path, (moment, moment))


def test_state_files_untouched_for_seven_days_are_deleted_by_a_hook_run_and_newer_ones_are_kept(bridge, workspace, state_dir):
    """Red when: the pruning is removed (review item 10)."""
    state_dir.mkdir()
    for name, days in (("codex-old.json", 8), ("antigravity-old.json", 30), ("codex-recent.json", 6), ("note.txt", 90)):
        (state_dir / name).write_text("{}", encoding="utf-8")
        age(state_dir / name, days)
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert sorted(p.name for p in state_dir.iterdir()) == ["codex-recent.json", "note.txt"]


def test_one_hook_run_deletes_at_most_ten_state_files(bridge, workspace, state_dir):
    """Red when: the per-run cap is removed."""
    state_dir.mkdir()
    for i in range(14):
        (state_dir / f"codex-old-{i}.json").write_text("{}", encoding="utf-8")
        age(state_dir / f"codex-old-{i}.json", 9)
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert len(list(state_dir.iterdir())) == 4
    run_hook("UserPromptSubmit", workspace, bridge, state_dir)
    assert list(state_dir.iterdir()) == []
