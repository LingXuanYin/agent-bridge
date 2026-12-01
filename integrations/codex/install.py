"""Install the Agent Bridge hooks into a Codex home (stdlib only).

    python install.py [--codex-home DIR] [--python EXE]

Merges the SessionStart, UserPromptSubmit and Stop hooks into <codex home>/hooks.json, keeping every other
entry. An entry whose command names codex_hook.py is replaced in place, so a rerun does not duplicate it.
Copies skills/agent-bridge-sessions/ next to it when that folder exists. Never touches the Bridge itself.
"""

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = HERE / "hooks" / "codex_hook.py"
SKILL_SRC = HERE / "skills" / "agent-bridge-sessions"
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
MARK = "codex_hook.py"


def default_codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _no_space_path(path: str) -> str:
    """On Windows, ask for the 8.3 short path when `path` contains a space so hooks need no shell quoting."""
    if os.name == "nt" and " " in path:
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(512)
            n = ctypes.windll.kernel32.GetShortPathNameW(os.path.normpath(path), buf, 512)
            if n and " " not in buf.value:
                return buf.value.replace("\\", "/")
        except Exception:
            pass
    return path.replace("\\", "/")


def command_for(python: str, event: str) -> str:
    # Codex runs hooks through the platform shell (cmd/PowerShell on Windows), where quoted paths with
    # spaces break easily; prefer Windows 8.3 short paths when available so no quotes are needed.
    parts = [_no_space_path(python), _no_space_path(HOOK.as_posix())]
    if not any(" " in p for p in parts):
        return f"{parts[0]} {parts[1]} {event}"
    line = f'"{parts[0]}" "{parts[1]}" {event}'
    return f'"{line}"' if os.name == "nt" else line


# Windows 8.3 short names turn codex_hook.py into CODEX_~1.PY (the digit grows when a sibling name collides),
# so an entry written with a short path matches by that form too.
# Both forms must be whole file names: after a path separator or quote (or the start), and before a quote, space or the
# end. So my_codex_hook.py and codex_hook.py.bak are not ours.
HOOK_NAME = re.compile(r"""(^|[\\/"'\s])codex_hook\.py(["'\s]|$)""", re.IGNORECASE)
SHORT_HOOK_NAME = re.compile(r"""[\\/]codex_~\d+\.py(["'\s]|$)""", re.IGNORECASE)


def is_ours(handler) -> bool:
    """Whether a hook entry was written by this installer, whatever path it was written with: a space, a
    Windows short path, or a moved clone."""
    if not isinstance(handler, dict):
        return False
    command = str(handler.get("command", ""))
    return HOOK_NAME.search(command) is not None or SHORT_HOOK_NAME.search(command) is not None


def merge_event(groups: list, command: str) -> list:
    """Replace our handler where it stands (first occurrence), drop any duplicates, else append a group."""
    new = {"type": "command", "command": command, "timeout": 5}
    placed = False
    out = []
    for group in groups:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(hooks, list):
            out.append(group)
            continue
        kept = []
        for handler in hooks:
            if is_ours(handler):
                if not placed:
                    kept.append(new)
                    placed = True
            else:
                kept.append(handler)
        if kept or not hooks:
            out.append({**group, "hooks": kept})
    if not placed:
        out.append({"hooks": [new]})
    return out


def load_hooks_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise SystemExit(f"{path} is not valid JSON ({exc}); nothing was written. Fix or move it and rerun.")
    if not isinstance(data, dict):
        raise SystemExit(f"{path} must contain a JSON object; nothing was written.")
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Install the Agent Bridge hooks into a Codex home.")
    parser.add_argument("--codex-home", type=Path, default=None, help="default: $CODEX_HOME or ~/.codex")
    parser.add_argument("--python", default=sys.executable, help="interpreter that runs the hook")
    args = parser.parse_args(argv)
    home = (args.codex_home or default_codex_home()).expanduser()
    python = args.python.replace("\\", "/")

    path = home / "hooks.json"
    data = load_hooks_file(path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit(f'"hooks" in {path} must be an object; nothing was written.')
    for event in EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise SystemExit(f'"hooks.{event}" in {path} must be a list; nothing was written.')
        hooks[event] = merge_event(groups, command_for(python, event))
    home.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Hooks installed in {path}")

    if SKILL_SRC.is_dir():
        dest = home / "skills" / SKILL_SRC.name
        shutil.copytree(SKILL_SRC, dest, dirs_exist_ok=True)
        print(f"Skill copied to {dest}")

    print()
    print("Two manual steps:")
    base = (os.environ.get("AGENT_BRIDGE_URL") or "http://127.0.0.1:7788").strip().rstrip("/")
    print(f"  1. codex mcp add agent-bridge --url {base}/mcp")
    print("  2. open Codex and approve the new hooks once in /hooks")
    print()
    print("Optional. In ~/.codex/config.toml, so ask_advisor can run for minutes and Bridge tools need no approval prompt:")
    print("[mcp_servers.agent-bridge]")
    print("tool_timeout_sec = 600")
    print('default_tools_approval_mode = "approve"')
    print()
    print("To receive Bridge messages while Codex is idle, start it with:")
    print("  agent-bridge-session codex")
    return 0


if __name__ == "__main__":
    sys.exit(main())
