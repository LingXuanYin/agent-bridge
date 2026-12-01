"""End-to-end: a real DeepSeek Harness (dsh) process with the agent-bridge-dsh plugin, this repo's
Bridge (a live uvicorn from the shared fixtures) and a fake model server.

Skipped unless a dsh executable is found: set DSH_BIN to its path, or put dsh on PATH.
The dsh home and its workspace live under pytest's tmp_path; nothing outside it is written.

Set DSH_HOLD_SECONDS=N to keep dsh running for N seconds after the assertions pass (the URL is
printed), e.g. for a screenshot of the launched session.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from conftest_http import LiveServer, live, start_server, wait_until  # noqa: F401 (fixtures)
from fake_deepseek import FakeDeepSeek

REPO = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO / "integrations" / "dsh"
OPENER = "agy-itest-lead"
PEER = "dsh-itest-1"
REPLY_BODY = "DSH_REPLY_FROM_SESSION"


def _dsh_binary() -> str | None:
    return os.environ.get("DSH_BIN") or shutil.which("dsh")


@pytest.fixture
def dsh_bin() -> str:
    found = _dsh_binary()
    if not found:
        pytest.skip("no dsh executable: set DSH_BIN or put dsh on PATH")
    return found


@pytest.fixture
def model(tmp_path: Path):
    server = FakeDeepSeek(log_path=tmp_path / "model-requests.jsonl").start()
    yield server
    server.close()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _run(args: list[str], env: dict[str, str], cwd: Path, timeout: int = 600) -> subprocess.CompletedProcess:
    # dsh's console output can carry the Windows code page (GBK), so decode leniently.
    return subprocess.run(args, env=env, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)


def _listening_pids(port: int) -> list[str]:
    """PIDs listening on a loopback port, from netstat (Windows); empty elsewhere."""
    if sys.platform != "win32":
        return []
    out = subprocess.run(["netstat", "-ano"], capture_output=True, encoding="utf-8", errors="replace").stdout
    pids: list[str] = []
    for line in out.splitlines():
        if f"127.0.0.1:{port} " in line and "LISTENING" in line:
            pids.append(line.split()[-1])
    return pids


def _stop(proc: subprocess.Popen, port: int) -> None:
    """Stop dsh and its process tree. dsh.cmd is a wrapper, so the listener is killed by its own PID too."""
    listeners = _listening_pids(port)
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        for pid in listeners:
            subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True)
    else:
        proc.kill()
    try:
        proc.wait(30)
    except subprocess.TimeoutExpired:
        pass
    wait_until(lambda: not _listening_pids(port), timeout=30)


def test_bridge_launches_a_dsh_session_and_the_session_replies_through_the_bridge(
    tmp_path: Path, live: LiveServer, model: FakeDeepSeek, dsh_bin: str
) -> None:
    home = tmp_path / "dsh-home"
    documents = tmp_path / "documents"
    project = tmp_path / "project"
    documents.mkdir()
    project.mkdir()
    log_path = tmp_path / "dsh.log"

    env = dict(os.environ)
    env.update({
        "DSH_HOME": str(home),
        "AGENT_BRIDGE_URL": live.base_url,  # the plugin must talk to this test Bridge, not 7788
        "DEEPSEEK_BASE_URL": model.base_url,
        "DEEPSEEK_API_KEY": "test-key-for-fake-model",
        "NO_PROXY": "*",
    })

    installed = _run([dsh_bin, "plugin", "--profile", "web", "add", str(PLUGIN_DIR)], env, tmp_path)
    assert installed.returncode == 0, installed.stdout + installed.stderr

    # Keep the default workspace inside tmp_path: the Documents folder is the user's.
    patch = home / "profiles" / "web" / "cordis.patch.yml"
    patch.write_text(
        "- id: workspace-controller\n"
        "  name: '@deepseek-ai/dsh-api-workspace-controller'\n"
        "  config:\n"
        f"    documentsDirectory: '{documents.as_posix()}'\n",
        encoding="utf-8",
    )

    port = _free_port()
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [dsh_bin, "web", "--port", str(port), "--no-open"],
            env=env, cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT,
        )
    try:
        url = _wait_for_dsh_url(log_path, proc)
        print(f"DSH_WEB_URL={url}")

        with live.client(timeout=60) as client:
            client.post("/api/peers/register", json={
                "peer": OPENER, "runtime": "antigravity", "handle": "agy-itest-handle",
                "workspace": str(project), "status": "idle",
            }).raise_for_status()

            task = (
                "Please reply to the peer that asked, using the Bridge tool.\n"
                "CALL_TOOL:mcp__agent-bridge__send_message:"
                + '{"to": "' + OPENER + '", "from_peer": "' + PEER + '", "body": "' + REPLY_BODY
                + '", "kind": "reply"}'
            )
            launch = _launch_when_available(client, {
                "opened_by": OPENER, "peer": PEER, "cwd": str(project), "task": task,
            })
            assert launch["status"] == "registered", launch
            assert launch["handle"].startswith("session-"), launch

            assert launch["peer"] == PEER, launch

            # The task was delivered to the session and acked.
            task_id = launch["task_message_id"]
            assert wait_until(lambda: _delivery_state(client, task_id, PEER) == "acked", timeout=120), (
                "task was not delivered and acked")

            # The session called the Bridge's send_message tool, and the opener got the reply.
            def reply_arrived() -> bool:
                messages = client.get("/api/messages", params={"to": OPENER}).json()["messages"]
                return any(m["from"] == PEER and m["kind"] == "reply" and m["body"] == REPLY_BODY for m in messages)

            assert wait_until(reply_arrived, timeout=120), "the opener did not receive the reply"

        # The model saw the Bridge task and offered the Bridge tools.
        bodies = model.messages_requests()
        assert bodies, "dsh never called the model"
        tool_names = {t["name"] for body in bodies for t in body.get("tools", [])}
        assert "mcp__agent-bridge__send_message" in tool_names

        hold = float(os.environ.get("DSH_HOLD_SECONDS", "0") or 0)
        if hold:
            print(f"DSH_HOLD_SECONDS={hold}: keeping dsh running at {url}")
            time.sleep(hold)
    finally:
        _stop(proc, port)


def _wait_for_dsh_url(log_path: Path, proc: subprocess.Popen) -> str:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        for line in text.splitlines():
            if line.startswith("dsh web: http://"):
                return line.split("dsh web: ", 1)[1].strip()
        if proc.poll() is not None:
            pytest.fail(f"dsh web exited early:\n{text}")
        time.sleep(0.5)
    pytest.fail(f"dsh web did not print its URL:\n{log_path.read_text(encoding='utf-8', errors='replace')}")
    raise AssertionError("unreachable")


def _launch_when_available(client: httpx.Client, body: dict) -> dict:
    """POST the launch until a dsh host is polling. 503 dsh_unavailable means no host yet; anything else is final."""
    deadline = time.monotonic() + 240
    while True:
        response = client.post("/api/launches/dsh", json=body)
        if response.status_code != 503:
            assert response.status_code == 201, response.text
            return response.json()
        if time.monotonic() > deadline:
            pytest.fail(f"no dsh host became available: {response.text}")
        time.sleep(1)


def _delivery_state(client: httpx.Client, message_id: str, peer: str) -> str | None:
    message = client.get(f"/api/messages/{message_id}").json()
    for delivery in message.get("deliveries", []):
        if delivery.get("peer") == peer:
            return delivery.get("state")
    return None
