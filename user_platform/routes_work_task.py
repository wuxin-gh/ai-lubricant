"""C-side work-task (Issue) routes.

前缀 ``/api/v1/users/work-tasks``。与现有 ``/api/v1/users/tasks``（会话域）
**是两套东西**：那边是 agent 会话（Run），这边是任务（Issue）。

挂载：``user_platform/__init__.py`` 的 include_router 段（与 task_router 同处）。
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from loguru import logger
from pydantic import BaseModel, Field

from .deps import get_current_user
from .models import User
from .models_work_task import (
    ASSIGNEE_TYPES,
    BUILTIN_STATUSES,
    STATUS_CATEGORY_LABELS,
    STATUS_LABELS,
    TASK_PRIORITIES,
    TASK_STATUS_CATEGORIES,
)
from .service_work_task import TaskError, work_task_service

router = APIRouter(prefix="/api/v1/users/work-tasks", tags=["user-platform-work-tasks"])


# --------------------------------------------------------------------------
# 请求体
# --------------------------------------------------------------------------


class WorkTaskCreateReq(BaseModel):
    title: str = Field(min_length=1)
    description: str | None = None
    project_id: str | None = None
    team_id: str | None = None
    priority: int = 2
    assignee_type: str | None = None
    assignee_id: str | None = None
    parent_task_id: str | None = None
    stage: int | None = None
    labels: list[str] | None = None
    custom_props: dict | None = None
    status: str = "todo"

    def validate_enums(self) -> None:
        if self.assignee_type and self.assignee_type not in ASSIGNEE_TYPES:
            raise HTTPException(400, f"assignee_type 必须是 {ASSIGNEE_TYPES}")
        if self.priority not in TASK_PRIORITIES:
            raise HTTPException(400, f"priority 必须是 {TASK_PRIORITIES}")
        if self.stage is not None and self.stage not in (1, 2, 3):
            raise HTTPException(400, "stage 必须是 1/2/3 或留空")
        if self.status not in BUILTIN_STATUSES:
            raise HTTPException(400, f"status 必须是内置状态之一：{BUILTIN_STATUSES}")


class WorkTaskTransitionReq(BaseModel):
    to_status: str
    reason: str | None = None


class WorkTaskSubtaskReq(BaseModel):
    title: str = Field(min_length=1)
    description: str | None = None
    assignee_type: str | None = None
    assignee_id: str | None = None
    stage: int | None = None
    priority: int = 2


class WorkTaskDuplicateReq(BaseModel):
    original_task_id: str


# --------------------------------------------------------------------------
# 会话派发 hook（best-effort；transition 主路径永不因派发失败而失败）
# --------------------------------------------------------------------------


async def _resolve_env_id(user_id: str, project_id: str | None) -> str | None:
    """为派发解析环境：优先 project 匹配，否则该用户最近的一个环境。

    agent↔环境绑定（D6）落地前这是 best-effort——找不到就返回 None，
    task_service 会建存储态草稿（无节点、不派发）。
    """
    try:
        from .models_environment import TaskEnvironment

        uid = uuid.UUID(user_id)
        qs = TaskEnvironment.filter(user_id=uid, enabled=True)
        if project_id:
            try:
                row = await qs.filter(project_id=uuid.UUID(project_id)).first()
                if row:
                    return str(row.id)
            except Exception:  # noqa: BLE001
                pass
        row = await qs.order_by("-updated_at").first()
        return str(row.id) if row else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("[work-task] env resolve failed: {}", exc)
        return None


async def _maybe_dispatch_session(
    *,
    user_id: str,
    task: dict,
    dispatch: dict | None,
) -> dict | None:
    """dispatch.action == start_session 时 best-effort 建会话（mc_tasks）。

    - 经由 ``task_service.create_task``（会话域唯一入口）；会话建好后回写
      ``work_task_service.attach_session``。
    - env 解析不到（D6 未落地）时建存储态草稿，不派发节点。
    - 任何异常只记日志，不影响 transition 主路径。
    """
    if not dispatch or dispatch.get("action") != "start_session":
        return None
    try:
        from . import task_service

        env_id = await _resolve_env_id(user_id, task.get("project_id"))
        content = "\n\n".join(
            part for part in (task.get("title"), task.get("description")) if part
        )
        session = await task_service.create_task(
            user_id,
            {
                "task_type": "develop",
                "content": content,
                "env_id": env_id,
            },
            defer_dispatch=True,
        )
        session_id = str(session.get("id") or "")
        if session_id:
            await work_task_service.attach_session(task_id=task["id"], session_id=session_id)
            logger.info(
                "[work-task] {} 派发会话 {} (env={})",
                task.get("code"), session_id, env_id or "<none>",
            )
            return {"session_id": session_id, "env_id": env_id}
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[work-task] {} 派发会话失败（transition 不受影响）: {}",
            task.get("code"), exc,
        )
    return None


# --------------------------------------------------------------------------
# 元数据（前端渲染状态选择器/看板列头用，不查库）
# --------------------------------------------------------------------------


@router.get("/meta")
async def get_meta(_: User = Depends(get_current_user)) -> dict:
    """返回状态机、类别、优先级、assignee 类型的取值域与中文标签。"""
    return {
        "status_categories": [
            {"key": c, "label": STATUS_CATEGORY_LABELS.get(c, c)} for c in TASK_STATUS_CATEGORIES
        ],
        "statuses": [
            {"key": s, "label": STATUS_LABELS.get(s, s)} for s in BUILTIN_STATUSES
        ],
        "assignee_types": list(ASSIGNEE_TYPES),
        "priorities": [{"value": p} for p in TASK_PRIORITIES],
    }


# --------------------------------------------------------------------------
# CRUD
# --------------------------------------------------------------------------


@router.get("")
async def list_work_tasks(
    user: User = Depends(get_current_user),
    project_id: str | None = Query(None),
    status: str | None = Query(None),
    status_category: str | None = Query(None),
    assignee_type: str | None = Query(None),
    assignee_id: str | None = Query(None),
    parent_task_id: str | None = Query(None),
    include_subtasks: bool = Query(True),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    return await work_task_service.list(
        user_id=str(user.id),
        project_id=project_id,
        status=status,
        status_category=status_category,
        assignee_type=assignee_type,
        assignee_id=assignee_id,
        parent_task_id=parent_task_id,
        include_subtasks=include_subtasks,
        limit=limit,
        offset=offset,
    )


@router.post("")
async def create_work_task(
    req: WorkTaskCreateReq,
    user: User = Depends(get_current_user),
) -> dict:
    req.validate_enums()
    try:
        task = await work_task_service.create(
            user_id=str(user.id),
            title=req.title,
            description=req.description,
            project_id=req.project_id,
            team_id=req.team_id,
            priority=req.priority,
            assignee_type=req.assignee_type,
            assignee_id=req.assignee_id,
            parent_task_id=req.parent_task_id,
            stage=req.stage,
            labels=req.labels,
            custom_props=req.custom_props,
            created_by=str(user.id),
            status=req.status,
        )
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 新建即 todo + assignee=agent → 立即派发（Multica 语义）
    dispatch = await _maybe_dispatch_session(
        user_id=str(user.id),
        task=task,
        dispatch=work_task_service.decide_dispatch(
            assignee_type=req.assignee_type,
            assignee_id=req.assignee_id,
            status=req.status,
        ).__dict__,
    )
    if dispatch:
        task["dispatch_result"] = dispatch
    return task


@router.get("/{task_id}")
async def get_work_task(task_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        return await work_task_service.get(user_id=str(user.id), task_id=task_id)
    except TaskError as exc:
        raise HTTPException(404, str(exc)) from exc


# --------------------------------------------------------------------------
# 状态流转
# --------------------------------------------------------------------------


@router.post("/{task_id}/transition")
async def transition_work_task(
    task_id: str,
    req: WorkTaskTransitionReq,
    user: User = Depends(get_current_user),
) -> dict:
    if req.to_status not in BUILTIN_STATUSES:
        raise HTTPException(400, f"to_status 必须是内置状态之一：{BUILTIN_STATUSES}")
    try:
        result = await work_task_service.transition(
            user_id=str(user.id),
            task_id=task_id,
            to_status=req.to_status,
            actor_id=str(user.id),
            reason=req.reason,
        )
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc
    # in_progress + assignee=agent → best-effort 建会话
    dispatch_result = await _maybe_dispatch_session(
        user_id=str(user.id),
        task=result,
        dispatch=result.get("dispatch"),
    )
    if dispatch_result:
        result["dispatch_result"] = dispatch_result
    return result


# --------------------------------------------------------------------------
# 子任务
# --------------------------------------------------------------------------


@router.post("/{task_id}/subtasks")
async def create_subtask(
    task_id: str,
    req: WorkTaskSubtaskReq,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return await work_task_service.dispatch_subtask(
            user_id=str(user.id),
            parent_task_id=task_id,
            title=req.title,
            description=req.description,
            assignee_type=req.assignee_type,
            assignee_id=req.assignee_id,
            stage=req.stage,
            priority=req.priority,
        )
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{task_id}/advance-stage")
async def advance_stage(task_id: str, user: User = Depends(get_current_user)) -> dict:
    """检查子任务分批推进（返回是否该唤醒父任务）。"""
    return await work_task_service.advance_stage(
        user_id=str(user.id), parent_task_id=task_id
    )


# --------------------------------------------------------------------------
# 重复标记
# --------------------------------------------------------------------------


@router.post("/{task_id}/mark-duplicate")
async def mark_duplicate(
    task_id: str,
    req: WorkTaskDuplicateReq,
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return await work_task_service.mark_duplicate(
            user_id=str(user.id),
            task_id=task_id,
            original_task_id=req.original_task_id,
        )
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{task_id}/duplicates")
async def list_duplicates(task_id: str, user: User = Depends(get_current_user)) -> dict:
    items = await work_task_service.list_duplicates(
        user_id=str(user.id), original_task_id=task_id
    )
    return {"items": items}
