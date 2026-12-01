"""Thin MCP facade over the Bridge service (spec §5.2), mounted at /mcp by api.py.

Peers use these tools over MCP: list_peers, send_message, list_sessions and launch_session.
Everything else stays on the REST surface (`/api/*`).
"""

import contextlib
import hashlib
import shlex
from collections.abc import Iterator

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .service import Bridge, BridgeError, Kind, _invalid, _peer_name, _text

COMMAND_RUNTIMES = ("claude", "codex")  # the caller runs agent-bridge-session in its own shell
APP_RUNTIMES = ("antigravity", "agy")  # the Bridge opens an Antigravity App conversation itself
HOST_RUNTIMES = ("dsh",)  # the Bridge asks a running DeepSeek Harness (with the agent-bridge-dsh plugin) to open it


@contextlib.contextmanager
def _tool_errors() -> Iterator[None]:
    try:
        yield
    except BridgeError as exc:
        raise ToolError(f"{exc.code}: {exc.detail}") from exc


def build_mcp(bridge: Bridge) -> MCPServer:
    mcp = MCPServer("agent-bridge")

    @mcp.tool()
    async def list_peers(include_sessions: bool = False, runtime: str | None = None,
                         workspace: str | None = None) -> dict:
        """List the registered peers with their status and unread counts; include_sessions adds the Claude sessions.
        runtime (claude, codex, antigravity, dsh, human, other) and workspace filter the peers; a workspace matches
        ignoring case, slash direction and a trailing slash."""
        with _tool_errors():
            data = bridge.list_peers(runtime=runtime, workspace=workspace)
        return data if include_sessions else {"peers": data["peers"]}

    @mcp.tool()
    async def send_message(to: str, body: str, from_peer: str, kind: Kind = "request",
                           thread: str | None = None, reply_to: str | None = None) -> dict:
        """Send a message to one peer, or "*" for everyone else; only kind "request" expects a reply.
        Returns a compact receipt: ids, routing, recipient count, and the body's MD5 and UTF-8 size
        (the body itself is not echoed back)."""
        with _tool_errors():
            message, created = bridge.send_message(from_peer, to, body, kind=kind, thread=thread, reply_to=reply_to)
        stored = message["body"].encode("utf-8")
        return {
            "id": message["id"], "thread": message["thread"], "reply_to": message["reply_to"],
            "from": message["from"], "to": message["to"], "kind": message["kind"],
            "recipients": len(message["deliveries"]),
            "body_md5": hashlib.md5(stored).hexdigest(), "body_bytes": len(stored),
            "created": created, "created_at": message["created_at"],
        }

    @mcp.tool()
    async def list_sessions(opened_by: str | None = None, runtime: str | None = None) -> dict:
        """List the sessions that agents opened for other agents (the launch ledger), newest first:
        who opened each one, its peer, handle, pid, status and whether it is alive now."""
        with _tool_errors():
            return bridge.list_launches(opened_by=opened_by, runtime=runtime)

    @mcp.tool()
    async def launch_session(runtime: str, cwd: str, name: str, from_peer: str, task: str | None = None,
                             model: str | None = None, effort: str | None = None) -> dict:
        """Open a new independent session under the peer name `name`, and return what happened.
        runtime claude or codex: this returns a command for the caller to run in its own shell
        (agent-bridge-session start ...); it runs nothing and records nothing, because the script records the launch.
        The task is not put in the command: send it with send_message once the session has registered ("then").
        runtime antigravity (alias agy): the Bridge opens an Antigravity App conversation itself, which works only when
        the Bridge runs as the App sidecar; this returns {"status": "launched", ...} with the Launch.
        runtime dsh: the Bridge asks a running DeepSeek Harness (with the agent-bridge-dsh plugin) to open the session
        in its Web UI and sends the task; it never starts dsh, and fails with dsh_unavailable when none is running.
        The new session is an independent session, not a subagent. `name` must not be an online peer;
        message an online peer with send_message instead."""
        with _tool_errors():
            peer = _peer_name(name, "name")
            opener = _peer_name(from_peer, "from_peer")
            folder = _text(cwd, "cwd")
            if runtime in APP_RUNTIMES:
                launch = await bridge.launch_antigravity(opener, peer, folder, task=task, model=model)
                # The Launch's own status stays "registered" in the ledger; here the tool reports the outcome.
                return {**launch, "status": "launched"}
            if runtime in HOST_RUNTIMES:
                launch = await bridge.launch_dsh(opener, peer, folder, task=task, model=model)
                return {**launch, "status": "launched"}
            if runtime not in COMMAND_RUNTIMES:
                raise _invalid(f"runtime must be one of: "
                               f"{', '.join(COMMAND_RUNTIMES + APP_RUNTIMES + HOST_RUNTIMES)}")
            online = {p["peer"] for p in bridge.list_peers()["peers"] if p["status"] != "offline"}
            if peer in online:
                raise BridgeError("peer_online", 409,
                                  f"peer {peer!r} is online; message it with send_message instead")
        argv = ["agent-bridge-session", "start", "--runtime", runtime, "--cwd", folder,
                "--name", peer, "--from", opener]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        result = {"status": "run_in_caller_shell", "peer": peer, "runtime": runtime, "command": shlex.join(argv)}
        if task:  # free text survives no shell's quoting reliably (PowerShell drops embedded quotes): send it after
            result["then"] = (f"once the command prints \"registered\": true, send the task to {peer!r} "
                              "with send_message (kind request)")
        return result

    return mcp
