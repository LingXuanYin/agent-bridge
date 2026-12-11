"""The Claude Code mod's side of the Bridge contract, checked against the real Bridge app.

The mod's own tests (integrations/claude-mod/hooks/bridge.test.ts, run by `claude plugin test`) cannot reach a Python
Bridge: their engine hands every `http.fetch` to a fake. So both suites share one snapshot,
integrations/claude-mod/tests/bridge-contract.ts (a module whose body is JSON, because the mod's test loader imports
code files only): the mod's tests check that it sends exactly the requests in that file and feed it the responses in
it; this test plays every scene of the file against a real Bridge (a live uvicorn, a frozen clock, counted message
ids) and checks that the Bridge answers exactly those responses.

Red when: the Bridge changes an answer the mod reads (a 409 body, the shape of a wait answer, a status code), or
refuses a request the mod makes. To accept an intended change: AGENT_BRIDGE_WRITE_CONTRACT=1 python -m pytest
tests/test_claude_mod_contract.py, then read the diff of the snapshot and update the mod with it."""

from __future__ import annotations

import itertools
import json
import os
import types
from pathlib import Path

import pytest

from agent_bridge import service
from conftest import FakeClock
from conftest_http import LiveServer, live, start_server  # noqa: F401 (fixtures)

CONTRACT = Path(__file__).resolve().parents[1] / "integrations" / "claude-mod" / "tests" / "bridge-contract.ts"
PREFIX = "export default "


def read_contract() -> dict:
    text = CONTRACT.read_text(encoding="utf-8")
    assert text.startswith(PREFIX), "the snapshot must be `export default <one JSON document>`"
    return json.loads(text[len(PREFIX):])


def write_contract(document: dict) -> None:
    text = PREFIX + json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    CONTRACT.write_text(text, encoding="utf-8", newline="\n")


SCENES = read_contract()["scenes"]


def play(live: LiveServer, steps: list[dict], clock: FakeClock) -> list[dict | None]:
    """Send each step's request to the Bridge; the answers, in step order (None for a clock step)."""
    answers: list[dict | None] = []
    with live.client(timeout=10) as client:
        for step in steps:
            if step["actor"] == "clock":
                clock.advance(step["advance_sec"])
                answers.append(None)
                continue
            request = step["request"]
            response = client.request(request["method"], request["path"], params=request.get("query"),
                                      json=request.get("body"))
            answer = {"status": response.status_code, "body": response.json()}
            gateway_folder = os.path.join(os.path.dirname(os.path.abspath(live.bridge.settings.db_path)), "gateway")
            if answer["body"].get("cwd") == gateway_folder:  # a folder of the test's tmp dir: not the same on every run
                answer["body"]["cwd"] = "<bridge data folder>/gateway"
            answers.append(answer)
    return answers


@pytest.mark.parametrize("scene", sorted(SCENES))
def test_the_bridge_answers_the_mods_calls_as_the_shared_snapshot_says(scene, live, monkeypatch):
    clock = FakeClock()
    live.bridge._clock = clock  # noqa: SLF001 (time stamps in the answers must not depend on the day of the run)
    counter = itertools.count(1)
    monkeypatch.setattr(service, "secrets", types.SimpleNamespace(token_hex=lambda n: f"{next(counter):0{2 * n}d}"))
    answers = play(live, SCENES[scene], clock)
    if os.environ.get("AGENT_BRIDGE_WRITE_CONTRACT") == "1":
        document = read_contract()
        for step, answer in zip(document["scenes"][scene], answers):
            if answer is not None:
                step["response"] = answer
        write_contract(document)
        return
    for step, answer in zip(SCENES[scene], answers):
        if answer is not None:
            assert answer == step["response"], f"scene {scene}, step {step['name']!r}"


def test_the_snapshot_has_every_call_the_mod_makes():
    """The mod's tests look these steps up by name; a scene that loses one would leave that call unchecked."""
    names = {scene: [s["name"] for s in steps if s["actor"] == "mod"] for scene, steps in SCENES.items()}
    assert names == {
        "self_inject_idle": ["register", "wait", "ack", "peers", "reply"],
        "self_inject_refused": ["register", "wait", "nack"],
        "self_inject_busy": ["register", "wait", "renew", "ack"],
        "name_clash": ["register_taken", "register_rebind", "register_takeover"],
        "gateway": ["register", "wait", "ack", "reply_for_target", "wait_again", "nack", "unroutable", "peers"],
        "gateway_launch": ["ensure", "ensure_again", "ensure_after_expiry"],
    }
    recorded = [s for steps in SCENES.values() for s in steps if s["actor"] != "clock"]
    assert all(s["response"] is not None for s in recorded)
