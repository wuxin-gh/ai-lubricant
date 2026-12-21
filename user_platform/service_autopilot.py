"""智能体自动化（Autopilot）服务 —— 触发器点火 → 把说明书交给智能体。

与工作流自动化（``agent_service_v2.workflow_*``）解耦：本域只管「自动化本体 →
触发器 → 运行记录 → 落出的任务/会话」。真正「交给智能体」的两条路都复用现成
能力：

* ``create_issue`` —— ``work_task_service.create(status="todo", assignee=agent)``，
  靠任务生命周期（``system:work-task-lifecycle``）派发会话把人话交到智能体手上；
* ``run_only``     —— ``agent_dispatch.start_agent_brief`` 直接给智能体起一轮会话。

调度：``autopilot_scheduler`` 每 ``AUTOPILOT_TICK_SECONDS`` 调 ``pump_due``（扫描
到期 schedule 触发器点火 + 排队泵补跑）+ ``reconcile_runs``（按落出任务/会话的终态
收口运行记录）。

时区口径：cron 在触发器声明的 ``timezone`` 里求值；``next_run_at`` 落库/比较统一 **aware UTC**（见 ``_utcnow`` 的说明）。
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from .models_autopilot import (
    AUTOPILOT_ACTIVE_RUN_STATUSES,
    AUTOPILOT_CONCURRENCY_POLICIES,
    AUTOPILOT_EXECUTION_MODES,
    AUTOPILOT_RUN_SOURCES,
    AUTOPILOT_STATUSES,
    AUTOPILOT_TRIGGER_KINDS,
    Autopilot,
    AutopilotRun,
    AutopilotTrigger,
)

__all__ = ["AutopilotError", "AutopilotService", "autopilot_service", "render_issue_title"]


class AutopilotError(Exception):
    """自动化域基础异常。``code`` 供 route/方法层映射 HTTP 语义（如 not_found）。"""

    def __init__(self, message: str, code: str = "autopilot_error") -> None:
        super().__init__(message)
        self.code = code


def _utcnow() -> datetime:
    """当前 UTC（**带时区**）。

    为什么要带时区：asyncpg 对 naive datetime 写 timestamptz 列会按客户端本地
    时区解释（见 node_server/store.py ``_now`` 的说明），naive「UTC 墙钟」在
    Asia/Shanghai 部署会整体错 8 小时，定时到点比较随之失真。带时区写入绝对
    时刻永远正确，读回值（Tortoise use_tz=False 给 naive UTC）由 ``_iso`` 补 Z。
    """
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _cron_next(expr: str, tz_name: str | None) -> datetime | None:
    """cron 表达式的下一次点火时间（aware UTC）；不可解析/一次性 → None。"""
    try:
        from apscheduler.triggers.cron import CronTrigger
    except Exception:  # noqa: BLE001 — 无 apscheduler 环境按不可调度处理
        return None
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:  # noqa: BLE001 — 非法时区回落 UTC
        tz = timezone.utc
    try:
        trig = CronTrigger.from_crontab(expr, timezone=tz)
    except Exception:  # noqa: BLE001
        return None
    now = datetime.now(timezone.utc)
    nxt = trig.get_next_fire_time(None, now)
    if nxt is None:
        return None
    return nxt.astimezone(timezone.utc)


def render_issue_title(template: str | None, autopilot_title: str, *, now: datetime | None = None) -> str:
    """任务标题模板 → 实际标题。

    占位符：``{{date}}``（YYYY-MM-DD）、``{{datetime}}``（YYYY-MM-DD HH:MM）、
    ``{{title}}``（自动化标题）。缺省直接用自动化标题。
    """
    if not template or not template.strip():
        return autopilot_title
    now = now or datetime.now()
    out = template
    out = out.replace("{{date}}", now.strftime("%Y-%m-%d"))
    out = out.replace("{{datetime}}", now.strftime("%Y-%m-%d %H:%M"))
    out = out.replace("{{title}}", autopilot_title)
    return out.strip() or autopilot_title


def _trigger_dict(t: AutopilotTrigger) -> dict[str, Any]:
    return {
        "id": str(t.id),
        "kind": t.kind,
        "enabled": bool(t.enabled),
        "cron_expression": t.cron_expression,
        "timezone": t.timezone,
        "next_run_at": _iso(t.next_run_at),
        "webhook_token": t.webhook_token,
        "label": t.label,
        "last_fired_at": _iso(t.last_fired_at),
        "updated_at": _iso(t.updated_at),
    }


def _run_dict(r: AutopilotRun) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "autopilot_id": str(r.autopilot_id),
        "trigger_id": str(r.trigger_id) if r.trigger_id else None,
        "source": r.source,
        "status": r.status,
        "issue_id": str(r.issue_id) if r.issue_id else None,
        "session_id": r.session_id,
        "triggered_at": _iso(r.triggered_at),
        "completed_at": _iso(r.completed_at),
        "failure_reason": r.failure_reason,
        "trigger_payload": r.trigger_payload,
        "result": r.result,
    }


async def _autopilot_row(user_id: str, autopilot_id: str) -> Autopilot:
    row = await Autopilot.get_or_none(id=uuid.UUID(autopilot_id), user_id=uuid.UUID(user_id))
    if row is None:
        raise AutopilotError("自动化不存在或不属于当前用户", code="not_found")
    return row


class AutopilotService:
    # ────────────────────────────────────────────────────────────────────
    # CRUD
    # ────────────────────────────────────────────────────────────────────

    async def create(
        self,
        *,
        user_id: str,
        title: str,
        description: str | None,
        assignee_type: str,
        assignee_id: str,
        project_id: str | None = None,
        priority: int = 2,
        execution_mode: str = "create_issue",
        concurrency_policy: str = "skip",
        issue_title_template: str | None = None,
        status: str = "active",
        triggers: list[dict[str, Any]] | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        if not title or not title.strip():
            raise AutopilotError("标题不能为空")
        if assignee_type not in ("agent", "squad"):
            raise AutopilotError(f"assignee_type 必须是 agent/squad")
        if not assignee_id or not str(assignee_id).strip():
            raise AutopilotError("必须指派一个智能体（assignee_id）")
        if execution_mode not in AUTOPILOT_EXECUTION_MODES:
            raise AutopilotError(f"execution_mode 必须是 {AUTOPILOT_EXECUTION_MODES}")
        if concurrency_policy not in AUTOPILOT_CONCURRENCY_POLICIES:
            raise AutopilotError(f"concurrency_policy 必须是 {AUTOPILOT_CONCURRENCY_POLICIES}")
        if status not in AUTOPILOT_STATUSES:
            raise AutopilotError(f"status 必须是 {AUTOPILOT_STATUSES}")

        # 触发器先整体校验再落库：坏的 cron 若被静默忽略，用户会看到「已保存」
        # 但实际没有定时（多 tab 编辑/模板带入都可能带出坏表达式）。
        for raw in triggers or []:
            self._validate_trigger(raw)

        uid = uuid.UUID(user_id)
        ap = await Autopilot.create(
            id=uuid.uuid4(),
            user_id=uid,
            project_id=uuid.UUID(project_id) if project_id else None,
            title=title.strip(),
            description=description,
            assignee_type=assignee_type,
            assignee_id=str(assignee_id),
            priority=priority,
            status=status,
            execution_mode=execution_mode,
            issue_title_template=issue_title_template,
            concurrency_policy=concurrency_policy,
            created_by=uuid.UUID(created_by) if created_by else uid,
        )
        made: list[dict[str, Any]] = []
        for raw in triggers or []:
            tr = await self._create_trigger(ap, raw)
            made.append(_trigger_dict(tr))
        return await self._ap_dict(ap, extra_triggers=made)

    def _validate_trigger(self, raw: dict[str, Any]) -> None:
        """校验一条触发器配置（建/改共用；不落库）。"""
        kind = str(raw.get("kind") or "schedule")
        if kind not in AUTOPILOT_TRIGGER_KINDS:
            raise AutopilotError(f"触发器 kind 必须是 {AUTOPILOT_TRIGGER_KINDS}")
        if kind != "schedule":
            return
        cron = raw.get("cron_expression")
        if not cron:
            raise AutopilotError("schedule 触发器必须带 cron_expression")
        if bool(raw.get("enabled", True)) and _cron_next(str(cron), str(raw.get("timezone") or "UTC")) is None:
            raise AutopilotError(f"无法解析 cron 表达式：{cron}")

    async def _create_trigger(self, ap: Autopilot, raw: dict[str, Any]) -> AutopilotTrigger:
        kind = str(raw.get("kind") or "schedule")
        if kind not in AUTOPILOT_TRIGGER_KINDS:
            raise AutopilotError(f"触发器 kind 必须是 {AUTOPILOT_TRIGGER_KINDS}")
        enabled = bool(raw.get("enabled", True))
        cron = raw.get("cron_expression")
        tz = str(raw.get("timezone") or "UTC")
        if kind == "schedule":
            if not cron:
                raise AutopilotError("schedule 触发器必须带 cron_expression")
            nxt = _cron_next(str(cron), tz)
            if nxt is None and enabled:
                raise AutopilotError(f"无法解析 cron 表达式：{cron}")
        else:
            cron = None
            nxt = None
        return await AutopilotTrigger.create(
            id=uuid.uuid4(),
            autopilot_id=ap.id,
            kind=kind,
            enabled=enabled,
            cron_expression=cron,
            timezone=tz,
            next_run_at=nxt,
            webhook_token=secrets.token_urlsafe(24) if kind in ("webhook", "api") else None,
            label=raw.get("label"),
        )

    async def update(self, *, user_id: str, autopilot_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        ap = await _autopilot_row(user_id, autopilot_id)
        allowed = {
            "title": None,
            "description": None,
            "assignee_type": None,
            "assignee_id": None,
            "project_id": None,
            "priority": None,
            "execution_mode": None,
            "concurrency_policy": None,
            "issue_title_template": None,
        }
        updates: dict[str, Any] = {}
        for key in allowed:
            if key not in fields:
                continue
            value = fields[key]
            if key == "title" and not (value and str(value).strip()):
                raise AutopilotError("标题不能为空")
            if key == "assignee_type" and value not in ("agent", "squad", None):
                raise AutopilotError("assignee_type 必须是 agent/squad")
            if key == "execution_mode" and value not in AUTOPILOT_EXECUTION_MODES:
                raise AutopilotError(f"execution_mode 必须是 {AUTOPILOT_EXECUTION_MODES}")
            if key == "concurrency_policy" and value not in AUTOPILOT_CONCURRENCY_POLICIES:
                raise AutopilotError(f"concurrency_policy 必须是 {AUTOPILOT_CONCURRENCY_POLICIES}")
            if key == "project_id":
                updates["project_id"] = uuid.UUID(str(value)) if value else None
            elif key == "title":
                updates["title"] = str(value).strip()
            elif key == "assignee_id":
                updates["assignee_id"] = str(value)
            elif value is None:
                updates[key] = None
            else:
                updates[key] = value
        if updates:
            updates["updated_at"] = _utcnow()
            await Autopilot.filter(id=ap.id).update(**updates)
            await ap.refresh_from_db()
        return await self._ap_dict(ap)

    async def set_status(self, *, user_id: str, autopilot_id: str, status: str) -> dict[str, Any]:
        if status not in AUTOPILOT_STATUSES:
            raise AutopilotError(f"status 必须是 {AUTOPILOT_STATUSES}")
        ap = await _autopilot_row(user_id, autopilot_id)
        await Autopilot.filter(id=ap.id).update(status=status, updated_at=_utcnow())
        await ap.refresh_from_db()
        # 恢复调度：重算 schedule 触发器的 next_run_at（暂停期间 next_run_at 停在过去）。
        if status == "active":
            await self._reschedule(ap)
        return await self._ap_dict(ap)

    async def delete(self, *, user_id: str, autopilot_id: str) -> bool:
        ap = await _autopilot_row(user_id, autopilot_id)
        await AutopilotRun.filter(autopilot_id=ap.id).delete()
        await AutopilotTrigger.filter(autopilot_id=ap.id).delete()
        await ap.delete()
        return True

    async def _reschedule(self, ap: Autopilot) -> None:
        trs = await AutopilotTrigger.filter(autopilot_id=ap.id, kind="schedule", enabled=True)
        for tr in trs:
            await AutopilotTrigger.filter(id=tr.id).update(
                next_run_at=_cron_next(tr.cron_expression or "", tr.timezone),
                updated_at=_utcnow(),
            )

    # ────────────────────────────────────────────────────────────────────
    # 触发器 CRUD
    # ────────────────────────────────────────────────────────────────────

    async def add_trigger(self, *, user_id: str, autopilot_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        ap = await _autopilot_row(user_id, autopilot_id)
        tr = await self._create_trigger(ap, raw)
        return _trigger_dict(tr)

    async def update_trigger(self, *, user_id: str, autopilot_id: str, trigger_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        ap = await _autopilot_row(user_id, autopilot_id)
        tr = await AutopilotTrigger.get_or_none(id=uuid.UUID(trigger_id), autopilot_id=ap.id)
        if tr is None:
            raise AutopilotError("触发器不存在", code="not_found")
        updates: dict[str, Any] = {"updated_at": _utcnow()}
        if "enabled" in raw:
            updates["enabled"] = bool(raw["enabled"])
        if "label" in raw:
            updates["label"] = raw["label"]
        if "cron_expression" in raw:
            updates["cron_expression"] = raw["cron_expression"] or None
        if "timezone" in raw:
            updates["timezone"] = str(raw["timezone"] or "UTC")
        if "kind" in raw and raw["kind"] != tr.kind:
            raise AutopilotError("不能改变已存在触发器的 kind（请删除后新建）")
        if tr.kind == "schedule":
            cron = updates.get("cron_expression", tr.cron_expression)
            tz = updates.get("timezone", tr.timezone)
            nxt = _cron_next(cron or "", tz)
            if nxt is None and updates.get("enabled", tr.enabled):
                raise AutopilotError(f"无法解析 cron 表达式：{cron}")
            updates["next_run_at"] = nxt
        await AutopilotTrigger.filter(id=tr.id).update(**updates)
        await tr.refresh_from_db()
        return _trigger_dict(tr)

    async def delete_trigger(self, *, user_id: str, autopilot_id: str, trigger_id: str) -> bool:
        ap = await _autopilot_row(user_id, autopilot_id)
        tr = await AutopilotTrigger.get_or_none(id=uuid.UUID(trigger_id), autopilot_id=ap.id)
        if tr is None:
            raise AutopilotError("触发器不存在", code="not_found")
        await tr.delete()
        return True

    # ────────────────────────────────────────────────────────────────────
    # 点火（fire）
    # ────────────────────────────────────────────────────────────────────

    async def run_now(self, *, user_id: str, autopilot_id: str) -> dict[str, Any]:
        ap = await _autopilot_row(user_id, autopilot_id)
        return await self._fire(ap, source="manual", trigger_id=None, payload=None)

    async def fire_for_trigger(self, autopilot_id: str, trigger_id: str, *, payload: Any = None) -> dict[str, Any]:
        """调度器用：按触发器点火（不做 user 归属校验，直接按 id）。"""
        ap = await Autopilot.get_or_none(id=uuid.UUID(autopilot_id))
        if ap is None:
            raise AutopilotError("自动化不存在", code="not_found")
        return await self._fire(ap, source="schedule", trigger_id=trigger_id, payload=payload)

    async def fire_webhook(self, token: str, *, payload: Any = None) -> dict[str, Any]:
        """Webhook 公开面：token → 触发器 → 点火。未命中/被停用 → 404。"""
        tr = await AutopilotTrigger.get_or_none(webhook_token=token, kind__in=("webhook", "api"))
        if tr is None:
            raise AutopilotError("webhook 不存在或令牌无效", code="not_found")
        if not tr.enabled:
            raise AutopilotError("webhook 已停用", code="disabled")
        ap = await Autopilot.get_or_none(id=tr.autopilot_id)
        if ap is None:
            raise AutopilotError("自动化不存在", code="not_found")
        return await self._fire(ap, source="webhook", trigger_id=str(tr.id), payload=payload)

    async def _fire(
        self,
        ap: Autopilot,
        *,
        source: str,
        trigger_id: str | None,
        payload: Any,
    ) -> dict[str, Any]:
        """核心点火：记录运行 → 并发判定 → 落任务/起会话。

        返回运行记录 dict。并发策略：
        * ``skip``    —— 有在途运行 → 记 skipped。
        * ``queue``   —— 有在途运行 → 记 pending，等 pump_due 补跑。
        * ``replace`` —— 撤销在途运行（取消其为过期的任务），立刻跑新的。
        """
        run = await AutopilotRun.create(
            id=uuid.uuid4(),
            autopilot_id=ap.id,
            trigger_id=uuid.UUID(trigger_id) if trigger_id else None,
            source=source if source in AUTOPILOT_RUN_SOURCES else "manual",
            status="pending",
            trigger_payload=payload if payload is not None else None,
        )
        # 触发器 last_fired_at 落账（best-effort）。
        if trigger_id:
            await AutopilotTrigger.filter(id=uuid.UUID(trigger_id)).update(
                last_fired_at=_utcnow(), updated_at=_utcnow()
            )

        # 暂停态：手动运行放行，其余来源直接跳过。
        if ap.status != "active" and source != "manual":
            await self._mark_terminal(run, "skipped", reason="自动化已暂停")
            await self._touch_last_run(ap)
            return _run_dict(await AutopilotRun.get(id=run.id))

        has_active = await AutopilotRun.filter(
            autopilot_id=ap.id, status__in=list(AUTOPILOT_ACTIVE_RUN_STATUSES)
        ).exists()
        if has_active and source != "manual":
            policy = ap.concurrency_policy
            if policy == "skip":
                await self._mark_terminal(run, "skipped", reason="上一次运行尚未收口（并发策略 skip）")
                await self._touch_last_run(ap)
                return _run_dict(await AutopilotRun.get(id=run.id))
            if policy == "queue":
                # 留 pending，pump_due 在上一次收口后补跑。
                await self._touch_last_run(ap)
                return _run_dict(run)
            if policy == "replace":
                await self._cancel_active(ap)

        try:
            await self._execute(ap, run)
        except AutopilotError as exc:
            await self._mark_terminal(run, "failed", reason=str(exc))
        except Exception as exc:  # noqa: BLE001 — 点火失败必须落 failed，不抛穿调度器
            logger.exception("[autopilot] fire {} failed", ap.id)
            await self._mark_terminal(run, "failed", reason=f"执行失败：{exc}")
        await self._touch_last_run(ap)
        return _run_dict(await AutopilotRun.get(id=run.id))

    async def _touch_last_run(self, ap: Autopilot) -> None:
        await Autopilot.filter(id=ap.id).update(last_run_at=_utcnow(), updated_at=_utcnow())

    async def _mark_terminal(self, run: AutopilotRun, status: str, *, reason: str | None = None) -> None:
        await AutopilotRun.filter(id=run.id).update(
            status=status,
            completed_at=_utcnow(),
            failure_reason=reason,
        )

    async def _cancel_active(self, ap: Autopilot) -> None:
        """replace：撤销在途运行。create_issue 的落出任务转 cancelled；run_only 会话
        不强行杀（没有干净的取消接口），只把运行记录收口成 cancelled。"""
        runs = await AutopilotRun.filter(
            autopilot_id=ap.id, status__in=list(AUTOPILOT_ACTIVE_RUN_STATUSES)
        )
        from .models_work_task import TERMINAL_STATUSES, WorkTask
        from .service_work_task import work_task_service

        for r in runs:
            await AutopilotRun.filter(id=r.id).update(
                status="cancelled", completed_at=_utcnow(),
                failure_reason="被新的运行替换（并发策略 replace）",
            )
            if r.issue_id:
                task = await WorkTask.get_or_none(id=r.issue_id)
                if task is not None and task.status not in TERMINAL_STATUSES:
                    try:
                        await work_task_service.transition(
                            user_id=str(ap.user_id),
                            task_id=str(r.issue_id),
                            to_status="cancelled",
                            reason="被新的自动化运行替换",
                        )
                    except Exception as exc:  # noqa: BLE001 — 取消失败不阻断新运行
                        logger.warning("[autopilot] replace cancel task {} failed: {}",
                                       r.issue_id, exc)

    async def _preflight_agent(self, ap: Autopilot) -> None:
        """点火前确认智能体可用（对齐 multica 的「不给离线 agent 入队」）。

        agent 行不存在 / 已禁用 / 没绑运行环境 → 抛 AutopilotError，运行落 failed
        并写明原因，避免落一条注定派发失败的任务。查库不可用（pool 未起）时跳过
        检查，让下游派发链路自己报错。
        """
        if ap.assignee_type != "agent":
            return
        try:
            from db import PostgresClient

            if not PostgresClient.pool:  # 查库不可用（独立脚本/测试）→ 不阻断点火
                return
            from .service_work_task import _resolve_agent_runtime

            row = await _resolve_agent_runtime(int(ap.assignee_id))
        except Exception:  # noqa: BLE001 — 查库不可用不阻断点火
            return
        if row is None:
            raise AutopilotError(f"指派智能体 #{ap.assignee_id} 不存在")
        if not row.get("enabled", True):
            raise AutopilotError(f"指派智能体 #{ap.assignee_id} 已禁用")
        if not str(row.get("env_id") or ""):
            raise AutopilotError(f"指派智能体 #{ap.assignee_id} 未绑定运行环境")

    async def _execute(self, ap: Autopilot, run: AutopilotRun) -> None:
        """把说明书交给智能体（按 execution_mode 分流）。"""
        await self._preflight_agent(ap)
        now = _utcnow()
        title = render_issue_title(ap.issue_title_template, ap.title, now=datetime.now())

        if ap.execution_mode == "run_only":
            if ap.assignee_type != "agent":
                raise AutopilotError("run_only 模式仅支持指派给智能体（agent）")
            from .agent_dispatch import start_agent_brief

            brief = await start_agent_brief(
                agent_id=int(ap.assignee_id),
                owner_user_id=str(ap.user_id),
                content=ap.description or "",
                title=title,
                extra={"autopilot_run_id": str(run.id), "autopilot_id": str(ap.id)},
            )
            await AutopilotRun.filter(id=run.id).update(
                status="running", session_id=str(brief.get("session_id") or ""),
            )
            return

        # create_issue：建任务指派给 assignee。todo + agent → 生命周期自动派发会话。
        from .service_work_task import work_task_service

        task = await work_task_service.create(
            user_id=str(ap.user_id),
            title=title,
            description=ap.description,
            project_id=str(ap.project_id) if ap.project_id else None,
            priority=ap.priority,
            assignee_type=ap.assignee_type,
            assignee_id=ap.assignee_id,
            status="todo",
            created_by=str(ap.created_by),
            custom_props={"automation": {"kind": "autopilot", "id": str(ap.id), "run_id": str(run.id)}},
        )
        await AutopilotRun.filter(id=run.id).update(
            status="issue_created",
            issue_id=uuid.UUID(task["id"]),
            result={"task_code": task.get("code"), "task_status": task.get("status")},
        )

    # ────────────────────────────────────────────────────────────────────
    # 查询
    # ────────────────────────────────────────────────────────────────────

    async def _triggers(self, ap_id: uuid.UUID) -> list[dict[str, Any]]:
        rows = await AutopilotTrigger.filter(autopilot_id=ap_id).order_by("created_at")
        return [_trigger_dict(t) for t in rows]

    async def _ap_dict(self, ap: Autopilot, *, extra_triggers: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        triggers = extra_triggers if extra_triggers is not None else await self._triggers(ap.id)
        # 下次运行 = 最早未点火 schedule 触发器的 next_run_at。
        next_at: datetime | None = None
        for t in triggers:
            if t["kind"] != "schedule" or not t["enabled"] or not t["next_run_at"]:
                continue
            ts = datetime.fromisoformat(t["next_run_at"])
            if next_at is None or ts < next_at:
                next_at = ts
        return {
            "id": str(ap.id),
            "user_id": str(ap.user_id),
            "project_id": str(ap.project_id) if ap.project_id else None,
            "title": ap.title,
            "description": ap.description,
            "assignee_type": ap.assignee_type,
            "assignee_id": ap.assignee_id,
            "priority": ap.priority,
            "status": ap.status,
            "execution_mode": ap.execution_mode,
            "issue_title_template": ap.issue_title_template,
            "concurrency_policy": ap.concurrency_policy,
            "created_by": str(ap.created_by),
            "last_run_at": _iso(ap.last_run_at),
            "next_run_at": _iso(next_at),
            "created_at": _iso(ap.created_at),
            "updated_at": _iso(ap.updated_at),
            "trigger_kinds": sorted({t["kind"] for t in triggers}),
            "triggers": triggers,
        }

    async def list(self, *, user_id: str, project_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        qs = Autopilot.filter(user_id=uuid.UUID(user_id))
        if project_id:
            qs = qs.filter(project_id=uuid.UUID(project_id))
        if status:
            qs = qs.filter(status=status)
        rows = await qs.order_by("-created_at")
        items = []
        for ap in rows:
            d = await self._ap_dict(ap)
            items.append(d)
        # 上次运行状态（列表小点用）。
        for d in items:
            last = await AutopilotRun.filter(autopilot_id=uuid.UUID(d["id"])).order_by("-created_at").first()
            d["last_run_status"] = last.status if last else None
        return {"items": items}

    async def get(self, *, user_id: str, autopilot_id: str) -> dict[str, Any]:
        ap = await _autopilot_row(user_id, autopilot_id)
        d = await self._ap_dict(ap)
        last = await AutopilotRun.filter(autopilot_id=ap.id).order_by("-created_at").first()
        d["last_run_status"] = last.status if last else None
        d["runs"] = await self._runs(ap.id, limit=20, offset=0)
        return d

    async def _runs(self, ap_id: uuid.UUID, *, limit: int, offset: int) -> list[dict[str, Any]]:
        rows = await AutopilotRun.filter(autopilot_id=ap_id).order_by("-created_at").limit(limit).offset(offset)
        return [_run_dict(r) for r in rows]

    async def list_runs(self, *, user_id: str, autopilot_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        ap = await _autopilot_row(user_id, autopilot_id)
        items = await self._runs(ap.id, limit=min(limit, 200), offset=offset)
        return {"items": items}

    # ────────────────────────────────────────────────────────────────────
    # 调度（pump）与收口（reconcile）
    # ────────────────────────────────────────────────────────────────────

    async def pump_due(self, *, limit: int = 50) -> int:
        """扫描到期 schedule 触发器 + 排队泵。返回处理件数。"""
        count = 0
        # 排队泵：有 pending 运行且无在途运行的自定化，补跑最老一条 pending。
        pendings = await AutopilotRun.filter(status="pending").order_by("created_at").limit(limit)
        for run in pendings:
            ap = await Autopilot.get_or_none(id=run.autopilot_id)
            if ap is None:
                await self._mark_terminal(run, "failed", reason="自动化已被删除")
                continue
            if ap.status != "active":
                await self._mark_terminal(run, "skipped", reason="自动化已暂停（排队运行丢弃）")
                continue
            in_flight = await AutopilotRun.filter(
                autopilot_id=ap.id, status__in=list(AUTOPILOT_ACTIVE_RUN_STATUSES)
            ).exists()
            if in_flight:
                continue
            try:
                await self._execute(ap, run)
                count += 1
            except AutopilotError as exc:
                await self._mark_terminal(run, "failed", reason=str(exc))
            except Exception:  # noqa: BLE001
                logger.exception("[autopilot] queue pump run {} failed", run.id)
                await self._mark_terminal(run, "failed", reason="执行失败")
        # schedule 到期：now >= next_run_at。点火前先推进 next_run_at，避免重复点火。
        now = _utcnow()
        due = await AutopilotTrigger.filter(
            kind="schedule", enabled=True, next_run_at__lte=now
        ).limit(limit)
        for tr in due:
            # 先推进（同 ignition 前落账），保证本题只火一次。
            await AutopilotTrigger.filter(id=tr.id).update(
                next_run_at=_cron_next(tr.cron_expression or "", tr.timezone),
                updated_at=_utcnow(),
            )
            ap = await Autopilot.get_or_none(id=tr.autopilot_id)
            if ap is None or ap.status != "active":
                continue
            try:
                await self.fire_for_trigger(str(ap.id), str(tr.id))
                count += 1
            except Exception:  # noqa: BLE001
                logger.exception("[autopilot] schedule fire {} failed", tr.id)
        return count

    async def reconcile_runs(self, *, limit: int = 200) -> int:
        """按落出任务/会话的终态收口在途运行（issue_created / running）。"""
        from .models_work_task import TERMINAL_STATUSES, WorkTask

        updated = 0
        runs = await AutopilotRun.filter(
            status__in=list(AUTOPILOT_ACTIVE_RUN_STATUSES)
        ).order_by("-created_at").limit(limit)
        for run in runs:
            if run.issue_id:
                task = await WorkTask.get_or_none(id=run.issue_id)
                if task is None:
                    await self._mark_terminal(run, "failed", reason="落出的任务已被删除")
                    updated += 1
                    continue
                if task.deleted_at:
                    await self._mark_terminal(run, "failed", reason="落出的任务已归档")
                    updated += 1
                    continue
                new_status: str | None = None
                if task.status == "done":
                    new_status = "completed"
                elif task.status == "cancelled":
                    new_status = "cancelled"
                elif task.status in ("in_progress", "in_review", "blocked"):
                    new_status = "running"
                else:  # todo / backlog —— 还在派发或等人
                    new_status = "issue_created"
                if new_status != run.status:
                    await AutopilotRun.filter(id=run.id).update(
                        status=new_status,
                        completed_at=_utcnow() if new_status in ("completed", "cancelled") else run.completed_at,
                        result={"task_code": task.code, "task_status": task.status},
                    )
                    updated += 1
            elif run.session_id:
                new_status = await self._session_terminal_status(str(run.session_id))
                if new_status:
                    await AutopilotRun.filter(id=run.id).update(
                        status=new_status,
                        completed_at=_utcnow(),
                    )
                    updated += 1
        return updated

    async def _session_terminal_status(self, session_id: str) -> str | None:
        """会话终态 → 运行收口状态；非终态 → None。"""
        try:
            from .models_task import Task

            t = await Task.get_or_none(id=uuid.UUID(session_id))
        except Exception:  # noqa: BLE001
            return None
        if t is None:
            return "failed"
        mapping = {"completed": "completed", "cancelled": "cancelled", "failed": "failed", "error": "failed"}
        return mapping.get(str(t.status or "").lower())


autopilot_service = AutopilotService()