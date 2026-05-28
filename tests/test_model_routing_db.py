import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from db import PostgresClient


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
