"""Web Search / Fetch API（/v1/tools/search、/v1/tools/fetch）回归测试。

覆盖本端点的三条硬约束：

1. 契约与 DSH 的 @deepseek-ai/dsh-web-deepseek-api 完全对齐——search 返回
   {results:[{url,title,snippet,summary?,date}]}，fetch 返回 {content}。DSH 的
   mapSearchResponse 对字段类型极严格（url/title/snippet 必须非空字符串，
   date 必须 null 或字符串），任何一条不合规都会让整次调用判无效。
2. 后端可插拔：bing / searxng / deepseek 三条分支各自的解析与错误口径；未配置
   时给 503 + 可操作的 message，绝不静默返回空结果。
3. 抓取必须挡住 SSRF：回环/私网/链路本地/CGNAT 等目标在发请求前就拒绝，
   且重定向逐跳复查。

重依赖（aiohttp 真网络）全部打桩：本文件只验证解析、规范化、错误映射与端点契约。
"""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_proj = Path(__file__).resolve().parents[1]
if str(_proj) not in sys.path:
    sys.path.insert(0, str(_proj))
if str(_proj / "server") not in sys.path:
    sys.path.insert(0, str(_proj / "server"))


@pytest.fixture(scope="module")
def client():
    """只挂网关 router 的最小 app：鉴权走 api_keys_enabled=False 的放行分支。"""
    from llm.gateway import endpoints
    import config

    from fastapi import HTTPException

    app = FastAPI()
    app.include_router(endpoints.router)
    # 生产环境由 register_on(app) 挂这个处理器，把 HTTPException 转成 OpenAI 错误信封；
    # 测试里显式挂同一个，验证的才是客户端真正收到的 body。
    app.add_exception_handler(HTTPException, endpoints.openai_http_exception_handler)
    original = config.Config.api_keys_enabled
    config.Config.api_keys_enabled = classmethod(lambda cls: False)
    try:
        yield TestClient(app)
    finally:
        config.Config.api_keys_enabled = original


# ─────────────────────────── 端点契约 ───────────────────────────


def test_search_returns_contract_shape(client, monkeypatch):
    from llm.gateway import web_tools

    async def _fake_search(query, count, ori_question=None, api_key=None):
        assert query == "asyncio tutorial"
        assert count == 3
        return [{"url": "https://example.com/a", "title": "A", "snippet": "s", "date": None}]

    monkeypatch.setattr(web_tools, "search", _fake_search)
    resp = client.post("/v1/tools/search", json={"query": "asyncio tutorial", "count": 3})
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"results": [{"url": "https://example.com/a", "title": "A", "snippet": "s", "date": None}]}


def test_search_bare_path_is_registered(client, monkeypatch):
    """客户端 base_url 不带 /v1 是项目刻意支持的形态，裸路径必须同样可用。"""
    from llm.gateway import web_tools

    async def _fake_search(query, count, ori_question=None, api_key=None):
        return []

    monkeypatch.setattr(web_tools, "search", _fake_search)
    resp = client.post("/tools/search", json={"query": "x"})
    assert resp.status_code == 200
    assert resp.json() == {"results": []}


def test_search_rejects_missing_query(client):
    resp = client.post("/v1/tools/search", json={"count": 3})
    assert resp.status_code == 400
    error = resp.json()["error"]
    assert error["code"] == "web_tools_bad_request"
    assert "query" in error["message"]


def test_search_rejects_non_integer_count(client):
    resp = client.post("/v1/tools/search", json={"query": "x", "count": "3"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "web_tools_bad_request"


def test_search_rejects_non_json_body(client):
    resp = client.post("/v1/tools/search", content=b"not json", headers={"content-type": "application/json"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "web_tools_bad_request"


def test_search_clamps_count_to_supported_range(client, monkeypatch):
    from llm.gateway import web_tools

    seen = {}

    async def _fake_search(query, count, ori_question=None, api_key=None):
        seen["count"] = count
        return []

    monkeypatch.setattr(web_tools, "search", _fake_search)
    client.post("/v1/tools/search", json={"query": "x", "count": 999})
    assert seen["count"] == 50
    client.post("/v1/tools/search", json={"query": "x", "count": 0})
    assert seen["count"] == 1


def test_search_maps_web_tools_error_to_openai_envelope(client, monkeypatch):
    from llm.gateway import web_tools

    async def _failing(query, count, ori_question=None, api_key=None):
        raise web_tools.WebToolsError(503, "后端未配置", "web_search_searxng_unconfigured")

    monkeypatch.setattr(web_tools, "search", _failing)
    resp = client.post("/v1/tools/search", json={"query": "x"})
    assert resp.status_code == 503
    error = resp.json()["error"]
    assert error["code"] == "web_search_searxng_unconfigured"
    assert error["type"] == "server_error"
    assert error["message"] == "后端未配置"


# ───────────────────── DSH 侧契约校验（逐条镜像） ─────────────────────


def _dsh_map_search_response(response):
    """逐条镜像 DSH 的 mapSearchResponse 校验逻辑（dsh-web-deepseek-api/src/search.ts）。

    这里故意重写一遍而不是 import——契约是外部产品的行为，用它的规则验证我们的
    输出，才能发现「我们觉得没问题、它判无效」的偏差。
    """
    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
        raise AssertionError("results 不是数组")
    for item in response["results"]:
        if not isinstance(item, dict):
            raise AssertionError("结果项不是对象")
        url = item.get("url")
        title = item.get("title")
        snippet = item.get("snippet")
        if not isinstance(url, str) or len(url) == 0:
            raise AssertionError("url 不合规: " + repr(url))
        if not isinstance(title, str):
            raise AssertionError("title 不合规: " + repr(title))
        if not isinstance(snippet, str):
            raise AssertionError("snippet 不合规: " + repr(snippet))
        if item.get("summary") is not None and not isinstance(item.get("summary"), str):
            raise AssertionError("summary 不合规")
        # 关键：DSH 用 item.date !== null 判，undefined 也会被当成不合规——
        # 所以 date 字段必须始终存在（可为 null），不能省。
        if "date" not in item:
            raise AssertionError("缺少 date 字段（DSH 会判为无效响应）")
        if item["date"] is not None and not isinstance(item["date"], str):
            raise AssertionError("date 不合规: " + repr(item["date"]))


def test_search_response_passes_dsh_contract(client, monkeypatch):
    from llm.gateway import web_tools

    async def _fake_search(query, count, ori_question=None, api_key=None):
        return [
            {"url": "https://a", "title": "A", "snippet": "sa", "date": None},
            {"url": "https://b", "title": "B", "snippet": "sb", "summary": "sum", "date": "2026-01-02"},
            {"url": "https://c", "title": "C", "snippet": "", "date": None},
        ]

    monkeypatch.setattr(web_tools, "search", _fake_search)
    body = client.post("/v1/tools/search", json={"query": "x"}).json()
    _dsh_map_search_response(body)


def test_normalized_results_always_carry_date_key():
    """date 字段必须恒在（可为 null）：DSH 用 item.date !== null 判，缺键会判无效。"""
    from llm.gateway.web_tools import _result, _result_from_item

    assert "date" in _result("https://a", "t", "s")
    assert _result("https://a", "t", "s")["date"] is None
    assert "date" in _result_from_item({"url": "https://a", "title": "t", "snippet": "s"})


def test_fetch_returns_contract_shape(client, monkeypatch):
    from llm.gateway import web_tools

    async def _fake_fetch(url, api_key=None):
        assert url == "https://example.com"
        return {"content": "hello"}

    monkeypatch.setattr(web_tools, "fetch", _fake_fetch)
    resp = client.post("/v1/tools/fetch", json={"url": "https://example.com"})
    assert resp.status_code == 200
    assert resp.json() == {"content": "hello"}


def test_fetch_rejects_missing_url(client):
    resp = client.post("/v1/tools/fetch", json={})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "web_tools_bad_request"


# ─────────────────────────── 结果规范化 ───────────────────────────


def test_result_from_item_requires_url_title_snippet():
    from llm.gateway.web_tools import _result_from_item

    assert _result_from_item({"url": "https://a", "title": "t", "snippet": "s"}) is not None
    assert _result_from_item({"url": "", "title": "t", "snippet": "s"}) is None
    assert _result_from_item({"url": "https://a", "title": None, "snippet": "s"}) is None
    assert _result_from_item({"url": "https://a", "title": "t"}) is None
    assert _result_from_item("not a dict") is None


def test_result_from_item_normalizes_date_and_summary():
    from llm.gateway.web_tools import _result_from_item

    item = _result_from_item({
        "url": "https://a", "title": "t", "snippet": "s",
        "summary": "sum", "date": "2026-01-02",
    })
    assert item == {
        "url": "https://a", "title": "t", "snippet": "s",
        "summary": "sum", "date": "2026-01-02",
    }
    # 非字符串 summary / date 一律降级为 None，绝不把上游的怪类型透给客户端。
    item2 = _result_from_item({"url": "https://a", "title": "t", "snippet": "s", "summary": 5, "date": 123})
    assert "summary" not in item2
    assert item2["date"] is None


def test_parse_bing_html_extracts_results():
    from llm.gateway.web_tools import _parse_bing_html

    html = b"""
    <html><body><ol>
      <li class="b_algo"><h2><a href="https://example.com/1">Title One</a></h2>
        <div class="b_caption"><p>Snippet one.</p></div></li>
      <li class="b_algo"><h2><a href="https://example.com/2">Title Two</a></h2>
        <div class="b_caption"><p>Snippet two.</p></div></li>
      <li class="b_algo"><h2><a href="">No href</a></h2></li>
    </ol></body></html>"""
    results = _parse_bing_html(html, 10)
    assert [r["url"] for r in results] == ["https://example.com/1", "https://example.com/2"]
    assert results[0]["title"] == "Title One"
    assert results[0]["snippet"] == "Snippet one."


def test_parse_bing_html_respects_limit():
    from llm.gateway.web_tools import _parse_bing_html

    items = "".join(
        f'<li class="b_algo"><h2><a href="https://example.com/{i}">T{i}</a></h2></li>'
        for i in range(5)
    )
    html = f"<html><body><ol>{items}</ol></body></html>".encode()
    assert len(_parse_bing_html(html, 2)) == 2


def test_html_to_text_strips_scripts_and_collapses_blank_lines():
    from llm.gateway.web_tools import _html_to_text

    html = b"""<html><head><style>body{}</style></head>
    <body><h1>Title</h1><script>alert(1)</script>
    <p>Body text.</p><p></p><p>More.</p></body></html>"""
    text = _html_to_text(html, "text/html; charset=utf-8")
    assert "Title" in text
    assert "Body text." in text
    assert "More." in text
    assert "alert(1)" not in text
    assert "body{}" not in text
    assert "\n\n\n" not in text


def test_html_to_text_passes_through_plain_text():
    from llm.gateway.web_tools import _html_to_text

    assert _html_to_text(b"line1\nline2\n", "text/plain") == "line1\nline2"


# ─────────────────────────── 后端选择与就绪 ───────────────────────────


def _set_env(monkeypatch, **values):
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_unknown_backend_is_rejected_with_actionable_message(monkeypatch):
    from llm.gateway import web_tools

    _set_env(monkeypatch, WEB_TOOLS_SEARCH_BACKEND="nope")
    with pytest.raises(web_tools.WebToolsError) as excinfo:
        asyncio.run(web_tools.search("q", 5))
    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "web_search_backend_unknown"
    assert "bing" in excinfo.value.message


def test_searxng_without_url_is_unconfigured_not_empty(monkeypatch):
    """未配置时必须报错——静默返回空结果会让上层误以为「搜不到」。"""
    from llm.gateway import web_tools

    _set_env(monkeypatch, WEB_TOOLS_SEARCH_BACKEND="searxng", WEB_TOOLS_SEARXNG_URL="")
    with pytest.raises(web_tools.WebToolsError) as excinfo:
        asyncio.run(web_tools.search("q", 5))
    assert excinfo.value.code == "web_search_searxng_unconfigured"
    assert "WEB_TOOLS_SEARXNG_URL" in excinfo.value.message


def test_deepseek_without_key_is_unconfigured(monkeypatch):
    from llm.gateway import web_tools

    _set_env(monkeypatch, WEB_TOOLS_SEARCH_BACKEND="deepseek", WEB_TOOLS_DEEPSEEK_API_KEY="")
    with pytest.raises(web_tools.WebToolsError) as excinfo:
        asyncio.run(web_tools.search("q", 5))
    assert excinfo.value.code == "web_search_deepseek_unconfigured"
    assert "WEB_TOOLS_DEEPSEEK_API_KEY" in excinfo.value.message


# ─────────────────────────── SSRF 守卫 ───────────────────────────


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://localhost/",
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://172.16.0.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.64.0.1/",
    "http://[::1]/",
    "http://0.0.0.0/",
    "ftp://example.com/",
    "http://example.com:22/",
])
def test_fetch_blocks_non_public_targets(url):
    from llm.gateway import web_tools

    with pytest.raises(web_tools.WebToolsError) as excinfo:
        asyncio.run(web_tools.fetch(url))
    assert excinfo.value.status_code == 400
    assert excinfo.value.code in ("web_fetch_ssrf_blocked", "web_fetch_invalid_url")


def test_assert_public_ip_allows_public_v4():
    import ipaddress
    from llm.gateway.web_tools import _assert_public_ip

    _assert_public_ip(ipaddress.ip_address("1.1.1.1"), "目标地址")
    _assert_public_ip(ipaddress.ip_address("8.8.8.8"), "目标地址")


def test_assert_public_ip_blocks_ipv4_mapped_ipv6():
    import ipaddress
    from llm.gateway.web_tools import _assert_public_ip, WebToolsError

    with pytest.raises(WebToolsError):
        _assert_public_ip(ipaddress.ip_address("::ffff:127.0.0.1"), "目标地址")

