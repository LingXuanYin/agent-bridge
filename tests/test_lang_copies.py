"""Every Python copy of lang() (the hooks, the relay, codex_push, advisor, service, session_cli) must pick the
language the same way: AGENT_BRIDGE_LANG by prefix (zh... / en..., any case, regional forms allowed), anything
else falls through to the OS locale, and on Windows the UI language counts as Chinese when its primary id is 0x04."""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / ".agents" / "plugins" / "agent-bridge"

# (module name, loader) pairs. The hooks and the relay are scripts outside the package, so they load by path.
COPIES = {
    "agy_hook": PLUGIN / "scripts" / "agy_hook.py",
    "relay": PLUGIN / "sidecars" / "bridge_relay" / "relay.py",
    "codex_hook": ROOT / "integrations" / "codex" / "hooks" / "codex_hook.py",
    "codex_push": "agent_bridge.codex_push",
    "advisor": "agent_bridge.advisor",
    "service": "agent_bridge.service",
    "session_cli": "agent_bridge.session_cli",
}


def load_copy(name: str):
    target = COPIES[name]
    if isinstance(target, str):
        return importlib.import_module(target)
    spec = importlib.util.spec_from_file_location(f"lang_copy_{name}", target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def windows_ui_patch(module) -> str:
    # The helper is named windows_ui_language in the hooks and _windows_ui_language in the package modules.
    return "windows_ui_language" if hasattr(module, "windows_ui_language") else "_windows_ui_language"


@pytest.mark.parametrize("copy", sorted(COPIES))
@pytest.mark.parametrize(("env_value", "locale_name", "windows_ui", "expected"), [
    ("zh-CN", "en_US", 0x0409, "zh"),              # regional zh form wins over an English locale
    ("zh_CN", "en_US", 0x0409, "zh"),
    ("ZH", "en_US", 0x0409, "zh"),                 # case-insensitive
    ("en", "zh_CN", 0x0804, "en"),                 # en wins over a Chinese locale
    ("en_US", "zh_CN", 0x0804, "en"),
    ("fr", "zh_CN", None, "zh"),                   # any other value falls through to the OS locale
    (None, "zh_CN", None, "zh"),                   # unset: monkeypatched zh locale decides
    ("", None, 0x0804, "zh"),                      # empty counts as unset; Windows UI language Chinese
    (None, "en_US", 0x0409, "en"),                 # unset, English locale, non-Chinese Windows UI language
    (None, None, None, "en"),
])
def test_lang_copy_reads_the_variable_then_the_os_locale(monkeypatch, copy, env_value, locale_name, windows_ui, expected):
    module = load_copy(copy)
    monkeypatch.delenv("AGENT_BRIDGE_LANG", raising=False)
    if env_value is not None:
        monkeypatch.setenv("AGENT_BRIDGE_LANG", env_value)
    monkeypatch.setattr(module.locale, "getlocale", lambda *args, **kwargs: (locale_name, None))
    monkeypatch.setattr(module, windows_ui_patch(module), lambda: windows_ui)
    assert module.lang() == expected
