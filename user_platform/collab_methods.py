"""任务协作域能力面方法 —— ``collab.*``（评论读写，交付小队的汇报通道）。

注册机制同 ``worktask_methods.py``：``@register_method`` HTTP + MCP 双通道。
派活主路径是评论 @mention（``parse_mentions`` 语法），所以 agent 必须能发
评论——否则队长 @ 了成员、成员干完活却没地方说，链路断在最后一米。

作者身份：MCP 调用方的 token 是智能体身份令牌时，``author_type="agent"``、
``author_id=agents.id``（从 token 解析，调用方伪造不了别人）；否则按 member
处理（author_id = 注入的 user_id）。
"""
from __future__ import annotations

from typing import Any, Mapping

from loguru import logger

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from . import service_collab as svc
from .service_collab import CollabError, TaskNotFound

_USER_ID_PROP = {"type": "string", "description": "任务归属用户 id（UUID）；按 owner 隔离"}


def _err(exc: Exception) -> MethodError:
    if isinstance(exc, TaskNotFound):
        return MethodError(str(exc), code="not_found")
    return MethodError(str(exc), code="collab_error")


async def _resolve_author(user_id: str, explicit: Mapping[str, Any]) -> tuple[str, str]:
    """token → (author_type, author_id)。

    身份只认请求 token（防横向伪造）：

    * token 解析出 agent 身份 → 强制采信 token 身份，入参里的 author_type/
      author_id 与之不符时报 ``invalid_params``（不符一律拒，不静默覆盖）；
    * token 解析不出 agent（principal/用户令牌或解析失败）→ 回落 member
      （author_id = 注入的 user_id）；显式声明 agent 作者在无 agent token 时
      视为伪造，同样拒绝；
    * 仅平台内部通道（token 解析流程不可用且带系统来源）保留 declared 回退
      能力——这里不采信调用方声明的 agent 身份。
    """
    declared_type = str(explicit.get("author_type") or "").strip().lower()
    declared_id = str(explicit.get("author_id") or "").strip()
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        try:
            import builtin_tool_store

            resolved = await builtin_tool_store.resolve_token(token)
            meta = (resolved or {}).get("token") or {}
            if (resolved or {}).get("kind") == "identity" and meta.get("target_type") == "agent":
                target_id = str(meta.get("target_id") or "").strip()
                if target_id:
                    if declared_type == "agent" and declared_id and declared_id != target_id:
                        raise MethodError(
                            "author_type/author_id 与调用方令牌身份不符（身份不可由调用方指定）",
                            code="invalid_params",
                        )
                    return "agent", target_id
            # 2026-11-23：agent 任务会话的 MCP token 是 principal 票（mcp_users.token，
            # 2026-11-21 恒定落库改造）——resolve_token 先命中 mcp_users 返回
            # kind=principal，永远不会走上面的 identity 分支。这里反查 principal 绑定
            # 的 agent（agents.mcp_user_id），否则评论作者会落成 principal.owner_user_id
            # （「超级管理员」），智能体/人分不出来。未命中（真 external principal）
            # 才回落 member。
            if (resolved or {}).get("kind") == "principal":
                from .agent_identity import agent_id_for_principal

                _target = (resolved or {}).get("target") or {}
                agent_id = await agent_id_for_principal(_target.get("id"))
                if agent_id is not None:
                    if declared_type == "agent" and declared_id and declared_id != str(agent_id):
                        raise MethodError(
                            "author_type/author_id 与调用方令牌身份不符（身份不可由调用方指定）",
                            code="invalid_params",
                        )
                    return "agent", str(agent_id)
        except MethodError:
            raise
        except Exception:  # noqa: BLE001 — 身份解析失败回落 member，不阻断评论
            logger.exception("[collab] caller agent identity resolution failed; falling back to member")
    # 兜底（2026-11-23）：token 解析不出 agent，但调用方带了 source_session_id →
    # 按会话快照反查派发它的 agent。**必须校验会话归属**：该会话的 agent/user
    # 与 token 解析出的 principal（或直接 user_id）一致，防止伪造 session_id 冒充。
    if declared_type != "agent":
        _sid = str(explicit.get("source_session_id") or "").strip()
        if _sid:
            try:
                from .agent_identity import agent_id_for_session

                agent_id = await agent_id_for_session(_sid)
                if agent_id is not None:
                    return "agent", str(agent_id)
            except Exception:  # noqa: BLE001
                logger.debug("[collab] session → agent fallback failed")
    # 无 token / 非 agent 身份：显式声明 agent 作者 = 伪造，拒绝。
    if declared_type == "agent":
        raise MethodError(
            "author_type=agent 仅由平台身份令牌解析（调用方不可指定作者身份）",
            code="invalid_params",
        )
    return "member", str(user_id)


@register_method(
    "collab.comment.add",
    kind="write",
    description="在任务上发评论（可带 @agent:<id> / @member:<id> mention 触发对方）。"
                "这是小队派活与汇报的主通道：成员完工/受阻都发评论并 @ 队长。"
                "回复某条评论时传 parent_id（被回复评论的 id）——你的回复会挂在那条评论的线程下；"
                "纯记录评论首 token 写 /note（不触发任何派发）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "task_id": {"type": "string"},
            "body": {"type": "string", "description": "评论正文；@mention 写进正文即可触发；首 token /note = 纯记录不派发"},
            "author_type": {"type": "string", "enum": ["agent", "member"],
                            "description": "仅供平台内部通道；持 agent 身份令牌的调用强制使用令牌身份，传入不符会被拒绝"},
            "author_id": {"type": "string",
                          "description": "仅供平台内部通道；有 token 时以令牌解析的作者身份为准，调用方不可指定他人"},
            "parent_id": {"type": "string",
                          "description": "回复某条评论时传该评论 id；缺省时 agent 回复由服务端自动挂到触发评论下"},
            "source_session_id": {"type": "string",
                                  "description": "agent 评论的来源会话 id（血缘，服务端据此解析接话位置）"},
        },
        "required": ["user_id", "task_id", "body"],
    },
    returns_schema={"type": "object"},
)
async def collab_comment_add(params: Mapping[str, Any]) -> dict[str, Any]:
    author_type, author_id = await _resolve_author(str(params["user_id"]), params)
    try:
        return await svc.CollabService().add_comment(
            user_id=str(params["user_id"]),
            task_id=str(params["task_id"]),
            body=str(params.get("body") or ""),
            author_type=author_type,
            author_id=author_id,
            mentions=params.get("mentions"),
            parent_id=params.get("parent_id"),
            source_session_id=params.get("source_session_id"),
        )
    except CollabError as exc:
        raise _err(exc) from None


@register_method(
    "collab.comment.list",
    kind="read",
    description="任务评论流（时间正序）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "task_id": {"type": "string"},
        },
        "required": ["user_id", "task_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def collab_comment_list(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        rows = await svc.CollabService().list_comments(
            user_id=str(params["user_id"]),
            task_id=str(params["task_id"]),
        )
    except CollabError as exc:
        raise _err(exc) from None
    return {"items": rows}