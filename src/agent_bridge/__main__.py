"""Entrypoint: `python -m agent_bridge` serves the Bridge on 127.0.0.1 in one process."""

import os
import socket
import sys

import uvicorn

from . import __version__, config
from .api import create_app


def port_free(host: str, port: int) -> bool:
    """Whether nothing listens on host:port. Probed before uvicorn starts, so a busy port gets one plain line
    instead of uvicorn's logged bind traceback. SO_REUSEADDR is set only off Windows, where it matches uvicorn's
    own bind (a TIME_WAIT socket is not a listener); on Windows it would let a second server take the port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def main() -> None:
    port = config.load_port()
    if not port_free(config.HOST, port):
        print(f"Port {port} is in use. Another Agent Bridge may be running: open "
              f"http://127.0.0.1:{port}/api/health. Or set AGENT_BRIDGE_PORT.", file=sys.stderr, flush=True)
        sys.exit(1)
    # ASCII only: a non-UTF-8 console (cp932, cp936) would raise UnicodeEncodeError on a dash or a dot
    print(f"Agent Bridge {__version__} - dashboard http://127.0.0.1:{port}/ | MCP http://127.0.0.1:{port}/mcp",
          flush=True)
    # Long-poll waiters (up to 600 s) would otherwise hold Ctrl+C until they end; cut them after 3 s.
    # Long-poll clients (the Claude mod's receive loop) treat a dropped request as a failed poll and retry.
    uvicorn.run(create_app(), host=config.HOST, port=port, log_level="info", timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
