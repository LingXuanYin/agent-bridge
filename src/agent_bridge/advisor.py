"""ask_advisor: one explicit, read-only advisor answer per call (ADR 0002, amended 2026-12-01).

The Bridge starts a one-shot `claude -p`, `codex exec` or `agy` (antigravity) in the caller's cwd, sends the prompt
on stdin, takes the answer (stdout; for agy the last result event) and discards the process. The advisor is never
registered as a peer, gets no Bridge tools and keeps no session. Config: advisors.json (see docs/advisors.example.json and the README).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import locale
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import anyio

from .service import BODY_MAX_BYTES, Bridge, BridgeError, _invalid, _peer_name, _text

_log = logging.getLogger(__name__)

RUNTIMES = ("claude", "codex", "antigravity")
BINARIES = {"claude": "claude", "codex": "codex", "antigravity": "agy"}  # runtime -> CLI looked up on PATH
# agy's read-only isolation (verified on agy 1.5.20): plan mode, reads allowed, writes and commands denied.
AGY_SETTINGS = ('{"toolPermission":"request-review","permissions":{"allow":["read_url(*)"],'
                '"deny":["write_file(*)","command(*)","mcp(*)","execute_url(*)"]}}')
MAX_CONCURRENT = 2  # advisors running at once; a call beyond this is refused with advisor_busy
DEFAULT_TIMEOUT_SEC = 240
MAX_TIMEOUT_SEC = 1800
ABANDON_POLL_SEC = 1.0  # how often a running call checks that its caller is still connected
STDERR_TAIL_BYTES = 2048
T = TypeVar("T")
PROFILE_NAME = re.compile(r"[A-Za-z0-9_-]+")  # also a peer-name fragment: the trace peer is advisor-<profile>
EFFORT_VALUE = re.compile(r"[A-Za-z0-9_-]+")
BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")  # an MCP server name usable unquoted in a -c dotted key
# Prompt text in English or Chinese (see lang()); the advisor's answer language follows it.
TEXT = {
    "en": {
        "preamble": "You are a read-only advisor. Answer the question only. Do not modify any file and do not run "
                    "any command with side effects.\n",
        "context": "Context:\n{context}\n",
        "question": "Question:\n{question}\n",
    },
    "zh": {
        "preamble": "你是一个只读顾问。只回答下面的问题，不修改任何文件，不执行有副作用的命令。\n",
        "context": "补充材料:\n{context}\n",
        "question": "问题:\n{question}\n",
    },
}
# Advisors running now. Only the event loop touches it, and the check-and-increment has no await between them.
_running = 0


def default_advisors_path(home: str | None = None) -> str:
    return os.path.join(home or os.path.expanduser("~"), ".agent-bridge", "advisors.json")


def _not_configured(path: str, problem: str) -> BridgeError:
    return BridgeError("advisor_not_configured", 400, f"{problem} (config file: {path})")


def load_config(path: str) -> dict[str, Any]:
    """Read advisors.json at each call. A missing or unreadable file is advisor_not_configured."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise _not_configured(path, "advisors config not found; create it from https://github.com/LingXuanYin/agent-bridge/blob/main/docs/advisors.example.json") from None
    except (OSError, ValueError) as exc:
        raise _not_configured(path, f"advisors config is not readable JSON ({exc})") from None
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
        raise _not_configured(path, "advisors config must be an object with a \"profiles\" object")
    return data


@dataclass(frozen=True)
class Profile:
    name: str
    runtime: str                       # claude | codex | antigravity
    model: str | None = None           # None: the CLI's default model
    effort: str | None = None
    command: tuple[str, ...] | None = None  # argv prefix; None: the runtime's CLI found on PATH
    env: dict[str, str] = field(default_factory=dict)
    timeout_sec: int = DEFAULT_TIMEOUT_SEC

    @classmethod
    def parse(cls, name: str, raw: Any, path: str = "(inline profile)") -> Profile:
        """Validate one profile object. `path` names the config file in the error."""
        if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
            raise _not_configured(path, f"profile name {name!r} must use only letters, digits, '-' and '_'")

        def bad(problem: str) -> BridgeError:
            return _not_configured(path, f"profile {name!r}: {problem}")

        if not isinstance(raw, dict):
            raise bad("must be an object")
        runtime = raw.get("runtime")
        if runtime not in RUNTIMES:
            raise bad("runtime must be one of: claude, codex, antigravity")
        model = raw.get("model")
        if model is not None and (not isinstance(model, str) or not model or model.startswith("-")):
            raise bad("model must be a non-empty string that does not start with '-'")
        effort = raw.get("effort")
        if effort is not None and (not isinstance(effort, str) or not EFFORT_VALUE.fullmatch(effort)):
            raise bad("effort must be a short word such as low, medium, high")
        command = raw.get("command")
        if command is not None:
            items = [command] if isinstance(command, str) else command
            if (not isinstance(items, list) or not items
                    or not all(isinstance(part, str) and part for part in items)):
                raise bad("command must be a non-empty string, or a non-empty list of strings (argv)")
            command = tuple(items)
        env = raw.get("env") or {}
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            raise bad("env must be an object of string values")
        timeout = raw.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT_SEC:
            raise bad(f"timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")
        return cls(name=name, runtime=runtime, model=model, effort=effort, command=command,
                   env=dict(env), timeout_sec=timeout)


def select_profile(config: dict[str, Any], path: str, profile: str | None,
                   peer_runtime: str | None) -> Profile:
    """Explicit profile; else by_runtime[runtime of the caller's peer]; else default."""
    profiles = config["profiles"]
    name = profile
    if name is None and peer_runtime is not None:
        by_runtime = config.get("by_runtime") or {}
        if not isinstance(by_runtime, dict):
            raise _not_configured(path, "by_runtime must be an object")
        name = by_runtime.get(peer_runtime)
    if name is None:
        name = config.get("default")
    if not isinstance(name, str) or not name:
        raise _not_configured(path, "no advisor profile: pass profile, or set default or by_runtime")
    if name not in profiles:
        raise _not_configured(path, f"unknown advisor profile {name!r}")
    return Profile.parse(name, profiles[name], path)


def resolve_command(profile: Profile, path: str = "(inline profile)") -> list[str]:
    if profile.command is not None:
        return list(profile.command)
    binary = BINARIES[profile.runtime]
    found = shutil.which(binary)
    if found is None:
        raise _not_configured(path, f"{binary!r} is not on PATH; set \"command\" in profile {profile.name!r}")
    return [found]


def build_argv(profile: Profile, base: list[str], cwd: str, mcp_names: list[str] | None = None) -> list[str]:
    """The exact advisor command line. `base` is the resolved command; the prompt is not in argv."""
    if profile.runtime == "claude":
        argv = [*base, "-p", "--safe-mode", "--tools", "Read,Grep,Glob,WebSearch,WebFetch", "--permission-mode", "plan",
                "--strict-mcp-config", "--no-session-persistence", "--output-format", "text"]
        if profile.model:
            argv += ["--model", profile.model]
        if profile.effort:
            argv += ["--effort", profile.effort]
        return argv
    if profile.runtime == "antigravity":
        argv = [*base, "--mode", "plan", "--settings", AGY_SETTINGS, "--input-format", "stream-json",
                "--output-format", "stream-json"]  # the prompt is one NDJSON line on stdin, see encode_stdin
        if profile.model:
            argv += ["--model", profile.model]
        if profile.effort:
            argv += ["--effort", profile.effort]
        return argv
    argv = [*base, "exec", "-s", "read-only", "--skip-git-repo-check", "--ephemeral",
            "--disable", "hooks", "--disable", "plugins", "--disable", "apps", "-C", cwd]
    if sys.platform == "win32":
        # Without a Windows sandbox, read-only rejects every command, reads included; the unelevated
        # restricted-token sandbox lets reads run and still denies writes (verified 2026-12-01).
        argv += ["-c", 'windows.sandbox="unelevated"']
    for name in mcp_names or []:
        argv += ["-c", f"mcp_servers.{name}.enabled=false"]  # `mcp_servers={}` would only merge; this removes
    if profile.model:
        argv += ["-m", profile.model]
    if profile.effort:
        argv += ["-c", f'model_reasoning_effort="{profile.effort}"']
    return argv + ["-"]  # prompt on stdin


def child_env(profile: Profile) -> dict[str, str]:
    """The Bridge's environment, minus the Claude Code markers a Claude session leaks into it, plus the profile's env."""
    env = dict(os.environ)
    for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(key, None)
    env.update(profile.env)
    env["AGENT_BRIDGE_ADVISOR_CHILD"] = "1"  # agy runs the agent-bridge plugin hook; the hook stays out of advisor runs
    return env


def lang() -> str:
    """"zh" or "en": AGENT_BRIDGE_LANG when set (starts with zh or en, regional forms like zh-CN accepted; any other value falls through), else the OS
    locale (zh when it starts with zh, on Windows also LANG_CHINESE as the UI language). Never raises."""
    value = os.environ.get("AGENT_BRIDGE_LANG", "").strip().lower()
    if value.startswith("zh"):
        return "zh"
    if value.startswith("en"):
        return "en"
    try:
        name = locale.getlocale()[0] or ""
    except Exception:
        name = ""
    if name.lower().startswith("zh"):
        return "zh"
    ui = _windows_ui_language()
    return "zh" if ui is not None and (ui & 0x3FF) == 0x04 else "en"  # 0x04 = primary language id of Chinese


def _windows_ui_language():
    """The Windows UI language id (LANGID), or None off Windows or when it cannot be read."""
    if os.name != "nt":
        return None
    try:
        import ctypes  # only on this fallback path
        return ctypes.windll.kernel32.GetUserDefaultUILanguage()
    except Exception:
        return None


def build_prompt(question: str, context: str | None) -> str:
    tx = TEXT[lang()]
    parts = [tx["preamble"]]
    if context:
        parts.append(tx["context"].format(context=context))
    parts.append(tx["question"].format(question=question))
    return "\n".join(parts)


def _spawn(argv: list[str], cwd: str, env: dict[str, str]) -> subprocess.Popen:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True  # its own process group, so the whole tree can be killed
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, env=env, **kwargs)


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill the advisor and everything it started. Synchronous on purpose: it runs from a cancelled task,
    where no await may run."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           timeout=20, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        proc.wait(timeout=5)


async def _execute(argv: list[str], cwd: str, env: dict[str, str], prompt: bytes,
                   timeout: float) -> tuple[int, bytes, bytes]:
    """Run one advisor process. Raises subprocess.TimeoutExpired after killing it. A cancelled call kills it too,
    from a thread, so the cancellation itself never waits on taskkill."""
    try:
        proc = _spawn(argv, cwd, env)
    except OSError as exc:
        raise BridgeError("advisor_failed", 502, f"could not start {argv[0]!r}: {exc.strerror or exc}") from None
    finished = False
    try:
        out, err = await asyncio.to_thread(proc.communicate, prompt, timeout)
        finished = True
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        finished = True
        await asyncio.to_thread(kill_tree, proc)
        raise
    finally:
        if not finished:  # cancelled: the caller gave up while the advisor ran
            threading.Thread(target=kill_tree, args=(proc,), daemon=True, name="advisor-kill").start()


def encode_stdin(runtime: str, prompt: str) -> bytes:
    """What the advisor reads on stdin: the plain prompt, or for agy one NDJSON user event (agy -p - reads nothing)."""
    if runtime == "antigravity":
        return (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8")
    return prompt.encode("utf-8")


def read_answer(profile: Profile, out: bytes, err: bytes) -> str:
    """The answer text. claude and codex print it on stdout. agy prints NDJSON events; the answer is the response of
    the last result event, and a status other than SUCCESS is a failure."""
    text = out.decode("utf-8", errors="replace")
    if profile.runtime == "antigravity":
        result = None
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue  # agy may print non-JSON lines; only the result event matters
            if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
                result = event["result"]
        if result is None:
            raise BridgeError("advisor_failed", 502, f"advisor {profile.name!r} printed no result event: {_tail(err)}")
        if result.get("status") != "SUCCESS":
            detail = str(result.get("error") or "").strip() or _tail(err)
            raise BridgeError("advisor_failed", 502,
                              f"advisor {profile.name!r} ended with status {result.get('status')}: {detail}")
        text = str(result.get("response") or "")
    answer = text.strip()
    if not answer:
        raise BridgeError("advisor_failed", 502, f"advisor {profile.name!r} exited 0 but printed no answer")
    return answer


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _tail(err: bytes) -> str:
    text = err[-STDERR_TAIL_BYTES:].decode("utf-8", errors="replace").strip()
    return text or "(no stderr)"


async def _codex_mcp_names(base: list[str], cwd: str, env: dict[str, str], deadline: float) -> list[str]:
    """Names of the MCP servers this codex home configures. It runs inside the call's timeout_sec budget (the
    deadline is shared). A failure refuses the run: an advisor must not start with MCP servers mounted."""
    rc, out, err = await _execute([*base, "mcp", "list", "--json"], cwd, env, b"", _remaining(deadline))
    if rc != 0:
        raise BridgeError("advisor_failed", 502, f"codex mcp list --json exited with code {rc}: {_tail(err)}")
    try:
        servers = json.loads(out.decode("utf-8", errors="replace"))
        names = [server["name"] for server in servers]
    except (ValueError, TypeError, KeyError):
        raise BridgeError("advisor_failed", 502, "codex mcp list --json printed no server list; advisor not started") from None
    for name in names:
        if not isinstance(name, str) or not BARE_KEY.fullmatch(name):
            raise BridgeError("advisor_failed", 502,
                              f"codex MCP server name {name!r} cannot be disabled by -c; advisor not started")
    return names


def _peer_runtime(bridge: Bridge, peer: str) -> str | None:
    """The runtime stored on the caller's peer row; None for an unknown peer, which falls through to default.
    The row is read directly: list_peers would also scan the Claude session folders."""
    row = bridge._db.get_peer(peer)  # noqa: SLF001 - same package; the Bridge has no public single-peer read
    return row["runtime"] if row is not None else None


async def _until_abandoned(work: Callable[[], Awaitable[T]],
                           abandoned: Callable[[], Awaitable[bool]] | None) -> T | None:
    """Run `work` until it finishes, or until `abandoned()` reports the caller gone (then None). A watcher polls
    every ABANDON_POLL_SEC; cancelling `work` runs its finally, which kills the advisor tree."""
    if abandoned is None:
        return await work()

    stop = anyio.CancelScope()
    result: T | None = None

    async def watch() -> None:
        while True:
            try:
                gone = await abandoned()
            except Exception:  # noqa: BLE001 - a failed probe must not end the call; keep waiting for the answer
                _log.exception("could not check whether the caller is still connected")
                gone = False
            if gone:
                stop.cancel()
                return
            await anyio.sleep(ABANDON_POLL_SEC)

    async with anyio.create_task_group() as tg:
        tg.start_soon(watch)
        with stop:
            result = await work()
        tg.cancel_scope.cancel()
    return result


def _cut(text: str) -> str:
    """Fit a trace body into BODY_MAX_BYTES, marking the cut."""
    raw = text.encode("utf-8")
    if len(raw) <= BODY_MAX_BYTES:
        return text
    marker = "\n...[truncated]"
    keep = BODY_MAX_BYTES - len(marker.encode("utf-8"))
    return raw[:keep].decode("utf-8", errors="ignore") + marker


def record_trace(bridge: Bridge, from_peer: str, profile_name: str, question: str, answer: str) -> None:
    """Two observe-only Messages: the question, then the answer replying to it. A failure is logged, never raised."""
    box = f"advisor-{profile_name}"
    try:
        asked, _ = bridge.send_message(from_peer, box, _cut(question), observe_only=True)
        bridge.send_message(box, from_peer, _cut(answer), reply_to=asked["id"], observe_only=True)
    except Exception:  # noqa: BLE001 - the answer must still reach the caller
        _log.exception("could not record the advisor trace for %s", profile_name)


async def _run_advisor(chosen: Profile, base: list[str], folder: str, env: dict[str, str],
                       question: str, context: str | None, deadline: float) -> tuple[int, bytes, bytes]:
    """The codex MCP listing (codex only) and the advisor run, both inside the one timeout_sec deadline."""
    mcp_names = await _codex_mcp_names(base, folder, env, deadline) if chosen.runtime == "codex" else []
    argv = build_argv(chosen, base, folder, mcp_names)
    prompt = encode_stdin(chosen.runtime, build_prompt(question, context))
    return await _execute(argv, folder, env, prompt, _remaining(deadline))


async def ask(bridge: Bridge, question: Any, from_peer: Any, cwd: Any, profile: Any = None,
              context: Any = None, *, abandoned: Callable[[], Awaitable[bool]] | None = None) -> dict[str, Any]:
    """Run one advisor and return {"answer", "profile", "runtime", "model", "seconds"}.
    `abandoned` (async, returns True once the caller has disconnected) stops the advisor early; the MCP tool
    passes the HTTP request's is_disconnected. Without it only timeout_sec ends a call."""
    started = time.monotonic()
    _peer_name(from_peer, "from_peer")
    question = _text(question, "question")
    if context is not None and not isinstance(context, str):
        raise _invalid("context must be a string")
    folder = _text(cwd, "cwd")
    if not os.path.isabs(folder):
        raise _invalid(f"cwd {folder!r} must be an absolute path")  # a relative one would resolve against the Bridge
    if not os.path.isdir(folder):
        raise _invalid(f"cwd {folder!r} is not an existing directory")
    if profile is not None and (not isinstance(profile, str) or not PROFILE_NAME.fullmatch(profile)):
        raise _invalid("profile must use only letters, digits, '-' and '_'")

    path = bridge.settings.advisors_path or default_advisors_path()
    config = load_config(path)
    chosen = select_profile(config, path, profile, _peer_runtime(bridge, from_peer))
    base = resolve_command(chosen, path)
    env = child_env(chosen)

    global _running
    if _running >= MAX_CONCURRENT:
        raise BridgeError("advisor_busy", 503, f"{MAX_CONCURRENT} advisors are already running; try again shortly")
    _running += 1
    deadline = time.monotonic() + chosen.timeout_sec
    try:
        outcome = await _until_abandoned(
            lambda: _run_advisor(chosen, base, folder, env, question, context, deadline), abandoned)
    except subprocess.TimeoutExpired:
        raise BridgeError("advisor_timeout", 504,
                          f"advisor {chosen.name!r} did not answer within {chosen.timeout_sec} s") from None
    finally:
        _running -= 1
    if outcome is None:
        raise BridgeError("advisor_cancelled", 499, f"the caller disconnected; advisor {chosen.name!r} was stopped")
    code, out, err = outcome

    if code != 0:
        raise BridgeError("advisor_failed", 502, f"advisor {chosen.name!r} exited with code {code}: {_tail(err)}")
    answer = read_answer(chosen, out, err)
    record_trace(bridge, from_peer, chosen.name, question, answer)
    return {"answer": answer, "profile": chosen.name, "runtime": chosen.runtime,
            "model": chosen.model, "seconds": round(time.monotonic() - started, 2)}
