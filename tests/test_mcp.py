"""The /mcp facade driven by the real mcp Client over Streamable HTTP (spec §5.2, decision D11).

The Antigravity plugin needs only two tools, so /mcp exposes exactly list_peers and send_message.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from conftest_http import LiveServer, live, start_server  # noqa: F401 (live needs start_server)

EXPECTED_TOOLS = ["list_peers", "send_message"]


def run_mcp(live_server: LiveServer, scenario: Callable[[Client], Awaitable[Any]]) -> Any:
    """Run `scenario` against the live /mcp endpoint. The http client is built with trust_env=False
    and the whole scenario is bounded, so a hang fails the test instead of stalling the suite."""

    async def main() -> Any:
        async with httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(10, read=30)) as http:
            transport = streamable_http_client(f"{live_server.base_url}/mcp", http_client=http)
            async with Client(transport) as client:
                with anyio.fail_after(20):
                    return await scenario(client)

    return anyio.run(main)


def payload(result: Any) -> Any:
    """The JSON a tool returned: every result is one text content item holding the dict."""
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def test_lists_exactly_the_two_tools_with_their_parameters(live):
    async def scenario(client: Client):
        return await client.list_tools()

    tools = run_mcp(live, scenario).tools
    assert sorted(tool.name for tool in tools) == EXPECTED_TOOLS
    send = next(tool for tool in tools if tool.name == "send_message")
    schema = send.model_dump(by_alias=True)["inputSchema"]
    assert sorted(schema["properties"]) == ["body", "from_peer", "kind", "reply_to", "thread", "to"]
    assert sorted(schema["required"]) == ["body", "from_peer", "to"]


def test_send_message_and_list_peers_round_trip(live):
    async def scenario(client: Client):
        sent = payload(await client.call_tool(
            "send_message", {"from_peer": "agy-lead", "to": "claude-assistant", "body": "review please"}))
        peers = payload(await client.call_tool("list_peers", {}))
        return sent, peers

    sent, peers = run_mcp(live, scenario)
    assert sent["created"] is True
    assert sent["message"]["from"] == "agy-lead" and sent["message"]["kind"] == "request"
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
