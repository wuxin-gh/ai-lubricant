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


def test_legacy_token_field_is_discarded_not_used_as_api_key():
    """旧账号残留的 token 字段一律丢弃，不再作为凭据；只认 api_key/key/password。

    历史上 token 可能是已过期的旧值，若继续当 API Key 用会盖掉新填的 API Key，
    上游返回 401 FAILED_TO_AUTH。"""
    provider = JiekouProvider("u", "", None, token="legacy-tok")
    assert provider.api_key == ""


def test_api_key_wins_over_legacy_token():
    """同时存在新 api_key 和残留 token 时，只用 api_key，token 被丢弃。"""
    provider = JiekouProvider("u", "", None, api_key="new-key", token="legacy-tok")
    assert provider.api_key == "new-key"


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


def test_chat_url_uses_api_highwayapi_domain_not_api_server():
    """聊天默认地址必须是 api.highwayapi.ai/openai/v1/chat/completions。

    历史上误把聊天也指到 api-server.highwayapi.ai，上游会拒绝并返回
    {"code":401,"reason":"FAILED_TO_AUTH"}。模型列表才用 api-server 域名
    （见 test_models_url_is_fixed_constant）。这条口径锁住聊天域名，防止再被改回。
    """
    from channel import Channel

    provider = _provider("tok")
    provider.attach_channel(Channel("jiekou", {
        "base_url": "https://api.highwayapi.ai/openai",
        "chat_path": "/v1/chat/completions",
        "protocol": "openai",
        "chat_protocols": [],
    }))
    assert provider._chat_url() == "https://api.highwayapi.ai/openai/v1/chat/completions"
    assert provider._chat_url().startswith("https://api.highwayapi.ai/openai")
    # 反向断言：聊天地址不能落在 model-list 域名
    assert "api-server.highwayapi.ai" not in provider._chat_url()


@pytest.mark.parametrize("bad_body", [{}, [], {"models": []}, None])
def test_fetch_models_handles_missing_models_key(monkeypatch, bad_body):
    provider = _provider("tok")
    body = json.dumps(bad_body) if bad_body is not None else "null"
    session = _FakeSession(200, body)
    monkeypatch.setattr(provider, "_make_session", lambda: session)
    assert asyncio.run(provider.fetch_upstream_model_list()) == []


def test_in_place_update_password_syncs_api_key():
    """前端只回传 password 时，热更新须同步刷新运行时 api_key（_api_key 缓存）。

    Jiekou/自定义渠道 api_key 来自 api_key/key/password 兜底并缓存在 _api_key。
    若就地更新只改 provider.password 而不重算 _api_key，运行时仍用旧凭据发请求，
    表现为「改了 API Key 但上游仍 401」（DB 已更新、内存没更新）。
    """
    import admin
    from rate_limiter import AccountClient, ProviderPool

    provider = _provider("old-key")
    client = AccountClient(provider, rpm_limit=0)
    pool = ProviderPool("jiekou", JiekouProvider)
    pool.clients = [client]

    async def _run():
        # 凭据变化会 create_task 触发重认证，需在事件循环内调用。
        admin._apply_account_update_in_place(
            pool, client, {"password": "new-key"}, rpm=0,
            rate_limit_extra={}, is_disabled=False,
        )

    asyncio.run(_run())

    assert provider.api_key == "new-key"


def test_in_place_update_new_password_wins_over_stale_api_key():
    """前端「密钥」输入框绑定的是 password，提交时会连带回传旧 api_key（表单预填的陈旧回显），
    或被 update_account 的 secret 保留逻辑补回。旧实现里 api_key 优先级最高，陈旧 api_key
    会遮蔽用户新填的 password，表现为「改了 API Key 却不生效」。就地更新须以「更新前」的
    api_key 为基准裁决：陈旧 api_key（== 旧值）忽略，采纳真正变化的 password。
    """
    import admin
    from rate_limiter import AccountClient, ProviderPool

    provider = _provider("old-key")
    client = AccountClient(provider, rpm_limit=0)
    pool = ProviderPool("jiekou", JiekouProvider)
    pool.clients = [client]

    async def _run():
        admin._apply_account_update_in_place(
            pool, client,
            # 用户改了 password，但 api_key 仍是旧值（陈旧回显）。
            {"password": "new-key", "api_key": "old-key"}, rpm=0,
            rate_limit_extra={}, is_disabled=False,
        )

    asyncio.run(_run())

    assert provider.api_key == "new-key"


def test_in_place_update_explicit_new_api_key_wins():
    """显式回传且确有变化的 api_key 优先于 password。"""
    import admin
    from rate_limiter import AccountClient, ProviderPool

    provider = _provider("old-key")
    client = AccountClient(provider, rpm_limit=0)
    pool = ProviderPool("jiekou", JiekouProvider)
    pool.clients = [client]

    async def _run():
        admin._apply_account_update_in_place(
            pool, client,
            {"password": "pw", "api_key": "brand-new-key"}, rpm=0,
            rate_limit_extra={}, is_disabled=False,
        )

    asyncio.run(_run())

    assert provider.api_key == "brand-new-key"


def test_demask_drops_stale_api_key_so_restart_uses_new_password():
    """持久化前须清掉陈旧 api_key/key，否则重启 init（api_key>key>password）会遮蔽新 password。

    这是「改了密钥、重启仍不生效」的 DB 侧根因：编辑账号新值写入 password，
    但旧 api_key 作为陈旧回显被连带回传/被 secret 保留逻辑补回，与新 password 一起落库。
    """
    import admin

    acc = {"username": "u", "password": "old-key", "api_key": "old-key"}
    data = {"password": "new-key", "api_key": "old-key"}  # 前端连带回传陈旧 api_key
    merged = dict(acc)
    merged.update(data)

    admin._demask_custom_account_credentials(JiekouProvider, acc, data, merged)

    assert "api_key" not in merged
    assert "key" not in merged
    assert merged["password"] == "new-key"


def test_demask_keeps_explicit_new_api_key():
    """确有变化的 api_key 是用户真填的新值，不能被消解。"""
    import admin

    acc = {"username": "u", "password": "old-key", "api_key": "old-key"}
    data = {"api_key": "brand-new-key"}
    merged = dict(acc)
    merged.update(data)

    admin._demask_custom_account_credentials(JiekouProvider, acc, data, merged)

    assert merged["api_key"] == "brand-new-key"


def test_demask_noop_when_password_unchanged():
    """password 没变（如只改备注）时不应动 api_key/key。"""
    import admin

    acc = {"username": "u", "password": "old-key", "api_key": "old-key"}
    data = {"price_remark": "note"}
    merged = dict(acc)
    merged.update(data)

    admin._demask_custom_account_credentials(JiekouProvider, acc, data, merged)

    assert merged["api_key"] == "old-key"
