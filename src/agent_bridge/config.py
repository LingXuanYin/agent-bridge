"""Environment-driven settings for the Bridge, read once at startup."""

from __future__ import annotations

import os
from typing import Mapping

from .service import Settings

HOST = "127.0.0.1"  # never configurable


def default_db_path(home: str | None = None) -> str:
    return os.path.join(home or os.path.expanduser("~"), ".agent-bridge", "bridge.db")


def default_claude_dirs(env: Mapping[str, str] = os.environ, home: str | None = None) -> list[str]:
    """Account folders scanned when AGENT_BRIDGE_CLAUDE_DIRS is unset: CLAUDE_CONFIG_DIR, then
    ~/.claude, then every ~/.claude* folder that has a sessions/ subfolder, in name order.
    Duplicates are kept here; claude_sessions.scan reads each sessions folder once, by realpath."""
    home = home or os.path.expanduser("~")
    dirs: list[str] = []
    if env.get("CLAUDE_CONFIG_DIR"):
        dirs.append(env["CLAUDE_CONFIG_DIR"])
    dirs.append(os.path.join(home, ".claude"))
    try:
        names = sorted(os.listdir(home))
    except OSError:
        names = []
    for name in names:
        path = os.path.join(home, name)
        if name.startswith(".claude") and name != ".claude" and os.path.isdir(os.path.join(path, "sessions")):
            dirs.append(path)
    return dirs


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    return int(raw) if raw else default


def load_port(env: Mapping[str, str] = os.environ) -> int:
    return _int(env, "AGENT_BRIDGE_PORT", 7788)


PORT = load_port()


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    db_path = env.get("AGENT_BRIDGE_DB") or default_db_path()
    raw_dirs = env.get("AGENT_BRIDGE_CLAUDE_DIRS")
    if raw_dirs:
        claude_dirs = [part.strip() for part in raw_dirs.split(os.pathsep) if part.strip()]
    else:
        claude_dirs = default_claude_dirs(env)
    return Settings(
        db_path=db_path,
        wake_dir=os.path.join(os.path.dirname(db_path), "wake"),
        claude_dirs=claude_dirs,
        offline_sec=_int(env, "AGENT_BRIDGE_OFFLINE_SEC", 180),
        thread_max_msgs=_int(env, "AGENT_BRIDGE_THREAD_MAX_MSGS", 12),
        thread_window_sec=_int(env, "AGENT_BRIDGE_THREAD_WINDOW_SEC", 120),
        lease_sec=_int(env, "AGENT_BRIDGE_LEASE_SEC", 300),
        max_attempts=_int(env, "AGENT_BRIDGE_MAX_ATTEMPTS", 8),
        gateway_lease_sec=_int(env, "AGENT_BRIDGE_GATEWAY_LEASE_SEC", 90),
        relay_block_sec=_int(env, "AGENT_BRIDGE_RELAY_BLOCK_SEC", 600),
        legacy_dead_sec=_int(env, "AGENT_BRIDGE_LEGACY_DEAD_SEC", 86400),
        reaper_interval_sec=_int(env, "AGENT_BRIDGE_REAPER_SEC", 15),
    )
