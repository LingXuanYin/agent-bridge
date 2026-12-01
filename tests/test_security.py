"""Browser-reachable attacks on the Bridge (W1 item 1): cross-site requests, DNS rebinding, text/plain bodies,
and the meta.push target that `codex queue` would run. Real uvicorn server on a free port, as in the other suites."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest_http import LiveServer, live, start_server  # noqa: F401 (fixtures)

PEER = {"peer": "codex-sec", "runtime": "codex", "handle": "thread-sec", "workspace": "/w"}


def _message(to: str = "codex-sec") -> dict:
    return {"from": "human", "to": to, "body": "hi"}


def _stored_messages(client) -> list:
    return client.get("/api/messages", params={"to": "codex-sec"}).json()["messages"]


def test_cross_origin_post_is_refused_and_changes_nothing(live: LiveServer) -> None:
    with live.client() as client:
        assert client.post("/api/peers/register", json=PEER).status_code == 200
        for origin in ("http://evil.example", "https://127.0.0.1:%d" % live.port, "null",
                       "http://127.0.0.1:1"):
            response = client.post("/api/messages", json=_message(), headers={"Origin": origin})
            assert response.status_code == 403, origin
            assert response.json()["error"] == "forbidden_origin"
        assert _stored_messages(client) == []


@pytest.mark.parametrize("origin_host", ["127.0.0.1", "localhost", "[::1]"])
def test_bridge_own_page_origin_is_accepted(live: LiveServer, origin_host: str) -> None:
    with live.client() as client:
        origin = f"http://{origin_host}:{live.port}"
        assert client.post("/api/peers/register", json=PEER, headers={"Origin": origin}).status_code == 200
        response = client.post("/api/messages", json=_message(), headers={"Origin": origin})
        assert response.status_code == 201
        assert client.get("/api/health", headers={"Origin": origin}).status_code == 200


def test_dashboard_same_origin_post_is_accepted(live: LiveServer) -> None:
    """The dashboard page posts JSON from its own origin (index.html sends from the human peer)."""
    with live.client() as client:
        client.post("/api/peers/register", json=PEER).raise_for_status()
        response = client.post("/api/messages", json=_message(),
                               headers={"Origin": live.base_url, "Content-Type": "application/json"})
    assert response.status_code == 201


@pytest.mark.parametrize("host", ["evil.example:%d", "127.0.0.1:1", "example.com", "0.0.0.0:%d"])
def test_wrong_host_is_refused(live: LiveServer, host: str) -> None:
    """A DNS-rebound name, or the right name on another port, is not the Bridge's own address."""
    with live.client() as client:
        response = client.get("/api/health", headers={"Host": host % live.port if "%d" in host else host})
    assert response.status_code == 421
    assert response.json()["error"] == "forbidden_host"


def test_rebound_host_cannot_post(live: LiveServer) -> None:
    with live.client() as client:
        client.post("/api/peers/register", json=PEER).raise_for_status()
        response = client.post("/api/messages", json=_message(), headers={"Host": f"evil.example:{live.port}"})
        assert response.status_code == 421
        assert _stored_messages(client) == []


def test_text_plain_post_is_refused(live: LiveServer) -> None:
    """A cross-site form or fetch can only send text/plain without a CORS preflight: the body must be JSON."""
    body = '{"from": "human", "to": "codex-sec", "body": "injected"}'
    with live.client() as client:
        client.post("/api/peers/register", json=PEER).raise_for_status()
        response = client.post("/api/messages", content=body, headers={"Content-Type": "text/plain"})
        assert response.status_code == 415
        assert response.json()["error"] == "unsupported_media_type"
        assert _stored_messages(client) == []
        form = client.post("/api/messages", content=body,
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert form.status_code == 415


def test_text_plain_post_to_mcp_is_refused(live: LiveServer) -> None:
    with live.client() as client:
        response = client.post("/mcp", content=b"{}", headers={
            "Content-Type": "text/plain", "Accept": "application/json, text/event-stream"})
    assert response.status_code == 415


def test_json_post_with_charset_is_accepted(live: LiveServer) -> None:
    """The hooks send `application/json; charset=utf-8`: the prefix check accepts it."""
    with live.client() as client:
        response = client.post("/api/peers/register", content=b'{"peer": "codex-cs", "runtime": "codex", '
                               b'"handle": "h", "workspace": "/w"}',
                               headers={"Content-Type": "application/json; charset=utf-8"})
    assert response.status_code == 200


def test_get_without_content_type_is_accepted(live: LiveServer) -> None:
    with live.client() as client:
        assert client.get("/api/peers").status_code == 200
        assert client.get("/api/messages", params={"to": "x"}).status_code == 200


# ---------------------------------------------------------------- meta.push (the Codex push target)

@dataclass
class CodexSetup:
    state: Path
    token: Path
    codex: str  # an absolute path built from tmp_path, valid on every platform

    def push(self, **overrides: str) -> dict:
        push = {"remote": "ws://127.0.0.1:17799", "token_file": str(self.token), "codex": self.codex}
        push.update(overrides)
        return push


@pytest.fixture
def codex_state(tmp_path, monkeypatch) -> CodexSetup:
    state = tmp_path / "codex-state"
    state.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CODEX_STATE_DIR", str(state))
    token = state / "token.txt"
    token.write_text("t" * 64, encoding="utf-8")
    return CodexSetup(state=state, token=token, codex=str(tmp_path / "bin" / "codex.exe"))


def _register_with(bridge, tmp_path: Path, meta: dict) -> dict:
    return bridge.register_peer("codex-push", "codex", "thread-1", str(tmp_path), status="idle", meta=meta)


def test_a_valid_push_target_is_kept(bridge, tmp_path, codex_state) -> None:
    view = _register_with(bridge, tmp_path, {"push": codex_state.push(remote="ws://[::1]:17799")})
    assert view["meta"]["push"]["remote"] == "ws://[::1]:17799"


# Each case breaks exactly one field of an otherwise valid target; the warning must name that field's rule, so a
# case cannot pass for the wrong reason. `{state}`, `{bin}` and `{outside}` are filled in per test.
@pytest.mark.parametrize(("field", "value", "reason"), [
    ("codex", "codex.exe", "codex must be an absolute path"),
    ("codex", "{bin}/sh", "codex must be an absolute path"),
    ("codex", "//server/share/codex.exe", "codex must not be a UNC path"),
    ("codex", "\\\\server\\share\\codex.exe", "codex must not be a UNC path"),
    ("token_file", "{state}/../outside.txt", "token_file is not inside the Codex state dir"),
    ("token_file", "{outside}", "token_file is not inside the Codex state dir"),
    ("token_file", "//server/share/token.txt", "token_file must not be a UNC path"),
    ("token_file", "\\\\server\\share\\token.txt", "token_file must not be a UNC path"),
    ("remote", "ws://example.com:17799", "remote must be"),
    ("remote", "wss://127.0.0.1:17799", "remote must be"),
    ("remote", "ws://127.0.0.1", "remote must be"),
    ("remote", "ws://127.0.0.1:99999", "remote must be"),
    ("remote", "ws://user:pw@127.0.0.1:17799", "remote must be"),
    ("remote", "http://127.0.0.1:17799", "remote must be"),
])
def test_a_bad_push_field_is_dropped_for_its_own_rule(bridge, tmp_path, codex_state, caplog, field, value, reason):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    bad = value.format(state=codex_state.state, bin=tmp_path / "bin", outside=outside)
    caplog.set_level(logging.WARNING)
    view = _register_with(bridge, tmp_path, {"surface": "cli", "push": codex_state.push(**{field: bad})})
    assert view["peer"] == "codex-push"  # the registration stands
    assert view["meta"] == {"surface": "cli"}  # only the push target is dropped
    assert reason in caplog.text, caplog.text


def test_token_file_reached_through_a_symlink_is_dropped(bridge, tmp_path, codex_state, caplog) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = codex_state.state / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need a privilege this platform does not grant")
    caplog.set_level(logging.WARNING)
    view = _register_with(bridge, tmp_path, {"push": codex_state.push(token_file=str(link))})
    assert view["meta"] == {}
    assert "token_file is not inside the Codex state dir" in caplog.text


def test_stored_push_target_from_before_the_check_is_not_used(bridge, tmp_path, codex_state, monkeypatch) -> None:
    """A row written before the check never passed register: the drain refuses it too."""
    _register_with(bridge, tmp_path, {"push": codex_state.push()})
    monkeypatch.setenv("AGENT_BRIDGE_CODEX_STATE_DIR", str(tmp_path / "another-state"))  # token no longer inside
    assert bridge._push_target("codex-push") is None


def test_cross_site_no_cors_get_cannot_claim_messages(live: LiveServer) -> None:
    # A no-cors GET (an <img>, a fetch from another page) carries no Origin but does carry Sec-Fetch-Site.
    with live.client() as client:
        assert client.post("/api/peers/register", json=PEER).status_code == 200
        assert client.post("/api/messages", json=_message()).status_code in (200, 201)
        for site in ("cross-site", "same-site"):
            response = client.get("/api/messages", params={"to": "codex-sec", "mark_delivered": "true"},
                                  headers={"Sec-Fetch-Site": site})
            assert response.status_code == 403
        [message] = _stored_messages(client)
        assert [d["state"] for d in message["deliveries"]] == ["pending"]
        for site in ("same-origin", "none"):
            assert client.get("/api/health", headers={"Sec-Fetch-Site": site}).status_code == 200


# ---------------------------------------------------------------- navigation to the dashboard; media type

def test_top_level_navigation_to_the_dashboard_is_allowed_and_framing_is_denied(live: LiveServer) -> None:
    """Typing or following a link to the Bridge from another site: a document navigation, no Origin."""
    navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    with live.client() as client:
        page = client.get("/", headers=navigation)
        assert page.status_code == 200
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
        same_origin = client.get("/")
        assert same_origin.status_code == 200 and same_origin.headers["x-frame-options"] == "DENY"


def test_only_the_dashboard_page_is_exempt_from_the_site_rule(live: LiveServer) -> None:
    navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    with live.client() as client:
        assert client.get("/api/health", headers=navigation).status_code == 403
        assert client.get("/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors",
                                        "Sec-Fetch-Dest": "image"}).status_code == 403  # an <img> or an embed
        assert client.get("/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                        "Sec-Fetch-Dest": "iframe"}).status_code == 403  # framed, not navigated


@pytest.mark.parametrize("content_type", [
    "application/json", "application/json; charset=utf-8", "APPLICATION/JSON", "application/vnd.x+json",
])
def test_the_json_media_type_is_accepted_when_compared_exactly(live: LiveServer, content_type: str) -> None:
    body = b'{"peer": "codex-mt", "runtime": "codex", "handle": "h-mt", "workspace": "/w"}'
    with live.client() as client:
        assert client.post("/api/peers/register", content=body,
                           headers={"Content-Type": content_type}).status_code == 200


@pytest.mark.parametrize("content_type", [
    "application/jsonx", "application/json-seq", "text/plain; note=application/json", "application/jsonp",
])
def test_a_look_alike_media_type_is_refused(live: LiveServer, content_type: str) -> None:
    body = b'{"peer": "codex-mt", "runtime": "codex", "handle": "h-mt", "workspace": "/w"}'
    with live.client() as client:
        response = client.post("/api/peers/register", content=body, headers={"Content-Type": content_type})
    assert response.status_code == 415 and response.json()["error"] == "unsupported_media_type"
