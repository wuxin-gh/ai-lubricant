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

from user_platform.agent_access import strip_agent_config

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
    """取可见的 agent 行（原始 dict）。口径（2026-11-03 定版）：

    列表 = 自己创建的 + 访问权限授权可使用的。**管理员无全量豁免**——应急管理员
    Bearer（caller=None）先解析成其真实 uid，再与常人同口径过滤。同团队隐式放行
    已废除（团队归属不构成访问权限）。"""
    from db import PostgresClient
    from user_platform.agent_access import agent_can_use, resolve_caller_uid

    if not PostgresClient.pool:
        return []
    # 管理员（应急 Bearer=None）先解析成真实 uid：agent_can_use 的 None 语义是
    # 「单点可达任意」，直接传进列表过滤会把管理员又放成全量。
    caller_uid = await resolve_caller_uid(caller)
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

    visible: list[dict] = []
    for r in out:
        if await agent_can_use(r, caller_uid):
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


async def _recent_work_tasks(env_id: str, limit: int = 8) -> list[dict[str, Any]]:
    """最近指派给该智能体的 Issue（mc_work_task.assignee_type='agent'）。

    详情页概览「最近的工作」用；按更新时间倒序取前 ``limit`` 条。失败静默回 []：
    概览是增值展示，不能拖垮详情聚合。
    """
    env = str(env_id or "").strip()
    if not env:
        return []
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return []
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id::text, code, title, status, updated_at "
                "FROM mc_work_task "
                "WHERE assignee_type = 'agent' AND assignee_id = $1 "
                "ORDER BY updated_at DESC LIMIT $2",
                env, limit,
            )
        return [
            {
                "id": str(r["id"]),
                "code": r["code"],
                "title": r["title"],
                "status": r["status"],
                "updated_at": _iso(r["updated_at"]),
            }
            for r in rows
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read recent work tasks failed: {}", exc)
        return []


async def _recent_chats(env_id: str, limit: int = 8) -> list[dict[str, Any]]:
    """该智能体最近的会话（mc_tasks.config_snapshot.env_id），带消息数。

    消息数 = mc_task_events 里用户消息行数（client_message_id 非空），与执行
    记录/轮次统计同口径。失败静默回 []。
    """
    env = str(env_id or "").strip()
    if not env:
        return []
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return []
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT t.id::text, t.title, t.content, "
                "       (SELECT COUNT(*) FROM mc_task_events e "
                "         WHERE e.task_id = t.id AND e.client_message_id IS NOT NULL) AS message_count, "
                "       COALESCE(t.last_active_at, t.updated_at) AS updated_at "
                "FROM mc_tasks t "
                "WHERE t.config_snapshot->>'env_id' = $1 AND t.deleted_at IS NULL "
                "ORDER BY COALESCE(t.last_active_at, t.updated_at) DESC NULLS LAST LIMIT $2",
                env, limit,
            )
        return [
            {
                "id": str(r["id"]),
                "title": r["title"] or (r["content"] or "")[:60],
                "message_count": int(r["message_count"] or 0),
                "updated_at": _iso(r["updated_at"]),
            }
            for r in rows
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read recent chats failed: {}", exc)
        return []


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
    can_manage: bool = True,
) -> dict:
    """agent 行 → 列表项（AgentInstance 形状，前端列表用）。

    ``can_manage=False``（可使用但不可管理）时清空配置字段：指令/模型映射/思考档位/
    metadata/授权名单/小队绑定都不回；``model`` 展示列回落 provider 名。"""
    owner = str(r.get("user_id") or "")
    node_id = str(r.get("node_id") or "")
    provider = str(r.get("provider") or "lubricant")
    env_id = str(r["env_id"]) if r.get("env_id") else None
    node = node_states.get(node_id) if node_id else None
    if node_id:
        # 节点型编辑器：节点心跳新鲜才算在线。
        online = bool(node and node.get("online"))
    else:
        # 内置（服务端）运行时：对话就在本进程里跑，能应答这次列表请求即在线；
        # 只有代码准备未完成/失败时才算不可用。此前一律按节点心跳算，node_id 为
        # 空时恒 False——内置智能体在列表/选择器里永远挂「离线」。
        online = bool(r.get("enabled")) and str(r.get("provision_state") or "ready") not in (
            "provisioning",
            "failed",
        )
    stat = task_stats.get(env_id) if env_id else None
    metadata = _jsonb_dict(r.get("metadata"))
    main_model = r.get("main_model") or ""
    item = {
        "id": r.get("id"),
        "env_id": env_id,
        "agent_id": r.get("id"),
        "name": r.get("display_name") or r.get("name"),
        "display_name": r.get("display_name") or r.get("name"),
        "description": r.get("description") or None,
        # 头像（lucide 预设名或图片 URL；旧行缺列回落 None=首字母）。
        "icon": (r.get("icon") or "").strip() or None,
        "provider": provider,
        "model": main_model or provider,
        "main_model": main_model,
        "enabled": bool(r.get("enabled")),
        "user_id": owner,
        "owner_display": user_names.get(owner) or None,
        "access": r.get("access") or "only_me",
        "access_members": _jsonb_list(r.get("access_members")),
        "access_squad_id": str(r.get("access_squad_id") or "") or None,
        "mcp_user_id": r.get("mcp_user_id"),
        # 网关主 Key id（计费/限流归属 + 前端拉模型目录/就绪判定用）。
        # 前端 AgentConversation 以 main_api_key_id && model 判「可对话」，缺了它
        # /chats 的输入框永远禁用。
        "main_api_key_id": r.get("main_api_key_id"),
        "instructions": r.get("instructions") or "",
        "thinking": r.get("thinking") or "",
        "model_mapping": _jsonb_dict(r.get("model_mapping")),
        "metadata": metadata,
        "node_id": node_id,
        "project_id": str(r["project_id"]) if r.get("project_id") else None,
        # git 绑定 / 工作目录（管理端编辑表单回显现状用）。
        "repo_url": r.get("repo_url") or None,
        "git_identity_id": str(r["git_identity_id"]) if r.get("git_identity_id") else None,
        "workspace_mode": r.get("workspace_mode") or None,
        "external_path": r.get("external_path") or None,
        "runtime_name": (node.get("name") if node else node_id) or ("" if node_id else "内置（服务端）"),
        "online": online,
        "busy": False,
        "last_active_at": stat.get("last_active_at") if stat else None,
        "run_count": stat.get("run_count", 0) if stat else 0,
        # 代码准备状态（内置=服务端 clone；编辑器=节点 clone），详情页展示 + 重试用。
        "provision_state": str(r.get("provision_state") or "ready"),
        "provision_error": r.get("provision_error") or None,
        "can_manage": can_manage,
        "created_at": _iso(r.get("created_at")),
        "updated_at": _iso(r.get("updated_at")),
    }
    if not can_manage:
        strip_agent_config(item)
        item["access_squad_id"] = None
        item["model"] = provider
    return item


async def list_agent_rows(caller: str | None, project_id: str | None = None) -> list[dict]:
    """列出调用者可见（可使用）的智能体，并按可管理性裁剪配置字段。

    管理员无非全量豁免：``caller=None``（应急 Bearer）先解析成真实 uid 再过滤。
    """
    from user_platform.agent_access import is_admin_user, resolve_caller_uid

    # 管理员身份整轮只解析/查询一次；逐行 can_manage = 管理员 or owner。
    caller_uid = await resolve_caller_uid(caller)
    is_admin = caller is None or await is_admin_user(caller_uid)
    rows = await _fetch_agent_rows(caller_uid, project_id)
    if not rows:
        return []
    owner_ids = {str(r.get("user_id") or "") for r in rows}
    env_ids = [str(r["env_id"]) for r in rows if r.get("env_id")]
    node_states, user_names, task_stats = await asyncio.gather(
        _node_states(), _user_names(owner_ids), _env_task_stats(env_ids),
    )
    items: list[dict] = []
    for r in rows:
        can_manage = is_admin or str(r.get("user_id") or "") == caller_uid
        items.append(_row_to_list_item(
            r,
            node_states=node_states,
            user_names=user_names,
            task_stats=task_stats,
            can_manage=can_manage,
        ))
    return items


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
        "cdp_clients": [], "devices": [],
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
            # 已退役的孤儿 builtin 服务行（site-runner 等不在 catalog 声明源里）不下发：
            # 面板拿它和 catalog 对勾会得出「从未选中」，回显成幽灵已选项。
            from mcp_builtin.catalog import BUILTIN_SERVICE_SPECS as _CATALOG_SPECS

            live_builtin_ids = {
                int(s["id"]) for s in await mcp_plugin_store.list_services()
                if s.get("name") in {spec.name for spec in _CATALOG_SPECS}
            }
            builtin_ids &= live_builtin_ids
            state["platform"] = [i for i in service_ids if i in builtin_ids]
            state["mcp"] = [i for i in service_ids if i not in builtin_ids]
            # 记忆恒挂（必选基础能力）：历史 Agent 可能缺 grant 行（运行时
            # _with_mandatory_services 仍会挂载），这里按已选回显，保证面板勾选态
            # 与实际生效一致——否则「必选」显示成未勾选。
            mem = await mcp_plugin_store.get_service_by_name("memory")
            if mem and mem.get("id") is not None and int(mem["id"]) not in state["platform"]:
                state["platform"].append(int(mem["id"]))
            # 方法级授权（write/execute 工具），'service:tool' 形式回显。
            tool_grants = await mcp_plugin_store.get_principal_tool_grants(int(principal_id))
            state["tools"] = sorted(tool_grants.get(mcp_plugin_store.GRANT_TOOL_KEY, set()))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent-unified] read agent grants failed: {}", exc)
    try:
        from agent_service_v2.skill_runtime import list_bound_skill_ids

        state["skills"] = [str(s) for s in await list_bound_skill_ids(int(row["id"]))]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read agent skill bindings failed: {}", exc)
    # 资源直绑回显（独立授权域，空 = 该类能力无权限）。
    try:
        import mcp_plugin_store as _mps

        state["cdp_clients"] = [
            str(r) for r in await _mps.list_cdp_client_binds_for_agent(int(row["id"]))
        ]
        state["devices"] = [
            str(r) for r in await _mps.list_device_binds_for_agent(int(row["id"]))
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-unified] read agent resource binds failed: {}", exc)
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
        "cdp_clients": st.get("cdp_clients", []),
        "devices": st.get("devices", []),
        "memory_required": True,
        "kb": resources.get("kb", []),
        "main_model": r.get("main_model") or "",
        "model_mapping": _jsonb_dict(r.get("model_mapping")),
        "thinking": r.get("thinking") or "",
    }


def _pack_detail(
    r: dict, *, capabilities: dict, resources: dict[str, list[str]],
    node_states: dict[str, dict[str, Any]] | None = None,
    task_stats: dict[str, dict[str, Any]] | None = None,
    recent_tasks: list[dict[str, Any]] | None = None,
    recent_chats: list[dict[str, Any]] | None = None,
) -> dict:
    """agent 行 + capabilities → 前端 ``AgentDetail``（概览/工作/能力/设置）。

    ``task_stats`` 供详情页头部「总运行次数/最近活跃」（此前详情聚合写死空 dict，
    详情页运行次数恒 0、最近活跃恒空——列表页有算但详情页没传）。"""
    metadata = _jsonb_dict(r.get("metadata"))
    item = _row_to_list_item(
        r, node_states=node_states or {}, user_names={},
        task_stats=task_stats or {},
    )
    env_vars = {
        "main_model": r.get("main_model") or "",
        "model_mapping": _jsonb_dict(r.get("model_mapping")),
        "thinking": r.get("thinking") or "",
        "metadata": metadata,
    }
    return {
        "agent": item,
        "overview": {
            "recent_tasks": recent_tasks or [],
            "recent_chats": recent_chats or [],
        },
        "capabilities": capabilities,
        "env_vars": env_vars,
        "access": {
            "access": r.get("access") or "only_me",
            "access_members": _jsonb_list(r.get("access_members")),
            "access_squad_id": str(r.get("access_squad_id") or "") or None,
        },
        "can_manage": True,
    }


async def agent_detail(agent_ref: str, caller: str | None) -> dict | None:
    """智能体详情（四 tab 聚合）。

    ``agent_ref`` 可以是 agents.id、env UUID、或 ``env:<uuid>``（兼容旧入口）。
    """
    from user_platform.agent_access import agent_can_use, agent_can_manage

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
    # 可见性：仅由 agent_can_use 判定（owner / entire_workspace / specific_people / specific_squad）。
    if caller is not None and not await agent_can_use(row, caller):
        return None
    # 可管理（看/改能力与设置）：仅 owner 与管理员；否则清配置字段。
    can_manage = True
    if caller is not None and not await agent_can_manage(row, caller):
        can_manage = False
    # 节点在线表只查一次：header「机器」要显示节点名（node_states 为空会回落成
    # node_id——此前详情页机器一直显示成机器 id 的根因）。
    node_states = await _node_states()
    env_id = str(row.get("env_id")) if row.get("env_id") else None
    task_stats = await _env_task_stats([env_id]) if env_id else {}
    if not can_manage:
        # 可使用但不可管理：只回概览/工作所需（能力/设置/访问三块置 None，
        # 前端按 can_manage 不渲染对应 tab，也不会发起对应请求）。
        return {
            "agent": _row_to_list_item(
                row, node_states=node_states, user_names={}, task_stats=task_stats, can_manage=False,
            ),
            "overview": {"recent_tasks": [], "recent_chats": []},
            "capabilities": None,
            "env_vars": None,
            "access": None,
            "can_manage": False,
        }
    resources = await _agent_resources(env_id) if env_id else {}
    state = await _agent_capability_state(row)
    recent_tasks = await _recent_work_tasks(env_id) if env_id else []
    recent_chats = await _recent_chats(env_id) if env_id else []
    return _pack_detail(
        row, capabilities=_capabilities(row, resources, state), resources=resources,
        node_states=node_states, task_stats=task_stats,
        recent_tasks=recent_tasks, recent_chats=recent_chats,
    )