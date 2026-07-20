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
        # token → client_id 路由：每个 enabled cdp_client 的 user_ids 里，
        # 每个 enabled+已授权用户的 token 映射到该 client 的 client_id
        # （instance_key 优先，回退 id）。方向翻转后会话池按 client 隔离。
        # 一个用户出现在多个客户端时，确定性取第一个（按 client id 升序，
        # 快照层无在线态信息）。
        allowed = auth.get("allowed_user_ids", set())
        tokens_by_uid = {
            user["id"]: user["token"]
            for user in await mcp_plugin_store.list_mcp_users(mask_token=False)
            if user.get("enabled") and user.get("token") and user["id"] in allowed
        }
        client_ids_by_token: dict[str, str] = {}
        clients = await mcp_plugin_store.list_runtime_configs(service_id, "cdp_client")
        for client in sorted(clients, key=lambda row: int(row.get("id") or 0)):
            if not client.get("enabled", True) or not client.get("token_hash"):
                continue
            client_id = str(client.get("instance_key") or client.get("id") or "")
            if not client_id:
                continue
            user_ids = client.get("user_ids")
            if not isinstance(user_ids, list):
                legacy = client.get("user_id")
                user_ids = [legacy] if legacy not in (None, "") else []
            for raw_uid in user_ids:
                try:
                    uid = int(raw_uid)
                except (TypeError, ValueError):
                    continue
                token = tokens_by_uid.get(uid)
                if token and token not in client_ids_by_token:
                    client_ids_by_token[token] = client_id
        resources["_cdp_client_ids_by_token"] = client_ids_by_token
    return BuiltinConfigSnapshot(service_id, service["name"], bool(service.get("enabled", True)), env, bool(auth["auth_enabled"]), set(auth["allowed_tokens"]), resources)
