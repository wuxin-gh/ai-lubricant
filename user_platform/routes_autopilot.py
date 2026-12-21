"""智能体自动化（Autopilot）C 侧路由。

前缀 ``/api/v1/users/autopilots``（登录态）。webhook 公开面单独挂在
``/api/v1/public/autopilots/webhook/{token}``（无登录态，token 即凭据）。

与 ``agent_service_v2`` 的 ``/workflows``（工作流自动化）完全独立——前端自动化页
两个 tab 各走各的接口。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User
from .service_autopilot import AutopilotError, autopilot_service

router = APIRouter(prefix="/api/v1/users/autopilots", tags=["user-platform-autopilots"])
#: 公开 webhook 面（不挂登录依赖；token 即凭据）。
public_router = APIRouter(prefix="/api/v1/public/autopilots", tags=["user-platform-autopilots-public"])


class AutopilotTriggerReq(BaseModel):
    kind: str = "schedule"                      # schedule|webhook|api
    enabled: bool = True
    cron_expression: str | None = None
    timezone: str = "UTC"
    label: str | None = None


class AutopilotCreateReq(BaseModel):
    title: str = Field(min_length=1)
    description: str | None = None
    project_id: str | None = None
    assignee_type: str = "agent"
    assignee_id: str
    priority: int = 2
    execution_mode: str = "create_issue"
    concurrency_policy: str = "skip"
    issue_title_template: str | None = None
    status: str = "active"
    triggers: list[AutopilotTriggerReq] = Field(default_factory=list)


class AutopilotUpdateReq(BaseModel):
    """PATCH 语义：只覆盖显式传入的字段（``model_fields_set``）。"""

    title: str | None = None
    description: str | None = None
    project_id: str | None = None
    assignee_type: str | None = None
    assignee_id: str | None = None
    priority: int | None = None
    execution_mode: str | None = None
    concurrency_policy: str | None = None
    issue_title_template: str | None = None


class AutopilotStatusReq(BaseModel):
    status: str


class AutopilotTriggerUpdateReq(BaseModel):
    enabled: bool | None = None
    cron_expression: str | None = None
    timezone: str | None = None
    label: str | None = None


def _bad(exc: AutopilotError) -> HTTPException:
    code = getattr(exc, "code", "autopilot_error")
    status = 404 if code == "not_found" else 409 if code == "disabled" else 400
    return HTTPException(status, str(exc))


@router.get("")
async def list_autopilots(
    user: User = Depends(get_current_user),
    project_id: str | None = Query(None),
    status: str | None = Query(None),
) -> dict:
    return await autopilot_service.list(user_id=str(user.id), project_id=project_id, status=status)


@router.post("")
async def create_autopilot(req: AutopilotCreateReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await autopilot_service.create(
            user_id=str(user.id),
            title=req.title,
            description=req.description,
            assignee_type=req.assignee_type,
            assignee_id=req.assignee_id,
            project_id=req.project_id,
            priority=req.priority,
            execution_mode=req.execution_mode,
            concurrency_policy=req.concurrency_policy,
            issue_title_template=req.issue_title_template,
            status=req.status,
            triggers=[t.model_dump() for t in req.triggers],
            created_by=str(user.id),
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.get("/{autopilot_id}")
async def get_autopilot(autopilot_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        return await autopilot_service.get(user_id=str(user.id), autopilot_id=autopilot_id)
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.patch("/{autopilot_id}")
async def update_autopilot(
    autopilot_id: str, req: AutopilotUpdateReq, user: User = Depends(get_current_user)
) -> dict:
    fields = {k: getattr(req, k) for k in req.model_fields_set}
    try:
        return await autopilot_service.update(
            user_id=str(user.id), autopilot_id=autopilot_id, fields=fields
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.delete("/{autopilot_id}")
async def delete_autopilot(autopilot_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        ok = await autopilot_service.delete(user_id=str(user.id), autopilot_id=autopilot_id)
    except AutopilotError as exc:
        raise _bad(exc) from exc
    return {"deleted": bool(ok)}


@router.post("/{autopilot_id}/status")
async def set_autopilot_status(
    autopilot_id: str, req: AutopilotStatusReq, user: User = Depends(get_current_user)
) -> dict:
    try:
        return await autopilot_service.set_status(
            user_id=str(user.id), autopilot_id=autopilot_id, status=req.status
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.post("/{autopilot_id}/run-now")
async def run_autopilot_now(autopilot_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        return await autopilot_service.run_now(user_id=str(user.id), autopilot_id=autopilot_id)
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.get("/{autopilot_id}/runs")
async def list_autopilot_runs(
    autopilot_id: str,
    user: User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    try:
        return await autopilot_service.list_runs(
            user_id=str(user.id), autopilot_id=autopilot_id, limit=limit, offset=offset
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.post("/{autopilot_id}/triggers")
async def add_autopilot_trigger(
    autopilot_id: str, req: AutopilotTriggerReq, user: User = Depends(get_current_user)
) -> dict:
    try:
        return await autopilot_service.add_trigger(
            user_id=str(user.id), autopilot_id=autopilot_id, raw=req.model_dump()
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.patch("/{autopilot_id}/triggers/{trigger_id}")
async def update_autopilot_trigger(
    autopilot_id: str,
    trigger_id: str,
    req: AutopilotTriggerUpdateReq,
    user: User = Depends(get_current_user),
) -> dict:
    raw = {k: getattr(req, k) for k in req.model_fields_set}
    try:
        return await autopilot_service.update_trigger(
            user_id=str(user.id), autopilot_id=autopilot_id, trigger_id=trigger_id, raw=raw
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc


@router.delete("/{autopilot_id}/triggers/{trigger_id}")
async def delete_autopilot_trigger(
    autopilot_id: str, trigger_id: str, user: User = Depends(get_current_user)
) -> dict:
    try:
        ok = await autopilot_service.delete_trigger(
            user_id=str(user.id), autopilot_id=autopilot_id, trigger_id=trigger_id
        )
    except AutopilotError as exc:
        raise _bad(exc) from exc
    return {"deleted": bool(ok)}


@public_router.post("/webhook/{token}")
async def autopilot_webhook(token: str, payload: dict[str, Any] | None = None) -> dict:
    """公开 webhook：``POST /api/v1/public/autopilots/webhook/{token}``，body 原样
    落进运行记录 ``trigger_payload``。返回运行记录（不含内部 id 之外的信息）。"""
    try:
        run = await autopilot_service.fire_webhook(token, payload=payload)
    except AutopilotError as exc:
        raise _bad(exc) from exc
    return {
        "ok": True,
        "run_id": run.get("id"),
        "status": run.get("status"),
    }
