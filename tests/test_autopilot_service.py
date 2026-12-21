"""智能体自动化（Autopilot）域行为测试。

运行：``.venv/Scripts/python.exe -m pytest tests/test_autopilot_service.py -q``

覆盖：
1. 建/列/详情 + schedule 触发器 next_run_at 计算、webhook 令牌生成。
2. 点火：create_issue 落任务并把运行记成 issue_created；reconcile 随任务终态收口。
3. 并发策略：skip 记 skipped；queue 留 pending，前一运行收口后 pump_due 补跑；
   replace 取消前一条任务并立刻跑新的。
4. 暂停口径：schedule 点火记 skipped；手动 run_now 放行。
5. webhook：令牌点火、坏令牌 not_found、停用 409。
6. 触发器增改删 + 状态恢复重算 next_run_at + 删除级联。
7. 纯函数：标题模板渲染、cron 求值。

sqlite::memory: 可跑（work_task / wakeup / autopilot 模型注册进 Tortoise）。
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))
if str(_PROJECT / "server") not in sys.path:
    sys.path.insert(0, str(_PROJECT / "server"))

from tortoise import Tortoise  # noqa: E402

from user_platform.models_autopilot import (  # noqa: E402
    Autopilot,
    AutopilotRun,
    AutopilotTrigger,
)
from user_platform.service_autopilot import (  # noqa: E402
    AutopilotError,
    AutopilotService,
    _cron_next,
    render_issue_title,
)


@pytest_asyncio.fixture
async def ap_db():
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={
            "user_platform": [
                "user_platform.models_work_task",
                "user_platform.models_work_task_wakeup",
                "user_platform.models_autopilot",
            ]
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _mk(svc: AutopilotService, uid: str, **kw) -> dict:
    return await svc.create(
        user_id=uid,
        title=kw.pop("title", "自动化"),
        description=kw.pop("description", "做一件事"),
        assignee_type=kw.pop("assignee_type", "agent"),
        assignee_id=kw.pop("assignee_id", str(uuid.uuid4())),
        **kw,
    )


# ── 1. 纯函数 ────────────────────────────────────────────────────────────────


def test_render_issue_title_placeholders():
    from datetime import datetime

    now = datetime(2026, 11, 23, 9, 5)
    assert render_issue_title(None, "巡检") == "巡检"
    assert render_issue_title("", "巡检") == "巡检"
    assert render_issue_title("{{date}} {{title}}", "巡检", now=now) == "2026-11-23 巡检"
    assert render_issue_title("{{datetime}}", "巡检", now=now) == "2026-11-23 09:05"


def test_cron_next_parses_and_rejects():
    nxt = _cron_next("0 9 * * *", "Asia/Shanghai")
    assert nxt is not None and nxt.tzinfo is not None
    assert _cron_next("not a cron", "UTC") is None


# ── 2. 建 / 列 / 详情 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_list_get(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(
        svc, uid, title="日报",
        triggers=[
            {"kind": "schedule", "cron_expression": "0 9 * * *", "timezone": "UTC"},
            {"kind": "webhook"},
        ],
    )
    assert ap["trigger_kinds"] == ["schedule", "webhook"]
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")
    wh = next(t for t in ap["triggers"] if t["kind"] == "webhook")
    assert sch["next_run_at"] and wh["webhook_token"]

    lst = await svc.list(user_id=uid)
    assert len(lst["items"]) == 1 and lst["items"][0]["title"] == "日报"

    detail = await svc.get(user_id=uid, autopilot_id=ap["id"])
    assert detail["id"] == ap["id"] and "runs" in detail

    other = str(uuid.uuid4())
    with pytest.raises(AutopilotError):
        await svc.get(user_id=other, autopilot_id=ap["id"])


@pytest.mark.asyncio
async def test_create_rejects_bad_cron(ap_db):
    svc = AutopilotService()
    with pytest.raises(AutopilotError):
        await _mk(svc, str(uuid.uuid4()), triggers=[{"kind": "schedule", "cron_expression": "xx"}])


# ── 3. 点火 / 收口 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fire_creates_issue_and_reconciles(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, title="建任务")
    run = await svc.run_now(user_id=uid, autopilot_id=ap["id"])
    assert run["status"] == "issue_created" and run["issue_id"]

    from user_platform.service_work_task import work_task_service

    # 任务进入执行 → 运行跟成 running
    await work_task_service.transition(user_id=uid, task_id=run["issue_id"], to_status="in_progress")
    await svc.reconcile_runs()
    r = await AutopilotRun.get(id=uuid.UUID(run["id"]))
    assert r.status == "running"

    # 任务完成 → 运行 completed
    await work_task_service.transition(
        user_id=uid, task_id=run["issue_id"], to_status="in_review", reason="实现完成"
    )
    await work_task_service.transition(user_id=uid, task_id=run["issue_id"], to_status="done")
    await svc.reconcile_runs()
    r = await AutopilotRun.get(id=uuid.UUID(run["id"]))
    assert r.status == "completed" and r.completed_at is not None


@pytest.mark.asyncio
async def test_concurrency_skip(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, concurrency_policy="skip",
                   triggers=[{"kind": "schedule", "cron_expression": "0 9 * * *"}])
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")
    first = await svc.fire_for_trigger(ap["id"], sch["id"])
    assert first["status"] == "issue_created"
    second = await svc.fire_for_trigger(ap["id"], sch["id"])
    assert second["status"] == "skipped" and "skip" in (second["failure_reason"] or "")


@pytest.mark.asyncio
async def test_concurrency_queue_pumps_after_completion(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, concurrency_policy="queue",
                   triggers=[{"kind": "schedule", "cron_expression": "0 9 * * *"}])
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")
    first = await svc.fire_for_trigger(ap["id"], sch["id"])
    second = await svc.fire_for_trigger(ap["id"], sch["id"])
    assert second["status"] == "pending"

    # 用户先完成第一条任务 → 下一轮 pump 补跑排队里的那条
    from user_platform.service_work_task import work_task_service

    await work_task_service.transition(user_id=uid, task_id=first["issue_id"], to_status="cancelled")
    await svc.reconcile_runs()
    await svc.pump_due()
    r = await AutopilotRun.get(id=uuid.UUID(second["id"]))
    assert r.status == "issue_created" and r.issue_id


@pytest.mark.asyncio
async def test_concurrency_replace_cancels_previous(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, concurrency_policy="replace",
                   triggers=[{"kind": "schedule", "cron_expression": "0 9 * * *"}])
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")
    first = await svc.fire_for_trigger(ap["id"], sch["id"])
    second = await svc.fire_for_trigger(ap["id"], sch["id"])
    assert second["status"] == "issue_created"
    old = await AutopilotRun.get(id=uuid.UUID(first["id"]))
    assert old.status == "cancelled"

    from user_platform.models_work_task import WorkTask

    task = await WorkTask.get(id=uuid.UUID(first["issue_id"]))
    assert task.status == "cancelled"


# ── 4. 暂停 / 手动放行 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_paused_skips_schedule_but_allows_manual(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, triggers=[{"kind": "schedule", "cron_expression": "0 9 * * *"}])
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")
    await svc.set_status(user_id=uid, autopilot_id=ap["id"], status="paused")
    fired = await svc.fire_for_trigger(ap["id"], sch["id"])
    assert fired["status"] == "skipped" and "暂停" in (fired["failure_reason"] or "")
    manual = await svc.run_now(user_id=uid, autopilot_id=ap["id"])
    assert manual["status"] == "issue_created"


# ── 5. webhook ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_webhook_fire_and_bad_token(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, triggers=[{"kind": "webhook"}])
    wh = next(t for t in ap["triggers"] if t["kind"] == "webhook")
    run = await svc.fire_webhook(wh["webhook_token"], payload={"hello": 1})
    assert run["status"] == "issue_created"
    assert run["trigger_payload"] == {"hello": 1}
    with pytest.raises(AutopilotError) as ei:
        await svc.fire_webhook("bad-token")
    assert ei.value.code == "not_found"

    # 停用后 webhook 拒绝
    await svc.update_trigger(
        user_id=uid, autopilot_id=ap["id"], trigger_id=wh["id"], raw={"enabled": False}
    )
    with pytest.raises(AutopilotError) as ei2:
        await svc.fire_webhook(wh["webhook_token"])
    assert ei2.value.code == "disabled"


# ── 6. 触发器增改删 / 状态恢复 / 级联删除 ───────────────────────────────────


@pytest.mark.asyncio
async def test_trigger_crud_and_reschedule(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, triggers=[{"kind": "schedule", "cron_expression": "0 9 * * *"}])
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")

    upd = await svc.update_trigger(
        user_id=uid, autopilot_id=ap["id"], trigger_id=sch["id"],
        raw={"cron_expression": "30 8 * * 1-5"},
    )
    assert upd["cron_expression"] == "30 8 * * 1-5" and upd["next_run_at"]

    added = await svc.add_trigger(user_id=uid, autopilot_id=ap["id"], raw={"kind": "webhook"})
    assert added["webhook_token"]

    await svc.set_status(user_id=uid, autopilot_id=ap["id"], status="paused")
    back = await svc.set_status(user_id=uid, autopilot_id=ap["id"], status="active")
    assert back["next_run_at"]

    await svc.delete(user_id=uid, autopilot_id=ap["id"])
    assert await Autopilot.filter(id=uuid.UUID(ap["id"])).count() == 0
    assert await AutopilotTrigger.filter(autopilot_id=uuid.UUID(ap["id"])).count() == 0
    assert await AutopilotRun.filter(autopilot_id=uuid.UUID(ap["id"])).count() == 0


# ── 7. 调度泵：到期 schedule 点火一次并推进 next_run_at ──────────────────────


@pytest.mark.asyncio
async def test_pump_due_fires_once_and_advances(ap_db):
    svc = AutopilotService()
    uid = str(uuid.uuid4())
    ap = await _mk(svc, uid, triggers=[{"kind": "schedule", "cron_expression": "0 9 * * *"}])
    sch = next(t for t in ap["triggers"] if t["kind"] == "schedule")
    # 把它拨到过去 → 视为到期
    from datetime import datetime, timedelta, timezone

    await AutopilotTrigger.filter(id=uuid.UUID(sch["id"])).update(
        next_run_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    fired = await svc.pump_due()
    assert fired == 1
    tr = await AutopilotTrigger.get(id=uuid.UUID(sch["id"]))
    assert tr.last_fired_at is not None and tr.next_run_at is not None
    # 再跑一轮不重复点火（next_run_at 已在未来）
    assert await svc.pump_due() == 0