"""`python -m agent_bridge`: a busy port gets one plain line and exit 1 (no traceback); a free port gets the startup line
with the version and the dashboard and MCP URLs before uvicorn's own logs. Real subprocesses on an ephemeral port,
with the database and the Claude folder under tmp, so nothing reaches 7788 or the real Bridge."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agent_bridge import __version__

SRC = str(Path(__file__).resolve().parents[1] / "src")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def bridge_env(tmp_path: Path, port: int) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BRIDGE")}
    env.update({
        "AGENT_BRIDGE_PORT": str(port),
        "AGENT_BRIDGE_DB": str(tmp_path / "bridge.db"),
        "AGENT_BRIDGE_CLAUDE_DIRS": str(tmp_path / "claude"),
        "PYTHONPATH": SRC,
        "PYTHONUTF8": "1",  # the startup line is ASCII; UTF-8 here keeps the test about the Bridge, not the console
    })
    (tmp_path / "claude").mkdir(exist_ok=True)
    return env


def test_a_busy_port_prints_one_plain_line_and_exits_1(tmp_path):
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    port = busy.getsockname()[1]
    try:
        done = subprocess.run([sys.executable, "-m", "agent_bridge"], env=bridge_env(tmp_path, port),
                              capture_output=True, timeout=60)
    finally:
        busy.close()
    err = done.stderr.decode("utf-8", "replace")
    assert done.returncode != 0
    assert f"Port {port} is in use. Another Agent Bridge may be running: open " in err
    assert f"http://127.0.0.1:{port}/api/health. Or set AGENT_BRIDGE_PORT." in err
    assert "Traceback" not in err


def test_a_free_port_prints_the_startup_line_before_uvicorn_logs(tmp_path):
    port = free_port()
    proc = subprocess.Popen([sys.executable, "-m", "agent_bridge"], env=bridge_env(tmp_path, port),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        first: list[bytes] = []
        reader = threading.Thread(target=lambda: first.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(timeout=60)
        line = first[0].decode("utf-8", "replace").strip() if first else ""
        assert line == (f"Agent Bridge {__version__} - dashboard http://127.0.0.1:{port}/ | "
                        f"MCP http://127.0.0.1:{port}/mcp"), line
    finally:
        proc.terminate()
        proc.wait(timeout=30)
