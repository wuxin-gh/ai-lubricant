"""Database helpers for MCP Runtime plugins and versions.

MCP Runtime keeps service metadata in the existing mcp_services table and stores
custom/plugin revisions in mcp_plugin_versions. Versions are immutable; a
service's active_version_id points at the revision currently published by the
runtime.
"""
from __future__ import annotations

import json
import logging
import secrets
import uuid
from typing import Any

logger = logging.getLogger(__name__)


_VERSION_KEYS = ("created_at", "security_checked_at")
_SERVICE_TIME_KEYS = (
    "created_at", "updated_at", "tools_cached_at", "runtime_last_ping",
    # 安装编排时间戳（Phase 2）：created->configuring->starting->testing->ready
    "configured_at", "started_at", "tested_at", "ready_at",
)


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
    """List internal MCP services with binding state for one group.
    Excludes built-in services (cdp-bridge, mail) which are user-owned, not group-level.
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []

    gid = str(group_id).strip()
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT * FROM mcp_services
            WHERE template=FALSE
              AND builtin = FALSE
            ORDER BY builtin DESC, id ASC
        """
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
    """Grant exactly ``service_ids`` to one group without touching other groups.

    Built-in services are user-owned resources and cannot be group-authorized.
    """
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
                    """
                    UPDATE mcp_services
                    SET group_ids = group_ids || to_jsonb($1::text), updated_at=now()
                    WHERE id = ANY($2::int[])
                      AND builtin = FALSE
                      AND template = FALSE
                      AND NOT (group_ids ? $1)
                    """,
                    gid, selected,
                )
            else:
                await conn.execute(
                    "UPDATE mcp_services SET group_ids = group_ids - $1, updated_at=now() WHERE group_ids ? $1",
                    gid,
                )
            # Clean up bindings created before built-ins were excluded.
            await conn.execute(
                "UPDATE mcp_services SET group_ids = group_ids - $1, updated_at=now() "
                "WHERE group_ids ? $1 AND builtin = TRUE",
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


async def list_catalog() -> list[dict]:
    """市场目录：自带模板 + 系统内置服务。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT * FROM mcp_services
            WHERE template=TRUE OR (builtin=TRUE AND source='system')
            ORDER BY source NULLS LAST, category, name
            """
        )
    return [service_row_to_dict(row) for row in rows]


async def toggle_service_enabled(service_id: int) -> dict | None:
    """翻转 enabled，返回更新后的服务行。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mcp_services SET enabled = NOT enabled, updated_at=now() "
            "WHERE id=$1 RETURNING *",
            service_id,
        )
    return service_row_to_dict(row) if row else None


# mcp_services 写操作的归一化出口：列名 → 是否 JSONB。INSERT/UPDATE 经此函数，
# 路由层不再直接拼 SQL，字段反序列化统一在 service_row_to_dict 收口。
_JSONB_SERVICE_FIELDS = frozenset({"args", "env_template", "headers", "tools_cache", "group_ids"})


async def create_service(fields: dict) -> dict:
    """插入一条 mcp_services 行，返回归一化后的服务字典。

    fields 的 key 必须是合法列名；JSONB 字段调用方传 Python 对象，这里负责序列化。
    name 冲突抛 LookupError，调用方据此回 409。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    cols = list(fields.keys())
    placeholders: list[Any] = []
    values: list[Any] = []
    for i, col in enumerate(cols, start=1):
        placeholders.append(f"${i}{'::jsonb' if col in _JSONB_SERVICE_FIELDS else ''}")
        value = fields[col]
        values.append(json.dumps(value, ensure_ascii=False) if col in _JSONB_SERVICE_FIELDS else value)
    col_sql = ", ".join(cols)
    ph_sql = ", ".join(placeholders)
    try:
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"INSERT INTO mcp_services({col_sql}) VALUES({ph_sql}) RETURNING *",
                *values,
            )
    except Exception as e:
        if "unique" in str(e).lower() or "duplicate" in str(e).lower():
            raise LookupError(f"MCP service name already exists") from e
        raise
    return service_row_to_dict(row)


async def patch_service(service_id: int, updates: dict) -> dict | None:
    """局部更新 mcp_services，updates 的 key 是列名、value 是 Python 对象。

    JSONB 字段自动序列化。空 updates 直接返回当前行。返回更新后的归一化服务字典
    （不存在返回 None）。这是 mcp_services 写操作的统一收口，路由层不要自己拼 SET 子句。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    if not updates:
        return await get_service(service_id)
    sets: list[str] = []
    params: list[Any] = [service_id]
    idx = 2
    for col, value in updates.items():
        sets.append(f"{col}=${idx}{'::jsonb' if col in _JSONB_SERVICE_FIELDS else ''}")
        params.append(json.dumps(value, ensure_ascii=False) if col in _JSONB_SERVICE_FIELDS else value)
        idx += 1
    sets.append("updated_at=now()")
    sql = f"UPDATE mcp_services SET {', '.join(sets)} WHERE id=$1 RETURNING *"
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
    return service_row_to_dict(row) if row else None


async def delete_service(service_id: int, *, allow_builtin: bool = False) -> bool:
    """删除一条 mcp_services。内置服务默认拒绝（allow_builtin=False 时）。

    返回是否真的删了一行。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        if not allow_builtin:
            builtin = await conn.fetchval("SELECT builtin FROM mcp_services WHERE id=$1", service_id)
            if builtin:
                raise PermissionError("Cannot delete builtin MCP service")
        result = await conn.execute("DELETE FROM mcp_services WHERE id=$1", service_id)
    return result.endswith(" 1")


async def delete_service_owned(service_id: int, user_id: str) -> bool:
    """用户侧删除：限定 owner。返回是否真的删了一行。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM mcp_services WHERE id=$1 AND user_id=$2", service_id, user_id,
        )
    return result.endswith(" 1")


async def set_deploy_scope(service_id: int, scope: str, *, install_state: str | None = None, install_step: str | None = None) -> dict | None:
    """改 deploy_scope（形态切换：server↔session↔node_hosted）。可选一并改安装态。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    sets: list[str] = ["deploy_scope=$2", "updated_at=now()"]
    params: list[Any] = [service_id, scope]
    idx = 3
    if install_state is not None:
        sets.append(f"install_state=${idx}")
        params.append(install_state)
        idx += 1
    if install_step is not None:
        sets.append(f"install_step=${idx}")
        params.append(install_step)
        idx += 1
    sql = f"UPDATE mcp_services SET {', '.join(sets)} WHERE id=$1 RETURNING *"
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
    return service_row_to_dict(row) if row else None


async def set_tools_cache(service_id: int, tools: list[dict]) -> None:
    """刷新 tools_cache（tools/list 发现结果）。无返回；不存在则静默。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE mcp_services SET tools_cache=$1::jsonb, tools_cached_at=now(), updated_at=now() WHERE id=$2",
            json.dumps(tools or [], ensure_ascii=False), service_id,
        )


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


# ── 安装编排状态（Phase 2）──
#
# install_state 与 runtime_status 语义不同，不要混：
#   install_state：安装进度 created->configuring->starting->testing->ready|error
#   runtime_status：运行态 stopped|loaded|error|restarting
# session 形态（stdio 会话内）不走安装流程，直接标 ready。

# 进入某状态时一并打的时间戳，缺失的保持原样
_INSTALL_STATE_STAMPS = {
    "configuring": "configured_at",
    "starting": "started_at",
    "testing": "tested_at",
    "ready": "ready_at",
}


async def mark_install_state(
    service_id: int,
    state: str,
    *,
    step: str = "",
    error: str = "",
) -> dict | None:
    """更新 install_state，并按状态打对应时间戳。error 时写 install_error。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    stamp_col = _INSTALL_STATE_STAMPS.get(state)
    sets = ["install_state=$2", "install_step=$3", "install_error=$4", "updated_at=now()"]
    params: list[Any] = [service_id, state, step[:200], error[:4000]]
    if stamp_col:
        sets.append(f"{stamp_col}=now()")
    sql = f"UPDATE mcp_services SET {', '.join(sets)} WHERE id=$1 RETURNING *"
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
    return service_row_to_dict(row) if row else None


async def mark_host_state(
    service_id: int,
    *,
    node_id: str | None = None,
    port: int | None = None,
    pid: int | None = None,
    status: str | None = None,
) -> dict | None:
    """更新 node_hosted 形态的托管信息（哪个节点、哪个端口、进程存活）。

    只更新显式传入的字段：节点掉线时只改 host_status，不能把 node_id/port 一并清掉，
    否则节点回来后无法对账重拉（要靠 node_id+port 找回那个进程）。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    sets: list[str] = ["updated_at=now()"]
    params: list[Any] = [service_id]
    idx = 2
    for col, value in (
        ("host_node_id", node_id),
        ("host_port", port),
        ("host_pid", pid),
        ("host_status", status),
    ):
        if value is not None:
            sets.append(f"{col}=${idx}")
            params.append(value)
            idx += 1
    if len(sets) == 1:
        return await get_service(service_id)
    sql = f"UPDATE mcp_services SET {', '.join(sets)} WHERE id=$1 RETURNING *"
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
    return service_row_to_dict(row) if row else None


async def list_node_hosted(node_id: str = "") -> list[dict]:
    """列出 node_hosted 形态的服务（可按节点过滤）。节点掉线对账 / 重启重拉用。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        if node_id:
            rows = await conn.fetch(
                "SELECT * FROM mcp_services WHERE deploy_scope='node_hosted' AND host_node_id=$1",
                node_id,
            )
        else:
            rows = await conn.fetch("SELECT * FROM mcp_services WHERE deploy_scope='node_hosted'")
    return [service_row_to_dict(r) for r in rows]


async def allocate_host_port(node_id: str, *, start: int = 47000, end: int = 47999) -> int:
    """给节点上的新托管进程分配一个未被本节点其他托管服务占用的端口。

    只避开我们自己记账的端口——节点上其他进程占用无法从服务端看到，那种冲突由节点侧
    启动失败上报（install_state=error），比在服务端猜更诚实。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return start
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT host_port FROM mcp_services WHERE host_node_id=$1 AND host_port IS NOT NULL",
            node_id,
        )
    used = {int(r["host_port"]) for r in rows if r["host_port"]}
    for port in range(start, end + 1):
        if port not in used:
            return port
    raise RuntimeError(f"节点 {node_id} 上没有可用的托管端口（{start}-{end} 已用尽）")


async def get_install_state(service_id: int) -> dict | None:
    """读单个服务的安装状态字段（前端轮询用）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, deploy_scope, install_state, install_step, install_error, "
            "configured_at, started_at, tested_at, ready_at, "
            "host_node_id, host_port, host_status FROM mcp_services WHERE id=$1",
            service_id,
        )
    return service_row_to_dict(row) if row else None


# ── MCP Runtime 统一配置 ──

ALLOWED_RUNTIME_CONFIG_TYPES = frozenset({
    "env_var", "mail_account", "mail_address", "cdp_driver", "cdp_client",
    "device_driver", "device",
})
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
    for key in ("created_at", "updated_at", "expires_at"):
        if d.get(key) is not None:
            d[key] = d[key].isoformat()
    usage_type = d.get("usage_type") or "external"
    # agent/task 永不返回明文 token；external 按 mask_token 决定。
    force_mask = usage_type in ("agent", "task")
    raw = d.get("token") or ""
    hint = d.get("token_hint") or (_mask_token(raw) if raw else "")
    d["token"] = hint if (mask_token or force_mask) else raw
    d.pop("token_hash", None)
    d["masked"] = mask_token or force_mask
    d.setdefault("usage_type", usage_type)
    return d


def _principal_row_to_dict(row) -> dict:
    d = dict(row)
    for key in ("created_at", "updated_at", "expires_at"):
        if d.get(key) is not None:
            d[key] = d[key].isoformat()
    d.pop("token", None)
    d.pop("token_hash", None)
    d["token"] = d.get("token_hint") or ""
    d["masked"] = True
    d.setdefault("usage_type", "external")
    return d


# token 可见性策略：agent/task 永不返回明文；external 在创建/轮换时返回一次。
USAGE_TYPES = ("agent", "external", "task")


def _should_expose_plaintext(usage_type: str) -> bool:
    return (usage_type or "external") == "external"


def _select_columns() -> str:
    return (
        "id, name, enabled, chat_enabled, description, token_hint, token_status, "
        "expires_at, owner_user_id, usage_type, created_at, updated_at"
    )


async def list_owned_mcp_principals(owner_user_id: str) -> list[dict]:
    """列出平台用户可见的 MCP principals；永不返回明文或 token hash。

    口径：自建(external 等 owner_user_id=$1) 归属创建者；平台级 agent/task
    principal（owner_user_id IS NULL）对用户侧可见——它们绑定公共 Agent/任务，
    不属于某个用户但仍需在用户侧 MCP 用户列表展示。管理端 /mcp/users 只列平台级
    external（agent/task 是会话级身份，不在管理端混显）。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_select_columns()} FROM mcp_users "
            "WHERE owner_user_id=$1 "
            "OR (owner_user_id IS NULL AND usage_type IN ('agent','task')) "
            "ORDER BY id",
            str(owner_user_id),
        )
    return await enrich_principal_descriptions([_principal_row_to_dict(row) for row in rows])


# agent/task principal 的备注展示长度：名字（task-6a3092e9）看不出在做什么，
# 用它绑定的任务内容 / Agent 名替代，截断到这个长度。
_PRINCIPAL_DESC_MAX = 40


async def enrich_principal_descriptions(principals: list[dict]) -> list[dict]:
    """把 agent/task principal 的 description 换成「它在做什么」。

    - task：绑定该 principal 的任务的 content（第一个问题）前 N 字
    - agent：绑定该 principal 的 Agent 的 display_name/name
      （Agent 的首条会话消息在 ClickHouse，跨库不 join；Agent 名本身可读）

    external 不动（用户自己填的备注）。查不到绑定关系时保留原 description。
    """
    from db import PostgresClient

    if not principals or not PostgresClient.pool:
        return principals
    task_ids = [int(p["id"]) for p in principals if p.get("usage_type") == "task"]
    agent_ids = [int(p["id"]) for p in principals if p.get("usage_type") == "agent"]
    if not task_ids and not agent_ids:
        return principals

    desc_by_principal: dict[int, str] = {}
    async with PostgresClient.pool.acquire() as conn:
        if task_ids:
            # mc_tasks 与 mcp_users 同库（user_platform 的 Tortoise 表建在同一 PG）。
            try:
                rows = await conn.fetch(
                    "SELECT mcp_user_id, content FROM mc_tasks "
                    "WHERE mcp_user_id = ANY($1::int[])",
                    task_ids,
                )
                for row in rows:
                    text = (row["content"] or "").strip().replace("\n", " ")
                    if text:
                        desc_by_principal[int(row["mcp_user_id"])] = text[:_PRINCIPAL_DESC_MAX]
            except Exception:  # noqa: BLE001 — 表缺失/未启用 compat 时保留原 description
                pass
        if agent_ids:
            try:
                rows = await conn.fetch(
                    "SELECT mcp_user_id, display_name, name FROM agents "
                    "WHERE mcp_user_id = ANY($1::int[])",
                    agent_ids,
                )
                for row in rows:
                    text = (row["display_name"] or row["name"] or "").strip()
                    if text:
                        desc_by_principal[int(row["mcp_user_id"])] = text[:_PRINCIPAL_DESC_MAX]
            except Exception:  # noqa: BLE001
                pass

    for p in principals:
        new_desc = desc_by_principal.get(int(p["id"]))
        if new_desc:
            p["description"] = new_desc
    return principals


async def get_owned_mcp_principal(principal_id: int, owner_user_id: str) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_select_columns()} FROM mcp_users "
            "WHERE id=$1 AND owner_user_id=$2",
            int(principal_id), str(owner_user_id),
        )
    return _principal_row_to_dict(row) if row else None


async def get_principal_connection_token(principal_id: int, owner_user_id: str) -> str | None:
    """读取某 principal 的明文 token（连接信息用），带归属校验。

    明文来源只有 token 列（旧数据/管理端旧链路写入）；新链路 token 列为 NULL、
    只存 hash——此时返回 None，前端降级为提示轮换。agent/task 永不返回明文。
    归属口径与 get_manageable_mcp_principal 一致：自有 + 平台级 agent/task 可管理。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT token, usage_type FROM mcp_users "
            "WHERE id=$1 AND (owner_user_id=$2 OR owner_user_id IS NULL)",
            int(principal_id), str(owner_user_id),
        )
    if row is None:
        return None
    if (row.get("usage_type") or "external") in ("agent", "task"):
        return None
    return row.get("token") or None


async def get_manageable_mcp_principal(principal_id: int, owner_user_id: str) -> dict | None:
    """读取可被某用户管理的 principal 脱敏 DTO。

    与 ``get_owned_mcp_principal`` 的区别：平台级 principal（owner_user_id IS
    NULL，绑定公共 Agent）对所有登录用户开放管理——公共 Agent 本身允许用户配置，
    其 principal 的 grants 需要同样可读可改。其它 principal 仍要求 owner 匹配。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_select_columns()} FROM mcp_users "
            "WHERE id=$1 AND (owner_user_id=$2 OR owner_user_id IS NULL)",
            int(principal_id), str(owner_user_id),
        )
    return _principal_row_to_dict(row) if row else None


async def create_owned_mcp_principal(
    owner_user_id: str, name: str, *, description: str = "", enabled: bool = True,
    usage_type: str = "external",
) -> dict:
    """创建用户自有 principal；明文 token 只注入本次返回值，不落库。

    usage_type 默认 external；agent/task 由各自入口传入。external 创建时返回明文，
    agent/task 不返回明文（masked=True，token=hint）。
    """
    from db import PostgresClient

    if usage_type not in USAGE_TYPES:
        raise ValueError("invalid usage_type")
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    token = _gen_token()
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            INSERT INTO mcp_users(
                name, token, token_hash, token_hint, token_status,
                owner_user_id, description, enabled, chat_enabled, usage_type
            ) VALUES($1, $2, $3, $4, 'active', $5, $6, $7, FALSE, $8)
            RETURNING {_select_columns()}
            """,
            # 2026-11-21：明文落库（agent/task/external 全部）——派发链路直接读
            # 明文拼 wire spec，废除「每次现签/rotate 取明文」的自设约束。这是
            # 平台自管的服务间凭据（与节点下发的 LLM key 同安全等级），前端
            # DTO 永远只回 hint（_select_columns 不含 token 列），不外泄。
            name.strip(), token, hash_runtime_token(token), runtime_token_hint(token),
            str(owner_user_id), description or "", bool(enabled), usage_type,
        )
    result = _principal_row_to_dict(row)
    if _should_expose_plaintext(usage_type):
        result["token"] = token
        result["masked"] = False
    return result


async def update_owned_mcp_principal(
    principal_id: int, owner_user_id: str, *, name: str | None = None,
    description: str | None = None, enabled: bool | None = None,
) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    sets: list[str] = []
    params: list[Any] = []
    for field, value in (("name", name.strip() if name is not None else None),
                         ("description", description), ("enabled", enabled)):
        if value is not None:
            params.append(value)
            sets.append(f"{field}=${len(params)}")
    if not sets:
        return await get_owned_mcp_principal(principal_id, owner_user_id)
    sets.append("updated_at=now()")
    params.extend((int(principal_id), str(owner_user_id)))
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE mcp_users SET {', '.join(sets)} "
            f"WHERE id=${len(params)-1} AND owner_user_id=${len(params)} "
            "RETURNING id, name, enabled, chat_enabled, description, token_hint, token_status, "
            "expires_at, owner_user_id, created_at, updated_at",
            *params,
        )
    return _principal_row_to_dict(row) if row else None


async def update_manageable_mcp_principal(
    principal_id: int, owner_user_id: str, *, name: str | None = None,
    description: str | None = None, enabled: bool | None = None,
) -> dict | None:
    """与 ``update_owned_mcp_principal`` 同语义，但 owner 匹配放宽到 ``owner_user_id
    IS NULL``（平台级 principal）。

    调用方必须先用 ``get_manageable_mcp_principal`` 确认 usage_type 允许用户侧写——
    平台 external principal 是管理端专属配置，不能走这里。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    sets: list[str] = []
    params: list[Any] = []
    for field, value in (("name", name.strip() if name is not None else None),
                         ("description", description), ("enabled", enabled)):
        if value is not None:
            params.append(value)
            sets.append(f"{field}=${len(params)}")
    if not sets:
        return await get_manageable_mcp_principal(principal_id, owner_user_id)
    sets.append("updated_at=now()")
    params.extend((int(principal_id), str(owner_user_id)))
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE mcp_users SET {', '.join(sets)} "
            f"WHERE id=${len(params)-1} "
            f"AND (owner_user_id=${len(params)} OR owner_user_id IS NULL) "
            f"RETURNING {_select_columns()}",
            *params,
        )
    return _principal_row_to_dict(row) if row else None


async def rotate_owned_mcp_principal_token(principal_id: int, owner_user_id: str) -> dict | None:
    """轮换 principal token；旧 hash 原子失效，明文只返回一次。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    token = _gen_token()
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE mcp_users
            SET token=NULL, token_hash=$3, token_hint=$4, token_status='active', updated_at=now()
            WHERE id=$1 AND owner_user_id=$2
            RETURNING {_select_columns()}
            """,
            int(principal_id), str(owner_user_id), hash_runtime_token(token), runtime_token_hint(token),
        )
    if not row:
        return None
    result = _principal_row_to_dict(row)
    if _should_expose_plaintext(result.get("usage_type", "external")):
        result["token"] = token
        result["masked"] = False
    return result


async def set_owned_mcp_principal_token_status(
    principal_id: int, owner_user_id: str, status: str,
) -> dict | None:
    from db import PostgresClient

    if status not in ("active", "disabled"):
        raise ValueError("unsupported principal token status")
    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE mcp_users SET token_status=$3, updated_at=now()
            WHERE id=$1 AND owner_user_id=$2
            RETURNING {_select_columns()}
            """,
            int(principal_id), str(owner_user_id), status,
        )
    return _principal_row_to_dict(row) if row else None


async def create_platform_mcp_principal(
    name: str, *, description: str = "", enabled: bool = True, chat_enabled: bool = False,
    usage_type: str = "external",
) -> dict:
    """管理端创建平台级 principal（owner_user_id=NULL）。

    usage_type 只允许 agent|external；task 由任务服务内部建。external 返回明文 token 一次；
    agent 不返回明文（masked=True）。明文 token 均不落库。
    """
    from db import PostgresClient

    if usage_type not in ("agent", "external"):
        raise ValueError("invalid usage_type")
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    token = _gen_token()
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            INSERT INTO mcp_users(
                name, token, token_hash, token_hint, token_status,
                owner_user_id, description, enabled, chat_enabled, usage_type
            ) VALUES($1, NULL, $2, $3, 'active', NULL, $4, $5, $6, $7)
            RETURNING {_select_columns()}
            """,
            name.strip(), hash_runtime_token(token), runtime_token_hint(token),
            description or "", bool(enabled), bool(chat_enabled), usage_type,
        )
    result = _principal_row_to_dict(row)
    if _should_expose_plaintext(usage_type):
        result["token"] = token
        result["masked"] = False
    return result


async def set_mcp_user_token_status(user_id: int, status: str) -> dict | None:
    """管理端禁用/启用 principal token（token_status: active|disabled）。"""
    if status not in ("active", "disabled"):
        raise ValueError("unsupported principal token status")
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE mcp_users SET token_status=$2, updated_at=now()
            WHERE id=$1
            RETURNING {_select_columns()}
            """,
            int(user_id), status,
        )
    return _principal_row_to_dict(row) if row else None


async def delete_owned_mcp_principal(principal_id: int, owner_user_id: str) -> bool:
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM mcp_users WHERE id=$1 AND owner_user_id=$2",
            int(principal_id), str(owner_user_id),
        )
    return result.endswith(" 1")


# ── 任务/agent 内部生命周期助手 ──────────────────────────────────────
# 这些由使用方（task_service / agent 入口）调用，创建 usage_type=task 的普通 principal。
# mcp_users 不反向存使用方关系；使用方在自己表里持有 mcp_user_id。

async def create_task_mcp_principal(owner_user_id: str, name: str, *, description: str = "") -> int:
    """任务创建时建一个普通 task principal；返回 principal id。

    token 明文不返回（task token 对使用侧全程隐藏）。操作参数（如绑定的 CDP
    客户端 / 邮箱账户）由调用方随后通过 set_principal_params 写入。
    """
    principal = await create_owned_mcp_principal(
        owner_user_id, name, description=description or "task principal",
        enabled=True, usage_type="task",
    )
    return int(principal["id"])


async def create_agent_mcp_principal(owner_user_id: str, name: str, *, description: str = "") -> int:
    """Agent 创建时建一个普通 agent principal；返回 principal id。

    token 明文不返回（agent token 对使用侧全程隐藏）。操作参数（绑定的 CDP
    客户端 / 邮箱账户等）由用户在 Agent 入口通过 set_principal_params 配置。
    """
    principal = await create_owned_mcp_principal(
        owner_user_id, name, description=description or "agent principal",
        enabled=True, usage_type="agent",
    )
    return int(principal["id"])


async def set_principal_enabled(principal_id: int, enabled: bool) -> bool:
    """启用/禁用整个 principal（task 暂停/结束的安全闭环用）。owner 无关。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE mcp_users SET enabled=$2, updated_at=now() WHERE id=$1",
            int(principal_id), bool(enabled),
        )
    return result.endswith(" 1")


async def delete_mcp_principal(principal_id: int) -> bool:
    """按 id 删除 principal（task 删除时调用）。owner 无关；FK 级联清 grants。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute("DELETE FROM mcp_users WHERE id=$1", int(principal_id))
    return result.endswith(" 1")


async def get_mcp_principal(principal_id: int) -> dict | None:
    """按 id 读取单个 principal 的脱敏 DTO（与用户侧列表同序列化器）。

    owner 无关；调用方已在路由层做 ownership 校验。永不返回明文 token。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_select_columns()} FROM mcp_users WHERE id=$1",
            int(principal_id),
        )
    return _principal_row_to_dict(row) if row else None


async def get_mcp_principal_usage_type(principal_id: int) -> str | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT usage_type FROM mcp_users WHERE id=$1", int(principal_id),
        )
    return value


# 调用者拿到 mcp_id 不能直接用：agent 勾选 / 任务勾选 / 外部 grant 保存都必须先过这里。
# 三条任一成立即放行：自己的个人服务 / 所在分组被授权 / 显式 principal grant。

async def _user_group_ids(user_id: str | None) -> list[str]:
    """调用者所在分组 id —— **已退役**（2026-11 权限收敛）。

    分组概念删除后恒返回空列表：MCP 服务可用性只剩「自己的个人服务」与
    「显式 principal grant」两条路（见 :func:`can_use_service`）。函数保留是
    为了让既有调用点与测试注入点不改形状。
    """
    return []


async def can_use_service(*, user_id: str | None, service_id: int, groups: list[str] | None = None) -> bool:
    """调用者能否使用某 MCP 服务。

    1. 自己的个人服务：mcp_services.user_id == user_id
    2. 分组授权：mcp_services.group_ids ∩ groups 非空
    3. 显式 grant：该 user_id 拥有的 principal 对该 service 有 enabled、child_mode<>none 的 grant
    user_id 为 None（管理员）→ 全量放行。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    if user_id is None:
        return True
    gid_list = [str(g) for g in (groups if groups is not None else await _user_group_ids(user_id))]
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, group_ids, builtin FROM mcp_services WHERE id=$1",
            int(service_id),
        )
    if not row:
        return False
    if bool(row.get("builtin")):
        # 内置工具（cdp-bridge/mail/device-control）是平台提供的能力，不需要
        # 额外的 service grant 才能进入创建任务/编辑器的「添加 MCP」候选；真正
        # 能操作哪些浏览器/邮箱/设备由工具插件读取 principal 的 param grants
        # 校验。否则 authorization/options 虽然正确返回了内置工具，用户点选时
        # 会在 normalize_mcp_bindings 这里被错误判成 mcp_not_authorized。
        return True
    # 1. 自己的个人服务
    if row["user_id"] is not None and str(row["user_id"]) == str(user_id):
        return True
    # 2. 分组授权（group_ids 是 JSONB 字符串数组，用 ?| 交集）
    svc_groups = [str(g) for g in (row["group_ids"] or [])]
    if gid_list and any(g in svc_groups for g in gid_list):
        return True
    # 3. 服务级授权（mcp_grants 的 service 行：该用户的某个 principal 被授权该服务）
    async with PostgresClient.pool.acquire() as conn:
        granted = await conn.fetchval(
            """
            SELECT 1 FROM mcp_grants g
            JOIN mcp_users u ON u.id=g.principal_id
            WHERE g.grant_key=$1 AND g.grant_value=$2
              AND u.owner_user_id=$3 AND u.enabled=TRUE
            LIMIT 1
            """,
            GRANT_SERVICE_KEY, str(int(service_id)), str(user_id),
        )
    return bool(granted)


async def usable_service_ids(
    *, user_id: str | None, services: list[dict], groups: list[str] | None = None
) -> set[int]:
    """一次批量算出 ``services`` 里调用者可用的 service id 集合（消除 N+1）。

    与 :func:`can_use_service` 同语义：user_id 为 None（管理员）全量；否则
    builtin / 自己 / 分组授权在内存判定，剩下的「显式 principal grant」只发一条
    ``mcp_grants JOIN mcp_users`` 查询一次性取回。供 authorization/options 这类
    需要过滤整个服务列表的端点使用，避免逐条 ``can_use_service`` 打库。
    """
    if user_id is None:
        return {int(s["id"]) for s in services}
    gid_list = [str(g) for g in (groups if groups is not None else await _user_group_ids(user_id))]
    gid_set = set(gid_list)
    usable: set[int] = set()
    grant_candidates: list[int] = []
    for s in services:
        sid = int(s["id"])
        if bool(s.get("builtin")):
            usable.add(sid)
            continue
        svc_owner = s.get("user_id")
        if svc_owner is not None and str(svc_owner) == str(user_id):
            usable.add(sid)
            continue
        svc_groups = [str(g) for g in (s.get("group_ids") or [])]
        if gid_set and any(g in gid_set for g in svc_groups):
            usable.add(sid)
            continue
        grant_candidates.append(sid)
    if grant_candidates:
        usable |= await _granted_service_ids(user_id, grant_candidates)
    return usable


async def _granted_service_ids(user_id: str, service_ids: list[int]) -> set[int]:
    """显式 principal grant 命中集合（一条查询）。service_ids 为空时直接返回空集。"""
    from db import PostgresClient

    if not PostgresClient.pool or not service_ids:
        return set()
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT g.grant_value FROM mcp_grants g
            JOIN mcp_users u ON u.id = g.principal_id
            WHERE g.grant_key=$1
              AND g.grant_value = ANY($2::text[])
              AND u.owner_user_id=$3 AND u.enabled=TRUE
            """,
            GRANT_SERVICE_KEY, [str(int(s)) for s in service_ids], str(user_id),
        )
    out: set[int] = set()
    for row in rows:
        try:
            out.add(int(row["grant_value"]))
        except (TypeError, ValueError):
            continue
    return out


async def can_use_principal(*, user_id: str | None, principal_id: int) -> bool:
    """调用者能否绑定某 principal：
    - user_id 为 None（管理员）→ 放行
    - principal.owner_user_id == user_id（自己的）→ 放行
    - owner_user_id IS NULL 的平台 principal → 仅管理员可用（上面已放行）
    其余 → 拒绝。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    if user_id is None:
        return True
    async with PostgresClient.pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id FROM mcp_users WHERE id=$1", int(principal_id),
        )
    if owner is None:
        return False  # 平台 principal，非管理员不能绑
    return str(owner) == str(user_id)


def _param_row_to_dict(row) -> dict:
    d = dict(row)
    if d.get("created_at") is not None:
        d["created_at"] = d["created_at"].isoformat()
    return d


async def list_principal_params(principal_id: int) -> list[dict]:
    """返回 principal 的全部操作参数 [{param_key, param_value, created_at}]。

    读 mcp_grants 的 param 行（grant_key != 'service'）。多值语义已天然支持：
    同一 param_key 多行 = 绑多个实例；旧 UNIQUE(principal_id, param_key) 单值
    约束随存储迁移解除。调用方（如 set_principal_params 的单值写入）各自维持
    自己的语义，数据层不再锁死。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT grant_key AS param_key, grant_value AS param_value, created_at "
            "FROM mcp_grants WHERE principal_id=$1 AND grant_key<>$2 ORDER BY grant_key, id",
            int(principal_id), GRANT_SERVICE_KEY,
        )
    return [_param_row_to_dict(r) for r in rows]


async def get_principal_param(principal_id: int, key: str) -> str | None:
    """driver 鉴权定位用：取 principal 的某个参数值，无则 None。

    单值返回（取首行）以兼容现有插件读法；多值场景用 get_principal_grant_values。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT grant_value FROM mcp_grants "
            "WHERE principal_id=$1 AND grant_key=$2 ORDER BY id LIMIT 1",
            int(principal_id), str(key),
        )


# param_key → resource_type：校验 param_value 指向的 builtin_tool_resources 资源真实存在。
# device_id：device_control 插件的每 principal 设备绑定（adapter._resolve_device_id
# 读它把请求 token 解析到具体设备）。
_PARAM_DETAIL_TYPE = {
    "cdp_client_id": "cdp_client",
    "mail_account_id": "mail_account",
    "device_id": "device",
}

# param_key → 前端展示标签（grants 编辑器的实例区用）。与 _PARAM_DETAIL_TYPE 同源
# 维护，authorization/options 端点经 param_kind_catalog() 下发，前端不再硬编码。
_PARAM_LABEL = {
    "cdp_client_id": "CDP 浏览器客户端",
    "mail_account_id": "邮箱账户",
    "device_id": "设备",
}


def param_kind_catalog() -> list[dict]:
    """可绑定的 param 类型目录（从 mcp_builtin.catalog 的 required_param 派生）。

    authorization/options 端点下发，前端 grants 编辑器据此动态渲染实例绑定区，
    消除前端硬编码 PARAM_KINDS 与后端声明源漂移的问题。catalog 是纯声明模块，
    无 DB 依赖，导入安全。
    """
    try:
        from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS
    except Exception:  # noqa: BLE001 — catalog 不可用时退化为已知 param 集
        return [
            {"key": k, "label": _PARAM_LABEL.get(k, k), "resource_type": v}
            for k, v in _PARAM_DETAIL_TYPE.items()
        ]
    seen: dict[str, str] = {}
    for spec in BUILTIN_SERVICE_SPECS:
        if spec.required_param:
            seen.setdefault(spec.required_param, spec.name)
    return [
        {
            "key": key,
            "label": _PARAM_LABEL.get(key, key),
            "resource_type": _PARAM_DETAIL_TYPE.get(key, key),
        }
        for key in seen
    ]


async def set_principal_params(
    principal_id: int, params: list[dict], *, owner_user_id: str | None = None,
) -> list[dict]:
    """全量替换 principal 的操作参数。校验 param_value 指向的资源存在且归属正确。

    owner_user_id=None：管理员视角（只校验存在）。指定时校验资源属于该 owner。
    principal 不存在抛 LookupError；param 校验失败抛 ValueError。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    normalized: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in params:
        key = str(raw.get("param_key") or "").strip()
        value = str(raw.get("param_value") or "").strip()
        if not key or not value:
            raise ValueError("param_key/param_value 不能为空")
        if key in seen:
            raise ValueError(f"重复的 param_key: {key}")
        seen.add(key)
        normalized.append((key, value))

    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            if owner_user_id is None:
                exists = await conn.fetchval(
                    "SELECT 1 FROM mcp_users WHERE id=$1", int(principal_id),
                )
            else:
                exists = await conn.fetchval(
                    "SELECT 1 FROM mcp_users WHERE id=$1 "
                    "AND (owner_user_id=$2 OR owner_user_id IS NULL)",
                    int(principal_id), str(owner_user_id),
                )
            if not exists:
                raise LookupError("MCP principal 不存在")

            for key, value in normalized:
                detail_type = _PARAM_DETAIL_TYPE.get(key)
                if detail_type is not None:
                    if owner_user_id is None:
                        row = await conn.fetchrow(
                            "SELECT 1 FROM builtin_tool_resources "
                            "WHERE id=$1 AND resource_type=$2 "
                            "AND COALESCE((data->>'enabled')::boolean, TRUE)=TRUE",
                            int(value), detail_type,
                        )
                    else:
                        row = await conn.fetchrow(
                            "SELECT 1 FROM builtin_tool_resources "
                            "WHERE id=$1 AND resource_type=$2 "
                            "AND COALESCE((data->>'enabled')::boolean, TRUE)=TRUE "
                            "AND owner_user_id=$3",
                            int(value), detail_type, str(owner_user_id),
                        )
                    if not row:
                        raise ValueError(f"参数 {key}={value} 指向的资源不存在或无权访问")

            await conn.execute(
                "DELETE FROM mcp_grants WHERE principal_id=$1 AND grant_key<>$2",
                int(principal_id), GRANT_SERVICE_KEY,
            )
            for key, value in normalized:
                await conn.execute(
                    "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) VALUES($1,$2,$3)",
                    int(principal_id), key, value,
                )
    return await list_principal_params(principal_id)


async def list_owned_resource_principal_params(owner_user_id: str) -> dict[int, list[dict]]:
    """资源页只读概览：当前 owner 的工具资源分别配给了哪些使用方。

    两个数据源合并返回（同形，前端按 resource_id 分组显示）：
    - mcp_grants 的 param 行：mail_account / device 实例绑定，以及 task principal
      的派发期实例收窄（含 cdp_client_id，任务链路仍走 grants）。
    - agent_cdp_client_bindings 直绑表：浏览器 → 智能体的绑定关系，借该 agent 的
      principal 身份回同形状（principal_id=agent.mcp_user_id、name=agent-<id>）。
      浏览器绑定不再写在 principal param 上，不合并这里就会漏掉「谁能驱动这个浏览器」。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return {}
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT g.grant_key AS param_key, g.grant_value AS param_value,
                   u.id AS principal_id, u.name, r.id AS resource_id
            FROM mcp_grants g
            JOIN mcp_users u ON u.id=g.principal_id
            JOIN builtin_tool_resources r ON r.id=g.grant_value::bigint
            WHERE g.grant_key IN ('cdp_client_id', 'mail_account_id', 'device_id')
              AND g.grant_key <> $1
              AND u.enabled=TRUE AND u.owner_user_id=$2
              AND r.owner_user_id=$2
            UNION ALL
            SELECT 'cdp_client_id', b.resource_id::text,
                   a.mcp_user_id, 'agent-' || a.id::text, r.id
            FROM agent_cdp_client_bindings b
            JOIN agents a ON a.id=b.agent_id
            JOIN builtin_tool_resources r ON r.id=b.resource_id
            WHERE b.enabled=TRUE AND a.enabled=TRUE AND r.owner_user_id=$2
            ORDER BY name, principal_id
            """,
            GRANT_SERVICE_KEY, str(owner_user_id),
        )
    result: dict[int, list[dict]] = {}
    for row in rows:
        if row["principal_id"] is None:
            continue
        key = int(row["resource_id"])
        entry = {
            "principal_id": int(row["principal_id"]), "name": row["name"],
            "param_key": row["param_key"], "param_value": row["param_value"],
        }
        # agent 与 external principal 可能同绑一个资源，去重避免概览出现两条。
        if entry not in result.setdefault(key, []):
            result[key].append(entry)
    return result


# ── MCP principal 统一授权表（mcp_grants）──
# 合并 mcp_user_params（param）与 mcp_service_users（service）的单一授权形态。
# grant_key='service' → grant_value=mcp_services.id（服务级授权，sse/custom 判权、
# 任务/agent 派发推导 spec 的依据）；grant_key=param_key（cdp_client_id 等）→
# grant_value=builtin_tool_resources.id（实例绑定；多行=多实例，无行=工具侧默认全量）。
# 表是纯存储：绑定几个、默认全量与否是插件侧校验语义，这里只读写行。

GRANT_SERVICE_KEY = "service"

# ── 方法级读写授权（mcp_grants 的两段新键，复用同一键值表，不改 DDL）──
# grant_key='tool'      grant_value='<service_name>:<tool_name>' → 单个方法授权
# grant_key='tool_kind' grant_value='<service_name>:write|execute' → 整类快捷授权
# 语义：read 随 service 行放行；write/execute 需 tool 或 tool_kind 命中的行。
# service_name 而非 service_id：外部客户端连 /mcp/{service}/sse 时手上只有服务名，
# 网关判权不需再查一次 id；工具名同理按服务名命名空间。
GRANT_TOOL_KEY = "tool"
GRANT_TOOL_KIND_KEY = "tool_kind"
#: tool_kind 允许的类别（read 随服务放行，不需单独授权行）。
TOOL_GRANT_KINDS = ("write", "execute")


def _parse_tool_grant_value(value: str) -> tuple[str, str]:
    """'<service>:<tool>' → (service, tool)；无冒号则 (value, '') 交由校验报错。"""
    if ":" not in value:
        return value, ""
    service, _, tool = value.partition(":")
    return service.strip(), tool.strip()


async def _validate_tool_grant(conn, key: str, value: str) -> None:
    """校验一条 tool / tool_kind 授权行（service 必须存在）。

    - ``tool``：<service>:<tool_name>，service 必须是已启用的 mcp_services 行
      （工具名是否存在于该服务不在此处查——服务工具由插件运行期提供，DB 无目录）。
    - ``tool_kind``：<service>:<write|execute>，类别必须是 TOOL_GRANT_KINDS。
    """
    service, target = _parse_tool_grant_value(value)
    if not service or not target:
        raise ValueError(f"非法的方法授权: grant_key={key} grant_value={value!r}（应形如 <service>:<tool>）")
    row = await conn.fetchrow(
        "SELECT 1 FROM mcp_services WHERE name=$1 AND enabled=TRUE",
        service,
    )
    if not row:
        raise ValueError(f"方法授权 {value} 指向的服务不存在或未启用")
    if key == GRANT_TOOL_KIND_KEY and target not in TOOL_GRANT_KINDS:
        raise ValueError(f"tool_kind 只接受 {TOOL_GRANT_KINDS}，得到 {target!r}")


def _grant_row_to_dict(row) -> dict:
    d = dict(row)
    if d.get("created_at") is not None:
        d["created_at"] = d["created_at"].isoformat()
    return d


async def resolve_identity_to_principal(token: str) -> int | None:
    """把 token 解析到其绑定的 principal id（principal kind 直取；identity kind 经
    agent/task → principal 反查）。

    cdp_bridge / mail / device_control 三个内置插件各自重复了这套解析（且都只认
    agent），这里收口为单一函数：principal 直取；identity 的 agent 走
    get_agent_mcp_principal_id，task 走 tasks.mcp_user_id（替代 issue-workflow 旧实现
    拿 "agent" 类型装 task id 的 hack）。没绑 / 解析失败返回 None，交给调用方按
    外部 token 路径兜底。
    """
    import builtin_tool_store

    resolved = await builtin_tool_store.resolve_token(token)
    if not resolved:
        return None
    kind = resolved.get("kind")
    if kind == "principal":
        target = resolved.get("target") or {}
        tid = target.get("id")
        return int(tid) if tid is not None else None
    if kind != "identity":
        return None
    meta = resolved.get("token") or {}
    target_type = meta.get("target_type")
    target_id = meta.get("target_id")
    if target_type == "agent" and target_id and str(target_id).isdigit():
        return await get_agent_mcp_principal_id(int(target_id))
    if target_type == "task" and target_id:
        # 延迟导入避免循环（task_service 依赖链较重）。
        from user_platform.task_service import Task
        try:
            task_row = await Task.filter(id=str(target_id)).first()
        except Exception:
            # DB 故障被吞会把 identity 解析成「无 principal」→ 授权谓词按无主体
            # 收紧（偏安全）但要留痕，否则「agent 明明绑了 principal 却被拒」无法分诊。
            logger.exception("[mcp-plugin] task identity → principal lookup failed")
            return None
        if task_row is None:
            return None
        pid = getattr(task_row, "mcp_user_id", None)
        return int(pid) if pid is not None else None
    return None


async def resolve_token_owner_user_id(token: str) -> str | None:
    """把 token 解析到它背后的 C 端用户 id（「默认全量」回退要用：owner 名下资源）。

    - principal token：mcp_users.owner_user_id（平台级 principal 为 NULL → None）。
    - agent identity：agents.user_id。
    - task identity：tasks.user_id。
    其余形态（node/user identity、外部 service token 等）→ None（没有全量语义）。
    """
    import builtin_tool_store

    resolved = await builtin_tool_store.resolve_token(token)
    if not resolved:
        return None
    kind = resolved.get("kind")
    from db import PostgresClient
    if not PostgresClient.pool:
        return None
    if kind == "principal":
        target = resolved.get("target") or {}
        tid = target.get("id")
        if tid is None:
            return None
        owner = await PostgresClient.pool.fetchval(
            "SELECT owner_user_id::text FROM mcp_users WHERE id=$1", int(tid),
        )
        return owner or None
    if kind == "identity":
        meta = resolved.get("token") or {}
        target_type = meta.get("target_type")
        target_id = meta.get("target_id")
        if target_type == "agent" and target_id and str(target_id).isdigit():
            owner = await PostgresClient.pool.fetchval(
                "SELECT user_id FROM agents WHERE id=$1", int(target_id),
            )
            return str(owner) if owner else None
        if target_type == "task" and target_id:
            owner = await PostgresClient.pool.fetchval(
                "SELECT user_id::text FROM tasks WHERE id=$1", str(target_id),
            )
            return owner or None
    return None


async def list_principal_grants(principal_id: int) -> list[dict]:
    """返回 principal 的全部授权行 [{grant_key, grant_value, created_at}]。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT grant_key, grant_value, created_at FROM mcp_grants "
            "WHERE principal_id=$1 ORDER BY grant_key, id",
            int(principal_id),
        )
    return [_grant_row_to_dict(r) for r in rows]


async def get_principal_grant_values(principal_id: int, key: str) -> list[str]:
    """多值读取：principal 在某 grant_key 下的全部值（实例绑定的多客户端支持）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT grant_value FROM mcp_grants WHERE principal_id=$1 AND grant_key=$2 "
            "ORDER BY id",
            int(principal_id), str(key),
        )
    return [row["grant_value"] for row in rows]


async def principal_has_service_grant(principal_id: int, service_id: int) -> bool:
    """点查：principal 是否被授权该服务（mcp_grants 的 service 行）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT 1 FROM mcp_grants "
            "WHERE principal_id=$1 AND grant_key=$2 AND grant_value=$3 LIMIT 1",
            int(principal_id), GRANT_SERVICE_KEY, str(int(service_id)),
        ) is not None


async def get_principal_tool_grants(principal_id: int) -> dict[str, set[str]]:
    """返回 principal 的方法级授权：{"tool": {..}, "tool_kind": {..}}（grant_value 集合）。

    网关判权用（一次取齐，避免每工具一次点查）。service_name:tool / service_name:kind
    原样收进集合，调用方按 '<service>:<tool>' 或 '<service>:<kind>' 命中。
    """
    from db import PostgresClient

    out = {GRANT_TOOL_KEY: set(), GRANT_TOOL_KIND_KEY: set()}
    if not PostgresClient.pool:
        return out
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT grant_key, grant_value FROM mcp_grants "
            "WHERE principal_id=$1 AND grant_key = ANY($2)",
            int(principal_id), [GRANT_TOOL_KEY, GRANT_TOOL_KIND_KEY],
        )
    for r in rows:
        bucket = out.get(r["grant_key"])
        if bucket is not None:
            bucket.add(r["grant_value"])
    return out


async def set_principal_grants(
    principal_id: int,
    grants: list[dict],
    *,
    owner_user_id: str | None = None,
) -> list[dict]:
    """全量替换 principal 的授权行（service + param 一次提交）。

    校验沿用 set_principal_params 的口径：
      - grant_key='service' → grant_value 必须是 enabled 的 mcp_services.id；
      - param 类 grant_key（cdp_client_id 等，_PARAM_DETAIL_TYPE 声明的）→ grant_value
        必须是存在且（owner 给定时）归属正确的 enabled builtin_tool_resources 行。
    principal 不存在抛 LookupError；校验失败抛 ValueError。service 行与 param 行同存
    是合法形态（服务授权 + 实例收窄），param 行不再隐含 service 行。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    normalized: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in grants:
        key = str(raw.get("grant_key") or "").strip()
        value = str(raw.get("grant_value") or "").strip()
        if not key or not value:
            raise ValueError("grant_key/grant_value 不能为空")
        if (key, value) in seen:
            raise ValueError(f"重复的授权行: {key}={value}")
        seen.add((key, value))
        normalized.append((key, value))

    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            if owner_user_id is None:
                exists = await conn.fetchval(
                    "SELECT 1 FROM mcp_users WHERE id=$1", int(principal_id),
                )
            else:
                exists = await conn.fetchval(
                    "SELECT 1 FROM mcp_users WHERE id=$1 "
                    "AND (owner_user_id=$2 OR owner_user_id IS NULL)",
                    int(principal_id), str(owner_user_id),
                )
            if not exists:
                raise LookupError("MCP principal 不存在")

            for key, value in normalized:
                if key == GRANT_SERVICE_KEY:
                    row = await conn.fetchrow(
                        "SELECT 1 FROM mcp_services WHERE id=$1 AND enabled=TRUE",
                        int(value),
                    )
                    if not row:
                        raise ValueError(f"服务授权 {value} 指向的服务不存在或未启用")
                    continue
                detail_type = _PARAM_DETAIL_TYPE.get(key)
                if detail_type is None:
                    # 方法级授权（tool / tool_kind）：不指向 builtin_tool_resources，
                    # 单独校验形态——见 _validate_tool_grant。未通过抛 ValueError。
                    if key in (GRANT_TOOL_KEY, GRANT_TOOL_KIND_KEY):
                        await _validate_tool_grant(conn, key, value)
                        continue
                    # 未知 param key：mcp_services.required_param 声明了它就放行
                    # （builtin 服务行的 required_param 是合法 key 的目录源），
                    # 否则拒绝，防手插任意 key。
                    declared = await conn.fetchval(
                        "SELECT 1 FROM mcp_services WHERE required_param=$1 AND builtin=TRUE LIMIT 1",
                        key,
                    )
                    if not declared:
                        raise ValueError(f"未知的 grant_key: {key}")
                    continue
                if owner_user_id is None:
                    row = await conn.fetchrow(
                        "SELECT 1 FROM builtin_tool_resources "
                        "WHERE id=$1 AND resource_type=$2 "
                        "AND COALESCE((data->>'enabled')::boolean, TRUE)=TRUE",
                        int(value), detail_type,
                    )
                else:
                    row = await conn.fetchrow(
                        "SELECT 1 FROM builtin_tool_resources "
                        "WHERE id=$1 AND resource_type=$2 "
                        "AND COALESCE((data->>'enabled')::boolean, TRUE)=TRUE "
                        "AND owner_user_id=$3",
                        int(value), detail_type, str(owner_user_id),
                    )
                if not row:
                    raise ValueError(f"参数 {key}={value} 指向的资源不存在或无权访问")

            await conn.execute("DELETE FROM mcp_grants WHERE principal_id=$1", int(principal_id))
            for key, value in normalized:
                await conn.execute(
                    "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) VALUES($1,$2,$3)",
                    int(principal_id), key, value,
                )
    return await list_principal_grants(principal_id)


async def list_mcp_users(*, mask_token: bool = True) -> list[dict]:
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, token, token_hint, token_status, expires_at, owner_user_id, enabled, chat_enabled, description, usage_type, created_at, updated_at FROM mcp_users ORDER BY id"
        )
    return [_mcp_user_to_dict(r, mask_token=mask_token) for r in rows]


async def list_platform_mcp_users(*, mask_token: bool = True) -> list[dict]:
    """管理端视角：只列平台级 principal（owner_user_id IS NULL）。用户侧建的
    external/agent/task 不在管理端混显，归用户侧「用户管理」入口。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, token, token_hint, token_status, expires_at, owner_user_id, enabled, chat_enabled, description, usage_type, created_at, updated_at FROM mcp_users WHERE owner_user_id IS NULL ORDER BY id"
        )
    return [_mcp_user_to_dict(r, mask_token=mask_token) for r in rows]


async def get_mcp_user(user_id: int, *, mask_token: bool = True) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, token, token_hint, token_status, expires_at, owner_user_id, enabled, chat_enabled, description, usage_type, created_at, updated_at FROM mcp_users WHERE id=$1",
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
            INSERT INTO mcp_users(name, token, token_hash, token_hint, description, enabled, chat_enabled)
            VALUES($1, $2, $3, $4, $5, $6, $7)
            RETURNING id, name, token, token_hint, token_status, expires_at, owner_user_id,
                      enabled, chat_enabled, description, usage_type, created_at, updated_at
            """,
            name.strip(),
            token,
            hash_runtime_token(token),
            runtime_token_hint(token),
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
        cleaned_token = token.strip()
        sets.extend((f"token=${idx}", f"token_hash=${idx + 1}", f"token_hint=${idx + 2}"))
        params.extend((cleaned_token, hash_runtime_token(cleaned_token), runtime_token_hint(cleaned_token)))
        idx += 3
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
                "RETURNING id, name, token, token_hint, token_status, expires_at, owner_user_id, enabled, chat_enabled, description, usage_type, created_at, updated_at",
                *params,
            )
    return _mcp_user_to_dict(row, mask_token=False) if row else None


async def rotate_mcp_user_token(user_id: int) -> dict | None:
    """重新生成 token。返回含真实 token 的用户。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    token = _gen_token()
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE mcp_users
            SET token=$2, token_hash=$3, token_hint=$4, token_status='active', updated_at=now()
            WHERE id=$1
            RETURNING id, name, token, token_hint, token_status, expires_at, owner_user_id,
                      enabled, chat_enabled, description, usage_type, created_at, updated_at
            """,
            user_id,
            token,
            hash_runtime_token(token),
            runtime_token_hint(token),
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
            "SELECT id, name, token, token_hint, token_status, expires_at, owner_user_id, enabled, "
            "chat_enabled, description, created_at, updated_at FROM mcp_users "
            "WHERE token_hash=$1 OR (token_hash IS NULL AND token=$2)",
            hash_runtime_token(token),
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
            "SELECT id, name, display_name, description "
            "FROM agents WHERE id=ANY($1::int[]) AND enabled=TRUE ORDER BY id",
            ids,
        )
    out = [dict(r) for r in rows]
    # 压缩配置回传给面板/token 卡的形状保持不动（前端按这两个键渲染阈值提醒）：
    # auto_compact / compact_threshold 列已随「统一智能体」迁移 DROP，压缩配置改由
    # 运行时/环境推导，这里一律回默认值，缺列不再进 SELECT（否则 UndefinedColumn）。
    for r in out:
        r["auto_compact"] = True
        r["compact_threshold"] = 0.8
    return out


async def list_agent_ids(agent_ids: list[int]) -> list[int]:
    """返回 agent_ids 里存在且 enabled 的 id 子集（供配置层校验）。

    已无调用方（cdp_client 的 agent_ids 校验已随单轨化删除），保留以兼容外部引用。
    """
    return [row["id"] for row in await list_agents_by_ids(agent_ids)]


async def list_all_agents_brief() -> list[dict]:
    """全部 enabled agent 概要，供配置契约 reference_options.agents 使用。

    已无调用方（cdp_client schema 不再声明 x-reference=agents），保留以兼容外部引用。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, name, display_name, description FROM agents "
            "WHERE enabled=TRUE ORDER BY id",
        )
    return [dict(r) for r in rows]


async def get_agent_mcp_principal_id(agent_id: int) -> int | None:
    """把 Agent 身份映射到其绑定的运行 principal；Agent 与 MCP 仍是独立实体。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        value = await conn.fetchval(
            "SELECT mcp_user_id FROM agents WHERE id=$1 AND enabled=TRUE",
            int(agent_id),
        )
    return int(value) if value is not None else None


async def get_agent_principal_plaintext_token(agent_id: int) -> str | None:
    """读 agent principal 的**明文 MCP token**（服务端内部专用，2026-11-21）。

    明文落在 mcp_users.token 列（创建时写入，永不返回给任何 DTO/前端）。派发
    链路直接取它拼 wire spec——废除「builtin_tool_tokens 现签/rotate」那套
    动态凭据。明文缺失（历史行 NULL）返回 None，调用方走一次签发并回填。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT u.token, u.token_status, u.enabled "
            "FROM mcp_users u JOIN agents a ON a.mcp_user_id = u.id "
            "WHERE a.id=$1 AND a.enabled=TRUE LIMIT 1",
            int(agent_id),
        )
    if row is None:
        return None
    if not row["enabled"] or (row["token_status"] or "").lower() != "active":
        return None
    return (row.get("token") or "").strip() or None


async def set_agent_principal_plaintext_token(principal_id: int, token: str) -> bool:
    """把明文 token 回填进 mcp_users.token 列（历史行 NULL 时补一次签发用）。

    同步更新 token_hash/hint/status，行内原子一致。仅供派发链路的回填分支。"""
    from db import PostgresClient

    if not PostgresClient.pool or not (token or "").strip():
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE mcp_users SET token=$2, token_hash=$3, token_hint=$4, "
            "token_status='active', updated_at=now() WHERE id=$1",
            int(principal_id), token, hash_runtime_token(token), runtime_token_hint(token),
        )
    return result.endswith(" 1")


async def _cdp_client_resource_id(client_id: str) -> str:
    """把 cdp_client 的任一形态标识归一成**资源行 id 字符串**（授权的存储键）。

    mcp_grants.grant_value 存的是资源行 id（与 device/mail 的 param 行同口径，
    前端实例选择器也用资源 id 勾选）。传入随机 client_id 或资源行 id 都解析成
    同一条资源行 id；定位不到时原样返回（交由调用方按「不存在」处理）。
    """
    import builtin_tool_store

    cid = (client_id or "").strip()
    if not cid:
        return ""
    resource = await builtin_tool_store.find_cdp_client(cid)
    return str(resource["id"]) if resource else cid


async def cdp_client_session_key(client_id: str) -> str:
    """把 cdp_client 的任一形态标识解析成**驱动会话池隔离键**（对外身份）。

    新客户端是随机 client_id（cc_ 前缀），存量行回落资源行 id。授权侧存的是
    资源行 id，插件在驱动边界经此翻译成会话键，二者才对齐。
    """
    import builtin_tool_store

    cid = (client_id or "").strip()
    if not cid:
        return ""
    resource = await builtin_tool_store.find_cdp_client(cid)
    return builtin_tool_store.cdp_client_id_of(resource) if resource else cid


async def get_cdp_client_agent_ids(client_id: str) -> list[int] | None:
    """CDP 客户端资源的存在性读取（client_id = 对外身份：随机串或旧数字 id）。

    ``agent_ids`` 已随权限单轨化废弃（授权只存 agent 侧 mcp_grants），返回的列表
    不再参与任何判权——调用方只应把它当「这个客户端存在吗」用：None = 不存在，
    [] / 非空 = 存在（enabled 时为旧数据里残留的 agent_ids，已无人消费）。

    保留本函数是因为「客户端不存在」与「客户端存在但没授权任何 agent」在网页对话
    链路上要给出不同错误（401 vs 403），需要一个独立的资源存在性探针。
    """
    import builtin_tool_store

    cid = (client_id or "").strip()
    if not cid:
        return None
    resource = await builtin_tool_store.find_cdp_client(cid)
    if not resource:
        return None
    if not resource.get("enabled", True):
        return []
    return _coerce_id_list(resource.get("agent_ids"))


async def get_cdp_client_owner_user_id(client_id: str) -> str | None:
    """CDP 客户端资源所属的 C 端用户 uid（builtin_tool_resources.owner_user_id）。

    网页对话没有 C 端 session cookie，只有 X-Cdp-Client-Id，所以「谁在用」这条身份
    要从客户端资源反查 owner——AI 在网页对话里建的定时任务等副作用产物要归到这个
    人名下，否则用户态列表看不到。凭据域（TOTP/密码/代理）继续归人：浏览器资源
    行仍挂 owner，绑定关系改挂智能体不改这里。
    """
    import builtin_tool_store

    cid = (client_id or "").strip()
    if not cid:
        return None
    resource = await builtin_tool_store.find_cdp_client(cid)
    owner = resource.get("owner_user_id") if resource else None
    return str(owner) if owner else None


# ── 智能体 × 浏览器直绑（agent_cdp_client_bindings）──
#
# 绑定关系唯一真相源：agent 直接绑 cdp_client 资源行（多对多），不再经
# agents.mcp_user_id → mcp_grants(grant_key='cdp_client_id') 的 principal param
# 中转。旧 grant 行由启动迁移一次性搬进直绑表后冻结（agent 侧不再读写）；
# task principal 的 param 行语义不变（派发期实例收窄，见 task_service）。

async def list_agent_ids_authorized_for_cdp_client(client_id: str) -> set[int]:
    """反查：直绑表里绑定了该浏览器的 enabled agent id 集。

    唯一口径——网页对话面板 agent 列表、浏览器详情弹框、运行时授权边界都从这里走。
    grant_value 旧口径存资源行 id，直绑表同样存资源行 id（与 device/mail 的实例
    选择器同键）。传入随机 client_id 或资源行 id 都先归一成资源行 id，两代 id 对得上。
    """
    from db import PostgresClient

    cid = await _cdp_client_resource_id(client_id)
    if not cid or not PostgresClient.pool:
        return set()
    try:
        rid = int(cid)
    except (TypeError, ValueError):
        return set()
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT agent_id FROM agent_cdp_client_bindings "
            "WHERE resource_id=$1 AND enabled=TRUE",
            rid,
        )
    return {int(r["agent_id"]) for r in rows}


async def set_cdp_client_agent_binds(
    resource_id: int, agent_ids: list[int], *, agent_enabled_ids: set[int] | None = None,
) -> None:
    """全量替换某浏览器的 agent 直绑集（浏览器详情弹框的写入口）。

    agent_enabled_ids 是候选集（可见且 enabled 的 agent），只收它里面的 id——
    不可见/不存在/停用的直接忽略。绑定时补 cdp-bridge 的 service grant（缺了
    param 行写了也调不动服务）；解绑**不**回收 service 行——直绑语义下 service
    行只表达「这个 agent 能用 cdp-bridge 服务」，agent 可能还从别的浏览器/任务
    入口用着它，删了会误伤。唯一真相在直绑表，service 行不再是授权判定的一部分。

    变更后广播 chat_agents_changed：面板 agent 列表是拉取式的，不推就一直旧列表。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    wanted = {int(a) for a in (agent_ids or [])}
    if agent_enabled_ids is not None:
        wanted &= {int(a) for a in agent_enabled_ids}
    service = await get_service_by_name("cdp-bridge")
    service_id = str(int(service["id"])) if service and service.get("id") is not None else None

    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                "SELECT agent_id FROM agent_cdp_client_bindings WHERE resource_id=$1",
                int(resource_id),
            )
            current = {int(r["agent_id"]) for r in rows}
            to_add = wanted - current
            to_del = current - wanted
            if to_del:
                await conn.execute(
                    "DELETE FROM agent_cdp_client_bindings WHERE resource_id=$1 "
                    "AND agent_id = ANY($2::bigint[])",
                    int(resource_id), list(to_del),
                )
            if to_add:
                await conn.executemany(
                    "INSERT INTO agent_cdp_client_bindings(agent_id, resource_id) "
                    "VALUES($1, $2) ON CONFLICT (agent_id, resource_id) DO NOTHING",
                    [(aid, int(resource_id)) for aid in sorted(to_add)],
                )
                if service_id:
                    # 补 cdp-bridge service 行（幂等）。principal 不存在就跳过——
                    # 该 agent 没绑 principal 时启动对账会补建，授权服务行等下一轮。
                    principals = await conn.fetch(
                        "SELECT id FROM mcp_users "
                        "WHERE id IN (SELECT mcp_user_id FROM agents WHERE id = ANY($1::bigint[]) "
                        "AND mcp_user_id IS NOT NULL)",
                        list(sorted(to_add)),
                    )
                    for prow in principals:
                        await conn.execute(
                            "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) "
                            "VALUES($1, $2, $3) ON CONFLICT DO NOTHING",
                            int(prow["id"]), GRANT_SERVICE_KEY, service_id,
                        )
    if to_add or to_del:
        try:
            from mcp_runtime.configuration import notify_cdp_agents_changed
            notify_cdp_agents_changed()
        except Exception:
            pass


async def list_cdp_client_binds_for_agent(agent_id: int) -> list[int]:
    """agent 侧读取：该智能体绑定的 cdp_client 资源行 id 列表（enabled 行）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT resource_id FROM agent_cdp_client_bindings "
            "WHERE agent_id=$1 AND enabled=TRUE ORDER BY resource_id",
            int(agent_id),
        )
    return [int(r["resource_id"]) for r in rows]


async def set_agent_cdp_binds(agent_id: int, resource_ids: list[int]) -> list[int]:
    """全量替换某智能体的浏览器直绑集（能力面板的 agent 视角写入口；资源页浏览器
    视角走 set_cdp_client_agent_binds，两路写同一张直绑表）。

    只收该 agent owner 名下 enabled 的 cdp_client 资源行（其余 id 静默丢弃，与
    set_cdp_client_agent_binds 的候选集收窄同口径）。绑定时补 cdp-bridge 的
    service grant（缺了实例行也调不动服务）；解绑**不**回收 service 行——直绑
    语义下 service 行只表达「这个 agent 能用 cdp-bridge 服务」。返回最新绑定集。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    service = await get_service_by_name("cdp-bridge")
    service_id = str(int(service["id"])) if service and service.get("id") is not None else None
    wanted = {int(r) for r in (resource_ids or [])}

    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            arow = await conn.fetchrow(
                "SELECT user_id, mcp_user_id FROM agents WHERE id=$1", int(agent_id),
            )
            if arow is None:
                raise LookupError(f"agent {agent_id} not found")
            owner = str(arow["user_id"]) if arow["user_id"] is not None else None
            if owner:
                valid = {
                    int(r["id"]) for r in await conn.fetch(
                        "SELECT id FROM builtin_tool_resources "
                        "WHERE resource_type='cdp_client' AND owner_user_id=$1 "
                        "AND COALESCE((data->>'enabled')::boolean, TRUE)=TRUE",
                        owner,
                    )
                }
                wanted &= valid
            current = {
                int(r["resource_id"]) for r in await conn.fetch(
                    "SELECT resource_id FROM agent_cdp_client_bindings WHERE agent_id=$1",
                    int(agent_id),
                )
            }
            to_add = wanted - current
            to_del = current - wanted
            if to_del:
                await conn.execute(
                    "DELETE FROM agent_cdp_client_bindings "
                    "WHERE agent_id=$1 AND resource_id = ANY($2::bigint[])",
                    int(agent_id), list(to_del),
                )
            if to_add:
                await conn.executemany(
                    "INSERT INTO agent_cdp_client_bindings(agent_id, resource_id) "
                    "VALUES($1, $2) ON CONFLICT (agent_id, resource_id) DO NOTHING",
                    [(int(agent_id), rid) for rid in sorted(to_add)],
                )
                if service_id and arow["mcp_user_id"]:
                    await conn.execute(
                        "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) "
                        "VALUES($1, $2, $3) ON CONFLICT DO NOTHING",
                        int(arow["mcp_user_id"]), GRANT_SERVICE_KEY, service_id,
                    )
    if to_add or to_del:
        try:
            from mcp_runtime.configuration import notify_cdp_agents_changed

            notify_cdp_agents_changed()
        except Exception:
            pass
    return await list_cdp_client_binds_for_agent(int(agent_id))


# ── 智能体 × 设备直绑（agent_device_bindings）──
# 与浏览器直绑同构：agent 直接绑 device 资源行（多对多），空 = 默认全部（owner 名下）。
# 与 device_id param grant 的分工：param 行是 principal/task 的派发期实例收窄
# （任务链路），直绑表是智能体级的常驻授权域（能力面板/资源页两个视角写同一张）。

async def list_device_binds_for_agent(agent_id: int) -> list[int]:
    """agent 侧读取：该智能体绑定的 device 资源行 id 列表（enabled 行）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT resource_id FROM agent_device_bindings "
            "WHERE agent_id=$1 AND enabled=TRUE ORDER BY resource_id",
            int(agent_id),
        )
    return [int(r["resource_id"]) for r in rows]


async def set_agent_device_binds(agent_id: int, resource_ids: list[int]) -> list[int]:
    """全量替换某智能体的设备直绑集（能力面板的 agent 视角写入口）。

    只收该 agent owner 名下 enabled 的 device 资源行（其余 id 静默丢弃）。绑定时补
    device-control 的 service grant；解绑不回收 service 行（agent 可能还从任务
    入口用着它）。返回最新绑定集。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    service = await get_service_by_name("device-control")
    service_id = str(int(service["id"])) if service and service.get("id") is not None else None
    wanted = {int(r) for r in (resource_ids or [])}

    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            arow = await conn.fetchrow(
                "SELECT user_id, mcp_user_id FROM agents WHERE id=$1", int(agent_id),
            )
            if arow is None:
                raise LookupError(f"agent {agent_id} not found")
            owner = str(arow["user_id"]) if arow["user_id"] is not None else None
            if owner:
                valid = {
                    int(r["id"]) for r in await conn.fetch(
                        "SELECT id FROM builtin_tool_resources "
                        "WHERE resource_type='device' AND owner_user_id=$1 "
                        "AND COALESCE((data->>'enabled')::boolean, TRUE)=TRUE",
                        owner,
                    )
                }
                wanted &= valid
            current = {
                int(r["resource_id"]) for r in await conn.fetch(
                    "SELECT resource_id FROM agent_device_bindings WHERE agent_id=$1",
                    int(agent_id),
                )
            }
            to_add = wanted - current
            to_del = current - wanted
            if to_del:
                await conn.execute(
                    "DELETE FROM agent_device_bindings "
                    "WHERE agent_id=$1 AND resource_id = ANY($2::bigint[])",
                    int(agent_id), list(to_del),
                )
            if to_add:
                await conn.executemany(
                    "INSERT INTO agent_device_bindings(agent_id, resource_id) "
                    "VALUES($1, $2) ON CONFLICT (agent_id, resource_id) DO NOTHING",
                    [(int(agent_id), rid) for rid in sorted(to_add)],
                )
                if service_id and arow["mcp_user_id"]:
                    await conn.execute(
                        "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) "
                        "VALUES($1, $2, $3) ON CONFLICT DO NOTHING",
                        int(arow["mcp_user_id"]), GRANT_SERVICE_KEY, service_id,
                    )
    return await list_device_binds_for_agent(int(agent_id))


async def migrate_agent_cdp_binds_from_grants() -> dict[str, int]:
    """启动迁移（幂等）：principal 的 cdp_client_id grants → 直绑表，并摘除旧行。

    三件事，同一事务：

    1. **显式绑定**：agent principal（agents.mcp_user_id 指过去的那批）的
       ``cdp_client_id`` param 行 → 直绑表。task principal 的 param 行是派发期
       实例收窄，不属于绑定关系，原样留在 grants。
    2. **隐式全量物化**：迁移前「principal 有 cdp-bridge service 行、但没有
       cdp_client_id param 行」的 agent，按旧行为（owner 名下全部 enabled 浏览器）
       本来就能驱动全部浏览器。直绑化后空绑定 = 无权（不再回落 owner 全量），
       所以这里把这份隐式授权一次性物化成显式直绑行——升级不静默断掉存量 agent，
       之后「绑定 = 显式行」成为唯一语义。
    3. **摘除旧行**：删除 agent principal 的 cdp_client_id param 行。不删的话，
       agent 身份 token 签发失败时的 principal-token 兜底路径会读到冻结旧行，
       解绑后仍能驱动旧浏览器（fail-open）。

    flag 守卫只跑一次，再次执行秒回。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return {"migrated": 0}
    async with PostgresClient.pool.acquire() as conn:
        flag = await conn.fetchval(
            "SELECT key FROM _mcp_migration_flags WHERE key='agent_cdp_binds_v1'"
        )
        if flag:
            return {"migrated": 0}
        explicit = implicit = 0
        async with conn.transaction():
            # ① 显式 param 行 → 直绑行。JOIN 资源行：grant_value 可能指向已删除的
            #    资源（资源删除不级联 grants），直绑表对 resource_id 有外键，悬空
            #    值会让整个迁移事务失败、flag 永远落不下去。
            result = await conn.execute(
                "INSERT INTO agent_cdp_client_bindings(agent_id, resource_id) "
                "SELECT a.id, r.id "
                "FROM mcp_grants g "
                "JOIN agents a ON a.mcp_user_id = g.principal_id "
                "JOIN builtin_tool_resources r "
                "     ON r.id = g.grant_value::bigint "
                "    AND r.resource_type = 'cdp_client' "
                "WHERE g.grant_key = 'cdp_client_id' "
                "  AND g.grant_value ~ '^[0-9]+$' "
                "ON CONFLICT (agent_id, resource_id) DO NOTHING"
            )
            explicit = int(result.split()[-1]) if result and result.split()[-1].isdigit() else 0
            # ② 隐式 owner 全量 → 显式直绑行。只处理「有 cdp-bridge service 行、
            #    但没有任何 cdp_client_id param 行、且直绑表仍为空」的 agent：
            #    - 有 param 行的已由 ① 覆盖（部分收窄语义）；
            #    - 直绑表非空说明已被 ① 或人工绑定覆盖，绝不覆盖用户的显式选择。
            # 平台 agent（user_id IS NULL）origin 语义不同（owner 全量兜底本就
            # 解析不出 owner），不物化。
            result = await conn.execute(
                "INSERT INTO agent_cdp_client_bindings(agent_id, resource_id) "
                "SELECT a.id, r.id "
                "FROM agents a "
                "JOIN mcp_grants sg ON sg.principal_id = a.mcp_user_id "
                "     AND sg.grant_key = $1 "
                "     AND sg.grant_value = (SELECT id::text FROM mcp_services WHERE name='cdp-bridge') "
                "JOIN builtin_tool_resources r "
                "     ON r.resource_type = 'cdp_client' "
                "    AND r.owner_user_id = a.user_id "
                "    AND COALESCE((r.data->>'enabled')::boolean, TRUE) = TRUE "
                "WHERE a.user_id IS NOT NULL "
                "  AND NOT EXISTS (SELECT 1 FROM mcp_grants g "
                "                  WHERE g.principal_id = a.mcp_user_id "
                "                    AND g.grant_key = 'cdp_client_id') "
                "  AND NOT EXISTS (SELECT 1 FROM agent_cdp_client_bindings b "
                "                  WHERE b.agent_id = a.id) "
                "ON CONFLICT (agent_id, resource_id) DO NOTHING",
                GRANT_SERVICE_KEY,
            )
            implicit = int(result.split()[-1]) if result and result.split()[-1].isdigit() else 0
            # ③ 摘除旧 param 行（只删 agent principal 的）。
            await conn.execute(
                "DELETE FROM mcp_grants g "
                "USING agents a "
                "WHERE a.mcp_user_id = g.principal_id AND g.grant_key = 'cdp_client_id'"
            )
            await conn.execute(
                "INSERT INTO _mcp_migration_flags(key) VALUES('agent_cdp_binds_v1') "
                "ON CONFLICT DO NOTHING"
            )
    return {"migrated": explicit + implicit}


async def list_agents_for_cdp_client(client_id: str) -> list[dict]:
    """网页对话面板可选 agent：直绑表里绑定了该 CDP 客户端的 enabled agent 概要。

    单轨口径：绑定关系存 agent_cdp_client_bindings（直绑表）；principal 的
    cdp_client_id grant 行已随直绑化退役，只作迁移数据源。资源行上的
    agent_ids 字段早已废弃，不取交集。
    """
    authorized = await list_agent_ids_authorized_for_cdp_client(client_id)
    if not authorized:
        return []
    return await list_agents_by_ids(sorted(authorized))


async def list_agents_authorized_for_cdp_client(
    client_id: str, *, caller: str | None = None, team_id: str | None = None,
) -> list[dict]:
    """某浏览器可授权给哪些 agent（用户端浏览器详情弹框的编辑候选）。

    返回调用者可见的 enabled agent 概要，每行附带 ``authorized``（该 agent 是否
    在直绑表里绑了该客户端）。caller=None=管理员看全部；否则=自己创建的 + 团队共享。
    ``mcp_user_id`` 仍回传（兼容前端类型，但直绑后写回不再依赖它）。
    """
    from db import PostgresClient

    cid = (client_id or "").strip()
    if not cid or not PostgresClient.pool:
        return []
    authorized = await list_agent_ids_authorized_for_cdp_client(cid)
    async with PostgresClient.pool.acquire() as conn:
        # 可见性口径与智能体列表一致（2026-11-03 定版，同团队隐式可见已废除）：
        # caller=None（管理员）看全部；否则 = 本人创建 + access 授权（entire_workspace /
        # specific_people / specific_squad）。agents 表 team_id/is_team_shared 两列
        # 已被「统一智能体」迁移 DROP，不能再查。
        rows = await conn.fetch(
            "SELECT id, name, display_name, mcp_user_id, user_id, access, "
            "       access_members, access_squad_id FROM agents "
            "WHERE enabled=TRUE ORDER BY id",
        )
    if caller is None:
        visible = rows
    else:
        try:
            from user_platform.agent_access import agent_can_use, resolve_caller_uid

            caller_uid = await resolve_caller_uid(caller)
            visible = []
            for r in rows:
                if await agent_can_use(dict(r), caller_uid):
                    visible.append(r)
        except Exception:  # noqa: BLE001 — 判定不可用（兼容层未就绪）：退到仅本人，宁紧不松
            visible = [r for r in rows if str(r["user_id"] or "") == str(caller)]
    return [
        {
            "id": int(r["id"]),
            "name": r["name"],
            "display_name": r["display_name"],
            "mcp_user_id": int(r["mcp_user_id"]) if r["mcp_user_id"] is not None else None,
            "authorized": int(r["id"]) in authorized,
        }
        for r in visible
    ]


async def set_cdp_client_agents(
    client_id: str, agent_ids: list[int], *, caller: str | None = None,
    team_id: str | None = None,
) -> list[dict]:
    """设置某浏览器可被哪些 agent 使用（用户端浏览器详情弹框的写回入口）。

    直绑口径：候选 agent 集由调用者可见性筛出；命中的写入 agent_cdp_client_bindings，
    未命中的删行。绑定关系只存直绑表，不再读写 principal 的 cdp_client_id grant
    （那批 grant 已随启动迁移搬进直绑表并冻结）。绑定时仍补 cdp-bridge service
    grant，让 agent 调用 cdp-bridge 服务通过网关判权（service 行是服务授权，与
    实例绑定解耦）；解绑不回收 service 行，避免误伤 agent 从别的浏览器/任务入口
    的使用。

    client 不存在或已停用抛 LookupError。返回与 list_agents_authorized_for_cdp_client
    同形的最新列表。
    """
    import builtin_tool_store

    cid = await _cdp_client_resource_id(client_id)
    if not cid:
        raise LookupError("CDP 客户端不存在")
    resource = await builtin_tool_store.find_cdp_client(cid)
    if not resource:
        raise LookupError("CDP 客户端不存在")
    if not resource.get("enabled", True):
        raise LookupError("CDP 客户端已停用")
    try:
        rid = int(cid)
    except (TypeError, ValueError):
        raise LookupError("CDP 客户端 id 无效") from None

    candidates = await list_agents_authorized_for_cdp_client(cid, caller=caller, team_id=team_id)
    visible = {int(c["id"]) for c in candidates}
    wanted = {int(a) for a in (agent_ids or []) if int(a) in visible}

    await set_cdp_client_agent_binds(rid, sorted(wanted), agent_enabled_ids=visible)
    return await list_agents_authorized_for_cdp_client(cid, caller=caller, team_id=team_id)


async def recompute_service_users_from_resources(service_id: int) -> list[int]:
    """按服务下所有配置资源的 user_ids 并集，回写服务级 mcp_service_users。

    方向翻转后，cdp_client / mail_account 每个资源携带「可操作用户」列表；
    该并集即为该服务连接鉴权（get_service_auth.allowed_tokens）的授权用户集。
    对没有资源携带 user_ids 的服务（如通用服务），本函数不应被调用——它们的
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
    """返回某服务已授权的 MCP 用户 id 列表（mcp_grants 的 service 行）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT principal_id::int AS user_id FROM mcp_grants "
            "WHERE grant_key=$1 AND grant_value=$2 ORDER BY principal_id",
            GRANT_SERVICE_KEY, str(int(service_id)),
        )
    return [row["user_id"] for row in rows]



async def list_services_for_mcp_user(user_id: int) -> list[int]:
    """Return service ids currently authorized for one shared MCP user.

    读 mcp_grants（grant_key=GRANT_SERVICE_KEY）——与 mcp_service_users 同义，
    Phase 2 把 service 级授权的真相源切到统一 grants 表。旧表冻结（Phase 4 删）。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT grant_value::int AS service_id FROM mcp_grants "
            "WHERE principal_id=$1 AND grant_key=$2 ORDER BY grant_value::int",
            int(user_id), GRANT_SERVICE_KEY,
        )
    return [row["service_id"] for row in rows]


async def mcp_user_granted_service(user_id: int, service_id: int) -> bool:
    """该 principal 是否被授权这个服务（mcp_grants 的 service 行点查）。

    网关 _check_service_auth 对 custom/sse/stdio 服务按此判权——与 agent 侧
    resolve_effective_services 的 granted_ids 同一真相源，保证「挂得上的服务
    调得通、挂不上的调不通」。点查而非拉全列表：网关每请求都要过这里。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM mcp_grants "
            "WHERE principal_id=$1 AND grant_key=$2 AND grant_value=$3 LIMIT 1",
            int(user_id), GRANT_SERVICE_KEY, str(int(service_id)),
        )
    return row is not None


async def set_services_for_mcp_user(user_id: int, service_ids: list[int]) -> tuple[list[int], list[int]]:
    """Atomically replace one user's allowed services and return (before, after).

    写 mcp_grants 的 service 行（真相源已切统一授权表）。语义与旧 mcp_service_users
    版本完全一致，包括撤销授权时联动清理 cdp_client runtime 配置——那是业务行为，
    不随存储形态迁移丢失。param 行不受影响（本函数只动 grant_key='service'）。
    """
    from db import PostgresClient
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    unique_ids = list(dict.fromkeys(int(service_id) for service_id in service_ids))
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            before = await list_services_for_mcp_user(int(user_id))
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
            # 只清 service 行，param 行（实例绑定）不动。
            await conn.execute(
                "DELETE FROM mcp_grants WHERE principal_id=$1 AND grant_key=$2",
                int(user_id), GRANT_SERVICE_KEY,
            )
            for service_id in unique_ids:
                await conn.execute(
                    "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) VALUES($1,$2,$3)",
                    int(user_id), GRANT_SERVICE_KEY, str(service_id),
                )
    return before, unique_ids


async def set_service_users(service_id: int, user_ids: list[int]) -> list[int]:
    """全量替换某服务的授权用户（事务内 DELETE + INSERT）。

    写 mcp_grants 的 service 行。只写授权关系本身。cdp_client/mail_account 实例的
    清理由用户删除/停用路径负责，不在此处联动删除实例（服务级用户集现在由实例
    user_ids 反推，见 recompute_service_users_from_resources）。只插入仍存在的
    用户，避免 FK 冲突。param 行不受影响。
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
            await conn.execute(
                "DELETE FROM mcp_grants WHERE grant_key=$1 AND grant_value=$2",
                GRANT_SERVICE_KEY, str(int(service_id)),
            )
            for uid in unique_ids:
                await conn.execute(
                    "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) VALUES($1,$2,$3) "
                    "ON CONFLICT (principal_id, grant_key, grant_value) DO NOTHING",
                    int(uid), GRANT_SERVICE_KEY, str(int(service_id)),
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
    授权用户集读 mcp_grants 的 service 行（真相源已切统一授权表）。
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
            SELECT u.id, u.token FROM mcp_grants g
            JOIN mcp_users u ON u.id = g.principal_id
            WHERE g.grant_key=$1 AND g.grant_value=$2 AND u.enabled=TRUE
            """,
            GRANT_SERVICE_KEY, str(int(service_id)),
        )
    return {
        "auth_enabled": bool(enabled),
        "allowed_tokens": {r["token"] for r in rows},
        "allowed_user_ids": {r["id"] for r in rows},
    }


# CDP session grants were removed: pages are owned exclusively by their
# authenticated client and cannot be borrowed across clients or users.
