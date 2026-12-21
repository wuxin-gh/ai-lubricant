"""任务唤醒规则层（最小可行版）的行为测试。

运行：``.venv/Scripts/python.exe -m pytest tests/test_work_task_wakeup_rules.py -q``

覆盖：
1. 内置规则供给：首次拆子任务自动播种 ``subtasks_finished`` builtin 规则；
   幂等（不重复、不覆盖用户改过的 instruction）；PATCH 可改 instruction/enabled。
2. 执行器主路径：子任务终态 → 规则触发（agent 路由 start_agent_brief），唤醒
   消息带「自上次唤醒以来」的增量摘要 + instruction；触发后记账
   （last_fired_at / fire_count / last_fire_summary 快照）。
3. 守卫：父任务终态不触发；backlog 记 pending_fire、离开 backlog 补跑一次；
   冷却窗防抖（默认 300s）；当日 20 次上限。
4. 路由：agent → start_agent_brief；squad → ``_dispatch_to_leader``（带摘要
   message）；member → collab.activity_notify。
5. 纯函数：build_delta_lines（首次全量 / 增量 / 无变化）与 build_wake_message
   （≤15 行截断）。
6. spec 白名单校验与路由端点（create/list/patch 直接走 service 函数）。

sqlite::memory: 可跑（双模型注册进 Tortoise）；PG 语义不涉及（无方言特有列）。
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))
if str(_PROJECT / "server") not in sys.path:
    sys.path.insert(0, str(_PROJECT / "server"))

from tortoise import Tortoise  # noqa: E402

from user_platform.models_work_task_wakeup import (  # noqa: E402
    BUILTIN_INSTRUCTION,
    WAKEUP_KINDS,
    WorkTaskWakeup,
)
from user_platform.service_work_task import WorkTaskService  # noqa: E402
from user_platform.service_work_task_wakeup import (  # noqa: E402
    DAILY_FIRE_LIMIT,
    WakeupError,
    build_delta_lines,
    build_wake_message,
    create_rule,
    evaluate_and_fire,
    evaluate_subtasks_finished,
    has_active_rule,
    list_rules,
    update_rule,
    validate_spec,
)


def run(coro):
    return asyncio.run(coro)


# ── fixtures ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def wt_db():
    """sqlite::memory:，注册 work_task + wakeup 双模型（规则表由 ORM 建）。"""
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


async def _builtin_rule(task_id: str) -> WorkTaskWakeup:
    return await WorkTaskWakeup.get(
        task_id=uuid.UUID(task_id), kind="subtasks_finished", source="builtin"
    )


# ── 1. 内置规则供给 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_subtask_seeds_builtin_rule_once(wt_db):
    """首次拆子任务 → builtin subtasks_finished 规则自动播种；幂等。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务")
    assert await has_active_rule(parent["id"]) is False  # 没拆子任务前无规则

    await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])
    rules = await list_rules(user_id=uid, task_id=parent["id"])
    assert len(rules) == 1
    rule = rules[0]
    assert rule["kind"] == "subtasks_finished"
    assert rule["source"] == "builtin"
    assert rule["enabled"] is True
    assert rule["instruction"] == BUILTIN_INSTRUCTION
    assert rule["spec"]["statuses"] == ["cancelled", "done"]

    # 再拆一个子任务 → 不重复播种
    await _mk(svc, uid, title="子任务B", parent_task_id=parent["id"])
    rules2 = await list_rules(user_id=uid, task_id=parent["id"])
    assert len(rules2) == 1
    assert rules2[0]["id"] == rule["id"]


@pytest.mark.asyncio
async def test_patch_rule_updates_instruction_and_enabled(wt_db):
    """PATCH 端点（service 函数）：改 instruction/enabled；builtin 不被第二次播种覆盖。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务")
    await _mk(svc, uid, title="子任务", parent_task_id=parent["id"])
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]

    patched = await update_rule(
        user_id=uid, task_id=parent["id"], wakeup_id=rule["id"],
        instruction="收口后先复核验收标准", enabled=False,
    )
    assert patched["instruction"] == "收口后先复核验收标准"
    assert patched["enabled"] is False

    # 再拆子任务：已有 builtin → 不覆盖用户改过的 instruction
    await _mk(svc, uid, title="子任务2", parent_task_id=parent["id"])
    again = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    assert again["instruction"] == "收口后先复核验收标准"
    assert again["enabled"] is False


@pytest.mark.asyncio
async def test_rule_owned_by_task_user(wt_db):
    """规则归属隔离：别人的任务查不到（404 语义）/ 改不了。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务")
    await _mk(svc, uid, title="子任务", parent_task_id=parent["id"])

    other = str(uuid.uuid4())
    with pytest.raises(WakeupError):  # 归属校验：不泄露存在性
        await list_rules(user_id=other, task_id=parent["id"])
    with pytest.raises(WakeupError):
        await update_rule(user_id=other, task_id=parent["id"], wakeup_id=str(uuid.uuid4()), enabled=True)


# ── 2. 执行器主路径 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_parent_woken_with_delta_summary(wt_db, monkeypatch):
    """子任务终态 → agent 父任务被唤醒；消息带任务指针 + 增量摘要 + instruction。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "sess-1", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="agent 父任务", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])

    out = await svc.transition(user_id=uid, task_id=child["id"], to_status="done")
    assert out.get("wakeup_fired") is True
    assert len(calls) == 1
    kw = calls[0]
    assert kw["agent_id"] == 9
    assert kw["owner_user_id"] == uid
    assert kw["extra"]["issue_id"] == parent["id"]
    msg = kw["content"]
    assert f"Task id: {parent['id']}" in msg
    assert "自上次唤醒以来的子任务状态变化：" in msg
    assert f"{child['code']} → 已完成" in msg          # 首次触发列当前全部子任务状态
    assert BUILTIN_INSTRUCTION in msg

    # 记账：last_fired_at / fire_count / 快照
    rule = await _builtin_rule(parent["id"])
    assert rule.fire_count == 1
    assert rule.last_fired_at is not None
    snap = rule.last_fire_summary["snapshot"]
    assert list(snap) == [child["code"]]
    assert snap[child["code"]]["status"] == "done"


@pytest.mark.asyncio
async def test_second_child_terminal_within_cooldown_is_suppressed(wt_db, monkeypatch):
    """冷却窗（默认 300s）：第二个子任务紧接着收口 → 规则层跳过（不重复唤醒）。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "sess-1", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="agent 父任务", assignee_type="agent", assignee_id="9")
    c1 = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])
    await svc.transition(user_id=uid, task_id=c1["id"], to_status="done")
    assert len(calls) == 1

    c2 = await _mk(svc, uid, title="子任务B", parent_task_id=parent["id"])
    out2 = await svc.transition(user_id=uid, task_id=c2["id"], to_status="done")
    assert out2.get("wakeup_fired") is False  # 冷却窗拦截，规则层不触发
    assert len(calls) == 1                    # 无第二次派发
    rule = await _builtin_rule(parent["id"])
    assert rule.fire_count == 1


@pytest.mark.asyncio
async def test_parent_terminal_guard_blocks_wake(wt_db, monkeypatch):
    """终态守卫：父任务已 done → 子任务再收口不触发（也不走旧路径兜底）。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="agent 父任务", assignee_type="agent", assignee_id="9")
    c1 = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])
    await svc.transition(user_id=uid, task_id=c1["id"], to_status="done")  # 第一次：正常触发
    assert len(calls) == 1

    # 父任务进终态（todo → done），新子任务再收口 → 守卫拦截
    c2 = await _mk(svc, uid, title="子任务B", parent_task_id=parent["id"])
    await svc.transition(user_id=uid, task_id=parent["id"], to_status="done")
    await svc.transition(user_id=uid, task_id=c2["id"], to_status="done")
    assert len(calls) == 1  # 没有第二次唤醒


@pytest.mark.asyncio
async def test_backlog_parent_records_pending_then_replays_on_leave(wt_db, monkeypatch):
    """父任务在 backlog：不触发但记 pending_fire；离开 backlog 补跑一次（全量视图）。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="backlog 父任务", status="backlog",
                       assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])

    await svc.transition(user_id=uid, task_id=child["id"], to_status="done")
    assert len(calls) == 0  # backlog 不触发
    rule = await _builtin_rule(parent["id"])
    assert rule.last_fire_summary["pending_fire"] is True

    # 离开 backlog（backlog → todo）→ 补跑一次
    out = await svc.transition(user_id=uid, task_id=parent["id"], to_status="todo")
    assert out.get("wakeup_pending_fired") is True
    assert len(calls) == 1
    assert f"{child['code']} → 已完成" in calls[0]["content"]
    rule2 = await _builtin_rule(parent["id"])
    assert rule2.last_fire_summary["pending_fire"] is False
    assert rule2.fire_count == 1


@pytest.mark.asyncio
async def test_daily_fire_limit_skips_rule(wt_db, monkeypatch):
    """当日 20 次上限：计数已满 → 跳过（skip+日志），冷却过后也不触发。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])

    rule = await _builtin_rule(parent["id"])
    from user_platform.service_work_task_wakeup import _utcnow

    now = _utcnow()
    # 把计数直接顶到上限（模拟当天已触发 20 次）
    rule.last_fire_summary = {
        "fired_day": now.date().isoformat(),
        "fired_day_count": DAILY_FIRE_LIMIT,
        "snapshot": {child["code"]: {"status": "in_progress", "title": "子任务A"}},
        "pending_fire": False,
    }
    rule.last_fired_at = None  # 绕开冷却窗，单测当日上限本身
    await rule.save()

    res = await evaluate_and_fire(await _reload(parent["id"]), {"type": "subtask_terminal", "subtask_status": "done"})
    assert res is False
    assert len(calls) == 0


async def _reload(task_id: str):
    from user_platform.models_work_task import WorkTask

    return await WorkTask.get(id=uuid.UUID(task_id))


# ── 3. 路由 ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_squad_parent_woken_via_leader_dispatch_with_summary(wt_db, monkeypatch):
    """squad 父任务：走 ``_dispatch_to_leader``（带摘要 message），等价于
    assign_to_squad 的链路但消息可注入摘要。"""
    import user_platform.service_squad as squad_svc

    dispatched: list[dict] = []

    async def fake_dispatch(**kw):
        dispatched.append(kw)
        return {"session_id": "sess-leader", "run_started": True}

    async def fake_briefing(squad, members):
        return "BRIEFING"

    async def fake_leader_check(members, leader_id):
        return None

    squad_obj = SimpleNamespace(
        id="sq-1", enabled=True, members=[{"type": "agent", "id": "3"}], leader_agent_id=3,
        instructions="",
    )

    async def fake_get(squad_id):
        return squad_obj

    monkeypatch.setattr(squad_svc, "get", fake_get)
    monkeypatch.setattr(squad_svc, "_ensure_leader_in_members", fake_leader_check)
    monkeypatch.setattr(squad_svc, "_build_squad_briefing", fake_briefing)
    monkeypatch.setattr(squad_svc, "_dispatch_to_leader", fake_dispatch)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队父任务", assignee_type="squad", assignee_id="sq-1")
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])

    await svc.transition(user_id=uid, task_id=child["id"], to_status="done")
    assert len(dispatched) == 1
    kw = dispatched[0]
    assert kw["leader_agent_id"] == 3
    assert kw["task_id"] == parent["id"]
    assert kw["briefing"] == "BRIEFING"
    assert f"Task id: {parent['id']}" in kw["user_message"]
    assert f"{child['code']} → 已完成" in kw["user_message"]


@pytest.mark.asyncio
async def test_member_parent_gets_collab_notification(wt_db, monkeypatch):
    """member 父任务：只发 collab 收件箱通知（不建会话）。"""
    import user_platform.service_collab as collab_svc

    notified: list[dict] = []

    async def fake_notify(**kw):
        notified.append(kw)
        return 1

    monkeypatch.setattr(collab_svc, "activity_notify", fake_notify)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="成员父任务", assignee_type="member", assignee_id=uid)
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])

    out = await svc.transition(user_id=uid, task_id=child["id"], to_status="done")
    assert out.get("wakeup_fired") is True
    assert len(notified) == 1
    kw = notified[0]
    assert kw["task_id"] == parent["id"]
    # member 路由按语义分档（2026-11-21）：正常收口走 status_changed；
    # member_failed 才用 task_failed（run 组 + action_required）。
    assert kw["event_type"] == "collab.status_changed"
    assert f"{child['code']} → 已完成" in kw["message"]


@pytest.mark.asyncio
async def test_no_rule_falls_back_to_legacy_squad_wake(wt_db, monkeypatch):
    """等价兜底：父任务没有任何规则（如规则被物理删除的存量数据）→ 旧硬编码路径
    仍走 assign_to_squad，行为与改造前一致。"""
    import user_platform.service_squad as squad_svc

    legacy_calls: list[dict] = []

    async def fake_assign(**kw):
        legacy_calls.append(kw)
        return {}

    monkeypatch.setattr(squad_svc, "assign_to_squad", fake_assign)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队父任务", assignee_type="squad", assignee_id="5")
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])
    # 物理删掉规则（模拟存量任务/规则层不可用）
    await WorkTaskWakeup.filter(task_id=uuid.UUID(parent["id"])).delete()
    assert await has_active_rule(parent["id"]) is False

    await svc.transition(user_id=uid, task_id=child["id"], to_status="done")
    assert len(legacy_calls) == 1
    assert legacy_calls[0]["squad_id"] == "5"
    assert legacy_calls[0]["task_id"] == parent["id"]


@pytest.mark.asyncio
async def test_disabled_rule_blocks_wake_without_legacy_fallback(wt_db, monkeypatch):
    """enabled=False：规则层接管事件 → 守卫拦截（不触发），也不走旧路径。"""
    import user_platform.agent_dispatch as ad
    import user_platform.service_squad as squad_svc

    brief_calls: list[dict] = []
    legacy_calls: list[dict] = []

    async def fake_brief(**kw):
        brief_calls.append(kw)
        return {}

    async def fake_assign(**kw):
        legacy_calls.append(kw)
        return {}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)
    monkeypatch.setattr(squad_svc, "assign_to_squad", fake_assign)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队父任务", assignee_type="squad", assignee_id="5")
    child = await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])
    rule = await _builtin_rule(parent["id"])
    rule.enabled = False
    await rule.save(update_fields=["enabled"])

    assert await has_active_rule(parent["id"]) is False  # 禁用的规则不算 active
    await svc.transition(user_id=uid, task_id=child["id"], to_status="done")
    assert len(brief_calls) == 0
    assert len(legacy_calls) == 1  # 回退旧路径（squad 硬编码），保持等价


# ── 4. spec 校验与端点 ───────────────────────────────────────────────────────


def test_validate_spec_whitelist():
    """spec 白名单：未知字段拒绝；statuses 限终态；cooldown_seconds 正整数。"""
    assert validate_spec("subtasks_finished", {"statuses": ["done"]}) == {"statuses": ["done"]}
    assert validate_spec("subtasks_finished", {"cooldown_seconds": 60}) == {"cooldown_seconds": 60}
    assert validate_spec("comment_reply", None) == {}
    with pytest.raises(WakeupError):
        validate_spec("subtasks_finished", {"hacker": 1})
    with pytest.raises(WakeupError):
        validate_spec("subtasks_finished", {"statuses": ["todo"]})  # 非终态
    with pytest.raises(WakeupError):
        validate_spec("subtasks_finished", {"cooldown_seconds": 0})
    with pytest.raises(WakeupError):
        validate_spec("unknown_kind", {})


@pytest.mark.asyncio
async def test_user_rule_crud_endpoints_flow(wt_db):
    """POST/PATCH/GET 端点（service 函数）主流程：建 user 规则 → 列表 → 改 enabled。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务")
    await _mk(svc, uid, title="子任务A", parent_task_id=parent["id"])

    created = await create_rule(
        user_id=uid, task_id=parent["id"], kind="subtasks_finished",
        spec={"cooldown_seconds": 60}, instruction="自定义口径", enabled=True,
    )
    assert created["source"] == "user"
    assert created["kind"] in WAKEUP_KINDS

    items = await list_rules(user_id=uid, task_id=parent["id"])
    assert {r["source"] for r in items} == {"builtin", "user"}

    patched = await update_rule(
        user_id=uid, task_id=parent["id"], wakeup_id=created["id"], enabled=False
    )
    assert patched["enabled"] is False


@pytest.mark.asyncio
async def test_user_rule_kind_whitelist_enforced(wt_db):
    """kind 白名单：本期只放行三种；task_status_change/comment_reply 可建。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务")
    for kind in ("task_status_change", "comment_reply"):
        row = await create_rule(user_id=uid, task_id=parent["id"], kind=kind)
        assert row["kind"] == kind
    with pytest.raises(WakeupError):
        await create_rule(user_id=uid, task_id=parent["id"], kind="unknown_kind")


# ── 5. 纯函数 ────────────────────────────────────────────────────────────────


def test_build_delta_lines_first_fire_lists_all():
    """首次触发（prev=None）→ 列当前全部子任务状态。"""
    current = {"TASK-001": {"status": "done", "title": ""}, "TASK-002": {"status": "in_review", "title": ""}}
    lines = build_delta_lines(None, current)
    assert lines == ["TASK-001 → 已完成", "TASK-002 → 待验收"]


def test_build_delta_lines_incremental_and_new():
    """增量：只列状态变了的 / 新增的；无变化 → 空列表。"""
    prev = {
        "TASK-001": {"status": "todo", "title": ""},
        "TASK-002": {"status": "done", "title": ""},
    }
    current = {
        "TASK-001": {"status": "done", "title": ""},
        "TASK-002": {"status": "done", "title": ""},
        "TASK-003": {"status": "todo", "title": ""},
    }
    lines = build_delta_lines(prev, current)
    assert lines == ["TASK-001 → 已完成", "TASK-003（新）→ 待办"]

    assert build_delta_lines(prev, {k: dict(v) for k, v in prev.items()}) == []


def test_build_wake_message_caps_at_15_lines():
    """行数上限：摘要超过 12 条 → 截断并标注总数，总行数 ≤ 15。"""
    lines = [f"TASK-{i:03d} → 已完成" for i in range(1, 21)]
    msg = build_wake_message(task_id="tid-1", lines=lines, instruction="收口后推进下一批")
    content_lines = msg.splitlines()
    assert len(content_lines) <= 15
    assert content_lines[0] == "Task id: tid-1"
    assert "…（共 20 条变化" in msg
    assert content_lines[-1] == "收口后推进下一批"


def test_evaluate_subtasks_finished_aligns_stage_semantics():
    """判定口径与 evaluate_stage_advance 对齐：批次全终态才触发；中间批次未完不触发。"""
    rule = SimpleNamespace(spec={}, last_fired_at=None, last_fire_summary=None)
    # 单批全 done → 触发
    out = evaluate_subtasks_finished(rule, [{"stage": None, "status": "done"}], "done")
    assert out["should_fire"] is True
    # 事件状态不在 spec.statuses → 不触发
    out2 = evaluate_subtasks_finished(rule, [{"stage": None, "status": "done"}], "todo")
    assert out2["should_fire"] is False
    # stage1 全终态、stage2 未开 → 触发；stage1 还有 open → 不触发
    mixed_open = [
        {"stage": 1, "status": "done"},
        {"stage": 1, "status": "in_progress"},
        {"stage": 2, "status": "todo"},
    ]
    assert evaluate_subtasks_finished(rule, mixed_open, "done")["should_fire"] is False
    stage1_closed = [
        {"stage": 1, "status": "done"},
        {"stage": 1, "status": "cancelled"},
        {"stage": 2, "status": "todo"},
    ]
    assert evaluate_subtasks_finished(rule, stage1_closed, "cancelled")["should_fire"] is True
