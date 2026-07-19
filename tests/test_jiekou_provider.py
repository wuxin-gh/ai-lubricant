"""Jiekou 渠道单元测试。

Jiekou 继承 CustomProvider：聊天走标准自定义渠道流程，不再有独立的登录/聊天实现。
这里只测唯一保留的 Jiekou 专属逻辑：上游模型列表接口固定不变，不读前端 models_path，
鉴权用 API Key（Bearer），与自定义渠道口径一致。
"""
import asyncio
import json

import pytest

from providers.custom import CustomProvider
from providers.jiekou import JiekouProvider


class _FakeResponse:
    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body
        self.last_url = None
        self.last_headers = None
        self.last_proxy = "UNSET"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None, proxy=None, **kwargs):
        self.last_url = url
        self.last_headers = headers or {}
        self.last_proxy = proxy
        return _FakeResponse(self.status, self._body)


def _provider(api_key: str = "tok", **kwargs) -> JiekouProvider:
    # 不带 password 也应能用 token/api_key 初始化；运行态 base_url 仍沿用自定义渠道配置。
    kwargs.setdefault("api_key", api_key)
    kwargs.setdefault("base_url", "https://api-server.highwayapi.ai")
    proxy = kwargs.pop("proxy", None)
    return JiekouProvider("u", "", proxy, **kwargs)


def test_inherits_custom_provider():
    assert issubclass(JiekouProvider, CustomProvider)
    assert JiekouProvider.PROVIDER_NAME == "jiekou"


def test_token_field_treated_as_api_key():
    """旧账号存在 token 字段，应被当作 API Key 使用。"""
    provider = JiekouProvider("u", "", None, token="legacy-tok")
    assert provider.api_key == "legacy-tok"


def test_password_treated_as_api_key():
    provider = JiekouProvider("u", "pw-tok", None)
    assert provider.api_key == "pw-tok"


def test_models_url_is_fixed_constant():
    assert JiekouProvider.MODELS_URL == "https://api-server.highwayapi.ai/v1/free-trial/models"


def test_fetch_models_uses_fixed_endpoint_ignoring_models_path(monkeypatch):
    """前端配置的 models_path 不生效：始终走固定的 free-trial/models 接口。"""
    provider = _provider("tok")
    # 渠道里塞一个误导性的 models_path，确认不被使用。
    provider.attach_channel(type("C", (), {"models_path": "https://evil.example/v1/models"})())
    session = _FakeSession(200, json.dumps({
        "models": [
            {"modelId": "gpt-4o", "hasQuota": True, "rpmLimit": 60},
            {"modelId": "claude-3", "hasQuota": False, "rpmLimit": 0},
        ]
    }))
    monkeypatch.setattr(provider, "_make_session", lambda: session)

    models = asyncio.run(provider.fetch_upstream_model_list())

    assert session.last_url == "https://api-server.highwayapi.ai/v1/free-trial/models"
    assert session.last_headers.get("Authorization") == "Bearer tok"
    assert len(models) == 2
    assert models[0]["id"] == "gpt-4o"
    assert models[0]["owned_by"] == "jiekou"
    assert models[0]["object"] == "model"
    assert models[0]["has_quota"] is True
    assert models[0]["rpm_limit"] == 60
    assert models[1]["id"] == "claude-3"
    assert models[1]["has_quota"] is False


def test_fetch_models_skips_items_without_model_id(monkeypatch):
    provider = _provider("tok")
    session = _FakeSession(200, json.dumps({
        "models": [
            {"modelId": "keep"},
            {"noModelId": True},
            "plain-string",
            {"modelId": "also-keep", "quotaResetAt": "2026-01-01T00:00:00Z"},
        ]
    }))
    monkeypatch.setattr(provider, "_make_session", lambda: session)

    models = asyncio.run(provider.fetch_upstream_model_list())

    ids = [m["id"] for m in models]
    assert ids == ["keep", "also-keep"]
    assert models[1]["quota_reset_at"] == "2026-01-01T00:00:00Z"


def test_fetch_models_without_api_key_returns_empty():
    provider = JiekouProvider("u", "", None)
    assert asyncio.run(provider.fetch_upstream_model_list()) == []
    assert provider._last_fetch_models_error == "api_key 未配置"


def test_fetch_models_non_200_returns_empty(monkeypatch):
    provider = _provider("tok")
    session = _FakeSession(401, "nope")
    monkeypatch.setattr(provider, "_make_session", lambda: session)

    models = asyncio.run(provider.fetch_upstream_model_list())

    assert models == []
    assert "HTTP 401" in provider._last_fetch_models_error


def test_fetch_models_invalid_json_returns_empty(monkeypatch):
    provider = _provider("tok")
    session = _FakeSession(200, "not-json")
    monkeypatch.setattr(provider, "_make_session", lambda: session)

    assert asyncio.run(provider.fetch_upstream_model_list()) == []
    assert "非 JSON" in provider._last_fetch_models_error


def test_fetch_models_network_exception_returns_empty(monkeypatch):
    provider = _provider("tok")

    class _BoomSession:
        async def __aenter__(self):
            raise OSError("boom")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(provider, "_make_session", lambda: _BoomSession())

    assert asyncio.run(provider.fetch_upstream_model_list()) == []
    assert provider._last_fetch_models_error


def test_fetch_models_uses_proxy(monkeypatch):
    provider = _provider("tok", proxy="http://proxy:8080")
    session = _FakeSession(200, json.dumps({"models": [{"modelId": "m1"}]}))
    monkeypatch.setattr(provider, "_make_session", lambda: session)

    asyncio.run(provider.fetch_upstream_model_list())

    assert session.last_proxy == "http://proxy:8080"


def test_is_init_requires_api_key():
    assert JiekouProvider("u", "", None).is_init() is False
    assert _provider("tok").is_init() is True


@pytest.mark.parametrize("bad_body", [{}, [], {"models": []}, None])
def test_fetch_models_handles_missing_models_key(monkeypatch, bad_body):
    provider = _provider("tok")
    body = json.dumps(bad_body) if bad_body is not None else "null"
    session = _FakeSession(200, body)
    monkeypatch.setattr(provider, "_make_session", lambda: session)
    assert asyncio.run(provider.fetch_upstream_model_list()) == []
