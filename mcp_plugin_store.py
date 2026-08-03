"""Database helpers for MCP Runtime plugins and versions.

MCP Runtime keeps service metadata in the existing mcp_services table and stores
custom/plugin revisions in mcp_plugin_versions. Versions are immutable; a
service's active_version_id points at the revision currently published by the
runtime.
"""
from __future__ import annotations

import json
import secrets
import uuid
from typing import Any


_VERSION_KEYS = ("created_at", "security_checked_at")
_SERVICE_TIME_KEYS = ("created_at", "updated_at", "tools_cached_at", "runtime_last_ping")


def _json_value(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return default
    return value


def service_row_to_dict(row) -> dict:
    d = dict(row)
    for key in _SERVICE_TIME_KEYS:
        if d.get(key) is not None:
            d[key] = d[key].isoformat()
    for key, default in (("args", []), ("env_template", {}), ("headers", {}), ("tools_cache", None), ("group_ids", [])):
        if key in d:
            d[key] = _json_value(d.get(key), default)
    if isinstance(d.get("group_ids"), list):
        d["group_ids"] = [str(value) for value in d["group_ids"]]
    return d


def version_row_to_dict(row) -> dict:
    d = dict(row)
    for key in _VERSION_KEYS:
        if d.get(key) is not None:
            d[key] = d[key].isoformat()
    d["config_json"] = _json_value(d.get("config_json"), {})
    d["security_report"] = _json_value(d.get("security_report"), {})
    return d


async def list_services(include_templates: bool = False) -> list[dict]:
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    where = "" if include_templates else "WHERE template=FALSE"
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT * FROM mcp_services {where} ORDER BY builtin DESC, id ASC"
        )
    return [service_row_to_dict(row) for row in rows]


async def list_services_for_group(group_id: str) -> list[dict]:
    """List internal MCP services with binding state for one group."""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    gid = str(group_id).strip()
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM mcp_services WHERE template=FALSE ORDER BY builtin DESC, id ASC"
        )
    result = []
    for row in rows:
        item = service_row_to_dict(row)
        group_ids = [str(value) for value in (item.get("group_ids") or [])]
        item["bound"] = gid in group_ids
        item["group_ids"] = group_ids
        result.append(item)
    return result


async def set_group_services(group_id: str, service_ids: list[int]) -> None:
    """Grant exactly ``service_ids`` to one group without touching other groups."""
    from db import PostgresClient

    if not PostgresClient.pool:
        return
    gid = str(group_id).strip()
    selected = sorted({int(value) for value in (service_ids or [])})
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            if selected:
                await conn.execute(
                    "UPDATE mcp_services SET group_ids = group_ids - $1, updated_at=now() "
                    "WHERE group_ids ? $1 AND NOT (id = ANY($2::int[]))",
                    gid, selected,
                )
                await conn.execute(
                    "UPDATE mcp_services SET group_ids = group_ids || to_jsonb($1::text), updated_at=now() "
                    "WHERE id = ANY($2::int[]) AND NOT (group_ids ? $1)",
                    gid, selected,
                )
            else:
                await conn.execute(
                    "UPDATE mcp_services SET group_ids = group_ids - $1, updated_at=now() WHERE group_ids ? $1",
                    gid,
                )


async def list_services_by_user(user_id: str | None) -> list[dict]:
    """列出某 owner 的 MCP 服务（user_id IS NULL → 平台/管理端；指定 user_id → 个人）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        if user_id is None:
            rows = await conn.fetch(
                "SELECT * FROM mcp_services WHERE user_id IS NULL AND template=FALSE ORDER BY builtin DESC, id ASC"
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM mcp_services WHERE user_id=$1 AND template=FALSE ORDER BY id ASC",
                user_id,
            )
    return [service_row_to_dict(row) for row in rows]


async def get_service(service_id: int) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_services WHERE id=$1", service_id)
    return service_row_to_dict(row) if row else None


async def get_service_by_name(name: str) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_services WHERE name=$1", name)
    return service_row_to_dict(row) if row else None


async def set_service_enabled(service_id: int, enabled: bool) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mcp_services SET enabled=$2, updated_at=now() WHERE id=$1 RETURNING *",
            service_id,
            enabled,
        )
    return service_row_to_dict(row) if row else None


async def list_versions(service_id: int) -> list[dict]:
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM mcp_plugin_versions WHERE service_id=$1 ORDER BY version DESC",
            service_id,
        )
    return [version_row_to_dict(row) for row in rows]


async def get_version(version_id: int) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_plugin_versions WHERE id=$1", version_id)
    return version_row_to_dict(row) if row else None


async def get_active_version(service_id: int) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT v.* FROM mcp_services s
            JOIN mcp_plugin_versions v ON v.id = s.active_version_id
            WHERE s.id=$1
            """,
            service_id,
        )
    return version_row_to_dict(row) if row else None


async def create_version(
    service_id: int,
    *,
    code: str = "",
    config_json: dict | None = None,
    author: str = "",
    source: str = "manual",
) -> dict:
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            WITH next_version AS (
                SELECT COALESCE(MAX(version), 0) + 1 AS version
                FROM mcp_plugin_versions
                WHERE service_id=$1
            )
            INSERT INTO mcp_plugin_versions(service_id, version, code, config_json, author, source)
            SELECT $1, version, $2, $3::jsonb, $4, $5 FROM next_version
            RETURNING *
            """,
            service_id,
            code or "",
            json.dumps(config_json or {}, ensure_ascii=False),
            author or "",
            source or "manual",
        )
    return version_row_to_dict(row)


async def update_security_result(
    version_id: int,
    *,
    status: str,
    report: dict,
    model: str = "",
) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE mcp_plugin_versions
            SET security_status=$2,
                security_report=$3::jsonb,
                security_model=$4,
                security_checked_at=now()
            WHERE id=$1
            RETURNING *
            """,
            version_id,
            status,
            json.dumps(report or {}, ensure_ascii=False),
            model or "",
        )
    return version_row_to_dict(row) if row else None


async def activate_version(version_id: int, *, tools_cache: list[dict] | None = None) -> dict | None:
    """Mark a checked version as active for its service.

    Caller must already have loaded the plugin successfully. This function keeps
    DB state consistent and marks previous versions as not loaded.
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            version_row = await conn.fetchrow(
                "SELECT * FROM mcp_plugin_versions WHERE id=$1 FOR UPDATE",
                version_id,
            )
            if not version_row:
                return None
            service_id = version_row["service_id"]
            await conn.execute(
                "UPDATE mcp_plugin_versions SET loaded=false WHERE service_id=$1",
                service_id,
            )
            await conn.execute(
                "UPDATE mcp_plugin_versions SET loaded=true WHERE id=$1",
                version_id,
            )
            row = await conn.fetchrow(
                """
                UPDATE mcp_services
                SET active_version_id=$2,
                    runtime_status='loaded',
                    runtime_last_error='',
                    tools_cache=$3::jsonb,
                    tools_cached_at=now(),
                    updated_at=now()
                WHERE id=$1
                RETURNING *
                """,
                service_id,
                version_id,
                json.dumps(tools_cache or [], ensure_ascii=False),
            )
    return service_row_to_dict(row) if row else None


async def mark_runtime_error(service_id: int, error: str) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE mcp_services
            SET runtime_status='error', runtime_last_error=$2, updated_at=now()
            WHERE id=$1
            RETURNING *
            """,
            service_id,
            error[:4000],
        )
    return service_row_to_dict(row) if row else None


async def mark_runtime_status(
    service_id: int,
    status: str,
    *,
    tools_cache: list[dict] | None = None,
    error: str = "",
) -> dict | None:
    """更新 runtime_status（stopped|loaded|error|restarting）并可选刷新工具缓存。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        if tools_cache is not None and status == "loaded":
            row = await conn.fetchrow(
                """
                UPDATE mcp_services
                SET runtime_status=$2, runtime_last_error=$3,
                    tools_cache=$4::jsonb, tools_cached_at=now(), updated_at=now()
                WHERE id=$1
                RETURNING *
                """,
                service_id,
                status,
                error,
                json.dumps(tools_cache or [], ensure_ascii=False),
            )
        else:
            row = await conn.fetchrow(
                """
                UPDATE mcp_services
                SET runtime_status=$2, runtime_last_error=$3, updated_at=now()
                WHERE id=$1
                RETURNING *
                """,
                service_id,
                status,
                error,
            )
    return service_row_to_dict(row) if row else None


# ── MCP Runtime 统一配置 ──

ALLOWED_RUNTIME_CONFIG_TYPES = frozenset({"env_var", "mail_account", "mail_address", "cdp_driver", "cdp_client"})
_RUNTIME_META_KEYS = {"id", "service_id", "config_type", "instance_key", "revision", "token_hash", "token_hint", "created_at", "updated_at", "_secrets"}
_SECRET_FIELDS = {"env_var": frozenset({"value"}), "mail_account": frozenset({"password", "secret_key"})}


def hash_runtime_token(token: str) -> str:
    """Return the only representation of a CDP client token that may be persisted."""
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_runtime_token() -> str:
    """Generate a high-entropy token. Callers must return it once and never persist it."""
    import secrets
    return "cdp_" + secrets.token_urlsafe(32)


def runtime_token_hint(token: str) -> str:
    return f"{token[:8]}...{token[-4:]}"


def _require_config_type(config_type: str) -> str:
    if config_type not in ALLOWED_RUNTIME_CONFIG_TYPES:
        raise ValueError(f"unsupported MCP runtime config type: {config_type}")
    return config_type


def runtime_config_row_to_dict(row, *, include_secrets: bool = False) -> dict:
    envelope = dict(row)
    data = _json_value(envelope.get("data"), {})
    secret_data = _json_value(envelope.get("secret_data"), {})
    result = {**data, "id": envelope["id"], "service_id": envelope["service_id"], "config_type": envelope["config_type"], "instance_key": envelope["instance_key"], "revision": int(envelope.get("revision") or 1), "token_hash": envelope.get("token_hash"), "token_hint": envelope.get("token_hint"), "_secrets": {key: {"state": "set" if bool(value) else "unset"} for key, value in secret_data.items()}}
    if include_secrets:
        result.update(secret_data)
    for key in ("created_at", "updated_at"):
        if envelope.get(key) is not None:
            result[key] = envelope[key].isoformat()
    return result


async def list_runtime_configs(service_id: int, config_type: str, *, include_secrets: bool = False) -> list[dict]:
    from db import PostgresClient
    _require_config_type(config_type)
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM mcp_runtime_configs WHERE service_id=$1 AND config_type=$2 ORDER BY id", service_id, config_type)
    return [runtime_config_row_to_dict(row, include_secrets=include_secrets) for row in rows]


async def get_runtime_config(config_id: int, *, include_secrets: bool = False) -> dict | None:
    from db import PostgresClient
    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_runtime_configs WHERE id=$1", config_id)
    return runtime_config_row_to_dict(row, include_secrets=include_secrets) if row else None


async def get_runtime_config_by_key(service_id: int, config_type: str, instance_key: str, *, include_secrets: bool = False) -> dict | None:
    from db import PostgresClient
    _require_config_type(config_type)
    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM mcp_runtime_configs WHERE service_id=$1 AND config_type=$2 AND instance_key=$3", service_id, config_type, instance_key)
    return runtime_config_row_to_dict(row, include_secrets=include_secrets) if row else None


def _split_runtime_value(config_type: str, value: dict, existing_secrets: dict | None = None) -> tuple[dict, dict]:
    secret_fields = _SECRET_FIELDS.get(config_type, frozenset())
    data, secrets = {}, dict(existing_secrets or {})
    env_value_is_secret = config_type == "env_var" and bool(value.get("secret"))
    for key, raw in value.items():
        if key in _RUNTIME_META_KEYS:
            continue
        is_secret = key in secret_fields and (config_type != "env_var" or env_value_is_secret)
        if is_secret:
            if raw not in (None, ""):
                secrets[key] = raw
            data.pop(key, None)
        else:
            if key in secret_fields and raw in (None, "") and key in secrets:
                continue
            data[key] = raw
            if key in secret_fields:
                secrets.pop(key, None)
    return data, secrets


async def create_runtime_config(service_id: int, config_type: str, value: dict, *, instance_key: str | None = None, token_hash: str | None = None, token_hint: str | None = None) -> dict:
    from db import PostgresClient
    _require_config_type(config_type)
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    key = str(instance_key or uuid.uuid4().hex)
    data, secret_data = _split_runtime_value(config_type, value)
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("INSERT INTO mcp_runtime_configs(service_id,config_type,instance_key,data,secret_data,token_hash,token_hint) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6,$7) RETURNING *", service_id, config_type, key, json.dumps(data, ensure_ascii=False), json.dumps(secret_data, ensure_ascii=False), token_hash, token_hint)
    return runtime_config_row_to_dict(row)


async def update_runtime_config(config_id: int, patch: dict, *, expected_revision: int | None = None, replace_token: bool = False) -> dict | None:
    from db import PostgresClient
    current = await get_runtime_config(config_id, include_secrets=True)
    if current is None or not PostgresClient.pool:
        return None
    data, secret_data = _split_runtime_value(current["config_type"], current)
    patch_data, secret_data = _split_runtime_value(current["config_type"], patch, secret_data)
    data.update(patch_data)
    revision = int(expected_revision if expected_revision is not None else current["revision"])
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("UPDATE mcp_runtime_configs SET data=$2::jsonb,secret_data=$3::jsonb,token_hash=CASE WHEN $7 THEN $4 ELSE COALESCE($4,token_hash) END,token_hint=CASE WHEN $7 THEN $5 ELSE COALESCE($5,token_hint) END,revision=revision+1,updated_at=now() WHERE id=$1 AND revision=$6 RETURNING *", config_id, json.dumps(data, ensure_ascii=False), json.dumps(secret_data, ensure_ascii=False), patch.get("token_hash"), patch.get("token_hint"), revision, replace_token)
    if row is None and expected_revision is not None:
        raise ValueError("MCP runtime config revision conflict")
    return runtime_config_row_to_dict(row) if row else None


async def upsert_runtime_singleton(service_id: int, config_type: str, patch: dict, *, defaults: dict | None = None, expected_revision: int | None = None) -> dict:
    current = await get_runtime_config_by_key(service_id, config_type, "singleton", include_secrets=True)
    if current:
        return await update_runtime_config(current["id"], patch, expected_revision=expected_revision) or current
    if expected_revision is not None:
        raise ValueError("MCP runtime config revision conflict")
    return await create_runtime_config(service_id, config_type, {**(defaults or {}), **patch}, instance_key="singleton")


async def delete_runtime_config(config_id: int, *, expected_revision: int | None = None) -> bool:
    from db import PostgresClient
    if not PostgresClient.pool:
        return False
    current = await get_runtime_config(config_id)
    if not current:
        return False
    revision = int(expected_revision if expected_revision is not None else current["revision"])
    if expected_revision is not None and revision != int(current["revision"]):
        raise ValueError("MCP runtime config revision conflict")
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                "DELETE FROM mcp_runtime_configs WHERE id=$1 AND revision=$2", config_id, revision,
            )
            deleted = not result.endswith("0")
            if deleted and current.get("config_type") == "mail_account":
                await conn.execute(
                    "DELETE FROM mcp_runtime_configs WHERE service_id=$1 AND config_type='mail_address' AND data->>'parent_instance_key'=$2",
                    int(current["service_id"]), str(current["instance_key"]),
                )
    if not deleted and expected_revision is not None:
        raise ValueError("MCP runtime config revision conflict")
    return deleted


async def replace_runtime_configs(service_id: int, config_type: str, items: list[dict]) -> list[dict]:
    from db import PostgresClient
    _require_config_type(config_type)
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    prepared = []
    for item in items:
        key = str(item.get("instance_key") or item.get("key") or item.get("session_id") or uuid.uuid4().hex)
        data, secret_data = _split_runtime_value(config_type, item)
        prepared.append((key, data, secret_data, item.get("token_hash"), item.get("token_hint")))
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM mcp_runtime_configs WHERE service_id=$1 AND config_type=$2", service_id, config_type)
            for key, data, secret_data, token_hash, token_hint in prepared:
                await conn.execute("INSERT INTO mcp_runtime_configs(service_id,config_type,instance_key,data,secret_data,token_hash,token_hint) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6,$7)", service_id, config_type, key, json.dumps(data, ensure_ascii=False), json.dumps(secret_data, ensure_ascii=False), token_hash, token_hint)
    return await list_runtime_configs(service_id, config_type)


# ── 环境变量兼容 API（只读写统一表） ──

async def list_service_env_vars(service_id: int, *, mask_secret: bool = True) -> list[dict]:
    rows = await list_runtime_configs(service_id, "env_var", include_secrets=not mask_secret)
    for row in rows:
        secret = bool(row.get("secret"))
        row["key"] = str(row.get("key") or row["instance_key"])
        row["value"] = "" if secret and mask_secret else str(row.get("value") or "")
        row["description"] = row.get("description") or ""
        row["masked"] = secret and mask_secret
    return rows


async def get_service_env(service_id: int) -> dict[str, str]:
    rows = await list_runtime_configs(service_id, "env_var", include_secrets=True)
    return {str(row.get("key") or row["instance_key"]): str(row.get("value") or "") for row in rows}


async def replace_service_env_vars(service_id: int, items: list[dict]) -> list[dict]:
    cleaned = []
    for item in items:
        key = (item.get("key") or "").strip()
        if key:
            cleaned.append({"instance_key": key, "key": key, "value": item.get("value") or "", "secret": bool(item.get("secret")), "description": item.get("description") or ""})
    await replace_runtime_configs(service_id, "env_var", cleaned)
    return await list_service_env_vars(service_id, mask_secret=False)


async def delete_service_env_var(service_id: int, key: str) -> bool:
    row = await get_runtime_config_by_key(service_id, "env_var", key)
    return await delete_runtime_config(row["id"]) if row else False


# ── 内置邮件 MCP：只读写统一表 ──

def _mail_config_to_dict(row: dict, *, mask_secret: bool = True) -> dict:
    data = dict(row)
    states = data.get("_secrets") or {}
    for key in ("password", "secret_key"):
        if mask_secret:
            data[key] = ""
            data[f"{key}_masked"] = states.get(key, {}).get("state") == "set"
    return data


async def list_mail_configs(service_id: int, *, mask_secret: bool = True) -> list[dict]:
    return [_mail_config_to_dict(row, mask_secret=mask_secret) for row in await list_runtime_configs(service_id, "mail_account", include_secrets=not mask_secret)]


async def get_mail_config(config_id: int, *, mask_secret: bool = True) -> dict | None:
    row = await get_runtime_config(config_id, include_secrets=not mask_secret)
    return _mail_config_to_dict(row, mask_secret=mask_secret) if row and row.get("config_type") == "mail_account" else None


async def create_mail_config(service_id: int, item: dict) -> dict:
    value = {"display_name": (item.get("display_name") or "").strip(), "username": (item.get("username") or "").strip(), "password": item.get("password") or "", "base_url": (item.get("base_url") or "").strip().rstrip("/"), "secret_key": item.get("secret_key") or "", "enabled": bool(item.get("enabled", True))}
    return _mail_config_to_dict(await create_runtime_config(service_id, "mail_account", value), mask_secret=True)


async def update_mail_config(config_id: int, item: dict) -> dict | None:
    patch = {key: item[key] for key in ("display_name", "username", "base_url", "enabled", "password", "secret_key", "revision") if key in item and item[key] is not None}
    for key in ("display_name", "username", "base_url"):
        if key in patch:
            patch[key] = str(patch[key]).strip()
    if "base_url" in patch:
        patch["base_url"] = patch["base_url"].rstrip("/")
    row = await update_runtime_config(config_id, patch, expected_revision=patch.get("revision"))
    return _mail_config_to_dict(row, mask_secret=True) if row else None


async def delete_mail_config(config_id: int) -> bool:
    if not await get_mail_config(config_id):
        return False
    for address in await list_mail_addresses(config_id):
        await delete_runtime_config(address["id"])
    return await delete_runtime_config(config_id)


async def list_mail_addresses(config_id: int) -> list[dict]:
    account = await get_runtime_config(config_id)
    if not account or account.get("config_type") != "mail_account":
        return []
    rows = await list_runtime_configs(int(account["service_id"]), "mail_address")
    return sorted((row for row in rows if row.get("parent_instance_key") == account["instance_key"]), key=lambda row: (not bool(row.get("is_primary")), int(row["id"])))


async def create_mail_address(config_id: int, item: dict) -> dict:
    account = await get_runtime_config(config_id)
    if not account or account.get("config_type") != "mail_account":
        raise ValueError("mail config not found")
    value = {"parent_instance_key": account["instance_key"], "address": (item.get("address") or "").strip().lower(), "source_address": (item.get("source_address") or "").strip().lower(), "is_primary": bool(item.get("is_primary", False))}
    return await create_runtime_config(int(account["service_id"]), "mail_address", value)


async def update_mail_address(address_id: int, item: dict) -> dict | None:
    patch = {key: item[key] for key in ("address", "source_address", "is_primary", "revision") if key in item and item[key] is not None}
    for key in ("address", "source_address"):
        if key in patch:
            patch[key] = str(patch[key]).strip().lower()
    return await update_runtime_config(address_id, patch, expected_revision=patch.get("revision"))


async def delete_mail_address(address_id: int) -> bool:
    return await delete_runtime_config(address_id)


async def get_mail_address_for_service(service_id: int, address: str) -> dict | None:
    normalized = (address or "").strip().lower()
    accounts = {row["id"]: row for row in await list_mail_configs(service_id, mask_secret=False) if row.get("enabled")}
    for account_id, account in accounts.items():
        for mapping in await list_mail_addresses(account_id):
            if str(mapping.get("address") or "").lower() == normalized:
                return {"address_id": mapping["id"], "address": mapping.get("address"), "source_address": mapping.get("source_address"), "is_primary": mapping.get("is_primary", False), "config_id": account["id"], "display_name": account.get("display_name"), "username": account.get("username"), "password": account.get("password"), "base_url": account.get("base_url"), "secret_key": account.get("secret_key"), "enabled": True}
    return None


async def get_mail_runtime_configs(service_id: int) -> list[dict]:
    configs = await list_mail_configs(service_id, mask_secret=False)
    for config in configs:
        config["addresses"] = await list_mail_addresses(config["id"])
    return configs


# ── MCP 用户体系 + 服务鉴权 ──

_TOKEN_PREFIX = "mcpu_"


def _gen_token() -> str:
    """生成 MCP 用户 token；带前缀便于识别、日志中好认。"""
    return _TOKEN_PREFIX + secrets.token_urlsafe(32)


def _mask_token(token: str) -> str:
    """token 脱敏：保留前缀 + 末 4 位，中间打码。"""
    if not token:
        return ""
    tail = token[-4:] if len(token) > 4 else ""
    return f"{_TOKEN_PREFIX}****{tail}"


def _mcp_user_to_dict(row, *, mask_token: bool = True) -> dict:
    d = dict(row)
    for key in ("created_at", "updated_at"):
        if d.get(key) is not None:
            d[key] = d[key].isoformat()
    raw = d.get("token") or ""
    d["token"] = _mask_token(raw) if mask_token else raw
    d["masked"] = mask_token
    return d


async def list_mcp_users(*, mask_token: bool = True) -> list[dict]:
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, token, enabled, chat_enabled, description, created_at, updated_at FROM mcp_users ORDER BY id"
        )
    return [_mcp_user_to_dict(r, mask_token=mask_token) for r in rows]


async def get_mcp_user(user_id: int, *, mask_token: bool = True) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, token, enabled, chat_enabled, description, created_at, updated_at FROM mcp_users WHERE id=$1",
            user_id,
        )
    return _mcp_user_to_dict(row, mask_token=mask_token) if row else None


async def create_mcp_user(
    name: str,
    *,
    token: str | None = None,
    description: str = "",
    enabled: bool = True,
    chat_enabled: bool = False,
) -> dict:
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    token = (token or "").strip() or _gen_token()
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO mcp_users(name, token, description, enabled, chat_enabled)
            VALUES($1, $2, $3, $4, $5)
            RETURNING id, name, token, enabled, chat_enabled, description, created_at, updated_at
            """,
            name.strip(),
            token,
            description or "",
            enabled,
            chat_enabled,
        )
    # 创建后返回真实 token，方便管理员立刻复制。
    return _mcp_user_to_dict(row, mask_token=False)


async def update_mcp_user(
    user_id: int,
    *,
    name: str | None = None,
    token: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    chat_enabled: bool | None = None,
) -> dict | None:
    """局部更新 MCP 用户。传入的字段才更新；token 传空串不覆盖（走 rotate 接口重置）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    sets: list[str] = []
    params: list[Any] = []
    idx = 1
    if name is not None:
        sets.append(f"name=${idx}"); params.append(name.strip()); idx += 1
    if token:
        sets.append(f"token=${idx}"); params.append(token.strip()); idx += 1
    if description is not None:
        sets.append(f"description=${idx}"); params.append(description); idx += 1
    if enabled is not None:
        sets.append(f"enabled=${idx}"); params.append(enabled); idx += 1
    if chat_enabled is not None:
        sets.append(f"chat_enabled=${idx}"); params.append(chat_enabled); idx += 1
    if not sets:
        return await get_mcp_user(user_id, mask_token=False)
    sets.append("updated_at=now()")
    params.append(user_id)
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            if enabled is False:
                await _strip_user_from_instances(conn, user_id)
            row = await conn.fetchrow(
                f"UPDATE mcp_users SET {', '.join(sets)} WHERE id=${idx} "
                "RETURNING id, name, token, enabled, chat_enabled, description, group_ids, created_at, updated_at",
                *params,
            )
    return _mcp_user_to_dict(row, mask_token=False) if row else None


async def rotate_mcp_user_token(user_id: int) -> dict | None:
    """重新生成 token。返回含真实 token 的用户。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE mcp_users SET token=$2, updated_at=now() WHERE id=$1
            RETURNING id, name, token, enabled, chat_enabled, description, created_at, updated_at
            """,
            user_id,
            _gen_token(),
        )
    return _mcp_user_to_dict(row, mask_token=False) if row else None


async def get_mcp_user_by_token(token: str) -> dict | None:
    """按 token 精确查用户（走 idx_mcp_users_token）。返回含真实 token 的行。

    供 cdp-bridge 聊天链路做「会话 token → 用户 → chat_enabled/绑定 agent」解析；
    仅服务端内部调用，不对外透出。
    """
    from db import PostgresClient

    token = (token or "").strip()
    if not token or not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, token, enabled, chat_enabled, description, created_at, updated_at "
            "FROM mcp_users WHERE token=$1",
            token,
        )
    return _mcp_user_to_dict(row, mask_token=False) if row else None


async def list_agents_for_mcp_user(user_id: int) -> list[dict]:
    """该 MCP 用户绑定且 enabled 的 agent 概要（历史：按 agents.mcp_user_id 反推）。

    已弃用于网页对话面板路径——面板可选 agent 现按连接的 CDP 客户端 agent_ids
    决定（见 list_agents_by_ids）。保留以兼容其它调用方。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, display_name, description FROM agents "
            "WHERE mcp_user_id=$1 AND enabled=TRUE ORDER BY id",
            user_id,
        )
    return [dict(r) for r in rows]


async def list_agents_by_ids(agent_ids: list[int]) -> list[dict]:
    """按 id 集合返回 enabled agent 概要（网页对话面板可选 agent 列表）。

    保持传入顺序无关、只返回存在且启用的；空输入返回空。
    """
    from db import PostgresClient

    ids = list(dict.fromkeys(int(a) for a in (agent_ids or [])))
    if not ids or not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, display_name, description FROM agents "
            "WHERE id=ANY($1::int[]) AND enabled=TRUE ORDER BY id",
            ids,
        )
    return [dict(r) for r in rows]


async def list_agent_ids(agent_ids: list[int]) -> list[int]:
    """返回 agent_ids 里存在且 enabled 的 id 子集（供配置层校验）。"""
    return [row["id"] for row in await list_agents_by_ids(agent_ids)]


async def list_all_agents_brief() -> list[dict]:
    """全部 enabled agent 概要，供配置契约 reference_options.agents 使用。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, display_name, description FROM agents "
            "WHERE enabled=TRUE ORDER BY id",
        )
    return [dict(r) for r in rows]


async def get_cdp_client_agent_ids(client_id: str) -> list[int] | None:
    """按 client_id 取其可操作 agent_ids。client_id = cdp_client 明细行 id。

    用户侧 CDP 客户端现在存在 ``builtin_tool_details``（detail_type='cdp_client'，
    client_id = 明细行 id，见 ``builtin_tool_store.cdp_client_present``）。旧
    ``mcp_runtime_configs`` 的 cdp_client 已随迁移废弃，故这里直接读新表——否则
    用户页存的 agent_ids 网页对话网关读不到（表错位）。

    返回 None 表示该 client 不存在或已停用；返回列表（可能为空）表示存在。
    空列表 ⇒ 该客户端不允许操作任何 agent（网页对话面板不列出任何 agent）。
    """
    from db import PostgresClient

    cid = (client_id or "").strip()
    if not cid or not PostgresClient.pool:
        return None
    try:
        detail_id = int(cid)
    except (TypeError, ValueError):
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT data FROM builtin_tool_details "
            "WHERE detail_type='cdp_client' AND id=$1 LIMIT 1",
            detail_id,
        )
    if not row:
        return None
    data = _json_value(row.get("data"), {})
    if not data.get("enabled", True):
        return []
    return _coerce_id_list(data.get("agent_ids"))


async def list_agents_for_cdp_client(client_id: str) -> list[dict]:
    """网页对话面板可选 agent：该 CDP 客户端 agent_ids 对应且 enabled 的 agent 概要。"""
    agent_ids = await get_cdp_client_agent_ids(client_id)
    if not agent_ids:
        return []
    return await list_agents_by_ids(agent_ids)


async def recompute_service_users_from_instances(service_id: int) -> list[int]:
    """按服务下所有配置实例的 user_ids 并集，回写服务级 mcp_service_users。

    方向翻转后，cdp_client / mail_account 每个实例携带「可操作用户」列表；
    该并集即为该服务连接鉴权（get_service_auth.allowed_tokens）的授权用户集。
    对没有实例携带 user_ids 的服务（如通用服务），本函数不应被调用——它们的
    授权仍由「服务管理弹层」直接 set_service_users 维护。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    union: list[int] = []
    for config_type in ("cdp_client", "mail_account"):
        for row in await list_runtime_configs(service_id, config_type):
            for uid in _coerce_id_list(row.get("user_ids"), fallback=row.get("user_id")):
                if uid not in union:
                    union.append(uid)
    return await set_service_users(service_id, union)


def _coerce_id_list(raw: Any, *, fallback: Any = None) -> list[int]:
    """规整 JSONB 里的 id 列表为去重 int 列表；兼容旧单值 fallback。"""
    items = raw if isinstance(raw, list) else None
    if items is None and fallback not in (None, ""):
        items = [fallback]
    out: list[int] = []
    for item in items or []:
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if value not in out:
            out.append(value)
    return out


_STRIP_USER_FROM_INSTANCES_SQL = """
UPDATE mcp_runtime_configs
SET data = jsonb_set(
        data,
        '{user_ids}',
        COALESCE((
            SELECT jsonb_agg(elem)
            FROM jsonb_array_elements(data->'user_ids') elem
            WHERE elem <> to_jsonb($1::int)
        ), '[]'::jsonb)
    ),
    updated_at = now()
WHERE config_type IN ('cdp_client', 'mail_account')
  AND jsonb_typeof(data->'user_ids') = 'array'
  AND data->'user_ids' @> to_jsonb($1::int)
"""


async def _strip_user_from_instances(conn, user_id: int) -> None:
    """从所有 cdp_client / mail_account 的 user_ids 数组里移除该用户 id。

    方向翻转后「可操作用户」存在实例的 user_ids 里；用户删除/停用时需同步清理，
    否则会残留失效 id（虽然运行时映射与 get_service_auth 都会按 enabled 过滤，
    但保持数据整洁避免误导）。
    """
    await conn.execute(_STRIP_USER_FROM_INSTANCES_SQL, int(user_id))


async def delete_mcp_user(user_id: int) -> bool:
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            await _strip_user_from_instances(conn, user_id)
            result = await conn.execute("DELETE FROM mcp_users WHERE id=$1", user_id)
    return result.endswith("0") is False


async def list_service_users(service_id: int) -> list[int]:
    """返回某服务已授权的 MCP 用户 id 列表。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id FROM mcp_service_users WHERE service_id=$1 ORDER BY user_id",
            service_id,
        )
    return [r["user_id"] for r in rows]


async def list_services_for_mcp_user(user_id: int) -> list[int]:
    """Return service ids currently authorized for one shared MCP user."""
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT service_id FROM mcp_service_users WHERE user_id=$1 ORDER BY service_id", user_id
        )
    return [row["service_id"] for row in rows]


async def set_services_for_mcp_user(user_id: int, service_ids: list[int]) -> tuple[list[int], list[int]]:
    """Atomically replace one user's allowed services and return (before, after)."""
    from db import PostgresClient
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    unique_ids = list(dict.fromkeys(int(service_id) for service_id in service_ids))
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            before_rows = await conn.fetch(
                "SELECT service_id FROM mcp_service_users WHERE user_id=$1", user_id
            )
            before = [row["service_id"] for row in before_rows]
            if unique_ids:
                found_rows = await conn.fetch(
                    "SELECT id FROM mcp_services WHERE id=ANY($1::int[])", unique_ids
                )
                found = {row["id"] for row in found_rows}
                missing = sorted(set(unique_ids) - found)
                if missing:
                    raise ValueError(f"MCP services not found: {missing}")
            removed = set(before) - set(unique_ids)
            if removed:
                await conn.execute(
                    "DELETE FROM mcp_runtime_configs WHERE config_type='cdp_client' AND data->>'user_id'=$1 AND service_id=ANY($2::int[])",
                    str(user_id), list(removed),
                )
            await conn.execute("DELETE FROM mcp_service_users WHERE user_id=$1", user_id)
            for service_id in unique_ids:
                await conn.execute(
                    "INSERT INTO mcp_service_users(service_id, user_id) VALUES($1, $2)",
                    service_id, user_id,
                )
    return before, unique_ids


async def set_service_users(service_id: int, user_ids: list[int]) -> list[int]:
    """全量替换某服务的授权用户（事务内 DELETE + INSERT）。

    只写授权关系本身。cdp_client/mail_account 实例的清理由用户删除/停用路径负责，
    不在此处联动删除实例（服务级用户集现在由实例 user_ids 反推，见
    recompute_service_users_from_instances）。只插入仍存在的用户，避免 FK 冲突。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    unique_ids = list(dict.fromkeys(int(u) for u in user_ids))
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            if unique_ids:
                existing_rows = await conn.fetch(
                    "SELECT id FROM mcp_users WHERE id=ANY($1::int[])", unique_ids,
                )
                existing = {row["id"] for row in existing_rows}
                unique_ids = [uid for uid in unique_ids if uid in existing]
            await conn.execute("DELETE FROM mcp_service_users WHERE service_id=$1", service_id)
            for uid in unique_ids:
                await conn.execute(
                    "INSERT INTO mcp_service_users(service_id, user_id) VALUES($1, $2) "
                    "ON CONFLICT(service_id, user_id) DO NOTHING",
                    service_id,
                    uid,
                )
    return await list_service_users(service_id)


async def set_service_auth_enabled(service_id: int, enabled: bool) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mcp_services SET auth_enabled=$2, updated_at=now() WHERE id=$1 RETURNING *",
            service_id,
            enabled,
        )
    return service_row_to_dict(row) if row else None


async def get_service_auth(service_id: int) -> dict:
    """Return the service auth snapshot and non-secret authorized user IDs.

    ``allowed_tokens`` is runtime-only authentication material. API responses may
    use ``allowed_user_ids`` to expose identities without serializing tokens.
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return {"auth_enabled": False, "allowed_tokens": set(), "allowed_user_ids": set()}
    async with PostgresClient.pool.acquire() as conn:
        enabled = await conn.fetchval(
            "SELECT auth_enabled FROM mcp_services WHERE id=$1", service_id
        )
        rows = await conn.fetch(
            """
            SELECT u.id, u.token FROM mcp_service_users su
            JOIN mcp_users u ON u.id = su.user_id
            WHERE su.service_id=$1 AND u.enabled=TRUE
            """,
            service_id,
        )
    return {
        "auth_enabled": bool(enabled),
        "allowed_tokens": {r["token"] for r in rows},
        "allowed_user_ids": {r["id"] for r in rows},
    }


# CDP session grants were removed: pages are owned exclusively by their
# authenticated client and cannot be borrowed across clients or users.
