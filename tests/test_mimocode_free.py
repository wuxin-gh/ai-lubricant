import asyncio
import json
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, r"D:\code\model-api")

from providers import mimocode_free as mf  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_cache():
    mf._CACHED_JWT = None
    mf._CACHED_JWT_EXPIRES_AT = 0
    yield
    mf._CACHED_JWT = None
    mf._CACHED_JWT_EXPIRES_AT = 0


class _Resp:
    def __init__(self, status=200, text=""):
        self.status = status
        self._text = text
        self.content = asyncio.Queue()

    async def text(self):
        return self._text


class _Ctx:
    def __init__(self, resp):
        self.resp = resp

    async def __aenter__(self):
        return self.resp

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Session:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def post(self, url, json=None, headers=None, proxy=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "proxy": proxy})
        resp = self.responses.pop(0)
        return _Ctx(resp)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_bootstrap_caches_jwt(monkeypatch):
    provider = mf.MimoCodeFreeProvider("u", "p")
    monkeypatch.setattr(mf.aiohttp, "ClientSession", lambda *a, **k: _Session([
        _Resp(200, json.dumps({"jwt": "hdr.eyJleHAiOjQwMDAwMDAwMDB9.sig"}))
    ]))
    jwt = await provider._get_jwt()
    assert jwt == "hdr.eyJleHAiOjQwMDAwMDAwMDB9.sig"
    assert await provider._get_jwt() == jwt


@pytest.mark.asyncio
async def test_ensure_system_message_injects_marker():
    provider = mf.MimoCodeFreeProvider("u", "p")
    out = provider._ensure_system_message([{ "role": "user", "content": "hi" }])
    assert out[0]["role"] == "system"
    assert mf.MIMO_SYSTEM_MARKER in out[0]["content"]


@pytest.mark.asyncio
async def test_stream_chat_retries_on_403(monkeypatch):
    provider = mf.MimoCodeFreeProvider("u", "p")
    provider._session_affinity = "ses_test"
    monkeypatch.setattr(provider, "_get_jwt", AsyncMock(side_effect=["jwt1", "jwt2"]))

    post_calls = []

    class Resp:
        def __init__(self, status):
            self.status = status
        async def text(self):
            return "illegal access"

    class Session:
        def post(self, url, json=None, headers=None, proxy=None):
            post_calls.append(headers)
            return _Ctx(Resp(403 if len(post_calls) == 1 else 200))
        async def __aenter__(self):
            return self
        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(mf.aiohttp, "ClientSession", lambda *a, **k: Session())

    chunks = []
    with pytest.raises(Exception):
        async for chunk in provider._do_stream_chat("mimo-auto", [{"role": "user", "content": "hi"}]):
            chunks.append(chunk)
            if len(chunks) > 1:
                break

    assert post_calls[0]["X-Mimo-Source"] == mf.MIMO_SOURCE
    assert post_calls[0]["x-session-affinity"] == "ses_test"
    assert post_calls[1]["Authorization"] == "Bearer jwt2"


@pytest.mark.asyncio
async def test_build_chat_headers_contains_required_fields():
    provider = mf.MimoCodeFreeProvider("u", "p")
    provider._session_affinity = "ses_test"
    headers = provider._build_chat_headers("jwt")
    assert headers["Authorization"] == "Bearer jwt"
    assert headers["X-Mimo-Source"] == mf.MIMO_SOURCE
    assert headers["x-session-affinity"] == "ses_test"
    assert headers["User-Agent"] in mf.MIMO_USER_AGENTS
