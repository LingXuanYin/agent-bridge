"""The /mcp facade driven by the real mcp Client over Streamable HTTP (spec §5.2, decision D11).

/mcp exposes exactly list_peers, send_message, list_sessions and launch_session.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import sys
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from agent_bridge import mcp_server, service
from conftest_http import LiveServer, live, play_dsh_host, start_server, wait_until  # noqa: F401 (fixtures)

EXPECTED_TOOLS = ["launch_session", "list_peers", "list_sessions", "send_message"]


@pytest.fixture
def windows_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """claude and codex launches are Windows-only; pin the platform so these tests hold on any host."""
    monkeypatch.setattr(mcp_server, "_windows", lambda: True)


def run_mcp(live_server: LiveServer, scenario: Callable[[Client], Awaitable[Any]], path: str = "/mcp") -> Any:
    """Run `scenario` against the live MCP endpoint. The http client is built with trust_env=False
    and the whole scenario is bounded, so a hang fails the test instead of stalling the suite."""

    async def main() -> Any:
        async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(10, read=30)) as http:
            transport = streamable_http_client(f"{live_server.base_url}{path}", http_client=http)
            async with Client(transport) as client:
                with anyio.fail_after(20):
                    return await scenario(client)

    return anyio.run(main)


def payload(result: Any) -> Any:
    """The JSON a tool returned: every result is one text content item holding the dict."""
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def test_lists_exactly_the_five_tools_with_their_parameters(live):
    async def scenario(client: Client):
        return await client.list_tools()

    tools = run_mcp(live, scenario).tools
    assert sorted(tool.name for tool in tools) == EXPECTED_TOOLS
    send = next(tool for tool in tools if tool.name == "send_message")
    schema = send.model_dump(by_alias=True)["inputSchema"]
    assert sorted(schema["properties"]) == ["body", "from_peer", "reply_to", "to"]
    assert sorted(schema["required"]) == ["body", "from_peer", "to"]


def test_claude_mcp_endpoint_hides_messaging_tools(live):
    """/mcp/claude exposes only the tools Claude Code has no native equivalent for."""
    async def scenario(client: Client):
        tools = (await client.list_tools()).tools
        sessions = payload(await client.call_tool("list_sessions", {}))
        return tools, sessions

    tools, sessions = run_mcp(live, scenario, path="/mcp/claude")
    assert sorted(tool.name for tool in tools) == ["launch_session", "list_sessions"]
    assert sessions == {"launches": []}


def test_send_message_still_accepts_the_retired_kind_and_thread_arguments(live):
    """An old client that still sends kind and thread is not refused; the receipt carries neither."""
    register_claude_assistant(live)

    async def scenario(client: Client):
        return payload(await client.call_tool(
            "send_message", {"from_peer": "agy-lead", "to": "claude-assistant", "body": "old client",
                             "kind": "request", "thread": "thr_old"}))

    sent = run_mcp(live, scenario)
    assert sent["created"] is True and sent["to"] == "claude-assistant"
    assert "kind" not in sent and "thread" not in sent


def register_claude_assistant(live) -> None:
    """The Bridge refuses a message to a name nobody holds: the recipient registers first."""
    with live.client() as client:
        client.post("/api/peers/register", json={"peer": "claude-assistant", "runtime": "other",
                                                  "handle": "h-claude-assistant", "workspace": "/w"}).raise_for_status()


def test_send_message_and_list_peers_round_trip(live):
    register_claude_assistant(live)

    async def scenario(client: Client):
        sent = payload(await client.call_tool(
            "send_message", {"from_peer": "agy-lead", "to": "claude-assistant", "body": "review please"}))
        peers = payload(await client.call_tool("list_peers", {}))
        return sent, peers

    sent, peers = run_mcp(live, scenario)
    assert sent["created"] is True
    assert sent["from"] == "agy-lead" and sent["to"] == "claude-assistant"
    assert sent["id"].startswith("msg_") and sent["recipients"] == 1
    # A compact receipt: the body is not echoed back, only its checksum and size.
    assert "body" not in sent and "summary" not in sent and "deliveries" not in sent and "message" not in sent
    assert sent["body_md5"] == hashlib.md5("review please".encode("utf-8")).hexdigest()
    assert sent["body_bytes"] == len("review please".encode("utf-8"))
    assert sorted(peers) == ["peers"]


def test_list_peers_adds_claude_sessions_only_when_asked(live):
    async def scenario(client: Client):
        return await client.call_tool("list_peers", {"include_sessions": True})

    assert sorted(payload(run_mcp(live, scenario))) == ["claude_sessions", "peers"]


def test_bridge_error_is_a_tool_error_that_carries_the_code(live):
    async def scenario(client: Client):
        return await client.call_tool(
            "send_message", {"from_peer": "agy-lead", "to": "claude-assistant", "body": "x" * 40000})

    result = run_mcp(live, scenario)
    assert result.is_error is True
    assert "body_too_large" in result.content[0].text


LAUNCH = {"runtime": "codex", "cwd": "C:/work/app", "name": "cx-helper", "from_peer": "agy-lead"}


def register_peer(live, peer: str, runtime: str, handle: str, workspace: str = "/workspace/app") -> None:
    with live.client() as client:
        response = client.post("/api/peers/register", json={
            "peer": peer, "runtime": runtime, "handle": handle, "workspace": workspace})
    assert response.status_code == 200, response.text


def test_list_peers_takes_runtime_and_workspace_filters(live):
    register_peer(live, "cx-1", "codex", "t1", "C:\\work\\app")
    register_peer(live, "agy-lead", "antigravity", "conv", "c:/work/app/")
    register_peer(live, "cx-2", "codex", "t2", "/work/other")

    async def scenario(client: Client):
        return await client.call_tool("list_peers", {"runtime": "codex", "workspace": "C:/work/app"})

    assert [p["peer"] for p in payload(run_mcp(live, scenario))["peers"]] == ["cx-1"]


def test_list_peers_hides_offline_peers_unless_include_offline(live):
    register_peer(live, "cx-live", "codex", "t-live")
    register_peer(live, "cx-gone", "codex", "t-gone")
    with live.client() as client:
        assert client.post("/api/peers/cx-gone/status", json={"status": "offline"}).status_code == 200

    async def scenario(client: Client):
        default = payload(await client.call_tool("list_peers", {}))
        everyone = payload(await client.call_tool("list_peers", {"include_offline": True}))
        return default, everyone

    default, everyone = run_mcp(live, scenario)
    assert "cx-gone" not in [p["peer"] for p in default["peers"]]
    assert "cx-live" in [p["peer"] for p in default["peers"]]
    gone = next(p for p in everyone["peers"] if p["peer"] == "cx-gone")
    assert gone["status"] == "offline"


def test_list_sessions_shows_the_recorded_launches(live):
    with live.client() as client:
        launch = client.post("/api/launches", json={
            "opened_by": "agy-lead", "runtime": "codex", "peer": "cx-helper", "cwd": "C:/work/app"}).json()

    async def scenario(client: Client):
        return await client.call_tool("list_sessions", {"opened_by": "agy-lead", "runtime": "codex"})

    listing = payload(run_mcp(live, scenario))
    assert [item["id"] for item in listing["launches"]] == [launch["id"]]
    assert listing["launches"][0]["alive"] is False  # cx-helper is not registered


def test_launch_session_returns_the_command_and_records_nothing(live, windows_host):
    async def scenario(client: Client):
        result = payload(await client.call_tool(
            "launch_session", {**LAUNCH, "task": "review the diff", "model": "gpt-5", "effort": "high"}))
        ledger = payload(await client.call_tool("list_sessions", {}))
        return result, ledger

    result, ledger = run_mcp(live, scenario)
    expected = shlex.join(["agent-bridge-session", "start", "--runtime", "codex", "--cwd", "C:/work/app",
                           "--name", "cx-helper", "--from", "agy-lead",
                           "--model", "gpt-5", "--effort", "high"])
    assert result["command"] == expected and "review the diff" not in expected  # the task goes by send_message
    assert (result["status"], result["peer"], result["runtime"]) == ("run_in_caller_shell", "cx-helper", "codex")
    assert "send_message" in result["then"]
    assert ledger == {"launches": []}


def test_launch_session_command_has_only_the_optional_flags_given(live, windows_host):
    async def scenario(client: Client):
        return await client.call_tool("launch_session", {**LAUNCH, "runtime": "claude", "effort": "low"})

    command = payload(run_mcp(live, scenario))["command"]
    assert command == shlex.join(["agent-bridge-session", "start", "--runtime", "claude", "--cwd", "C:/work/app",
                                  "--name", "cx-helper", "--from", "agy-lead", "--effort", "low"])


def test_launch_session_refuses_a_name_that_is_online(live, windows_host):
    register_peer(live, "cx-helper", "codex", "thread-1")

    async def scenario(client: Client):
        return await client.call_tool("launch_session", LAUNCH)

    result = run_mcp(live, scenario)
    assert result.is_error is True
    assert "peer_online" in result.content[0].text and "send_message" in result.content[0].text


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_launch_session_on_a_non_windows_host_says_unsupported_platform(live, monkeypatch, runtime):
    monkeypatch.setattr(mcp_server, "_windows", lambda: False)

    async def scenario(client: Client):
        result = await client.call_tool("launch_session", {**LAUNCH, "runtime": runtime})
        ledger = payload(await client.call_tool("list_sessions", {}))
        return result, ledger

    result, ledger = run_mcp(live, scenario)
    assert result.is_error is True
    text = result.content[0].text
    assert "unsupported_platform: " in text and "Windows Terminal" in text and sys.platform in text
    assert "run_in_caller_shell" not in text and ledger == {"launches": []}


def test_launch_session_antigravity_without_the_sidecar_is_unavailable(live, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)

    async def scenario(client: Client):
        return await client.call_tool("launch_session", {**LAUNCH, "runtime": "antigravity"})

    result = run_mcp(live, scenario)
    assert result.is_error is True
    assert "antigravity_unavailable" in result.content[0].text
    assert "can be opened only when the Bridge runs as the Antigravity App sidecar" in result.content[0].text


def test_launch_session_opens_an_antigravity_conversation_under_the_alias_agy(live, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:5555")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-secret")
    monkeypatch.setattr(service, "_create_conversation", lambda addr, token, body: "conv-mcp-1")

    async def scenario(client: Client):
        result = payload(await client.call_tool(
            "launch_session", {**LAUNCH, "runtime": "agy", "name": "agy-helper", "task": "look at it"}))
        ledger = payload(await client.call_tool("list_sessions", {"runtime": "antigravity"}))
        return result, ledger

    result, ledger = run_mcp(live, scenario)
    assert result["status"] == "launched" and result["runtime"] == "antigravity"
    assert result["peer"] == "agy-helper" and result["handle"] == "conv-mcp-1" and result["alive"] is True
    [recorded] = ledger["launches"]
    assert recorded["status"] == "registered" and recorded["opened_by"] == "agy-lead"


def test_launch_session_refuses_an_online_antigravity_name(live):
    register_peer(live, "agy-helper", "antigravity", "conv-old")

    async def scenario(client: Client):
        return await client.call_tool("launch_session", {**LAUNCH, "runtime": "antigravity", "name": "agy-helper"})

    result = run_mcp(live, scenario)
    assert result.is_error is True and "peer_online" in result.content[0].text


def test_launch_session_rejects_a_bad_name_and_an_unknown_runtime(live):
    async def scenario(client: Client):
        bad_name = await client.call_tool("launch_session", {**LAUNCH, "name": "bad/name"})
        bad_runtime = await client.call_tool("launch_session", {**LAUNCH, "runtime": "human"})
        return bad_name, bad_runtime

    bad_name, bad_runtime = run_mcp(live, scenario)
    assert bad_name.is_error is True and "invalid_argument" in bad_name.content[0].text
    assert bad_runtime.is_error is True and "invalid_argument" in bad_runtime.content[0].text


def test_launch_session_dsh_without_a_running_dsh_is_unavailable(live):
    async def scenario(client: Client):
        return await client.call_tool("launch_session", {**LAUNCH, "runtime": "dsh"})

    result = run_mcp(live, scenario)
    assert result.is_error is True and "dsh_unavailable" in result.content[0].text


def test_launch_session_refuses_an_online_dsh_name(live):
    register_peer(live, "dsh-helper", "dsh", "session-old")

    async def scenario(client: Client):
        return await client.call_tool("launch_session", {**LAUNCH, "runtime": "dsh", "name": "dsh-helper"})

    result = run_mcp(live, scenario)
    assert result.is_error is True and "peer_online" in result.content[0].text


def test_launch_session_dsh_opens_the_session_in_a_running_dsh(live):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(play_dsh_host, live, "dsh-host-mcp", "session-mcp-1")
        assert wait_until(lambda: "dsh-host-mcp" in live.bridge._dsh_hosts)  # noqa: SLF001

        async def scenario(client: Client):
            return payload(await client.call_tool(
                "launch_session", {**LAUNCH, "runtime": "dsh", "name": "dsh-helper", "task": "look at it"}))

        launched = run_mcp(live, scenario)
        assert future.result(timeout=15) == {"accepted": True}
    assert launched["status"] == "launched" and launched["runtime"] == "dsh"
    assert launched["peer"] == "dsh-helper" and launched["handle"] == "session-mcp-1" and launched["alive"] is True


def test_list_peers_passes_the_gateway_role_and_integrity_through_and_no_tool_was_added(live):
    """Delivery redesign §3.6: MCP gets no new tool; a peer's meta (role, integrity) comes back as registered."""
    with live.client() as http:
        http.post("/api/peers/register", json={
            "peer": "agent-bridge-gateway-high", "runtime": "claude", "handle": "sess-g", "workspace": "/workspace/app",
            "meta": {"integrity": "S-1-16-12288", "role": "gateway"}}).raise_for_status()

    async def scenario(client: Client):
        tools = (await client.list_tools()).tools
        peers = payload(await client.call_tool("list_peers", {}))["peers"]
        return tools, peers

    tools, peers = run_mcp(live, scenario)
    assert sorted(tool.name for tool in tools) == EXPECTED_TOOLS
    assert [(p["peer"], p["meta"]) for p in peers] == [
        ("agent-bridge-gateway-high", {"integrity": "S-1-16-12288", "role": "gateway"})]
