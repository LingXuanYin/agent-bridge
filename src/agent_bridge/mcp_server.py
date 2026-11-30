"""Thin MCP facade over the Bridge service (spec §5.2), mounted at /mcp by api.py.

Only the two tools the Antigravity agent uses; everything else stays on the REST surface (`/api/*`).
"""

import contextlib
from collections.abc import Iterator

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .service import Bridge, BridgeError, Kind


@contextlib.contextmanager
def _tool_errors() -> Iterator[None]:
    try:
        yield
    except BridgeError as exc:
        raise ToolError(f"{exc.code}: {exc.detail}") from exc


def build_mcp(bridge: Bridge) -> MCPServer:
    mcp = MCPServer("agent-bridge")

    @mcp.tool()
    async def list_peers(include_sessions: bool = False) -> dict:
        """List the registered peers with their status and unread counts; include_sessions adds the Claude sessions."""
        with _tool_errors():
            data = bridge.list_peers()
        return data if include_sessions else {"peers": data["peers"]}

    @mcp.tool()
    async def send_message(to: str, body: str, from_peer: str, kind: Kind = "request",
                           thread: str | None = None, reply_to: str | None = None) -> dict:
        """Send a message to one peer, or "*" for everyone else; only kind "request" expects a reply."""
        with _tool_errors():
            message, created = bridge.send_message(from_peer, to, body, kind=kind, thread=thread, reply_to=reply_to)
        return {"message": message, "created": created}

    return mcp
