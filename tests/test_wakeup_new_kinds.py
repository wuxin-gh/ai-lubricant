"""task_status_change / comment_reply 唤醒规则执行器行为测试（sqlite，无 PG）。

2026-11-19：此前两种 kind 可建但永不触发（_ROUTE_KIND 只路由 subtasks_finished）。
本文件覆盖接线后的真实触发、spec 匹配/通配、守卫与防自激。

运行：``python -m pytest tests/test_wakeup_new_kinds.py -q``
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
    WakeupError,
    create_rule,
    evaluate_and_fire,
    evaluate_task_status_change,
    has_active_rule,
    list_rules,
    validate_spec,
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
                "user_platform.models_collab",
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


# ── spec 校验：str 字段此前被当 int 拒掉 ────────────────────────────────


def test_validate_spec_accepts_status_strings():
    out = validate_spec("task_status_change", {"from_status": "todo", "to_status": "in_progress"})
    assert out == {"from_status": "todo", "to_status": "in_progress"}
    # 通配：两个都省 → {}
    assert validate_spec("task_status_change", {}) == {}
    with pytest.raises(WakeupError):
        validate_spec("task_status_change", {"to_status": "not_a_status"})
    with pytest.raises(WakeupError):
        validate_spec("task_status_change", {"cooldown_seconds": 0})


def test_evaluate_status_change_match_and_wildcard():
    rule = WorkTaskWakeup(spec={"from_status": "todo", "to_status": "in_progress"})
    assert evaluate_task_status_change(rule, "todo", "in_progress")["should_fire"] is True
    assert evaluate_task_status_change(rule, "backlog", "in_progress")["should_fire"] is False
    wild = WorkTaskWakeup(spec={})
    assert evaluate_task_status_change(wild, "blocked", "todo")["should_fire"] is True


# ── task_status_change：transition 真实触发 ─────────────────────────────


@pytest.mark.asyncio
async def test_status_change_rule_fires_on_transition(wt_db, monkeypatch):
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "sess-status", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="状态监听", assignee_type="agent", assignee_id="9")
    await create_rule(
        user_id=uid, task_id=task["id"], kind="task_status_change",
        spec={"from_status": "todo", "to_status": "in_progress"},
        instruction="进入进行中后开始干活",
    )
    assert await has_active_rule(task["id"], kind="task_status_change") is True

    out = await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    assert out.get("status_wakeup_fired") is True
    assert len(calls) == 1
    content = calls[0]["content"]
    assert f"Task id: {task['id']}" in content
    assert "待办 → 进行中" in content
    assert "进入进行中后开始干活" in content


@pytest.mark.asyncio
async def test_status_change_rule_skips_non_matching_transition(wt_db, monkeypatch):
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="只监听到审核", assignee_type="agent", assignee_id="9")
    await create_rule(
        user_id=uid, task_id=task["id"], kind="task_status_change",
        spec={"to_status": "in_review"},
    )
    out = await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    assert out.get("status_wakeup_fired") is False
    assert calls == []


@pytest.mark.asyncio
async def test_status_change_terminal_guard(wt_db, monkeypatch):
    """进入 done/cancelled 不触发（终态守卫）。"""
    import user_platform.agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="收口不唤", assignee_type="agent", assignee_id="9")
    await create_rule(user_id=uid, task_id=task["id"], kind="task_status_change", spec={})
    out = await svc.transition(user_id=uid, task_id=task["id"], to_status="done")
    assert out.get("status_wakeup_fired") is False
    assert calls == []


# ── comment_reply：评论真实触发 + 防自激 ────────────────────────────────


@pytest.mark.asyncio
async def test_comment_reply_rule_fires_and_takes_over_fallback(wt_db, monkeypatch):
    from user_platform import service_collab
    from user_platform import agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "sess-comment", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="评论监听", assignee_type="agent", assignee_id="9")
    await create_rule(
        user_id=uid, task_id=task["id"], kind="comment_reply",
        instruction="有人回复就继续推进",
    )

    out = await service_collab.collab_service.add_comment(
        user_id=uid, task_id=task["id"], body="请继续", author_type="member", author_id=None
    )
    assert out["comment_reply_fired"] is True
    # 规则层接管兜底：不再追加 assignee mention（否则双唤醒）
    assert out["mention_dispatch"]["agents_dispatched"] == 0
    assert len(calls) == 1
    assert f"Task id: {task['id']}" in calls[0]["content"]
    assert "有人回复就继续推进" in calls[0]["content"]


@pytest.mark.asyncio
async def test_comment_reply_self_comment_does_not_wake(wt_db, monkeypatch):
    from user_platform import service_collab
    from user_platform import agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="自己评论不自唤", assignee_type="agent", assignee_id="9")
    await create_rule(user_id=uid, task_id=task["id"], kind="comment_reply", spec={})

    out = await service_collab.collab_service.add_comment(
        user_id=uid, task_id=task["id"], body="进度汇报", author_type="agent", author_id="9"
    )
    assert out["comment_reply_fired"] is False
    assert calls == []


@pytest.mark.asyncio
async def test_comment_reply_explicit_mention_wins(wt_db, monkeypatch):
    """显式 @agent 时点名优先，规则层不叠加唤醒。"""
    from user_platform import service_collab
    from user_platform import agent_dispatch as ad

    calls: list[dict] = []

    async def fake_brief(**kw):
        calls.append(kw)
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="点名优先", assignee_type="agent", assignee_id="9")
    await create_rule(user_id=uid, task_id=task["id"], kind="comment_reply", spec={})

    out = await service_collab.collab_service.add_comment(
        user_id=uid, task_id=task["id"], body="@agent:7 帮忙看下", author_type="member", author_id=None
    )
    assert out["comment_reply_fired"] is False
    assert out["mention_dispatch"]["agents_dispatched"] == 1
    assert calls[0]["agent_id"] == 7


# ── attach_session：@mention / 规则唤醒会话进任务执行记录 ───────────────


@pytest.mark.asyncio
async def test_mention_dispatch_attaches_session_to_task(wt_db, monkeypatch):
    from user_platform import service_collab
    from user_platform import agent_dispatch as ad

    async def fake_brief(**kw):
        return {"session_id": "sess-mention-attach", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="提及归属", assignee_type="agent", assignee_id="9")
    await service_collab.collab_service.add_comment(
        user_id=uid, task_id=task["id"], body="@agent:9 看一下", author_type="member", author_id=None
    )
    row = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert "sess-mention-attach" in (row.session_ids or [])


@pytest.mark.asyncio
async def test_wakeup_route_fire_attaches_session_to_task(wt_db, monkeypatch):
    import user_platform.agent_dispatch as ad

    async def fake_brief(**kw):
        return {"session_id": "sess-wake-attach", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父", assignee_type="agent", assignee_id="9")
    child = await _mk(svc, uid, title="子", parent_task_id=parent["id"])
    # 子任务直接置终态（绕开流转主流程），再走规则执行器
    await WorkTask.filter(id=uuid.UUID(child["id"])).update(status="done", status_category="done")
    fired = await evaluate_and_fire(await WorkTask.get(id=uuid.UUID(parent["id"])))
    assert fired is True
    row = await WorkTask.get(id=uuid.UUID(parent["id"]))
    assert "sess-wake-attach" in (row.session_ids or [])


# ── 防环：机器流转（actor_id=None）不清链，人流转清链 ───────────────────


@pytest.mark.asyncio
async def test_machine_child_close_preserves_chain_human_clears(wt_db, monkeypatch):
    """子任务收口这条路上：机器（工作流节点，无 actor_id）不清父任务防环链，
    人（REST，actor==user）才清——防环不再被工作流节点绕过（2026-11-19 修）。"""
    import user_platform.agent_dispatch as ad

    async def fake_brief(**kw):
        return {"session_id": "s", "action": "start_session"}

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    # 链指纹来自父任务的回指（parent.parent_task_id）——建一层祖父让指纹非空。
    grand = await _mk(svc, uid, title="祖父", assignee_type="agent", assignee_id="9")
    parent = await _mk(
        svc, uid, title="父", assignee_type="agent", assignee_id="9",
        parent_task_id=grand["id"],
    )
    src = f"wakeup:{grand['id']}"

    # 1) 机器关子任务（actor_id 缺省 None，工作流节点口径）→ 父任务链保留
    c1 = await _mk(svc, uid, title="子1", parent_task_id=parent["id"])
    await svc.transition(user_id=uid, task_id=c1["id"], to_status="done")
    rule = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    assert [c["source"] for c in (rule["last_fire_summary"] or {}).get("chain") or []] == [src]

    # 2) 人关子任务（actor_id==user，REST 口径）→ 父任务链清空
    c2 = await _mk(svc, uid, title="子2", parent_task_id=parent["id"])
    await svc.transition(user_id=uid, task_id=c2["id"], to_status="done", actor_id=uid)
    rule2 = (await list_rules(user_id=uid, task_id=parent["id"]))[0]
    assert (rule2["last_fire_summary"] or {}).get("chain") in ([], None)
