"""Background reconciliation of storage-state tasks.

A task bound to a ``node_id`` can sit in storage state (no live runtime) when
the node control plane was unreachable at create time — ``create_task`` leaves
it ``pending`` with ``workspace_state='dispatch_failed'``. It can also drift
into a *phantom* runtime state: ``status='processing'`` with a
``node_session_id`` whose control-plane binding is gone (node deleted, or the
node restarted and lost its in-memory session while the DB handle survived).

This worker periodically re-attempts dispatch for both shapes so that, once the
control plane or the bound execution node comes back online, the task is picked
up automatically instead of waiting for the user to click retry on every detail
page.

It reuses :meth:`TaskService._dispatch_persisted_task_runtime`, which probes an
existing handle before trusting it (``NOT_FOUND`` / not-ok ack → clear + re-
dispatch), serializes per task, and uses a conditional ``node_session_id``
update, so it is safe to run alongside manual start / first-message dispatch.

自动重试边界（对齐 multica）：只有分类为 transient 的失败才自动重派——dispatch
失败按 retry_count 退避（60s → 300s → 900s，首次 dispatch_failed 的重派算第 1
次），运行期失败（``status='error'`` 且分类 transient）由
:meth:`TaskService.retry_failed_task` 续原 session 重试。两条线共用同一上限
（AUTO_RETRY_MAX=2 次），超过转 agent_error（落 error + 通知，等人工）。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from loguru import logger

from .models_task import Task, TaskEvent
from .node_client import get_local_node_client
from .task_service import (
    AUTO_RETRY_BACKOFF_SECONDS,
    AUTO_RETRY_MAX,
    TaskService,
    _FAILURE_TRANSIENT,
    _classify_task_failure,
    _derive_task_title,
)

_POLL_SECONDS = 15.0
_RETRY_BACKOFF_SECONDS = 60
# Deferred create holds this state while the node performs clone/resource sync.
# The control-plane ack timeout is 30s; leave ample margin before takeover.
_DISPATCHING_STALE_SECONDS = 90

# 节点离线/升级等待（2026-11-21，TASK-018 定案语义）：节点离线（升级重启窗口
# 的常态形态）期间不派发、不消耗自动重试预算——「等待」而不是「再跑一个坏的」。
# 每 60s 复查一次；原因写 dispatch_error（详情页可见）+ 任务动态区系统评论
# （首次进入等待时），节点恢复后下一轮自动继续，全程无需人工。
_NODE_OFFLINE_RETRY_SECONDS = 60
# 退避与止损（2026-11-23）：60s 复查不封顶会把一条节点抖动放大成「永久重派 +
# 每轮一条动态」。等待改成指数退避（60→120→240→300s 封顶），连续 8 次后进入
# 30 分钟慢探的 paused 态（页面明确「等人工/等节点恢复」），不再每轮打印。
_NODE_WAIT_BACKOFF_MAX_SECONDS = 300
_NODE_WAIT_PAUSE_AFTER = 8
_NODE_WAIT_PAUSE_SECONDS = 1800
# 同一任务 run_failed 动态的落库冷却（跨会话共享）：节点在「离线」与
# 「disconnected during dispatch」之间来回变时，原因原文去重会永远命中不了，
# 这里按时间窗兜底，最多 10 分钟一条。
_NODE_WAIT_ACTIVITY_COOLDOWN_SECONDS = 600
# 任务已经停在等人/终态时，其会话不得再进入自动重派与节点等待循环
# （2026-11-23）：blocked/in_review 是等人状态，done/cancelled 是终态。
# in_review 保留自动恢复——评审中掉线仍然要能把会话拉回来。
_PAUSED_WORK_TASK_STATUSES = ("blocked", "done", "cancelled")
# 节点等待戳的全部键：派发成功时整体清掉，避免 paused 态在节点恢复后继续压着
# 第一次失败（见 _clear_node_wait）。
_NODE_WAIT_KEYS = (
    "node_wait_until",
    "node_wait_count",
    "node_wait_state",
)

# ── 死轮次看门狗（turn watchdog）───────────────────────────────────
# 「节点说活着但轮次死了」这一态没有任何现有环节收口：恢复 worker 对
# processing 行只 probe 会话句柄（StartNodeSessionRuntime 幂等返回 ok），
# 句柄活着就跳过——而轮次本身可能早已断流（节点侧 agent loop 在收到上游流后
# 执行工具前崩溃/被取消，连 error 帧都没有，TASK-97dd9163 实证：leader 会话
# 卡 processing/running 50 分钟，消息行 delivery_status 卡 running）。
#
# 判据（全部来自 PG，不跨库查 ClickHouse）：processing 会话的在途消息行
# （received/running）,(a) 该会话在 PG 的最新活动（mc_task_events 最新帧，
# runtime 每帧都会经 node_server choke point 落一行）与 (b) 最新网关 LLM 请求
# （request_logs.task_id 有索引）都早于阈值 → 轮次确认死亡。
# 两个信号取**较新者**：长工具（装 APK、真机等待）期间没有 LLM 请求但有帧；
# 纯推理间隙没有帧但有请求。任一新鲜都说明轮次活着。
#
# 收口动作：只动**消息行**（running/received → cancelled，带原因），不动任务
# status——任务本身还挂在活着的 runtime 上，下一条消息照常投递；与用户手动
# cancel（cancel_task_turn 发 cancel 帧）不同，这里没有可发的 cancel（runtime
# 侧轮次早已不存在），纯状态收口。任务行的 processing/running 残留由
# agent_turn 帧自然纠正（下一轮 started→running，或 runtime 空闲时 stage 对齐）。
_WATCHDOG_STALE_SECONDS = 30 * 60


async def _paused_issue_ids(issue_ids: list[str]) -> set[str]:
    """返回处于等人/终态（blocked/done/cancelled/已删）的工作任务 id 集合。

    自动重派只服务于「还在推进的」会话。任务一旦 blocked（等产品拍板）或
    已结束，会话再被节点抖动带着重派，就是纯噪声：每轮一条 run_failed 动态、
    每轮一次节点探测，还可能把 agent 重新叫醒继续说话（TASK-005 实证）。
    查询失败时保守返回空集（不因为闸门查询故障把自动恢复整体停掉）。
    """
    ids = [str(x) for x in issue_ids if x]
    if not ids:
        return set()
    try:
        from db import PostgresClient

        if not PostgresClient.pool:
            return set()
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id::text AS id FROM mc_work_task "
                "WHERE id = ANY($1::uuid[]) "
                "  AND (deleted_at IS NOT NULL OR status = ANY($2::text[]))",
                [uuid.UUID(x) for x in ids],
                list(_PAUSED_WORK_TASK_STATUSES),
            )
        return {str(r["id"]) for r in rows}
    except Exception:  # noqa: BLE001 — 闸门查询失败放行，恢复线的其它兜底仍在
        logger.exception("[task-runtime] paused work-task lookup failed")
        return set()



class TaskRuntimeWorker:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="task-runtime-worker")

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.recover_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[task-runtime] recovery iteration failed")
            try:
                await self.reap_dead_turns()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[task-runtime] turn watchdog iteration failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def recover_pending(self) -> bool:
        """Reconcile storage-state tasks bound to a node, dispatching or re-dispatching.

        Scans two categories together, both with ``node_id`` set:
        - ``pending`` + no session id: never dispatched, or previously cleared.
        - ``processing`` + a session id whose control-plane binding is gone (node
          restart tore it down, node was deleted, etc.). The dispatch helper
          probes the existing handle first; ``NOT_FOUND`` clears it and
          re-dispatches, so these self-heal instead of waiting for the user to
          click retry on every detail page.

        Both go through the same lazy-dispatch helper (per-task lock +
        conditional ``node_session_id`` update), so this is safe to run
        alongside manual start / first-message dispatch.
        """
        client = get_local_node_client()
        if not client.enabled:
            return False
        now = datetime.now(UTC)
        # Fresh dispatching rows are still owned by create_task's background
        # coroutine. Tortoise exclude negates the conjunction, so stale
        # dispatching rows remain candidates and recover after a process crash.
        dispatching_stale_before = now - timedelta(seconds=_DISPATCHING_STALE_SECONDS)
        candidates = await Task.filter(
            status__in=["pending", "processing"], node_id__not_isnull=True
        ).exclude(
            workspace_state="dispatching",
            updated_at__gte=dispatching_stale_before,
        ).order_by("created_at")
        candidates = list(candidates)
        # 等人/终态任务的会话不参与自动重派（2026-11-23）。blocked 的任务由人
        # 回话或改状态来推动；worker 的轮询只该服务「还在跑」的任务。
        paused_issues = await _paused_issue_ids(
            [str(t.issue_id) for t in candidates if getattr(t, "issue_id", None)]
        )
        service = TaskService()
        worked = False
        for task in candidates:
            node_id = (task.node_id or "").strip()
            if not node_id:
                continue
            if getattr(task, "issue_id", None) and str(task.issue_id) in paused_issues:
                continue
            snapshot = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
            retry_at = snapshot.get("dispatch_retry_at")
            if retry_at:
                try:
                    due = datetime.fromisoformat(str(retry_at))
                except ValueError:
                    due = None
                if due is not None and due > now:
                    continue
            # 节点等待戳：离线/升级挂起期间（node_wait_until 未到期）跳过派发，
            # 60s 后复查——既不烧重试预算，也不 15s 一轮硬打节点。
            wait_until = snapshot.get("node_wait_until")
            if wait_until:
                try:
                    due = datetime.fromisoformat(str(wait_until))
                except ValueError:
                    due = None
                if due is not None and due > now:
                    continue
            try:
                await service._dispatch_persisted_task_runtime(task)
                worked = True
                # 派发成功：清掉节点等待的计数/状态，下次再抖从 60s 重新开始
                # （否则 paused 态会一直压着，恢复后第一次失败就进 30 分钟慢探）。
                await self._clear_node_wait(task)
                # Deferred-create compensation: the first turn was persisted
                # (delivery_status='pending') before dispatch; a crash between
                # persist and deliver leaves it orphaned. Deliver it now if the
                # claim state machine still shows it unclaimed — concurrent
                # claimants (create background task, user resend) collapse into
                # one delivery.
                await self._deliver_pending_first_turn(service, task)
            # 节点离线/升级中 → 等待而不是重试（2026-11-21，TASK-018 定案）：
            # 旧的 `_schedule_retry` 路径会消耗自动重试预算并在节点升级窗口里把
            # 预算烧光（13:24 第二次升级正好撞死两次 auto-retry）。UNAVAILABLE
            # 语义改判为「挂起等待」：不计数、不退避上限，60s 后复查；原因已由
            # _mark_dispatch_failed 落 dispatch_error（详情页可见），这里只在
            # 首次进入等待时往任务动态区补一条系统评论（防刷屏去重）。
            except ValueError as exc:
                reason = str(exc)
                if reason == "node_server_unavailable":
                    await self._wait_for_node_back(service, task)
                elif reason == "task_not_startable":
                    continue
                # runtime_dispatch_failed is a permanent rejection: the helper
                # terminalized the task as error with the reason attached, so it
                # falls out of this pending/processing scan next tick. Re-scheduling
                # it here would resurrect it and loop forever.
                # node_required / node_forbidden / task_api_key_unavailable are
                # not transient either; leave the row for the user to see.
            except Exception:
                logger.exception("[task-runtime] recover task {} failed", task.id)
        # 运行期失败（status='error'）的 transient 类自动续 session：与 dispatch
        # 重派共用同一上限（auto_retry_count）与退避档位。全部包在 try 里，
        # 单个任务的重试失败不能把 worker 循环搞挂。
        worked = await self._recover_failed_sessions(service, now) or worked
        return worked

    async def reap_dead_turns(self, service: TaskService | None = None) -> int:
        """Watchdog: close out in-flight message rows whose turn is long dead.

        Covers the state no other path handles: the session handle is alive
        (the recovery worker's probe passes) but the turn itself died without
        emitting any terminal frame — the node-side agent loop crashed between
        the upstream stream and tool execution, or the stream was cancelled
        mid-turn. Nothing then writes a turn/event frame or issues an LLM
        request again, so the message row sticks at ``running`` and the task
        page spins forever (TASK-97dd9163: 50 minutes and counting).

        Liveness signals (both PostgreSQL, both indexed):
        * ``mc_task_events`` latest frame per task — runtime frames land here
          via node_server's choke point regardless of subscribers;
        * ``request_logs`` latest LLM request per task — the gateway writes it
          on every turn.

        A turn is dead only when BOTH are older than ``_WATCHDOG_STALE_SECONDS``
        (freshness of either proves the turn lives: a long tool run has frames
        but no requests; a long model stream has requests and then frames).

        2026-11-20 扩窗：在途集合并入 ``dispatching``（投递已领取但节点/运行时
        从未回 ACK——"投递未确认"形态）。两类收口目标不同：
        * ``received`` / ``running`` → ``cancelled``（轮次静默，收口本轮）；
        * ``dispatching`` → ``failed``（投递未确认；``failed → pending`` 的显式
          重试边仍在，用户重发可重新入队，不像 cancelled 那样只能显式重试）。

        Close-out = mark the in-flight message row terminal with the reason (the
        same transition the user's cancel button drives). The task row is left
        alone: its runtime is alive, the next message delivers normally, and
        ``agent_turn`` frames will realign runtime_stage.
        """
        from db import PostgresClient

        if service is None:
            service = TaskService()
        if not PostgresClient.pool:
            return 0
        try:
            async with PostgresClient.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    WITH in_flight AS (
                        SELECT e.id, e.task_id, e.client_message_id, e.delivery_attempt,
                               e.delivery_status, e.started_at
                        FROM mc_task_events e
                        JOIN mc_tasks t ON t.id = e.task_id
                        WHERE t.status IN ('pending', 'processing')
                          AND t.deleted_at IS NULL
                          AND e.delivery_status IN ('dispatching', 'received', 'running')
                          AND e.client_message_id IS NOT NULL
                    )
                    SELECT i.id::text AS event_id, i.task_id::text AS task_id,
                           i.client_message_id, i.delivery_attempt, i.delivery_status
                    FROM in_flight i
                    -- 重投新生守卫（2026-11-21）：在途重投（恢复 worker 重投
                    -- failed/cancelled 消息）把行重新领取（started_at 刷新、
                    -- attempt 递增），但新轮次产出第一帧/第一次 LLM 请求前的
                    -- ~1s 窗口里，任务级的最新帧/请求时间戳还是**旧轮次**留下
                    -- 的（早超 1800s）——两个旧信号会把刚开跑的新轮判死
                    -- （8ff12e6d 17:45:52 重投 → 17:45:54 被 reap 实证）。
                    -- 本行自己的 started_at 并入两个 COALESCE：领取时刻必然新，
                    -- 刚领取的轮次从领取时刻重新计时。
                    WHERE GREATEST(
                              COALESCE(
                                  (SELECT max(created_at) FROM mc_task_events f
                                    WHERE f.task_id = i.task_id),
                                  to_timestamp(0)
                              ),
                              COALESCE(i.started_at, to_timestamp(0))
                          ) < now() - make_interval(secs => $1)
                      AND COALESCE(
                              (SELECT max(created_at) FROM request_logs r
                                WHERE r.task_id = i.task_id::text),
                              to_timestamp(0)
                          ) < now() - make_interval(secs => $1)
                    LIMIT 20
                    """,
                    _WATCHDOG_STALE_SECONDS,
                )
        except Exception:
            logger.exception("[task-runtime] dead-turn scan failed")
            return 0
        reaped = 0
        for row in rows:
            was = str(row["delivery_status"] or "")
            if was == "dispatching":
                # 投递未确认：节点/运行时从未回 ACK。failed 允许显式重试回 pending，
                # 且语义上不是「用户取消」，与轮次静默区分开。
                target_status = "failed"
                reason = (
                    "看门狗收口：投递未确认超过 {}s（已领取但节点/运行时无 ACK 且无事件帧），"
                    "判定投递已死"
                ).format(int(_WATCHDOG_STALE_SECONDS))
            else:
                target_status = "cancelled"
                reason = (
                    "看门狗收口：轮次静默超过 {}s（无事件帧且无模型请求），判定轮次已死"
                ).format(int(_WATCHDOG_STALE_SECONDS))
            try:
                moved = await service._transition_message_status(
                    __import__("uuid").UUID(row["task_id"]),
                    row["client_message_id"],
                    target_status,
                    delivery_attempt=int(row["delivery_attempt"] or 1),
                    failure_reason=reason,
                )
            except Exception:
                logger.exception(
                    "[task-runtime] dead-turn close-out failed task={} msg={}",
                    row["task_id"], row["client_message_id"],
                )
                continue
            if moved:
                reaped += 1
                # 观感收口（2026-11-19）：死轮次不会再收到 agent_turn 帧，只 cancel
                # 消息行会让任务页「运行中/进行中」永久挂着（两轴：runtime_stage
                # 停 running、status 停 processing）。这里把 runtime_stage 翻回
                # idle（条件更新只动 running，等价于「本轮结束、等待输入」），
                # 前端 task-status 即按 idle 显示「等待输入」。
                #
                # 误杀守卫（2026-11-20）：收口与复位之间用户可能已发了新一轮
                # （新消息行 received/running/dispatching）——此时 runtime_stage
                # 的 running 属于**新轮次**，复位会把新轮显示成「等待输入」。
                # 只在「该会话没有其它在途消息行」时才复位。
                try:
                    if not await self._has_other_inflight(row["task_id"], row["event_id"]):
                        await service._clear_runtime_stage_on_dead_turn(
                            __import__("uuid").UUID(row["task_id"])
                        )
                    else:
                        logger.info(
                            "[task-runtime] skip runtime_stage reset task={} "
                            "(a newer turn is in flight)",
                            row["task_id"],
                        )
                except Exception:  # noqa: BLE001 — 状态收口是观感修复，不炸 watchdog
                    logger.exception(
                        "[task-runtime] dead-turn runtime_stage reset failed task={}",
                        row["task_id"],
                    )
                # 队长可见性（2026-11-20）：子任务的承接会话静默死亡时，子任务行
                # 不进终态 → subtasks_finished 批次判定永不命中，父任务（队长）
                # 永远不知道成员失败了。这里幂等写标记 + 给父任务唤醒链发
                # member_failed 事件。
                await self._notify_member_failed(row["task_id"], target_status, reason)
                logger.warning(
                    "[task-runtime] watchdog reaped dead turn: task={} msg={} was={} -> {} "
                    "(no frames/requests for >{}s)",
                    row["task_id"], row["client_message_id"], was, target_status,
                    int(_WATCHDOG_STALE_SECONDS),
                )
        return reaped

    @staticmethod
    async def _has_other_inflight(task_id: str, exclude_event_id: str) -> bool:
        """该会话是否还有**除被收口行之外**的在途消息（新轮次判据）。

        防误杀：收口→复位之间若用户已发新一轮，新的 user_input 行处于
        received/running/dispatching——复位 runtime_stage 会把新轮次显示成
        「等待输入」。查询异常按「有在途」处理（保守：宁可不复位，也不误伤
        新轮次的观感）。
        """
        from db import PostgresClient

        if not PostgresClient.pool:
            return True
        try:
            async with PostgresClient.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT 1 FROM mc_task_events "
                    "WHERE task_id = $1 AND id <> $2 "
                    "  AND delivery_status IN ('dispatching', 'received', 'running') "
                    "LIMIT 1",
                    __import__("uuid").UUID(task_id),
                    __import__("uuid").UUID(exclude_event_id),
                )
            return row is not None
        except Exception:  # noqa: BLE001 — 保守：查不到按有在途处理
            logger.exception("[task-runtime] in-flight guard query failed task={}", task_id)
            return True

    @staticmethod
    async def _notify_member_failed(
        task_id: str, close_target: str, reason: str
    ) -> None:
        """看门狗收口后：子任务的承接会话死亡 → 标记 + 唤醒父任务承接方。

        映射链：mc_tasks(id=task_id).issue_id → mc_work_task（子任务行）→
        ``parent_task_id`` 非空即子任务 → 父任务。

        采用**最小冲击**方式落状态：不改子任务 status（避免任务状态机出现
        「看门狗专用」非法值 / 与人工流转打架），改在 ``custom_props.dispatch``
        写 ``member_failed`` 标记；该标记同时是幂等闸门——同一子任务只通知一次，
        不会每个死轮次都唤醒队长。

        ``evaluate_and_fire`` 的 ``member_failed`` 事件绕过规则匹配直接按父任务
        assignee 路由（见 service_work_task_wakeup._fire_member_failed）。
        """
        try:
            session_id = __import__("uuid").UUID(task_id)
            session = await Task.get_or_none(id=session_id)
            issue_id = getattr(session, "issue_id", None) if session is not None else None
            if not issue_id:
                return
            from .models_work_task import WorkTask

            sub = await WorkTask.get_or_none(id=issue_id)
            if sub is None or not sub.parent_task_id:
                return
            parent = await WorkTask.get_or_none(id=sub.parent_task_id)
            if parent is None:
                return
            cp = dict(sub.custom_props or {})
            dispatch = cp.get("dispatch")
            dispatch = dict(dispatch) if isinstance(dispatch, dict) else {}
            if dispatch.get("member_failed"):
                return  # 已标记并通知过：幂等
            # 规范失败码 + 尝试次数（2026-11-23）：让队长拿到结构化原因，
            # 不用从自然语言里猜「是网络还是配额」。
            snap = dict(session.config_snapshot or {}) if (session is not None and isinstance(session.config_snapshot, dict)) else {}
            try:
                from .task_failure import classify as _classify_code, retry_attempt_ceiling

                failure_code = str(snap.get("failure_code") or "").strip() or _classify_code(reason)
                max_attempts = retry_attempt_ceiling(failure_code, 2)
            except Exception:  # noqa: BLE001
                failure_code, max_attempts = "", 2
            attempt = int(snap.get("attempt") or snap.get("retry_count") or 0) + 1
            dispatch["member_failed"] = {
                "reason": reason,
                "code": failure_code,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "at": datetime.now(UTC).isoformat(),
                "session_id": task_id,
                "close_target": close_target,
            }
            cp["dispatch"] = dispatch
            await WorkTask.filter(id=sub.id).update(custom_props=cp, updated_at=datetime.now(UTC))
            from .service_work_task_wakeup import evaluate_and_fire

            await evaluate_and_fire(
                parent,
                {
                    "type": "member_failed",
                    "subtask_code": str(sub.code or ""),
                    "subtask_title": str(sub.title or ""),
                    "reason": "静默超时" if close_target == "cancelled" else "投递未确认",
                    "code": failure_code,
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                },
            )
            logger.info(
                "[task-runtime] member_failed recorded sub={} parent={} session={}",
                sub.code, str(parent.id), task_id,
            )
        except Exception:  # noqa: BLE001 — 失败通知是增值路径，不炸 watchdog
            logger.exception("[task-runtime] member_failed notify failed task={}", task_id)

    async def _recover_failed_sessions(self, service: TaskService, now: datetime) -> bool:
        """Scan run-failed (``status='error'``) transient tasks and resume them.

        只有快照分类为 transient 的错误会话参与自动重试（poisoned/agent_error
        一律等人工/手动）。退避读快照里的 ``session_retry_at``（由
        ``retry_failed_task`` 在每次自动重试时按已发生次数盖戳），未到期跳过。
        分类缺失的历史行不碰——保守默认不自动。
        """
        try:
            candidates = await Task.filter(
                status="error", node_id__not_isnull=True, deleted_at__isnull=True
            ).order_by("updated_at")
        except Exception:
            logger.exception("[task-runtime] failed-session scan failed")
            return False
        candidates = list(candidates)
        # 等人/终态任务不做自动续跑（2026-11-23）：blocked 的会话再被拉起来，
        # 只会让已经等在人工裁决的任务继续自说自话。
        paused_issues = await _paused_issue_ids(
            [str(t.issue_id) for t in candidates if getattr(t, "issue_id", None)]
        )
        worked = False
        for task in candidates:
            # 双保险：查询已按 status='error' 过滤，这里再核对一次行上状态，
            # 防止并发改写或脏快照让一个非 error 行被误续。
            if (task.status or "") != "error":
                continue
            if getattr(task, "issue_id", None) and str(task.issue_id) in paused_issues:
                continue
            # dispatch_failed 的 error 行由上面的 dispatch 重派线负责（含退避与
            # 上限），会话续跑线不碰——避免同一行被两条线同时重派。
            if (task.workspace_state or "") == "dispatch_failed":
                continue
            snapshot = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
            reason = str(snapshot.get("dispatch_error") or "")
            failure_class = str(snapshot.get("failure_class") or "").strip()
            if not failure_class:
                # 兜底：无 SSE 订阅者时 node_server/task_finalize 落盘的失败不带
                # 分类（那是另一进程，读不到本模块的常量）。这里对快照里的原因
                # 懒分类一次——但只对显式命中 transient 的文本才补标（分类不明
                # 确仍保守不动），并回写快照，避免每轮重算。
                if _classify_task_failure(reason) != _FAILURE_TRANSIENT:
                    continue
                snapshot["failure_class"] = _FAILURE_TRANSIENT
                task.config_snapshot = snapshot
                try:
                    await Task.filter(id=task.id).update(config_snapshot=snapshot)
                except Exception:
                    logger.exception(
                        "[task-runtime] lazy classify persist for {} failed", task.id
                    )
                failure_class = _FAILURE_TRANSIENT
            if failure_class != _FAILURE_TRANSIENT:
                continue
            retry_at = snapshot.get("session_retry_at")
            if retry_at:
                try:
                    due = datetime.fromisoformat(str(retry_at))
                except ValueError:
                    due = None
                if due is not None and due > now:
                    continue
            try:
                await service.retry_failed_task(
                    str(task.user_id), str(task.id), auto=True
                )
                worked = True
            except ValueError as exc:
                # retry_not_auto_eligible / retry_limit_reached：分类已被
                # _exhaust_auto_retry 改写成 agent_error，下轮不再命中；
                # 其它机器码（task_not_startable 等）留给用户看，不自动兜底。
                if str(exc) not in ("retry_not_auto_eligible", "retry_limit_reached"):
                    logger.info(
                        "[task-runtime] auto session retry for {} refused: {}", task.id, exc
                    )
            except Exception:
                logger.exception("[task-runtime] auto session retry for {} failed", task.id)
        return worked

    async def _wait_for_node_back(self, service: TaskService, task: Task) -> None:
        """节点离线/升级中：挂起等待，不烧自动重试预算（2026-11-21）。

        2026-11-23 加固（TASK-005 实证：一条 blocked 任务被节点抖动放大成
        「每 60s 重派 + 每轮一条动态」的永动机）：

        1. 指数退避：60→120→240→300s 封顶；连续 ``_NODE_WAIT_PAUSE_AFTER``
           次后进入 ``paused``，改为 30 分钟慢探。等待变得可解释，不再无限
           快循环。
        2. 动态落库冷却：同一任务最多每 ``_NODE_WAIT_ACTIVITY_COOLDOWN_SECONDS``
           一条 ``run_failed``——节点在「离线」与「disconnected during
           dispatch」之间切换时，按原因原文去重永远命中不了。
        3. blocked/终态任务根本走不到这里：``recover_pending`` 开头的闸门
           已经把它们的会话整体跳过。
        """
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        reason = str(snapshot.get("dispatch_error") or "") or "节点离线，任务挂起等待恢复"
        count = int(snapshot.get("node_wait_count") or 0) + 1
        if count >= _NODE_WAIT_PAUSE_AFTER:
            delay = _NODE_WAIT_PAUSE_SECONDS
            state = "paused"
        else:
            delay = min(
                _NODE_OFFLINE_RETRY_SECONDS * (2 ** max(count - 1, 0)),
                _NODE_WAIT_BACKOFF_MAX_SECONDS,
            )
            state = "waiting"
        snapshot["node_wait_count"] = count
        snapshot["node_wait_state"] = state
        snapshot["node_wait_until"] = (
            datetime.now(UTC) + timedelta(seconds=delay)
        ).isoformat()
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:  # noqa: BLE001 — 戳写失败下轮重试
            logger.exception("[task-runtime] node wait stamp for {} failed", task.id)
        else:
            task.config_snapshot = snapshot
        # 系统动态：同一任务按时间窗冷却（跨会话共享 issue_id），不再被原因
        # 文本的来回切换击穿去重。
        try:
            issue_id = getattr(task, "issue_id", None)
            if issue_id and await self._node_wait_activity_due(issue_id):
                from .service_task_activity import record_activity as _record_activity

                await _record_activity(
                    task_id=issue_id,
                    action="run_failed",
                    actor_type="system",
                    actor_id="task-node-wait",
                    details={
                        "reason": reason,
                        "state": state,
                        "attempt": count,
                        "retry_in_seconds": delay,
                    },
                )
        except Exception as exc:  # noqa: BLE001 — 动态是增值路径
            logger.debug("[task-runtime] node wait activity for {} skipped: {}", task.id, exc)

        # 等待期轮次收口口径（2026-11-21）：该任务若还有在途消息行（升级杀轮
        # 时来不及落终帧），看门狗会在 30min 后把它们判 cancelled——判死前先
        # 由这里转 failed（可显式重试回 pending），保留重投入口。失败只记日志。
        try:
            await self._close_inflight_as_failed(service, task.id)
        except Exception:  # noqa: BLE001
            logger.exception("[task-runtime] inflight close for {} failed", task.id)

    async def _node_wait_activity_due(self, issue_id) -> bool:
        """任务动态冷却判定：最近 ``cooldown`` 秒内已有 run_failed 则不再落。"""
        from db import PostgresClient

        if not PostgresClient.pool:
            return False
        try:
            async with PostgresClient.pool.acquire() as conn:
                hit = await conn.fetchval(
                    "SELECT 1 FROM mc_work_task_activity "
                    "WHERE task_id = $1 AND action = 'run_failed' "
                    "  AND created_at > now() - make_interval(secs => $2) "
                    "LIMIT 1",
                    uuid.UUID(str(issue_id)),
                    _NODE_WAIT_ACTIVITY_COOLDOWN_SECONDS,
                )
            return hit is None
        except Exception:  # noqa: BLE001 — 冷却查询失败时退回落一条，不吞信息
            return True

    async def _clear_node_wait(self, task: Task) -> None:
        """派发成功：清空节点等待的计数/状态，下次抖动从最长退避重新开始。"""
        snapshot = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
        if not any(k in snapshot for k in _NODE_WAIT_KEYS):
            return
        snapshot = dict(snapshot)
        for key in _NODE_WAIT_KEYS:
            snapshot.pop(key, None)
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:  # noqa: BLE001
            logger.exception("[task-runtime] node wait clear for {} failed", task.id)
        else:
            task.config_snapshot = snapshot

    async def _close_inflight_as_failed(self, service: TaskService, task_id) -> None:
        """把该任务在途消息行收成 failed（可重试），等待期不再挂「运行中」。

        只动 dispatching/received/running 三态，条件更新防并发；失败收口带
        「节点离线等待」原因，用户在详情页看到的是「投递失败（节点离线）·
        可重试」而不是永久空转的运行中。
        """
        from db import PostgresClient

        if not PostgresClient.pool:
            return
        try:
            async with PostgresClient.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT id::text, client_message_id, delivery_attempt, delivery_status
                    FROM mc_task_events
                    WHERE task_id = $1
                      AND delivery_status IN ('dispatching', 'received', 'running')
                      AND client_message_id IS NOT NULL
                    """,
                    task_id,
                )
        except Exception:  # noqa: BLE001
            logger.exception("[task-runtime] inflight scan failed task={}", task_id)
            return
        for r in rows:
            if not r["client_message_id"]:
                continue
            try:
                await service._transition_message_status(
                    uuid.UUID(str(task_id)),
                    str(r["client_message_id"]),
                    "failed",
                    delivery_attempt=int(r["delivery_attempt"] or 1),
                    failure_reason="节点离线/升级中，轮次被中断，任务挂起等待节点恢复（恢复后自动重投）",
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[task-runtime] inflight close failed task={} msg={}",
                    task_id, r["client_message_id"],
                )

    async def _deliver_inflight_after_redispatch(
        self, service: TaskService, task: Task
    ) -> None:
        """重派成功后把在途/被中断的用户消息重新投进新 runtime（缺陷 1 修复）。

        节点升级/断线杀轮后重派，runtime 是空壳——这条补偿把「恢复机器」和
        「递活」合成一步，杜绝「环境重建好了但没人把工作递过去」的空转形态
        （TASK-018：重派后 30min 零帧零请求，最后被看门狗判死）。

        候选集（按 seq 最早优先，一条就够——后续消息等本轮跑完再走正常投递）：
        * ``pending``      —— deferred-create 遗留，原逻辑已覆盖；
        * ``failed``       —— 节点离线/投递未确认被收口的（显式重试语义）；
        * ``cancelled``    —— 看门狗/派发终局收口的（状态机 cancelled→pending
          是合法边，attempt 递增防节点侧 (message-id, attempt) 幂等撞车）。

        每行都走 _claim_message_for_dispatch 的原子领取：pending 领取即投递；
        failed/cancelled 先被状态机转回 pending 再领取——并发投递（worker 与
        用户重发）在这里天然收敛成一投递。全部 best-effort：单条失败不影响
        其余，也不炸 recover 循环。
        """
        content = (task.content or "").strip()
        try:
            rows = await TaskEvent.filter(
                task_id=task.id,
                event_type="user_input",
                delivery_status__in=("pending", "failed", "cancelled"),
                client_message_id__not_isnull=True,
            ).order_by("seq")
        except Exception:  # noqa: BLE001
            logger.exception("[task-runtime] inflight redelivery scan failed {}", task.id)
            return
        node_session_id = (task.node_session_id or "").strip()
        if not node_session_id:
            return
        for row in rows:
            mid = (row.client_message_id or "").strip()
            if not mid:
                continue
            try:
                claim, attempt = await service._claim_message_for_dispatch(task, row)
                if claim != "pending":
                    continue
                # 正文来源：只有当这条消息就是任务的首条派发词（task.content
                # 与该行是同一条，即该会话第一条 user_input 且无独立正文）时才
                # 用 content；其余一律从存储读回原正文——CH 聚合信封 item.text，
                # CH 不可用 fallback PG payload 列。绝不拿任务 content 冒充
                # 用户后续评论（TASK-018 重投形态正是后续评论）。
                body = await self._load_message_body(task.id, mid)
                if not body and content and len(rows) == 1:
                    body = content
                if not body:
                    continue
                await service._deliver_turn(
                    task, node_session_id, body, mid, attempt,
                    _derive_task_title(body),
                )
                logger.info(
                    "[task-runtime] redelivered inflight message task={} msg={} attempt={}",
                    task.id, mid, attempt,
                )
                return  # 一轮一条：本轮开跑后其余消息走正常投递链
            except Exception:  # noqa: BLE001
                logger.exception(
                    "[task-runtime] redeliver message failed task={} msg={}", task.id, mid
                )

    async def _load_message_body(self, task_id, client_message_id: str) -> str:
        """从存储读回一条 user_input 的正文（CH 聚合信封 → PG payload 兜底）。"""
        try:
            from . import task_message_store

            grouped = await task_message_store.fetch_by_logical_ids(
                str(task_id), [client_message_id]
            )
            frames = grouped.get(client_message_id) or []
            if frames:
                envelope = task_message_store.merge_frames(frames)
                item = (envelope or {}).get("item") if isinstance(envelope, dict) else None
                text = str((item or {}).get("text") or "").strip()
                if text:
                    return text
        except Exception:  # noqa: BLE001
            logger.debug("[task-runtime] message body read failed task={} msg={}", task_id, client_message_id)
        # PG payload 兜底（CH 未配置/读取失败的降级形态）
        try:
            row = await TaskEvent.get_or_none(
                task_id=task_id, client_message_id=client_message_id, kind="item"
            )
            payload = row.payload if row is not None else None
            if isinstance(payload, dict):
                item = payload.get("item")
                if isinstance(item, dict):
                    return str(item.get("text") or "").strip()
        except Exception:  # noqa: BLE001
            logger.exception("[task-runtime] payload fallback read failed task={} msg={}", task_id, client_message_id)
        return ""

    async def _deliver_pending_first_turn(self, service: TaskService, task: Task) -> None:
        """Deliver the deferred-create first turn after a (re)dispatch succeeded.

        Only the deferred-create path leaves a durable ``pending`` user_input
        row (normal sends claim → dispatching inside the send lock). The row's
        ``client_message_id`` participates in the same claim state machine as
        manual sends, so this is a no-op when the create background task or the
        user already delivered it.

        2026-11-21 扩展：委托给 _deliver_inflight_after_redispatch——重派成功
        后的补偿不再只认 pending，还覆盖 failed/cancelled（节点升级/断线杀轮
        后的重投），并自动读回正文。纯 pending 单条场景行为不变。
        """
        await self._deliver_inflight_after_redispatch(service, task)

    async def _schedule_retry(self, service: TaskService, task: Task) -> None:
        """Add the backoff stamp to an already-marked retryable failure.

        ``_dispatch_persisted_task_runtime`` has persisted ``dispatch_failed``
        plus the human-readable ``dispatch_error`` (e.g. "node node-1 is
        offline"). This stamps the next-attempt time and counts the automatic
        retry: 首次 dispatch_failed 的重派算第 1 次（60s），第 2 次 300s，之后
        达到 ``AUTO_RETRY_MAX`` 时不再自动——转 agent_error 处理（落 error +
        通知，等人工）。它不能覆盖 helper 写下的真实原因，也不能把 helper
        terminalize 过的任务复活成 pending。
        """
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        reason = str(snapshot.get("dispatch_error") or "")
        auto_count = int(snapshot.get("auto_retry_count") or 0)
        if auto_count >= AUTO_RETRY_MAX:
            # 上限用尽：helper 保留了 dispatch_failed 的现场，这里只改写分类 +
            # 通知。分类改写后 pending 行不再被误判成可无限重派。
            await service._exhaust_auto_retry(task, reason, auto_count)
            return
        snapshot["auto_retry_count"] = auto_count + 1
        delay = AUTO_RETRY_BACKOFF_SECONDS[min(auto_count, len(AUTO_RETRY_BACKOFF_SECONDS) - 1)]
        snapshot["dispatch_retry_at"] = (
            datetime.now(UTC) + timedelta(seconds=delay)
        ).isoformat()
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:
            logger.exception("[task-runtime] persist retry schedule for {} failed", task.id)
        else:
            task.config_snapshot = snapshot


task_runtime_worker = TaskRuntimeWorker()
