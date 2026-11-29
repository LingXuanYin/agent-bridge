"""Entrypoint: `python -m agent_bridge` serves the Bridge on 127.0.0.1 in one process."""

import uvicorn

from . import config
from .api import create_app


def main() -> None:
    # Long-poll waiters (up to 600 s) would otherwise hold Ctrl+C until they end; cut them after 3 s.
    # Long-poll clients (the Claude mod's receive loop) treat a dropped request as a failed poll and retry.
    uvicorn.run(create_app(), host=config.HOST, port=config.load_port(), log_level="info",
                timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
