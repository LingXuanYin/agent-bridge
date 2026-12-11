"""A scriptable fake Bridge over real HTTP, for the delivery-reliability tests of the AGY / Codex hooks and the AGY
relay (spec bridge-delivery-redesign §3: leases, ack, nack, 409 peer_name_taken). It records every call in order, so a
test can say "the ack came before the pull" or "no ack at all". It implements only what those clients call; it is not
the Bridge (the Bridge has its own tests)."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit


class FakeDeliveryBridge:
    def __init__(self) -> None:
        self.calls: list[dict] = []          # {"method", "path", "query", "body"} in arrival order
        self.peers: list[dict] = []          # the /api/peers board
        self.pulls: list[list[dict]] = []    # one list of messages per mark_delivered pull; empty when exhausted
        self.waiting: list[dict] = []        # what a non-claiming "pending, deliverable" peek returns
        self.ack_status = 200                # or a callable(message_id) -> status
        self.register_handler = None         # callable(body) -> (status, json) ; default 200 echoing the peer
        self.wait_answers: list[dict] = []   # answers of GET /api/peers/<p>/wait, one per call
        self.nack_status = 200
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, status, data):
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self):
                parts = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                with outer._lock:
                    outer.calls.append({"method": self.command, "path": parts.path, "query": query, "body": body})
                status, data = outer._route(self.command, parts.path, query, body)
                self._answer(status, data)

            do_GET = do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # ------------------------------------------------------------------ routing
    def _route(self, method, path, query, body):
        if method == "GET" and path == "/api/peers":
            return 200, {"peers": self.peers}
        if method == "POST" and path == "/api/peers/register":
            if self.register_handler is not None:
                return self.register_handler(body)
            return 200, {**body, "peer": body["peer"]}
        if method == "GET" and path == "/api/messages":
            if query.get("mark_delivered") == "true":
                with self._lock:
                    return 200, {"messages": self.pulls.pop(0) if self.pulls else []}
            return 200, {"messages": self.waiting}
        if method == "POST" and path.endswith("/ack"):
            msg_id = unquote(path.split("/")[-2])
            status = self.ack_status(msg_id) if callable(self.ack_status) else self.ack_status
            return status, {"ok": True} if status == 200 else {"error": "boom"}
        if method == "POST" and path.endswith("/nack"):
            return self.nack_status, {"ok": True}
        if method == "GET" and path.startswith("/api/peers/") and path.endswith("/wait"):
            with self._lock:
                answer = self.wait_answers.pop(0) if self.wait_answers else {"status": "timeout", "messages": []}
            if not answer["messages"]:
                time.sleep(0.05)  # an idle long-poll must not spin the client
            return 200, answer
        return 404, {"error": "not_found"}

    # ------------------------------------------------------------------ views for assertions
    def seq(self) -> list[str]:
        """The calls as short labels: 'GET peers', 'POST register', 'PULL', 'PEEK', 'ACK <id>', 'NACK <id>'."""
        out = []
        for c in self.calls:
            p = c["path"]
            if p == "/api/peers":
                out.append("GET peers")
            elif p == "/api/peers/register":
                out.append("POST register")
            elif p == "/api/messages":
                out.append("PULL" if c["query"].get("mark_delivered") == "true" else "PEEK")
            elif p.endswith("/ack"):
                out.append("ACK " + unquote(p.split("/")[-2]))
            elif p.endswith("/nack"):
                out.append("NACK " + unquote(p.split("/")[-2]))
            else:
                out.append(f"{c['method']} {p}")
        return out

    def where(self, label_prefix: str) -> list[dict]:
        labels = self.seq()
        return [c for c, label in zip(self.calls, labels) if label.startswith(label_prefix)]


def msg(msg_id: str, body: str = "hello", sender: str = "human", attempts: int | None = None) -> dict:
    """`attempts`: the claim number the Bridge puts on a message it hands out (left out when None)."""
    return {"id": msg_id, "from": sender, "to": "x", "body": body, "summary": "", "refs": [],
            **({"attempts": attempts} if attempts is not None else {})}
