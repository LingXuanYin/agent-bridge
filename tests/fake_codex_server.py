"""Stands in for `codex app-server` in the launcher tests. Serves /readyz on the port it is given, records its pid
and its Bridge variables, then serves until it is killed. The extra argument `exit` makes it quit at once."""

import http.server
import json
import os
import sys

port, pid_file, env_file = int(sys.argv[1]), sys.argv[2], sys.argv[3]
if sys.argv[4:] == ["exit"]:
    sys.exit(1)
with open(pid_file, "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
seen = {k: v for k, v in os.environ.items() if k.startswith(("AGENT_BRIDGE", "CODEX_", "CLAUDE", "PYTHONPATH"))}
with open(env_file, "w", encoding="utf-8") as fh:
    json.dump(seen, fh)


class Ready(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        self.send_response(200 if self.path == "/readyz" else 404)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", port), Ready).serve_forever()
