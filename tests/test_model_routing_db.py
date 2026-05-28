import asyncio
import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from db import PostgresClient
import admin


class FakeRecord(dict):
    def __getitem__(self, key):
        return super().__getitem__(key)


class FakeConn:
    def __init__(self, fetch_rows=None, fetchvals=None):
        self.executed = []
        self.fetch_rows = list(fetch_rows or [])
        self.fetchvals = list(fetchvals or [])

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "OK"

    async def fetch(self, sql, *args):
        self.executed.append((sql, args))
        return self.fetch_rows.pop(0) if self.fetch_rows else []

    async def fetchval(self, sql, *args):
        self.executed.append((sql, args))
        return self.fetchvals.pop(0) if self.fetchvals else None

    async def fetchrow(self, sql, *args):
        self.executed.append((sql, args))
        return self.fetch_rows.pop(0) if self.fetch_rows else None


class FakeAcquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return FakeAcquire(self.conn)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake_conn(monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(PostgresClient, "pool", FakePool(conn))
    return conn


@pytest.mark.anyio
async def test_create_tables_creates_model_route_and_group_tables(fake_conn):
    await PostgresClient.create_tables()

    sql = "\n".join(item[0] for item in fake_conn.executed)
    assert "CREATE TABLE IF NOT EXISTS model_routes" in sql
    assert "CREATE TABLE IF NOT EXISTS model_groups" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_model_routes_model" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_model_routes_enabled" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_model_groups_enabled" in sql


@pytest.mark.anyio
async def test_migrate_model_routing_from_app_config_imports_legacy_routes_and_groups(monkeypatch):
    legacy = {
        "model_routes": {
            "routes": [
                {
                    "id": "route-a",
                    "model": "claude-sonnet",
                    "entries": [{"provider": "anthropic", "account": "main"}],
                    "use_all_api_keys": False,
                    "api_key_ids": ["1"],
                }
            ]
        },
        "model_groups": {
            "groups": {
                "fast": {
                    "enabled": True,
                    "remark": "快速模型",
                    "models": ["claude-haiku"],
                    "provider_whitelist": ["anthropic"],
                }
            }
        },
    }
    conn = FakeConn(
        fetchvals=[0, 0],
        fetch_rows=[[FakeRecord({"data": legacy})]],
    )
    monkeypatch.setattr(PostgresClient, "pool", FakePool(conn))

    result = await PostgresClient.migrate_model_routing_from_app_config()

    assert result == {"routes": 1, "groups": 1}
    route_args = next(args for sql, args in conn.executed if "INSERT INTO model_routes" in sql)
    group_args = next(args for sql, args in conn.executed if "INSERT INTO model_groups" in sql)
    assert route_args[0] == "route-a"
    assert route_args[2] == "claude-sonnet"
    assert json.loads(route_args[3]) == [{"provider": "anthropic", "account": "main"}]
    assert group_args[0] == "fast"
    assert group_args[2] == "快速模型"


@pytest.mark.anyio
async def test_migrate_model_routing_imports_groups_when_routes_already_exist(monkeypatch):
    legacy = {
        "model_routes": {"routes": [{"id": "legacy-route", "model": "legacy", "entries": [{"provider": "p"}]}]},
        "model_groups": {"groups": {"fast": {"models": ["claude-haiku"]}}},
    }
    conn = FakeConn(
        fetchvals=[1, 0],
        fetch_rows=[[FakeRecord({"data": legacy})]],
    )
    monkeypatch.setattr(PostgresClient, "pool", FakePool(conn))

    result = await PostgresClient.migrate_model_routing_from_app_config()

    assert result == {"routes": 0, "groups": 1}
    sql = "\n".join(item[0] for item in conn.executed)
    assert "INSERT INTO model_routes" not in sql
    assert "INSERT INTO model_groups" in sql


@pytest.mark.anyio
async def test_migrate_model_routing_imports_routes_when_groups_already_exist(monkeypatch):
    legacy = {
        "model_routes": {"routes": [{"id": "legacy-route", "model": "legacy", "entries": [{"provider": "p"}]}]},
        "model_groups": {"groups": {"fast": {"models": ["claude-haiku"]}}},
    }
    conn = FakeConn(
        fetchvals=[0, 1],
        fetch_rows=[[FakeRecord({"data": legacy})]],
    )
    monkeypatch.setattr(PostgresClient, "pool", FakePool(conn))

    result = await PostgresClient.migrate_model_routing_from_app_config()

    assert result == {"routes": 1, "groups": 0}
    sql = "\n".join(item[0] for item in conn.executed)
    assert "INSERT INTO model_routes" in sql
    assert "INSERT INTO model_groups" not in sql


def test_config_reload_clears_model_routing_cache(monkeypatch):
    Config._config = {"old": True}
    Config._providers = {"old": True}
    Config._model_routes = [{"id": "stale"}]
    Config._model_groups = {"stale": {}}
    def fake_load():
        Config._config = {"fresh": True}
        return Config._config
    monkeypatch.setattr(Config, "_load", fake_load)

    assert Config.reload() == {"fresh": True}
    assert Config._config == {"fresh": True}
    assert Config._providers is None
    assert Config._model_routes is None
    assert Config._model_groups is None


def test_model_route_row_decodes_json_fields():
    row = FakeRecord(
        id="route-a",
        enabled=True,
        model="claude-sonnet",
        entries='[{"provider":"anthropic","account":"main"}]',
        use_all_api_keys=False,
        api_key_ids='["1"]',
        api_key_names='["vip"]',
    )

    route = PostgresClient._model_route_row(row)

    assert route == {
        "id": "route-a",
        "enabled": True,
        "model": "claude-sonnet",
        "entries": [{"provider": "anthropic", "account": "main"}],
        "use_all_api_keys": False,
        "api_key_ids": ["1"],
        "api_key_names": ["vip"],
    }




def test_config_returns_database_model_routing_cache(monkeypatch):
    Config._model_routes = [{"id": "route-a", "enabled": True, "model": "claude-sonnet", "entries": []}]
    Config._model_groups = {"fast": {"enabled": True, "models": ["claude-haiku"]}}
    monkeypatch.setattr(Config, "_load", lambda: {"model_routes": {"routes": []}, "model_groups": {"groups": {}}})

    assert Config.get_model_routes() == [{"id": "route-a", "enabled": True, "model": "claude-sonnet", "entries": []}]
    assert Config.get_model_groups() == {"fast": {"enabled": True, "models": ["claude-haiku"]}}


@pytest.mark.anyio
async def test_upsert_model_group_renames_after_insert_succeeds(monkeypatch):
    conn = FakeConn(fetch_rows=[FakeRecord({
        "name": "new",
        "enabled": True,
        "remark": "",
        "hidden_in_admin": False,
        "extra_cache": False,
        "models": '["m"]',
        "provider_whitelist": "[]",
        "provider_blacklist": "[]",
        "use_all_api_keys": True,
        "api_key_ids": "[]",
        "api_key_names": "[]",
    })])
    monkeypatch.setattr(PostgresClient, "pool", FakePool(conn))
    async def fake_refresh_cache():
        return None

    monkeypatch.setattr(PostgresClient, "_refresh_model_routing_cache", fake_refresh_cache)

    await PostgresClient.upsert_model_group("old", {"name": "new", "models": ["m"]})

    executed_sql = [sql for sql, _ in conn.executed]
    insert_index = next(i for i, sql in enumerate(executed_sql) if "INSERT INTO model_groups" in sql)
    delete_index = next(i for i, sql in enumerate(executed_sql) if "DELETE FROM model_groups" in sql)
    assert insert_index < delete_index


@pytest.mark.anyio
async def test_create_model_route_rejects_invalid_provider(monkeypatch):
    async def fake_require_admin(authorization=None):
        return "admin-token"

    async def fake_list_api_keys():
        return []

    async def fake_list_routes():
        return []

    async def fake_list_groups():
        return {}

    async def fail_upsert(*args):
        raise AssertionError("invalid route should not be persisted")

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin.config.Config, "get_providers", lambda: {})
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: set())
    monkeypatch.setattr(admin, "_real_model_ids", lambda: {"claude-sonnet"})
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", fake_list_api_keys)
    monkeypatch.setattr(admin.PostgresClient, "list_model_routes", fake_list_routes)
    monkeypatch.setattr(admin.PostgresClient, "list_model_groups", fake_list_groups)
    monkeypatch.setattr(admin.PostgresClient, "upsert_model_route", fail_upsert)

    with pytest.raises(admin.HTTPException) as exc:
        await admin.create_model_route({"model": "claude-sonnet", "entries": [{"provider": "missing"}]}, token="Bearer admin")

    assert exc.value.status_code == 400


@pytest.mark.anyio
async def test_legacy_model_routing_put_writes_database(monkeypatch):
    upserted_routes = []
    upserted_groups = []
    deleted_routes = []
    deleted_groups = []

    async def fake_require_admin(authorization=None):
        return "admin-token"

    async def fake_list_api_keys():
        return []

    async def fake_list_routes():
        return [{"id": "old-route", "model": "old", "entries": [{"provider": "p"}]}]

    async def fake_list_groups():
        return {"old-group": {"name": "old-group", "models": ["old"]}}

    async def fake_upsert_route(data, route_id=None):
        upserted_routes.append((data, route_id))
        return {**data, "id": route_id or data.get("id", "new-route")}

    async def fake_upsert_group(name, data):
        upserted_groups.append((name, data))
        return {**data, "name": name}

    async def fake_delete_route(route_id):
        deleted_routes.append(route_id)
        return True

    async def fake_delete_group(name):
        deleted_groups.append(name)
        return True

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin.config.Config, "get_providers", lambda: {"p": {"accounts": []}})
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: {"p"})
    async def fake_read_main_async():
        return {
            "model_routes": {"routes": [{"id": "old-route", "model": "old", "entries": [{"provider": "p"}], "enabled": True}]},
            "model_groups": {"groups": {"old-group": {"models": ["old"], "enabled": True}}},
        }

    monkeypatch.setattr(admin.CONFIG_STORE, "read_main_async", fake_read_main_async)
    monkeypatch.setattr(admin, "_real_model_ids", lambda: {"new", "old"})
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", fake_list_api_keys)
    monkeypatch.setattr(admin.PostgresClient, "list_model_routes", fake_list_routes)
    monkeypatch.setattr(admin.PostgresClient, "list_model_groups", fake_list_groups)
    monkeypatch.setattr(admin.PostgresClient, "upsert_model_route", fake_upsert_route)
    monkeypatch.setattr(admin.PostgresClient, "upsert_model_group", fake_upsert_group)
    monkeypatch.setattr(admin.PostgresClient, "delete_model_route", fake_delete_route)
    monkeypatch.setattr(admin.PostgresClient, "delete_model_group", fake_delete_group)
    async def fake_refresh_cache():
        return None

    async def fake_refresh_models():
        return None

    async def fake_log_operation(*args):
        return None

    monkeypatch.setattr(admin.config.Config, "refresh_model_routing_cache", fake_refresh_cache)
    monkeypatch.setattr(admin.ModelClientPool, "refresh_models", fake_refresh_models)
    monkeypatch.setattr(admin, "_log_operation", fake_log_operation)

    response = await admin.update_model_routing({
        "model_routes": {"routes": [{"id": "new-route", "model": "new", "entries": [{"provider": "p"}]}]},
        "model_groups": {"groups": {"new-group": {"models": ["new"]}}},
    }, token="Bearer admin")

    assert response["ok"] is True
    assert upserted_routes[0][1] == "new-route"
    assert upserted_groups[0][0] == "new-group"
    assert deleted_routes == ["old-route"]
    assert deleted_groups == ["old-group"]
    upsert_calls = []
    refresh_calls = []
    log_calls = []
    pool_refresh_calls = []

    async def fake_require_admin(authorization=None):
        return "admin-token"

    async def fake_upsert(data, route_id=None):
        upsert_calls.append((data, route_id))
        return {"id": "route-a", "model": "claude-sonnet", "entries": []}

    async def fake_refresh_cache():
        refresh_calls.append(True)

    async def fake_log_operation(*args):
        log_calls.append(args)

    async def fake_refresh_models():
        pool_refresh_calls.append(True)

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin.PostgresClient, "upsert_model_route", fake_upsert)
    monkeypatch.setattr(admin.config.Config, "refresh_model_routing_cache", fake_refresh_cache)
    monkeypatch.setattr(admin, "_log_operation", fake_log_operation)
    monkeypatch.setattr(admin.ModelClientPool, "refresh_models", fake_refresh_models)

    response = await admin.create_model_route({"model": "claude-sonnet", "entries": [{"provider": "p"}]}, token="Bearer admin")
    await asyncio.sleep(0)

    assert response["ok"] is True
    assert response["model_route"]["id"] == "route-a"
    assert upsert_calls == [({"model": "claude-sonnet", "entries": [{"provider": "p"}]}, None)]
    assert refresh_calls == [True]
    assert pool_refresh_calls == [True]
    assert log_calls[0][1:4] == ("create_model_route", "model_route", "route-a")


def test_normalize_model_routing_string_booleans():
    route = PostgresClient.normalize_model_route({
        "model": "claude-sonnet",
        "entries": [{"provider": "p"}],
        "enabled": "false",
        "use_all_api_keys": "false",
        "api_key_ids": ["1"],
    })
    group = PostgresClient.normalize_model_group("fast", {
        "models": ["claude-sonnet"],
        "enabled": "false",
        "hidden_in_admin": "false",
        "extra_cache": "false",
        "use_all_api_keys": "false",
        "api_key_ids": ["1"],
    })

    assert route["enabled"] is False
    assert route["use_all_api_keys"] is False
    assert group["enabled"] is False
    assert group["hidden_in_admin"] is False
    assert group["extra_cache"] is False
    assert group["use_all_api_keys"] is False


@pytest.mark.anyio
async def test_legacy_model_routing_put_preserves_group_detail_fields(monkeypatch):
    upserted_groups = []

    async def fake_require_admin(authorization=None):
        return "admin-token"

    async def fake_list_api_keys():
        return []

    async def fake_list_routes():
        return []

    async def fake_list_groups():
        return {"new-group": {"name": "new-group", "models": ["new"], "remark": "old remark", "hidden_in_admin": True, "extra_cache": True}}

    async def fake_upsert_group(name, data):
        upserted_groups.append((name, data))
        return {**data, "name": name}

    async def fake_refresh_cache():
        return None

    async def fake_refresh_models():
        return None

    async def fake_log_operation(*args):
        return None

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin.config.Config, "get_providers", lambda: {"p": {"accounts": []}})
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: {"p"})
    monkeypatch.setattr(admin, "_real_model_ids", lambda: {"new"})
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", fake_list_api_keys)
    monkeypatch.setattr(admin.PostgresClient, "list_model_routes", fake_list_routes)
    monkeypatch.setattr(admin.PostgresClient, "list_model_groups", fake_list_groups)
    monkeypatch.setattr(admin.PostgresClient, "upsert_model_route", lambda data, route_id=None: data)
    monkeypatch.setattr(admin.PostgresClient, "upsert_model_group", fake_upsert_group)
    monkeypatch.setattr(admin.PostgresClient, "delete_model_route", lambda route_id: True)
    monkeypatch.setattr(admin.PostgresClient, "delete_model_group", lambda name: True)
    monkeypatch.setattr(admin.config.Config, "refresh_model_routing_cache", fake_refresh_cache)
    monkeypatch.setattr(admin.ModelClientPool, "refresh_models", fake_refresh_models)
    monkeypatch.setattr(admin, "_log_operation", fake_log_operation)

    await admin.update_model_routing({"model_routes": {"routes": []}, "model_groups": {"groups": {"new-group": {"models": ["new"]}}}}, token="Bearer admin")

    assert upserted_groups[0][1]["remark"] == "old remark"
    assert upserted_groups[0][1]["hidden_in_admin"] is True
    assert upserted_groups[0][1]["extra_cache"] is True

    async def fake_require_admin(authorization=None):
        return "admin-token"

    async def fake_get_group(name):
        return None

    async def fake_delete_group(name):
        return False

    monkeypatch.setattr(admin, "_require_admin", fake_require_admin)
    monkeypatch.setattr(admin.PostgresClient, "get_model_group", fake_get_group)
    monkeypatch.setattr(admin.PostgresClient, "delete_model_group", fake_delete_group)

    with pytest.raises(admin.HTTPException) as exc:
        await admin.delete_model_group("missing", token="Bearer admin")

    assert exc.value.status_code == 404
