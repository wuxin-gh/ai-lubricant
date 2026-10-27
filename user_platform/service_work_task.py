"""Service layer for the work-task (Issue) domain — skeleton.

**只做框架**：签名 + docstring + 关键判定逻辑（状态流转、子任务分阶段推进的
判据）。真正的 DB 读写、会话派发、通知唤醒留 TODO，待接真业务路径时补。

依赖纪律
--------
* 不 import ``agent`` / ``taskflow`` / ``tasks``（并发热区）。派发会话时以
  ``assignee_type`` + ``assignee_id`` 交给调用方（route / worker）去做，本层
  只产出「该派给谁」的决定。
* 不 import ``models_task``（会话域）。会话只以 ``session_ids`` 的 UUID 字符串
  形式出现。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from .models_work_task import (
    ASSIGNEE_TYPES,
    BUILTIN_STATUSES,
    CANCEL_EDGES,
    STATUS_TO_CATEGORY,
    STAGES,
    TASK_PRIORITIES,
    TASK_TRANSITIONS,
    TERMINAL_STATUSES,
    can_transition,
    category_of,
    is_terminal,
)

__all__ = [
    "TaskError",
    "InvalidTransition",
    "DispatchDecision",
    "WorkTaskService",
    "work_task_service",
]


class TaskError(Exception):
    """任务域基础异常。"""


class InvalidTransition(TaskError):
    """非法的状态流转。"""


@dataclass(frozen=True)
class DispatchDecision:
    """派发决定：由 service 产出，调用方（route / worker）据此建会话。

    ``action`` 取值：

    * ``noop``        —— 不需要派发（assignee 是 member，或状态是 backlog）。
    * ``start_session`` —— 应为 ``assignee`` 建一个会话（Run）。
    * ``route_to_squad`` —— assignee 是 squad，交由 leader 决定（squad 表未落地前
      调用方自行处理或降级为 noop）。
    """

    action: str
    assignee_type: str | None = None
    assignee_id: str | None = None
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class WorkTaskService:
    """任务域服务。所有方法目前是骨架，行为语义写在 docstring 里。

    实现落点提示：仓储直接用 ``WorkTask`` 模型（Tortoise）或 ``PostgresClient``
    原生 SQL，与同域 ``*_service.py`` 保持一致。这里不写具体 SQL，避免与并行
    的建表/迁移工作冲突。
    """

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
    ) -> dict[str, Any]:
        """创建一个任务。

        规则：

        * 新任务默认 ``status='todo'``（Multica：新建即 todo，指派给 agent 会
          立刻开跑）。要「先别动」的调用方显式传 ``status='backlog'``。
        * ``assignee_type`` 必须属于 :data:`ASSIGNEE_TYPES`，否则抛 ``TaskError``。
        * ``priority`` 必须属于 :data:`TASK_PRIORITIES`。
        * ``parent_task_id`` 存在时校验父任务存在且未处于终态；``stage`` 只允许
          :data:`STAGES` 中的值或 ``None``。
        * ``code`` 按 user 发号（``WT-xxxx``），并发下靠唯一索引重试。

        TODO: 落库 + 发号 + 父任务校验。
        """
        raise NotImplementedError("TODO: create")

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
        """列出任务（分页）。

        * 默认只返回顶层任务（``parent_task_id IS NULL``），``include_subtasks``
          为真时把子任务一并返回（前端用扁平列表 + parent 字段自行成树）。
        * ``status_category`` 与 ``status`` 可叠加过滤（看板按 category 分列、
          列表按 status 精确过滤）。

        TODO: 查询 + 计数。
        """
        raise NotImplementedError("TODO: list")

    async def get(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """取单个任务详情（含子任务、关联会话 id、可流转状态列表）。"""
        raise NotImplementedError("TODO: get")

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
        """改变任务状态。

        规则（已实现部分：判定逻辑见 :func:`allowed_transitions`）：

        * 用 :func:`can_transition` 校验（内置状态）；自定义状态走
          :func:`allowed_transitions` 返回的集合校验。
        * 进入 ``in_review``：不派发，等人工/上游确认。
        * 进入 ``done`` / ``cancelled``：写 ``finished_at``；若是子任务，触发
          :meth:`advance_stage` 检查父任务是否该唤醒。
        * 进入 ``in_progress`` 且 assignee 是 agent：返回
          :class:`DispatchDecision`（``start_session``），由调用方建会话。
        * **不在此处建会话**——service 只做决定，保持与会话域解耦。

        TODO: 落库 + 会话派发回调 + 子任务完成通知。
        """
        raise NotImplementedError("TODO: transition")

    def allowed_transitions(
        self,
        current_status: str,
        *,
        custom_map: dict[str, str] | None = None,
    ) -> list[str]:
        """返回从 ``current_status`` 可合法进入的状态列表（供前端状态选择器）。

        内置状态：遍历 :data:`BUILTIN_STATUSES` 用 :func:`can_transition` 判定。
        自定义状态：同类别内的所有状态 + 显式声明的跨类别边（``custom_map``
        给状态→类别；本骨架先只做内置，自定义留 TODO）。
        """
        if current_status in TERMINAL_STATUSES:
            return []
        out: list[str] = []
        for candidate in BUILTIN_STATUSES:
            if candidate == current_status:
                continue
            if can_transition(current_status, candidate):
                out.append(candidate)
        return out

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
        """在父任务下建一个子任务。

        * 继承父任务的 ``project_id`` / ``team_id``。
        * ``stage`` 落 :data:`STAGES` 内的批次号。
        * 子任务创建后**独立推进**，父子状态互不影响。
        * 若子任务直接指派给 agent 且状态为 todo，调用方按
          :class:`DispatchDecision` 建会话（本方法不建）。

        TODO: 落库 + 继承字段。
        """
        raise NotImplementedError("TODO: dispatch_subtask")

    async def advance_stage(
        self,
        *,
        user_id: str,
        parent_task_id: str,
    ) -> dict[str, Any]:
        """检查父任务的子任务分批推进，返回是否该唤醒父任务。

        判定（**已实现**，见 :func:`evaluate_stage_advance`）：

        1. 取父任务所有子任务，按 ``stage`` 分组（``None`` 视为单独一批）。
        2. 找「最早未完成批次」= stage 最小、且该批仍有非终态子任务的那批。
        3. 若该批**全部**到达终态（done/cancelled）→ ``should_wake=True``，
           并把该批标记为已完成；父 assignee 是 agent 时调用方据此唤醒。
        4. 若所有批次都完成 → ``all_done=True``。

        本方法不负责真正唤醒（那是会话/通知域的事），只给结论。

        TODO: 查库拿子任务列表后调用 :func:`evaluate_stage_advance`。
        """
        raise NotImplementedError("TODO: advance_stage")

    # ── 其他 ──────────────────────────────────────────────────────────

    async def mark_duplicate(
        self,
        *,
        user_id: str,
        task_id: str,
        original_task_id: str,
    ) -> dict[str, Any]:
        """把任务标记为重复：指向原任务并置为 ``cancelled``。

        规则（对齐 Multica）：关系只有一层——原任务本身不能是重复；已有重复
        的任务不能再被标记为重复。撤销时清 ``duplicate_of_id`` 并回到 ``todo``。

        TODO: 一层关系校验 + 落库。
        """
        raise NotImplementedError("TODO: mark_duplicate")

    async def list_duplicates(
        self, *, user_id: str, original_task_id: str
    ) -> list[dict[str, Any]]:
        """列出标记为某任务重复的任务。"""
        raise NotImplementedError("TODO: list_duplicates")


# --------------------------------------------------------------------------
# 纯函数：判定逻辑（可单测，不碰库）
# --------------------------------------------------------------------------


def evaluate_stage_advance(
    children: Iterable[dict[str, Any]],
) -> dict[str, Any]:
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
