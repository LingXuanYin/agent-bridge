"""Wait for the next Bridge message to <peer> by polling <wake-dir>/<peer>.json (stdlib only).
Exit 0 when the wake seq rises above its value at start; exit 1 on timeout.

Run as `agent-bridge-wake <peer>` or `python -m agent_bridge.wake_wait <peer>`.
"""
import argparse, json, os, sys, time


def default_wake_dir() -> str:
    """The folder the Bridge writes wake files to: <dir of AGENT_BRIDGE_DB>/wake (same rule as config.load_settings)."""
    from agent_bridge.config import default_db_path
    return os.path.join(os.path.dirname(os.environ.get("AGENT_BRIDGE_DB") or default_db_path()), "wake")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("peer")
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("--wake-dir", default=default_wake_dir())
    args = parser.parse_args()
    if any(ch in args.peer for ch in '\\/:*?"<>|') or args.peer in ("", ".", ".."):
        parser.error(f"not a usable peer name: {args.peer!r}")
    path, end, base = os.path.join(args.wake_dir, args.peer + ".json"), time.monotonic() + args.timeout, None
    while True:
        try:  # a missing file is seq 0; an unreadable one (mid-replace) is retried on the next poll
            with open(path, encoding="utf-8-sig") as fh:
                data = json.load(fh)
            seq, last = int(data["seq"]), str(data.get("last_message_id", ""))
        except FileNotFoundError:
            seq, last = 0, ""
        except (OSError, ValueError, KeyError, TypeError):
            seq = None
        if seq is not None and base is None:
            base = seq
        elif seq is not None and seq > base:
            line, code = f"agent-bridge: new message for {args.peer} (seq {seq}, last {last})", 0
            break
        left = end - time.monotonic()
        if left <= 0:
            line, code = f"agent-bridge: no new message within {args.timeout:g}s", 1
            break
        time.sleep(min(0.5, left))
    sys.stdout.buffer.write((line + "\n").encode("utf-8"))  # "\n", not CRLF
    return code


if __name__ == "__main__":
    sys.exit(main())
