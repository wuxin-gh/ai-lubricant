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

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .deps import get_current_user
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


class VMResource(BaseModel):
    core: int | None = 1
    memory: int | None = 1024
    life: int | None = None


class CreateTaskReq(BaseModel):
    content: str
    host_id: str | None = None
    image_id: str | None = None
    model_id: str | None = None
    git_identity_id: str | None = None
    repo: TaskRepoReq | None = None
    cli_name: str | None = None
    resource: VMResource | None = None
    extra: TaskExtraConfig | None = None
    system_prompt: str | None = None
    task_type: str | None = None
    sub_type: str | None = None


class UpdateTaskReq(BaseModel):
    title: str | None = None
    summary: str | None = None


@router.get("")
async def list_tasks(
    user: User = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=200),
) -> dict:
    result = await task_service.list_tasks(
        str(user.id), role=user.role, page=page, page_size=page_size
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
async def create_task(body: CreateTaskReq, user: User = Depends(get_current_user)) -> dict:
    try:
        return await task_service.create_task(str(user.id), body.model_dump(exclude_none=True))
    except ValueError as exc:
        if str(exc) == "content_required":
            raise HTTPException(status_code=400, detail="缺少任务内容") from exc
        raise HTTPException(status_code=400, detail="创建任务失败") from exc


# NOTE: ``PUT /stop`` MUST be declared before ``PUT /{task_id}``; otherwise the
# path param route captures "stop" as a task id.
@router.put("/stop")
async def stop_task(task_id: str = Query(...), user: User = Depends(get_current_user)) -> dict:
    ok = await task_service.stop_task(str(user.id), task_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@router.put("/{task_id}")
async def update_task(
    task_id: str, body: UpdateTaskReq, user: User = Depends(get_current_user)
) -> dict:
    ok = await task_service.update_task(
        str(user.id), task_id, body.model_dump(exclude_none=True), role=user.role
    )
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@router.delete("/{task_id}")
async def delete_task(task_id: str, user: User = Depends(get_current_user)) -> dict:
    ok = await task_service.delete_task(str(user.id), task_id, role=user.role)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"deleted": True}


@router.get("/{task_id}/stats")
async def task_stats(task_id: str, user: User = Depends(get_current_user)) -> dict:
    return await task_service.task_stats(str(user.id), task_id, role=user.role)
