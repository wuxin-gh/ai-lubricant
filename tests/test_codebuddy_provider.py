from providers.codebuddy import CodeBuddyProvider, default_codebuddy_config, CODEBUDDY_BASE_URL, CODEBUDDY_CHAT_PATH
from providers import codebuddy as codebuddy_module
import admin
import json
import os
import sys
import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)


class _FakeJsonResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class _FakeCodeBuddySession:
    """Serves POST/GET responses for auth endpoints."""

    def __init__(self, post_payload=None, get_payload=None, post_status=200, get_status=200):
        self._post_payload = post_payload
        self._get_payload = get_payload
        self._post_status = post_status
        self._get_status = get_status
        self.post_calls = []
        self.get_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        self.post_calls.append({"url": url, "kwargs": kwargs})
        return _FakeJsonResponse(self._post_payload, status=self._post_status)

    def get(self, url, **kwargs):
        self.get_calls.append({"url": url, "kwargs": kwargs})
        return _FakeJsonResponse(self._get_payload, status=self._get_status)


def test_codebuddy_provider_defaults():
    cfg = default_codebuddy_config()
    assert cfg["type"] == "builtin"
    assert cfg["builtin_type"] == "codebuddy"
    assert cfg["protocol"] == "openai"
    assert cfg["base_url"] == CODEBUDDY_BASE_URL
    assert cfg["chat_path"] == CODEBUDDY_CHAT_PATH
    assert cfg["models_path"] == "/plugin/v1/models"
    assert cfg["supports_stream"] is True


def test_codebuddy_provider_init_defaults():
    provider = CodeBuddyProvider("alice", "refresh-token")
    assert provider.PROVIDER_NAME == "codebuddy"
    assert provider.protocol == "openai"
    assert provider.base_url == CODEBUDDY_BASE_URL
    assert provider.chat_path == CODEBUDDY_CHAT_PATH
    assert provider.refresh_token == "refresh-token"
    assert provider.is_init() is True


def test_admin_builtin_provider_metadata_for_codebuddy():
    types = admin._BUILTIN_PROVIDER_TYPES
    assert "codebuddy" in types
    assert types["codebuddy"]["remark"] == "CodeBuddy (Tencent)"

    cfg = admin._builtin_provider_default_config("codebuddy")
    assert cfg["protocol"] == "openai"
    assert cfg["base_url"] == CODEBUDDY_BASE_URL
    assert cfg["builtin_type"] == "codebuddy"

    cls = admin._get_provider_class("codebuddy")
    assert cls is CodeBuddyProvider
    # 通过 builtin_type 也能命中
    assert admin._get_provider_class("whatever", {"builtin_type": "codebuddy"}) is CodeBuddyProvider


def test_chat_url_uses_v2_chat_completions():
    provider = CodeBuddyProvider("alice", "rtk")
    assert provider._chat_url() == f"{CODEBUDDY_BASE_URL}{CODEBUDDY_CHAT_PATH}"


def test_legacy_plugin_chat_path_is_corrected():
    provider = CodeBuddyProvider("alice", "rtk", chat_path="/plugin/chat/completions")
    assert provider.chat_path == CODEBUDDY_CHAT_PATH
    assert provider._chat_url() == "https://www.codebuddy.cn/v2/chat/completions"


def test_headers_inject_bearer_and_urlencoded_user_id():
    """_headers 应注入 Authorization: Bearer <access_token> 和 URL 编码的 X-User-Id。"""
    provider = CodeBuddyProvider("alice", "rtk", access_token="atk-123", user_login="alice@example.com")
    headers = provider._headers()
    assert headers["Authorization"] == "Bearer atk-123"
    # @ 需被 URL 编码为 %40
    assert headers["X-User-Id"] == "alice%40example.com"
    assert headers["User-Agent"] == "codebuddy"


def test_headers_falls_back_to_account_id_when_no_login():
    provider = CodeBuddyProvider("", "rtk", access_token="atk", account_id="acc-1")
    headers = provider._headers()
    assert headers["X-User-Id"] == "acc-1"


def test_refresh_access_token_updates_state(monkeypatch):
    """刷新返回新 access_token，过期时间更新；refresh_token 不轮换时不触发落库。"""
    # 真实信封：{code,msg,data:{data:{accessToken,refreshToken,expiresIn}}}
    payload = {
        "code": 0,
        "msg": "OK",
        "data": {"data": {"accessToken": "atk-new", "refreshToken": "rtk-same", "expiresIn": 7200}},
    }
    monkeypatch.setattr(
        codebuddy_module.aiohttp,
        "ClientSession",
        lambda: _FakeCodeBuddySession(payload),
    )

    provider = CodeBuddyProvider("alice", "rtk-same")
    import asyncio
    asyncio.run(provider._refresh_access_token())

    assert provider.access_token == "atk-new"
    assert provider.refresh_token == "rtk-same"  # 未轮换
    assert provider.access_token_expires_at_ms > 0


def test_refresh_access_token_rotates_refresh_token_and_persists(monkeypatch):
    """refresh_token 轮换时应触发 _persist_refresh_token（此处 mock 避免真实写库）。"""
    payload = {
        "code": 0,
        "msg": "OK",
        "data": {"data": {"accessToken": "atk-new", "refreshToken": "rtk-rotated", "expiresIn": 3600}},
    }
    monkeypatch.setattr(
        codebuddy_module.aiohttp,
        "ClientSession",
        lambda: _FakeCodeBuddySession(payload),
    )

    provider = CodeBuddyProvider("alice", "rtk-old")
    persisted = {"called": False}

    async def _fake_persist():
        persisted["called"] = True

    provider._persist_refresh_token = _fake_persist

    import asyncio
    asyncio.run(provider._refresh_access_token())

    assert provider.access_token == "atk-new"
    assert provider.refresh_token == "rtk-rotated"
    assert persisted["called"] is True


def test_refresh_sends_correct_headers(monkeypatch):
    """刷新请求应带 X-Refresh-Token + X-Auth-Refresh-Source: plugin。"""
    payload = {"data": {"data": {"accessToken": "atk", "refreshToken": "rtk", "expiresIn": 3600}}}
    session = _FakeCodeBuddySession(payload)
    monkeypatch.setattr(codebuddy_module.aiohttp, "ClientSession", lambda: session)

    provider = CodeBuddyProvider("alice", "rtk-secret")
    import asyncio
    asyncio.run(provider._refresh_access_token())

    assert len(session.post_calls) == 1
    headers = session.post_calls[0]["kwargs"]["headers"]
    assert headers["X-Refresh-Token"] == "rtk-secret"
    assert headers["X-Auth-Refresh-Source"] == "plugin"


def test_fetch_models_uses_builtin_without_upstream_probe():
    """CodeBuddy 模型来自内置 product.json 表，不探测未确认的上游 models 路径。"""
    provider = CodeBuddyProvider("alice", "")

    async def _boom():
        raise AssertionError("fetch_upstream_model_list should not refresh token or call upstream")

    provider._ensure_access_token = _boom

    import asyncio
    models = asyncio.run(provider.fetch_upstream_model_list())
    ids = [m["id"] for m in models]
    assert "default-model" in ids
    assert "gpt-5.5" in ids
    assert all(m["owned_by"] == "codebuddy" for m in models)


def test_account_schema_has_manual_and_device_code():
    schema = CodeBuddyProvider.account_schema()
    assert "manual_form" in schema["add_methods"]
    assert "device_code" in schema["add_methods"]
    keys = {f["key"] for f in schema["fields"]}
    assert {"refresh_token", "access_token", "user_login", "account_id"} <= keys


def test_begin_device_flow_reads_authUrl_and_state(monkeypatch):
    """begin_device_flow 应从 {data:{data:{state,authUrl}}} 读出 authUrl（camelCase）。"""
    payload = {
        "code": 0,
        "msg": "OK",
        "data": {"data": {"state": "st-123", "authUrl": "https://www.codebuddy.ai/login?platform=codebuddy&state=st-123"}},
    }
    session = _FakeCodeBuddySession(post_payload=payload)
    monkeypatch.setattr(codebuddy_module.aiohttp, "ClientSession", lambda: session)

    provider = CodeBuddyProvider("alice", "")
    import asyncio
    result = asyncio.run(provider.begin_device_flow())

    assert result["task_type"] == "device_code"
    assert result["auth_url"].startswith("https://www.codebuddy.ai/login")
    assert result["poll_params"]["state"] == "st-123"
    # 请求头带 X-No-* 全套
    headers = session.post_calls[0]["kwargs"]["headers"]
    assert headers["X-No-Authorization"] == "true"
    assert headers["X-No-Enterprise-Id"] == "true"
    assert headers["X-No-Department-Info"] == "true"


def test_poll_device_flow_pending_when_no_token(monkeypatch):
    """未完成授权（code=11217 无 data）应返回 pending。"""
    payload = {"code": 11217, "msg": "11217:login ing...", "requestId": "x"}
    session = _FakeCodeBuddySession(get_payload=payload)
    monkeypatch.setattr(codebuddy_module.aiohttp, "ClientSession", lambda: session)

    provider = CodeBuddyProvider("alice", "")
    import asyncio
    result = asyncio.run(provider.poll_device_flow({"state": "st-123"}))
    assert result["status"] == "pending"


def test_poll_device_flow_authorized_returns_tokens(monkeypatch):
    """完成授权时返回 authorized + account_data，并填充 access_token。"""
    token_payload = {
        "code": 0,
        "msg": "OK",
        "data": {"data": {"accessToken": "atk-xyz", "refreshToken": "rtk-xyz", "expiresIn": 3600}},
    }
    session = _FakeCodeBuddySession(get_payload=token_payload)
    monkeypatch.setattr(codebuddy_module.aiohttp, "ClientSession", lambda: session)

    provider = CodeBuddyProvider("alice", "")
    # 跳过 _fetch_login_account 的网络调用
    provider._fetch_login_account = lambda state: _async_noop()

    import asyncio
    result = asyncio.run(provider.poll_device_flow({"state": "st-123"}))
    assert result["status"] == "authorized"
    assert provider.access_token == "atk-xyz"
    assert provider.refresh_token == "rtk-xyz"
    assert result["account_data"]["access_token"] == "atk-xyz"


async def _async_noop():
    return None


def test_fetch_models_calls_enterprise_config_endpoint(monkeypatch):
    """有 enterprise_id 时应调 /console/enterprises/{id}/config/models 并映射模型。"""
    models_payload = {
        "code": 0,
        "msg": "OK",
        "data": {"data": [
            {"id": "gpt-5.5", "name": "GPT-5.5", "maxInputTokens": 1000000, "maxOutputTokens": 72000, "supportsImages": True, "supportsToolCall": True, "supportsReasoning": True},
            {"id": "glm-5.0", "name": "GLM-5.0", "maxInputTokens": 200000, "maxOutputTokens": 48000, "supportsImages": False, "supportsToolCall": True, "supportsReasoning": True},
        ]},
    }
    session = _FakeCodeBuddySession(get_payload=models_payload)
    monkeypatch.setattr(codebuddy_module.aiohttp, "ClientSession", lambda: session)

    provider = CodeBuddyProvider("alice", "rtk", access_token="atk", enterprise_id="ent-123")
    # 跳过 token 刷新
    provider._ensure_access_token = lambda: _async_noop()

    import asyncio
    models = asyncio.run(provider.fetch_upstream_model_list())
    ids = [m["id"] for m in models]
    assert "gpt-5.5" in ids and "glm-5.0" in ids
    gpt = next(m for m in models if m["id"] == "gpt-5.5")
    assert gpt["max_input_tokens"] == 1000000
    assert gpt["supports_images"] is True
    assert gpt["owned_by"] == "codebuddy"
    # URL 含 enterprise_id
    assert session.get_calls and "ent-123" in session.get_calls[0]["url"]


def test_fetch_models_falls_back_without_enterprise_id():
    """无 enterprise_id 时退回内置模型表，不调上游。"""
    provider = CodeBuddyProvider("alice", "rtk", access_token="atk")
    provider._ensure_access_token = lambda: _async_noop()  # 不应被调用
    import asyncio
    models = asyncio.run(provider.fetch_upstream_model_list())
    assert any(m["id"] == "default-model" for m in models)


