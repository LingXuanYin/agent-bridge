"""Shared HTTP test fixtures: a real uvicorn server in a background thread on a free port.

Settings always point at tmp_path, and the Claude account folder is an empty fixture
folder, so the real Claude session folders are never read. Clients are built with
trust_env=False so the shell's HTTPS_PROXY is never used. Test modules import the
fixtures they need from here.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from agent_bridge.api import create_app
from agent_bridge.service import Bridge, Settings


@dataclass
class LiveServer:
    port: int
    app: Any
    server: uvicorn.Server
    thread: threading.Thread

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def bridge(self) -> Bridge:
        return self.app.state.bridge

    @property
    def open_connections(self) -> int:
        return len(self.server.server_state.connections)

    def client(self, timeout: float = 5.0) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, trust_env=False, timeout=timeout)


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def parked(live: LiveServer, peer: str) -> bool:
    """True once a long-poll waiter for `peer` is registered. A read-only peek used to order
    the test's steps; it never changes service state."""
    return peer in live.bridge._waiters  # noqa: SLF001


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    claude_root = tmp_path / "claude-account"
    (claude_root / "sessions").mkdir(parents=True, exist_ok=True)  # empty on purpose
    values: dict[str, Any] = {
        "db_path": str(tmp_path / "data" / "bridge.db"),
        "wake_dir": str(tmp_path / "data" / "wake"),
        "claude_dirs": [str(claude_root)],
        "advisors_path": str(tmp_path / "advisors.json"),  # never the user's real config
    }
    values.update(overrides)
    return Settings(**values)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def start_server(tmp_path: Path) -> Iterator[Callable[..., LiveServer]]:
    started: list[LiveServer] = []

    def _start(**overrides: Any) -> LiveServer:
        app = create_app(make_settings(tmp_path, **overrides))
        port = _free_port()
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning",
            # A parked long-poll or an open SSE stream must not stall teardown. sse-starlette cannot
            # see a thread-hosted uvicorn's should_exit, so this bound is what ends such streams.
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name="bridge-test-server", daemon=True)
        live = LiveServer(port, app, server, thread)
        started.append(live)
        thread.start()
        if not wait_until(lambda: server.started or not thread.is_alive(), timeout=10):
            raise RuntimeError("test server did not start within 10 s")
        if not server.started:
            raise RuntimeError("test server thread exited during startup")
        return live

    yield _start
    for live in started:
        live.server.should_exit = True
        live.thread.join(10)
        assert not live.thread.is_alive(), "test server did not stop"


@pytest.fixture
def live(start_server: Callable[..., LiveServer]) -> LiveServer:
    return start_server()


def play_dsh_host(live: LiveServer, host: str, session_id: str, ok: bool = True) -> dict | None:
    """Plays the agent-bridge-dsh plugin from a thread, over HTTP only: one long-poll, then (on ok) register the
    peer the launch asked for under `session_id`, then answer. Returns the result route's answer, None if no
    request came."""
    with live.client(timeout=15) as client:
        request = client.get("/api/dsh/launcher/wait", params={"host": host, "timeout": 10}).json()["request"]
        if request is None:
            return None
        if ok:
            client.post("/api/peers/register", json={
                "peer": request["peer"], "runtime": "dsh", "handle": session_id,
                "workspace": request["cwd"], "status": "idle"}).raise_for_status()
        answer = {"host": host, "request_id": request["request_id"], "ok": ok}
        answer.update({"session_id": session_id} if ok else {"error": "dsh refused the session"})
        return client.post("/api/dsh/launcher/result", json=answer).json()
