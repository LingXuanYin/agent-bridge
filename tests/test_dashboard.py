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
# Chinese in either table: CJK ideographs, CJK punctuation and fullwidth forms.
CJK = re.compile(r"[　-〿㐀-鿿＀-￯]")
CJK_ANY = CJK
# The spec's Chinese UI words and their English labels (plain product English, no internal jargon).
EN_EQUIVALENTS = {
    "全部": "All", "未收到": "Not received", "恢复": "Resume", "发送": "Send", "待接收": "Pending",
    "已送达": "Delivered", "已收到": "Received", "需要处理": "Needs attention", "图谱": "Graph",
    "关系图": "Network", "时间线": "Timeline",
}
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


def _i18n_block(served: str) -> str:
    # The dictionary, t() and lookup(): one block between two markers, so it runs alone under node.
    return _js_span(served, "var I18N", "// ---- end i18n")


def _tables(live: LiveServer) -> dict:
    _, _, served = _served_root(live)
    return _run_node(_i18n_block(served) + "\nconsole.log(JSON.stringify(I18N));")


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
@pytest.mark.parametrize(("lang", "expected"), [
    ("zh", {"mapped": "找不到这个会话，它可能已关闭", "detail": "bad field", "code": "invalid_argument", "nonJson": "请求失败（HTTP 502）"}),
    ("en", {"mapped": "Session not found; it may have closed", "detail": "bad field", "code": "invalid_argument", "nonJson": "Request failed (HTTP 502)"}),
])
def test_error_text_maps_codes_then_detail_then_code(live: LiveServer, lang: str, expected: dict) -> None:
    # Run the page's own errorText (the send and resume paths) under node, in each language.
    _, _, served = _served_root(live)
    snippet = _js_span(served, "var SEND_ERRORS", "function networkErrorText")
    program = _i18n_block(served) + f"\nLANG = '{lang}';\n" + snippet + "\nconsole.log(JSON.stringify({" + ", ".join([
        "mapped: errorText({status: 409}, {error: 'peer_not_found', detail: 'x'})",
        "detail: errorText({status: 400}, {error: 'invalid_argument', detail: 'bad field'})",
        "code: errorText({status: 400}, {error: 'invalid_argument', detail: ''})",
        "nonJson: errorText({status: 502}, null)",
    ]) + "}));"
    assert _run_node(program) == expected


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_i18n_tables_have_the_same_keys_and_match_their_language(live: LiveServer) -> None:
    table = _tables(live)
    en, zh = table["en"], table["zh"]
    assert sorted(key for key in en if not key.endswith(".one")) == sorted(zh)  # ".one" is English-only singular
    assert [key for key in en if CJK.search(en[key])] == []  # English values carry no Chinese
    # A Chinese value that differs from its English one must contain Chinese; shared values are product names.
    assert [key for key in zh if zh[key] != en[key] and not CJK.search(zh[key])] == []


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_spec_chinese_labels_have_their_plain_english_equivalents(live: LiveServer) -> None:
    table = _tables(live)
    for zh_word, en_word in EN_EQUIVALENTS.items():
        keys = [key for key, value in table["zh"].items() if value == zh_word]
        assert keys, zh_word
        assert [table["en"][key] for key in keys] == [en_word] * len(keys), zh_word


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_every_key_the_page_references_exists_in_both_tables(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    table = _tables(live)
    code = served.replace(_i18n_block(served), "")
    refs = {key for key in re.findall(r"""'([a-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)'""", code) if not key.startswith("agentBridge.")}
    refs |= set(re.findall(r'data-i18n(?:-aria|-title|-ph)?="([^"]+)"', code))
    refs |= {"status.busy", "status.idle", "status.offline", "dlv.pending", "dlv.delivered", "dlv.acked",
             "launch.launched", "launch.registered", "launch.timeout", "launch.failed"}  # looked up by a computed key
    assert sorted(refs - set(table["en"])) == []
    assert sorted(refs - set(table["zh"])) == []


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_t_fills_placeholders_and_falls_back_to_english(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    program = (_i18n_block(served) + "\nLANG = 'zh'; var zh = [t('time.min', {n: 3}), t('pause.text', {pair: 'A ↔ B'})];"
               "\nLANG = 'en'; var en = [t('time.min', {n: 3}), t('no.such.key')];"
               "\nconsole.log(JSON.stringify({zh: zh, en: en}));")
    assert _run_node(program) == {"zh": ["3 分钟前", "A ↔ B 来回太快，已自动暂停"], "en": ["3 min ago", "no.such.key"]}


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_en_singular_counts_use_the_one_forms(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    program = (_i18n_block(served) + "\nLANG = 'en'; var out = [t('jump.new', {n: 1}), t('unread.title', {n: 1}), t('jump.new', {n: 2})];"
               "\nconsole.log(JSON.stringify(out));")
    one, unread, plural = _run_node(program)
    assert one == "1 new message ↓" and "messages" not in one
    assert unread == "1 message not yet received"
    assert plural == "2 new messages ↓"


def test_page_outside_the_dictionary_has_no_chinese_except_the_toggle(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    code = served.replace(_i18n_block(served), "")
    assert set(CJK_ANY.findall(code)) <= {"中"}  # the 中 / EN toggle label is the only Chinese outside the tables
    assert 'id="lang-toggle"' in served and "agentBridge.lang" in served and "navigator.language" in served


@pytest.mark.skipif(NODE is None, reason="node is not on PATH")
def test_advisor_label_only_for_unregistered_advisor_names(live: LiveServer) -> None:
    _, _, served = _served_root(live)
    snippet = _js_line(served, "function peerByName(") + "\n" + _js_line(served, "function advisorOnly(")
    program = ("var state = { peers: [{ peer: 'advisor-y' }, { peer: 'install-check' }] };\n" + snippet +
               "\nconsole.log(JSON.stringify({ unknown: advisorOnly('advisor-x'), registered: advisorOnly('advisor-y'),"
               " plain: advisorOnly('install-check') }));")
    assert _run_node(program) == {"unknown": True, "registered": False, "plain": False}
