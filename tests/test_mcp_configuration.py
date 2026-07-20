"""Unified schema-v2 MCP configuration contracts."""
import asyncio
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from mcp.configuration import (
    ConfigurationError,
    RESOURCE_ADAPTERS,
    ResourceContext,
    configuration_contract,
    validate_resource_value,
)
from mcp_runtime.configuration import build_builtin_snapshot
import mcp_runtime.configuration as runtime_config
from mcp_runtime.builtin_plugins.cdp_bridge_plugin import _driver_config
import db as db_module


def test_builtin_resource_bindings_share_one_registry():
    assert set(RESOURCE_ADAPTERS) == {"shared"}


def test_configuration_contract_rejects_unknown_binding():
    manifest = {
        "schema": 2,
        "name": "bad",
        "config": {"resources": {"x": {
            "binding": "unknown.binding", "capabilities": [], "schema": {"type": "object", "properties": {}}
        }}},
    }
    with pytest.raises(ConfigurationError, match="未注册"):
        configuration_contract(manifest)


def test_resource_validation_required_types_readonly_and_constraints():
    definition = {"schema": {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "readOnly": True},
            "name": {"type": "string"},
            "enabled": {"type": "boolean"},
            "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "email": {"type": "string", "format": "email"},
            "url": {"type": "string", "format": "uri"},
        },
        "required": ["name"],
    }}
    assert validate_resource_value(definition, {"name": "x", "enabled": True})["name"] == "x"
    with pytest.raises(ConfigurationError, match="必填"):
        validate_resource_value(definition, {"enabled": True})
    with pytest.raises(ConfigurationError, match="只读"):
        validate_resource_value(definition, {"id": 1, "name": "x"})
    with pytest.raises(ConfigurationError, match="类型"):
        validate_resource_value(definition, {"name": "x", "enabled": "yes"})
    with pytest.raises(ConfigurationError, match="不能小于"):
        validate_resource_value(definition, {"name": "x", "port": 0})
    with pytest.raises(ConfigurationError, match="不能大于"):
        validate_resource_value(definition, {"name": "x", "port": 65536})
    with pytest.raises(ConfigurationError, match="邮箱"):
        validate_resource_value(definition, {"name": "x", "email": "invalid"})
    with pytest.raises(ConfigurationError, match="HTTP"):
        validate_resource_value(definition, {"name": "x", "url": "file:///tmp/x"})


def test_runtime_snapshot_materializes_shared_resources(monkeypatch):
    async def service_env(_sid): return {"BASE": "1"}
    async def service_auth(_sid): return {"auth_enabled": True, "allowed_tokens": {"tok"}, "allowed_user_ids": {1}}
    async def configs(_sid, config_type, *, include_secrets=False):
        if config_type == "mail_account": return [{"id": 7, "instance_key": "acct", "username": "a@example.com"}]
        if config_type == "mail_address": return [{"id": 8, "parent_instance_key": "acct", "address": "x@example.com"}]
        if config_type == "cdp_client": return [{"id": 5, "instance_key": "client-1", "name": "Chrome", "user_ids": [1], "enabled": True, "token_hash": "abc"}]
        return []
    async def by_key(_sid, config_type, key, *, include_secrets=False):
        return {"id": 9, "instance_key": key, "external_ws": True} if config_type == "cdp_driver" else None
    async def users(mask_token=True): return [{"id": 1, "token": "tok", "enabled": True}]
    monkeypatch.setattr(runtime_config.mcp_plugin_store, "get_service_env", service_env)
    monkeypatch.setattr(runtime_config.mcp_plugin_store, "get_service_auth", service_auth)
    monkeypatch.setattr(runtime_config.mcp_plugin_store, "list_runtime_configs", configs)
    monkeypatch.setattr(runtime_config.mcp_plugin_store, "get_runtime_config_by_key", by_key)
    monkeypatch.setattr(runtime_config.mcp_plugin_store, "list_mcp_users", users)
    mail = asyncio.run(build_builtin_snapshot({"id": 1, "name": "mail", "env_template": {}}))
    assert mail.resources["upstream_accounts"][0]["addresses"][0]["id"] == 8
    cdp = asyncio.run(build_builtin_snapshot({"id": 2, "name": "cdp-bridge", "env_template": {}}))
    assert cdp.resources["driver_settings"]["external_ws"] is True
    assert cdp.resources["clients"][0]["token_hash"] == "abc"
    # token→client_id 路由：user_ids 含用户 1 的客户端 client-1（instance_key）。
    assert cdp.resources["_cdp_client_ids_by_token"] == {"tok": "client-1"}


def test_cdp_driver_uses_shared_clients_not_service_auth_tokens():
    cfg = _driver_config({"clients": [{"instance_key": "c1", "enabled": True, "token_hash": "abc"}]}, True, {"tok"})
    assert cfg["clients"][0]["token_hash"] == "abc"
    assert set(cfg) == {"clients"}


def test_shared_runtime_table_and_idempotent_legacy_migration_are_declared():
    source = open(db_module.__file__, encoding="utf-8").read()
    for column in ("config_type", "instance_key", "data JSONB", "secret_data JSONB", "token_hash", "token_hint", "revision"):
        assert column in source
    assert "UNIQUE(service_id, config_type, instance_key)" in source
    assert "runtime_configs_envelope_v1" in source
    assert "runtime_configs_envelope_v2" in source
    for legacy in ("mcp_service_env_vars", "mcp_mail_configs", "mcp_mail_addresses"):
        assert f"FROM {legacy}" in source


def test_shared_adapter_uses_allowlisted_config_type(monkeypatch):
    adapter = RESOURCE_ADAPTERS["shared"]
    ctx = ResourceContext(service={"id": 3}, definition={"storage": {"configType": "cdp_driver", "handler": "object"}, "cardinality": "singleton"})
    saved = {}
    async def upsert(service_id, config_type, patch, *, defaults=None, expected_revision=None):
        saved.update(service_id=service_id, config_type=config_type, patch=patch)
        return {"id": 1, "service_id": service_id, "config_type": config_type, "instance_key": "singleton", **patch}
    monkeypatch.setattr("mcp.configuration.mcp_plugin_store.upsert_runtime_singleton", upsert)
    result = asyncio.run(adapter.update(ctx, None, {"external_ws": True}))
    assert saved["config_type"] == "cdp_driver"
    assert result["external_ws"] is True

