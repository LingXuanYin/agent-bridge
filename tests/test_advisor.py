"""ask_advisor (src/agent_bridge/advisor.py): profile choice, exact argv, stdin prompt, timeouts, limits, trace.

The advisor CLIs are replaced by tests/fake_advisor.py, given as the profile's `command`. Process liveness is checked
with the OS (tasklist on Windows, signal 0 elsewhere), never by killing.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from agent_bridge import advisor
from agent_bridge.service import BODY_MAX_BYTES, BridgeError
from conftest_http import LiveServer, live, start_server  # noqa: F401 (fixtures)
from test_mcp import payload, run_mcp

FAKE = str(Path(__file__).with_name("fake_advisor.py"))
CJK = r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]"  # CJK ideographs, CJK punctuation, fullwidth forms
PY = sys.executable
CWD = str(Path(__file__).resolve().parent)  # an existing directory


@pytest.fixture(autouse=True)
def advisor_slots_balance():
    """Every test must start and end with no advisor counted as running. A leaked slot fails the test that leaked
    it (no silent reset), and the next test then fails at its start, so the leak cannot hide."""
    assert advisor._running == 0, "an earlier test left an advisor counted as running"
    yield
    assert advisor._running == 0, "this test left an advisor counted as running"


def fake_profile(**extra: Any) -> dict[str, Any]:
    return {"runtime": "claude", "command": [PY, FAKE], **extra}


def write_config(bridge, profiles: dict[str, Any], **top: Any) -> None:
    data = {"default": next(iter(profiles)), "profiles": profiles, **top}
    with open(bridge.settings.advisors_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def alive(pid: int) -> bool:
    if os.name == "nt":
        # bytes, not text: tasklist prints process names in the console codepage, which may not be UTF-8
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True).stdout
        return re.search(rb"\s%d\s" % pid, out) is not None
    try:
        os.kill(pid, 0)  # POSIX only: signal 0 checks without sending anything
    except OSError:
        return False
    return True


def pids_in(pidfile: Path) -> list[int]:
    return [int(line) for line in pidfile.read_text(encoding="utf-8").split()] if pidfile.exists() else []


async def until(predicate, timeout: float = 20.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.05)


async def all_dead(pids: list[int], timeout: float = 5.0) -> float:
    """Wait until none of `pids` is alive; returns the seconds it took. A kill that runs on a thread finishes a
    moment after the cancel, so the check polls. Fails if any process outlives the timeout."""
    started = time.monotonic()
    while any(alive(pid) for pid in pids):
        if time.monotonic() - started > timeout:
            raise AssertionError(f"processes still alive after {timeout} s: {[p for p in pids if alive(p)]}")
        await anyio.sleep(0.05)
    return time.monotonic() - started


def assert_code(info, code: str) -> None:
    assert info.value.code == code, info.value.detail


# ----------------------------------------------------------------- profile choice (pure)

CONFIG = {
    "default": "claude-strong",
    "by_runtime": {"claude": "codex-strong", "codex": "claude-strong"},
    "profiles": {
        "claude-strong": {"runtime": "claude", "model": "m-claude", "effort": "high"},
        "codex-strong": {"runtime": "codex", "model": "m-codex"},
        "other": {"runtime": "claude"},
    },
}


def test_explicit_profile_wins_over_by_runtime_and_default():
    chosen = advisor.select_profile(CONFIG, "cfg", "other", peer_runtime="claude")
    assert chosen.name == "other"


def test_by_runtime_uses_the_callers_runtime_then_default():
    assert advisor.select_profile(CONFIG, "cfg", None, peer_runtime="claude").name == "codex-strong"
    assert advisor.select_profile(CONFIG, "cfg", None, peer_runtime="codex").name == "claude-strong"
    # an unknown peer (no runtime) and a runtime with no entry both fall through to default
    assert advisor.select_profile(CONFIG, "cfg", None, peer_runtime=None).name == "claude-strong"
    assert advisor.select_profile(CONFIG, "cfg", None, peer_runtime="antigravity").name == "claude-strong"


def test_no_profile_at_all_is_not_configured_and_names_the_file():
    config = {"profiles": {"x": {"runtime": "claude"}}}
    with pytest.raises(BridgeError) as info:
        advisor.select_profile(config, "/cfg/advisors.json", None, peer_runtime=None)
    assert_code(info, "advisor_not_configured")
    assert "/cfg/advisors.json" in info.value.detail


def test_unknown_profile_is_not_configured():
    with pytest.raises(BridgeError) as info:
        advisor.select_profile(CONFIG, "cfg", "nope", peer_runtime=None)
    assert_code(info, "advisor_not_configured")


def test_missing_config_file_is_not_configured_with_its_path(tmp_path):
    path = str(tmp_path / "missing.json")
    with pytest.raises(BridgeError) as info:
        advisor.load_config(path)
    assert_code(info, "advisor_not_configured")
    assert path in info.value.detail


def test_config_without_a_profiles_object_is_not_configured(tmp_path):
    path = tmp_path / "advisors.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(BridgeError) as info:
        advisor.load_config(str(path))
    assert_code(info, "advisor_not_configured")


@pytest.mark.parametrize("name", ["bad/name", "has space", "", "dot.name", "snow\u2603"])
def test_a_profile_name_must_be_a_peer_name_fragment(name):
    with pytest.raises(BridgeError) as info:
        advisor.Profile.parse(name, {"runtime": "claude"})
    assert_code(info, "advisor_not_configured")


@pytest.mark.parametrize("raw", [
    {"runtime": "claude", "timeout_sec": 0},
    {"runtime": "claude", "timeout_sec": 1801},
    {"runtime": "claude", "timeout_sec": True},
    {"runtime": "claude", "model": "-x"},
    {"runtime": "claude", "effort": "high level"},
    {"runtime": "claude", "command": []},
    {"runtime": "claude", "command": ["claude", ""]},
    {"runtime": "claude", "env": {"A": 1}},
])
def test_a_bad_profile_is_not_configured(raw):
    with pytest.raises(BridgeError) as info:
        advisor.Profile.parse("p", raw)
    assert_code(info, "advisor_not_configured")


def test_profile_defaults_and_command_forms():
    plain = advisor.Profile.parse("p", {"runtime": "claude"})
    assert plain.timeout_sec == 240 and plain.model is None and plain.command is None
    as_string = advisor.Profile.parse("p", {"runtime": "claude", "command": "/bin/claude"})
    assert as_string.command == ("/bin/claude",)
    as_argv = advisor.Profile.parse("p", {"runtime": "codex", "command": [PY, FAKE], "timeout_sec": 1800})
    assert as_argv.command == (PY, FAKE) and as_argv.timeout_sec == 1800


# ----------------------------------------------------------------- exact argv (pure)

def test_claude_argv_is_exact():
    profile = advisor.Profile.parse("p", {"runtime": "claude", "model": "haiku", "effort": "low"})
    argv = advisor.build_argv(profile, ["claude"], "K:/repo")
    assert argv == [
        "claude", "-p", "--safe-mode", "--tools", "Read,Grep,Glob,WebSearch,WebFetch", "--permission-mode", "plan",
        "--strict-mcp-config", "--no-session-persistence", "--output-format", "text",
        "--model", "haiku", "--effort", "low",
    ]


def test_claude_argv_leaves_out_model_and_effort_when_unset():
    profile = advisor.Profile.parse("p", {"runtime": "claude"})
    argv = advisor.build_argv(profile, ["claude"], "K:/repo")
    assert "--model" not in argv and "--effort" not in argv and argv[-1] == "text"


def test_codex_argv_is_exact_and_disables_each_mcp_server():
    profile = advisor.Profile.parse("p", {"runtime": "codex", "model": "haiku", "effort": "high"})
    argv = advisor.build_argv(profile, ["codex.exe"], "K:/repo", ["agent-bridge", "other-1"])
    assert argv == [
        "codex.exe", "exec", "-s", "read-only", "--skip-git-repo-check", "--ephemeral",
        "--disable", "hooks", "--disable", "plugins", "--disable", "apps", "-C", "K:/repo",
        *(["-c", 'windows.sandbox="unelevated"'] if sys.platform == "win32" else []),
        "-c", "mcp_servers.agent-bridge.enabled=false",
        "-c", "mcp_servers.other-1.enabled=false",
        "-m", "haiku", "-c", 'model_reasoning_effort="high"',
        "-",
    ]


def test_antigravity_argv_is_exact_and_read_only():
    profile = advisor.Profile.parse("p", {"runtime": "antigravity", "model": "m-agy", "effort": "low"})
    argv = advisor.build_argv(profile, ["agy"], "K:/repo")
    assert argv == [
        "agy", "--mode", "plan", "--settings", advisor.AGY_SETTINGS, "--input-format", "stream-json",
        "--output-format", "stream-json", "--model", "m-agy", "--effort", "low",
    ]
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings == {"toolPermission": "request-review",
                        "permissions": {"allow": ["read_url(*)"],
                                        "deny": ["write_file(*)", "command(*)", "mcp(*)", "execute_url(*)"]}}
    assert "-p" not in argv and "--disable-slash-commands" not in argv
    plain = advisor.build_argv(advisor.Profile.parse("p", {"runtime": "antigravity"}), ["agy"], "K:/repo")
    assert "--model" not in plain and "--effort" not in plain


def test_antigravity_binary_is_agy_on_path_and_named_when_missing(monkeypatch):
    looked_up = []
    monkeypatch.setattr(advisor.shutil, "which", lambda name: looked_up.append(name) or f"C:/bin/{name}.exe")
    profile = advisor.Profile.parse("p", {"runtime": "antigravity"})
    assert advisor.resolve_command(profile) == ["C:/bin/agy.exe"]
    assert looked_up == ["agy"]
    monkeypatch.setattr(advisor.shutil, "which", lambda name: None)
    with pytest.raises(BridgeError) as info:
        advisor.resolve_command(profile, "/cfg/advisors.json")
    assert_code(info, "advisor_not_configured")
    assert "'agy'" in info.value.detail and "/cfg/advisors.json" in info.value.detail


def test_child_env_drops_the_claude_markers_and_merges_the_profile_env(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    profile = advisor.Profile.parse("p", {"runtime": "claude", "env": {"CLAUDE_CONFIG_DIR": "X"}})
    env = advisor.child_env(profile)
    assert "CLAUDECODE" not in env and "CLAUDE_CODE_ENTRYPOINT" not in env
    assert env["CLAUDE_CONFIG_DIR"] == "X"


# ----------------------------------------------------------------- running a fake advisor

@pytest.mark.anyio
async def test_prompt_goes_on_stdin_and_the_claude_argv_is_used(make_bridge, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile(model="haiku", effort="low", env={"FAKE_MARK": "m"})})
    result = await advisor.ask(bridge, "which file defines ask_advisor?", "claude-assistant", CWD,
                               profile="fake", context="some pasted material")
    seen = json.loads(result["answer"])
    assert result["profile"] == "fake" and result["runtime"] == "claude" and result["model"] == "haiku"
    assert isinstance(result["seconds"], float)
    assert seen["argv"][:11] == ["-p", "--safe-mode", "--tools", "Read,Grep,Glob,WebSearch,WebFetch", "--permission-mode", "plan",
                                 "--strict-mcp-config", "--no-session-persistence", "--output-format", "text",
                                 "--model"]
    assert seen["argv"][-2:] == ["--effort", "low"]
    assert "which file defines ask_advisor?" in seen["stdin"] and "some pasted material" in seen["stdin"]
    assert "只读顾问" in seen["stdin"]
    assert os.path.realpath(seen["cwd"]) == os.path.realpath(CWD)
    assert seen["env"]["CLAUDECODE"] is None and seen["env"]["FAKE_MARK"] == "m"


def test_build_prompt_is_english_or_chinese_by_the_language(monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "en")
    en = advisor.build_prompt("which file?", "pasted material")
    assert en.startswith("You are a read-only advisor. Answer the question only.")
    assert "Context:\npasted material\n" in en and "Question:\nwhich file?\n" in en
    assert not re.search(CJK, en)
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    zh = advisor.build_prompt("which file?", "pasted material")
    assert zh.startswith("你是一个只读顾问。") and "补充材料:\npasted material\n" in zh and "问题:\nwhich file?\n" in zh


@pytest.mark.anyio
async def test_antigravity_prompt_is_one_ndjson_user_event_on_stdin(make_bridge, monkeypatch):
    monkeypatch.setenv("AGENT_BRIDGE_LANG", "zh")
    bridge = make_bridge()
    write_config(bridge, {"fake-agy": fake_profile(runtime="antigravity")})
    long_question = "问" * 12000  # about 36 KB of UTF-8
    result = await advisor.ask(bridge, long_question, "agy-helper", CWD, profile="fake-agy", context="补充 中文 材料")
    seen = json.loads(result["answer"])
    assert result["runtime"] == "antigravity" and result["model"] is None
    assert seen["argv"][:2] == ["--mode", "plan"] and "-p" not in seen["argv"]
    assert seen["stdin"].endswith("\n") and seen["stdin"].count("\n") == 1
    event = json.loads(seen["stdin"])
    assert event["event"] == "user" and set(event["message"]) == {"content"}
    content = event["message"]["content"]
    assert content.startswith("你是一个只读顾问。") and "补充 中文 材料" in content and long_question in content


@pytest.mark.anyio
async def test_antigravity_answer_is_the_result_event_past_non_json_lines(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "agy-garbage")
    bridge = make_bridge()
    write_config(bridge, {"fake-agy": fake_profile(runtime="antigravity")})
    result = await advisor.ask(bridge, "q", "agy-helper", CWD, profile="fake-agy")
    assert json.loads(result["answer"])["argv"][:2] == ["--mode", "plan"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode, text", [("agy-error", "AGY-FAIL-TEXT"), ("agy-noresult", "no result event")])
async def test_antigravity_error_or_missing_result_is_advisor_failed(make_bridge, monkeypatch, mode, text):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", mode)
    bridge = make_bridge()
    write_config(bridge, {"fake-agy": fake_profile(runtime="antigravity")})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "agy-helper", CWD, profile="fake-agy")
    assert_code(info, "advisor_failed")
    assert text in info.value.detail


@pytest.mark.anyio
@pytest.mark.parametrize("runtime", ["claude", "codex", "antigravity"])
async def test_every_advisor_child_gets_the_plugin_guard_marker(make_bridge, monkeypatch, runtime):
    monkeypatch.delenv("AGENT_BRIDGE_ADVISOR_CHILD", raising=False)
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile(runtime=runtime)})
    result = await advisor.ask(bridge, "q", "helper", CWD, profile="fake")
    assert json.loads(result["answer"])["env"]["AGENT_BRIDGE_ADVISOR_CHILD"] == "1"


@pytest.mark.anyio
async def test_codex_profile_disables_the_mcp_servers_it_lists(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MCP", '[{"name": "agent-bridge"}, {"name": "other-1"}]')
    bridge = make_bridge()
    write_config(bridge, {"fake-codex": fake_profile(runtime="codex", model="gpt-x", effort="high")})
    result = await advisor.ask(bridge, "q", "codex-helper", CWD, profile="fake-codex")
    seen = json.loads(result["answer"])
    assert seen["argv"][:3] == ["exec", "-s", "read-only"]
    assert "mcp_servers.agent-bridge.enabled=false" in seen["argv"]
    assert "mcp_servers.other-1.enabled=false" in seen["argv"]
    assert seen["argv"][-1] == "-" and result["runtime"] == "codex"


@pytest.mark.anyio
async def test_codex_refuses_when_its_mcp_list_is_not_json(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "bad-mcp")
    bridge = make_bridge()
    write_config(bridge, {"fake-codex": fake_profile(runtime="codex")})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "codex-helper", CWD, profile="fake-codex")
    assert_code(info, "advisor_failed")


@pytest.mark.anyio
async def test_codex_refuses_a_server_name_it_cannot_disable(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MCP", '[{"name": "a.b"}]')
    bridge = make_bridge()
    write_config(bridge, {"fake-codex": fake_profile(runtime="codex")})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "codex-helper", CWD, profile="fake-codex")
    assert_code(info, "advisor_failed")


@pytest.mark.anyio
async def test_nonzero_exit_is_advisor_failed_with_the_stderr_tail(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "fail")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake")
    assert_code(info, "advisor_failed")
    assert "code 3" in info.value.detail and info.value.detail.endswith("FAIL-TAIL")
    assert len(info.value.detail.encode("utf-8")) < 2048 + 200


@pytest.mark.anyio
async def test_exit_zero_with_no_answer_is_advisor_failed(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "empty")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake")
    assert_code(info, "advisor_failed")


@pytest.mark.anyio
async def test_timeout_kills_the_whole_tree_and_returns_advisor_timeout(make_bridge, tmp_path, monkeypatch):
    pidfile = tmp_path / "pids.txt"
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "tree")
    monkeypatch.setenv("FAKE_ADVISOR_PIDFILE", str(pidfile))
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile(timeout_sec=1)})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake")
    assert_code(info, "advisor_timeout")
    pids = pids_in(pidfile)
    assert len(pids) == 2  # the advisor and its grandchild
    await all_dead(pids)
    assert advisor._running == 0
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    write_config(bridge, {"fake": fake_profile()})
    assert json.loads((await advisor.ask(bridge, "again", "claude-assistant", CWD, profile="fake"))["answer"])


@pytest.mark.anyio
async def test_a_cancelled_call_kills_its_tree_and_frees_the_slot(make_bridge, tmp_path, monkeypatch):
    pidfile = tmp_path / "pids.txt"
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "tree")
    monkeypatch.setenv("FAKE_ADVISOR_PIDFILE", str(pidfile))
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as group:
            group.start_soon(advisor.ask, bridge, "q", "claude-assistant", CWD, None, None)
            await until(lambda: len(pids_in(pidfile)) == 2)
            scope.cancel()
    await all_dead(pids_in(pidfile))
    assert advisor._running == 0
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    write_config(bridge, {"fake": fake_profile()})
    assert json.loads((await advisor.ask(bridge, "after", "claude-assistant", CWD, profile="fake"))["answer"])


@pytest.mark.anyio
async def test_a_third_advisor_while_two_run_is_busy(make_bridge, tmp_path, monkeypatch):
    # Separate pidfiles avoid concurrent multi-process appends to one file on Windows CI.
    pid1, pid2 = tmp_path / "pid1.txt", tmp_path / "pid2.txt"
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "sleep")
    bridge = make_bridge()
    write_config(bridge, {
        "fake1": fake_profile(env={"FAKE_ADVISOR_PIDFILE": str(pid1)}),
        "fake2": fake_profile(env={"FAKE_ADVISOR_PIDFILE": str(pid2)}),
    })
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as group:
            group.start_soon(advisor.ask, bridge, "one", "claude-assistant", CWD, "fake1")
            group.start_soon(advisor.ask, bridge, "two", "claude-assistant", CWD, "fake2")
            await until(lambda: len(pids_in(pid1)) == 1 and len(pids_in(pid2)) == 1)
            with pytest.raises(BridgeError) as info:
                await advisor.ask(bridge, "three", "claude-assistant", CWD, profile="fake1")
            assert_code(info, "advisor_busy")
            scope.cancel()
    await all_dead(pids_in(pid1) + pids_in(pid2))
    assert advisor._running == 0


@pytest.mark.anyio
async def test_the_answer_is_recorded_as_observed_traffic_and_acked(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})
    result = await advisor.ask(bridge, "the question", "claude-assistant", CWD, profile="fake")
    msgs = bridge.get_messages(peer="advisor-fake", limit=10)["messages"]
    assert [m["from"] for m in msgs] == ["claude-assistant", "advisor-fake"]
    asked, answered = msgs
    assert asked["body"] == "the question" and answered["body"] == result["answer"]
    assert answered["reply_to"] == asked["id"]
    for msg in msgs:
        assert [d["state"] for d in msg["deliveries"]] == ["acked"]
    with sqlite3.connect(bridge.settings.db_path) as db:
        kinds = [row[0] for row in db.execute("SELECT kind FROM messages WHERE to_peer LIKE 'advisor-%' "
                                              "OR from_peer LIKE 'advisor-%'")]
    assert kinds == ["observed", "observed"]


@pytest.mark.anyio
async def test_a_failed_trace_still_returns_the_answer(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("trace store down")

    monkeypatch.setattr(bridge, "send_message", broken)
    result = await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake")
    assert json.loads(result["answer"])["stdin"].endswith("q\n")


@pytest.mark.anyio
async def test_a_long_trace_body_is_cut_to_the_body_limit_and_marked(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})
    long_question = "é" * 30000  # 60000 bytes, over the 32768 body limit
    await advisor.ask(bridge, long_question, "claude-assistant", CWD, profile="fake")
    asked = bridge.get_messages(peer="advisor-fake", limit=10)["messages"][0]
    assert len(asked["body"].encode("utf-8")) <= BODY_MAX_BYTES
    assert asked["body"].endswith("...[truncated]")


@pytest.mark.anyio
async def test_bad_arguments_are_refused_before_any_process_starts(make_bridge, tmp_path):
    bridge = make_bridge()
    # no config file at all: the argument checks must run first, so these are invalid_argument
    cases = [
        dict(question="", from_peer="claude-assistant", cwd=CWD),
        dict(question="q", from_peer="bad/name", cwd=CWD),
        dict(question="q", from_peer="claude-assistant", cwd=str(tmp_path / "no-such-dir")),
        dict(question="q", from_peer="claude-assistant", cwd=CWD, profile="bad/name"),
        dict(question="q", from_peer="claude-assistant", cwd=CWD, context=5),
    ]
    for case in cases:
        with pytest.raises(BridgeError) as info:
            await advisor.ask(bridge, **case)
        assert_code(info, "invalid_argument")


@pytest.mark.anyio
async def test_no_config_file_is_advisor_not_configured(make_bridge):
    bridge = make_bridge()
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "claude-assistant", CWD)
    assert_code(info, "advisor_not_configured")
    assert bridge.settings.advisors_path in info.value.detail


# ----------------------------------------------------------------- cwd, spawn failures, by_runtime

@pytest.mark.anyio
async def test_a_relative_cwd_is_invalid_argument(make_bridge):
    bridge = make_bridge()
    for cwd in ("relative/dir", ".", "tests"):
        with pytest.raises(BridgeError) as info:
            await advisor.ask(bridge, "q", "claude-assistant", cwd)
        assert_code(info, "invalid_argument")


@pytest.mark.anyio
@pytest.mark.parametrize("runtime", ["claude", "codex", "antigravity"])
async def test_a_command_that_cannot_start_is_advisor_failed_and_frees_the_slot(make_bridge, runtime):
    bridge = make_bridge()
    write_config(bridge, {"fake": {"runtime": runtime, "command": ["no-such-advisor-xyz"]}})
    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake")
    assert_code(info, "advisor_failed")
    assert "could not start" in info.value.detail and "no-such-advisor-xyz" in info.value.detail
    assert advisor._running == 0


@pytest.mark.anyio
async def test_without_a_profile_the_callers_runtime_picks_the_by_runtime_entry(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    bridge = make_bridge()
    bridge.register_peer("codex-helper", "codex", "h-codex", "/workspace/ws")
    bridge.register_peer("claude-helper", "claude", "h-claude", "/workspace/ws")
    write_config(bridge,
                 {"p-default": fake_profile(), "p-codex": fake_profile(runtime="codex"), "p-claude": fake_profile()},
                 by_runtime={"codex": "p-codex", "claude": "p-claude"})
    by_codex = await advisor.ask(bridge, "q", "codex-helper", CWD)
    by_claude = await advisor.ask(bridge, "q", "claude-helper", CWD)
    by_unknown = await advisor.ask(bridge, "q", "nobody-registered", CWD)
    assert [by_codex["profile"], by_claude["profile"], by_unknown["profile"]] == ["p-codex", "p-claude", "p-default"]
    assert by_codex["runtime"] == "codex" and by_claude["runtime"] == "claude"


# ----------------------------------------------------------------- the caller goes away

@pytest.mark.anyio
async def test_by_runtime_picks_the_antigravity_entry_for_an_agy_caller(make_bridge):
    bridge = make_bridge()
    bridge.register_peer("agy-helper", "antigravity", "h-agy", "/workspace/ws")
    write_config(bridge, {"p-default": fake_profile(), "p-agy": fake_profile(runtime="antigravity")},
                 by_runtime={"antigravity": "p-agy"})
    result = await advisor.ask(bridge, "q", "agy-helper", CWD)
    assert result["profile"] == "p-agy" and result["runtime"] == "antigravity"


@pytest.mark.anyio
async def test_a_caller_that_goes_away_stops_the_advisor_and_frees_the_slot(make_bridge, tmp_path, monkeypatch):
    pidfile = tmp_path / "pids.txt"
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "tree")
    monkeypatch.setenv("FAKE_ADVISOR_PIDFILE", str(pidfile))
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})

    async def caller_gone() -> bool:  # True once the advisor (and its grandchild) are running
        return len(pids_in(pidfile)) == 2

    with pytest.raises(BridgeError) as info:
        await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake", abandoned=caller_gone)
    assert_code(info, "advisor_cancelled")
    await all_dead(pids_in(pidfile), timeout=4)  # the poll is 1 s; the kill is on a thread
    assert advisor._running == 0
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    write_config(bridge, {"fake": fake_profile()})
    assert json.loads((await advisor.ask(bridge, "again", "claude-assistant", CWD, profile="fake"))["answer"])


@pytest.mark.anyio
async def test_a_failing_disconnect_probe_does_not_end_the_call(make_bridge, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    bridge = make_bridge()
    write_config(bridge, {"fake": fake_profile()})

    async def broken_probe() -> bool:
        raise RuntimeError("probe broke")

    result = await advisor.ask(bridge, "q", "claude-assistant", CWD, profile="fake", abandoned=broken_probe)
    assert json.loads(result["answer"])["stdin"].endswith("q\n")
    assert advisor._running == 0


def test_a_client_that_disconnects_stops_its_advisor_within_seconds(live: LiveServer, tmp_path, monkeypatch):
    """Over the real HTTP server: the caller closes its connection while ask_advisor runs. The tool's watcher sees
    the disconnect, stops the advisor tree and frees the slot; a new call is accepted afterwards."""
    pidfile = tmp_path / "pids.txt"
    write_config(live.bridge, {
        "tree": fake_profile(env={"FAKE_ADVISOR_MODE": "tree", "FAKE_ADVISOR_PIDFILE": str(pidfile)}),
        "echo": fake_profile(env={"FAKE_ADVISOR_MODE": "echo"}),
    })
    call = {"question": "q", "from_peer": "claude-assistant", "cwd": CWD}

    async def scenario() -> tuple[float, Any]:
        async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(10, read=30)) as http:
            transport = streamable_http_client(f"{live.base_url}/mcp", http_client=http)
            async with Client(transport) as client:
                async with anyio.create_task_group() as group:
                    group.start_soon(client.call_tool, "ask_advisor", {**call, "profile": "tree"})
                    await until(lambda: len(pids_in(pidfile)) == 2)
                    group.cancel_scope.cancel()  # the caller gives up; its connection closes when the client exits
            took = await all_dead(pids_in(pidfile), timeout=5)
            await until(lambda: advisor._running == 0, timeout=5)
            async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(10, read=30)) as http:
                transport = streamable_http_client(f"{live.base_url}/mcp", http_client=http)
                async with Client(transport) as client:
                    answered = payload(await client.call_tool("ask_advisor", {**call, "profile": "echo"}))
            return took, answered

    took, answered = anyio.run(scenario)
    assert took < 5
    assert answered["profile"] == "echo" and "q" in json.loads(answered["answer"])["stdin"]


# ----------------------------------------------------------------- the MCP tool over the live server

def test_ask_advisor_is_a_tool_and_round_trips_over_mcp(live: LiveServer, monkeypatch):
    monkeypatch.setenv("FAKE_ADVISOR_MODE", "echo")
    write_config(live.bridge, {"fake": fake_profile()}, by_runtime={})

    async def scenario(client: Client):
        answered = payload(await client.call_tool("ask_advisor", {
            "question": "which file?", "from_peer": "claude-assistant", "cwd": CWD, "profile": "fake"}))
        missing = await client.call_tool("ask_advisor", {
            "question": "which file?", "from_peer": "claude-assistant", "cwd": CWD, "profile": "nope"})
        return answered, missing

    answered, missing = run_mcp(live, scenario)
    assert answered["profile"] == "fake" and answered["runtime"] == "claude"
    assert "which file?" in json.loads(answered["answer"])["stdin"]
    assert missing.is_error and "advisor_not_configured" in missing.content[0].text
