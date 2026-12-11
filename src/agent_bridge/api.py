"""REST (`/api/*`), SSE (`/api/events`) and dashboard (`/`) surfaces over the Bridge.

Every handler is `async def` on purpose: the Bridge runs on one event loop (one SQLite
connection, asyncio waiters, subscription queues), so no handler may be pushed to
Starlette's thread pool. Payloads pass through verbatim from the service. The only
rename is the edge key "from" (request body and query), which maps to `from_peer`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, config
from .mcp_server import build_mcp
from .service import Bridge, BridgeError, Settings

VERSION = __version__
INDEX_PATH = Path(__file__).resolve().parent / "web" / "index.html"
PLACEHOLDER_PAGE = (
    '<!doctype html><meta charset="utf-8"><title>Agent Bridge</title>'
    "<p>Agent Bridge — dashboard pending</p>"
)
SSE_PING_SECONDS = 15
# Optional fields of POST /api/messages. Only keys the caller actually sent are forwarded,
# because an explicit None would replace the service default (priority "normal").
# Other keys (old clients' "kind" and "thread") are ignored.
MESSAGE_OPTIONAL_FIELDS = ("reply_to", "priority", "summary", "refs", "client_msg_id", "observe_only")


def _bridge(request: Request) -> Bridge:
    return request.app.state.bridge


async def _json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except (ValueError, RecursionError) as exc:  # JSONDecodeError/UnicodeDecodeError; deep nesting
        raise BridgeError("invalid_argument", 400, f"request body is not valid JSON: {exc}") from None
    if not isinstance(payload, dict):
        raise BridgeError("invalid_argument", 400, "request body must be a JSON object")
    return payload


def _int_param(params: Mapping[str, str], name: str, default: int) -> int:
    raw = params.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise BridgeError("invalid_argument", 400, f"{name} must be an integer") from None


def _float_param(params: Mapping[str, str], name: str, default: float | None) -> float | None:
    raw = params.get(name)
    if raw is None:
        return default
    try:
        return float(raw)  # NaN is rejected by the service (invalid_argument), infinities are clamped there
    except ValueError:
        raise BridgeError("invalid_argument", 400, f"{name} must be a number") from None


def _bool_param(params: Mapping[str, str], name: str) -> bool:
    raw = params.get(name)
    if raw is None or raw == "false":
        return False
    if raw == "true":
        return True
    raise BridgeError("invalid_argument", 400, f"{name} must be 'true' or 'false'")


def _sse(event: str, data: Any) -> dict[str, str]:
    return {"event": event, "data": json.dumps(data, ensure_ascii=False)}


async def health(request: Request) -> JSONResponse:
    uptime = time.monotonic() - request.app.state.started_at
    return JSONResponse({"ok": True, "version": VERSION, "uptime_sec": int(uptime),
                         "stats": _bridge(request).stats()})


async def stats(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).stats())


async def list_peers(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).list_peers())


async def register_peer(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    # Omitted optional fields arrive as None, which the service reads as "not given".
    view = _bridge(request).register_peer(
        peer=payload.get("peer"),
        runtime=payload.get("runtime"),
        handle=payload.get("handle"),
        workspace=payload.get("workspace"),
        status=payload.get("status"),
        pid=payload.get("pid"),
        meta=payload.get("meta"),
        derived=payload.get("derived") is True,  # a hook's folder-based default name: the Bridge picks the final one
        # the caller replaces the session that holds this name (else an online holder answers 409 peer_name_taken)
        takeover=payload.get("takeover") is True,
        fresh=payload.get("fresh") is True,  # first registration of a new process: its handle's old claims go back
    )
    return JSONResponse(view)


async def ensure_gateway(request: Request) -> JSONResponse:
    """Body {"peer": <the asking session>, "integrity": <its integrity level>}. Answers {"launch": true, "name",
    "cwd", "lease_sec"} to the one session that should start the gateway of that level, {"launch": false, "reason"}
    to everybody else (a gateway is online, or another session holds the launch lease)."""
    payload = await _json_object(request)
    return JSONResponse(_bridge(request).ensure_gateway(payload.get("peer"), payload.get("integrity")))


async def update_peer_status(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = _bridge(request).update_status(
        request.path_params["peer"],
        status=payload.get("status"),
        handle=payload.get("handle"),
        workspace=payload.get("workspace"),
    )
    return JSONResponse(view)


async def send_message(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    fields: dict[str, Any] = {
        "from_peer": payload.get("from"),
        "to": payload.get("to"),
        "body": payload.get("body"),
    }
    fields.update({key: payload[key] for key in MESSAGE_OPTIONAL_FIELDS if key in payload})
    message, created = _bridge(request).send_message(**fields)
    return JSONResponse(message, status_code=201 if created else 200)


async def list_messages(request: Request) -> JSONResponse:
    params = request.query_params
    result = _bridge(request).get_messages(
        to=params.get("to"),
        from_peer=params.get("from"),
        peer=params.get("peer"),
        state=params.get("state"),
        limit=_int_param(params, "limit", 50),
        mark_delivered=_bool_param(params, "mark_delivered"),
        deliverable=_bool_param(params, "deliverable"),
        lease_sec=_float_param(params, "lease_sec", None),  # the lease of what mark_delivered claims
    )
    return JSONResponse(result)


async def read_message(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).get_message(request.path_params["message_id"]))


async def ack_message(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = _bridge(request).ack_message(request.path_params["message_id"], payload.get("peer"),
                                        attempt=payload.get("attempt"))
    return JSONResponse(view)


async def nack_message(request: Request) -> JSONResponse:
    """Body {"peer": <recipient>, "reason"?: str, "relay"?: <gateway peer that failed to forward>, "attempt"?: int}.
    attempt: the claim being given back; another number than the delivery's current attempts is a no-op."""
    payload = await _json_object(request)
    view = _bridge(request).nack_message(request.path_params["message_id"], payload.get("peer"),
                                         reason=payload.get("reason"), relay=payload.get("relay"),
                                         attempt=payload.get("attempt"))
    return JSONResponse(view)


async def renew_message(request: Request) -> JSONResponse:
    """Body {"peer": <recipient>, "lease_sec"?: number, "attempt"?: int}: the claimer still holds the message and
    needs more time. attempt: the claim being renewed; another number than the current one is a no-op."""
    payload = await _json_object(request)
    view = _bridge(request).renew_message(request.path_params["message_id"], payload.get("peer"),
                                          lease_sec=payload.get("lease_sec"), attempt=payload.get("attempt"))
    return JSONResponse(view)


async def requeue_message(request: Request) -> JSONResponse:
    """Body {"peer": <recipient>}: a person puts a dead or stuck delivery back in line."""
    payload = await _json_object(request)
    view = _bridge(request).requeue_message(request.path_params["message_id"], payload.get("peer"))
    return JSONResponse(view)


async def wait_for_peer(request: Request) -> JSONResponse:
    params = request.query_params
    handle = params.get("handle")
    if not handle:
        raise BridgeError("invalid_argument", 400, "query parameter handle is required")
    result = await _bridge(request).wait(
        request.path_params["peer"],
        handle,
        timeout=_float_param(params, "timeout", 60.0),
        peek=params.get("peek") in ("1", "true"),
        relay="only" if params.get("relay") == "only" else params.get("relay") in ("1", "true"),
        lease_sec=_float_param(params, "lease_sec", None),
        # A waiter whose client has gone must not mark messages delivered.
        is_disconnected=request.is_disconnected,
    )
    return JSONResponse(result)


async def list_pauses(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).list_pauses())


async def resume_pause(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    return JSONResponse(_bridge(request).resume_pair(payload.get("a"), payload.get("b")))


async def create_launch(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = _bridge(request).record_launch(
        opened_by=payload.get("opened_by"),
        runtime=payload.get("runtime"),
        peer=payload.get("peer"),
        cwd=payload.get("cwd"),
        handle=payload.get("handle"),
        pid=payload.get("pid"),
        task_message_id=payload.get("task_message_id"),
    )
    return JSONResponse(view, status_code=201)


async def create_antigravity_launch(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    # The service runs the blocking CreateConversation call in a worker thread and keeps DB work on the loop.
    view = await _bridge(request).launch_antigravity(
        opened_by=payload.get("opened_by"),
        peer=payload.get("peer"),
        cwd=payload.get("cwd"),
        task=payload.get("task"),
        model=payload.get("model"),
    )
    return JSONResponse(view, status_code=201)


async def dsh_launcher_wait(request: Request) -> JSONResponse:
    params = request.query_params
    result = await _bridge(request).dsh_wait(params.get("host"), timeout=_float_param(params, "timeout", 50.0),
                                             is_disconnected=request.is_disconnected)
    return JSONResponse(result)


async def dsh_launcher_result(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = _bridge(request).dsh_result(payload.get("host"), payload.get("request_id"), payload.get("ok"),
                                       session_id=payload.get("session_id"), error=payload.get("error"))
    return JSONResponse(view)


async def create_dsh_launch(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = await _bridge(request).launch_dsh(
        opened_by=payload.get("opened_by"),
        peer=payload.get("peer"),
        cwd=payload.get("cwd"),
        task=payload.get("task"),
        model=payload.get("model"),
    )
    return JSONResponse(view, status_code=201)


async def update_launch(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = _bridge(request).update_launch(
        request.path_params["launch_id"],
        handle=payload.get("handle"),
        pid=payload.get("pid"),
        status=payload.get("status"),
        task_message_id=payload.get("task_message_id"),
    )
    return JSONResponse(view)


async def list_launches(request: Request) -> JSONResponse:
    params = request.query_params
    # An empty filter (?opened_by=&runtime=) means no filter.
    return JSONResponse(_bridge(request).list_launches(opened_by=params.get("opened_by") or None,
                                                       runtime=params.get("runtime") or None))


async def event_stream(request: Request) -> EventSourceResponse:
    bridge = _bridge(request)

    async def events() -> AsyncIterator[dict[str, str]]:
        subscription = bridge.subscribe()
        try:
            # No await between subscribe() and snapshot(), so no event can fall into the gap.
            yield _sse("snapshot", bridge.snapshot())
            while True:
                item = await subscription.get()
                yield _sse(item["event"], item["data"])
        finally:
            subscription.close()  # runs when the client disconnects and sse-starlette cancels us

    return EventSourceResponse(events(), ping=SSE_PING_SECONDS)


async def index(request: Request) -> HTMLResponse:
    # The dashboard may not be framed by another site (clickjacking); a top-level navigation is unaffected.
    headers = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}
    if INDEX_PATH.is_file():
        return HTMLResponse(INDEX_PATH.read_text(encoding="utf-8"), headers=headers)
    return HTMLResponse(PLACEHOLDER_PAGE, headers=headers)


async def bridge_error(request: Request, exc: BridgeError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status)


UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class LocalOnlyGuard:
    """Refuses the requests a web page in the user's browser could make to the Bridge (every route, MCP included).

    - Host must be the Bridge's own listening address (127.0.0.1, localhost or [::1] with the port the server
      listens on): a DNS-rebound name is refused with 421.
    - An Origin header, when sent, must be the Bridge's own page (http://127.0.0.1:<port>, localhost, [::1]);
      anything else, "null" included, is refused with 403. Requests without Origin (CLI clients, hooks) pass.
    - A Sec-Fetch-Site header other than same-origin or none is refused with 403: it covers the no-cors GETs
      (wait, mark_delivered) that a browser sends without Origin.
    - A state-changing request that carries a body must declare application/json, so a cross-site form or
      fetch with text/plain cannot reach a route; it is refused with 415.

    Pure ASGI, not BaseHTTPMiddleware: SSE streams and long-poll disconnect checks must see the raw
    connection. The listening port comes from the server socket (scope["server"]), so it is right for any
    port, including the free ports tests bind.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        refusal = _refusal(scope, _listen_port(scope))
        if refusal is None:
            await self.app(scope, receive, send)
            return
        status, code, detail = refusal
        await JSONResponse({"error": code, "detail": detail}, status_code=status)(scope, receive, send)


def _listen_port(scope: Scope) -> int:
    server = scope.get("server")
    if server and isinstance(server[1], int):
        return server[1]
    return config.load_port()


def _refusal(scope: Scope, port: int) -> tuple[int, str, str] | None:
    headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
    host = headers.get("host", "").lower()
    if host not in {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}:
        return 421, "forbidden_host", "Host must be the Bridge's own address (127.0.0.1, localhost or [::1]) and port"
    origin = headers.get("origin")
    if origin is not None and origin.lower() not in {
        f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}",
    }:
        return 403, "forbidden_origin", "cross-origin requests to the Bridge are refused"
    # Browsers omit Origin on a no-cors GET (an <img> or fetch to /wait or ?mark_delivered=true), but every
    # current browser sends Sec-Fetch-Site: only the Bridge's own page ("same-origin") and a typed URL ("none")
    # pass. "same-site" is refused too: another local web app on a different port is same-site.
    fetch_site = headers.get("sec-fetch-site")
    # The one exception: a top-level navigation to the dashboard page (typing or following a link from another site).
    navigating = (scope["method"] == "GET" and scope["path"] == "/"
                  and headers.get("sec-fetch-mode", "").lower() == "navigate"
                  and headers.get("sec-fetch-dest", "").lower() == "document")
    if fetch_site is not None and fetch_site.lower() not in {"same-origin", "none"} and not navigating:
        return 403, "forbidden_origin", "cross-site requests to the Bridge are refused"
    if scope["method"] in UNSAFE_METHODS and _has_body(headers):
        if not _is_json(headers.get("content-type", "")):
            return 415, "unsupported_media_type", "the request body must be application/json"
    return None


def _is_json(content_type: str) -> bool:
    """The media type, compared exactly: application/json, or a +json structured suffix."""
    media = content_type.split(";")[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def _has_body(headers: dict[str, str]) -> bool:
    if "transfer-encoding" in headers:
        return True
    try:
        return int(headers.get("content-length", "0") or 0) > 0
    except ValueError:
        return True


def create_app(settings: Settings | None = None) -> Starlette:
    bridge = Bridge(settings if settings is not None else config.load_settings())
    mcp = build_mcp(bridge)
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)
    # Claude Code handles discovery and messaging natively via claude-mod (ListAgents / SendMessage),
    # so /mcp/claude exposes only the extra session tools (list_sessions, launch_session).
    claude_mcp = build_mcp(bridge, include_messaging=False)
    claude_mcp_app = claude_mcp.streamable_http_app(
        streamable_http_path="/mcp/claude", stateless_http=True, json_response=True,
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            # A mounted app's own lifespan never runs, so the MCP session managers are started here.
            async with mcp.session_manager.run(), claude_mcp.session_manager.run():
                reaper = asyncio.create_task(bridge.run_reaper())  # expired leases go back to pending
                try:
                    yield
                finally:
                    reaper.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await reaper
        finally:
            bridge.close()

    routes = [
        Route("/", index),
        Route("/api/health", health),
        Route("/api/stats", stats),
        Route("/api/peers", list_peers),
        Route("/api/peers/register", register_peer, methods=["POST"]),
        Route("/api/peers/{peer}/status", update_peer_status, methods=["POST"]),
        Route("/api/gateways/ensure", ensure_gateway, methods=["POST"]),
        Route("/api/peers/{peer}/wait", wait_for_peer),
        Route("/api/messages", send_message, methods=["POST"]),
        Route("/api/messages", list_messages),
        Route("/api/messages/{message_id}", read_message),
        Route("/api/messages/{message_id}/ack", ack_message, methods=["POST"]),
        Route("/api/messages/{message_id}/nack", nack_message, methods=["POST"]),
        Route("/api/messages/{message_id}/renew", renew_message, methods=["POST"]),
        Route("/api/messages/{message_id}/requeue", requeue_message, methods=["POST"]),
        Route("/api/pauses", list_pauses),
        Route("/api/pauses/resume", resume_pause, methods=["POST"]),
        Route("/api/launches", create_launch, methods=["POST"]),
        Route("/api/launches", list_launches),
        Route("/api/launches/antigravity", create_antigravity_launch, methods=["POST"]),
        Route("/api/launches/dsh", create_dsh_launch, methods=["POST"]),
        Route("/api/dsh/launcher/wait", dsh_launcher_wait),
        Route("/api/dsh/launcher/result", dsh_launcher_result, methods=["POST"]),
        Route("/api/launches/{launch_id}", update_launch, methods=["PATCH"]),
        Route("/api/events", event_stream),
        *claude_mcp_app.routes,
        Mount("/", app=mcp_app),  # last: everything not matched above, /mcp included
    ]
    app = Starlette(routes=routes, lifespan=lifespan, exception_handlers={BridgeError: bridge_error},
                    middleware=[Middleware(LocalOnlyGuard)])
    app.state.bridge = bridge
    app.state.started_at = time.monotonic()
    return app
