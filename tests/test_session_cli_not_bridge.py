"""agent-bridge-session against a server at --url that is not an Agent Bridge: a plain error and exit 2, never a
traceback. Real local HTTP servers on ephemeral ports."""

from __future__ import annotations

import http.server
import threading

import pytest

from agent_bridge import session_cli


def serve(handler_body: bytes, content_type: str, status: int = 200):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(handler_body)))
            self.end_headers()
            self.wfile.write(handler_body)

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.do_GET()

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def foreign(request):
    body, ctype, status = request.param
    server = serve(body, ctype, status)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("foreign", [
    (b"<!doctype html><title>other</title>", "text/html", 200),
    (b"<!doctype html><title>missing</title>", "text/html", 404),
    (b'{"hello": "world"}', "application/json", 200),
], indirect=True)
def test_list_against_a_foreign_server_is_a_plain_error(foreign, capsys):
    assert session_cli.main(["list", "--url", foreign]) == 2
    err = capsys.readouterr().err
    assert "AGENT_BRIDGE_URL" in err and "Traceback" not in err


@pytest.mark.parametrize("foreign", [(b'{"hello": "world"}', "application/json", 200)], indirect=True)
def test_start_against_json_without_the_bridge_fields_is_a_plain_error(foreign, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(session_cli, "_windows", lambda: True)
    monkeypatch.setattr(session_cli, "windows_terminal_found", lambda: True)
    started = []
    monkeypatch.setattr(session_cli, "start_window", lambda argv, env: started.append(argv))
    code = session_cli.main(["start", "--runtime", "claude", "--cwd", str(tmp_path), "--name", "fresh-peer",
                             "--url", foreign])
    assert code == 2 and started == []
    err = capsys.readouterr().err
    assert "Agent Bridge field 'peers'" in err and "Traceback" not in err
