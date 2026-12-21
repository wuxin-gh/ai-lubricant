"""智能体管理域能力面方法 —— ``agent.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，MCP（``/mcp/agent/sse``）
单通道生效。薄包装层：业务复用 ``agent/api.py`` 的内部函数（网关 key 校验、principal
创建、级联删除）与 ``user_platform.service_agent_unified``（列表/详情），不新写控制
逻辑——与 HTTP 路由同一实现，避免两条创建/删除路径漂移。

身份口径（见 ``mcp_identity``）：
- 平台身份（平台级 principal / 平台 Agent）→ 可见/可管全部智能体（建出来的
  owner 是应急管理员，与 HTTP 管理员语义一致）。
- 用户/用户 Agent → 只见/只管自己名下的（``PostgresClient.get_agent_owned``）。
- 身份只来自请求 token，不接受调用方指定 owner（防横向越权）。
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Mapping

from loguru import logger

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .mcp_identity import forbid, resolve_caller


def _http_err(exc: Exception) -> MethodError:
    """agent.api 路由函数抛的 HTTPException → MethodError（保留语义码）。"""
    from fastapi import HTTPException

    if isinstance(exc, HTTPException):
        code = {
            400: "invalid_params",
            401: "forbidden",
            403: "forbidden",
            404: "not_found",
            409: "conflict",
            503: "unavailable",
        }.get(int(getattr(exc, "status_code", 0) or 0), "agent_error")
        return MethodError(str(getattr(exc, "detail", "") or exc), code=code)
    return MethodError(str(exc), code="agent_error")


async def _invoke(coro) -> Any:  # noqa: ANN001
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


def _require_available() -> None:
    from db import PostgresClient

    if not PostgresClient.pool:
        raise MethodError("Database not available", code="unavailable")


async def _resolve_int_id(agent_ref: str | int) -> int:
    """对外智能体 id（env UUID / 旧 int）→ 内部 int 主键。404 → not_found。"""
    from agent.api import _resolve_agent_int_id

    try:
        return await _resolve_agent_int_id(agent_ref)
    except Exception as exc:  # noqa: BLE001
        raise _http_err(exc) from exc


async def _ensure_can_manage(agent_id: int, user: str | None, is_admin: bool) -> None:
    """归属校验：平台身份全量；用户/用户 Agent 只能管自己的。404 口径不泄露存在性。"""
    from db import PostgresClient

    if user is None and is_admin:
        return
    if user is not None and await PostgresClient.get_agent_owned(user, agent_id):
        return
    raise MethodError(f"Agent {agent_id} not found", code="not_found")


# ── read ─────────────────────────────────────────────────────────────────────


@register_method(
    "agent.list",
    kind="read",
    description="列出智能体。平台身份返回全量；用户身份只返回自己创建的（含 enabled/disabled）。"
                "project_id 非空时按归属项目过滤。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string", "description": "归属项目 id（UUID，可空）"}},
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def agent_list(params: Mapping[str, Any]) -> dict[str, Any]:
    from user_platform.service_agent_unified import list_agent_rows

    user, is_admin = await resolve_caller()
    caller = user  # list_agent_rows：None=管理员全量；str=用户模式过滤
    if user is None and not is_admin:
        forbid()
    rows = await _invoke(list_agent_rows(caller, project_id=params.get("project_id") or None))
    return {"items": rows}


@register_method(
    "agent.get",
    kind="read",
    description="按 id 取单个智能体（id 可以是 agents int id、环境 UUID 或 env:<uuid>）。"
                "非本人（且非平台身份）按 not_found 处理。",
    params_schema={
        "type": "object",
        "properties": {"agent_id": {"type": "string"}},
        "required": ["agent_id"],
    },
    returns_schema={"type": "object"},
)
async def agent_get(params: Mapping[str, Any]) -> dict[str, Any]:
    user, is_admin = await resolve_caller()
    if user is None and not is_admin:
        forbid()
    caller = user
    from agent.api import get_agent as _get_agent

    result = await _invoke(_get_agent(str(params.get("agent_id") or ""), caller))
    if not result:
        raise MethodError(f"Agent {params.get('agent_id')} not found", code="not_found")
    return result


# ── write ────────────────────────────────────────────────────────────────────


@register_method(
    "agent.create",
    kind="write",
    description="创建统一智能体（本体 + 身份 + 大脑）。必填网关 key 与主模型；自动创建"
                " usage_type=agent 的 MCP principal 并绑定；platform 侧自动授予记忆能力。",
    params_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "智能体名（1-100 字）"},
            "main_api_key_id": {"type": "integer", "description": "网关 API Key id"},
            "main_model": {"type": "string", "description": "主模型"},
            "display_name": {"type": "string"},
            "description": {"type": "string"},
            "instructions": {"type": "string", "description": "每次 run 注入的指令"},
            "enabled": {"type": "boolean"},
            "node_id": {"type": "string", "description": "承载节点 id（空=服务端常驻）"},
            "provider": {"type": "string", "description": "编辑器 provider（缺省 lubricant）"},
            "project_id": {"type": "string"},
            "metadata": {"type": "object", "description": "编辑器专属属性（model_mapping/thinking 等）"},
        },
        "required": ["name", "main_api_key_id", "main_model"],
    },
    returns_schema={"type": "object"},
)
async def agent_create(params: Mapping[str, Any]) -> dict[str, Any]:
    _require_available()
    from agent.api import _create_agent_principal_for, _resolve_agent_owner, _validate_agent_gateway_key
    from db import PostgresClient
    from mcp_plugin_store import get_service_by_name, set_principal_grants

    user, is_admin = await resolve_caller()
    if user is None and not is_admin:
        forbid()

    name = str(params.get("name") or "").strip()
    if not (1 <= len(name) <= 100):
        raise MethodError("name 必须为 1-100 字", code="invalid_params")
    try:
        main_api_key_id = int(params.get("main_api_key_id"))
    except (TypeError, ValueError):
        raise MethodError("main_api_key_id 必须是整数", code="invalid_params") from None
    main_model = str(params.get("main_model") or "").strip()
    if not main_model:
        raise MethodError("main_model 必填", code="invalid_params")
    # key 归属校验与 HTTP 路由同口径（owner 视角）。
    owner_uid = await _invoke(_resolve_agent_owner(user))
    await _invoke(_validate_agent_gateway_key(main_api_key_id, owner_uid))

    metadata = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
    provider = (str(params.get("provider") or "lubricant")).strip().lower() or "lubricant"
    node_id = str(params.get("node_id") or "").strip()
    project_id = str(params.get("project_id") or "").strip() or None
    env_id = str(uuid.uuid4())

    async with PostgresClient.pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO agents(
                    name, display_name, description, instructions,
                    enabled, user_id,
                    main_api_key_id, main_model, model_mapping, thinking,
                    access, access_members,
                    node_id, provider, project_id, env_id, metadata
                ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11,$12::jsonb,$13,$14,$15,$16,$17::jsonb)
                RETURNING id, name, display_name, env_id, enabled, user_id
                """,
                name,
                str(params.get("display_name") or "").strip() or name,
                str(params.get("description") or ""),
                str(params.get("instructions") or ""),
                bool(params.get("enabled", True)),
                owner_uid,
                main_api_key_id, main_model, "{}", "",
                "only_me", "[]",
                node_id, provider, project_id, env_id, json.dumps(metadata, ensure_ascii=False),
            )
        except Exception as exc:  # noqa: BLE001 — 撞名/约束
            raise MethodError(f"创建智能体失败: {exc}", code="db_error") from None
    agent_id = int(row["id"])
    # 建 principal（usage_type=agent）并回填；失败回滚刚落的行，避免孤儿。
    try:
        principal_id = await _create_agent_principal_for(owner_uid, agent_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("[agent.mcp] auto-create principal failed agent=%s", agent_id)
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute("DELETE FROM agents WHERE id=$1", agent_id)
        raise MethodError(f"初始化智能体 MCP 配置失败: {exc}", code="db_error") from None
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE agents SET mcp_user_id=$2, updated_at=now() WHERE id=$1",
            agent_id, principal_id,
        )
    # 记忆是必选基础能力：建 agent 即授予 memory 服务（失败不阻断）。
    try:
        mem = await get_service_by_name("memory")
        if mem and mem.get("enabled"):
            await set_principal_grants(
                principal_id,
                [{"grant_key": "service", "grant_value": str(int(mem["id"]))}],
                owner_user_id=owner_uid,
            )
    except Exception:  # noqa: BLE001 — 能力面板还能补勾
        logger.warning("[agent.mcp] memory grant failed agent=%s", agent_id)
    return {
        "id": agent_id,
        "name": row["name"],
        "display_name": row["display_name"],
        "env_id": row["env_id"],
        "enabled": row["enabled"],
        "owner_user_id": row["user_id"],
        "mcp_principal_id": principal_id,
        "main_api_key_id": main_api_key_id,
        "main_model": main_model,
    }


@register_method(
    "agent.update",
    kind="write",
    description="部分更新智能体配置（display_name/description/instructions/enabled/main_model/"
                "main_api_key_id/node_id/provider/project_id/metadata）。仅更新显式传入字段。",
    params_schema={
        "type": "object",
        "properties": {
            "agent_id": {"type": "string", "description": "agents int id 或 env UUID"},
            "display_name": {"type": "string"},
            "description": {"type": "string"},
            "instructions": {"type": "string"},
            "enabled": {"type": "boolean"},
            "main_model": {"type": "string"},
            "main_api_key_id": {"type": "integer"},
            "node_id": {"type": "string"},
            "provider": {"type": "string"},
            "project_id": {"type": "string"},
            "metadata": {"type": "object"},
        },
        "required": ["agent_id"],
    },
    returns_schema={"type": "object"},
)
async def agent_update(params: Mapping[str, Any]) -> dict[str, Any]:
    _require_available()
    from agent.api import _validate_agent_gateway_key
    from db import PostgresClient

    user, is_admin = await resolve_caller()
    if user is None and not is_admin:
        forbid()
    agent_id = await _resolve_int_id(params.get("agent_id") or "")
    await _ensure_can_manage(agent_id, user, is_admin)

    updates: list[str] = []
    values: list[Any] = [agent_id]
    idx = 2

    async def _put(column: str, value: Any) -> None:
        nonlocal idx
        updates.append(f"{column}=${idx}")
        values.append(value)
        idx += 1

    if params.get("display_name") is not None:
        await _put("display_name", str(params["display_name"]))
    if params.get("description") is not None:
        await _put("description", str(params["description"]))
    if params.get("instructions") is not None:
        await _put("instructions", str(params["instructions"]))
    if params.get("enabled") is not None:
        await _put("enabled", bool(params["enabled"]))
    if params.get("main_model") is not None:
        await _put("main_model", str(params["main_model"]))
    if params.get("node_id") is not None:
        await _put("node_id", str(params["node_id"]))
    if params.get("provider") is not None:
        await _put("provider", str(params["provider"]).strip().lower())
    if params.get("project_id") is not None:
        await _put("project_id", str(params["project_id"]).strip() or None)
    if params.get("metadata") is not None:
        await _put("metadata", json.dumps(params["metadata"], ensure_ascii=False))
    if params.get("main_api_key_id") is not None:
        try:
            key_id = int(params["main_api_key_id"])
        except (TypeError, ValueError):
            raise MethodError("main_api_key_id 必须是整数", code="invalid_params") from None
        # 归属 owner 视角校验（平台身份 → 走应急管理员语义）。
        owner_for_key = user
        await _invoke(_validate_agent_gateway_key(key_id, owner_for_key))
        await _put("main_api_key_id", key_id)
    if not updates:
        raise MethodError("没有可更新字段", code="invalid_params")

    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE agents SET {', '.join(updates)}, updated_at=now() WHERE id=$1 "
            "RETURNING id, name, display_name, enabled, main_model",
            *values,
        )
    if not row:
        raise MethodError(f"Agent {agent_id} not found", code="not_found")
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "display_name": row["display_name"],
        "enabled": row["enabled"],
        "main_model": row["main_model"],
    }


@register_method(
    "agent.delete",
    kind="write",
    description="删除智能体（完整级联：节点目录/环境资源/技能绑定/principal/token/本地目录）。不可恢复。",
    params_schema={
        "type": "object",
        "properties": {"agent_id": {"type": "string"}},
        "required": ["agent_id"],
    },
    returns_schema={"type": "object"},
)
async def agent_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    _require_available()
    from agent.api import _delete_agent_cascade

    user, is_admin = await resolve_caller()
    if user is None and not is_admin:
        forbid()
    agent_id = await _resolve_int_id(params.get("agent_id") or "")
    await _ensure_can_manage(agent_id, user, is_admin)
    return await _invoke(_delete_agent_cascade(agent_id, caller=user))


@register_method(
    "agent.toggle",
    kind="write",
    description="启用/停用智能体（enabled 翻转）。停用后不能被派活/对话。",
    params_schema={
        "type": "object",
        "properties": {"agent_id": {"type": "string"}},
        "required": ["agent_id"],
    },
    returns_schema={"type": "object"},
)
async def agent_toggle(params: Mapping[str, Any]) -> dict[str, Any]:
    _require_available()
    from db import PostgresClient

    user, is_admin = await resolve_caller()
    if user is None and not is_admin:
        forbid()
    agent_id = await _resolve_int_id(params.get("agent_id") or "")
    await _ensure_can_manage(agent_id, user, is_admin)
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE agents SET enabled = NOT enabled, updated_at=now() "
            "WHERE id=$1 RETURNING id, enabled",
            agent_id,
        )
    if not row:
        raise MethodError(f"Agent {agent_id} not found", code="not_found")
    return {"id": int(row["id"]), "enabled": bool(row["enabled"])}
