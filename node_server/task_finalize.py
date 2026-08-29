"""Server-side terminal-state finalizer for node session results.

When an execution node's session ends it emits a ``NodeSessionResult`` frame
upstream. Historically that frame was only fanned out to any live
``FollowNodeSession`` subscriber's in-memory queue (``registry.deliver_result``)
— so if no frontend SSE client happened to be attached at that instant, the
terminal outcome was **dropped**: ``mc_tasks.status`` stayed ``processing``
forever and the task's MCP principal was never disabled. A session that dies
immediately (e.g. the node's agent runtime is not installed, exit code 1) is
exactly the case with no subscriber, so its status never advanced.

This module closes that gap from the node-control side, independent of any
subscriber. It mirrors the gateway's ``TaskService.task_events`` finalize
(status=finished/error + completed_at + disable principal) but is driven by the
frame arriving, not by a client consuming a stream. Both paths are idempotent —
whichever runs first wins; a later replay is a no-op.

node_server owns only its ``mc_ac_*`` Tortoise models, so — like
``git_proxy`` — the task-domain rows (``mc_tasks``, ``mcp_users``) are reached
via raw SQL over the shared ``db.PostgresClient.pool``. This is a scope-limited
write dependency, consistent with the existing read dependency in git_proxy.
"""
from __future__ import annotations

import json

from loguru import logger

# Task states that are already terminal; a result frame for one of these needs
# no write (idempotent replay / gateway already finalized).
_TERMINAL_STATUSES = frozenset({"finished", "error"})


def _failure_reason(error: str, exit_code: int, stderr_tail: str = "") -> str:
    """Translate a node's raw runtime failure into a cause + a next action.

    Two inputs, in order of usefulness. ``stderr_tail`` is what the provider
    actually printed before dying (a Node.js ``ERR_MODULE_NOT_FOUND`` stack
    naming the missing package, a permission error, …); ``error`` is the node's
    own wrapper, frequently just "exit status 1". So both are matched, and the
    tail wins as the fallback text when nothing is recognized — "exit status 1"
    tells the reader nothing, the stack tells them everything.

    Keep this mapping in sync with the gateway's
    ``task_service._runtime_failure_reason`` — the two run in different packages
    and whichever fires first writes the reason the task page shows.
    """
    text = (error or "").strip()
    tail = (stderr_tail or "").strip()
    lowered = f"{text}\n{tail}".lower()
    runtime_markers = (
        "agent-compose-runtime not found",
        "agent runtime is not usable",
        "node agent runtime",
        "err_module_not_found",
        "cannot find package",
        "cannot find module",
        "node.js is missing",
    )
    if any(marker in lowered for marker in runtime_markers):
        return "节点上的 Agent 运行环境不可用（未安装或依赖缺失），需要管理员在节点管理页升级该节点的运行环境后重新运行任务。"
    # Unrecognized failure: show the real output rather than a generic line. The
    # tail's *end* is kept — a stack trace's root cause is at the bottom.
    if tail:
        detail = tail[-800:]
        return f"运行环境异常退出（退出码 {exit_code}）。节点输出：\n{detail}"
    if text:
        return text[:800]
    return f"运行环境启动后立即退出（退出码 {exit_code}），未返回错误信息。请联系管理员检查该节点的运行环境。"


async def _notify_task_ended(
    *,
    user_id: object,
    task_id: object,
    title: object,
    status: str,
    reason: str,
) -> None:
    """Emit a ``task.ended`` notification into the unified notify domain.

    ``notify_core`` is imported lazily and by module path only. node_server
    deliberately shares no runtime state with the data service, and that module
    was written to honor it: it reaches storage through ``db.PostgresClient``
    (which this process already initializes) rather than Tortoise, so importing
    it here pulls in no ORM app registry and no data-service configuration. The
    outbox row it writes is drained by the data-service worker (the process that
    runs the consume loop), so a restart never loses it.

    Swallows everything — a task's terminal state must never depend on whether a
    chat webhook answered.
    """
    if not user_id:
        return
    try:
        from monkeycode_compat.notify_core import emit_notification

        label = str(title or "").strip() or str(task_id)
        await emit_notification(
            "task.ended",
            params={
                "task_id": str(task_id),
                "task": label,
                "status": status,
                "result": "成功" if status == "finished" else "失败",
                "reason": reason or "",
            },
            owner_type="user",
            owner_id=str(user_id),
            severity="info" if status == "finished" else "warn",
            kind="task",
            source="task_finalize",
            message=f"任务「{label}」已结束：{'成功' if status == 'finished' else '失败'}",
        )
    except Exception:  # noqa: BLE001
        logger.exception("[nodeserver] task.ended notify for {} failed", task_id)


async def finalize_task_for_session(
    session_id: str,
    *,
    success: bool,
    exit_code: int,
    error: str,
    stderr_tail: str = "",
) -> None:
    """Best-effort: persist a task's terminal status from its session result.

    Resolves the owning task via ``mc_tasks.node_session_id`` (the canonical
    task→runtime handle), advances ``status`` to ``finished``/``error`` with
    ``completed_at``, records *why* it failed, and disables the task's MCP
    principal so its grants cannot be reused after the task ends. Never
    raises: a failure here must not disturb the upstream frame loop — the
    gateway's SSE path remains a second chance.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return
    try:
        from db import PostgresClient

        if PostgresClient.pool is None:
            return
        new_status = "finished" if success and exit_code == 0 else "error"
        reason = (
            ""
            if new_status == "finished"
            else _failure_reason(error, exit_code, stderr_tail)
        )
        async with PostgresClient.pool.acquire() as conn:
            # Conditional single-statement transition: only a live, non-terminal,
            # non-deleted task bound to THIS handle flips. RETURNING tells us
            # whether we won (so the principal disable runs once) and yields the
            # principal id in the same round-trip. On failure the human-readable
            # reason is folded into the snapshot the task page already renders
            # (dispatch_error), so the UI can state the cause, not just the outcome.
            if reason:
                row = await conn.fetchrow(
                    "UPDATE mc_tasks SET status=$2, completed_at=now(), updated_at=now(), "
                    # mc_tasks.config_snapshot is ``json``, not ``jsonb``, and
                    # ``json`` has no ``||`` operator — merging directly raised
                    # "could not convert type jsonb to json" and made every
                    # failure-reason write silently fail. Cast to jsonb to merge,
                    # then back to json to match the column type.
                    "config_snapshot = ((COALESCE(config_snapshot::jsonb, '{}'::jsonb) || $3::jsonb))::json "
                    "WHERE node_session_id=$1 AND deleted_at IS NULL "
                    "AND status NOT IN ('finished','error') "
                    "RETURNING id, mcp_user_id, user_id, title",
                    session_id,
                    new_status,
                    json.dumps({"dispatch_error": reason}),
                )
            else:
                row = await conn.fetchrow(
                    "UPDATE mc_tasks SET status=$2, completed_at=now(), updated_at=now() "
                    "WHERE node_session_id=$1 AND deleted_at IS NULL "
                    "AND status NOT IN ('finished','error') "
                    "RETURNING id, mcp_user_id, user_id, title",
                    session_id,
                    new_status,
                )
            if row is None:
                return  # unknown handle, already terminal, or deleted — nothing to do
            principal_id = row["mcp_user_id"]
            if principal_id:
                await conn.execute(
                    "UPDATE mcp_users SET enabled=false, updated_at=now() WHERE id=$1",
                    int(principal_id),
                )
        logger.info(
            "[nodeserver] finalized task for session {} -> {} (exit={}, success={})",
            session_id, new_status, exit_code, success,
        )
        # Only the winner of the conditional transition notifies, so a replayed
        # frame or the gateway's SSE path cannot double-send. Fired after the
        # connection is released and awaited here rather than backgrounded: this
        # coroutine is not on a request path, and awaiting keeps the send from
        # being cut short if the frame loop's task group unwinds.
        await _notify_task_ended(
            user_id=row["user_id"],
            task_id=row["id"],
            title=row["title"],
            status=new_status,
            reason=reason,
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "[nodeserver] finalize task for session {} failed", session_id or "<unknown>"
        )
