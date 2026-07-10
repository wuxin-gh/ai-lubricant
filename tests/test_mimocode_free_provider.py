import base64
import json
import platform
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from providers import MimoCodeFreeProvider as ExportedProvider
from providers.mimocode_free import MimoCodeFreeProvider
from rd import JdbcClient


def test_provider_exported():
    assert ExportedProvider is not None
    assert ExportedProvider.PROVIDER_NAME == "mimocode-free"



def _build_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}."



def test_provider_has_correct_constants():
    assert MimoCodeFreeProvider.PROVIDER_NAME == "mimocode-free"
    assert MimoCodeFreeProvider.BASE_URL == "https://api.xiaomimimo.com"
    assert MimoCodeFreeProvider._default_auto_update_models is False
    assert MimoCodeFreeProvider.SUPPORTED_MODELS == ["mimo-auto"]


def test_fingerprint_is_deterministic_for_same_username(monkeypatch):
    monkeypatch.setattr(platform, "node", lambda: "host")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("USERNAME", "alice")

    p1 = MimoCodeFreeProvider("alice", "")
    p2 = MimoCodeFreeProvider("alice", "")
    assert p1._generate_fingerprint() == p2._generate_fingerprint()


def test_fingerprint_changes_with_different_username(monkeypatch):
    monkeypatch.setattr(platform, "node", lambda: "host")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("USERNAME", "alice")
    p1 = MimoCodeFreeProvider("alice", "")
    fp1 = p1._generate_fingerprint()

    monkeypatch.setenv("USERNAME", "bob")
    p2 = MimoCodeFreeProvider("bob", "")
    fp2 = p2._generate_fingerprint()
    assert fp1 != fp2


def test_device_id_overrides_fingerprint():
    provider = MimoCodeFreeProvider("alice", "", device_id="fixed-device")
    assert provider._generate_fingerprint() == "fixed-device"


@pytest.mark.asyncio
async def test_parse_jwt_exp(monkeypatch):
    now = int(time.time())
    provider = MimoCodeFreeProvider("alice", "")
    jwt = _build_jwt({"exp": now + 3600})
    assert provider._parse_jwt_exp(jwt) == now + 3600


def test_parse_jwt_exp_without_exp_raises():
    provider = MimoCodeFreeProvider("alice", "")
    jwt = _build_jwt({"sub": "test"})
    with pytest.raises(HTTPException) as exc:
        provider._parse_jwt_exp(jwt)
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_get_jwt_from_redis_skips_bootstrap(monkeypatch):
    provider = MimoCodeFreeProvider("alice", "", device_id="dev1")

    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=b"cached_jwt")
    monkeypatch.setattr(JdbcClient, "redis", redis_mock)

    with patch.object(provider, "_bootstrap_jwt", new=AsyncMock()) as bootstrap:
        jwt = await provider._get_jwt()
    assert jwt == "cached_jwt"
    assert redis_mock.get.call_args[0][0] == "mimocode-free:jwt:dev1"
    bootstrap.assert_not_called()


@pytest.mark.asyncio
async def test_get_jwt_fetches_and_caches_when_missing(monkeypatch):
    provider = MimoCodeFreeProvider("alice", "", device_id="dev2")
    now = int(time.time())
    jwt = _build_jwt({"exp": now + 3600})

    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=None)
    redis_mock.set = AsyncMock()
    monkeypatch.setattr(JdbcClient, "redis", redis_mock)

    with patch.object(provider, "_bootstrap_jwt", new=AsyncMock(return_value=jwt)) as bootstrap:
        result = await provider._get_jwt()

    assert result == jwt
    bootstrap.assert_called_once()
    redis_mock.set.assert_called_once()
    call_args = redis_mock.set.call_args
    assert call_args[0][0] == "mimocode-free:jwt:dev2"
    assert call_args[0][1] == jwt
    ttl = call_args.kwargs.get("ex", call_args[1].get("ex", 0))
    assert 3500 < ttl <= 3600


@pytest.mark.asyncio
async def test_init_auth_caches_jwt(monkeypatch):
    provider = MimoCodeFreeProvider("alice", "", device_id="dev6")
    jwt = _build_jwt({"exp": int(time.time()) + 3600})

    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=None)
    redis_mock.set = AsyncMock()
    monkeypatch.setattr(JdbcClient, "redis", redis_mock)

    with patch.object(provider, "_bootstrap_jwt", new=AsyncMock(return_value=jwt)):
        assert await provider.init_auth() is True


def test_is_init_always_true():
    provider = MimoCodeFreeProvider("alice", "")
    assert provider.is_init() is True


@pytest.mark.asyncio
async def test_check_auth_returns_true():
    provider = MimoCodeFreeProvider("alice", "")
    assert await provider.check_auth() is True


@pytest.mark.asyncio
async def test_fetch_model_list():
    provider = MimoCodeFreeProvider("alice", "")
    models = await provider.fetch_upstream_model_list()
    assert len(models) == 1
    assert models[0]["id"] == "mimo-auto"
    assert models[0]["owned_by"] == "mimocode-free"


@pytest.mark.asyncio
async def test_bootstrap_jwt_success():
    provider = MimoCodeFreeProvider("alice", "", device_id="dev3")
    jwt = _build_jwt({"exp": int(time.time()) + 3600})

    response = MagicMock()
    response.status = 200
    response.text = AsyncMock(return_value=json.dumps({"jwt": jwt}))

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.post = MagicMock(return_value=MagicMock(
        __aenter__=AsyncMock(return_value=response),
        __aexit__=AsyncMock(return_value=False),
    ))

    with patch("aiohttp.ClientSession", return_value=session):
        result = await provider._bootstrap_jwt()
    assert result == jwt


@pytest.mark.asyncio
async def test_bootstrap_jwt_non_2xx_raises():
    provider = MimoCodeFreeProvider("alice", "", device_id="dev4")

    response = MagicMock()
    response.status = 429
    response.text = AsyncMock(return_value='{"error":"rate limited"}')

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.post = MagicMock(return_value=MagicMock(
        __aenter__=AsyncMock(return_value=response),
        __aexit__=AsyncMock(return_value=False),
    ))

    with patch("aiohttp.ClientSession", return_value=session):
        with pytest.raises(HTTPException) as exc:
            await provider._bootstrap_jwt()
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_bootstrap_jwt_missing_field_raises():
    provider = MimoCodeFreeProvider("alice", "", device_id="dev5")

    response = MagicMock()
    response.status = 200
    response.text = AsyncMock(return_value=json.dumps({}))

    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.post = MagicMock(return_value=MagicMock(
        __aenter__=AsyncMock(return_value=response),
        __aexit__=AsyncMock(return_value=False),
    ))

    with patch("aiohttp.ClientSession", return_value=session):
        with pytest.raises(HTTPException) as exc:
            await provider._bootstrap_jwt()
    assert exc.value.status_code == 502


def test_ensure_system_message_inserts_when_first_not_system():
    provider = MimoCodeFreeProvider("alice", "")
    messages = [{"role": "user", "content": "hello"}]
    result = provider._ensure_system_message(messages)
    assert result[0]["role"] == "system"
    assert result[0]["content"] == provider.DEFAULT_SYSTEM_PROMPT
    assert result[1:] == messages


def test_ensure_system_message_keeps_existing_system_at_first():
    provider = MimoCodeFreeProvider("alice", "")
    messages = [{"role": "system", "content": "custom"}, {"role": "user", "content": "hello"}]
    result = provider._ensure_system_message(messages)
    assert result == messages


def test_ensure_system_message_empty_list():
    provider = MimoCodeFreeProvider("alice", "")
    result = provider._ensure_system_message([])
    assert len(result) == 1
    assert result[0]["role"] == "system"



@pytest.mark.asyncio
async def test_stream_chat_parses_reasoning_and_content(monkeypatch):
    provider = MimoCodeFreeProvider("alice", "", device_id="dev7")
    jwt = _build_jwt({"exp": int(time.time()) + 3600})

    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=jwt.encode())
    monkeypatch.setattr(JdbcClient, "redis", redis_mock)

    sse_events = [
        'data: {"id":"c1","choices":[{"delta":{"reasoning_content":"think"}}]}\n\n',
        'data: {"id":"c1","choices":[{"delta":{"content":"hello"}}]}\n\n',
        'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n',
    ]

    async def mock_send_sse(*args, **kwargs):
        for event in sse_events:
            yield event

    with patch.object(provider, "send_sse_request", side_effect=mock_send_sse):
        chunks = []
        async for chunk in provider._do_stream_chat("mimo-auto", [{"role": "user", "content": "hi"}]):
            chunks.append(chunk)

    assert chunks[0] == {}
    assert chunks[1] == {"thinking": "think", "content": "", "tool_calls": []}
    assert chunks[2] == {"content": "hello", "thinking": "", "tool_calls": []}
    assert chunks[3].get("finish_reason") == "stop"
    assert chunks[4].get("usage") == {"prompt_tokens": 1, "completion_tokens": 2}


@pytest.mark.asyncio
async def test_non_stream_chat_aggregates(monkeypatch):
    provider = MimoCodeFreeProvider("alice", "", device_id="dev8")
    jwt = _build_jwt({"exp": int(time.time()) + 3600})

    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=jwt.encode())
    monkeypatch.setattr(JdbcClient, "redis", redis_mock)

    sse_events = [
        'data: {"id":"c1","choices":[{"delta":{"reasoning_content":"think"}}]}\n\n',
        'data: {"id":"c1","choices":[{"delta":{"content":"hello world"}}]}\n\n',
        'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n',
    ]

    async def mock_send_sse(*args, **kwargs):
        for event in sse_events:
            yield event

    with patch.object(provider, "send_sse_request", side_effect=mock_send_sse):
        response = await provider._do_non_stream_chat("mimo-auto", [{"role": "user", "content": "hi"}])

    assert response["model"] == "mimo-auto"
    assert response["choices"][0]["message"]["content"] == "hello world"
    assert response["choices"][0]["message"].get("reasoning_content") == "think"
    assert response["usage"]["completion_tokens"] == 2


@pytest.mark.asyncio
async def test_chat_stream_end_to_end(monkeypatch):
    """端到端集成测试：通过 BaseProvider.chat() 公开接口验证完整流式链路"""
    provider = MimoCodeFreeProvider("alice", "", device_id="dev9")
    jwt = _build_jwt({"exp": int(time.time()) + 3600})

    redis_mock = AsyncMock()
    redis_mock.get = AsyncMock(return_value=jwt.encode())
    monkeypatch.setattr(JdbcClient, "redis", redis_mock)

    sse_events = [
        'data: {"id":"c1","choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n',
        'data: {"id":"c1","choices":[{"delta":{"content":"answer"}}]}\n\n',
        'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
    ]

    async def mock_send_sse(*args, **kwargs):
        for event in sse_events:
            yield event

    with patch.object(provider, "send_sse_request", side_effect=mock_send_sse):
        chunks = []
        async for chunk in provider.chat("mimo-auto", [{"role": "user", "content": "hi"}], stream=True):
            chunks.append(chunk)

    # 验证输出包含完整的 SSE 序列：role chunk + 内容 + finish + [DONE]
    assert len(chunks) >= 4, f"Expected at least 4 chunks, got {len(chunks)}"
    # 至少一个 string chunk 包含 "role"（role chunk 标记）
    assert any("role" in c for c in chunks if isinstance(c, str)), "No role chunk found"
    # 至少一个 string chunk 包含 "content"（内容块）
    assert any('"content"' in c for c in chunks if isinstance(c, str)), "No content chunk found"
    # 包含 finish_reason
    assert any('"finish_reason"' in c for c in chunks if isinstance(c, str)), "No finish chunk found"
    # 包含 [DONE] 终止标记
    assert any("[DONE]" in c for c in chunks if isinstance(c, str)), "No [DONE] marker found"

