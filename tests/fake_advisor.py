"""Test double for an advisor CLI (tests/test_advisor.py).

A profile's `command` is an argv list: [sys.executable, "<this file>"]. The advisor code then appends the claude
or codex arguments, so this script sees them in sys.argv. The prompt arrives on stdin, the answer leaves on stdout.

Behaviour comes from the env var FAKE_ADVISOR_MODE (set per profile):
  echo (default)  stdout is JSON {"argv", "stdin", "cwd", "env"} describing what it was given
  sleep           appends its pid to FAKE_ADVISOR_PIDFILE, then sleeps (a call that never answers)
  tree            starts a grandchild that sleeps, appends both pids to FAKE_ADVISOR_PIDFILE, then sleeps
  fail            writes ~5 KB to stderr ending in FAIL-TAIL and exits 3
  empty           exits 0 with nothing on stdout
  bad-mcp         answers `mcp list --json` with text that is not JSON
  agy-error       (antigravity: argv has stream-json) a result event with status ERROR and an error text
  agy-noresult    (antigravity) init and step events only, no result event
  agy-garbage     (antigravity) non-JSON lines before the result event
With `mcp list --json` it prints FAKE_ADVISOR_MCP (a JSON list), unless the mode is bad-mcp.
An antigravity argv carries --input-format stream-json: the advisor then reads one NDJSON line on stdin, prints
init and step events, and ends with a result event whose response is the same echo JSON as the other runtimes.

Stdio goes through the binary buffers, so UTF-8 survives whatever the console codepage is.
"""

import json
import os
import subprocess
import sys
import time


def record_pid(*pids: int) -> None:
    with open(os.environ["FAKE_ADVISOR_PIDFILE"], "a", encoding="utf-8") as fh:
        for pid in pids:
            fh.write(f"{pid}\n")


def echo(args: list[str], stdin: str) -> str:
    seen_env = {key: os.environ.get(key)
                for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "FAKE_MARK", "AGENT_BRIDGE_ADVISOR_CHILD")}
    return json.dumps({"argv": args, "stdin": stdin, "cwd": os.getcwd(), "env": seen_env}, ensure_ascii=False)


def emit(event: dict) -> None:
    sys.stdout.buffer.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))


def agy(args: list[str], mode: str, stdin: str) -> int:
    emit({"event": "init", "sessionId": "fake"})
    emit({"event": "step_update", "step": 1})
    if mode == "agy-noresult":
        return 0
    if mode == "agy-error":
        emit({"event": "result", "result": {"status": "ERROR", "response": "", "error": "AGY-FAIL-TEXT"}})
        return 0
    if mode == "agy-garbage":
        sys.stdout.buffer.write(b"this is not json\n[1, 2\n")
    emit({"event": "result", "result": {"status": "SUCCESS", "response": echo(args, stdin), "error": ""}})
    return 0


def main() -> int:
    args = sys.argv[1:]
    mode = os.environ.get("FAKE_ADVISOR_MODE", "echo")
    if args[:2] == ["mcp", "list"]:
        if mode == "bad-mcp":
            sys.stdout.buffer.write(b"not json at all")
        else:
            sys.stdout.buffer.write(os.environ.get("FAKE_ADVISOR_MCP", '[{"name": "agent-bridge"}]').encode("utf-8"))
        return 0
    stdin = sys.stdin.buffer.read().decode("utf-8")
    if "stream-json" in args:
        return agy(args, mode, stdin)
    if mode == "sleep":
        record_pid(os.getpid())
        time.sleep(600)
    if mode == "tree":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        record_pid(os.getpid(), child.pid)
        time.sleep(600)
    if mode == "fail":
        sys.stderr.buffer.write(b"x" * 5000 + b"FAIL-TAIL")
        return 3
    if mode == "empty":
        return 0
    sys.stdout.buffer.write(echo(args, stdin).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
