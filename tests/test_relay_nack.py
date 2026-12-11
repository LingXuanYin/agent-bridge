"""The AGY App relay hands a failed push back to the Bridge (spec bridge-delivery-redesign §4 WP-C item 1): a delivery
that agentapi could not make is nacked, not left delivered-unacked. The Bridge is a scriptable fake
(tests/fake_delivery_bridge.py); agentapi is a stub for subprocess.run."""

from __future__ import annotations

import importlib.util
import subprocess
import time
from pathlib import Path

import pytest

from fake_delivery_bridge import FakeDeliveryBridge, msg

RELAY = (Path(__file__).resolve().parents[1] / ".agents" / "plugins" / "agent-bridge" / "sidecars" / "bridge_relay"
         / "relay.py")
PEER, CONV = "agy-test", "conv-main"


@pytest.fixture
def bridge():
    fake = FakeDeliveryBridge()
    yield fake
    fake.close()


@pytest.fixture
def relay(bridge, monkeypatch):
    spec = importlib.util.spec_from_file_location("relay_nack_under_test", RELAY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BRIDGE", bridge.url)
    monkeypatch.setattr(module, "WAIT_SEC", 1)
    monkeypatch.setattr(module, "FAILURE_PAUSE_SEC", 0.05)
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "en")
    return module


def fake_agentapi(relay, monkeypatch, fail_on=()):
    sent = []

    def run(cmd, capture_output, timeout):
        sent.append(cmd)
        failed = any(word in cmd[-1] for word in fail_on)
        return subprocess.CompletedProcess(cmd, 1 if failed else 0, b"", b"no such conversation" if failed else b"")

    monkeypatch.setattr(relay.subprocess, "run", run)
    return sent


def run_worker(relay, bridge, until):
    worker = relay.Worker(PEER, CONV, ["agentapi-exe", "agentapi"])
    worker.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not until():
        time.sleep(0.02)
    worker.stopped.set()
    worker.join(10)
    assert not worker.is_alive()


def test_a_failed_push_is_nacked_with_the_reason_and_not_acked(bridge, relay, monkeypatch):
    fake_agentapi(relay, monkeypatch, fail_on=("fail-me",))
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_bad", "fail-me")]}]
    run_worker(relay, bridge, until=lambda: "NACK msg_bad" in bridge.seq())
    (nack,) = bridge.where("NACK")
    assert nack["body"]["peer"] == PEER
    assert "agentapi exit 1" in nack["body"]["reason"] and "no such conversation" in nack["body"]["reason"]
    assert not [label for label in bridge.seq() if label.startswith("ACK")]  # removing the nack call turns this red


def test_a_delivered_push_is_acked_and_not_nacked(bridge, relay, monkeypatch):
    fake_agentapi(relay, monkeypatch)
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_ok")]}]
    run_worker(relay, bridge, until=lambda: "ACK msg_ok" in bridge.seq())
    assert "ACK msg_ok" in bridge.seq() and not bridge.where("NACK")


def test_an_agentapi_that_cannot_start_is_nacked_too(bridge, relay, monkeypatch):
    def broken(cmd, capture_output, timeout):
        raise FileNotFoundError("agentapi gone")

    monkeypatch.setattr(relay.subprocess, "run", broken)
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_1")]}]
    run_worker(relay, bridge, until=lambda: "NACK msg_1" in bridge.seq())
    assert "agentapi gone" in bridge.where("NACK")[0]["body"]["reason"]


def test_the_worker_goes_on_with_the_next_message_when_the_nack_is_refused(bridge, relay, monkeypatch):
    """An older Bridge has no /nack (404): the lease expiry is then the only way back, and the worker must not stop."""
    fake_agentapi(relay, monkeypatch, fail_on=("fail-me",))
    bridge.nack_status = 404
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_bad", "fail-me"), msg("msg_ok", "fine")]}]
    run_worker(relay, bridge, until=lambda: "ACK msg_ok" in bridge.seq())
    assert "NACK msg_bad" in bridge.seq() and "ACK msg_ok" in bridge.seq()


def test_a_message_handed_out_twice_is_pushed_once_and_acked_again(bridge, relay, monkeypatch):
    """Delivery is at least once: the Bridge hands a message out again when its ack was lost or its lease ran out.
    Red when: the relay stops remembering what it pushed (the conversation would get the message twice)."""
    sent = fake_agentapi(relay, monkeypatch)
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_1")]},
                           {"status": "messages", "messages": [msg("msg_1"), msg("msg_2")]}]
    run_worker(relay, bridge, until=lambda: "ACK msg_2" in bridge.seq())
    assert [cmd[-1].splitlines()[0].split(" · ")[-1] for cmd in sent] == ["msg_1", "msg_2"]
    assert [label for label in bridge.seq() if label.startswith("ACK")] == ["ACK msg_1", "ACK msg_1", "ACK msg_2"]
    assert not bridge.where("NACK")


def test_a_message_whose_push_failed_is_pushed_again_when_it_comes_back(bridge, relay, monkeypatch):
    """Nacked, so not remembered: the redelivery after the backoff is a new try."""
    sent = []

    def run(cmd, capture_output, timeout):
        sent.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if len(sent) == 1 else 0, b"", b"busy")

    monkeypatch.setattr(relay.subprocess, "run", run)
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_1")]},
                           {"status": "messages", "messages": [msg("msg_1")]}]
    run_worker(relay, bridge, until=lambda: "ACK msg_1" in bridge.seq())
    assert len(sent) == 2
    assert [label for label in bridge.seq() if label.startswith(("ACK", "NACK"))] == ["NACK msg_1", "ACK msg_1"]


def test_a_nack_names_the_claim_it_gives_back(bridge, relay, monkeypatch):
    """Red when: the attempt is left out of the nack: one that arrives after the lease ran out and the message was claimed
    again would undo the newer claim (review item 7)."""
    fake_agentapi(relay, monkeypatch, fail_on=("fail-me",))
    bridge.wait_answers = [{"status": "messages", "messages": [msg("msg_bad", "fail-me", attempts=4)]}]
    run_worker(relay, bridge, until=lambda: "NACK msg_bad" in bridge.seq())
    (nack,) = bridge.where("NACK")
    assert nack["body"]["attempt"] == 4
