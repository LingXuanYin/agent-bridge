"""Delivery reliability of the AGY hook (spec bridge-delivery-redesign §4 WP-C items 2-4): the hook takes a lease
and does not ack in the same call; the NEXT hook call of the same conversation acks what it injected; a message id
is never injected twice; a name held by someone else's busy session is reported, not silently dropped.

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
PLUGIN = ROOT / ".agents" / "plugins" / "agent-bridge"
HOOK = PLUGIN / "scripts" / "agy_hook.py"
PEER = "agy-test"
CONV = "conv-main"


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
    (ws / ".agent-bridge.json").write_text(json.dumps({"peers": {"antigravity": PEER}}), encoding="utf-8")
    return ws


def run_hook(event, workspace, bridge, state_dir, conv=CONV, env_extra=None, **fields):
    payload = {"conversationId": conv, "workspacePaths": [str(workspace)], "transcriptPath": "",
               "artifactDirectoryPath": "", "hookEventName": event, "cwd": str(workspace)}
    if event == "Stop":
        payload |= {"terminationReason": "NO_TOOL_CALL", "continuationActive": False}
    payload |= fields
    env = {"PATH": os.environ.get("PATH", ""), "AGENT_BRIDGE_URL": bridge.url, "AGENT_BRIDGE_LANG": "en",
           "AGENT_BRIDGE_HOOK_STATE_DIR": str(state_dir)}
    env |= env_extra or {}
    proc = subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(payload).encode("utf-8"),
                          cwd=str(PLUGIN), env=env, capture_output=True, timeout=30)
    assert proc.returncode == 0 and proc.stderr == b"", proc.stderr
    return json.loads(proc.stdout.decode("utf-8"))


def text_of(data) -> str:
    return data["injectSteps"][0]["systemMessage"]["systemMessage"]


def state_file(state_dir, conv=CONV) -> Path:
    return state_dir / f"antigravity-{conv}.json"


# --------------------------------------------------------------------------- lease first, ack next call

def test_the_pulling_call_injects_with_a_lease_and_does_not_ack(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")]]
    data = run_hook("PreInvocation", workspace, bridge, state_dir)
    assert "msg_1" in text_of(data)
    assert not [label for label in bridge.seq() if label.startswith("ACK")]  # restoring the same-call ack turns this red
    (pull,) = bridge.where("PULL")
    assert pull["query"]["lease_sec"] == "600"
    assert json.loads(state_file(state_dir).read_text(encoding="utf-8"))["pending"] == [{"id": "msg_1", "peer": PEER}]


def test_the_next_call_acks_what_the_last_one_injected_before_it_pulls_again(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_2")]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    first_calls = len(bridge.calls)
    data = run_hook("PreInvocation", workspace, bridge, state_dir)
    second = bridge.seq()[first_calls:]
    assert "ACK msg_1" in second and "PULL" in second
    assert second.index("ACK msg_1") < second.index("PULL")  # the confirmation comes first
    assert "msg_2" in text_of(data)
    assert json.loads(state_file(state_dir).read_text(encoding="utf-8"))["pending"] == [{"id": "msg_2", "peer": PEER}]


@pytest.mark.parametrize("event", ["Stop"])
def test_a_stop_also_confirms_the_last_injection(bridge, workspace, state_dir, event):
    bridge.pulls = [[msg("msg_1")]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    run_hook(event, workspace, bridge, state_dir)
    assert "ACK msg_1" in bridge.seq()
    assert json.loads(state_file(state_dir).read_text(encoding="utf-8"))["pending"] == []


def test_a_session_start_does_not_confirm_it_nacks_the_unconfirmed_ids_so_the_bridge_hands_them_out_again(bridge, workspace, state_dir):
    """SessionStart may be a resume after a crash: what the dead process injected is unconfirmed. It is not acked. It
    is nacked (the Bridge hands it out again after its backoff, not at the end of the 600 s lease) and forgotten, so
    the redelivery is injected again instead of being swallowed.
    Red when: SessionStart acks, or only drops the ids and waits for the lease."""
    bridge.pulls = [[msg("msg_1")], [], [msg("msg_1")]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    before = len(bridge.calls)
    assert run_hook("SessionStart", workspace, bridge, state_dir) == {}  # the Bridge holds it back for its backoff
    assert bridge.seq()[before:][0] == "NACK msg_1"  # before the registration and the pull of this very call
    assert not [label for label in bridge.seq() if label.startswith("ACK")]
    (nack,) = bridge.where("NACK")
    assert nack["body"] == {"peer": PEER, "reason": "the session started again before the injection was confirmed"}
    assert json.loads(state_file(state_dir).read_text(encoding="utf-8")) == {"pending": [], "seen": [], "notified": None}
    data = run_hook("PreInvocation", workspace, bridge, state_dir)  # the redelivery: injected, not swallowed as seen
    assert "msg_1" in text_of(data)
    assert not [label for label in bridge.seq() if label.startswith("ACK")]


@pytest.mark.parametrize("status", [404, 500])
def test_a_session_start_whose_nack_is_refused_still_forgets_the_ids_and_leaves_them_to_the_lease(bridge, workspace, state_dir, status):
    """An older Bridge has no /nack (404), or the call fails: the ids are still not confirmed and not kept, so the
    lease returns them and the redelivery is injected."""
    bridge.pulls = [[msg("msg_1")], [msg("msg_1")]]
    bridge.nack_status = status
    run_hook("PreInvocation", workspace, bridge, state_dir)
    data = run_hook("SessionStart", workspace, bridge, state_dir)
    assert "NACK msg_1" in bridge.seq() and not [label for label in bridge.seq() if label.startswith("ACK")]
    assert "msg_1" in text_of(data)  # this fake hands it out again at once; the real Bridge does when the lease ends


# --------------------------------------------------------------------------- dedupe by id

def test_a_redelivered_id_is_acked_not_injected_again_when_its_ack_failed(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_1")]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    bridge.ack_status = 500  # the confirmation does not get through; the Bridge hands the id out again
    data = run_hook("PreInvocation", workspace, bridge, state_dir)
    assert data == {}  # deleting the id check turns this into a second injection
    assert bridge.seq().count("ACK msg_1") == 2  # the confirmation retry and the ack of the duplicate


def test_a_redelivered_id_that_was_confirmed_is_acked_not_injected_again(bridge, workspace, state_dir):
    bridge.pulls = [[msg("msg_1")], [msg("msg_1"), msg("msg_2")]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    data = run_hook("PreInvocation", workspace, bridge, state_dir)
    text = text_of(data)
    assert "msg_2" in text and "msg_1" not in text
    assert bridge.seq().count("ACK msg_1") == 2


def test_the_seen_list_keeps_the_last_500_ids(bridge, workspace, state_dir):
    ids = [f"msg_{i}" for i in range(520)]
    state_dir.mkdir()
    state_file(state_dir).write_text(json.dumps({"peer": PEER, "pending": [], "seen": ids}), encoding="utf-8")
    bridge.pulls = [[msg("msg_new")]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    run_hook("PreInvocation", workspace, bridge, state_dir)  # confirms msg_new
    seen = json.loads(state_file(state_dir).read_text(encoding="utf-8"))["seen"]
    assert len(seen) == 500 and seen[-1] == "msg_new" and "msg_0" not in seen


def test_without_a_writable_state_folder_the_hook_acks_at_once_as_before(bridge, workspace, tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")  # a file where the state folder should be
    bridge.pulls = [[msg("msg_1")]]
    data = run_hook("PreInvocation", workspace, bridge, blocker / "sub")
    assert "msg_1" in text_of(data) and "ACK msg_1" in bridge.seq()  # no state, so a lease would only cause re-injection


# --------------------------------------------------------------------------- the busy name is reported

def busy_holder_board():
    return [{"peer": PEER, "runtime": "antigravity", "handle": "conv-parent", "status": "busy"}]


def test_a_name_held_by_a_busy_session_registers_as_derived_and_says_so_once(bridge, workspace, state_dir):
    bridge.peers = busy_holder_board()
    bridge.register_handler = lambda body: (200, {**body, "peer": "agy-test-9f3a" if body.get("derived") else body["peer"]})
    first = run_hook("PreInvocation", workspace, bridge, state_dir, conv="conv-sub")
    (register,) = bridge.where("POST register")
    assert register["body"]["derived"] is True and register["body"]["peer"] == PEER  # restoring `return {}` turns this red
    text = text_of(first)
    assert "agy-test-9f3a" in text and PEER in text and "busy" in text
    second = run_hook("PreInvocation", workspace, bridge, state_dir, conv="conv-sub")
    assert second == {}  # said once per handle
    assert bridge.where("POST register")[-1]["body"]["peer"] == PEER


def test_a_409_peer_name_taken_falls_back_to_a_derived_name_and_says_so(bridge, workspace, state_dir):
    def register(body):
        if body.get("derived"):
            return 200, {**body, "peer": "agy-test-1c2d"}
        return 409, {"error": "peer_name_taken", "detail": json.dumps({"holder_handle": "conv-other", "status": "idle"})}

    bridge.register_handler = register
    data = run_hook("PreInvocation", workspace, bridge, state_dir)
    registers = bridge.where("POST register")
    assert [r["body"].get("derived") for r in registers] == [None, True]
    text = text_of(data)
    assert "agy-test-1c2d" in text and PEER in text
    assert run_hook("PreInvocation", workspace, bridge, state_dir) == {}


def test_the_notice_and_the_messages_arrive_in_one_injection(bridge, workspace, state_dir):
    bridge.peers = busy_holder_board()
    bridge.register_handler = lambda body: (200, {**body, "peer": "agy-test-9f3a" if body.get("derived") else body["peer"]})
    bridge.pulls = [[msg("msg_1", "do the thing")]]
    data = run_hook("PreInvocation", workspace, bridge, state_dir, conv="conv-sub")
    text = text_of(data)
    assert "agy-test-9f3a" in text and "msg_1" in text and "do the thing" in text
    assert bridge.where("PULL")[0]["query"]["to"] == "agy-test-9f3a"  # the pull uses the final name


def test_a_stop_does_not_use_up_the_notice(bridge, workspace, state_dir):
    """A Stop can only answer continue/reason, so the notice waits for the next injecting event."""
    bridge.peers = busy_holder_board()
    bridge.register_handler = lambda body: (200, {**body, "peer": "agy-test-9f3a" if body.get("derived") else body["peer"]})
    assert run_hook("Stop", workspace, bridge, state_dir, conv="conv-sub") == {}
    assert "agy-test-9f3a" in text_of(run_hook("PreInvocation", workspace, bridge, state_dir, conv="conv-sub"))


# --------------------------------------------------------------------------- review fixes: attempt (7), aging (10)

def test_a_session_start_nack_names_the_claim_it_gives_back(bridge, workspace, state_dir):
    """Red when: the attempt is not kept in the state file or not sent: a nack that arrives after the lease ran out and
    the message was claimed again would undo that newer claim (review item 7)."""
    bridge.pulls = [[msg("msg_1", attempts=3)]]
    run_hook("PreInvocation", workspace, bridge, state_dir)
    assert json.loads(state_file(state_dir).read_text(encoding="utf-8"))["pending"] == [
        {"id": "msg_1", "peer": PEER, "attempt": 3}]
    run_hook("SessionStart", workspace, bridge, state_dir)
    (nack,) = bridge.where("NACK")
    assert nack["body"] == {"peer": PEER, "reason": "the session started again before the injection was confirmed",
                            "attempt": 3}


def age(path: Path, days: float) -> None:
    moment = path.stat().st_mtime - days * 86400
    os.utime(path, (moment, moment))


def test_state_files_untouched_for_seven_days_are_deleted_by_a_hook_run_and_newer_ones_are_kept(bridge, workspace, state_dir):
    """Red when: the pruning is removed: the folder grows by one file per conversation for ever (review item 10)."""
    state_dir.mkdir()
    for name, days in (("antigravity-old.json", 8), ("codex-old.json", 30), ("antigravity-recent.json", 6), ("note.txt", 90)):
        (state_dir / name).write_text("{}", encoding="utf-8")
        age(state_dir / name, days)
    run_hook("PreInvocation", workspace, bridge, state_dir)
    assert sorted(p.name for p in state_dir.iterdir()) == ["antigravity-recent.json", "note.txt"]


def test_one_hook_run_deletes_at_most_ten_state_files(bridge, workspace, state_dir):
    """Red when: the cap is removed: a folder of thousands of old files would be emptied inside one hook call, out of
    the hook's time budget."""
    state_dir.mkdir()
    for i in range(14):
        (state_dir / f"antigravity-old-{i}.json").write_text("{}", encoding="utf-8")
        age(state_dir / f"antigravity-old-{i}.json", 9)
    run_hook("PreInvocation", workspace, bridge, state_dir)
    assert len(list(state_dir.iterdir())) == 4
    run_hook("PreInvocation", workspace, bridge, state_dir)
    assert list(state_dir.iterdir()) == []
