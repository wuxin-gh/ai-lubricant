"""启动配置与主配置持久化契约测试。"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest


_PROJ = Path(__file__).resolve().parents[1]
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))

import bootstrap_config
from bootstrap_config import ConfigurationError
from config_store import PostgresConfigStore
from db import PostgresClient


def _write_bootstrap(path: Path, data: dict) -> None:
    """Serialize a {section: {key: value}} dict to INI (env.ini format)."""
    import configparser

    parser = configparser.ConfigParser()
    for section, values in data.items():
        parser[section] = {
            key: ("true" if val is True else "false" if val is False else str(val))
            for key, val in values.items()
            if val is not None
        }
    with path.open("w", encoding="utf-8") as f:
        parser.write(f)


def test_postgres_environment_overrides_bootstrap_file(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    _write_bootstrap(config_file, {
        "postgres": {"host": "file-host", "port": 5432, "user": "file-user", "password": "file-pass", "database": "file-db"},
    })
    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", config_file)
    monkeypatch.setenv("POSTGRES_HOST", "env-host")
    monkeypatch.setenv("POSTGRES_PORT", "15432")
    monkeypatch.setenv("POSTGRES_USER", "env-user")
    monkeypatch.setenv("POSTGRES_PASSWORD", "env-pass")
    monkeypatch.setenv("POSTGRES_DATABASE", "env-db")

    assert bootstrap_config.get_postgres_config() == {
        "host": "env-host", "port": 15432, "user": "env-user", "password": "env-pass", "database": "env-db",
    }


def _minimal_redis_section(**overrides) -> dict:
    base = {
        "prefix_key": "marsview",
        "host": "localhost",
        "port": 6379,
        "db": 0,
        "decode_responses": True,
        "max_connections": 500,
    }
    base.update(overrides)
    return {"redis": base}


def test_missing_redis_prefix_key_fails(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    _write_bootstrap(config_file, {"redis": {"host": "localhost", "port": 6379, "db": 0, "decode_responses": True, "max_connections": 500}})
    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", config_file)

    with pytest.raises(ConfigurationError, match="redis.prefix_key"):
        bootstrap_config.get_redis_config()


def test_missing_redis_host_fails_without_hardcoded_target(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    _write_bootstrap(config_file, _minimal_redis_section(host=None))
    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", config_file)
    monkeypatch.delenv("REDIS_HOST", raising=False)

    with pytest.raises(ConfigurationError, match="Redis host"):
        bootstrap_config.get_redis_config()


def test_invalid_redis_port_fails(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    _write_bootstrap(config_file, _minimal_redis_section(port=0))
    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", config_file)

    with pytest.raises(ConfigurationError, match="redis.port"):
        bootstrap_config.get_redis_config()


def test_missing_redis_decode_responses_fails(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    _write_bootstrap(config_file, {"redis": {"prefix_key": "marsview", "host": "localhost", "port": 6379, "db": 0, "max_connections": 500}})
    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", config_file)

    with pytest.raises(ConfigurationError, match="redis.decode_responses"):
        bootstrap_config.get_redis_config()


def test_missing_redis_max_connections_fails(monkeypatch, tmp_path):
    config_file = tmp_path / "config.json"
    _write_bootstrap(config_file, _minimal_redis_section(max_connections=None))
    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", config_file)

    with pytest.raises(ConfigurationError, match="redis.max_connections"):
        bootstrap_config.get_redis_config()


def test_missing_main_configuration_does_not_seed_or_write_file(monkeypatch):
    store = PostgresConfigStore()
    writes = []

    async def get_config(key):
        assert key == "main"
        return None

    async def set_config(*args):
        writes.append(args)

    monkeypatch.setattr(PostgresClient, "get_config", get_config)
    monkeypatch.setattr(PostgresClient, "set_config", set_config)

    with pytest.raises(ConfigurationError, match="app_config"):
        asyncio.run(store.read_main_async())
    assert writes == []
