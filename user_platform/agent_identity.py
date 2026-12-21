"""MCP 调用方身份解析：principal 票 → agent 身份的收口（2026-11-23）。

背景：agent 任务会话下发的 MCP token 是 ``mcp_users.token`` 明文（principal 票，
2026-11-21「token 恒定落库」改造），``builtin_tool_store.resolve_token`` 先命中
mcp_users 返回 ``kind="principal"``，永远轮不到 builtin_tool_tokens 的 identity
分支。而不少读点（collab 评论署名、squad.activity、activity 的 agent actor）
只认 ``kind=="identity" && target_type=="agent"`` → principal 票下身份全部退化：
评论作者落成 ``principal.owner_user_id``（超级管理员），squad.activity 直接
forbidden，activity 署名失真。

本模块把「principal → agent」的反查收口成一处：principal.id（mcp_users.id）→
``agents.mcp_user_id`` 反查，命中即视为该 agent。未命中（真 external principal，
如某人的个人 MCP 用户）仍返回 None —— **绝不把任意 principal 当 agent**。

依赖纪律：PostgresClient / builtin_tool_store / mcp_runtime 全在本模块内延迟
import。原因：collab_methods 顶层 import ``testing_platform.surface.methods``，而
surface 又反向 import user_platform 七域——把本模块做成轻量叶子，供
service_work_task / service_squad / collab_methods 在热区引用而不引入环。
"""
from __future__ import annotations

import uuid
from typing import Any

__all__ = [
    "agent_id_for_principal",
    "agent_id_for_resolved_token",
    "current_agent_id",
    "current_agent_identity",
    "agent_id_for_session",
]


async def agent_id_for_principal(principal_id: Any) -> int | None:
    """principal id（mcp_users.id）→ 绑定的 agent id；无绑定返回 None。

    ``agents.mcp_user_id`` 无唯一约束（历史遗留可能多条），按 enabled + id
    升序取第一条（与 ``mcp_plugin_store.list_agents_for_mcp_user`` 口径一致）。
    """
    try:
        pid = int(principal_id)
    except (TypeError, ValueError):
        return None
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return None
        async with PostgresClient.pool.acquire() as conn:
            val = await conn.fetchval(
                "SELECT id FROM agents WHERE mcp_user_id=$1 AND enabled=TRUE "
                "ORDER BY id LIMIT 1",
                pid,
            )
    except Exception:  # noqa: BLE001 — 反查失败按无 agent 身份处理
        return None
    return int(val) if val is not None else None


async def agent_id_for_resolved_token(resolved: dict[str, Any] | None) -> int | None:
    """``resolve_token`` 结果 → agent id（identity 票直取；principal 票反查）。"""
    if not isinstance(resolved, dict):
        return None
    kind = resolved.get("kind")
    if kind == "identity":
        meta = resolved.get("token") or {}
        if meta.get("target_type") == "agent":
            tid = str(meta.get("target_id") or "")
            if tid.isdigit():
                return int(tid)
        return None
    if kind == "principal":
        target = resolved.get("target") or {}
        return await agent_id_for_principal(target.get("id"))
    return None


async def current_agent_id() -> int | None:
    """当前 MCP 调用栈的 agent id（principal / identity 票都认）；非 MCP 返回 None。"""
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
    except Exception:  # noqa: BLE001 — 非 MCP 调用栈
        return None
    if not token:
        return None
    try:
        import builtin_tool_store

        resolved = await builtin_tool_store.resolve_token(token)
    except Exception:  # noqa: BLE001 — 解析失败按无身份
        return None
    return await agent_id_for_resolved_token(resolved)


async def current_agent_identity() -> tuple[int, str | None] | None:
    """当前调用的 agent 身份 ``(agent_id, owner_user_id)``；非 agent 身份返回 None。"""
    agent_id = await current_agent_id()
    if agent_id is None:
        return None
    owner: str | None = None
    try:
        from db import PostgresClient

        if PostgresClient.pool:
            async with PostgresClient.pool.acquire() as conn:
                owner = await conn.fetchval(
                    "SELECT user_id::text FROM agents WHERE id=$1", agent_id
                )
    except Exception:  # noqa: BLE001 — owner 查不到不影响 agent 身份
        owner = None
    return agent_id, (str(owner) if owner else None)


async def agent_id_for_session(session_id: Any) -> int | None:
    """会话（mc_tasks.id）→ 派发它的 agent id（兜底用；校验归属由调用方做）。

    agent 会话派发时 ``mc_tasks.config_snapshot.agent_id`` / ``mc_tasks.agent_id``
    列都记着 agent（task_service 快照 + database 回填）。仅当 token 解析不出
    agent 身份时用于兜底，且调用方**必须**校验该会话确属当前调用方。
    """
    sid = None
    try:
        sid = uuid.UUID(str(session_id))
    except (TypeError, ValueError):
        return None
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return None
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT agent_id, config_snapshot->>'agent_id' AS snap_agent "
                "FROM mc_tasks WHERE id=$1 LIMIT 1",
                sid,
            )
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    for key in ("agent_id", "snap_agent"):
        val = row.get(key)
        if val is not None and str(val).strip().isdigit():
            return int(str(val).strip())
    return None
