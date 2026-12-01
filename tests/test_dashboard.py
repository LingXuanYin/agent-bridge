"""Serve check for the zero-build dashboard at GET / (spec §7, ticket 03).

The page must be the real file, load nothing from another origin, carry the spec §7 labels,
and stay small. The check goes through a real uvicorn server, so the served bytes are what is tested.
"""

from __future__ import annotations

import re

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
    assert "http://" not in served and "https://" not in served
    assert not EXTERNAL_LOAD.search(served)
    assert not CSS_URL_LOAD.search(served)
    assert "@import" not in served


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


def test_page_carries_the_deepseek_runtime_colour_filter_and_legend(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert "--rt-dsh:#d4609c" in served and ".rt.rt-dsh{" in served
    assert 'data-rt="dsh"' in served and "DeepSeek" in served
    assert "'dsh'" in served and "--rt-dsh)\"></i>DeepSeek" in served
