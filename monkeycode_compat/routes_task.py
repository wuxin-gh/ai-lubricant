"""C-side task domain routes (``/api/v1/users/tasks``).

Mirrors the MonkeyCode task handler contract so the ported frontend behaves
identically. Storage + orchestration weaving lives in ``task_service``; the
VM/agent runtime is external (agent-compose) and disabled by default, so task
creation degrades to storage-only cleanly.

Scope of this first slice: task CRUD (list / info / create / update / stop /
delete / stats). The realtime ``stream``/``control`` (WebSocket) and
speech-to-text surfaces depend on the agent-compose runtime + external ASR and
are layered on later without blocking this core.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .deps import audit_user_action, get_current_user
from .models import User
from .task_service import task_service

router = APIRouter(prefix="/api/v1/users/tasks", tags=["monkeycode-tasks"])


class TaskRepoReq(BaseModel):
    repo_url: str | None = None
    branch: str | None = None


class TaskExtraConfig(BaseModel):
    project_id: str | None = None
    issue_id: str | None = None
    skill_ids: list[str] | None = None
    plugin_ids: list[str] | None = None
    editor_id: str | None = None


class VMResource(BaseModel):
    core: int | None = 1
    memory: int | None = 1024
    life: int | None = None


class CreateTaskReq(BaseModel):
    content: str
    # The runtime is now a chosen agent-compose node (not a server-defined
    # image/host). ``node_id`` must be one the user's groups were granted; it is
    # occupied exclusively for the task's lifetime.
    node_id: str | None = None
    model_id: str | None = None
    git_identity_id: str | None = None
    repo: TaskRepoReq | None = None
    cli_name: str | None = None
    resource: VMResource | None = None
    extra: TaskExtraConfig | None = None
    system_prompt: str | None = None
    task_type: str | None = None
    sub_type: str | None = None
    # Provider/editor-defined mode id; empty means the editor's default.
    mode: str | None = None
    mode_label: str | None = None
    mode_capability_snapshot: dict | None = None
    task_role: str | None = None


class UpdateTaskReq(BaseModel):
    title: str | None = None
    summary: str | None = None


@router.get("")
async def list_tasks(
    user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=200),
    # The frontend project tab sends ``size``; keep it as an alias for
    # ``page_size`` so both spellings work (``size`` wins when provided).
    size: int | None = Query(None, ge=1, le=200),
    project_id: str | None = Query(None),
) -> dict:
    if project_id is not None:
        project_id = project_id.strip()
        if not project_id:
            project_id = None
        else:
            try:
                uuid.UUID(project_id)
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="project_id 格式不正确")
    result = await task_service.list_tasks(
        str(user.id),
        role=user.role,
        page=page,
        page_size=size or page_size,
        project_id=project_id,
    )
    return {
        "total": result.total,
        "page": result.page,
        "page_size": result.page_size,
        "rows": result.rows,
    }


@router.get("/{task_id}")
async def get_task(task_id: str, user: User = Depends(get_current_user)) -> dict:
    task = await task_service.get_task(str(user.id), task_id, role=user.role)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.post("")
async def create_task(
    body: CreateTaskReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    try:
        result = await task_service.create_task(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        reason = str(exc)
        detail = {
            "content_required": "缺少任务内容",
            "node_required": "请选择一个执行节点",
            "node_forbidden": "无权使用该节点（不在你所属分组的授权范围内）",
            "node_occupied": "该节点已被占用，请选择其它空闲节点",
        }.get(reason, "创建任务失败")
        status_code = 409 if reason == "node_occupied" else 403 if reason == "node_forbidden" else 400
        raise HTTPException(status_code=status_code, detail=detail) from exc
    await audit_user_action(
        request, user, "task.create",
        request_body=body.model_dump(exclude_none=True), response=result,
    )
    return result


# NOTE: ``PUT /stop`` MUST be declared before ``PUT /{task_id}``; otherwise the
# path param route captures "stop" as a task id.
@router.put("/stop")
async def stop_task(
    request: Request, task_id: str = Query(...), user: User = Depends(get_current_user)
) -> dict:
    ok = await task_service.stop_task(str(user.id), task_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    await audit_user_action(
        request, user, "task.stop", request_body={"task_id": task_id}, response={"ok": True},
    )
    return {"ok": True}


@router.put("/{task_id}")
async def update_task(
    task_id: str, body: UpdateTaskReq, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await task_service.update_task(
        str(user.id), task_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    await audit_user_action(
        request, user, "task.update",
        request_body={"task_id": task_id, **body.model_dump(exclude_none=True)},
        response={"ok": True},
    )
    return {"ok": True}


@router.delete("/{task_id}")
async def delete_task(
    task_id: str, request: Request, user: User = Depends(get_current_user)
) -> dict:
    ok = await task_service.delete_task(str(user.id), task_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    await audit_user_action(
        request, user, "task.delete", request_body={"task_id": task_id}, response={"deleted": True},
    )
    return {"deleted": True}


@router.get("/{task_id}/stats")
async def task_stats(task_id: str, user: User = Depends(get_current_user)) -> dict:
    return await task_service.task_stats(str(user.id), task_id, role=user.role)
