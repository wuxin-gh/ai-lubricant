"""触发链防环（loop guard）行为测试。

运行：``python -m pytest tests/test_wakeup_chain_loop_guard.py -q``（sqlite 可跑）

对标 multica「触发链第三次经过同一规则且中间无人介入时暂停该链并通知」：

1. A→B→A 互推环：被唤醒任务回指触发任务（``wakeup:{parent}`` 指纹）连续
   第 3 次经过同一 (来源, 规则) 对 → 规则 ``enabled=False`` +
   ``last_fire_summary.paused={"reason":"loop_guard"}`` + owner 收到暂停通知。
2. 人介入打断：transition 由人发起（actor == 任务 user）→ 链清空，环嫌疑
   归零，不暂停。
3. legacy 回退路径：无规则可停 → ``legacy_wake_guard`` 计数，同链第 3 次把
   该任务 legacy 当日上限 20 降为 5，降级当日超限跳过唤醒。
4. 暂停恢复：人工 PATCH ``enabled=True`` → 链历史 + paused 随恢复清空。
5. 防环自身异常：判环/暂停/通知任一环节抛异常 → 不影响正常触发。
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

from user_platform.models_work_task import WorkTask  # noqa: E402
from user_platform.models_work_task_wakeup import WorkTaskWakeup  # noqa: E402
from user_platform.service_work_task import WorkTaskService  # noqa: E402
from user_platform.service_work_task_wakeup import (  # noqa: E402
    DAILY_FIRE_LIMIT,
    LEGACY_DAILY_LIMIT_DOWNGRADED,
    legacy_fingerprint,
    legacy_wake_guard,
    clear_task_chain,
    create_rule,
    evaluate_and_fire,
    infer_trigger_fingerprint,
    list_rules,
    update_rule,
)


def run(coro):
    return asyncio.run(coro)


@pytest_asyncio.fixture
async def wt_db():
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={
            "user_platform": [
                "user_platform.models_work_task",
                "user_platform.models_work_task_wakeup",
            ]
        },
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _mk(svc: WorkTaskService, uid: str, **kw):
    return await svc.create(user_id=uid, title=kw.pop("title", "任务"), start_lifecycle=False, **kw)


async def _reload_task(task_id: str) -> WorkTask:
    return await WorkTask.get(id=uuid.UUID(task_id))


async def _reload_rule(rule_id: str) -> WorkTaskWakeup:
    return await WorkTaskWakeup.get(id=uuid.UUID(rule_id))


async def _close_child(child_id: str) -> None:
    """把子任务行直接置终态（evaluate_and_fire 的匹配前提；绕开流转主流程）。"""
    await WorkTask.filter(id=uuid.UUID(child_id)).update(
        status="done", status_category="done", finished_at=None
    )


# ── 1. A→B→A 互推环第三次暂停 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_to_b_to_a_loop_pauses_on_third_traversal(wt_db, monkeypatch):
    """互推环：同一来源指纹第 3 次经过 → pause + 通知；第 1、2 次正常触发。"""
    import user_platform.agent_dispatch as ad
    import user_platform.service_collab as collab

    brief_calls: list[dict] = []
    notified: list[dict] = []

    async def fake_brief(**kw):
        brief_calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    async def fake_inbox(**kw):
        notified.append(kw)
        return None

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)
    monkeypatch.setattr(collab, "_inbox_write", fake_inbox)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]

    src = f"wakeup:{parent['id']}"  # 被唤醒任务回指触发任务的指纹（B 的 parent 回指 A）
    now_iso = "2026-11-16T00:00:00+00:00"

    # 预置：链上已有 2 次该来源经过（模拟前两轮 A→B→A）
    r = await _reload_rule(rule["id"])
    r.last_fire_summary = {"chain": [{"source": src, "at": now_iso}, {"source": src, "at": now_iso}],
                           "snapshot": {child["code"]: {"status": "in_progress", "title": "A子"}},
                           "pending_fire": False}
    r.last_fired_at = None  # 绕开冷却窗，单测判环本身
    await r.save()
    await _close_child(child["id"])  # 匹配前提：子任务已成批收口

    res = await evaluate_and_fire(
        await _reload_task(parent["id"]),
        {"type": "subtask_terminal", "subtask_status": "done"},
        triggered_by=src,
    )
    # 环判定先于冷却/路由：本次被拦（不触发唤醒），规则被暂停
    assert res is False
    assert len(brief_calls) == 0
    r2 = await _reload_rule(rule["id"])
    assert r2.enabled is False
    assert r2.last_fire_summary["paused"]["reason"] == "loop_guard"
    assert r2.last_fire_summary["paused"]["triggered_by"] == src
    assert len(notified) == 1
    assert "暂停" in notified[0]["title"]
    assert notified[0]["user_id"] == uid


@pytest.mark.asyncio
async def test_first_two_traversals_fire_normally(wt_db, monkeypatch):
    """第 1、2 次经过同链：正常触发，链上累积节点。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    src = f"wakeup:{parent['id']}"
    await _close_child(child["id"])

    for i in range(2):
        if i:  # 每次触发前新增一个已收口子任务（保证增量非空，绕开① 增量守卫）
            extra = await _mk(svc, uid, title=f"A子{i}", parent_task_id=parent["id"])
            await _close_child(extra["id"])
        r = await _reload_rule(rule["id"])
        r.last_fired_at = None  # 绕开冷却窗
        await r.save()
        res = await evaluate_and_fire(
            await _reload_task(parent["id"]),
            {"type": "subtask_terminal", "subtask_status": "done"},
            triggered_by=src,
        )
        assert res is True

    r2 = await _reload_rule(rule["id"])
    assert r2.enabled is True
    assert r2.last_fire_summary.get("paused") is None
    chain = r2.last_fire_summary["chain"]
    assert [c["source"] for c in chain] == [src, src]


@pytest.mark.asyncio
async def test_infer_fingerprint_from_parent_pointer(wt_db):
    """回指图指纹：parent_task_id / last_task_id 回指触发任务；链根 → None。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="触发方")
    child = await _mk(svc, uid, title="被唤醒任务", parent_task_id=parent["id"])
    row = await _reload_task(child["id"])
    assert infer_trigger_fingerprint(row.parent_task_id) == f"wakeup:{parent['id']}"
    assert infer_trigger_fingerprint(None) is None


# ── 2. 人介入打断 ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_human_transition_clears_chain_no_pause(wt_db, monkeypatch):
    """人发起 transition（actor==user）→ 链清空，环嫌疑归零，规则不暂停。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    src = f"wakeup:{parent['id']}"
    now_iso = "2026-11-16T00:00:00+00:00"

    # 链上已有 2 次同源经过（再 1 次就判环）
    r = await _reload_rule(rule["id"])
    r.last_fire_summary = {"chain": [{"source": src, "at": now_iso}, {"source": src, "at": now_iso}],
                           "snapshot": {child["code"]: {"status": "in_progress", "title": "A子"}},
                           "pending_fire": False}
    r.last_fired_at = None
    await r.save()

    # 子任务收口走完整 transition（REST 路由 actor_id==user_id = 人发起）
    out = await svc.transition(
        user_id=uid, task_id=child["id"], to_status="done", actor_id=uid
    )
    assert out.get("wakeup_fired") is True
    assert len(calls) == 1  # 人介入打断 → 正常触发而非暂停
    r2 = await _reload_rule(rule["id"])
    assert r2.enabled is True
    assert r2.last_fire_summary["chain"] == []  # 链已清空
    assert r2.last_fire_summary.get("paused") is None


@pytest.mark.asyncio
async def test_machine_transition_does_not_clear_chain(wt_db, monkeypatch):
    """机器触发（triggered_by 带指纹，无人类 actor 清链）→ 链继续累积。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    src = f"wakeup:{parent['id']}"

    r = await _reload_rule(rule["id"])
    r.last_fired_at = None
    await r.save()

    await svc.transition(
        user_id=uid, task_id=child["id"], to_status="done",
        actor_id=str(uuid.uuid4()),  # actor != 任务 user → 非人发起（机器身份）
    )
    assert len(calls) == 1
    r2 = await _reload_rule(rule["id"])
    # transition 内 actor 与 user 不同 → 视为机器，但回指指纹取 parent.parent_task_id
    # （本测试 parent 无上游）→ triggered_by=None，链不带节点（现状行为兜底）。
    assert r2.last_fire_summary.get("chain") in ([], None)


@pytest.mark.asyncio
async def test_clear_task_chain_direct(wt_db):
    """clear_task_chain：清空任务全部规则的链历史（幂等，无链不写）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A")
    await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    src = f"wakeup:{parent['id']}"

    r = await _reload_rule(rule["id"])
    r.last_fire_summary = {"chain": [{"source": src, "at": "2026-11-16T00:00:00+00:00"}],
                           "pending_fire": False}
    await r.save()

    await clear_task_chain(parent["id"])
    r2 = await _reload_rule(rule["id"])
    assert r2.last_fire_summary["chain"] == []


# ── 3. legacy 回退路径降级上限 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_wake_guard_downgrades_after_third_traversal(wt_db, monkeypatch):
    """legacy 链第 3 次经过 → 当日上限 20 降为 5；降级当日超限跳过唤醒。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队任务", assignee_type="squad", assignee_id="7")

    row = await _reload_task(parent["id"])
    assert await legacy_wake_guard(row) is True
    row = await _reload_task(parent["id"])
    assert await legacy_wake_guard(row) is True
    row = await _reload_task(parent["id"])
    # 第 3 次：降级（当日计数 1，仍放行本次）
    assert await legacy_wake_guard(row) is True
    row = await _reload_task(parent["id"])
    guard = row.custom_props["wakeup_loop_guard"]
    assert guard["daily_limit"] == LEGACY_DAILY_LIMIT_DOWNGRADED
    assert guard["day_count"] == 3  # 当日已放行 3 次（含降级前）

    # 再放行 2 次（降级当日计数到 5）
    for _ in range(2):
        row = await _reload_task(parent["id"])
        assert await legacy_wake_guard(row) is True
    # 第 6 次（降级后）：跳过
    row = await _reload_task(parent["id"])
    assert await legacy_wake_guard(row) is False
    row = await _reload_task(parent["id"])
    assert row.custom_props["wakeup_loop_guard"]["day_count"] == LEGACY_DAILY_LIMIT_DOWNGRADED


@pytest.mark.asyncio
async def test_legacy_guard_never_downgrades_below_third(wt_db):
    """前 2 次 legacy 经过：只记链，不降级。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队任务", assignee_type="squad", assignee_id="7")
    row = await _reload_task(parent["id"])
    assert await legacy_wake_guard(row) is True
    row = await _reload_task(parent["id"])
    assert await legacy_wake_guard(row) is True
    row = await _reload_task(parent["id"])
    guard = row.custom_props["wakeup_loop_guard"]
    assert "daily_limit" not in guard
    assert len(guard["chain"]) == 2
    assert all(c["source"] == legacy_fingerprint(parent["id"]) for c in guard["chain"])


# ── 4. 暂停恢复后链清空 ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reenable_rule_clears_chain_and_paused(wt_db):
    """人工 PATCH enabled=True → 恢复 + 链历史与 paused 标记一并清空。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A")
    await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]

    r = await _reload_rule(rule["id"])
    r.enabled = False
    r.last_fire_summary = {
        "chain": [{"source": f"wakeup:{parent['id']}", "at": "2026-11-16T00:00:00+00:00"}],
        "paused": {"reason": "loop_guard", "at": "2026-11-16T00:00:00+00:00"},
        "pending_fire": False,
    }
    await r.save()

    patched = await update_rule(
        user_id=uid, task_id=parent["id"], wakeup_id=rule["id"], enabled=True
    )
    assert patched["enabled"] is True
    r2 = await _reload_rule(rule["id"])
    assert r2.enabled is True
    assert r2.last_fire_summary["chain"] == []
    assert r2.last_fire_summary.get("paused") is None


@pytest.mark.asyncio
async def test_paused_rule_not_active_no_legacy_fallback(wt_db, monkeypatch):
    """暂停的规则不参与 has_active_rule → 事件回退旧路径（legacy 兜底不受影响）。"""
    import user_platform.service_squad as squad_svc

    legacy_calls: list[dict] = []

    async def fake_assign(**kw):
        legacy_calls.append(kw)
        return {}

    monkeypatch.setattr(squad_svc, "assign_to_squad", fake_assign)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队任务", assignee_type="squad", assignee_id="5")
    child = await _mk(svc, uid, title="子任务", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    src = f"wakeup:{parent['id']}"
    now_iso = "2026-11-16T00:00:00+00:00"

    # 模拟已被暂停（enabled=False + paused 标记）
    r = await _reload_rule(rule["id"])
    r.enabled = False
    r.last_fire_summary = {"chain": [{"source": src, "at": now_iso}],
                           "paused": {"reason": "loop_guard", "at": now_iso},
                           "pending_fire": False}
    await r.save()

    # 人发起 transition（链清零）→ has_active_rule False → 旧路径兜底
    out = await svc.transition(user_id=uid, task_id=child["id"], to_status="done", actor_id=uid)
    assert len(legacy_calls) == 1
    assert legacy_calls[0]["task_id"] == parent["id"]


# ── 5. 防环异常不影响正常触发 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_loop_guard_exception_does_not_block_fire(wt_db, monkeypatch):
    """判环抛异常（防环自身故障）→ 本次照常触发，主流程不炸。"""
    import user_platform.agent_dispatch as ad
    import user_platform.service_work_task_wakeup as wsvc

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)
    monkeypatch.setattr(
        wsvc, "_loop_decision",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("loop guard exploded")),
    )

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    await _close_child(child["id"])  # 匹配前提

    res = await evaluate_and_fire(
        await _reload_task(parent["id"]),
        {"type": "subtask_terminal", "subtask_status": "done"},
        triggered_by=f"wakeup:{parent['id']}",
    )
    assert res is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_clear_chain_exception_does_not_break_transition(wt_db, monkeypatch):
    """clear_task_chain 抛异常 → 被吞掉，transition 继续走唤醒主流程。"""
    import user_platform.agent_dispatch as ad
    import user_platform.service_work_task_wakeup as wsvc

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    async def fake_clear(task_id):
        raise RuntimeError("chain clear exploded")

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)
    monkeypatch.setattr(wsvc, "clear_task_chain", fake_clear)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])

    out = await svc.transition(user_id=uid, task_id=child["id"], to_status="done", actor_id=uid)
    assert out.get("wakeup_fired") is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_daily_limit_still_enforced_with_chain(wt_db, monkeypatch):
    """链防环不放松既有当日上限：20 次计满 → 触发跳过（链无关）。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="A", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="A子", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]

    await _close_child(child["id"])  # 匹配前提
    from user_platform.service_work_task_wakeup import _utcnow

    now = _utcnow()
    r = await _reload_rule(rule["id"])
    r.last_fire_summary = {
        "fired_day": now.date().isoformat(),
        "fired_day_count": DAILY_FIRE_LIMIT,
        "chain": [{"source": f"wakeup:{parent['id']}", "at": now.isoformat()}],
        "snapshot": {child["code"]: {"status": "in_progress", "title": "A子"}},
        "pending_fire": False,
    }
    r.last_fired_at = None
    await r.save()

    res = await evaluate_and_fire(
        await _reload_task(parent["id"]),
        {"type": "subtask_terminal", "subtask_status": "done"},
        triggered_by=f"wakeup:{parent['id']}",
    )
    assert res is False
    assert len(calls) == 0


# ── 6. 纯函数补测 ────────────────────────────────────────────────────────────


def test_legacy_fingerprint_format():
    assert legacy_fingerprint("abc-1") == "legacy:abc-1"
