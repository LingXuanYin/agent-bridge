"""Serve check for the zero-build dashboard at GET / (spec §7, ticket 03).

The page must be the real file, load nothing from another origin, carry the spec §7 labels,
and stay small. The check goes through a real uvicorn server, so the served bytes are what is tested.
"""

from __future__ import annotations

import re

from agent_bridge import api
from conftest_http import LiveServer, live, start_server  # noqa: F401 (pytest fixtures)

PAGE_MIN_BYTES = 5_000
PAGE_MAX_BYTES = 120_000
# Chinese UI labels from spec §7; the page must contain each of them verbatim.
SPEC_LABELS = (
    "🟢 活跃", "🟡 空闲", "🔴 离线",
    "待接收", "已注入", "已确认",
    "全部", "仅未确认", "按 Thread",
    "恢复", "回复此 Thread", "发送", "* 广播",
)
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


# Ticket 05: the graph panel (both views) and the live metrics strip.
GRAPH_LABELS = ("图谱", "Peer 通信关系网", "消息因果流")
METRIC_LABELS = (
    "总消息", "待接收", "已注入未确认", "已确认", "活跃 Waiter", "SSE 连接",
    "存活 Claude 会话", "熔断 Thread", "平均投递/确认耗时",
)


def test_page_carries_the_graph_panel_labels(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [label for label in GRAPH_LABELS if label not in served] == []


def test_page_carries_the_metrics_strip_labels(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    assert [label for label in METRIC_LABELS if label not in served] == []
