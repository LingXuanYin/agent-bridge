"""Shared fixtures: a fake clock, Bridge instances on tmp dirs, and no real OS probes.

Every Bridge built here points its database, wake folder and Claude account dirs at
tmp_path, so the real Claude session folders under the user's home are never read.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agent_bridge import claude_sessions
from agent_bridge.service import Bridge, Settings


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 29, 8, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_real_process_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fixture pids such as 123 can be real processes on this machine. Tests that need a
    live process say so by monkeypatching the probe themselves."""
    monkeypatch.setattr(claude_sessions, "process_creation_filetime", lambda pid: None)


@pytest.fixture(autouse=True)
def no_session_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """scan() keeps its result for a moment in production; tests write session files and read them back at once."""
    monkeypatch.setattr(claude_sessions, "CACHE_SEC", 0)
    claude_sessions.clear_cache()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_bridge(tmp_path, clock):
    created: list[Bridge] = []

    def _make(**overrides) -> Bridge:
        values = {
            "db_path": str(tmp_path / "data" / "bridge.db"),
            "wake_dir": str(tmp_path / "data" / "wake"),
            "claude_dirs": [str(tmp_path / "no-claude-dir")],
        }
        values.update(overrides)
        bridge = Bridge(Settings(**values), clock=clock)
        created.append(bridge)
        return bridge

    yield _make
    for bridge in created:
        bridge.close()


@pytest.fixture
def bridge(make_bridge) -> Bridge:
    return make_bridge()
