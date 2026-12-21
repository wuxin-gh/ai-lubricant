"""渠道搜索后端（web_search）回归测试。

口径（2026-12-13 用户定：「模型增加参数来过滤是否为搜索模型」）：

1. 「搜索模型」= **模型级标记** `auto_search=true`（模型元数据，管理端可勾，
   /v1/models 也带这个字段），不是渠道级开关；
2. 渠道还必须实现 `web_search` 能力（spec 钩子），选路层
   `_provider_supports_operation` 用「方法是否 override」判；
3. **没有元数据 = 不是搜索模型**（与媒体能力「无元数据不过滤」的常规口径相反：
   搜索放过会把请求派给不会搜的模型，只能拿 chat 编造 URL —— 实测 meoo 的 auto 就是这条）。

覆盖：模型筛选、分配/释放账号、契约校验、失败聚合、operation 过滤。
"""
import asyncio
import sys
from pathlib import Path

import pytest

_proj = Path(__file__).resolve().parents[1]
if str(_proj) not in sys.path:
    sys.path.insert(0, str(_proj))
if str(_proj / "server") not in sys.path:
    sys.path.insert(0, str(_proj / "server"))


# ─────────────────────────── 模型筛选 ───────────────────────────


def test_capable_models_prefers_explicit_whitelist(monkeypatch):
    from llm.gateway import web_tools

    monkeypatch.setenv("WEB_TOOLS_SEARCH_CHANNEL_MODELS", " m-a , m-b ,, ")
    assert web_tools.settings().channel_models == ("m-a", "m-b")
    assert web_tools._search_capable_models(("m-a", "m-b")) == ["m-a", "m-b"]


def test_capable_models_scans_auto_search_metadata(monkeypatch):
    """auto_search=true 才算；false/缺键都不算（缺键走 get_model_info 的空 dict）。"""
    from llm.gateway import web_tools
    from server import rate_limiter

    class _Pool:
        @staticmethod
        def all_model_ids():
            return {"m-yes", "m-no", "m-missing"}

        @staticmethod
        def get_model_info(model_id):
            return {"m-yes": {"auto_search": True}, "m-no": {"auto_search": False}}.get(model_id, {})

    monkeypatch.setattr(rate_limiter, "ModelClientPool", _Pool)
    assert web_tools._search_capable_models(()) == ["m-yes"]


# ─────────────────────────── 分发与分配 ───────────────────────────


class _FakeAccount:
    def __init__(self):
        self.released = 0

    async def release(self):
        self.released += 1


class _FakeClient:
    def __init__(self, result=None, exc=None):
        self._result = result
        self._exc = exc
        self.calls = []

    async def web_search(self, query, count, **kwargs):
        self.calls.append((query, count, kwargs))
        if self._exc is not None:
            raise self._exc
        return self._result


def _install_pool(monkeypatch, *, models, client, account=None):
    from server import rate_limiter

    account = account or _FakeAccount()
    acquired = []

    class _Pool:
        @staticmethod
        def all_model_ids():
            return set(models)

        @staticmethod
        def get_model_info(model_id):
            return {"auto_search": True}

        @staticmethod
        async def acquire_client_with_provider(model_id, **kwargs):
            acquired.append((model_id, kwargs))
            return client, "ch-test", account

    monkeypatch.setattr(rate_limiter, "ModelClientPool", _Pool)
    return acquired, account


def test_channel_search_returns_contract_results(monkeypatch):
    from llm.gateway import web_tools

    client = _FakeClient(result=[
        {"url": "https://a", "title": "A", "snippet": "sa", "date": None},
        {"url": "", "title": "坏", "snippet": "缺 url 丢弃"},
        {"url": "https://b", "title": "B", "snippet": "sb", "summary": "sum"},
    ])
    acquired, account = _install_pool(monkeypatch, models={"m1"}, client=client)
    monkeypatch.setenv("WEB_TOOLS_SEARCH_BACKEND", "channel")

    results = asyncio.run(web_tools.search("q", 5, "ori", api_key="k1"))

    assert [r["url"] for r in results] == ["https://a", "https://b"]
    assert all("date" in r for r in results)
    assert acquired[0][0] == "m1"
    # 搜索走平台账号池：必须把 API Key 带下去，否则绕过 Key 的渠道授权。
    assert acquired[0][1]["api_key"] == "k1"
    assert acquired[0][1]["operation"] == "web_search"
    assert account.released == 1


def test_channel_search_without_model_is_actionable_503(monkeypatch):
    from llm.gateway import web_tools

    _install_pool(monkeypatch, models=set(), client=_FakeClient(result=[]))
    monkeypatch.setenv("WEB_TOOLS_SEARCH_BACKEND", "channel")

    with pytest.raises(web_tools.WebToolsError) as info:
        asyncio.run(web_tools.search("q", 5))
    assert info.value.status_code == 503
    assert info.value.code == "web_search_channel_no_model"
    assert "auto_search" in info.value.message


def test_channel_search_aggregates_failures(monkeypatch):
    """单个候选抛错不能静默返回空：要么换下一个候选，要么 502 带原因。"""
    from llm.gateway import web_tools

    client = _FakeClient(exc=RuntimeError("upstream down"))
    _install_pool(monkeypatch, models={"m1", "m2"}, client=client)
    monkeypatch.setenv("WEB_TOOLS_SEARCH_BACKEND", "channel")

    with pytest.raises(web_tools.WebToolsError) as info:
        asyncio.run(web_tools.search("q", 5))
    assert info.value.status_code == 502
    assert info.value.code == "web_search_channel_failed"
    assert "upstream down" in info.value.message


def test_channel_search_drops_contract_violations_and_fails_loud(monkeypatch):
    """候选返回了但全不合契约 → 视为失败，不返回空结果列表。"""
    from llm.gateway import web_tools

    client = _FakeClient(result=[{"title": "没有 url"}])
    _install_pool(monkeypatch, models={"m1"}, client=client)
    monkeypatch.setenv("WEB_TOOLS_SEARCH_BACKEND", "channel")

    with pytest.raises(web_tools.WebToolsError) as info:
        asyncio.run(web_tools.search("q", 5))
    assert info.value.code == "web_search_channel_failed"


# ─────────────────────────── 选路口径 ───────────────────────────


def test_web_search_operation_requires_auto_search_metadata():
    from server.rate_limiter import ModelClientPool

    assert ModelClientPool._metadata_allows_operation({}, "web_search") is False
    assert ModelClientPool._metadata_allows_operation({"auto_search": False}, "web_search") is False
    assert ModelClientPool._metadata_allows_operation({"auto_search": True}, "web_search") is True


def test_web_search_operation_is_not_modality_filtered():
    """media 的 output_modalities 过滤不能把搜索模型挡掉（它只标文本模态）。"""
    from server.rate_limiter import ModelClientPool

    metadata = {"auto_search": True, "output_modalities": ["text"]}
    assert ModelClientPool._metadata_allows_operation(metadata, "web_search") is True

def test_provider_supports_operation_only_when_hook_declared():
    """没实现 web_search 的渠道不能被选成搜索后端（presence 注入判据）。"""
    from providers.base import BaseProvider
    from providers.code_spec import build_adapter_class
    from server.rate_limiter import ModelClientPool

    class _WithHook:
        @staticmethod
        async def init_auth(p, is_check=False):
            return True

        @staticmethod
        async def web_search(p, query, count=10, **kw):
            return []

    class _WithoutHook:
        @staticmethod
        async def init_auth(p, is_check=False):
            return True

    with_hook = build_adapter_class("ch-with-search", _WithHook)
    without_hook = build_adapter_class("ch-without-search", _WithoutHook)

    assert getattr(with_hook, "web_search") is not BaseProvider.web_search
    assert getattr(without_hook, "web_search") is BaseProvider.web_search
    assert ModelClientPool._provider_supports_operation(with_hook("u", "p"), "ch", "web_search") is True
    assert ModelClientPool._provider_supports_operation(without_hook("u", "p"), "ch", "web_search") is False

