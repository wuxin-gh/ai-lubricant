import asyncio

import pytest
from fastapi import HTTPException

import config
import admin
from db import PostgresClient


def _async_return(value):
    async def _coro():
        return value
    return _coro()


def _patch_validate(monkeypatch):
    monkeypatch.setattr(admin.config.Config, "get_providers", classmethod(lambda cls: _async_return({})))
    monkeypatch.setattr(admin.ModelClientPool, "get_provider_names", lambda: [])
    monkeypatch.setattr(admin, "_real_model_ids", lambda: _async_return(set()))
    monkeypatch.setattr(admin, "_normalize_key_scope", lambda item, api_keys: item)
    monkeypatch.setattr(admin.PostgresClient, "list_api_keys", classmethod(lambda cls: _async_return([])))


def test_normalize_model_group_defaults_empty_backup_group():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"]})
    assert out["backup_group"] == ""


def test_normalize_model_group_keeps_backup_group():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"], "backup_group": " backup "})
    assert out["backup_group"] == "backup"


def test_get_model_group_backup_returns_enabled_existing_group(monkeypatch):
    monkeypatch.setattr(
        config.Config,
        "get_enabled_model_groups",
        classmethod(lambda cls: _async_return({"g1": {"backup_group": "g2"}, "g2": {"models": ["m2"]}})),
    )
    assert asyncio.run(config.Config.get_model_group_backup("g1")) == "g2"


def test_get_model_group_backup_ignores_missing_or_self(monkeypatch):
    monkeypatch.setattr(
        config.Config,
        "get_enabled_model_groups",
        classmethod(lambda cls: _async_return({"g1": {"backup_group": "g1"}})),
    )
    assert asyncio.run(config.Config.get_model_group_backup("g1")) == ""


def test_list_model_group_backup_chain_stops_before_cycle(monkeypatch):
    monkeypatch.setattr(
        config.Config,
        "get_enabled_model_groups",
        classmethod(lambda cls: _async_return({"g1": {"backup_group": "g2"}, "g2": {"backup_group": "g1"}})),
    )
    assert asyncio.run(config.Config.list_model_group_backup_chain("g1")) == ["g1", "g2"]


def test_validate_model_routing_accepts_backup_group(monkeypatch):
    _patch_validate(monkeypatch)
    groups = {
        "primary": {"name": "primary", "models": ["m1"], "backup_group": "backup"},
        "backup": {"name": "backup", "models": ["m2"]},
    }
    asyncio.run(admin._validate_model_routing([], groups))
    assert groups["primary"]["backup_group"] == "backup"


def test_validate_model_routing_rejects_missing_backup_group(monkeypatch):
    _patch_validate(monkeypatch)
    groups = {"primary": {"name": "primary", "models": ["m1"], "backup_group": "missing"}}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin._validate_model_routing([], groups))
    assert exc.value.status_code == 400
    assert "backup_group" in exc.value.detail


def test_validate_model_routing_rejects_backup_group_cycle(monkeypatch):
    _patch_validate(monkeypatch)
    groups = {
        "g1": {"name": "g1", "models": ["m1"], "backup_group": "g2"},
        "g2": {"name": "g2", "models": ["m2"], "backup_group": "g1"},
    }
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin._validate_model_routing([], groups))
    assert exc.value.status_code == 400
    assert "backup_group" in exc.value.detail
