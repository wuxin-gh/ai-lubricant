"""平台自持的「系统工作流」——issue（mc_work_task）的派发/流转/收口由一个
不显示在前端页面的系统工作流 def 的 run 驱动（Multica 语义：任务生命周期是
一张图，人工/agent 只改状态，图负责响应）。

为什么放这里
------------
系统工作流是**平台资产**、不是任何用户的资产：它必须（a）前端 workflows 列表
查不到它、（b）任何用户 API 不能 run/edit/delete 它。落点 = ``agent`` 包而不是
``user_platform``：与工作流引擎（workflow_exec / graph_workflow）同层，且引擎
节点执行器要回调它；反过来 ``user_platform`` 的 service/routes 只做「起 run」的
薄接线（延迟 import，避免循环）。

归属语义（owner 哨兵）
----------------------
``workflow_defs.user_id`` 是 TEXT。系统 def 用哨兵 ``SYSTEM_OWNER="__system__"``：
- ``list_defs(user_id=...)`` 按 ``user_id IS NOT DISTINCT FROM $1`` 过滤 → 任何
  真实用户（含管理员 caller=None 的 NULL 口径）都查不到它；
- api 端点归属校验 ``_resolve_workflow_access`` 对非 owner 返回 404，对管理员
  （caller=None）会放行 → 故在 api.py 加 owner 闸拦截系统 def（见该文件）。
- 引擎按 def 归属建执行器（owner=sentinel）；系统 def 的节点自己从 task_id 反查
  真实 owner（dispatch_task / wait 的 owner 由 task 行决定），不依赖 run 的 owner。

图（现成节点 + 一个薄的自定义节点 ``dispatch_task``）
----------------------------------------------------
``START → dispatch → wait ⇄ gate → {notify_review, notify_blocked, wait, done_leaf}``

- ``dispatch``（dispatch_task）：读 task → ``decide_dispatch`` → agent 建会话 /
  squad 真路由（``service_squad.assign_to_squad``）/ member 通知（collab.assigned）
  / 未指派·backlog → noop。幂等：按 ``custom_props.system_dispatch.assignee`` 指纹
  与当前 assignee 比较，相同且已派 → 跳过（改派再入）。
- ``wait``（wait_condition, condition=task_state_change）：**interrupt 停车**等在
  task 的当前状态**被离开**（每次重入按当前状态重建 pending）；唤醒载荷带 ``to``。
- ``gate``（select 无操作分流）+ 边 ``when``：``to==in_review``→notify_review→wait；
  ``to==blocked``→notify_blocked→wait；``to∈{done,cancelled}``→done_leaf→END；
  ``to∈{in_progress,todo,backlog}``→wait（重等）。这就是「多状态等待」的落地：
  workflow_service 的 ``_eval_wait_spec`` 只为 ``task_review_leave``（离开 pending）
  提供了「任意新状态」的唤醒口径，故把「等任一终态/人工态」表达成「离开当前状态，
  再按 ``to`` 在图上分流」——不改被冻结的评估器。

防自激励
--------
dispatch/notify 节点都**不改 task 状态**；系统 def 里没有 transition_task 节点。
状态变化只由外部（agent 会话 / 人）经 routes_work_task.transition 触发，该路径调
``workflow_service.wake_runs_for_task`` 定向唤醒**同一条** parked run（省一条 run）。
所以唤醒→续跑→重停不构成自激励：图每次唤醒只前进到下一个 interrupt 再停车。
"""
from __future__ import annotations

import json
from typing import Any

from loguru import logger

from agent import workflow_store

#: 系统 def 的归属哨兵（workflow_defs.user_id TEXT）。前端/用户 API 据此屏蔽。
SYSTEM_OWNER = "__system__"
#: 系统 def 的机器名（owner 内唯一）。
SYSTEM_DEF_NAME = "system:work-task-lifecycle"
SYSTEM_DEF_LABEL = "系统：任务生命周期"
SYSTEM_DEF_DESC = "平台自持：issue 的分派/流转/收口由该 def 的 run 驱动（前端不可见）。"

# 进程内 def_id 缓存（ensure_system_def / get_system_def_id 回填；lifespan 注入后
# 所有 run 直接用，不再查库）。
_SYSTEM_DEF_ID: int | None = None


# ──────────────────────────────────────────────────────────────────────────────
# def 定义
# ──────────────────────────────────────────────────────────────────────────────

def build_definition() -> dict[str, Any]:
    """构造系统工作流的 definition（nodes/edges/inputs）。纯数据，可 static 校验。"""
    return {
        "inputs": [
            {"key": "task_id", "type": "string", "note": "任务 id", "required": True},
            {"key": "event", "type": "string", "note": "created / assigned / state_changed"},
        ],
        "nodes": [
            {
                "id": "dispatch", "name": "分派任务",
                "kind": "dispatch_task",
                "task_id": "$input.task_id",
                "event": "$input.event",
            },
            {
                "id": "wait", "name": "等任务状态变化",
                "kind": "wait_condition",
                "condition": "task_state_change",
                "task_id": "$input.task_id",
                "timeout_s": 2592000,  # 30 天护栏：无人推进的挂单最终超时收口
            },
            {
                "id": "gate", "name": "按新状态分流",
                # 纯汇流/分支点：真正的分流在出边的 when（$wait.to）上。select 无
                # cases → 恒返回 default，status=ok，让出边按 $wait.to 各走各的。
                # 存在的必要：wait 不能自环（validate_def 拒自指），重等必须经它中转。
                "kind": "select",
                "default": {},
            },
            {
                "id": "notify_review", "name": "通知待审核",
                "kind": "notify",
                "task_id": "$input.task_id",
                "event_type": "collab.status_changed",
                "title": "任务待审核",
                "message": "任务 {$input.task_id} 已进入审核，请确认。",
            },
            {
                "id": "notify_blocked", "name": "通知受阻",
                "kind": "notify",
                "task_id": "$input.task_id",
                "event_type": "collab.status_changed",
                "title": "任务受阻",
                "message": "任务 {$input.task_id} 已进入受阻状态，请处理。",
            },
            {
                "id": "notify_member", "name": "通知承接人",
                "kind": "notify",
                "task_id": "$input.task_id",
                "event_type": "collab.assigned",
                "title": "任务指派给你：{$dispatch.title}",
                "message": "{$dispatch.title}",
            },
            {
                "id": "done_leaf", "name": "收口",
                "kind": "select",
                "cases": [{"when": "true", "set": {"closed": "$wait.to"}}],
                "default": {"closed": ""},
            },
        ],
        "edges": [
            {"source": "dispatch", "target": "notify_member",
             "when": "$dispatch.action == 'notify_member'"},
            {"source": "dispatch", "target": "wait",
             "when": "$dispatch.action != 'notify_member'"},
            {"source": "notify_member", "target": "wait"},
            {"source": "wait", "target": "gate"},
            {"source": "gate", "target": "notify_review", "when": "$wait.to == 'in_review'"},
            {"source": "gate", "target": "notify_blocked", "when": "$wait.to == 'blocked'"},
            {"source": "gate", "target": "done_leaf", "when": "$wait.to in ['done', 'cancelled']"},
            # 回到可执行态（todo/in_progress/backlog）：重跑 dispatch 节点再判一次
            # ——assignment 指纹相同则 noop（幂等），backlog→todo 这类「从搁置放回
            # 待办」才会真正建会话。门控收敛后必然停在 wait，不会自激励。
            {
                "source": "gate", "target": "dispatch",
                "when": "$wait.to == 'in_progress' or $wait.to == 'todo' or $wait.to == 'backlog'",
            },
            {"source": "notify_review", "target": "wait"},
            {"source": "notify_blocked", "target": "wait"},
        ],
    }


def _norm(definition: Any) -> str:
    return json.dumps(definition, ensure_ascii=False, sort_keys=True, default=str)


async def _load_latest() -> dict | None:
    """系统 def 家族最新版本行（哨兵 owner + 固定 name）。无池/无行 → None。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, version, definition FROM workflow_defs "
            "WHERE user_id=$1 AND name=$2 ORDER BY version DESC LIMIT 1",
            SYSTEM_OWNER, SYSTEM_DEF_NAME,
        )
    if not row:
        return None
    d = dict(row)
    d["definition"] = workflow_store._loads(d.get("definition"))
    return d


def _cache(def_id: int) -> int:
    global _SYSTEM_DEF_ID
    _SYSTEM_DEF_ID = int(def_id)
    return _SYSTEM_DEF_ID


async def ensure_system_def() -> int | None:
    """幂等注入系统 def：存在且定义一致 → 复用；存在但定义已变 → 存新版本；
    不存在 → 新建 v1。返回 def_id（无池时 None）。lifespan 启动时调一次。"""
    from agent.workflow_schema import validate_def, WorkflowDefError

    defn = build_definition()
    try:
        validate_def(defn)
    except WorkflowDefError as exc:  # 定义是我们自己写死的，走到这说明 schema 漂移
        logger.error("[system-workflow] 系统 def 校验未通过（schema 漂移？）：{}", exc)
        raise

    existing = await _load_latest()
    if existing and _norm(existing.get("definition")) == _norm(defn):
        return _cache(existing["id"])
    try:
        if existing:
            row = await workflow_store.update_def(
                existing["id"], defn, label=SYSTEM_DEF_LABEL,
            )
        else:
            row = await workflow_store.create_def(
                SYSTEM_DEF_NAME, SYSTEM_DEF_DESC, defn,
                user_id=SYSTEM_OWNER, label=SYSTEM_DEF_LABEL, retry_on_reboot=True,
            )
    except Exception as exc:  # noqa: BLE001 — 注入失败不该炸启动
        logger.warning("[system-workflow] 系统 def 落库失败：{}", exc)
        return None
    return _cache(row["id"])


async def get_system_def_id() -> int | None:
    """系统 def 的 id（进程内缓存优先，否则查库，查不到则尝试注入）。"""
    if _SYSTEM_DEF_ID is not None:
        return _SYSTEM_DEF_ID
    existing = await _load_latest()
    if existing:
        return _cache(existing["id"])
    return await ensure_system_def()


# ──────────────────────────────────────────────────────────────────────────────
# 起 run（routes/service 的四条接线都经这里）
# ──────────────────────────────────────────────────────────────────────────────

async def start_lifecycle_run(task_id: str, event: str) -> int | None:
    """为某 issue 起一条系统工作流 run（best-effort；失败只记日志返回 None）。

    ``trigger='system'``、``caller=None``（系统 def 归属哨兵，引擎按 def 归属建执行器，
    节点自己从 task_id 反查真实 owner）。"""
    from db import PostgresClient

    if not task_id or not PostgresClient.pool:
        return None  # 无 PG 部署（含单测 sqlite）没有队列可写，静默跳过
    def_id = await get_system_def_id()
    if not def_id:
        logger.warning("[system-workflow] 无系统 def，跳过 task={} event={}", task_id, event)
        return None
    from agent import workflow_service

    return await workflow_service.start_and_run(
        def_id,
        args={"task_id": str(task_id), "event": str(event or "")},
        trigger="system",
        caller=None,
    )


async def retire_runs_for_task(
    task_id: str, *, statuses: tuple[str, ...] = ("queued", "dispatched", "running", "waiting"),
) -> int:
    """终态化某 issue 在途的系统 run（改派 supersede / 终态收口用）。

    只动**系统 def** 的 run（owner 哨兵 + 固定 name 的家族），按 ``args @> {"task_id"}``
    精确命中。``status='cancelled'`` + ``cancel_requested=TRUE``（在跑的 run 由心跳
    打断）。best-effort：无池/任何失败返回 0，绝不抛。"""
    if not task_id:
        return 0
    from db import PostgresClient

    if not PostgresClient.pool:
        return 0
    filt = json.dumps({"task_id": str(task_id)}, ensure_ascii=False)
    try:
        async with PostgresClient.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE workflow_runs SET status='cancelled', finished_at=now(), "
                "wait_spec=NULL, wait_reason=NULL, cancel_requested=TRUE "
                "WHERE def_id IN (SELECT id FROM workflow_defs WHERE user_id=$1 AND name=$2) "
                "AND args @> $3::jsonb AND status = ANY($4::text[])",
                SYSTEM_OWNER, SYSTEM_DEF_NAME, filt, list(statuses),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[system-workflow] retire runs for task {} failed: {}", task_id, exc)
        return 0
    # asyncpg 的 execute 返回 "UPDATE <n>"——取本次真实影响行数（不再多查一次）。
    try:
        return int(str(result).rsplit(" ", 1)[-1])
    except (TypeError, ValueError):
        return 0


# ──────────────────────────────────────────────────────────────────────────────
# dispatch_task 节点逻辑（四个分支；service 可注入以便单测）
# ──────────────────────────────────────────────────────────────────────────────

def _fingerprint(assignee_type: str | None, assignee_id: str | None) -> str:
    if assignee_type and assignee_id:
        return f"{assignee_type}:{assignee_id}"
    return ""


def _already_dispatched(task: dict, fp: str) -> bool:
    """改派幂等：``custom_props.system_dispatch`` 指纹 == 当前 assignee，且该指纹
    已经有「真正处理过」的证据（建了会话 / 已路由 / 已通知）。"""
    if not fp:
        return False
    sd = (task.get("custom_props") or {}).get("system_dispatch") or {}
    return sd.get("assignee") == fp and bool(
        sd.get("session_id") or sd.get("routed") or sd.get("notified")
    )


async def dispatch_task_for_issue(*, task_id: str, event: str = "", service: Any = None) -> dict:
    """派发一个已存在的 issue（dispatch_task 节点执行器调用）。

    四个分支（对齐 ``decide_dispatch``）：

    * agent  → ``dispatch_existing`` 建会话（幂等：指纹相同且已派 → 跳过）；
    * squad  → ``dispatch_existing`` 返回 route_to_squad 后补真路由
      ``service_squad.assign_to_squad``（leader 决策落库是另一码事，不在本次）；
    * member → ``activity_notify(event_type='collab.assigned')`` 通知承接人；
    * 未指派/backlog → noop（图直接进等待）。

    ``service`` 可注入（单测传 stub，避免连库）。"""
    from user_platform.service_work_task import WorkTaskService, decide_dispatch

    svc = service if service is not None else WorkTaskService()
    task = await svc.get_unscoped(str(task_id))
    owner = str(task.get("user_id") or "")
    atype = task.get("assignee_type")
    aid = task.get("assignee_id")
    status = str(task.get("status") or "")
    fp = _fingerprint(atype, aid)

    decision = decide_dispatch(assignee_type=atype, assignee_id=aid, status=status)
    base = {"assignee_type": atype, "assignee_id": aid, "owner_id": owner, "status": status}

    if fp and _already_dispatched(task, fp):
        return {**base, "action": "noop", "reason": "already dispatched (idempotent)"}

    if decision.action == "start_session":
        try:
            res = await svc.dispatch_existing(user_id=owner, task_id=str(task_id))
        except Exception as exc:  # noqa: BLE001 — 建会话失败是节点数据不是崩溃：
            # 不炸 run（任务本体已创建，人可手动推进），但**必须把原因记进输出/日志**，
            # 不再像旧 route 的手写派发那样静默吞掉。不盖指纹，下次状态变化重试。
            logger.warning("[system-workflow] dispatch failed task={}: {}", task_id, exc)
            return {**base, "action": "dispatch_failed", "error": f"{type(exc).__name__}: {exc}"}
        await svc.record_dispatch(
            task_id=str(task_id), assignee_type=atype, assignee_id=aid,
            session_id=res.get("session_id"), note=decision.reason,
        )
        return {**base, "action": "start_session",
                "session_id": res.get("session_id"), "env_id": res.get("env_id")}

    if decision.action == "route_to_squad":
        out = {**base, "action": "route_to_squad"}
        try:
            from user_platform import service_squad

            routed = await service_squad.assign_to_squad(
                squad_id=aid, task_id=str(task_id), requester_id=owner,
                task_brief=str(task.get("title") or ""),
            )
            out["squad"] = routed
        except Exception as exc:  # noqa: BLE001 — 路由失败不炸图，记进输出
            logger.warning("[system-workflow] squad route failed task={}: {}", task_id, exc)
            out["squad_error"] = f"{type(exc).__name__}: {exc}"
        await svc.record_dispatch(
            task_id=str(task_id), assignee_type="squad", assignee_id=aid,
            routed=True, note=decision.reason,
        )
        return out

    if atype == "member" and aid:
        # 通知由图的 notify 节点发（出边 $dispatch.action == 'notify_member'）——
        # 这里只盖 notified 指纹，否则同一 member 每次重入都再通知一遍。
        await svc.record_dispatch(
            task_id=str(task_id), assignee_type="member", assignee_id=aid,
            notified=True, note=decision.reason,
        )
        return {**base, "action": "notify_member", "title": task.get("title") or ""}

    return {**base, "action": "noop", "reason": decision.reason}


__all__ = [
    "SYSTEM_OWNER",
    "SYSTEM_DEF_NAME",
    "SYSTEM_DEF_LABEL",
    "build_definition",
    "ensure_system_def",
    "get_system_def_id",
    "start_lifecycle_run",
    "retire_runs_for_task",
    "dispatch_task_for_issue",
]