"""Tests for providers/qoder.py (QoderProvider)."""
import asyncio
import json
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from providers import QoderProvider
from providers import qoder as qoder_module


class _FakeStreamResponse:
    def __init__(self, sse_chunks: list[bytes], status: int = 200, body: str = ""):
        self._chunks = sse_chunks
        self.status = status
        self.headers = {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    @property
    def content(self):
        return self

    async def iter_any(self):
        for c in self._chunks:
            yield c

    async def text(self):
        return self._body


class _FakeSimpleResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status = status
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return json.dumps(self._payload)


class _FakeSession:
    """Routes GET to models, POST stream/non-stream based on url path."""
    def __init__(self, models_payload=None, stream_chunks=None, nonstream_payload=None, statuses=None):
        self.models_payload = models_payload
        self.stream_chunks = stream_chunks or []
        self.nonstream_payload = nonstream_payload
        self.statuses = statuses or {}
        self.post_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        status = self.statuses.get("get", 200)
        if status != 200:
            return _FakeSimpleResponse({"error": "bad"}, status=status)
        return _FakeSimpleResponse(self.models_payload or {"models": []})

    def post(self, url, **kwargs):
        self.post_calls.append({"url": url, "kwargs": kwargs})
        if "streamGenerateContent" in url:
            status = self.statuses.get("stream", 200)
            if status != 200:
                return _FakeStreamResponse([], status=status, body="error")
            return _FakeStreamResponse(self.stream_chunks)
        status = self.statuses.get("nonstream", 200)
        if status != 200:
            return _FakeSimpleResponse({"error": "bad"}, status=status)
        return _FakeSimpleResponse(self.nonstream_payload or {})


def _make_provider(api_key="pt-test", base_url=None, environment=None, region=None):
    return QoderProvider("u", "p", api_key=api_key, base_url=base_url, environment=environment, region=region)


def test_provider_constants():
    assert QoderProvider.PROVIDER_NAME == "qoder"
    assert QoderProvider.SUPPORTS_MULTI_MESSAGES is True


def test_default_base_url_intl():
    p = _make_provider()
    assert p.base_url == "https://openapi.qoder.sh"


def test_base_url_cn_region():
    p = _make_provider(region="cn")
    assert p.base_url == "https://openapi.qoder.com.cn"


def test_base_url_test_environment():
    p = _make_provider(environment="test")
    assert p.base_url == "https://test-openapi.qoder.sh"


def test_explicit_base_url_overrides():
    p = _make_provider(base_url="https://custom.example")
    assert p.base_url == "https://custom.example"


def test_is_init_requires_api_key():
    assert _make_provider().is_init() is True
    assert QoderProvider("u", "", api_key="").is_init() is False


def test_headers_bearer_auth():
    p = _make_provider(api_key="pt-abc")
    headers = p._headers()
    assert headers["Authorization"] == "Bearer pt-abc"
    assert headers["Content-Type"] == "application/json"


def test_fetch_upstream_model_list(monkeypatch):
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", lambda connector=None: _FakeSession(
        models_payload={"models": [
            {"name": "models/gemini-2.5-pro", "displayName": "Gemini 2.5 Pro"},
            {"name": "models/gemini-2.5-flash"},
        ]},
    ))
    p = _make_provider()
    models = asyncio.run(p.fetch_upstream_model_list())
    assert [m["id"] for m in models] == ["gemini-2.5-pro", "gemini-2.5-flash"]
    assert models[0]["owned_by"] == "qoder"


def test_fetch_models_empty_without_key():
    p = QoderProvider("u", "", api_key="")
    assert asyncio.run(p.fetch_upstream_model_list()) == []


def test_check_auth_ok(monkeypatch):
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", lambda connector=None: _FakeSession(
        models_payload={"models": []},
    ))
    p = _make_provider()
    assert asyncio.run(p.check_auth()) is True


def test_check_auth_unauthorized(monkeypatch):
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", lambda connector=None: _FakeSession(
        statuses={"get": 401},
    ))
    p = _make_provider()
    assert asyncio.run(p.check_auth()) is False


def _sse_chunk(obj: dict) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode()


def test_stream_chat_emits_content_and_usage(monkeypatch):
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    chunks = [
        _sse_chunk({"candidates": [{"content": {"parts": [{"text": "Hello"}]}}]}),
        _sse_chunk({"candidates": [{"content": {"parts": [{"text": " world"}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5}}),
    ]
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", lambda connector=None: _FakeSession(stream_chunks=chunks))
    p = _make_provider()

    collected = []
    async def run():
        async for piece in p._do_stream_chat("gemini-2.5-flash", [{"role": "user", "content": "hi"}]):
            collected.append(piece)
    asyncio.run(run())

    # first piece is the empty TTFT marker
    assert collected[0] == {}
    contents = "".join(c.get("content", "") for c in collected if isinstance(c, dict))
    assert contents == "Hello world"
    usages = [c for c in collected if isinstance(c, dict) and c.get("usage")]
    assert usages[-1]["usage"]["total_tokens"] == 5


def test_stream_chat_http_error(monkeypatch):
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", lambda connector=None: _FakeSession(statuses={"stream": 429}))
    p = _make_provider()
    from fastapi import HTTPException

    async def run():
        async for _ in p._do_stream_chat("gemini-2.5-flash", [{"role": "user", "content": "hi"}]):
            pass

    with pytest.raises(HTTPException) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 429


def test_non_stream_chat_assembles_openai_response(monkeypatch):
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    payload = {"candidates": [{"content": {"parts": [{"text": "final answer"}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3}}
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", lambda connector=None: _FakeSession(nonstream_payload=payload))
    p = _make_provider()

    resp = asyncio.run(p._do_non_stream_chat("gemini-2.5-pro", [{"role": "user", "content": "hi"}]))
    assert resp["object"] == "chat.completion"
    assert resp["choices"][0]["message"]["content"] == "final answer"
    assert resp["choices"][0]["finish_reason"] == "stop"
    assert resp["usage"]["total_tokens"] == 3


def test_stream_url_uses_stream_path(monkeypatch):
    captured = {}
    def fake_session(connector=None):
        s = _FakeSession(stream_chunks=[_sse_chunk({"candidates": [{"content": {"parts": [{"text": "x"}]}}]})])
        def post(url, **kwargs):
            captured["url"] = url
            return _FakeStreamResponse([_sse_chunk({"candidates": [{"content": {"parts": [{"text": "x"}]}}]})])
        s.post = post
        return s
    monkeypatch.setattr(qoder_module, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(qoder_module.aiohttp, "ClientSession", fake_session)
    p = _make_provider()

    async def run():
        async for _ in p._do_stream_chat("gemini-2.5-flash", [{"role": "user", "content": "hi"}]):
            pass
    asyncio.run(run())
    assert "streamGenerateContent" in captured["url"]
    assert "gemini-2.5-flash" in captured["url"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
