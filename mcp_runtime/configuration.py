"""Materialize manifest-declared shared MCP configuration into runtime snapshots."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import mcp_plugin_store

_BUILTIN_ROOT = Path(__file__).resolve().parent.parent / "mcp_builtin"


def _manifest_for_service(service: dict) -> dict:
    path = _BUILTIN_ROOT / service["name"].replace("-", "_") / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"schema": 1, "name": service["name"]}


@dataclass(frozen=True)
class BuiltinConfigSnapshot:
    service_id: int
    service_name: str
    enabled: bool
    env: dict[str, Any]
    auth_enabled: bool
    allowed_tokens: set[str]
    resources: dict[str, Any]


async def _materialize_shared_resource(service_id: int, definition: dict) -> Any:
    storage = definition.get("storage") or {}
    config_type = str(storage.get("configType") or "")
    if config_type not in mcp_plugin_store.ALLOWED_RUNTIME_CONFIG_TYPES:
        raise ValueError(f"unsupported runtime config type: {config_type}")
    if definition.get("cardinality") == "singleton":
        return await mcp_plugin_store.get_runtime_config_by_key(service_id, config_type, "singleton", include_secrets=True) or dict(storage.get("defaults") or {})
    if definition.get("relation"):
        return None
    rows = await mcp_plugin_store.list_runtime_configs(service_id, config_type, include_secrets=True)
    nested = storage.get("embed") or {}
    if nested:
        child_type = str(nested.get("configType") or "")
        field = str(nested.get("field") or child_type)
        children = await mcp_plugin_store.list_runtime_configs(service_id, child_type, include_secrets=True)
        for row in rows:
            row[field] = [child for child in children if child.get("parent_instance_key") == row["instance_key"]]
    return rows


async def build_builtin_snapshot(service: dict) -> BuiltinConfigSnapshot:
    service_id = int(service["id"])
    env = await mcp_plugin_store.get_service_env(service_id) or dict(service.get("env_template") or {})
    auth = await mcp_plugin_store.get_service_auth(service_id)
    resources: dict[str, Any] = {"service_id": service_id}
    definitions = ((_manifest_for_service(service).get("config") or {}).get("resources") or {})
    for key, definition in definitions.items():
        if "runtime-apply" not in (definition.get("capabilities") or []):
            continue
        if definition.get("binding") != "shared":
            raise ValueError(f"unsupported runtime resource binding: {definition.get('binding')}")
        value = await _materialize_shared_resource(service_id, definition)
        if value is not None:
            resources[key] = value
    if service.get("name") == "cdp-bridge":
        resources["_mcp_user_ids_by_token"] = {
            user["token"]: user["id"]
            for user in await mcp_plugin_store.list_mcp_users(mask_token=False)
            if user.get("enabled") and user.get("token") and user["id"] in auth.get("allowed_user_ids", set())
        }
    return BuiltinConfigSnapshot(service_id, service["name"], bool(service.get("enabled", True)), env, bool(auth["auth_enabled"]), set(auth["allowed_tokens"]), resources)
