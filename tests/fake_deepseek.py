"""A fake DeepSeek Messages API for the dsh integration test.

dsh's DeepSeek adapter speaks the Anthropic-style Messages API (`POST {base}/v1/messages`, SSE
`message_start` ... `message_stop`). The model's reply is the text FAKE_OK, unless the last user
text contains `CALL_TOOL:<tool name>:<json object>` and the request offers a tool with that name.
Then the reply is one tool_use block with that JSON as input, and the next request (carrying the
tool result) gets FAKE_OK. Every request body is kept for the test to inspect.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

CALL_RE = re.compile(r"CALL_TOOL:([A-Za-z0-9_-]+):(\{.*\})")


def last_user_text(body: dict[str, Any]) -> str:
    for message in reversed(body.get("messages", [])):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        return "\n".join(block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")
    return ""


def tool_call_for(body: dict[str, Any]) -> tuple[str, str] | None:
    """(tool name, JSON input) when this request should answer with a tool call, else None."""
    match = CALL_RE.search(last_user_text(body))
    if match is None:
        return None
    offered = {tool.get("name", "") for tool in body.get("tools", [])}
    if match.group(1) not in offered:
        return None
    last = body.get("messages", [])[-1:]
    if "tool_result" in json.dumps(last):
        return None  # the tool already ran; answer with text
    return match.group(1), match.group(2)


@dataclass
class FakeDeepSeek:
    log_path: Path | None = None
    requests: list[dict[str, Any]] = field(default_factory=list)
    _server: ThreadingHTTPServer | None = None
    _thread: threading.Thread | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def base_url(self) -> str:
        assert self._server is not None, "start() first"
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> FakeDeepSeek:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:  # model listing, if an adapter asks for it
                owner._send_json(self, {"data": [{"id": "deepseek-chat", "type": "model"}]})

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw or b"{}")
                owner._record(self.path, body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for name, payload in owner._stream(body):
                    self.wfile.write(f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode())

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-deepseek", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(10)
        self._server = None

    def messages_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item["body"] for item in self.requests if item["path"].endswith("/v1/messages")]

    def wait_for(self, predicate: Callable[[list[dict[str, Any]]], bool], timeout: float = 30.0) -> bool:
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.messages_requests()):
                return True
            time.sleep(0.05)
        return False

    def _record(self, path: str, body: dict[str, Any]) -> None:
        with self._lock:
            self.requests.append({"path": path, "body": body})
            if self.log_path is not None:
                with self.log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"path": path, "body": body}, ensure_ascii=False) + "\n")

    @staticmethod
    def _send_json(handler: BaseHTTPRequestHandler, value: dict[str, Any]) -> None:
        raw = json.dumps(value).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    @staticmethod
    def _stream(body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        message = {"id": "msg_fake", "type": "message", "role": "assistant", "model": "deepseek-chat",
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 0}}
        events: list[tuple[str, dict[str, Any]]] = [("message_start", {"type": "message_start", "message": message})]
        call = tool_call_for(body)
        if call is not None:
            name, arguments = call
            events += [
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {
                    "type": "tool_use", "id": "toolu_fake1", "name": name, "input": {}}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
                    "type": "input_json_delta", "partial_json": arguments}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ]
            stop = "tool_use"
        else:
            events += [
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "FAKE_OK"}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ]
            stop = "end_turn"
        events += [
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 2}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        return events
