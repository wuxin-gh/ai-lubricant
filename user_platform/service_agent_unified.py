"""智能体统一聚合（单表：``agents``）。

概念（D6 收敛后）：**智能体 = 本体（node × provider/编辑器）+ 身份 + 大脑 + 访问**。
「内置 vs 自定义」不是类型——``provider='lubricant'`` 且 ``node_id=''`` 即服务端内置，
其余为节点编辑器。工作目录运行时派生，不入表；能力（skill/mcp/plugin/kb）挂
``agent_resource_bindings``（不是列）。

本模块只做**读聚合**（列表 / 详情），供 ``agent/api.py`` 的 ``/agents`` 与
``/agents/{id}/detail`` 使用；写路径在 ``agent/api.py``。历史「环境」行已迁移为
``agents`` 行（``env_id`` 保留指向运行时载体，用于派发/统计兼容）。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from loguru import logger

# 心跳新鲜度宽限：节点 last_seen_at 超过此值视为离线（与节点侧失联判定同量级）。
_HEARTBEAT_GRACE_SECONDS = 180


def _jsonb_list(raw: Any) -> list:
    """JSONB 列归一成 list：asyncpg 无 codec 时返回 JSON 文本。非法值回落空表。"""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _jsonb_dict(raw: Any) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _iso(value: Any) -> str | None:
    try:
        return value.isoformat() if value is not None else None
    except Exception:  # noqa: BLE001
        return None


def _uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value is not None else None
    except Exception:  # noqa: BLE001
        return None


async def _fetch_agent_rows(caller: str | None, project_id: str | None) -> list[dict]:
    """取可见的 agent 行（原始 dict）。owner 制：调用者看自己的 + 显式共享给他的。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    sql = "SELECT * FROM agents WHERE enabled = TRUE"
    args: list[Any] = []
    pid = _uuid_or_none(project_id) if project_id else None
    if pid is not None:
        sql += " AND project_id = $1"
        args.append(pid)
    sql += " ORDER BY id ASC"
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    out = [dict(r) for r in rows]
    if caller is None:
        return out
    # 非管理员：owner 本人 / entire_workspace / specific_people 命中。
    from agent_service_v2.api import _resolve_team_id_safe  # 团队归属现算（mc_team_members）

    caller_uid = str(caller)
    visible: list[dict] = []
    team_cache: dict[str, str | None] = {}
    caller_team = await _resolve_team_id_safe(caller_uid)
    for r in out:
        owner = str(r.get("user_id") or "")
        if owner == caller_uid:
            visible.append(r)
            continue
        access = str(r.get("access") or "only_me")
        if access == "entire_workspace":
            visible.append(r)
            continue
        if access == "specific_people" and caller_uid in _jsonb_list(r.get("access_members")):
            visible.append(r)
            continue
        # 同团队：owner 的团队 == 调用者团队（不存 team_id 快照，现算）。
        if caller_team:
            if owner not in team_cache:
                team_cache[owner] = await _resolve_team_id_safe(owner)
            if team_cache[owner] and team_cache[owner] == caller_team:
                visible.append(r)
    return visible


async def _env_task_stats(env_ids: list[str]) -> dict[str, dict[str, Any]]:
    """按 env_id 统计 mc_tasks：运行次数 + 最近活跃时间（派发/统计兼容）。"""
    ids = [str(x) for x in env_ids if x]
    if not ids:
        return {}
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return {}
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT config_snapshot->>'env_id' AS env_id, "
                "       COUNT(*) AS run_count, MAX(last_active_at) AS last_active "
                "FROM mc_tasks "
                "WHERE config_snapshot->>'env_id' = ANY($1::text[]) "
                "GROUP BY 1",
                ids,
            )
        return {
            str(r["env_id"]): {
                "run_count": int(r["run_count"] or 0),
                "last_active_at": _iso(r["last_active"]),
            }
            for r in rows
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read env task stats failed: {}", exc)
        return {}


async def _node_states() -> dict[str, dict[str, Any]]:
    """节点在线表：``{node_id: {"online": bool, "name": str}}``。"""
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return {}
        from datetime import datetime, timezone

        current = datetime.now(timezone.utc)
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch("SELECT id, name, last_seen_at FROM mc_ac_nodes")
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            last_seen = r.get("last_seen_at")
            online = False
            if last_seen is not None:
                try:
                    online = (current - last_seen).total_seconds() <= _HEARTBEAT_GRACE_SECONDS
                except Exception:  # noqa: BLE001
                    online = False
            out[str(r.get("id") or "")] = {"online": online, "name": r.get("name") or ""}
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read node states failed: {}", exc)
        return {}


async def _user_names(user_ids: set[str]) -> dict[str, str]:
    """user_id → 显示名（mc_users.name）。取不到返回空 dict。"""
    ids = [u for u in user_ids if _uuid_or_none(u)]
    if not ids:
        return {}
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return {}
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id::text AS id, name FROM mc_users WHERE id = ANY($1::uuid[])",
                [uuid.UUID(x) for x in ids],
            )
        return {str(r["id"]): (r["name"] or "") for r in rows}
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read user names failed: {}", exc)
        return {}


def _row_to_list_item(
    r: dict,
    *,
    node_states: dict[str, dict[str, Any]],
    user_names: dict[str, str],
    task_stats: dict[str, dict[str, Any]],
) -> dict:
    """agent 行 → 列表项（AgentInstance 形状，前端列表用）。"""
    owner = str(r.get("user_id") or "")
    node_id = str(r.get("node_id") or "")
    provider = str(r.get("provider") or "lubricant")
    env_id = str(r["env_id"]) if r.get("env_id") else None
    node = node_states.get(node_id) if node_id else None
    online = bool(node and node.get("online"))
    stat = task_stats.get(env_id) if env_id else None
    metadata = _jsonb_dict(r.get("metadata"))
    main_model = r.get("main_model") or ""
    return {
        "id": r.get("id"),
        "env_id": env_id,
        "agent_id": r.get("id"),
        "name": r.get("display_name") or r.get("name"),
        "display_name": r.get("display_name") or r.get("name"),
        "description": r.get("description") or None,
        "provider": provider,
        "model": main_model or provider,
        "main_model": main_model,
        "enabled": bool(r.get("enabled")),
        "user_id": owner,
        "owner_display": user_names.get(owner) or None,
        "access": r.get("access") or "only_me",
        "access_members": _jsonb_list(r.get("access_members")),
        "mcp_user_id": r.get("mcp_user_id"),
        "instructions": r.get("instructions") or "",
        "thinking": r.get("thinking") or "",
        "model_mapping": _jsonb_dict(r.get("model_mapping")),
        "metadata": metadata,
        "node_id": node_id,
        "project_id": str(r["project_id"]) if r.get("project_id") else None,
        "runtime_name": (node.get("name") if node else node_id) or ("" if node_id else "内置（服务端）"),
        "online": online,
        "busy": False,
        "last_active_at": stat.get("last_active_at") if stat else None,
        "run_count": stat.get("run_count", 0) if stat else 0,
        "provision_state": "ready",
        "created_at": _iso(r.get("created_at")),
        "updated_at": _iso(r.get("updated_at")),
    }


async def list_agent_rows(caller: str | None, project_id: str | None = None) -> list[dict]:
    """列出调用者可见的智能体（单表 agents）。"""
    rows = await _fetch_agent_rows(caller, project_id)
    if not rows:
        return []
    owner_ids = {str(r.get("user_id") or "") for r in rows}
    env_ids = [str(r["env_id"]) for r in rows if r.get("env_id")]
    node_states, user_names, task_stats = await asyncio.gather(
        _node_states(), _user_names(owner_ids), _env_task_stats(env_ids),
    )
    return [
        _row_to_list_item(r, node_states=node_states, user_names=user_names, task_stats=task_stats)
        for r in rows
    ]


async def _get_agent_row(agent_id: str) -> dict | None:
    try:
        from db import PostgresClient

        if not PostgresClient.pool or not str(agent_id).isdigit():
            return None
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", int(agent_id))
        return dict(row) if row else None
    except Exception:  # noqa: BLE001
        return None


async def _agent_row_by_env(env_id: str) -> dict | None:
    """按运行时载体（env UUID）反查 agent 行。"""
    eid = _uuid_or_none(env_id)
    if eid is None:
        return None
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return None
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM agents WHERE env_id=$1 LIMIT 1", eid)
        return dict(row) if row else None
    except Exception:  # noqa: BLE001
        return None


async def _agent_resources(env_id: str | None) -> dict[str, list[str]]:
    """环境资源集（mc_task_environment_resources，按 env UUID 键）→ 按 kind 分组。

    合并后这是唯一真相源（派发/同步/安装都吃它）。env_id=agents.env_id。
    技能（skill）这一档返回的是**资源池引用 id**，与 SOP 绑定表（agent 私有技能）
    是两条不同来源，能力 tab 合并展示。
    """
    out: dict[str, list[str]] = {"skill": [], "mcp": [], "plugin": [], "kb": []}
    if not env_id:
        return out
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return out
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT kind, name, resource_id FROM mc_task_environment_resources WHERE env_id=$1",
                _uuid_or_none(env_id) or env_id,
            )
        for r in rows:
            kind = str(r.get("kind") or "")
            name = str(r.get("name") or r.get("resource_id") or "")
            if kind in out and name:
                out[kind].append(name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read agent resources failed: {}", exc)
    return out


async def _agent_capability_state(row: dict) -> dict:
    """能力 tab 的已选态：平台能力 / MCP 服务 / 技能 / 插件，四段各有真相源。

    * platform / mcp —— principal 的 service grants（运行时只挂有 grant 的服务）。
      内置服务归 platform、其余归 mcp，与 ``/agent/capability-catalog`` 同口径。
    * skills —— SOP 绑定表（内置恒生效，不在绑定集里）+ 环境 skill 资源。
    * plugins —— mc_task_environment_resources(kind=plugin)，值是资源池引用 id。
    """
    state: dict[str, Any] = {
        "platform": [], "mcp": [], "skills": [], "plugins": [],
        "skill_refs": [], "tools": [], "memory_required": True,
    }
    principal_id = row.get("mcp_user_id")
    if principal_id:
        try:
            import mcp_plugin_store

            service_ids = await mcp_plugin_store.list_services_for_mcp_user(int(principal_id))
            builtin_ids = {
                int(s["id"]) for s in await mcp_plugin_store.list_services()
                if bool(s.get("builtin")) or (s.get("kind") or "") == "builtin"
            }
            state["platform"] = [i for i in service_ids if i in builtin_ids]
            state["mcp"] = [i for i in service_ids if i not in builtin_ids]
            # 方法级授权（write/execute 工具），'service:tool' 形式回显。
            tool_grants = await mcp_plugin_store.get_principal_tool_grants(int(principal_id))
            state["tools"] = sorted(tool_grants.get(mcp_plugin_store.GRANT_TOOL_KEY, set()))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent-unified] read agent grants failed: {}", exc)
    try:
        from agent_service_v2.sop_service import list_bound_sop_ids

        state["skills"] = [str(s) for s in await list_bound_sop_ids(int(row["id"]))]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read agent sop bindings failed: {}", exc)
    env_id = row.get("env_id")
    if env_id:
        try:
            from db import PostgresClient

            if PostgresClient.pool:
                async with PostgresClient.pool.acquire() as conn:
                    prows = await conn.fetch(
                        "SELECT kind, resource_id FROM mc_task_environment_resources WHERE env_id=$1",
                        env_id,
                    )
                state["plugins"] = [
                    str(r["resource_id"]) for r in prows if str(r.get("kind")) == "plugin"
                ]
                state["skill_refs"] = [
                    str(r["resource_id"]) for r in prows if str(r.get("kind")) == "skill"
                ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent-unified] read agent env resources failed: {}", exc)
    return state


def _capabilities(r: dict, resources: dict[str, list[str]], state: dict | None = None) -> dict:
    """能力 tab：指令 + 四段已选态（平台能力/MCP/技能/插件）+ 大脑配置。

    ``platform``/``mcp`` 是服务 id（前端拿去和 catalog 对勾）；``skills`` 是 SOP
    绑定 id（内置恒生效、不进绑定集）；``plugins`` 是资源池引用 id。
    """
    st = state or {}
    return {
        "instructions": r.get("instructions") or "",
        "platform": st.get("platform", []),
        "mcp_services": st.get("mcp", []),
        "tools": st.get("tools", []),
        "skills": st.get("skills", []),
        "skill_refs": st.get("skill_refs", []),
        "plugins": st.get("plugins", []),
        "memory_required": True,
        "kb": resources.get("kb", []),
        "main_model": r.get("main_model") or "",
        "model_mapping": _jsonb_dict(r.get("model_mapping")),
        "thinking": r.get("thinking") or "",
    }


def _pack_detail(r: dict, *, capabilities: dict, resources: dict[str, list[str]]) -> dict:
    """agent 行 + capabilities → 前端 ``AgentDetail``（概览/工作/能力/设置）。"""
    metadata = _jsonb_dict(r.get("metadata"))
    item = _row_to_list_item(
        r, node_states={}, user_names={}, task_stats={},
    )
    env_vars = {
        "main_model": r.get("main_model") or "",
        "model_mapping": _jsonb_dict(r.get("model_mapping")),
        "thinking": r.get("thinking") or "",
        "metadata": metadata,
    }
    return {
        "agent": item,
        "overview": {"recent_tasks": [], "recent_chats": []},
        "capabilities": capabilities,
        "env_vars": env_vars,
        "access": {
            "access": r.get("access") or "only_me",
            "access_members": _jsonb_list(r.get("access_members")),
            "access_squad_id": None,
        },
    }


async def agent_detail(agent_ref: str, caller: str | None) -> dict | None:
    """智能体详情（四 tab 聚合）。

    ``agent_ref`` 可以是 agents.id、env UUID、或 ``env:<uuid>``（兼容旧入口）。
    """
    ref = str(agent_ref)
    row: dict | None = None
    if ref.startswith("env:"):
        row = await _agent_row_by_env(ref[4:])
    elif ref.isdigit():
        row = await _get_agent_row(ref)
    else:
        # 环境 UUID：反查 agent 行。
        row = await _agent_row_by_env(ref)
    if row is None:
        return None
    # 可见性：owner / entire_workspace / specific_people / 同团队。
    if caller is not None:
        from agent_service_v2.api import _resolve_team_id_safe

        caller_uid = str(caller)
        owner = str(row.get("user_id") or "")
        allowed = owner == caller_uid or (row.get("access") or "only_me") == "entire_workspace"
        if not allowed and (row.get("access") or "") == "specific_people":
            allowed = caller_uid in _jsonb_list(row.get("access_members"))
        if not allowed:
            caller_team = await _resolve_team_id_safe(caller_uid)
            owner_team = await _resolve_team_id_safe(owner) if owner else None
            allowed = bool(caller_team and owner_team and caller_team == owner_team)
        if not allowed:
            return None
    resources = await _agent_resources(str(row["env_id"]) if row.get("env_id") else None)
    state = await _agent_capability_state(row)
    return _pack_detail(
        row, capabilities=_capabilities(row, resources, state), resources=resources,
    )