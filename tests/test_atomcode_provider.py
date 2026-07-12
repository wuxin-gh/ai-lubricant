from providers.atomcode import AtomcodeProvider, default_atomcode_config
from providers import atomcode as atomcode_module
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


class _FakeAtomcodeSession:
    """Serves GET /auth/token with a fixed payload for _exchange_token."""

    def __init__(self, token_payload, status=200):
        self._token_payload = token_payload
        self._status = status
        self.get_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.get_calls.append({"url": url, "kwargs": kwargs})
        return _FakeJsonResponse(self._token_payload, status=self._status)


def test_atomcode_provider_defaults():
    cfg = default_atomcode_config()
    assert cfg["type"] == "builtin"
    assert cfg["protocol"] == "anthropic"
    assert cfg["base_url"] == "https://coding.atomgit.com"
    assert cfg["chat_path"] == "/v1/messages"


def test_atomcode_provider_init_defaults():
    provider = AtomcodeProvider("alice", "refresh-token")
    assert provider.PROVIDER_NAME == "atomcode"
    assert provider.protocol == "anthropic"
    assert provider.base_url == "https://coding.atomgit.com"
    assert provider.chat_path == "/v1/messages"
    assert provider.refresh_token == "refresh-token"
    assert provider.is_init() is True


def test_admin_builtin_provider_metadata_for_atomcode():
    # atomcode 已从「快捷添加」下拉的内置渠道列表(_BUILTIN_PROVIDER_TYPES)中隐藏，
    # 但渠道类与默认配置仍保留，已创建的 atomcode 渠道仍可服务/编辑。
    types = admin._BUILTIN_PROVIDER_TYPES
    assert "atomcode" not in types

    cfg = admin._builtin_provider_default_config("atomcode")
    assert cfg["base_url"] == "https://llm-api.atomgit.com/v1"
    assert cfg["chat_protocols"][0]["protocol"] == "openai"
    assert cfg["chat_protocols"][0]["path"] == "/chat/completions"

    cls = admin._get_provider_class("atomcode")
    assert cls is AtomcodeProvider


def test_exchange_token_populates_user_login_from_atomgit_username(monkeypatch):
    """授权 token 交换后，AtomGit 登录名应落到 user_login，而非用 account_id 当展示名。"""
    token_payload = {
        "access_token": "atk-123",
        "refresh_token": "rtk-456",
        "expires_in": 3600,
        "user": {
            "id": "664ff406d169394ade547790",
            "username": "zigbeeeeee",
            "name": "Zig Bee",
            "email": "zigbeeeeee@noreply.gitcode.com",
        },
    }
    monkeypatch.setattr(
        atomcode_module.aiohttp,
        "ClientSession",
        lambda: _FakeAtomcodeSession(token_payload),
    )

    provider = AtomcodeProvider("", "old-refresh")
    import asyncio
    result = asyncio.run(provider._exchange_token("state-abc"))

    assert result is not None
    assert provider.access_token == "atk-123"
    assert provider.refresh_token == "rtk-456"
    assert provider.account_id == "664ff406d169394ade547790"
    # 关键：登录名取自 user.username，与 account_id(user.id) 区分
    assert provider.user_login == "zigbeeeeee"
    assert provider.user_email == "zigbeeeeee@noreply.gitcode.com"
    assert provider.user_name == "Zig Bee"


def test_upsert_account_prefers_user_name_over_account_id():
    """device-code 落库兜底：没有 username 时优先 user_name，而非 account_id。"""
    cfg = {"accounts": []}
    incoming = {
        "account_id": "664ff406d169394ade547790",
        "user_name": "Zig Bee",
        "user_email": "zigbeeeeee@noreply.gitcode.com",
        "refresh_token": "rtk-456",
        "access_token": "atk-123",
    }
    account, old = admin._upsert_account_in_config(cfg, incoming)
    assert old is None
    assert account["username"] == "Zig Bee"
    assert account["account_id"] == "664ff406d169394ade547790"
    assert cfg["accounts"][0]["username"] == "Zig Bee"


def test_upsert_account_uses_explicit_username_first():
    """provider 已显式给出 username（AtomGit 登录名）时，直接采用，不退回 account_id。"""
    cfg = {"accounts": []}
    incoming = {
        "username": "zigbeeeeee",
        "account_id": "664ff406d169394ade547790",
        "user_name": "Zig Bee",
        "refresh_token": "rtk-456",
    }
    account, old = admin._upsert_account_in_config(cfg, incoming)
    assert account["username"] == "zigbeeeeee"
    assert account["account_id"] == "664ff406d169394ade547790"


# ==================== check_auth 本地凭据判断（不刷新、不探测网络） ====================


def test_check_auth_returns_true_when_refresh_token_exists(monkeypatch):
    """有 refresh_token 即表示已授权；check_auth 不发网络请求、不刷新。"""
    calls = {"session": 0}
    monkeypatch.setattr(atomcode_module.aiohttp, "ClientSession", lambda *a, **kw: calls.__setitem__("session", calls["session"] + 1))

    provider = AtomcodeProvider("zig", "rtk-old", access_token="")
    import asyncio
    assert asyncio.run(provider.check_auth()) is True
    assert calls["session"] == 0


def test_check_auth_returns_true_for_unexpired_access_token_without_refresh(monkeypatch):
    """只有 access_token 且未过期时，也视为已授权。"""
    calls = {"session": 0}
    monkeypatch.setattr(atomcode_module.aiohttp, "ClientSession", lambda *a, **kw: calls.__setitem__("session", calls["session"] + 1))

    provider = AtomcodeProvider("zig", "", access_token="atk")
    provider.refresh_token = ""
    provider.access_token_expires_at_ms = 9999999999999
    import asyncio
    assert asyncio.run(provider.check_auth()) is True
    assert calls["session"] == 0


def test_check_auth_returns_false_without_credentials(monkeypatch):
    """无 refresh_token/access_token 时未授权，且不发任何请求。"""
    calls = {"session": 0}
    monkeypatch.setattr(atomcode_module.aiohttp, "ClientSession", lambda *a, **kw: calls.__setitem__("session", calls["session"] + 1))

    provider = AtomcodeProvider("zig", "", access_token="")
    provider.refresh_token = ""
    import asyncio
    assert asyncio.run(provider.check_auth()) is False
    assert calls["session"] == 0


def test_check_auth_returns_false_for_expired_access_token_without_refresh_token(monkeypatch):
    """只有已过期 access_token、无 refresh_token 时未授权。"""
    provider = AtomcodeProvider("zig", "", access_token="atk")
    provider.refresh_token = ""
    provider.access_token_expires_at_ms = 1
    import asyncio
    assert asyncio.run(provider.check_auth()) is False


class _ProbeResp:
    def __init__(self, status=200):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return {"data": []}

    async def text(self):
        return "{}"


# ==================== 非流式请求 401 刷新重试 ====================


class _ChatResp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload or {}
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload)


class _ChatSession:
    """非流式聊天 fake：POST /v1/messages 按 chat_states 顺序返回；POST /oauth/refresh 返回新 token。"""

    def __init__(self, chat_states, refresh_payload=None):
        self.chat_states = list(chat_states)
        self.chat_calls = 0
        self.refresh_calls = 0
        self.refresh_payload = refresh_payload or {
            "access_token": "atk-new",
            "refresh_token": "rtk-new",
            "expires_in": 3600,
            "user": {"id": "u1", "username": "zig"},
        }

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        if "/v1/messages" in url:
            self.chat_calls += 1
            idx = min(self.chat_calls - 1, len(self.chat_states) - 1)
            status = self.chat_states[idx]
            if status == 200:
                return _ChatResp(status=200, payload={
                    "id": "msg_1",
                    "content": [{"type": "text", "text": "hi"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                })
            return _ChatResp(status=status, payload={"error": f"http_{status}"})
        # /oauth/refresh
        self.refresh_calls += 1
        return _ChatResp(status=200, payload=self.refresh_payload)


def test_non_stream_chat_retries_once_on_401(monkeypatch):
    """非流式请求遇 401 → 刷新一次 → 重试成功。"""
    import asyncio

    session = _ChatSession(chat_states=[401, 200])
    monkeypatch.setattr(atomcode_module.aiohttp, "ClientSession", lambda *a, **kw: session)

    provider = AtomcodeProvider("zig", "rtk", access_token="atk-stale")
    # 跳过请求前 _ensure_access_token 的刷新
    provider.access_token_expires_at_ms = 9999999999999

    result = asyncio.run(provider._do_non_stream_chat("claude-3", [{"role": "user", "content": "hi"}]))
    assert result["choices"][0]["message"]["content"] == "hi"
    assert session.refresh_calls == 1  # 刷新被调一次
    assert session.chat_calls == 2     # 重试一次


def test_non_stream_chat_no_retry_on_500(monkeypatch):
    """500 不触发刷新重试，直接抛。"""
    import asyncio
    from fastapi import HTTPException

    session = _ChatSession(chat_states=[500])
    monkeypatch.setattr(atomcode_module.aiohttp, "ClientSession", lambda *a, **kw: session)

    provider = AtomcodeProvider("zig", "rtk", access_token="atk")
    provider.access_token_expires_at_ms = 9999999999999

    with pytest.raises(HTTPException):
        asyncio.run(provider._do_non_stream_chat("claude-3", [{"role": "user", "content": "hi"}]))
    assert session.refresh_calls == 0


# ==================== 定时刷新 ====================


def test_seconds_until_next_10am_positive_and_bounded():
    """距下一个 10:00 的秒数在 (0, 36h] 范围内。"""
    from admin import _seconds_until_next_10am
    secs = _seconds_until_next_10am()
    assert 0 < secs <= 36 * 3600


def test_get_provider_class_identifies_atomcode():
    """atomcode 渠道（type=atomcode）能被 _get_provider_class 识别为 AtomcodeProvider。"""
    cls = admin._get_provider_class("atomcode-atomgit", {"type": "atomcode"})
    assert cls is admin.AtomcodeProvider


def test_refresh_one_atomcode_account_skips_non_atomcode(monkeypatch):
    """非 atomcode 渠道的账号不会被定时刷新。"""
    import asyncio

    called = {"n": 0}

    async def _fake_refresh(self, account, cfg=None):
        called["n"] += 1
        return {"refresh_token": "x"}

    monkeypatch.setattr(admin.AtomcodeProvider, "refresh_account_auth", _fake_refresh)
    # custom 渠道
    cfg = {"type": "custom", "accounts": [{"username": "u1", "switch": True}]}
    ok = asyncio.run(admin._refresh_one_atomcode_account("custom-chan", cfg, cfg["accounts"][0], 0))
    assert ok is False
    assert called["n"] == 0


def test_update_account_preserves_existing_secret_tokens(monkeypatch):
    """编辑账号表单不回传 secret 字段时，不能清空 OAuth token。"""
    import asyncio

    cfg = {
        "type": "atomcode",
        "accounts": [{
            "username": "zig",
            "switch": True,
            "refresh_token": "rt-old",
            "access_token": "at-old",
            "access_token_expires_at_ms": 123456,
            "rpm_limit": 1,
        }],
    }
    written = {}

    async def fake_require_admin(token):
        return "admin-token"

    async def fake_read_provider_config(name):
        return cfg

    # 账号更新现在走单账号窄写 _persist_account（只 UPSERT 该账号行 + 广播），
    # 不再整份重写渠道配置。
    async def fake_persist_account(name, account):
        written["name"] = name
        written["account"] = account

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin, "_read_provider_config", fake_read_provider_config)
    monkeypatch.setattr(admin, "_persist_account", fake_persist_account)
    monkeypatch.setattr(admin, "_read_proxies", lambda: [])
    monkeypatch.setattr(admin, "_reload_account_into_pool", lambda *a, **k: None)
    monkeypatch.setattr(admin, "_provider_rpm", lambda cfg: 0)
    monkeypatch.setattr(admin, "_provider_extra", lambda name, cfg: {})

    # 模拟前端只提交可见字段，没有提交 token/secret 字段。
    asyncio.run(admin.update_account("atomcode-atomgit", "zig", {
        "username": "zig",
        "switch": True,
        "rpm_limit": 9,
    }, token="Bearer admin"))

    updated = written["account"]
    assert updated["rpm_limit"] == 9
    assert updated["refresh_token"] == "rt-old"
    assert updated["access_token"] == "at-old"
    assert updated["access_token_expires_at_ms"] == 123456