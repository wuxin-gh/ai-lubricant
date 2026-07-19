import asyncio
import json

from db import PostgresClient
from providers import xiaomi
from providers.xiaomi import XiaomiProvider
import rate_limiter
from rate_limiter import ModelClientPool


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return json.dumps(self._payload)


class _FakeSession:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, *args, **kwargs):
        return _FakeResponse(self._payload)


def test_xiaomi_clear_conversations_stops_when_auth_fails(monkeypatch):
    provider = XiaomiProvider("u", "p", cookies='xiaomichatbot_ph="ph"')
    post_calls = []

    async def init_auth(is_check=False):
        return False

    class _NoPostSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def post(self, *args, **kwargs):
            post_calls.append((args, kwargs))
            raise AssertionError("认证失败后不应请求对话列表")

    monkeypatch.setattr(provider, "init_auth", init_auth)
    monkeypatch.setattr(xiaomi, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(xiaomi.aiohttp, "ClientSession", lambda connector=None: _NoPostSession())

    deleted = asyncio.run(provider.clear_conversations())

    assert deleted == 0
    assert post_calls == []


def test_xiaomi_fetch_upstream_model_list_only_returns_web_models(monkeypatch):
    payload = {
        "data": {
            "modelConfigListNg": [
                {"model": "mimo-v2-pro", "name": "MiMo-V2-Pro"},
                {"model": "clawl-alpha"},
                {"model": "hidden-empty-zh", "intro": {"en": "Hidden", "zh": ""}},
            ]
        }
    }
    monkeypatch.setattr(xiaomi, "make_insecure_connector", lambda: None)
    monkeypatch.setattr(xiaomi.aiohttp, "ClientSession", lambda connector=None: _FakeSession(payload))

    provider = XiaomiProvider("u", "p", cookies='xiaomichatbot_ph="ph"')

    models = asyncio.run(provider.fetch_upstream_model_list())

    model_ids = [m["id"] for m in models]
    assert model_ids == ["mimo-v2-pro-web", "clawl-alpha-web"]
    assert all(model_id.endswith("-web") for model_id in model_ids)
    assert [m["upstream_model_id"] for m in models] == ["mimo-v2-pro", "clawl-alpha"]
    assert [m["model_id"] for m in models] == model_ids
    assert "mimo-v2-pro" not in model_ids
    assert "clawl-alpha" not in model_ids


def test_provider_model_mapping_uses_explicit_upstream_and_public_model_ids():
    assert ModelClientPool._provider_model_mapping({
        "id": "mimo-v2-pro-web",
        "upstream_model_id": "mimo-v2-pro",
        "model_id": "mimo-v2-pro-web",
    }) == ("mimo-v2-pro", "mimo-v2-pro-web")
    assert ModelClientPool._provider_model_mapping({"id": "plain"}) == ("plain", "plain")


def test_xiaomi_model_config_uses_public_web_suffix_for_search_flag():
    provider = XiaomiProvider("u", "p", cookies='xiaomichatbot_ph="ph"')

    config = provider._build_model_config("mimo-v2-pro", {"public_model_id": "mimo-v2-pro-web"})

    assert config["model"] == "mimo-v2-pro"
    assert config["webSearchStatus"] == "enabled"


def test_xiaomi_model_config_only_sends_supported_fields():
    provider = XiaomiProvider("u", "p", cookies='xiaomichatbot_ph="ph"')

    config = provider._build_model_config("mimo-v2.5-pro-web", {
        "thinking_enabled": True,
        "auto_search": False,
        "max_tokens": 131072,
        "temperature": 0.7,
        "top_p": 0.9,
        "stop": ["END"],
    })

    assert config == {
        "enableThinking": True,
        "webSearchStatus": "enabled",
        "model": "mimo-v2.5-pro",
    }


def test_refresh_models_adds_public_web_mapping(monkeypatch):
    class _Provider:
        auto_update_models = True

        async def fetch_upstream_model_list(self):
            return [{
                "id": "mimo-v2-pro-web",
                "upstream_model_id": "mimo-v2-pro",
                "model_id": "mimo-v2-pro-web",
            }]

    from channel import Channel

    class _Pool:
        clients = [type("Client", (), {"provider": _Provider()})()]
        # 渠道=内存对象：refresh_models 灌入 pool.channel.models（不再有全局 _model_routes）。
        channel = Channel("xiaomi", {"provider_name": "xiaomi"})

        async def get_initialized_provider(self):
            return self.clients[0].provider

    _pool_instance = _Pool()

    provider_rows = []
    upserts = []
    deletes = []

    async def list_provider_models(cls, provider=None):
        return list(provider_rows)

    async def upsert_provider_model(cls, provider, upstream_model_id, model_id):
        upserts.append((provider, upstream_model_id, model_id))
        provider_rows.append({"provider": provider, "upstream_model_id": upstream_model_id, "model_id": model_id})

    async def delete_provider_model(cls, provider, upstream_model_id):
        deletes.append((provider, upstream_model_id))
        return True

    monkeypatch.setattr(ModelClientPool, "get_provider_names", classmethod(lambda cls: ["xiaomi"]))
    monkeypatch.setattr(ModelClientPool, "get_provider_pool", classmethod(lambda cls, provider: _pool_instance))
    monkeypatch.setattr(ModelClientPool, "_provider_pools", {"xiaomi": _pool_instance})
    monkeypatch.setattr(PostgresClient, "list_provider_models", classmethod(list_provider_models))
    monkeypatch.setattr(PostgresClient, "upsert_provider_model", classmethod(upsert_provider_model))
    monkeypatch.setattr(PostgresClient, "delete_provider_model", classmethod(delete_provider_model))
    async def rebuild_model_response_cache(cls):
        return None

    monkeypatch.setattr(ModelClientPool, "rebuild_model_response_cache", classmethod(rebuild_model_response_cache))
    debug_messages = []
    monkeypatch.setattr(rate_limiter.logger, "debug", lambda message: debug_messages.append(message))

    asyncio.run(ModelClientPool.refresh_models())

    assert upserts == [("xiaomi", "mimo-v2-pro", "mimo-v2-pro-web")]
    assert deletes == []
    assert len(debug_messages) == 1
    assert "新增 1 个" in debug_messages[0]
    routes = ModelClientPool.get_model_routes("mimo-v2-pro-web")
    assert routes[0]["provider"] == "xiaomi"
    assert routes[0]["upstream_model_id"] == "mimo-v2-pro"
    assert ModelClientPool.resolve_upstream_id("xiaomi", "mimo-v2-pro-web") == "mimo-v2-pro"

    debug_messages.clear()
    asyncio.run(ModelClientPool.refresh_models())

    assert upserts == [("xiaomi", "mimo-v2-pro", "mimo-v2-pro-web")]
    assert deletes == []
    assert debug_messages == []
