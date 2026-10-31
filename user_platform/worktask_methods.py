"""任务管理域（编程任务 mc_work_task）能力面方法 —— ``worktask.*``。

与测试域的 ``task.*``（mc_test_task，测试任务）是**不同实体**，命名分开避免撞车。
注册机制同 ``kb/methods.py``（``@register_method`` → HTTP + MCP 双通道）。

归属：service 以 ``user_id`` 为过滤轴（任务按 owner 隔离），故每个方法都要求
``user_id``。MCP 调用方没有 session，由调用方显式传；插件层可从 token 映射注入
（见 ``platform_service_plugin._with_caller``）。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .models_work_task import ASSIGNEE_TYPES, BUILTIN_STATUSES, STAGES, TASK_PRIORITIES
from .service_work_task import (
    InvalidTransition,
    TaskError,
    VersionConflict,
    work_task_service as wsvc,
)

_USER_ID_PROP = {"type": "string", "description": "任务归属用户 id（UUID）；按 owner 隔离"}


def _err(exc: Exception) -> MethodError:
    if isinstance(exc, VersionConflict):
        return MethodError(str(exc), code="version_conflict")
    if isinstance(exc, InvalidTransition):
        return MethodError(str(exc), code="invalid_transition")
    msg = str(exc)
    if "不存在" in msg or "不属于" in msg:
        return MethodError(msg, code="not_found")
    return MethodError(msg, code="invalid_params")


@register_method(
    "worktask.create",
    kind="write",
    description="创建编程任务（默认 status=todo；要「先别动」显式传 backlog）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "title": {"type": "string", "description": "任务标题（必填）"},
            "description": {"type": "string"},
            "project_id": {"type": "string"},
            "team_id": {"type": "string"},
            "priority": {"type": "integer", "enum": list(TASK_PRIORITIES), "description": "优先级 1-3（默认 2）"},
            "assignee_type": {"type": "string", "enum": list(ASSIGNEE_TYPES)},
            "assignee_id": {"type": "string"},
            "parent_task_id": {"type": "string", "description": "父任务 id（拆子任务时）"},
            "stage": {"type": "integer", "enum": list(STAGES)},
            "labels": {"type": "array", "items": {"type": "string"}},
            "custom_props": {"type": "object"},
            "created_by": {"type": "string", "description": "创建人（默认= user_id）"},
            "status": {"type": "string", "enum": list(BUILTIN_STATUSES), "description": "默认 todo"},
        },
        "required": ["user_id", "title"],
    },
    returns_schema={"type": "object"},
)
async def worktask_create(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await wsvc.create(
            user_id=str(params["user_id"]),
            title=str(params["title"]),
            description=params.get("description"),
            project_id=params.get("project_id"),
            team_id=params.get("team_id"),
            priority=int(params.get("priority", 2)),
            assignee_type=params.get("assignee_type"),
            assignee_id=params.get("assignee_id"),
            parent_task_id=params.get("parent_task_id"),
            stage=int(params["stage"]) if params.get("stage") is not None else None,
            labels=params.get("labels"),
            custom_props=params.get("custom_props"),
            created_by=params.get("created_by"),
            status=str(params.get("status") or "todo"),
        )
    except (TaskError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "worktask.list",
    kind="read",
    description="列出用户的任务（分页；默认只返顶层任务，include_subtasks 时含子任务）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "project_id": {"type": "string"},
            "team_id": {"type": "string"},
            "status": {"type": "string", "enum": list(BUILTIN_STATUSES)},
            "status_category": {"type": "string"},
            "assignee_type": {"type": "string", "enum": list(ASSIGNEE_TYPES)},
            "assignee_id": {"type": "string"},
            "parent_task_id": {"type": "string"},
            "created_by": {"type": "string"},
            "version_id": {"type": "string"},
            "priority": {"type": "integer", "enum": list(TASK_PRIORITIES)},
            "assigned": {"type": "boolean", "description": "true=只看已指派 / false=只看未指派"},
            "include_subtasks": {"type": "boolean", "description": "默认 true"},
            "limit": {"type": "integer", "description": "默认 50"},
            "offset": {"type": "integer", "description": "默认 0"},
        },
        "required": ["user_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def worktask_list(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await wsvc.list(
            user_id=str(params["user_id"]),
            project_id=params.get("project_id"),
            team_id=params.get("team_id"),
            status=params.get("status"),
            status_category=params.get("status_category"),
            assignee_type=params.get("assignee_type"),
            assignee_id=params.get("assignee_id"),
            parent_task_id=params.get("parent_task_id"),
            created_by=params.get("created_by"),
            version_id=params.get("version_id"),
            priority=int(params["priority"]) if params.get("priority") is not None else None,
            assigned=params.get("assigned"),
            include_subtasks=bool(params.get("include_subtasks", True)),
            limit=int(params.get("limit", 50)),
            offset=int(params.get("offset", 0)),
        )
    except (TaskError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "worktask.get",
    kind="read",
    description="取单个任务详情（含子任务、可流转状态列表）。",
    params_schema={
        "type": "object",
        "properties": {"user_id": _USER_ID_PROP, "task_id": {"type": "string"}},
        "required": ["user_id", "task_id"],
    },
    returns_schema={"type": "object"},
)
async def worktask_get(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await wsvc.get(user_id=str(params["user_id"]), task_id=str(params["task_id"]))
    except (TaskError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "worktask.update",
    kind="write",
    description="更新任务可编辑字段（title/description/priority/assignee/stage/labels/project_id/version_id 等）；未传的不动。状态走 worktask.transition。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "task_id": {"type": "string"},
            "fields": {"type": "object", "description": "要更新的字段 dict（未列出的不动）"},
        },
        "required": ["user_id", "task_id", "fields"],
    },
    returns_schema={"type": "object"},
)
async def worktask_update(params: Mapping[str, Any]) -> dict[str, Any]:
    fields = params.get("fields")
    if not isinstance(fields, dict):
        raise MethodError("fields 必须是对象", code="invalid_params")
    try:
        return await wsvc.update(user_id=str(params["user_id"]), task_id=str(params["task_id"]), fields=fields)
    except (TaskError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "worktask.transition",
    kind="write",
    description="改变任务状态（状态机校验 + 流转记录 + 派发决定）。返回 {task, dispatch}。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "task_id": {"type": "string"},
            "to_status": {"type": "string", "enum": list(BUILTIN_STATUSES)},
            "actor_id": {"type": "string", "description": "审核/确认人 user id（进 in_review/done 时记）"},
            "reason": {"type": "string", "description": "流转理由（写入 custom_props.reviews）"},
        },
        "required": ["user_id", "task_id", "to_status"],
    },
    returns_schema={"type": "object"},
)
async def worktask_transition(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await wsvc.transition(
            user_id=str(params["user_id"]),
            task_id=str(params["task_id"]),
            to_status=str(params["to_status"]),
            actor_id=params.get("actor_id"),
            reason=params.get("reason"),
        )
    except (TaskError, ValueError, TypeError) as exc:
        raise _err(exc) from None


@register_method(
    "worktask.allowed_transitions",
    kind="read",
    description="返回某状态可合法进入的内置状态列表（前端状态选择器用）。",
    params_schema={
        "type": "object",
        "properties": {"current_status": {"type": "string", "enum": list(BUILTIN_STATUSES)}},
        "required": ["current_status"],
    },
    returns_schema={"type": "object", "properties": {"allowed": {"type": "array"}}},
)
async def worktask_allowed_transitions(params: Mapping[str, Any]) -> dict[str, Any]:
    return {"allowed": wsvc.allowed_transitions(str(params["current_status"]))}


@register_method(
    "worktask.dispatch",
    kind="execute",
    description="对已存在任务触发派发（按 assignee 建/复用会话执行）。",
    params_schema={
        "type": "object",
        "properties": {"user_id": _USER_ID_PROP, "task_id": {"type": "string"}},
        "required": ["user_id", "task_id"],
    },
    returns_schema={"type": "object"},
)
async def worktask_dispatch(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await wsvc.dispatch_existing(user_id=str(params["user_id"]), task_id=str(params["task_id"]))
    except (TaskError, ValueError, TypeError) as exc:
        raise _err(exc) from None