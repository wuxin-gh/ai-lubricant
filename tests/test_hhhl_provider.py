import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import admin
from providers import HhhlProvider
from providers.hhhl import DEFAULT_BASE_URL, DEFAULT_INVALID_ROOM_MARKER, default_hhhl_config


ADMIN_HTML = Path(__file__).resolve().parents[1] / "static" / "admin.html"


class FakeConfigStore:
    def __init__(self, data):
        self.data = data
        self.written = None

    async def read_provider_async(self, name):
        assert name == "hhhl"
        return self.data

    async def write_provider_async(self, name, data):
        assert name == "hhhl"
        self.written = data
        self.data = data


class FakeConfig:
    def __init__(self):
        self.reloaded = False
        self.CONFIG_STORE = None
        self.Config = SimpleNamespace(reload_async=self.reload_async)

    async def reload_async(self):
        self.reloaded = True


class FakeRuntimePool:
    def __init__(self, clients):
        self.clients = clients
        self.cleared = []
        self.cooldowns = []

    def clear_account_cooldown(self, username):
        self.cleared.append(username)

    def mark_account_cooldown(self, username, seconds, reason=""):
        self.cooldowns.append((username, seconds, reason))


class FakeModelClientPool:
    pool = None

    @classmethod
    def get_provider_pool(cls, name):
        assert name == "hhhl"
        return cls.pool


def test_extract_latest_key_sorts_by_created_at_and_deduplicates():
    notes = [
        {"createdAt": "2026-06-09T00:00:00.000Z", "text": "旧 key：sk-oldoldoldoldoldoldoldoldoldold"},
        {"createdAt": "2026-06-10T00:00:00.000Z", "text": "最新 key：sk-newnewnewnewnewnewnewnewnewnew"},
        {"createdAt": "2026-06-08T00:00:00.000Z", "text": "重复 key：sk-newnewnewnewnewnewnewnewnewnew"},
    ]

    assert HhhlProvider._extract_latest_key(notes) == "sk-newnewnewnewnewnewnewnewnewnew"


def test_extract_latest_key_ignores_malformed_keys():
    notes = [
        {"createdAt": "2026-06-10T00:00:00.000Z", "text": "bad sk-short"},
        {"createdAt": "2026-06-09T00:00:00.000Z", "text": "ok sk-validvalidvalidvalidvalidvalid"},
    ]

    assert HhhlProvider._extract_latest_key({"data": notes}) == "sk-validvalidvalidvalidvalidvalid"


def test_extract_latest_key_from_renote_plain_text():
    notes = [
        {
            "createdAt": "2026-06-12T03:12:02.715Z",
            "text": "已发，安静的蹬吧",
            "renote": {"text": "在忙的时候不要吵了\n\nsk-yI45dTWlKZtPw0BsPfhCV4wtj4nUsh8e"},
        }
    ]

    assert HhhlProvider._extract_latest_key(notes) == "sk-yI45dTWlKZtPw0BsPfhCV4wtj4nUsh8e"


def test_extract_latest_key_from_renote_base64_fragment():
    encoded = base64.b64encode("偷偷开\n\nsk-9OO53jGr4iASEmUvhCUwUke77cLWSUez".encode()).decode()
    notes = [
        {
            "createdAt": "2026-06-12T00:02:23.323Z",
            "text": "上一丢丢难度。",
            "renote": {"text": f"猜猜这是啥，早上6.30有人吗\n\n{encoded}"},
        }
    ]

    assert HhhlProvider._extract_latest_key(notes) == "sk-9OO53jGr4iASEmUvhCUwUke77cLWSUez"


def test_extract_latest_key_ignores_malformed_base64_in_renote():
    notes = [
        {
            "createdAt": "2026-06-10T00:00:00.000Z",
            "text": "bad encoded text",
            "renote": {"text": "this-is-not-valid-base64===="},
        },
        {"createdAt": "2026-06-09T00:00:00.000Z", "text": "ok sk-validvalidvalidvalidvalidvalid"},
    ]

    assert HhhlProvider._extract_latest_key(notes) == "sk-validvalidvalidvalidvalidvalid"


def test_renote_does_not_override_newer_plain_note():
    notes = [
        {
            "createdAt": "2026-06-10T00:00:00.000Z",
            "text": "newest sk-newnewnewnewnewnewnewnewnewnew",
        },
        {
            "createdAt": "2026-06-09T00:00:00.000Z",
            "text": "older renote",
            "renote": {"text": "older sk-oldoldoldoldoldoldoldoldoldold"},
        },
    ]

    assert HhhlProvider._extract_latest_key(notes) == "sk-newnewnewnewnewnewnewnewnewnew"


def test_invalid_key_detection_matches_401_json_and_room_marker_only_when_relevant():
    provider = HhhlProvider("u", "sk-currentcurrentcurrentcurrent", base_url=DEFAULT_BASE_URL)

    assert provider._is_invalid_key_response(
        401,
        '{"error":{"message":"Invalid API key","type":"authentication_error","code":"invalid_api_key"}}',
    )
    assert provider._is_invalid_key_response(200, f"请加入 https://dc.hhhl.cc/chat/room/amlc1bekzi 等待更新")
    assert not provider._is_invalid_key_response(401, '{"error":{"message":"other auth issue","code":"other"}}')
    assert not provider._is_invalid_key_response(429, '{"error":{"message":"rate limit","code":"rate_limit"}}')


def test_builtin_registration_and_default_config():
    cfg = admin._builtin_provider_default_config("hhhl")

    assert cfg["remark"] == "hhhl社区"
    assert cfg["base_url"] == DEFAULT_BASE_URL
    assert cfg["hhhl_key_refresh"]["invalid_room_marker"] == DEFAULT_INVALID_ROOM_MARKER
    assert 401 in cfg["rate_limit"]["status_codes"]
    assert cfg["rate_limit"]["cooldown_seconds"] == cfg["hhhl_key_refresh"]["key_freeze_seconds"]
    assert admin._get_provider_class("hhhl") is HhhlProvider


def test_provider_base_response_exposes_hhhl_refresh_only_for_hhhl(monkeypatch):
    monkeypatch.setattr(admin, "_provider_models", lambda name: [])

    hhhl = admin._provider_base_response("hhhl", default_hhhl_config())
    custom = admin._provider_base_response("custom-one", {"type": "custom", "custom_channel": True})

    assert "hhhl_key_refresh" in hhhl
    assert "hhhl_key_refresh" not in custom


def test_frontend_renders_and_saves_hhhl_fields_conditionally():
    html = ADMIN_HTML.read_text(encoding="utf-8")

    assert "function renderHhhlBuiltinFields" in html
    assert "p.name !== 'hhhl'" in html
    assert "hhhl_key_refresh" in html
    assert "hhhlNotesBearer" in html
    assert "name === 'hhhl'" in html


def test_save_new_key_updates_only_hhhl_accounts_and_unfreezes(monkeypatch):
    provider_cfg = {
        "accounts": [
            {"username": "a", "password": "sk-oldoldoldoldoldoldoldoldoldold"},
            {"username": "b", "api_key": "sk-oldoldoldoldoldoldoldoldoldold"},
        ]
    }
    store = FakeConfigStore(provider_cfg)
    fake_config = FakeConfig()
    fake_config.CONFIG_STORE = store

    runtime_clients = [
        SimpleNamespace(
            username="a",
            provider=SimpleNamespace(api_key="sk-oldoldoldoldoldoldoldoldoldold", password="sk-oldoldoldoldoldoldoldoldoldold", _key_invalid=True),
            auth_ok=False,
            auth_error="old error",
        ),
        SimpleNamespace(
            username="b",
            provider=SimpleNamespace(api_key="sk-oldoldoldoldoldoldoldoldoldold", password="sk-oldoldoldoldoldoldoldoldoldold", _key_invalid=True),
            auth_ok=False,
            auth_error="old error",
        ),
    ]
    FakeModelClientPool.pool = FakeRuntimePool(runtime_clients)

    monkeypatch.setitem(__import__("sys").modules, "config", fake_config)
    monkeypatch.setattr("rate_limiter.ModelClientPool", FakeModelClientPool)

    provider = HhhlProvider("a", "sk-oldoldoldoldoldoldoldoldoldold", base_url=DEFAULT_BASE_URL)
    provider._key_invalid = True

    changed = asyncio.run(provider._save_new_key("sk-newnewnewnewnewnewnewnewnewnew"))

    assert changed is True
    assert store.written["accounts"][0]["password"] == "sk-newnewnewnewnewnewnewnewnewnew"
    assert store.written["accounts"][0]["api_key"] == "sk-newnewnewnewnewnewnewnewnewnew"
    assert fake_config.reloaded is True
    assert FakeModelClientPool.pool.cleared == ["a", "b"]
    assert all(c.provider.api_key == "sk-newnewnewnewnewnewnewnewnewnew" for c in runtime_clients)
    assert all(c.auth_ok is True and c.auth_error == "" for c in runtime_clients)
    assert provider._key_invalid is False


def test_save_same_key_does_not_unfreeze(monkeypatch):
    store = FakeConfigStore({"accounts": [{"username": "a", "password": "sk-samesamesamesamesamesamesame"}]})
    fake_config = FakeConfig()
    fake_config.CONFIG_STORE = store
    runtime_client = SimpleNamespace(
        username="a",
        provider=SimpleNamespace(api_key="sk-samesamesamesamesamesamesame", password="sk-samesamesamesamesamesamesame", _key_invalid=True),
        auth_ok=False,
        auth_error="invalid",
    )
    FakeModelClientPool.pool = FakeRuntimePool([runtime_client])

    monkeypatch.setitem(__import__("sys").modules, "config", fake_config)
    monkeypatch.setattr("rate_limiter.ModelClientPool", FakeModelClientPool)

    provider = HhhlProvider("a", "sk-samesamesamesamesamesamesame", base_url=DEFAULT_BASE_URL)
    provider._key_invalid = True

    changed = asyncio.run(provider._save_new_key("sk-samesamesamesamesamesamesame"))

    assert changed is False
    assert store.written is None
    assert FakeModelClientPool.pool.cleared == []
    assert runtime_client.provider._key_invalid is True
    assert provider._key_invalid is True


def test_freeze_all_accounts_sets_cooldown_for_hhhl_pool(monkeypatch):
    runtime_clients = [
        SimpleNamespace(username="a", provider=SimpleNamespace(_key_invalid=False), auth_ok=True, auth_error=""),
        SimpleNamespace(username="b", provider=SimpleNamespace(_key_invalid=False), auth_ok=True, auth_error=""),
    ]
    FakeModelClientPool.pool = FakeRuntimePool(runtime_clients)
    monkeypatch.setattr("rate_limiter.ModelClientPool", FakeModelClientPool)

    provider = HhhlProvider(
        "a",
        "sk-oldoldoldoldoldoldoldoldoldold",
        base_url=DEFAULT_BASE_URL,
        hhhl_key_refresh={"key_freeze_seconds": 120},
    )
    provider._freeze_all_accounts("hhhl invalid api key")

    assert FakeModelClientPool.pool.cooldowns == [
        ("a", 120, "hhhl invalid api key"),
        ("b", 120, "hhhl invalid api key"),
    ]
    assert all(c.provider._key_invalid is True for c in runtime_clients)
    assert all(c.auth_ok is False and c.auth_error == "hhhl invalid api key" for c in runtime_clients)
