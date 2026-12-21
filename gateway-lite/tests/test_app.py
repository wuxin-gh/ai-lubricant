from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway_lite.app import app
from gateway_lite.config import build_config
from gateway_lite.forward import Forwarder, NoChannelError, UpstreamError
import gateway_lite.app as app_module


def _config():
    return build_config({
        "server": {"require_api_key": True},
        "channels": {
            "mock": {
                "base_url": "http://mock",
                "models": ["test-model"],
                "accounts": [{"name": "one", "api_key": "upstream-key"}],
            }
        },
        "api_keys": [{"key": "client-key", "name": "test"}],
    })


@pytest.fixture
def client(monkeypatch):
    config = _config()

    class FakeForwarder:
        async def aclose(self):
            return None

        async def post_json(self, *, model, path, payload, api_key, api_key_str):
            # 与真实 Forwarder 同口径：没有渠道支持该模型时抛 NoChannelError。
            if not config.candidate_channels(model, api_key):
                raise NoChannelError(f"没有渠道支持模型 {model!r}")
            return type("R", (), {"body": b'{"ok":true}', "status_code": 200, "content_type": "application/json"})()

        async def stream(self, *, model, path, payload, api_key, api_key_str):
            if not config.candidate_channels(model, api_key):
                raise NoChannelError(f"没有渠道支持模型 {model!r}")
            class Resp:
                headers = {"content-type": "text/event-stream"}
                status_code = 200
                async def aiter_raw(self):
                    yield b"data: {\"ok\":true}\n\n"
                async def aclose(self):
                    return None
            return Resp(), None

    monkeypatch.setattr(app_module, "load_config", lambda _path: config)
    monkeypatch.setattr(app_module, "Forwarder", lambda _config: FakeForwarder())
    with TestClient(app) as c:
        yield c


def test_health_ok(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"] == "gateway-lite"


def test_models_requires_key(client):
    assert client.get("/v1/models").status_code == 401
    response = client.get("/v1/models", headers={"Authorization": "Bearer client-key"})
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "test-model"


def test_chat_rejects_missing_key(client):
    response = client.post("/v1/chat/completions", json={"model": "test-model"})
    assert response.status_code == 401


def test_chat_calls_forwarder(client):
    response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer client-key"}, json={"model": "test-model", "messages": []})
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_key_model_allowlist_rejects_other_models(client):
    config = app_module.state.config
    config.api_keys[0].allow_models = ["other"]
    response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer client-key"}, json={"model": "test-model", "messages": []})
    assert response.status_code == 403


def test_unconfigured_model_returns_404(client):
    response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer client-key"}, json={"model": "missing", "messages": []})
    assert response.status_code == 404


def test_stream_passthrough(client):
    response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer client-key"}, json={"model": "test-model", "stream": True})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert b"ok" in response.content


# ---------- Forwarder 层（真实实现 + MockTransport，不联网） ----------


def _forwarder(handler):
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    return Forwarder(_config(), client=client), client


@pytest.mark.asyncio
async def test_forwarder_posts_to_upstream_with_auth():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "x"})

    forwarder, client = _forwarder(handler)
    try:
        result = await forwarder.post_json(model="test-model", path="/v1/chat/completions", payload={"model": "test-model", "messages": []}, api_key=_config().api_keys[0], api_key_str="client-key")
    finally:
        await client.aclose()
    assert result.status_code == 200
    assert seen["url"] == "http://mock/v1/chat/completions"
    assert seen["auth"] == "Bearer upstream-key"
    assert seen["body"]["model"] == "test-model"


@pytest.mark.asyncio
async def test_forwarder_raises_no_channel_for_unknown_model():
    forwarder, client = _forwarder(lambda request: httpx.Response(200, json={}))
    try:
        with pytest.raises(NoChannelError):
            await forwarder.post_json(model="nope", path="/v1/chat/completions", payload={"model": "nope"}, api_key=None, api_key_str="")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_forwarder_raises_upstream_error_on_500():
    forwarder, client = _forwarder(lambda request: httpx.Response(500, json={"error": "boom"}))
    try:
        with pytest.raises(UpstreamError) as excinfo:
            await forwarder.post_json(model="test-model", path="/v1/chat/completions", payload={"model": "test-model"}, api_key=None, api_key_str="")
    finally:
        await client.aclose()
    assert excinfo.value.status_code == 500


@pytest.mark.asyncio
async def test_forwarder_falls_back_to_next_channel():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "bad" in str(request.url):
            return httpx.Response(502, json={"error": "bad"})
        return httpx.Response(200, json={"ok": True})

    config = build_config({
        "server": {"require_api_key": False},
        "channels": {
            "a-bad": {"base_url": "http://bad", "models": ["m"], "accounts": [{"name": "a", "api_key": "k"}]},
            "b-good": {"base_url": "http://good", "models": ["m"], "accounts": [{"name": "b", "api_key": "k"}]},
        },
    })
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    forwarder = Forwarder(config, client=client)
    try:
        result = await forwarder.post_json(model="m", path="/v1/chat/completions", payload={"model": "m"}, api_key=None, api_key_str="")
    finally:
        await client.aclose()
    assert result.status_code == 200
    assert any("bad" in c for c in calls) and any("good" in c for c in calls)