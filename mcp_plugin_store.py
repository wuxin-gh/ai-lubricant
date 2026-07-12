"""Database helpers for MCP Runtime plugins and versions.

MCP Runtime keeps service metadata in the existing mcp_services table and stores
custom/plugin revisions in mcp_plugin_versions. Versions are immutable; a
service's active_version_id points at the revision currently published by the
runtime.
"""
from __future__ import annotations

import json
import secrets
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
    for key, default in (("args", []), ("env_template", {}), ("tools_cache", None)):
        if key in d:
            d[key] = _json_value(d.get(key), default)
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


# ── 环境变量独立业务表 ──


async def list_service_env_vars(service_id: int, *, mask_secret: bool = True) -> list[dict]:
    """返回服务的环境变量；secret 值默认脱敏。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, key, value, secret, description, updated_at FROM mcp_service_env_vars WHERE service_id=$1 ORDER BY id",
            service_id,
        )
    out: list[dict] = []
    for r in rows:
        item = {
            "id": r["id"],
            "key": r["key"],
            "value": "" if (r["secret"] and mask_secret) else r["value"],
            "secret": bool(r["secret"]),
            "description": r["description"] or "",
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            "masked": bool(r["secret"]) and mask_secret,
        }
        out.append(item)
    return out


async def get_service_env(service_id: int) -> dict[str, str]:
    """返回服务环境变量的 key->value（含 secret 真实值），供 runtime 激活时注入。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return {}
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key, value FROM mcp_service_env_vars WHERE service_id=$1",
            service_id,
        )
    return {r["key"]: r["value"] for r in rows}


async def replace_service_env_vars(service_id: int, items: list[dict]) -> list[dict]:
    """全量替换服务的环境变量。items: [{key,value,secret,description}]。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM mcp_service_env_vars WHERE service_id=$1", service_id)
            for item in items:
                key = (item.get("key") or "").strip()
                if not key:
                    continue
                await conn.execute(
                    """
                    INSERT INTO mcp_service_env_vars(service_id, key, value, secret, description)
                    VALUES($1, $2, $3, $4, $5)
                    """,
                    service_id,
                    key,
                    item.get("value") or "",
                    bool(item.get("secret")),
                    item.get("description") or "",
                )
    return await list_service_env_vars(service_id, mask_secret=False)


async def delete_service_env_var(service_id: int, key: str) -> bool:
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM mcp_service_env_vars WHERE service_id=$1 AND key=$2",
            service_id,
            key,
        )
    return result.endswith("0") is False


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
        row = await conn.fetchrow(
            f"UPDATE mcp_users SET {', '.join(sets)} WHERE id=${idx} "
            "RETURNING id, name, token, enabled, chat_enabled, description, created_at, updated_at",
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
    """该 MCP 用户绑定且 enabled 的 agent 概要（网页面板的可选 agent 列表）。"""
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


async def delete_mcp_user(user_id: int) -> bool:
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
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


async def set_service_users(service_id: int, user_ids: list[int]) -> list[int]:
    """全量替换某服务的授权用户（事务内 DELETE + INSERT）。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    unique_ids = list(dict.fromkeys(int(u) for u in user_ids))
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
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
    """返回服务鉴权快照：{auth_enabled, allowed_tokens}。

    allowed_tokens 只含 enabled=TRUE 的用户 token，供 runtime activate 时快照。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return {"auth_enabled": False, "allowed_tokens": set()}
    async with PostgresClient.pool.acquire() as conn:
        enabled = await conn.fetchval(
            "SELECT auth_enabled FROM mcp_services WHERE id=$1", service_id
        )
        rows = await conn.fetch(
            """
            SELECT u.token FROM mcp_service_users su
            JOIN mcp_users u ON u.id = su.user_id
            WHERE su.service_id=$1 AND u.enabled=TRUE
            """,
            service_id,
        )
    return {
        "auth_enabled": bool(enabled),
        "allowed_tokens": {r["token"] for r in rows},
    }


# ── CDP 会话分配：把 cdp-bridge 的浏览器会话分配给某 MCP 用户控制 ──

async def list_session_grants(service_id: int) -> list[dict]:
    """返回某服务的会话→用户分配列表：[{session_id, user_id}]。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT session_id, user_id FROM mcp_cdp_session_grants WHERE service_id=$1 ORDER BY session_id",
            service_id,
        )
    return [{"session_id": r["session_id"], "user_id": r["user_id"]} for r in rows]


async def set_session_grants(service_id: int, grants: list[dict], *, granted_by: str = "") -> list[dict]:
    """全量替换某服务的会话分配。grants: [{session_id, user_id}]。

    user_id 为空/None 的项视为撤销该会话分配（不写入）。事务内 DELETE + INSERT。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    # 去重：同一 session_id 只保留最后一次分配。
    cleaned: dict[str, int] = {}
    for g in grants or []:
        sid = str(g.get("session_id") or "").strip()
        uid = g.get("user_id")
        if not sid or uid is None:
            continue
        cleaned[sid] = int(uid)
    async with PostgresClient.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM mcp_cdp_session_grants WHERE service_id=$1", service_id)
            for sid, uid in cleaned.items():
                await conn.execute(
                    "INSERT INTO mcp_cdp_session_grants(service_id, session_id, user_id, granted_by) "
                    "VALUES($1, $2, $3, $4) "
                    "ON CONFLICT(service_id, session_id) DO UPDATE SET user_id=EXCLUDED.user_id, granted_by=EXCLUDED.granted_by, granted_at=now()",
                    service_id,
                    sid,
                    uid,
                    granted_by or "",
                )
    return await list_session_grants(service_id)


async def get_session_grants_by_token(service_id: int) -> dict[str, set[str]]:
    """返回 {user_token: {session_id, ...}} 快照，供 CDP driver 做会话访问过滤。

    只含 enabled=TRUE 的用户。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return {}
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT u.token AS token, g.session_id AS session_id
            FROM mcp_cdp_session_grants g
            JOIN mcp_users u ON u.id = g.user_id
            WHERE g.service_id=$1 AND u.enabled=TRUE
            """,
            service_id,
        )
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r["token"], set()).add(r["session_id"])
    return out
