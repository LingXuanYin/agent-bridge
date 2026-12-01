"""agent-bridge-wake (wake_wait.main): HTTP that fails is retried after a backoff while the wake file is watched, and a
server that answers but is not a Bridge ends the wait with one plain line (no traceback). Real local HTTP servers
on ephemeral ports; the Bridge itself is replaced by a function where the test is about the retry logic."""

from __future__ import annotations

import http.server
import socket
import sys
import threading
from pathlib import Path

import pytest

from agent_bridge import wake_wait

PEER = "agy-helper"


def run_main(monkeypatch, tmp_path: Path, *extra: str) -> int:
    wake = tmp_path / "wake"
    wake.mkdir(exist_ok=True)
    monkeypatch.setattr(sys, "argv", ["agent-bridge-wake", PEER, "--handle", "conv-1", "--timeout", "30",
                                      "--wake-dir", str(wake), *extra])
    return wake_wait.main()


def scripted(monkeypatch, answers: list):
    calls: list[str] = []

    def fake(url, peer, handle, timeout):
        calls.append("http")
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(wake_wait, "poll_http", fake)
    monkeypatch.setattr(wake_wait, "HTTP_RETRY_MIN_SEC", 0.01)
    monkeypatch.setattr(wake_wait, "HTTP_RETRY_MAX_SEC", 0.05)
    return calls


def test_http_is_retried_after_a_failure_and_the_wait_ends_on_a_later_message(monkeypatch, tmp_path, capsys):
    calls = scripted(monkeypatch, [None, None, "pending"])
    assert run_main(monkeypatch, tmp_path, "--url", "http://127.0.0.1:9") == 0
    assert len(calls) == 3  # two failed HTTP tries, each followed by a backoff, then the answer
    assert f"new message for {PEER}" in capsys.readouterr().out


def test_a_successful_http_poll_keeps_http_in_use(monkeypatch, tmp_path, capsys):
    calls = scripted(monkeypatch, ["timeout", "timeout", "pending"])
    assert run_main(monkeypatch, tmp_path) == 0
    assert len(calls) == 3
    assert f"new message for {PEER}" in capsys.readouterr().out


class _Html(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        body = b"<!doctype html><title>not the Bridge</title>"
        self.send_response(getattr(type(self), "status_override", None) or 404)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


def test_a_server_that_is_not_a_bridge_ends_the_wait_with_a_plain_line(monkeypatch, tmp_path, capsys):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Html)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        assert run_main(monkeypatch, tmp_path, "--url", url) == 2
    finally:
        server.shutdown()
        server.server_close()
    out = capsys.readouterr().out
    assert "is not an Agent Bridge" in out and "AGENT_BRIDGE_URL" in out
    assert "Traceback" not in out


def test_poll_http_refuses_json_without_the_bridge_fields():
    class Json(_Html):
        def do_GET(self) -> None:  # noqa: N802
            body = b'{"hello": "world"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Json)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(wake_wait.NotABridge):
            wake_wait.poll_http(f"http://127.0.0.1:{server.server_address[1]}", PEER, "conv-1", 1)
    finally:
        server.shutdown()
        server.server_close()


def test_poll_http_of_a_closed_port_is_unusable_not_an_error():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    assert wake_wait.poll_http(f"http://127.0.0.1:{closed}", PEER, "conv-1", 1) is None


def test_a_5xx_with_a_non_json_body_is_retried_not_refused(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Html)
    _Html.status_override = 503
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert wake_wait.poll_http(f"http://127.0.0.1:{server.server_address[1]}", PEER, "conv-1", 1) is None
    finally:
        _Html.status_override = None
        server.shutdown()
        server.server_close()
