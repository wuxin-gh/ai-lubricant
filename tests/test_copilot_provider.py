import asyncio

import pytest
from fastapi import HTTPException

from providers.copilot import CopilotProvider
from providers import copilot as copilot_module


class _FakeResponse:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.payload

    async def text(self):
        return ""


class _FakeSession:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        return _FakeResponse(self.payload)


def _provider_with_oauth_token(monkeypatch, token="github-secret-token"):
    provider = CopilotProvider("copilot-auth", "")
    # 出站统一走 provider._make_session（基类工厂）；stub 该方法注入假 session，
    # 覆盖此前 stub 模块级 aiohttp.ClientSession 的方式（工厂现带 connector/url_prefix 拦截）。
    monkeypatch.setattr(
        provider,
        "_make_session",
        lambda *a, **k: _FakeSession({"access_token": token}),
    )

    async def fetch_user(github_token, domain):
        return {"login": "octocat", "email": "octocat@example.com"}

    provider._fetch_github_user = fetch_user
    return provider


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("[copilot https://api.github.com/copilot_internal/v2/token] 无 Copilot 订阅", "无 Copilot 订阅"),
        ("[copilot https://api.github.com/copilot_internal/v2/token] GitHub token 无效", "GitHub token 无效"),
    ],
)
def test_poll_device_flow_returns_terminal_error_for_copilot_auth_failure(monkeypatch, detail, expected):
    provider = _provider_with_oauth_token(monkeypatch)
    dynamic_endpoint_called = False

    async def exchange_token(github_token, domain):
        raise HTTPException(status_code=404, detail=detail)

    async def fetch_dynamic_endpoint(github_token, domain):
        nonlocal dynamic_endpoint_called
        dynamic_endpoint_called = True

    provider._exchange_copilot_token = exchange_token
    provider._fetch_dynamic_endpoint = fetch_dynamic_endpoint

    result = asyncio.run(provider.poll_device_flow({"device_code": "device-code"}))

    assert result["status"] == "error"
    assert "GitHub 授权已完成" in result["error"]
    assert expected in result["error"]
    assert "github-secret-token" not in result["error"]
    assert dynamic_endpoint_called is False


def test_poll_device_flow_retries_when_exchange_does_not_produce_token(monkeypatch):
    provider = _provider_with_oauth_token(monkeypatch)
    dynamic_endpoint_called = False

    async def exchange_token(github_token, domain):
        return None

    async def fetch_dynamic_endpoint(github_token, domain):
        nonlocal dynamic_endpoint_called
        dynamic_endpoint_called = True

    provider._exchange_copilot_token = exchange_token
    provider._fetch_dynamic_endpoint = fetch_dynamic_endpoint

    result = asyncio.run(provider.poll_device_flow({"device_code": "device-code"}))

    assert result == {"status": "pending"}
    assert dynamic_endpoint_called is False
    assert provider.github_token == ""


def test_poll_device_flow_reraises_transient_http_failure(monkeypatch):
    provider = _provider_with_oauth_token(monkeypatch)

    async def exchange_token(github_token, domain):
        raise HTTPException(status_code=503, detail="Copilot 服务暂时不可用")

    provider._exchange_copilot_token = exchange_token

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(provider.poll_device_flow({"device_code": "device-code"}))

    assert exc_info.value.status_code == 503


def test_poll_device_flow_authorizes_only_after_copilot_token_acquired(monkeypatch):
    provider = _provider_with_oauth_token(monkeypatch)

    async def exchange_token(github_token, domain):
        provider.copilot_token = "copilot-token"
        provider.copilot_token_expires_at = 123456

    async def fetch_dynamic_endpoint(github_token, domain):
        provider.dynamic_api_base = "https://api.githubcopilot.test"

    provider._exchange_copilot_token = exchange_token
    provider._fetch_dynamic_endpoint = fetch_dynamic_endpoint

    result = asyncio.run(provider.poll_device_flow({"device_code": "device-code"}))

    assert result["status"] == "authorized"
    assert result["account_data"] == {
        "github_token": "github-secret-token",
        "user_info": {"login": "octocat", "email": "octocat@example.com"},
        "github_domain": "github.com",
        "account_id": "octocat",
        "user_email": "octocat@example.com",
        "copilot_token": "copilot-token",
        "copilot_token_expires_at": 123456,
        "dynamic_api_base": "https://api.githubcopilot.test",
    }
