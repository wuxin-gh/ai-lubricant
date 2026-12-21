"""网页工具渠道（spec 形态）的契约测试。

覆盖：

1. 三个真实 spec（keenable / anysearch / web_fetch-http）经 code_loader 加载后
   presence 注入生效、钩子真的接管（不是回落 BaseProvider 抛「不支持」）；
2. Keenable / AnySearch 的请求构造与契约整形（HTTP 层用桩替换，不依赖外网）；
3. ProviderPool.tool_client() 能为无账号工具渠道造出可调用的渠道级实例。
"""
from __future__ import annotations

import pytest


def _load_spec(name: str, path: str):
    from providers.code_loader import load_code_provider_class

    code = open(path, encoding="utf-8").read()
    return load_code_provider_class(name, code)


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status = 200
        self.headers = {"content-type": "text/plain"}

    async def text(self):
        return self._payload

    async def read(self):
        body = self._payload
        return body.encode() if isinstance(body, str) else body


class _SessionCtx:
    """假出站 session：post/get 都回固定 payload。"""

    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        # spec 里写的是 `async with session.post(...) as resp`：返回的对象必须**直接**是
        # 异步上下文管理器，不能再包一层 coroutine（否则 async with 拿到的不是上下文）。
        return _RespCtx(self._payload)

    def get(self, *args, **kwargs):
        return _RespCtx(self._payload)


class _RespCtx:
    """既是异步上下文管理器、又能被 await（aiohttp 的响应对象两种用法都支持）。"""

    def __init__(self, payload):
        self._resp = _Resp(payload)

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *args):
        return False

    def __await__(self):
        async def _self():
            return self._resp

        return _self().__await__()


def _channel(path: str, name: str):
    return _load_spec(name, path)


def _instance(cls, session, base_url: str = ""):
    """实例化真实适配器，并把出站 session 换成桩。"""
    client = cls(username="tool", password="", base_url=base_url)
    client._make_session = lambda timeout=None: session
    return client


@pytest.mark.asyncio
async def test_keenable_spec_normalizes_contract():
    """坏行丢弃（javascript: URL / 缺 url / 缺 snippet），好行带 date 落契约。"""
    cls = _channel("specs/channels/keenable_search_channel.py", "t-keenable")
    assert cls.SEARCH_CHANNEL is True

    payload = (
        '{"results": ['
        '{"title":"T","url":"https://x.example","snippet":"S",'
        '"published_at":"2026-01-01T00:00:00Z"},'
        '{"title":"bad","url":"javascript:void(0)","snippet":"S"},'
        '{"title":"no-url","snippet":"S"},'
        '{"title":"no-snippet","url":"https://y.example"}]}'
    )
    p = _instance(cls, _SessionCtx(payload), "https://api.keenable.ai")
    rows = await p.web_search("hello", 10)
    assert len(rows) == 1
    assert rows[0] == {
        "url": "https://x.example",
        "title": "T",
        "snippet": "S",
        "date": "2026-01-01T00:00:00Z",
    }


@pytest.mark.asyncio
async def test_keenable_spec_rejects_blank_query():
    cls = _channel("specs/channels/keenable_search_channel.py", "t-keenable2")
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _instance(cls, _SessionCtx("{}")).web_search("   ")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_anysearch_spec_envelope_enforced():
    """HTTP 200 但 code != 0 是业务失败 → 502 语义异常。"""
    cls = _channel("specs/channels/anysearch_search_channel.py", "t-anysearch")
    assert cls.SEARCH_CHANNEL is True

    payload = '{"code":50001,"message":"bad","request_id":"r1","data":{}}'
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await _instance(cls, _SessionCtx(payload)).web_search("hello")
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_web_fetch_spec_returns_content_and_rejects_bad_scheme():
    cls = _channel("specs/channels/web_fetch_http_channel.py", "t-webfetch")
    p = _instance(cls, _SessionCtx("plain body text"))
    res = await p.web_fetch("https://example.com/a")
    assert res == {"content": "plain body text"}

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await p.web_fetch("ftp://example.com/a")
    assert exc.value.status_code == 400


def test_web_fetch_channel_has_no_web_search_presence():
    """抓取渠道不该被当成搜索源：不声明 web_search 钩子，presence 注入就不出现。"""
    from providers.base import BaseProvider

    cls = _channel("specs/channels/web_fetch_http_channel.py", "t-webfetch2")
    assert getattr(cls, "web_search", None) is BaseProvider.web_search
    assert getattr(cls, "web_fetch", None) is not BaseProvider.web_fetch


def test_provider_pool_tool_client_builds_channel_level_instance():
    """无账号工具渠道：tool_client 按渠道级配置造实例，不占账号槽。"""
    from providers.base import BaseProvider
    from server.rate_limiter import ModelClientPool, ProviderPool

    cls = _load_spec("tool-probe", "specs/channels/keenable_search_channel.py")
    pool = ProviderPool("tool-probe", cls)
    pool.add_accounts(
        [], 0, {"base_url": "https://api.keenable.ai", "provider_name": "tool-probe"}
    )
    assert pool.clients == []
    client = pool.tool_client()
    assert isinstance(client, BaseProvider)
    assert client.username == "tool-probe-tool"
    assert getattr(client, "base_url", "") == "https://api.keenable.ai"


def test_channel_is_search_source_reads_class_flag():
    from providers.base import BaseProvider
    from server.rate_limiter import ModelClientPool, ProviderPool

    cls = _load_spec("iss-search", "specs/channels/keenable_search_channel.py")
    ordinary = _load_spec("iss-ordinary", "specs/channels/web_fetch_http_channel.py")
    ModelClientPool.register_provider("iss-search", cls)
    ModelClientPool.register_provider("iss-ordinary", ordinary)
    try:
        assert ModelClientPool._channel_is_search_source("iss-search") is True
        assert ModelClientPool._channel_is_search_source("iss-ordinary") is False
        assert ModelClientPool._channel_is_search_source("missing") is False
        assert ModelClientPool._channel_is_search_source(None) is False
    finally:
        ModelClientPool._provider_pools.pop("iss-search", None)
        ModelClientPool._provider_pools.pop("iss-ordinary", None)


def test_metadata_allows_operation_web_fetch_ignores_metadata():
    """web_fetch 不看任何模型元数据：能抓就抓，无元数据也放行。"""
    from server.rate_limiter import ModelClientPool

    assert ModelClientPool._metadata_allows_operation({}, "web_fetch") is True
    assert ModelClientPool._metadata_allows_operation({}, "web_search") is False
    assert ModelClientPool._metadata_allows_operation({"auto_search": True}, "web_search") is True


@pytest.mark.asyncio
async def test_route_supports_operation_web_fetch_needs_no_metadata():
    """web_fetch 候选只看渠道是否实现方法，不要求模型元数据。"""
    from providers.base import BaseProvider
    from server.rate_limiter import ModelClientPool, ProviderPool

    cls = _load_spec("rt-fetch", "specs/channels/web_fetch_http_channel.py")
    pool = ProviderPool("rt-fetch", cls)
    ModelClientPool._provider_pools["rt-fetch"] = pool
    try:
        route = {"provider": "rt-fetch", "extra_config": {}}
        ok = await ModelClientPool._route_supports_operation(
            route, "web-fetch", "web_fetch", provider_name="rt-fetch"
        )
        assert ok is True
    finally:
        ModelClientPool._provider_pools.pop("rt-fetch", None)



# ==================== chatgpt_web 的 web_search（私有区标注 → 契约）====================


def _load_chatgpt_web_ns():
    """加载 chatgpt_web spec，返回 (适配器类, spec 全局命名空间)。

    模块级辅助函数（_stream_turn 等）挂在 spec 方法的 __globals__ 上，测试用它打桩。
    """
    cls = _load_spec("t-chatgpt-web", "specs/channels/chatgpt_web_code_channel.py")
    return cls, cls.spec.web_search.__globals__


def _ann(kind, *parts):
    sep = "\ue202"
    return "\ue200" + kind + "".join(sep + p for p in parts) + "\ue201"


def test_chatgpt_web_declares_web_search_hook():
    """chatgpt_web 现在是搜索源之一：声明了 web_search，presence 注入生效。"""
    from providers.base import BaseProvider

    cls, _ = _load_chatgpt_web_ns()
    assert getattr(cls, "web_search", None) is not BaseProvider.web_search
    # 不是「整个渠道都是搜索源」——渠道主要用途仍是聊天，搜索是附加能力。
    assert getattr(cls, "SEARCH_CHANNEL", False) is not True


def test_chatgpt_web_annotation_extraction_is_strict():
    """只认 kind=url 且有 http(s) 的标注；cite/内部指针一律不当来源。"""
    _, ns = _load_chatgpt_web_ns()
    extract = ns["_extract_annotation_urls"]
    raw = (
        "正文 " + _ann("url", "来源甲", "https://a.example/x")
        + " 中间 " + _ann("cite", "turn0search0")
        + " 再来 " + _ann("url", "来源乙", "https://b.example/y")
        + " 重复 " + _ann("url", "来源甲副本", "https://a.example/x/")
        + " 非法 " + _ann("url", "坏来源", "javascript:void(0)")
    )
    pairs = extract(raw)
    assert pairs == [("来源甲", "https://a.example/x"), ("来源乙", "https://b.example/y")]


@pytest.mark.asyncio
async def test_chatgpt_web_search_errors_when_no_annotation():
    """上游没回吐任何来源标注 → 502，绝不返回凭记忆写的 URL。"""
    from fastapi import HTTPException

    cls, ns = _load_chatgpt_web_ns()
    calls = []

    async def _fake_enable(p, token, enabled):
        calls.append(enabled)
        return True

    async def _fake_stream(p, model_id, messages, effort, kwargs, raw_sink=None):
        if raw_sink is not None:
            raw_sink.append("DeepSeek V4 已经发布了，详见官网。")
        yield "DeepSeek V4 已经发布了，详见官网。"

    ns["_set_browser_tool_enabled"] = _fake_enable
    ns["_stream_turn"] = _fake_stream

    p = cls(username="u", password="")
    p.access_token = "tok"
    with pytest.raises(HTTPException) as exc:
        await p.web_search("deepseek v4", 5)
    assert exc.value.status_code == 502
    assert calls == [True, False]


@pytest.mark.asyncio
async def test_chatgpt_web_search_maps_annotations_to_contract():
    """有标注时按契约返回，且搜完一定还原 browser 工具。"""
    cls, ns = _load_chatgpt_web_ns()
    calls = []

    async def _fake_enable(p, token, enabled):
        calls.append(enabled)
        return True

    body = (
        "DeepSeek V4 已发布 " + _ann("url", "DeepSeek-V4 Preview", "https://deepseek.com/en/news/v4-preview")
        + "，另见 " + _ann("url", "API Docs", "https://api-docs.deepseek.com/news/news260424")
    )

    async def _fake_stream(p, model_id, messages, effort, kwargs, raw_sink=None):
        if raw_sink is not None:
            raw_sink.append(body)
        yield body

    ns["_set_browser_tool_enabled"] = _fake_enable
    ns["_stream_turn"] = _fake_stream

    p = cls(username="u", password="")
    p.access_token = "tok"
    rows = await p.web_search("deepseek v4", 5)
    assert [r["url"] for r in rows] == [
        "https://deepseek.com/en/news/v4-preview",
        "https://api-docs.deepseek.com/news/news260424",
    ]
    assert rows[0]["title"] == "DeepSeek-V4 Preview"
    assert all(isinstance(r["snippet"], str) and r["snippet"] for r in rows)
    assert all(r["date"] is None for r in rows)
    assert calls == [True, False]
