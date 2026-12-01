"""Serve check for the zero-build dashboard at GET / (spec §7, ticket 03).

The page must be the real file, load nothing from another origin, carry the spec §7 labels,
and stay small. The check goes through a real uvicorn server, so the served bytes are what is tested.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from agent_bridge import api
from conftest_http import LiveServer, live, start_server  # noqa: F401 (pytest fixtures)

PAGE_MIN_BYTES = 5_000
PAGE_MAX_BYTES = 160_000
# Chinese UI words the page really shows (drop-kind-thread spec, Dashboard section); each must appear verbatim.
SPEC_LABELS = (
    "会话", "消息", "图谱", "关系图", "时间线",
    "全部", "未收到", "回复", "恢复", "发送",
    "待接收", "已送达", "已收到", "需要处理", "已关闭，还有",
    "来回太快，已自动暂停", "连接断开，正在重连…",
)
# Message kinds and conversation threads are gone from the UI (no kind badge, no 按对话 grouping, no 对话 field).
RETIRED_WORDS = ("按对话", "回复此对话", "类型", "对话来回", "thr_", "/api/threads", "thread_paused", "thread_resumed")
# The pair-pause wiring: snapshot pauses, GET/POST pause endpoints, and the two named events.
PAUSE_WIRING = ("/api/pauses", "/api/pauses/resume", "pair_paused", "pair_resumed")
# An attribute or CSS url() that loads from another origin, including protocol-relative "//host".
EXTERNAL_LOAD = re.compile(r"""(?:src|href|action|poster|data)\s*=\s*["']?\s*(?:https?:)?//""", re.IGNORECASE)
CSS_URL_LOAD = re.compile(r"""url\(\s*["']?\s*(?:https?:)?//""", re.IGNORECASE)
# The one outbound reference: the README link (an <a> the user clicks, not a load). It is defined once in the script.
README_URL = "https://github.com/LingXuanYin/agent-bridge#readme"
# Plain-Chinese first-run, advisor and send-error wording (empty states, 只读顾问 note, Bridge error mapping).
FIRST_RUN_AND_ERROR_LABELS = (
    "还没有会话连上来。", "装好任一集成（Claude Code、Codex、Antigravity、DeepSeek）后打开一个会话，它会自动出现在这里。",
    "打开一个已装好集成的会话，它就会出现在这里", "查看安装说明",
    "只读顾问（单次调用，不常驻）",
    "找不到这个会话，它可能已关闭", "有多个会话对应这个地址，请从列表里选一个", "内容太长了",
    "连不上 Bridge，确认它还在运行",
)


def _served_root(live: LiveServer) -> tuple[int, str, str]:
    with live.client() as client:
        response = client.get("/")
    return response.status_code, response.headers["content-type"], response.text


def test_root_serves_the_dashboard_file_verbatim(live: LiveServer) -> None:
    status, content_type, served = _served_root(live)
    assert status == 200
    assert content_type.startswith("text/html")
    assert served == api.INDEX_PATH.read_text(encoding="utf-8")
    assert "dashboard pending" not in served  # the placeholder is only for a missing file


def test_page_references_no_other_origin(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert served.count(README_URL) == 1  # the README link, defined once; it is the only outbound URL
    rest = served.replace(README_URL, "")
    assert "http://" not in rest and "https://" not in rest
    assert not EXTERNAL_LOAD.search(rest)
    assert not CSS_URL_LOAD.search(rest)
    assert "@import" not in rest


def test_page_size_is_sane(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    size = len(served.encode("utf-8"))
    assert PAGE_MIN_BYTES <= size <= PAGE_MAX_BYTES, size


def test_page_carries_the_spec_section_7_labels(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [label for label in SPEC_LABELS if label not in served] == []


# The graph view (both sub-views) is part of the main tabs.
GRAPH_LABELS = ("图谱", "关系图", "时间线")


def test_page_drops_message_kind_and_thread_concepts(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [word for word in RETIRED_WORDS if word in served] == []
    assert "thread" not in served.lower()


def test_page_wires_the_pair_pause_endpoints_and_events(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [word for word in PAUSE_WIRING if word not in served] == []


def test_page_carries_the_graph_panel_labels(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [label for label in GRAPH_LABELS if label not in served] == []


def test_page_carries_first_run_advisor_and_send_error_wording(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [label for label in FIRST_RUN_AND_ERROR_LABELS if label not in served] == []
    # Bridge error codes the send/resume path maps to readable text; body_too_large is emitted by service.py today.
    assert "peer_not_found" in served and "ambiguous_handle" in served and "body_too_large" in served
    assert "function advisorOnly(" in served and "'advisor-'" in served


def test_page_carries_the_deepseek_runtime_colour_filter_and_legend(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert "--rt-dsh:#d4609c" in served and ".rt.rt-dsh{" in served
    assert 'data-rt="dsh"' in served and "DeepSeek" in served
    assert "'dsh'" in served and "--rt-dsh)\"></i>DeepSeek" in served


NODE = shutil.which("node")


def _js_span(served: str, start: str, end: str) -> str:
    begin = served.index(start)
    return served[begin:served.index(end, begin)]


def _js_line(served: str, prefix: str) -> str:
    begin = served.index(prefix)
    return served[begin:served.index("\n", begin)]


def _run_node(program: str) -> dict:
    result = subprocess.run([NODE, "-e", program], capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_error_text_maps_codes_then_detail_then_code(live: LiveServer) -> None:
    # Run the page's own errorText (the send and resume paths) under node, not just check that it is spelled in the file.
    _, _, served = _served_root(live)
    snippet = _js_span(served, "var SEND_ERRORS", "function networkErrorText")
    program = snippet + "\nconsole.log(JSON.stringify({" + ", ".join([
        "mapped: errorText({status: 409}, {error: 'peer_not_found', detail: 'x'})",
        "detail: errorText({status: 400}, {error: 'invalid_argument', detail: 'bad field'})",
        "code: errorText({status: 400}, {error: 'invalid_argument', detail: ''})",
        "nonJson: errorText({status: 502}, null)",
    ]) + "}));"
    got = _run_node(program)
    assert got == {
        "mapped": "找不到这个会话，它可能已关闭",
        "detail": "bad field",
        "code": "invalid_argument",
        "nonJson": "请求失败（HTTP 502）",
    }


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_advisor_label_only_for_unregistered_advisor_names(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    snippet = _js_line(served, "function peerByName(") + "\n" + _js_line(served, "function advisorOnly(")
    program = ("var state = { peers: [{ peer: 'advisor-y' }, { peer: 'install-check' }] };\n" + snippet +
               "\nconsole.log(JSON.stringify({ unknown: advisorOnly('advisor-x'), registered: advisorOnly('advisor-y'),"
               " plain: advisorOnly('install-check') }));")
    assert _run_node(program) == {"unknown": True, "registered": False, "plain": False}
