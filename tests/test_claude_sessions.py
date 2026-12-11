"""Tests for the read-only scanner of Claude's native sessions/*.json (decision D7)."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys

import pytest

from agent_bridge import claude_sessions

# Saved at import time, before conftest's autouse fixture replaces the probe.
REAL_PROBE = claude_sessions.process_creation_filetime

ROW_FIELDS = {"pid", "sessionId", "cwd", "name", "status", "kind", "version",
              "startedAt", "updatedAt", "account_dir", "alive"}


@pytest.fixture
def account(tmp_path):
    root = tmp_path / ".claude-work"
    sessions = root / "sessions"
    sessions.mkdir(parents=True)
    valid = {
        "pid": 123, "sessionId": "sess-a", "cwd": "/workspace/ws", "name": "alpha", "status": "busy",
        "kind": "interactive", "version": "2.0.0", "startedAt": 1, "updatedAt": 2,
        "procStart": "777", "messagingSocketPath": "SECRET-PIPE",
    }
    (sessions / "123.json").write_text(json.dumps(valid), encoding="utf-8")
    (sessions / "456.json").write_text('{"pid": 456, "sessionId": "half', encoding="utf-8")
    (sessions / "789.0abc.key").write_text("SECRET-KEY-MATERIAL", encoding="utf-8")
    (sessions / "notes.txt").write_text("hello", encoding="utf-8")
    return root


def test_scan_returns_whitelisted_valid_rows_only(account):
    rows = claude_sessions.scan([str(account)], creation_filetime=lambda pid: 777 if pid == 123 else None)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == ROW_FIELDS
    assert row["sessionId"] == "sess-a" and row["pid"] == 123 and row["status"] == "busy"
    assert row["alive"] is True
    assert row["account_dir"] == str(account)
    dumped = json.dumps(rows)
    assert "messagingSocketPath" not in dumped and "SECRET-PIPE" not in dumped


def test_only_session_json_files_are_opened(account, monkeypatch):
    opened: list[str] = []
    real_open = builtins.open

    def spy(file, *args, **kwargs):
        opened.append(os.path.basename(os.fspath(file)))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    claude_sessions.scan([str(account)], creation_filetime=lambda pid: None)
    assert sorted(opened) == ["123.json", "456.json"]


def test_same_sessions_folder_is_scanned_once_across_spellings(account):
    spellings = [str(account), str(account) + os.sep, str(account).upper()]
    rows = claude_sessions.scan(spellings, creation_filetime=lambda pid: None)
    assert len(rows) == 1
    assert rows[0]["account_dir"] == str(account)


def test_symlinked_account_dir_is_deduplicated(account, tmp_path):
    other = tmp_path / ".claude"
    other.mkdir()
    try:
        os.symlink(str(account / "sessions"), str(other / "sessions"), target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation needs developer mode on this machine")
    rows = claude_sessions.scan([str(account), str(other)], creation_filetime=lambda pid: None)
    assert len(rows) == 1
    assert rows[0]["account_dir"] == str(account)


def test_alive_requires_matching_process_creation_time(account):
    rows = claude_sessions.scan([str(account)], creation_filetime=lambda pid: 999 if pid == 123 else None)
    assert rows[0]["alive"] is False  # pid reused: start time 999 is not procStart "777"


def test_alive_without_procstart_only_needs_the_pid_to_open(tmp_path):
    sessions = tmp_path / "acct" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "124.json").write_text(json.dumps({"pid": 124, "sessionId": "no-start"}), encoding="utf-8")
    alive = claude_sessions.scan([str(tmp_path / "acct")], creation_filetime=lambda pid: 1)
    gone = claude_sessions.scan([str(tmp_path / "acct")], creation_filetime=lambda pid: None)
    assert alive[0]["alive"] is True
    assert gone[0]["alive"] is False


def test_scan_uses_module_probe_looked_up_at_call_time(account, monkeypatch):
    monkeypatch.setattr(claude_sessions, "process_creation_filetime",
                        lambda pid: 777 if pid == 123 else None)
    rows = claude_sessions.scan([str(account)])
    assert rows[0]["alive"] is True


@pytest.mark.skipif(os.name != "nt", reason="FILETIME start times are Windows-only; POSIX checks existence")
def test_real_probe_sees_the_current_process(tmp_path):
    own = os.getpid()
    created = REAL_PROBE(own)
    assert isinstance(created, int) and created > 0
    assert REAL_PROBE(2_000_000_000) is None  # no such process
    sessions = tmp_path / "acct" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{own}.json").write_text(
        json.dumps({"pid": own, "sessionId": "me", "procStart": str(created)}), encoding="utf-8")
    (sessions / "1.json").write_text(json.dumps({"pid": own, "sessionId": "stale", "procStart": "1"}),
                                     encoding="utf-8")
    rows = {r["sessionId"]: r for r in claude_sessions.scan([str(tmp_path / "acct")],
                                                             creation_filetime=REAL_PROBE)}
    assert rows["me"]["alive"] is True
    assert rows["stale"]["alive"] is False


def test_posix_liveness_is_only_an_existence_check():
    def kill_nobody_home(pid, sig):
        assert sig == 0  # signal 0 sends nothing; on Windows the same call would be CTRL_C_EVENT
        raise ProcessLookupError
    def kill_another_users_pid(pid, sig):
        raise PermissionError
    def kill_unrepresentable_pid(pid, sig):
        raise OverflowError
    assert claude_sessions._posix_alive(42, kill=lambda pid, sig: None) is True
    assert claude_sessions._posix_alive(42, kill=kill_nobody_home) is False
    assert claude_sessions._posix_alive(42, kill=kill_another_users_pid) is True
    assert claude_sessions._posix_alive(0xFFFFFFFF, kill=kill_unrepresentable_pid) is False


def test_missing_sessions_folder_yields_nothing(tmp_path):
    assert claude_sessions.scan([str(tmp_path / "does-not-exist")]) == []


def test_probe_reports_an_exited_child_as_gone_while_its_handle_is_open():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()  # exited, but Popen still holds the process handle, so the process object lives on
    assert REAL_PROBE(child.pid) is None


@pytest.mark.skipif(os.name != "nt", reason="FILETIME start times are Windows-only; POSIX checks existence")
def test_probe_reports_a_running_child_with_its_creation_time():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = REAL_PROBE(child.pid)
        assert isinstance(created, int) and created > 0
    finally:
        child.kill()
        child.wait()


def test_exited_session_process_is_not_alive_even_with_a_matching_start_time(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    sessions = tmp_path / "acct" / "sessions"
    sessions.mkdir(parents=True)
    try:
        created = REAL_PROBE(child.pid)
        assert created is not None
        (sessions / f"{child.pid}.json").write_text(
            json.dumps({"pid": child.pid, "sessionId": "gone", "procStart": str(created)}),
            encoding="utf-8")
        assert claude_sessions.scan([str(tmp_path / "acct")], creation_filetime=REAL_PROBE)[0]["alive"] is True
        child.kill()
        child.wait()  # the Popen handle stays open, so the exited process is still openable
        rows = claude_sessions.scan([str(tmp_path / "acct")], creation_filetime=REAL_PROBE)
        assert rows[0]["alive"] is False
    finally:
        child.kill()
        child.wait()


def test_scan_results_are_cached_for_a_moment_and_rescanned_after(account, monkeypatch):
    # Red when: the cache is removed: list_peers / wait / register would read every session file on each call, on
    # the event loop (review item 11).
    clock = [100.0]
    monkeypatch.setattr(claude_sessions, "CACHE_SEC", 1.5)
    monkeypatch.setattr(claude_sessions, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(claude_sessions, "process_creation_filetime", lambda pid: 777)
    claude_sessions.clear_cache()
    assert [r["pid"] for r in claude_sessions.scan([str(account)])] == [123]
    other = json.loads((account / "sessions" / "123.json").read_text(encoding="utf-8"))
    other.update(pid=124, sessionId="sess-b")
    (account / "sessions" / "124.json").write_text(json.dumps(other), encoding="utf-8")
    clock[0] += 1.0
    first = claude_sessions.scan([str(account)])
    assert [r["pid"] for r in first] == [123]  # cached
    first[0]["status"] = "tampered"  # a caller's edit must not reach the cache
    assert claude_sessions.scan([str(account)])[0]["status"] == "busy"
    clock[0] += 1.0  # 2 s since the scan
    assert [r["pid"] for r in claude_sessions.scan([str(account)])] == [123, 124]
    # another set of directories is another cache entry
    assert claude_sessions.scan([str(account / "missing")]) == []
