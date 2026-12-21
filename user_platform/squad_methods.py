"""小队管理域能力面方法 —— ``squad.*``。

注册机制同 ``kb/methods.py``：``@register_method`` 一处注册，HTTP（``POST /api/v1/testing/methods/squad.list``）
与 MCP（``/mcp/squad/sse`` 的 tools/list·tools/call）双通道生效。本模块被
``testing_platform.surface`` import 即注册（见该包 ``__init__.py``）。

薄包装层：每个方法只做参数转 + 异常归一，业务在 ``service_squad``。service 需要
``created_by``/``owner_user_id`` 的归属字段从 ``params`` 取——MCP 调用方（agent/外部客户端）
没有 session，由调用方显式传；网关侧 token→principal→user 的注入留到插件层（见
``platform_service_plugin._with_caller``）。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from . import service_squad as svc
from .service_squad import SquadError


def _err(exc: Exception, *, code: str = "squad_error") -> MethodError:
    """SquadError → MethodError（业务码归一，不落 internal_error）。"""
    return MethodError(str(exc), code=code)


async def _mcp_actor() -> str | None:
    """MCP 调用方的 actor（token → owner user id）。

    ``service_squad`` 的 actor 参与**项目级权限校验**（``_ensure_project_access``）：
    有 user → 以该用户身份校验读写权限；None（HTTP 直调 / 无 token / 平台身份）
    在 service 层按「无权」收口——特权只留给显式 ``internal=True`` 的内部链路。
    MCP 调用（有 token）必须落 actor——否则任何拿到 squad 服务的 principal 都能
    在任意项目建队/改队（横向越权）。
    """
    from .mcp_identity import actor_from_token

    return await actor_from_token()


@register_method(
    "squad.list",
    kind="read",
    description="列出项目下的协作小队（按创建时间倒序）。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 id（UUID）"},
            "enabled_only": {"type": "boolean", "description": "仅返回 enabled（默认 true）"},
        },
        "required": ["project_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def squad_list(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        rows = await svc.list_squads(
            project_id=params["project_id"],
            enabled_only=bool(params.get("enabled_only", True)),
            actor=await _mcp_actor(),
        )
    except SquadError as exc:
        raise _err(exc) from None
    return {"items": [svc.to_dict(r) for r in rows]}


@register_method(
    "squad.get",
    kind="read",
    description="按 id 取小队详情。",
    params_schema={
        "type": "object",
        "properties": {"squad_id": {"type": "string", "description": "小队 id（UUID）"}},
        "required": ["squad_id"],
    },
    returns_schema={"type": "object"},
)
async def squad_get(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        row = await svc.get_squad_for_actor(params["squad_id"], await _mcp_actor())
    except SquadError as exc:
        raise _err(exc) from None
    if not row:
        raise _err(SquadError("squad not found"), code="not_found")
    return svc.to_dict(row)


@register_method(
    "squad.create",
    kind="write",
    description="新建小队。leader 必须是 members 里 type=agent 的一员；members 留空则默认只含 leader。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "归属项目 id"},
            "name": {"type": "string", "description": "小队名称"},
            "leader_agent_id": {"type": "integer", "description": "leader 的 agent id"},
            "created_by": {"type": "string", "description": "创建人 user id（UUID）"},
            "description": {"type": "string", "description": "团队介绍（可选）"},
            "instructions": {"type": "string", "description": "leader 路由时的指引 prompt（可选）"},
            "icon": {"type": "string", "description": "icon 名或图片 URL（可选）"},
            "members": {
                "type": "array",
                "description": "成员清单 [{type: member|agent, id: str}]（可选；缺省只含 leader）",
                "items": {"type": "object"},
            },
            "owner_user_id": {"type": "string", "description": "负责人（可选；默认= created_by）"},
        },
        "required": ["project_id", "name", "leader_agent_id", "created_by"],
    },
    returns_schema={"type": "object"},
)
async def squad_create(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        row = await svc.create(
            project_id=params["project_id"],
            name=str(params.get("name") or ""),
            leader_agent_id=int(params["leader_agent_id"]),
            created_by=params["created_by"],
            description=str(params.get("description") or ""),
            instructions=str(params.get("instructions") or ""),
            members=params.get("members"),
            owner_user_id=params.get("owner_user_id"),
            icon=params.get("icon"),
            actor=await _mcp_actor(),
        )
    except (SquadError, ValueError, TypeError) as exc:
        raise _err(exc, code="invalid_params") from None
    return svc.to_dict(row)


@register_method(
    "squad.update",
    kind="write",
    description="改小队属性（name/description/instructions/leader/owner/enabled/icon）；字段缺省不改。",
    params_schema={
        "type": "object",
        "properties": {
            "squad_id": {"type": "string"},
            "name": {"type": "string"},
            "description": {"type": "string"},
            "instructions": {"type": "string"},
            "leader_agent_id": {"type": "integer", "description": "新 leader 的 agent id（必须在 members 内）"},
            "owner_user_id": {"type": "string"},
            "enabled": {"type": "boolean"},
            "icon": {"type": "string"},
        },
        "required": ["squad_id"],
    },
    returns_schema={"type": "object"},
)
async def squad_update(params: Mapping[str, Any]) -> dict[str, Any]:
    patch = {
        k: v
        for k, v in {
            "name": params.get("name"),
            "description": params.get("description"),
            "instructions": params.get("instructions"),
            "leader_agent_id": int(params["leader_agent_id"]) if params.get("leader_agent_id") is not None else None,
            "owner_user_id": params.get("owner_user_id"),
            "enabled": bool(params["enabled"]) if params.get("enabled") is not None else None,
            "icon": params.get("icon"),
        }.items()
        if v is not None or k == "icon"  # icon="" 显式清空（None 表示不改）
    }
    try:
        row = await svc.update(params["squad_id"], actor=await _mcp_actor(), **patch)
    except (SquadError, ValueError, TypeError) as exc:
        code = "not_found" if "not found" in str(exc) else "invalid_params"
        raise _err(exc, code=code) from None
    return svc.to_dict(row)


@register_method(
    "squad.add_member",
    kind="write",
    description="加一个成员（member 或 agent）到小队；去重幂等。role 是给队长名册的职责描述（可缺省）。",
    params_schema={
        "type": "object",
        "properties": {
            "squad_id": {"type": "string"},
            "member_type": {"type": "string", "enum": ["member", "agent"]},
            "member_id": {"type": "string", "description": "agent=agents.id 的 str；member=用户 UUID"},
            "role": {"type": "string", "description": "成员职责描述（缺省不碰；空串清空；非空写入）"},
        },
        "required": ["squad_id", "member_type", "member_id"],
    },
    returns_schema={"type": "object"},
)
async def squad_add_member(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        row = await svc.add_member(
            params["squad_id"],
            member_type=str(params["member_type"]),
            member_id=str(params["member_id"]),
            role=params.get("role"),
            actor=await _mcp_actor(),
        )
    except SquadError as exc:
        code = "not_found" if "not found" in str(exc) else "invalid_params"
        raise _err(exc, code=code) from None
    return svc.to_dict(row)


@register_method(
    "squad.remove_member",
    kind="write",
    description="从小队移除一个成员；不能移除 leader 本身（先换 leader 或禁用小队）。",
    params_schema={
        "type": "object",
        "properties": {
            "squad_id": {"type": "string"},
            "member_type": {"type": "string", "enum": ["member", "agent"]},
            "member_id": {"type": "string"},
        },
        "required": ["squad_id", "member_type", "member_id"],
    },
    returns_schema={"type": "object"},
)
async def squad_remove_member(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        row = await svc.remove_member(
            params["squad_id"],
            member_type=str(params["member_type"]),
            member_id=str(params["member_id"]),
            actor=await _mcp_actor(),
        )
    except SquadError as exc:
        code = "not_found" if "not found" in str(exc) else "invalid_params"
        raise _err(exc, code=code) from None
    return svc.to_dict(row)


@register_method(
    "squad.assign_to_squad",
    kind="execute",
    description="把任务派给小队：唤起 leader agent 做路由决策（Multica 语义核心）。"
                "返回 leader 会话信息；任务须归属小队所在项目。leader 派给谁走 "
                "@mention 评论或 worktask.create 派子任务（squad.assign_member 为遗留兼容路径）。",
    params_schema={
        "type": "object",
        "properties": {
            "squad_id": {"type": "string"},
            "task_id": {"type": "string"},
            "requester_id": {"type": "string", "description": "发起人 user id（UUID）"},
        },
        "required": ["squad_id", "task_id", "requester_id"],
    },
    returns_schema={"type": "object"},
)
async def squad_assign_to_squad(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        result = await svc.assign_to_squad(
            squad_id=params["squad_id"],
            task_id=params["task_id"],
            requester_id=params["requester_id"],
            actor=await _mcp_actor(),
        )
    except SquadError as exc:
        code = "not_found" if "not found" in str(exc) else "squad_error"
        raise _err(exc, code=code) from None
    return result


# 接上 leader 落决策的 capability（存根已写好，从未被调用——这里调一次完成注册）。
svc.register_squad_method()
