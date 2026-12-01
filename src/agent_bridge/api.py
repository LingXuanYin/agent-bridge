"""REST (`/api/*`), SSE (`/api/events`) and dashboard (`/`) surfaces over the Bridge (spec §5.1).

Every handler is `async def` on purpose: the Bridge runs on one event loop (one SQLite
connection, asyncio waiters, subscription queues), so no handler may be pushed to
Starlette's thread pool. Payloads pass through verbatim from the service. The only
rename is the edge key "from" (request body and query), which maps to `from_peer`.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route

from . import config
from .mcp_server import build_mcp
from .service import Bridge, BridgeError, Settings

VERSION = "0.1.0"
INDEX_PATH = Path(__file__).resolve().parent / "web" / "index.html"
PLACEHOLDER_PAGE = (
    '<!doctype html><meta charset="utf-8"><title>Agent Bridge</title>'
    "<p>Agent Bridge — dashboard pending</p>"
)
SSE_PING_SECONDS = 15
# Optional fields of POST /api/messages. Only keys the caller actually sent are forwarded,
# because an explicit None would replace the service default (kind "request", priority "normal").
MESSAGE_OPTIONAL_FIELDS = ("kind", "thread", "reply_to", "priority", "summary", "refs", "client_msg_id",
                           "observe_only")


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


def _float_param(params: Mapping[str, str], name: str, default: float) -> float:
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


def _csv_param(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()] or None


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
    )
    return JSONResponse(view)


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
        thread=params.get("thread"),
        state=params.get("state"),
        kind=params.get("kind"),
        limit=_int_param(params, "limit", 50),
        mark_delivered=_bool_param(params, "mark_delivered"),
    )
    return JSONResponse(result)


async def read_message(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).get_message(request.path_params["message_id"]))


async def ack_message(request: Request) -> JSONResponse:
    payload = await _json_object(request)
    view = _bridge(request).ack_message(request.path_params["message_id"], payload.get("peer"))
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
        kinds=_csv_param(params.get("kinds")),
        peek=params.get("peek") in ("1", "true"),
        relay="only" if params.get("relay") == "only" else params.get("relay") in ("1", "true"),
        # D2: a waiter whose client has gone must not mark messages delivered.
        is_disconnected=request.is_disconnected,
    )
    return JSONResponse(result)


async def list_threads(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).list_threads())


async def resume_thread(request: Request) -> JSONResponse:
    return JSONResponse(_bridge(request).resume_thread(request.path_params["thread"]))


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
    if INDEX_PATH.is_file():
        return HTMLResponse(INDEX_PATH.read_text(encoding="utf-8"))
    return HTMLResponse(PLACEHOLDER_PAGE)


async def bridge_error(request: Request, exc: BridgeError) -> JSONResponse:
    return JSONResponse({"error": exc.code, "detail": exc.detail}, status_code=exc.status)


def create_app(settings: Settings | None = None) -> Starlette:
    bridge = Bridge(settings if settings is not None else config.load_settings())
    mcp = build_mcp(bridge)
    mcp_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            # A mounted app's own lifespan never runs, so the MCP session manager is started here.
            async with mcp.session_manager.run():
                yield
        finally:
            bridge.close()

    routes = [
        Route("/", index),
        Route("/api/health", health),
        Route("/api/stats", stats),
        Route("/api/peers", list_peers),
        Route("/api/peers/register", register_peer, methods=["POST"]),
        Route("/api/peers/{peer}/status", update_peer_status, methods=["POST"]),
        Route("/api/peers/{peer}/wait", wait_for_peer),
        Route("/api/messages", send_message, methods=["POST"]),
        Route("/api/messages", list_messages),
        Route("/api/messages/{message_id}", read_message),
        Route("/api/messages/{message_id}/ack", ack_message, methods=["POST"]),
        Route("/api/threads", list_threads),
        Route("/api/threads/{thread}/resume", resume_thread, methods=["POST"]),
        Route("/api/launches", create_launch, methods=["POST"]),
        Route("/api/launches", list_launches),
        Route("/api/launches/antigravity", create_antigravity_launch, methods=["POST"]),
        Route("/api/launches/dsh", create_dsh_launch, methods=["POST"]),
        Route("/api/dsh/launcher/wait", dsh_launcher_wait),
        Route("/api/dsh/launcher/result", dsh_launcher_result, methods=["POST"]),
        Route("/api/launches/{launch_id}", update_launch, methods=["PATCH"]),
        Route("/api/events", event_stream),
        Mount("/", app=mcp_app),  # last: everything not matched above, /mcp included
    ]
    app = Starlette(routes=routes, lifespan=lifespan, exception_handlers={BridgeError: bridge_error})
    app.state.bridge = bridge
    app.state.started_at = time.monotonic()
    return app
