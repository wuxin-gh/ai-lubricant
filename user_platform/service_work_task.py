"""Service layer for the work-task (Issue) domain.

落库实现（Tortoise）。状态机/派发判定用纯函数（``can_transition`` /
``decide_dispatch`` / ``evaluate_stage_advance``，见模块底部）；本层只做
DB 读写 + 状态推进 + 子任务 stage 检测，**不建会话**——派发决定
:class:`DispatchDecision` 由系统工作流（``agent.system_workflows`` 的
``system:work-task-lifecycle`` def）的 ``dispatch_task`` 节点执行（见
``try_start_lifecycle`` / ``wake_lifecycle`` / ``try_retire_lifecycle`` 三个
best-effort 接线点）。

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

from loguru import logger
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
    "VersionConflict",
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


class VersionConflict(InvalidTransition):
    """乐观锁冲突：读到的 ``version`` 在写回前已被别人推进。

    继承 :class:`InvalidTransition`（``isinstance`` 判定不变，老代码照常兜住），
    但 route 层单独映射 **409 Conflict**——它与「状态机不允许这条边」（400）
    是两类错误：一个要刷新重试，一个要改请求。
    """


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


def _utcnow() -> datetime:
    """统一时间源（与 transition 里 ``datetime.now(timezone.utc)`` 一致）。

    ``QuerySet.update()`` 不触发 ``auto_now``，所以凡走 ``filter().update()``
    的写路径都必须显式带 ``updated_at=_utcnow()``。
    """
    return datetime.now(timezone.utc)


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
        # D8 版本容器（裸 UUID）：详情页「关联版本」据此反查版本名。
        "version_id": str(task.version_id) if task.version_id else None,
        "created_by": str(task.created_by),
        "confirmed_by": str(task.confirmed_by) if task.confirmed_by else None,
        "confirmed_at": task.confirmed_at.isoformat() if task.confirmed_at else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "version": task.version,
    }


async def _bind_session_issue(session_id: str, issue_id: str) -> None:
    """把会话行（mc_tasks）的 issue_id 回写成任务 id（最小闭环：会话终态不改
    任务状态，但任务详情页要能按 issue_id 反查执行记录）。

    ``task_service.create_task`` 只把 ``extra.issue_id`` 落到 mc_project_tasks；本
    回写补上 mc_tasks.issue_id（task_service 只读，故在这里用 ORM 直写）。best-effort：
    失败只记日志，不影响派发主路径。"""
    try:
        from .models_task import Task as _Session

        await _Session.filter(id=uuid.UUID(str(session_id))).update(issue_id=uuid.UUID(str(issue_id)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[work-task] session issue_id bind skipped: {}", exc)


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


# ──────────────────────────────────────────────────────────────────────────
# 系统工作流接线（issue 的派发/流转/收口由平台自持 def 的 run 驱动）
#
# 三处触发点（create / transition / 改派）都 best-effort：起 run 失败只记日志，
# 任务主路径永不因工作流不可用而失败（与 wake 的既有口径一致）。
# 唤醒语义：transition 用 **同一个 parked run** 的定向唤醒（wake_runs_for_task），
# 不再起第二条 run——两条 run 同时等一张图会重复派发。
# ──────────────────────────────────────────────────────────────────────────


async def try_start_lifecycle(task_id: str, event: str) -> int | None:
    """起一条系统工作流 run（best-effort）。"""
    try:
        from agent.system_workflows import start_lifecycle_run

        return await start_lifecycle_run(str(task_id), event)
    except Exception:  # noqa: BLE001
        logger.warning("[work-task] system lifecycle run start failed task={}", task_id, exc_info=True)
        return None


async def try_retire_lifecycle(task_id: str) -> int:
    """收口：终态化该 issue 在途的系统 run（best-effort）。"""
    try:
        from agent.system_workflows import retire_runs_for_task

        return await retire_runs_for_task(str(task_id))
    except Exception:  # noqa: BLE001
        logger.warning("[work-task] system lifecycle retire failed task={}", task_id, exc_info=True)
        return 0


async def wake_lifecycle(task_id: str) -> int:
    """定向唤醒：状态刚落库 → 续跑在等它的系统 run（best-effort）。"""
    try:
        from agent import workflow_service

        return await workflow_service.wake_runs_for_task(str(task_id))
    except Exception:  # noqa: BLE001
        logger.warning("[work-task] system lifecycle wake failed task={}", task_id, exc_info=True)
        return 0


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
        version: int = 1,
        start_lifecycle: bool = True,
    ) -> dict[str, Any]:
        """创建一个任务。默认 status='todo'（要「先别动」显式传 status='backlog'）。

        ``start_lifecycle``：落库成功后起系统工作流 run（created 事件 → 派发 + 停车
        等状态变化）。系统 def 自身（``run_task`` 节点）建的任务传 False——那条任务
        由创建它的图负责，不该再挂一条生命周期 run。
        """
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

        # (user_id, code) 唯一索引兜底：_gen_code 的 count+1 在并发下会撞号，
        # 捕获 IntegrityError 换号重试（最多 3 次），仍失败抛 TaskError。
        last_exc: Exception | None = None
        for attempt in range(3):
            code = await _gen_code(uid)
            try:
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
                    version=version,
                )
                out = _to_dict(row)
                if start_lifecycle:
                    # created 事件 → 系统工作流 run 负责派发并在下一步停车等状态变化。
                    # 先把 creator/成员承接人挂成订阅者：notify 节点（collab.*）按
                    # 订阅者投递收件箱，没订阅者时通知发不出去。
                    try:
                        from .service_collab import ensure_core_subscribers

                        await ensure_core_subscribers(out)
                    except Exception:  # noqa: BLE001
                        logger.debug("[work-task] core subscribers seed failed (non-fatal)")
                    await try_start_lifecycle(out["id"], "created")
                return out
            except IntegrityError as exc:
                last_exc = exc
                logger.warning(
                    "[work-task] code {} collided for user {} (attempt {}/3), retrying",
                    code, uid, attempt + 1,
                )
        raise TaskError(f"任务编号生成冲突（已重试 3 次）：{last_exc}")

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
        created_by: str | None = None,
        version_id: str | None = None,
        priority: int | None = None,
        assigned: bool | None = None,
        include_subtasks: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """列出任务（分页）。默认只返回顶层任务，include_subtasks 时含子任务。

        筛选维度（对齐 Multica issue 列表）：
        - ``assigned=True`` 只看已指派（assignee_type 非空）；``False`` 只看未指派。
        - ``created_by`` 按 creator 过滤（「我创建的」视图）。
        - ``version_id`` 按版本容器过滤。
        - ``priority`` 按优先级过滤。
        """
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
        if created_by:
            qs = qs.filter(created_by=uuid.UUID(created_by))
        if version_id:
            qs = qs.filter(version_id=uuid.UUID(version_id))
        if priority is not None:
            qs = qs.filter(priority=priority)
        if assigned is True:
            qs = qs.filter(assignee_type__isnull=False)
        elif assigned is False:
            qs = qs.filter(assignee_type__isnull=True)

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

    async def update(self, *, user_id: str, task_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """更新任务设置（覆盖传入的字段；未传的不动）。

        可编辑字段：title / description / priority / assignee_type / assignee_id /
        stage / labels / project_id / version_id / confirmed_by……

        状态不在这里改——走 ``transition``（有状态机校验 + 流转记录 + 派发）。
        归属/编号不可改。空串视为清空。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")

        update_fields: dict[str, Any] = {}

        if "title" in fields:
            title = (fields.get("title") or "").strip()
            if not title:
                raise TaskError("标题不能为空")
            update_fields["title"] = title
        if "description" in fields:
            desc = fields.get("description")
            update_fields["description"] = (desc or None) if desc in (None, "") else str(desc)

        if "priority" in fields:
            priority = fields.get("priority")
            if priority not in TASK_PRIORITIES:
                raise TaskError(f"priority 必须是 {TASK_PRIORITIES}")
            update_fields["priority"] = int(priority)

        if "assignee_type" in fields or "assignee_id" in fields:
            new_type = fields.get("assignee_type", task.assignee_type)
            new_id = fields.get("assignee_id", task.assignee_id)
            if new_type and new_type not in ASSIGNEE_TYPES:
                raise TaskError(f"assignee_type 必须是 {ASSIGNEE_TYPES}")
            # 清空指派：type 为空即整体清空（id 一并落空，避免悬空 id）
            if not new_type:
                update_fields["assignee_type"] = None
                update_fields["assignee_id"] = None
            else:
                update_fields["assignee_type"] = new_type
                update_fields["assignee_id"] = str(new_id) if new_id else None

        if "stage" in fields:
            stage = fields.get("stage")
            if stage is not None and stage not in STAGES:
                raise TaskError(f"stage 必须是 {STAGES} 或留空")
            update_fields["stage"] = int(stage) if stage else None

        if "labels" in fields:
            raw = fields.get("labels") or []
            if not isinstance(raw, (list, tuple)):
                raise TaskError("labels 必须是字符串数组")
            update_fields["labels"] = [str(x) for x in raw if str(x).strip()]

        if "project_id" in fields:
            raw = fields.get("project_id")
            update_fields["project_id"] = uuid.UUID(str(raw)) if raw else None
        if "version_id" in fields:
            raw = fields.get("version_id")
            update_fields["version_id"] = uuid.UUID(str(raw)) if raw else None

        if not update_fields:
            return _to_dict(task)

        update_fields["version"] = task.version + 1
        update_fields["updated_at"] = _utcnow()
        # 乐观锁：version 作为条件，并发下只有一个赢家；输家重读现版本后报冲突。
        updated = await WorkTask.filter(id=task.id, version=task.version).update(**update_fields)
        if updated == 0:
            current = await WorkTask.get(id=task.id)
            raise VersionConflict(
                f"任务已被并发修改（期望 version={task.version}，当前 version={current.version}），请刷新后重试"
            )
        task = await WorkTask.get(id=task.id)
        out = _to_dict(task)
        out["allowed_transitions"] = _allowed_transitions(task.status)
        # 改派（assignee 变更）触发派发（Multica 语义）：收口旧的 parked run，起
        # 一条 assigned 事件的新 run，从 dispatch 节点重新比较 assignee 指纹并派发。
        if "assignee_type" in fields or "assignee_id" in fields:
            await try_retire_lifecycle(str(task.id))
            out["lifecycle_run"] = await try_start_lifecycle(str(task.id), "assigned")
        return out

    async def delete(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """删除任务（硬删除，不可恢复）：连同其子任务一并删除。

        删除纪律（对齐会话域 ``delete_task`` 的「删任务不删会话」）：

        * 只删任务（Issue）行：``session_ids`` 指向的会话（mc_tasks）是会话域
          的事实，不随任务删除——删掉引用列表，会话行原样保留。
        * 子任务级联删除：父任务没了，拆出来的工作单元没有独立存在意义。
        * 指向本任务的 ``duplicate_of_id`` 引用清空（裸 UUID 无 FK，不留悬空
          指针；那些行保持 cancelled 终态不变，只是退回普通已取消任务）。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        subtask_count = await WorkTask.filter(parent_task_id=task.id).count()
        await WorkTask.filter(parent_task_id=task.id).delete()
        await WorkTask.filter(duplicate_of_id=task.id).update(duplicate_of_id=None)
        await WorkTask.filter(id=task.id).delete()
        return {"deleted": True, "subtasks_deleted": subtask_count}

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
        now = _utcnow()
        update_fields: dict[str, Any] = {
            "status": to_status,
            "status_category": category_of(to_status),
            "version": task.version + 1,
            "updated_at": now,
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

        # 乐观锁：version 作为条件。并发下后到的那个影响行数为 0 → 冲突。
        updated = await WorkTask.filter(id=task.id, version=task.version).update(**update_fields)
        if updated == 0:
            current = await WorkTask.get(id=task.id)
            raise VersionConflict(
                f"任务已被并发修改（期望 version={task.version}，当前 version={current.version}），请刷新后重试"
            )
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

        # 系统工作流接线：终态 → 收口在途 run（图不必再跑，避免留一条等到超时的
        # 僵尸 run）；非终态 → 定向唤醒在等它的 run（省一条 run，续跑到 gate 再按
        # 新状态分流）。
        if is_terminal(to_status):
            result["lifecycle_retired"] = await try_retire_lifecycle(str(task.id))
        else:
            await wake_lifecycle(str(task.id))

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
            "finished_at": _utcnow(),
            "version": task.version + 1,
            "updated_at": _utcnow(),
        }
        updated = await WorkTask.filter(id=task.id, version=task.version).update(**update_fields)
        if updated == 0:
            current = await WorkTask.get(id=task.id)
            raise TaskError(
                f"任务已被并发修改（期望 version={task.version}，当前 version={current.version}），请刷新后重试"
            )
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

        由系统工作流的 dispatch 节点（经 ``dispatch_existing``）在建会话成功后调用。
        本方法不校验 user（会话域已校验），只做幂等追加。

        并发语义：version 条件更新；撞车（影响行数 0）时重读最新行再试——
        追加是幂等集合操作，重读后合并即可，不对外报冲突。
        """
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id))
        if task is None:
            raise TaskError("任务不存在")
        for _ in range(3):
            sids = [str(s) for s in (task.session_ids or [])]
            if session_id in sids:
                return _to_dict(task)
            sids.append(session_id)
            updated = await WorkTask.filter(id=task.id, version=task.version).update(
                session_ids=sids,
                version=task.version + 1,
                updated_at=_utcnow(),
            )
            if updated:
                break
            # 并发撞车：重读最新行（可能已被别人追加过同一个 session）。
            task = await WorkTask.get(id=task.id)
        else:
            # 3 次都撞车（极端争用）：不再重试，返回最后一次读到的行。
            return _to_dict(task)
        task = await WorkTask.get(id=task.id)
        return _to_dict(task)

    async def get_unscoped(self, task_id: str) -> dict[str, Any]:
        """按 id 读任务（**不校验归属**）。仅供系统工作流的 dispatch 节点使用：
        系统 def 的 run owner 是平台哨兵，节点要先用 task_id 反查真实主人再按
        主人身份调 ``dispatch_existing``。"""
        task = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)))
        if task is None:
            raise TaskError("任务不存在")
        return _to_dict(task)

    async def record_dispatch(
        self,
        *,
        task_id: str,
        assignee_type: str | None,
        assignee_id: str | None,
        session_id: str | None = None,
        routed: bool = False,
        notified: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        """记录「上次派发的 assignee 指纹」（``custom_props.system_dispatch``）。

        dispatch_task 节点执行前用它与当前 assignee 比较，不同才重新分派（幂等再入，
        即「改派触发派发」的判定源）。``session_id``/``routed``/``notified`` 都是
        「这个指纹已经真正处理过」的证据（缺一即视为没派过）。并发语义与
        ``attach_session`` 同：version 条件更新，撞车重读合并，不对外报冲突。
        """
        task = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)))
        if task is None:
            raise TaskError("任务不存在")
        fingerprint = f"{assignee_type}:{assignee_id}" if assignee_type and assignee_id else ""
        for _ in range(3):
            cp = dict(task.custom_props or {})
            prev = dict(cp.get("system_dispatch") or {})
            cp["system_dispatch"] = {
                "assignee": fingerprint,
                "session_id": session_id or prev.get("session_id") or "",
                "routed": bool(routed or prev.get("routed")),
                "notified": bool(notified or prev.get("notified")),
                "note": note,
                "at": _utcnow().isoformat(),
            }
            updated = await WorkTask.filter(id=task.id, version=task.version).update(
                custom_props=cp, version=task.version + 1, updated_at=_utcnow(),
            )
            if updated:
                break
            task = await WorkTask.get(id=task.id)  # 并发撞车：重读再试
        return await self.get_unscoped(str(task_id))

    # ── 派发已有任务（工作流 run_task 调用点） ─────────────────────────

    async def dispatch_existing(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """为已存在的任务解析环境并建会话（派发）。

        语义对齐系统工作流的 dispatch 分支：环境解析是
        best-effort（解析不到建存储态草稿），会话建好后回写 ``attach_session`` 并把
        会话的 ``issue_id`` 反向落库（任务详情页按 issue_id 反查执行记录）。

        :param user_id: 任务归属用户（工作流 run 的 owner）。
        :param task_id: 已创建的任务 id。
        :returns: ``{"action": "start_session", "session_id": ..., "env_id": ...}``
                  或 ``{"action": "noop"|"route_to_squad", "reason": ...}``。

        :raises TaskError: 任务不存在/不属于该用户，或会话创建失败。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")

        decision = decide_dispatch(
            assignee_type=task.assignee_type,
            assignee_id=task.assignee_id,
            status=task.status,
        )
        if decision.action != "start_session":
            return {
                "action": decision.action,
                "assignee_type": decision.assignee_type,
                "assignee_id": decision.assignee_id,
                "reason": decision.reason,
            }

        # 环境解析 + 建会话：与 route 层同一套 best-effort 逻辑（本模块不 import
        # 会话域的顶层，函数内延迟 import，失败抛 TaskError 由调用方落
        # dispatch_failed——任务本体已创建，人可手动推进）。
        try:
            # 注意：create_task 挂在 **实例** 上（``task_service.task_service``），
            # 不是模块级函数——``from . import task_service`` 拿到的是模块。
            from .task_service import task_service as _task_service

            env_id: str | None = None
            try:
                from .models_environment import TaskEnvironment

                qs = TaskEnvironment.filter(user_id=str(uid), enabled=True)
                if task.project_id:
                    try:
                        row = await qs.filter(project_id=task.project_id).first()
                        if row:
                            env_id = str(row.id)
                    except Exception:  # noqa: BLE001
                        pass
                if env_id is None:
                    row = await qs.order_by("-updated_at").first()
                    env_id = str(row.id) if row else None
            except Exception as exc:  # noqa: BLE001
                logger.debug("[work-task] env resolve failed: {}", exc)

            content = "\n\n".join(
                part for part in (task.title, task.description) if part
            )
            session = await _task_service.create_task(
                str(uid),
                {
                    "task_type": "develop",
                    "content": content,
                    "env_id": env_id,
                    # 会话侧按 issue_id 反查（mc_tasks / mc_project_tasks 均落该列）。
                    "extra": {"issue_id": str(task.id)},
                },
                defer_dispatch=True,
            )
            session_id = str(session.get("id") or "")
            if not session_id:
                raise TaskError("会话创建未返回 id")
            await self.attach_session(task_id=str(task.id), session_id=session_id)
            await _bind_session_issue(session_id, str(task.id))
            logger.info(
                "[work-task] {} 派发会话 {} (env={})",
                task.code, session_id, env_id or "<none>",
            )
            return {
                "action": "start_session",
                "assignee_type": "agent",
                "assignee_id": str(task.assignee_id),
                "session_id": session_id,
                "env_id": env_id,
            }
        except TaskError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[work-task] {} 派发会话失败: {}", task.code, exc)
            raise TaskError(f"派发会话失败：{exc}") from exc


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
