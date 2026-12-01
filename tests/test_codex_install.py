"""integrations/codex/install.py: a rerun replaces the installer's own hook entry whatever path it was written with
(a space, a Windows 8.3 short path, a moved clone), and the printed `codex mcp add` line follows AGENT_BRIDGE_URL.
Installs run only against tmp dirs."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "integrations" / "codex" / "install.py"
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")


def load_install():
    spec = importlib.util.spec_from_file_location("codex_install_w2", INSTALL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


install = load_install()


def handler(command: str) -> dict:
    return {"type": "command", "command": command, "timeout": 5}


@pytest.mark.parametrize("command", [
    'C:/Py/python.exe "C:/My Clone/integrations/codex/hooks/codex_hook.py" Stop',
    "C:/Py/python.exe C:/Clone/integrations/codex/hooks/codex_hook.py Stop",
    "C:/Py/python.exe K:/AGENT-~1/TMP~1/w2/MYDIR~1/CODEX_~1.PY SessionStart",
    "C:/Py/python.exe D:/elsewhere/CODEX_~12.PY Stop",
    "C:/Py/python.exe D:/elsewhere/Codex_Hook.py Stop",
])
def test_is_ours_recognises_every_form_the_installer_writes(command):
    assert install.is_ours(handler(command)) is True


@pytest.mark.parametrize("command", [
    "C:/Py/python.exe D:/tools/other_hook.py Stop",
    "C:/Py/python.exe D:/tools/mycodex_tool.py Stop",
    "python -c print('codex_hook')x",
    "C:/Py/python.exe D:/tools/my_codex_hook.py Stop",       # a foreign file that ends in the name
    "C:/Py/python.exe D:/clone/codex_hook.py.bak Stop",      # a backup of ours
    "C:/Py/python.exe D:/clone/codex_hook.pyc Stop",
    "C:/Py/python.exe codex_~1.py Stop",                     # a short name with no path in front of it
    "C:/Py/python.exe D:/tools/mycodex_~1.py Stop",
    "C:/Py/python.exe D:/tools/codex_~1.pyw Stop",
])
def test_is_ours_leaves_foreign_entries_alone(command):
    assert install.is_ours(handler(command)) is False
    assert install.is_ours("not a dict") is False


def test_a_rerun_replaces_an_entry_written_with_a_short_path_and_keeps_a_foreign_one(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "SKILL_SRC", tmp_path / "no-skill-here")
    home = tmp_path / "codex-home"
    home.mkdir()
    foreign = handler("python D:/tools/other_hook.py Stop")
    old = {"hooks": {event: [{"hooks": [handler(f"C:/Py/python.exe K:/AGENT-~1/CODEX_~1.PY {event}")]}]
                     for event in EVENTS}}
    old["hooks"]["Stop"][0]["hooks"].append(foreign)
    (home / "hooks.json").write_text(json.dumps(old), encoding="utf-8")

    assert install.main(["--codex-home", str(home), "--python", "C:/Py/python.exe"]) == 0
    data = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    for event in EVENTS:
        commands = [h["command"] for g in data["hooks"][event] for h in g["hooks"]]
        ours = [c for c in commands if install.MARK in c.lower()]
        assert len(ours) == 1 and ours[0].endswith(event), commands
    assert foreign in data["hooks"]["Stop"][0]["hooks"]


def test_rerun_with_a_space_in_the_clone_path_leaves_one_entry_per_event(tmp_path, monkeypatch):
    clone = tmp_path / "my clone" / "codex"
    clone.mkdir(parents=True)
    hook = clone / "codex_hook.py"
    hook.write_text("", encoding="utf-8")
    monkeypatch.setattr(install, "HOOK", hook)
    monkeypatch.setattr(install, "SKILL_SRC", tmp_path / "no-skill-here")
    home = tmp_path / "codex-home"
    for _ in range(2):
        assert install.main(["--codex-home", str(home), "--python", "C:/Py/python.exe"]) == 0
    data = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
    for event in EVENTS:
        groups = data["hooks"][event]
        assert len(groups) == 1 and len(groups[0]["hooks"]) == 1, groups


def test_the_printed_mcp_line_follows_agent_bridge_url(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(install, "SKILL_SRC", tmp_path / "no-skill-here")
    monkeypatch.setenv("AGENT_BRIDGE_URL", "http://127.0.0.1:7790/")
    assert install.main(["--codex-home", str(tmp_path / "h"), "--python", "python"]) == 0
    assert "codex mcp add agent-bridge --url http://127.0.0.1:7790/mcp" in capsys.readouterr().out


def test_the_printed_mcp_line_defaults_to_7788_without_the_variable(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(install, "SKILL_SRC", tmp_path / "no-skill-here")
    monkeypatch.delenv("AGENT_BRIDGE_URL", raising=False)
    assert install.main(["--codex-home", str(tmp_path / "h"), "--python", "python"]) == 0
    assert "codex mcp add agent-bridge --url http://127.0.0.1:7788/mcp" in capsys.readouterr().out
