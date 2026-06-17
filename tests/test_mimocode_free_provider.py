import base64
import json
import platform
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from providers.mimocode_free import MimoCodeFreeProvider
from rd import JdbcClient



def _build_jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}."



def test_provider_has_correct_constants():
    assert MimoCodeFreeProvider.PROVIDER_NAME == "mimocode-free"
    assert MimoCodeFreeProvider.BASE_URL == "https://api.xiaomimimo.com"
    assert MimoCodeFreeProvider.auto_update_models is False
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

