"""智能体自动化（Autopilot）能力面方法 —— ``autopilot.*``。

与 ``automation.*``（工作流自动化）是两套方法面。注册机制同 ``kb/methods.py``。

身份：与 worktask.* 同口径，每个方法要求 ``user_id``（插件层从 token 注入）。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

from .service_autopilot import AutopilotError, autopilot_service as svc

_USER_ID_PROP = {"type": "string", "description": "自动化归属用户 id（UUID）；按 owner 隔离"}


def _err(exc: AutopilotError) -> MethodError:
    return MethodError(str(exc), code=getattr(exc, "code", "autopilot_error"))


@register_method(
    "autopilot.list",
    kind="read",
    description="列出我的智能体自动化（可选按 project_id / status 过滤）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "project_id": {"type": "string"},
            "status": {"type": "string", "enum": ["active", "paused", "archived"]},
        },
        "required": ["user_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def autopilot_list(params: Mapping[str, Any]) -> dict[str, Any]:
    return await svc.list(
        user_id=str(params["user_id"]),
        project_id=params.get("project_id"),
        status=params.get("status"),
    )


@register_method(
    "autopilot.get",
    kind="read",
    description="取一个自动化详情（含触发器 + 最近 20 次运行）。",
    params_schema={
        "type": "object",
        "properties": {"user_id": _USER_ID_PROP, "autopilot_id": {"type": "string"}},
        "required": ["user_id", "autopilot_id"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_get(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await svc.get(user_id=str(params["user_id"]), autopilot_id=str(params["autopilot_id"]))
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.create",
    kind="write",
    description=(
        "新建智能体自动化：说明书（description）+ 指派智能体 + 触发器（schedule cron / "
        "webhook）。触发时按 execution_mode 建任务指派给智能体（create_issue）或直接起"
        "会话（run_only）。"
    ),
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "title": {"type": "string"},
            "description": {"type": "string", "description": "说明书（触发时交给智能体的话）"},
            "project_id": {"type": "string"},
            "assignee_type": {"type": "string", "enum": ["agent", "squad"]},
            "assignee_id": {"type": "string"},
            "priority": {"type": "integer", "enum": [1, 2, 3]},
            "execution_mode": {"type": "string", "enum": ["create_issue", "run_only"]},
            "concurrency_policy": {"type": "string", "enum": ["skip", "queue", "replace"]},
            "issue_title_template": {"type": "string", "description": "支持 {{date}}/{{datetime}}/{{title}}"},
            "triggers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["schedule", "webhook", "api"]},
                        "enabled": {"type": "boolean"},
                        "cron_expression": {"type": "string"},
                        "timezone": {"type": "string"},
                        "label": {"type": "string"},
                    },
                },
            },
        },
        "required": ["user_id", "title", "assignee_id"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_create(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await svc.create(
            user_id=str(params["user_id"]),
            title=str(params["title"]),
            description=params.get("description"),
            assignee_type=str(params.get("assignee_type") or "agent"),
            assignee_id=str(params["assignee_id"]),
            project_id=params.get("project_id"),
            priority=int(params.get("priority", 2)),
            execution_mode=str(params.get("execution_mode") or "create_issue"),
            concurrency_policy=str(params.get("concurrency_policy") or "skip"),
            issue_title_template=params.get("issue_title_template"),
            triggers=list(params.get("triggers") or []),
            created_by=str(params["user_id"]),
        )
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.update",
    kind="write",
    description="更新自动化字段（只改传入的）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "autopilot_id": {"type": "string"},
            "fields": {"type": "object"},
        },
        "required": ["user_id", "autopilot_id", "fields"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_update(params: Mapping[str, Any]) -> dict[str, Any]:
    fields = params.get("fields")
    if not isinstance(fields, dict):
        raise MethodError("fields 必须是对象", code="invalid_params")
    try:
        return await svc.update(
            user_id=str(params["user_id"]), autopilot_id=str(params["autopilot_id"]), fields=fields
        )
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.delete",
    kind="write",
    description="删除自动化（连带触发器与运行记录）。",
    params_schema={
        "type": "object",
        "properties": {"user_id": _USER_ID_PROP, "autopilot_id": {"type": "string"}},
        "required": ["user_id", "autopilot_id"],
    },
    returns_schema={"type": "object", "properties": {"deleted": {"type": "boolean"}}},
)
async def autopilot_delete(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        ok = await svc.delete(user_id=str(params["user_id"]), autopilot_id=str(params["autopilot_id"]))
    except AutopilotError as exc:
        raise _err(exc) from None
    return {"deleted": bool(ok)}


@register_method(
    "autopilot.set_status",
    kind="write",
    description="启停自动化（active/paused/archived）。恢复 active 时重算定时。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "autopilot_id": {"type": "string"},
            "status": {"type": "string", "enum": ["active", "paused", "archived"]},
        },
        "required": ["user_id", "autopilot_id", "status"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_set_status(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await svc.set_status(
            user_id=str(params["user_id"]),
            autopilot_id=str(params["autopilot_id"]),
            status=str(params["status"]),
        )
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.run_now",
    kind="execute",
    description="立即触发一次（manual 来源，不受并发策略限制）。返回运行记录。",
    params_schema={
        "type": "object",
        "properties": {"user_id": _USER_ID_PROP, "autopilot_id": {"type": "string"}},
        "required": ["user_id", "autopilot_id"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_run_now(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await svc.run_now(user_id=str(params["user_id"]), autopilot_id=str(params["autopilot_id"]))
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.runs",
    kind="read",
    description="列自动化的运行历史（倒序）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "autopilot_id": {"type": "string"},
            "limit": {"type": "integer"},
            "offset": {"type": "integer"},
        },
        "required": ["user_id", "autopilot_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def autopilot_runs(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return await svc.list_runs(
            user_id=str(params["user_id"]),
            autopilot_id=str(params["autopilot_id"]),
            limit=int(params.get("limit", 50)),
            offset=int(params.get("offset", 0)),
        )
    except AutopilotError as exc:
        raise _err(exc) from None

@register_method(
    "autopilot.add_trigger",
    kind="write",
    description="给自动化新增一个触发器（schedule cron / webhook）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "autopilot_id": {"type": "string"},
            "trigger": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["schedule", "webhook", "api"]},
                    "enabled": {"type": "boolean"},
                    "cron_expression": {"type": "string"},
                    "timezone": {"type": "string"},
                    "label": {"type": "string"},
                },
            },
        },
        "required": ["user_id", "autopilot_id", "trigger"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_add_trigger(params: Mapping[str, Any]) -> dict[str, Any]:
    raw = params.get("trigger")
    if not isinstance(raw, dict):
        raise MethodError("trigger 必须是对象", code="invalid_params")
    try:
        return await svc.add_trigger(
            user_id=str(params["user_id"]), autopilot_id=str(params["autopilot_id"]), raw=raw
        )
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.update_trigger",
    kind="write",
    description="改触发器（enabled / cron_expression / timezone / label）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "autopilot_id": {"type": "string"},
            "trigger_id": {"type": "string"},
            "fields": {"type": "object"},
        },
        "required": ["user_id", "autopilot_id", "trigger_id", "fields"],
    },
    returns_schema={"type": "object"},
)
async def autopilot_update_trigger(params: Mapping[str, Any]) -> dict[str, Any]:
    fields = params.get("fields")
    if not isinstance(fields, dict):
        raise MethodError("fields 必须是对象", code="invalid_params")
    try:
        return await svc.update_trigger(
            user_id=str(params["user_id"]),
            autopilot_id=str(params["autopilot_id"]),
            trigger_id=str(params["trigger_id"]),
            raw=fields,
        )
    except AutopilotError as exc:
        raise _err(exc) from None


@register_method(
    "autopilot.delete_trigger",
    kind="write",
    description="删除一个触发器。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "autopilot_id": {"type": "string"},
            "trigger_id": {"type": "string"},
        },
        "required": ["user_id", "autopilot_id", "trigger_id"],
    },
    returns_schema={"type": "object", "properties": {"deleted": {"type": "boolean"}}},
)
async def autopilot_delete_trigger(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        ok = await svc.delete_trigger(
            user_id=str(params["user_id"]),
            autopilot_id=str(params["autopilot_id"]),
            trigger_id=str(params["trigger_id"]),
        )
    except AutopilotError as exc:
        raise _err(exc) from None
    return {"deleted": bool(ok)}
