"""C-side work-task (Issue) routes.

前缀 ``/api/v1/users/work-tasks``。与现有 ``/api/v1/users/tasks``（会话域）
**是两套东西**：那边是 agent 会话（Run），这边是任务（Issue）。

挂载：``user_platform/__init__.py`` 的 include_router 段（与 task_router 同处）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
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
from .service_work_task import InvalidTransition, TaskError, VersionConflict, work_task_service
from .service_work_task_progress import build_progress
from .service_work_task_wakeup import WakeupError, WAKEUP_KINDS
from . import service_work_task_wakeup as wakeup_service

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
    acceptance_criteria: list[str] | None = None
    due_date: str | None = None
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


class WorkTaskUpdateReq(BaseModel):
    """任务设置更新（PATCH 语义：只覆盖传入的字段）。

    状态不在这里改——状态机流转走 ``/transition``。None 表示不改该字段；
    清空指派请传 assignee_type=""，清空项目/版本请传对应字段为 ""。
    """

    title: str | None = None
    description: str | None = None
    priority: int | None = None
    assignee_type: str | None = None
    assignee_id: str | None = None
    stage: int | None = None
    labels: list[str] | None = None
    project_id: str | None = None
    version_id: str | None = None
    acceptance_criteria: list[str] | None = None
    due_date: str | None = None


class WorkTaskWakeupCreateReq(BaseModel):
    """建用户自定义唤醒规则（本期 kind 白名单在 service 层校验，spec 校验白名单字段）。"""

    kind: str
    spec: dict | None = None
    instruction: str | None = None
    enabled: bool = True


class WorkTaskWakeupUpdateReq(BaseModel):
    """改唤醒规则（**人专用**：instruction / enabled；不注册 MCP 方法）。"""

    instruction: str | None = None
    enabled: bool | None = None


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
    created_by: str | None = Query(None),
    version_id: str | None = Query(None),
    priority: int | None = Query(None, ge=1, le=3),
    assigned: bool | None = Query(None),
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
        created_by=created_by,
        version_id=version_id,
        priority=priority,
        assigned=assigned,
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
            acceptance_criteria=req.acceptance_criteria,
            due_date=req.due_date,
            created_by=str(user.id),
            status=req.status,
        )
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 新建即 todo + assignee=agent → 立即派发（Multica 语义）。派发不再由本层手写
    # 建会话（失败原因码被吞），统一走系统工作流 run：service.create 已 best-effort
    # 起 `system:work-task-lifecycle` run，由 dispatch_task 节点分派/停车。
    return task


@router.get("/{task_id}")
async def get_work_task(task_id: str, user: User = Depends(get_current_user)) -> dict:
    try:
        return await work_task_service.get(user_id=str(user.id), task_id=task_id)
    except TaskError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/{task_id}/flow")
async def get_work_task_flow(task_id: str, user: User = Depends(get_current_user)) -> dict:
    """一条任务的完整流转图（parent + last_task_id 连通分量）。

    从前中段任意节点打开都返回前后全部节点；节点带 parent/last，前端据此画边。
    """
    try:
        return await work_task_service.flow(user_id=str(user.id), task_id=task_id)
    except TaskError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/{task_id}/progress")
async def get_work_task_progress(task_id: str, user: User = Depends(get_current_user)) -> dict:
    """任务树进度聚合（只读）：谁在跑 / 谁卡了 / 卡在哪。

    返回 ``{task, tree, recent_activity, blockers, stats}``——详见
    ``service_work_task_progress.build_progress``。可见性口径同 ``GET /{task_id}``。
    """
    try:
        return await build_progress(user_id=str(user.id), task_id=task_id)
    except TaskError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.patch("/{task_id}")
async def update_work_task(
    task_id: str,
    req: WorkTaskUpdateReq,
    user: User = Depends(get_current_user),
) -> dict:
    """更新任务设置（PATCH 语义：只覆盖传入的字段；状态流转走 /transition）。"""
    # model_dump 会把「没传」和「传了 None」都变成 None：用 model_fields_set 区分——
    # 只有显式传入的字段才进更新集合（这样 assignee_type="" 才能表达清空指派）。
    fields = {k: getattr(req, k) for k in req.model_fields_set}
    try:
        return await work_task_service.update(
            user_id=str(user.id), task_id=task_id, fields=fields
        )
    except VersionConflict as exc:
        # 乐观锁冲突（并发修改）：409 Conflict，前端提示刷新重试。
        raise HTTPException(409, str(exc)) from exc
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc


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
    except VersionConflict as exc:
        # 乐观锁冲突（并发修改）：409 Conflict，前端提示刷新重试；非法状态边仍走 400。
        raise HTTPException(409, str(exc)) from exc
    except InvalidTransition as exc:
        raise HTTPException(400, str(exc)) from exc
    except TaskError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 状态流转的派发/唤醒/收口统一由系统工作流负责（service.transition 已 best-effort
    # 调 wake_runs_for_task / retire）。本层不再手写建会话。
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
# 唤醒规则（multica Issue wakeups 最小版）
#
# 规则的执行器在 service_work_task_wakeup.evaluate_and_fire，由 transition 的
# 子任务终态分支调用；本组端点只管规则的增改查。**不注册 MCP 方法**——
# instruction/enabled 只有人能改（agent 走 worktask 工具面摸不到这组路由）。
# --------------------------------------------------------------------------


@router.get("/{task_id}/wakeups")
async def list_wakeups(task_id: str, user: User = Depends(get_current_user)) -> dict:
    """列出任务的唤醒规则（含 builtin 与 user；任务不存在/不属于当前用户 → 404）。"""
    try:
        items = await wakeup_service.list_rules(user_id=str(user.id), task_id=task_id)
    except WakeupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"items": items, "kinds": list(WAKEUP_KINDS)}


@router.post("/{task_id}/wakeups")
async def create_wakeup(
    task_id: str,
    req: WorkTaskWakeupCreateReq,
    user: User = Depends(get_current_user),
) -> dict:
    """建用户自定义唤醒规则（source=user；builtin 规则由系统播种，不可手建）。"""
    try:
        return await wakeup_service.create_rule(
            user_id=str(user.id),
            task_id=task_id,
            kind=req.kind,
            spec=req.spec,
            instruction=req.instruction,
            enabled=req.enabled,
        )
    except WakeupError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.patch("/{task_id}/wakeups/{wakeup_id}")
async def update_wakeup(
    task_id: str,
    wakeup_id: str,
    req: WorkTaskWakeupUpdateReq,
    user: User = Depends(get_current_user),
) -> dict:
    """改唤醒规则（PATCH 语义：只覆盖传入的字段；builtin 规则同样只可改这两项）。"""
    fields = {k: getattr(req, k) for k in req.model_fields_set}
    try:
        return await wakeup_service.update_rule(
            user_id=str(user.id),
            task_id=task_id,
            wakeup_id=wakeup_id,
            instruction=fields.get("instruction"),
            enabled=fields.get("enabled"),
        )
    except WakeupError as exc:
        raise HTTPException(404, str(exc)) from exc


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


# --------------------------------------------------------------------------
# 删除
# --------------------------------------------------------------------------


@router.delete("/{task_id}")
async def delete_work_task(
    task_id: str, user: User = Depends(get_current_user)
) -> dict:
    """删除任务（硬删除，不可恢复；连同子任务一并删除）。

    任务不存在 / 不属于当前用户 → 404。删除只动任务（Issue）行，名下会话
    （mc_tasks）作为会话域的事实保留。
    """
    try:
        return await work_task_service.delete(user_id=str(user.id), task_id=task_id)
    except TaskError as exc:
        raise HTTPException(404, str(exc)) from exc
