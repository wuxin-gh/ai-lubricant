"""Service layer for the work-task (Issue) domain.

落库实现（Tortoise）。状态机/派发判定用纯函数（``can_transition`` /
``decide_dispatch`` / ``evaluate_stage_advance``，见模块底部）；本层只做
DB 读写 + 状态推进 + 子任务 stage 检测，**不建会话**——派发决定
:class:`DispatchDecision` 由调用方（route / worker）据此建会话（见
``routes_work_task._maybe_dispatch_session``）。

依赖纪律
--------
* 不 import ``agent`` / ``taskflow`` / ``tasks`` / ``task_service``（并发热区）。
  会话派发由 route 层做（它住在 user_platform 内，可 import 兄弟模块）。
* 不 import ``models_task``（会话域）。会话只以 ``session_ids`` 的 UUID 字符串
  形式出现。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from tortoise.exceptions import IntegrityError

from .models_work_task import (
    ASSIGNEE_TYPES,
    BUILTIN_STATUSES,
    CANCEL_EDGES,
    STATUS_TO_CATEGORY,
    STAGES,
    TASK_PRIORITIES,
    TASK_TRANSITIONS,
    TERMINAL_STATUSES,
    WorkTask,
    can_transition,
    category_of,
    is_terminal,
)
from .models_work_task import STATUS_LABELS  # noqa: F401  (re-export for routes)

__all__ = [
    "TaskError",
    "InvalidTransition",
    "DispatchDecision",
    "WorkTaskService",
    "work_task_service",
    "evaluate_stage_advance",
    "decide_dispatch",
]


class TaskError(Exception):
    """任务域基础异常。"""


class InvalidTransition(TaskError):
    """非法的状态流转。"""


@dataclass(frozen=True)
class DispatchDecision:
    """派发决定：由 service 产出，调用方（route / worker）据此建会话。

    ``action`` 取值：

    * ``noop``           —— 不需要派发（assignee 是 member，或状态是 backlog）。
    * ``start_session``  —— 应为 ``assignee`` 建一个会话（Run）。
    * ``route_to_squad`` —— assignee 是 squad，交由 leader 决定（squad 落地前
      调用方自行处理或降级为 noop）。
    """

    action: str
    assignee_type: str | None = None
    assignee_id: str | None = None
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


# ──────────────────────────────────────────────────────────────────────────
# 序列化 / 发号
# ──────────────────────────────────────────────────────────────────────────


def _to_dict(task: WorkTask) -> dict[str, Any]:
    """WorkTask → 前端契约 dict。时间字段 ISO 字符串。"""
    return {
        "id": str(task.id),
        "code": task.code,
        "user_id": str(task.user_id),
        "team_id": str(task.team_id) if task.team_id else None,
        "project_id": str(task.project_id) if task.project_id else None,
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "status_category": task.status_category,
        "priority": task.priority,
        "assignee_type": task.assignee_type,
        "assignee_id": task.assignee_id,
        "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
        "stage": task.stage,
        "labels": list(task.labels or []),
        "custom_props": dict(task.custom_props or {}),
        "session_ids": [str(s) for s in (task.session_ids or [])],
        "duplicate_of_id": str(task.duplicate_of_id) if task.duplicate_of_id else None,
        "created_by": str(task.created_by),
        "confirmed_by": str(task.confirmed_by) if task.confirmed_by else None,
        "confirmed_at": task.confirmed_at.isoformat() if task.confirmed_at else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "version": task.version,
    }


def _allowed_transitions(current_status: str) -> list[str]:
    """从 current_status 可合法进入的内置状态列表（供前端状态选择器）。"""
    if current_status in TERMINAL_STATUSES:
        return []
    out: list[str] = []
    for candidate in BUILTIN_STATUSES:
        if candidate == current_status:
            continue
        if can_transition(current_status, candidate):
            out.append(candidate)
    return out


async def _gen_code(user_id: uuid.UUID) -> str:
    """按 user 发号 WT-xxxx（MAX+1，并发下靠唯一索引重试）。

    用 count+1 简单实现：极端并发下可能撞号，靠 (user_id, code) 唯一索引兜底
    重试。WT- 前缀与会话域 TASK-/RUN- 区分。
    """
    base = await WorkTask.filter(user_id=user_id).count()
    for _ in range(8):
        code = f"WT-{base + 1:04d}"
        # 占位检查：若已存在（撞号），base+1 重试
        exists = await WorkTask.filter(user_id=user_id, code=code).exists()
        if not exists:
            return code
        base += 1
    # 兜底：用 hex 后缀，避免死循环
    return f"WT-{uuid.uuid4().hex[:6].upper()}"


class WorkTaskService:
    """任务域服务。落库 + 状态推进 + stage 检测。不建会话。"""

    # ── CRUD ──────────────────────────────────────────────────────────

    async def create(
        self,
        *,
        user_id: str,
        title: str,
        description: str | None = None,
        project_id: str | None = None,
        team_id: str | None = None,
        priority: int = 2,
        assignee_type: str | None = None,
        assignee_id: str | None = None,
        parent_task_id: str | None = None,
        stage: int | None = None,
        labels: Iterable[str] | None = None,
        custom_props: dict[str, Any] | None = None,
        created_by: str | None = None,
        status: str = "todo",
    ) -> dict[str, Any]:
        """创建一个任务。默认 status='todo'（要「先别动」显式传 status='backlog'）。"""
        if not title or not title.strip():
            raise TaskError("标题不能为空")
        if priority not in TASK_PRIORITIES:
            raise TaskError(f"priority 必须是 {TASK_PRIORITIES}")
        if assignee_type and assignee_type not in ASSIGNEE_TYPES:
            raise TaskError(f"assignee_type 必须是 {ASSIGNEE_TYPES}")
        if stage is not None and stage not in STAGES:
            raise TaskError(f"stage 必须是 {STAGES} 或留空")
        if status not in BUILTIN_STATUSES:
            raise TaskError(f"status 必须是内置状态之一：{BUILTIN_STATUSES}")

        uid = uuid.UUID(user_id)
        creator = uuid.UUID(created_by) if created_by else uid

        # 父任务校验：存在 + 未终态 + stage 合法
        parent_uuid: uuid.UUID | None = None
        parent_task: WorkTask | None = None
        if parent_task_id:
            parent_uuid = uuid.UUID(parent_task_id)
            parent_task = await WorkTask.get_or_none(id=parent_uuid, user_id=uid)
            if parent_task is None:
                raise TaskError("父任务不存在或不属于当前用户")
            if is_terminal(parent_task.status):
                raise TaskError("父任务已处于终态，不能再拆子任务")
            # 子任务继承父的 project / team（未传则取父的）
            if project_id is None:
                project_id = str(parent_task.project_id) if parent_task.project_id else None
            if team_id is None:
                team_id = str(parent_task.team_id) if parent_task.team_id else None

        code = await _gen_code(uid)
        row = await WorkTask.create(
            id=uuid.uuid4(),
            code=code,
            user_id=uid,
            team_id=uuid.UUID(team_id) if team_id else None,
            project_id=uuid.UUID(project_id) if project_id else None,
            title=title.strip(),
            description=description,
            status=status,
            status_category=category_of(status),
            priority=priority,
            assignee_type=assignee_type,
            assignee_id=str(assignee_id) if assignee_id else None,
            parent_task_id=parent_uuid,
            stage=stage,
            labels=list(labels) if labels else [],
            custom_props=dict(custom_props) if custom_props else {},
            session_ids=[],
            created_by=creator,
        )
        return _to_dict(row)

    async def list(
        self,
        *,
        user_id: str,
        project_id: str | None = None,
        team_id: str | None = None,
        status: str | None = None,
        status_category: str | None = None,
        assignee_type: str | None = None,
        assignee_id: str | None = None,
        parent_task_id: str | None = None,
        include_subtasks: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """列出任务（分页）。默认只返回顶层任务，include_subtasks 时含子任务。"""
        uid = uuid.UUID(user_id)
        qs = WorkTask.filter(user_id=uid)
        if project_id:
            qs = qs.filter(project_id=uuid.UUID(project_id))
        if team_id:
            qs = qs.filter(team_id=uuid.UUID(team_id))
        if status:
            qs = qs.filter(status=status)
        if status_category:
            qs = qs.filter(status_category=status_category)
        if assignee_type:
            qs = qs.filter(assignee_type=assignee_type)
        if assignee_id:
            qs = qs.filter(assignee_id=str(assignee_id))
        if parent_task_id:
            qs = qs.filter(parent_task_id=uuid.UUID(parent_task_id))
        elif not include_subtasks:
            qs = qs.filter(parent_task_id__isnull=True)

        total = await qs.count()
        rows = await qs.order_by("-created_at").limit(limit).offset(offset)
        items = [_to_dict(r) for r in rows]

        # 顶层任务 + 子任务合一张表（前端按 parent_task_id 自行成树）
        if include_subtasks and not parent_task_id:
            top_ids = [r.id for r in rows if not r.parent_task_id]
            if top_ids:
                children = await WorkTask.filter(parent_task_id__in=top_ids)
                items.extend(_to_dict(c) for c in children)

        return {"items": items, "total": total}

    async def get(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """取单个任务详情（含子任务、可流转状态列表）。"""
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        out = _to_dict(task)
        out["allowed_transitions"] = _allowed_transitions(task.status)
        children = await WorkTask.filter(parent_task_id=task.id).order_by("stage", "created_at")
        out["subtasks"] = [_to_dict(c) for c in children]
        return out

    # ── 状态流转 ──────────────────────────────────────────────────────

    async def transition(
        self,
        *,
        user_id: str,
        task_id: str,
        to_status: str,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """改变任务状态。返回 {task, dispatch} —— dispatch 由调用方据此建会话。"""
        if to_status not in BUILTIN_STATUSES:
            raise TaskError(f"to_status 必须是内置状态之一：{BUILTIN_STATUSES}")
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        if not can_transition(task.status, to_status):
            raise InvalidTransition(
                f"不允许 {task.status} → {to_status}（合法：{_allowed_transitions(task.status)}）"
            )

        # 进 in_review 时记录审核人（actor）；进 done 时记录确认人 + confirmed_at
        now = datetime.now(timezone.utc)
        update_fields: dict[str, Any] = {
            "status": to_status,
            "status_category": category_of(to_status),
            "version": task.version + 1,
        }
        if is_terminal(to_status):
            update_fields["finished_at"] = now
        if to_status == "in_review" and actor_id:
            update_fields["confirmed_by"] = uuid.UUID(actor_id)
            update_fields["confirmed_at"] = now
        if to_status == "done" and actor_id:
            update_fields["confirmed_by"] = uuid.UUID(actor_id)
            update_fields["confirmed_at"] = now
        if reason:
            cp = dict(task.custom_props or {})
            reviews = list(cp.get("reviews") or [])
            reviews.append({"from": task.status, "to": to_status, "reason": reason, "at": now.isoformat(), "by": actor_id})
            cp["reviews"] = reviews
            update_fields["custom_props"] = cp

        await WorkTask.filter(id=task.id).update(**update_fields)
        task = await WorkTask.get(id=task.id)

        # 派发决定：进 in_progress 且 assignee 是 agent → start_session
        decision = decide_dispatch(
            assignee_type=task.assignee_type,
            assignee_id=task.assignee_id,
            status=task.status,
        )

        result = _to_dict(task)
        result["dispatch"] = {
            "action": decision.action,
            "assignee_type": decision.assignee_type,
            "assignee_id": decision.assignee_id,
            "reason": decision.reason,
        }
        result["allowed_transitions"] = _allowed_transitions(task.status)

        # 若是子任务进入终态 → 触发父任务 stage 检查（返回是否该唤醒父）
        if task.parent_task_id and is_terminal(to_status):
            stage_info = await self.advance_stage(
                user_id=user_id, parent_task_id=str(task.parent_task_id)
            )
            result["stage_advance"] = stage_info

        return result

    def allowed_transitions(self, current_status: str) -> list[str]:
        """从 current_status 可合法进入的内置状态列表（供前端状态选择器）。"""
        return _allowed_transitions(current_status)

    # ── 子任务 ────────────────────────────────────────────────────────

    async def dispatch_subtask(
        self,
        *,
        user_id: str,
        parent_task_id: str,
        title: str,
        description: str | None = None,
        assignee_type: str | None = None,
        assignee_id: str | None = None,
        stage: int | None = None,
        priority: int = 2,
    ) -> dict[str, Any]:
        """在父任务下建一个子任务，继承父的 project/team。子任务独立推进。"""
        return await self.create(
            user_id=user_id,
            title=title,
            description=description,
            priority=priority,
            assignee_type=assignee_type,
            assignee_id=assignee_id,
            parent_task_id=parent_task_id,
            stage=stage,
            created_by=user_id,
        )

    async def advance_stage(
        self,
        *,
        user_id: str,
        parent_task_id: str,
    ) -> dict[str, Any]:
        """检查父任务子任务分批推进，返回是否该唤醒父任务。

        本方法不真正唤醒（那是会话/通知域的事），只给结论。
        """
        parent = await WorkTask.get_or_none(id=uuid.UUID(parent_task_id))
        if parent is None:
            raise TaskError("父任务不存在")
        children = await WorkTask.filter(parent_task_id=parent.id)
        child_dicts = [
            {"stage": c.stage, "status": c.status, "id": str(c.id), "title": c.title}
            for c in children
        ]
        result = evaluate_stage_advance(child_dicts)
        # 若该唤醒父任务且父 assignee 是 agent → 在 result 里带出派发决定，
        # 由调用方（route / worker）据此起 leader 会话决定下一批
        if result["should_wake"] and parent.assignee_type == "agent" and parent.assignee_id:
            result["wake_dispatch"] = {
                "action": "start_session",
                "assignee_type": "agent",
                "assignee_id": parent.assignee_id,
                "reason": f"stage {result.get('completed_stage')} 收口，唤醒父任务 leader 决定下一批",
            }
        else:
            result["wake_dispatch"] = None
        return result

    # ── 其他 ──────────────────────────────────────────────────────────

    async def mark_duplicate(
        self,
        *,
        user_id: str,
        task_id: str,
        original_task_id: str,
    ) -> dict[str, Any]:
        """把任务标记为重复：指向原任务并置为 cancelled。关系只有一层。"""
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        if task.duplicate_of_id is not None:
            raise TaskError("本任务已是重复标记，不能再次标记")
        orig_uuid = uuid.UUID(original_task_id)
        original = await WorkTask.get_or_none(id=orig_uuid)
        if original is None:
            raise TaskError("原任务不存在")
        if original.duplicate_of_id is not None:
            raise TaskError("原任务本身也是重复标记，关系只允许一层")
        if orig_uuid == task.id:
            raise TaskError("不能标记自己为重复")

        update_fields: dict[str, Any] = {
            "duplicate_of_id": orig_uuid,
            "status": "cancelled",
            "status_category": "closed",
            "finished_at": datetime.now(timezone.utc),
            "version": task.version + 1,
        }
        await WorkTask.filter(id=task.id).update(**update_fields)
        task = await WorkTask.get(id=task.id)
        return _to_dict(task)

    async def list_duplicates(self, *, user_id: str, original_task_id: str) -> list[dict[str, Any]]:
        """列出标记为某任务重复的任务。"""
        uid = uuid.UUID(user_id)
        rows = await WorkTask.filter(
            user_id=uid, duplicate_of_id=uuid.UUID(original_task_id)
        )
        return [_to_dict(r) for r in rows]

    # ── 会话回写 hook（由会话域调用，service 不 import 会话域） ────────

    async def attach_session(
        self,
        *,
        task_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        """会话域创建会话后回写：把 session_id 追加到任务的 session_ids。

        由 routes_work_task._maybe_dispatch_session 在建会话成功后调用。
        本方法不校验 user（会话域已校验），只做幂等追加。
        """
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id))
        if task is None:
            raise TaskError("任务不存在")
        sids = [str(s) for s in (task.session_ids or [])]
        if session_id in sids:
            return _to_dict(task)
        sids.append(session_id)
        await WorkTask.filter(id=task.id).update(session_ids=sids)
        task = await WorkTask.get(id=task.id)
        return _to_dict(task)


# ──────────────────────────────────────────────────────────────────────────
# 纯函数：判定逻辑（可单测，不碰库）
# ──────────────────────────────────────────────────────────────────────────


def evaluate_stage_advance(children: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """子任务分阶段推进的判定（纯函数，便于单测）。

    :param children: 每个元素至少含 ``stage``（int|None）与 ``status``（str）。
    :returns: ``{"should_wake": bool, "all_done": bool,
                "earliest_open_stage": int|None, "completed_stage": int|None,
                "batch": [...]}``

    语义（对照 Multica「每个最早未完成批次的子任务都 done/cancelled 时父任务
    收通知」）：

    * 把 ``stage is None`` 的子任务归为一组（key 用 ``0`` 表示「不分批」）。
    * ``open_stages`` = 组内仍有非终态子任务的 stage 集合。
    * 若为空 → 全部完成：``all_done=True``、``should_wake=True``。
    * 否则 ``earliest_open_stage`` = 最小 open stage。
    * **唤醒条件** = 存在**比 ``earliest_open_stage`` 更早的已全完成批次**。
      这代表「上一批刚刚收口、该决定是否启动下一批了」，是这个函数被调用时
      应该告诉父任务的信号。`completed_stage` 是那个刚收口的批次；
      `batch` 返回 ``earliest_open_stage`` 那一批（= 下一批候选）。
    * 若最早已完成批次之前没有更早的完成批次（即第一批还没跑完）→ 不唤醒。
    """
    groups: dict[int, list[dict[str, Any]]] = {}
    for child in children:
        stage = child.get("stage")
        key = int(stage) if stage else 0
        groups.setdefault(key, []).append(child)

    if not groups:
        return {
            "should_wake": False,
            "all_done": True,
            "earliest_open_stage": None,
            "completed_stage": None,
            "batch": [],
        }

    open_stages = sorted(
        stage
        for stage, items in groups.items()
        if any(not is_terminal(str(i.get("status") or "")) for i in items)
    )

    if not open_stages:
        return {
            "should_wake": True,
            "all_done": True,
            "earliest_open_stage": None,
            "completed_stage": max(groups) if groups else None,
            "batch": [],
        }

    earliest_open = open_stages[0]
    completed_before = sorted(s for s in groups if s < earliest_open)
    should_wake = bool(completed_before)
    completed_stage = completed_before[-1] if completed_before else None
    return {
        "should_wake": should_wake,
        "all_done": False,
        "earliest_open_stage": earliest_open,
        "completed_stage": completed_stage,
        "batch": groups[earliest_open],
    }


def decide_dispatch(
    *,
    assignee_type: str | None,
    assignee_id: str | None,
    status: str,
) -> DispatchDecision:
    """根据 assignee 与状态给出派发决定（纯函数）。

    规则（对齐 Multica「Assign issues to agents」）：

    * ``backlog`` 状态下**永不**触发执行（agent 也只是挂着）。
    * ``member`` → ``noop``（不建会话）。
    * ``agent`` → ``start_session``。
    * ``squad`` → ``route_to_squad``。
    * 未指派 → ``noop``。
    """
    if status == "backlog":
        return DispatchDecision(action="noop", reason="backlog 不触发执行")
    if not assignee_type or not assignee_id:
        return DispatchDecision(action="noop", reason="未指派")
    if assignee_type not in ASSIGNEE_TYPES:
        return DispatchDecision(
            action="noop",
            assignee_type=assignee_type,
            assignee_id=assignee_id,
            reason=f"未知 assignee_type={assignee_type!r}",
        )
    if assignee_type == "member":
        return DispatchDecision(
            action="noop",
            assignee_type="member",
            assignee_id=assignee_id,
            reason="成员承接，不产生会话",
        )
    if assignee_type == "agent":
        return DispatchDecision(
            action="start_session",
            assignee_type="agent",
            assignee_id=assignee_id,
            reason="指派给 agent，应建会话",
        )
    return DispatchDecision(
        action="route_to_squad",
        assignee_type="squad",
        assignee_id=assignee_id,
        reason="指派给小队，由 leader 路由",
    )


work_task_service = WorkTaskService()
