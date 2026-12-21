"""MCP 方法面的调用方身份解析 —— 各 ``*_methods`` 域共享。

与 ``platform_service_plugin._resolve_caller_user_id``（token → owner user）同源，
这里补齐**管理口径**并把「身份只来自请求 token」固化成约定：

- principal token：``mcp_users.owner_user_id`` 非空 → C 端用户（is_admin 查
  ``mc_users.role``）；NULL（平台级 principal，仅管理员可建）→ 平台身份
  （user_id=None, is_admin=True）。
- agent identity：``agents.user_id`` 非空 → 归属用户；NULL（平台 Agent）→ 平台身份。
- task identity：``tasks.user_id``（无管理语义）。
- 解析不出（无 token / 外部 service token / DB 不可用）→ ``(None, False)``：
  handler 据此拒绝 —— 方法面绝不对匿名调用方放行管理动作。

handler **不接受**调用方指定身份：显式传 user_id 之类参数一律忽略，
身份只认请求 token（防横向越权，与 ``git_methods._resolve_caller_agent_id`` 同约定）。
"""
from __future__ import annotations

from loguru import logger


async def resolve_caller() -> tuple[str | None, bool]:
    """请求 token → (user_id, is_admin)。解析不出 → (None, False)。

    user_id=None 且 is_admin=True 表示**平台身份**（平台级 principal /
    平台 Agent，均为管理员配置），按管理口径放行并留给各域审计。
    """
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
    except Exception:  # noqa: BLE001 — 无 runtime（纯 HTTP 面）→ 匿名
        return None, False
    if not token:
        return None, False
    try:
        import builtin_tool_store

        resolved = await builtin_tool_store.resolve_token(token)
    except Exception:  # noqa: BLE001 — 身份解析失败按匿名拒绝，不升级 500
        logger.exception("[mcp-identity] token resolve failed")
        return None, False
    if not resolved:
        return None, False
    kind = resolved.get("kind")
    from db import PostgresClient

    if not PostgresClient.pool:
        return None, False
    pool = PostgresClient.pool
    if kind == "principal":
        target = resolved.get("target") or {}
        tid = target.get("id")
        if tid is None:
            return None, False
        row = await pool.fetchrow(
            "SELECT owner_user_id::text AS owner FROM mcp_users WHERE id=$1", int(tid),
        )
        owner = (row or {}).get("owner") if row else None
        if not owner:
            # 平台级 principal（管理员建）：按管理身份放行。
            return None, True
        return owner, await _is_admin_user(owner)
    if kind == "identity":
        meta = resolved.get("token") or {}
        target_type = meta.get("target_type")
        target_id = meta.get("target_id")
        if target_type == "agent" and target_id and str(target_id).isdigit():
            row = await pool.fetchrow(
                "SELECT user_id FROM agents WHERE id=$1", int(target_id),
            )
            owner = str(row["user_id"]) if row and row["user_id"] else None
            if not owner:
                return None, True  # 平台 Agent（owner=NULL，管理员建）
            return owner, await _is_admin_user(owner)
        if target_type == "task" and target_id:
            owner = await pool.fetchval(
                "SELECT user_id::text FROM tasks WHERE id=$1", str(target_id),
            )
            return (str(owner), False) if owner else (None, False)
    return None, False


async def _is_admin_user(user_id: str) -> bool:
    """C 端账号是否管理员（``mc_users.role='admin'``）；解析失败按非管理员。"""
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return False
        role = await PostgresClient.pool.fetchval(
            "SELECT role FROM mc_users WHERE id::text = $1", str(user_id),
        )
        return str(role or "") == "admin"
    except Exception:  # noqa: BLE001 — 权限判定失败偏安全
        return False


async def actor_from_token() -> str | None:
    """token → user_id（不展开管理语义）。squad.* 的 actor 注入用。

    actor 参与 service 层的项目权限校验（``_ensure_project_access``）：
    有 user → 以该用户身份校验；平台身份（None）→ 维持 service 层
    「服务端内部调用」的既有特权语义。
    """
    user, _is_admin = await resolve_caller()
    return user


def forbid(message: str = "需要 MCP 身份令牌（principal / agent identity），且调用方无权执行该操作"):
    """匿名 / 无权调用方的统一拒绝。"""
    from testing_platform.surface.methods import MethodError

    raise MethodError(message, code="forbidden")
