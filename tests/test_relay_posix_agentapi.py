"""The Antigravity relay's agentapi lookup on POSIX: PATH first, then ~/.gemini/antigravity/bin/agentapi, the same
place the Windows branch falls back to. The function takes its PATH lookup and home folder as arguments, so this runs
on any host."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

RELAY = Path(__file__).resolve().parents[1] / ".agents" / "plugins" / "agent-bridge" / "sidecars" / "bridge_relay" / "relay.py"


def load_relay():
    spec = importlib.util.spec_from_file_location("relay_posix_under_test", RELAY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_path_wins_when_agentapi_is_on_path(tmp_path):
    relay = load_relay()
    assert relay.posix_agentapi(which=lambda name: "/usr/bin/agentapi", home=str(tmp_path)) == ["/usr/bin/agentapi"]


def test_falls_back_to_the_antigravity_install_folder(tmp_path):
    relay = load_relay()
    exe = tmp_path / ".gemini" / "antigravity" / "bin" / "agentapi"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    assert relay.posix_agentapi(which=lambda name: None, home=str(tmp_path)) == [str(exe)]


@pytest.mark.skipif(os.name == "nt", reason="POSIX execute bits; Windows os.access ignores them")
def test_a_fallback_that_is_not_executable_is_not_used(tmp_path):
    relay = load_relay()
    exe = tmp_path / ".gemini" / "antigravity" / "bin" / "agentapi"
    exe.parent.mkdir(parents=True)
    exe.write_text("not a program", encoding="utf-8")
    exe.chmod(0o644)
    assert relay.posix_agentapi(which=lambda name: None, home=str(tmp_path)) is None


def test_none_when_neither_exists(tmp_path):
    relay = load_relay()
    assert relay.posix_agentapi(which=lambda name: None, home=str(tmp_path)) is None


@pytest.mark.parametrize(("status", "data", "expected"), [
    (404, {}, "deleted"),
    (200, {"annotations": {"archived": True}, "metadata": {"rootConversationId": "c1"}}, "archived"),
    (200, {"annotations": {}, "metadata": {"parentConversationId": "p1", "rootConversationId": "p1"}}, "subagent"),
    (200, {"annotations": {}, "metadata": {"rootConversationId": "p1"}}, "subagent"),
    (200, {"annotations": {}, "metadata": {"rootConversationId": "c1"}}, None),
])
def test_gone_reason_retires_deleted_archived_and_subagent_or_workflow_children(monkeypatch, status, data, expected):
    relay = load_relay()
    monkeypatch.setattr(relay, "get_conversation", lambda addr, token, cid, timeout=2.0: (status, data))
    assert relay.gone_reason(("127.0.0.1:9", "tok"), "c1") == expected
