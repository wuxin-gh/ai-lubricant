"""squad 路由派发后 ``custom_props.system_dispatch.session_id`` 回写测试。

运行：``.venv/Scripts/python.exe -m pytest tests/test_squad_dispatch_session_writeback.py -q``

背景：squad 路由盖了 routed=true 指纹但 session_id 留空——排障/进度页看不到
leader 会话。修法：``_dispatch_to_leader`` 拿到 ``start_agent_brief`` 返回的
session_id 后经 ``record_dispatch`` 的 CAS 合并回写（只补 session_id，不覆盖
routed/notified/note/assignee 指纹），失败不影响派发结果。规则层唤醒路径
（``_route_fire`` → ``_dispatch_to_leader``）复用同一回写。

sqlite::memory: 可跑（work_task 模型注册进 Tortoise）。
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

import user_platform.service_squad as squad_svc  # noqa: E402
from user_platform.models_work_task import WorkTask  # noqa: E402
from user_platform.service_work_task import WorkTaskService  # noqa: E402


def run(coro):
    return asyncio.run(coro)


@pytest_asyncio.fixture
async def wt_db():
    """sqlite::memory:，只注册 work_task 模型（system_dispatch 落 custom_props）。"""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"user_platform": ["user_platform.models_work_task"]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _mk_task(**kw) -> dict:
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    return await svc.create(user_id=uid, title=kw.pop("title", "任务"), start_lifecycle=False, **kw)


async def _sd(task_id: str) -> dict:
    row = await WorkTask.get(id=uuid.UUID(task_id))
    return dict((row.custom_props or {}).get("system_dispatch") or {})


def _patch_dispatch(monkeypatch, session_id="sess-leader", *, fail: bool = False):
    """把 ``_dispatch_to_leader`` 内部依赖打桩：leader 行 + start_agent_brief。"""
    async def fake_row(agent_id):
        return {"user_id": "u", "enabled": True}

    monkeypatch.setattr(squad_svc, "_resolve_agent_row", fake_row)

    async def fake_brief(**kw):
        if fail:
            raise RuntimeError("dispatch down")
        return {"session_id": session_id, "env_id": "env-1", "action": "start_session"}

    import user_platform.agent_dispatch as ad

    monkeypatch.setattr(ad, "start_agent_brief", fake_brief)


async def _run_dispatch(task_id: str) -> dict:
    return await squad_svc._dispatch_to_leader(
        leader_agent_id=3,
        squad=type("S", (), {"id": "sq-1"})(),
        briefing="BRIEF",
        user_message="Task id: x",
        caller_user_id="u",
        task_id=task_id,
        title="Squad 路由",
    )


# ── 1. 正常回写 ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_session_id_written_and_other_keys_kept(wt_db, monkeypatch):
    """派发成功 → system_dispatch.session_id 回写；routed/notified/note 保留。"""
    task = await _mk_task(assignee_type="squad", assignee_id="sq-1")
    tid = task["id"]

    # 先盖一份已有指纹（模拟 dispatch_task 节点先盖 routed/notified/note）
    svc = WorkTaskService()
    await svc.record_dispatch(
        task_id=tid, assignee_type="squad", assignee_id="sq-1",
        routed=True, notified=True, note="dispatch by rule",
    )
    assert (await _sd(tid)).get("session_id") == ""  # 前置：session_id 空

    _patch_dispatch(monkeypatch, "sess-leader")
    out = await _run_dispatch(tid)

    assert out["session_id"] == "sess-leader"
    sd = await _sd(tid)
    assert sd["session_id"] == "sess-leader"
    assert sd["routed"] is True
    assert sd["notified"] is True
    assert sd["note"] == "dispatch by rule"
    assert sd["assignee"] == "squad:sq-1"


@pytest.mark.asyncio
async def test_session_ids_list_appended(wt_db, monkeypatch):
    """attach_session 照旧把 leader 会话追加进任务 session_ids。"""
    task = await _mk_task()
    _patch_dispatch(monkeypatch, "sess-abc")
    await _run_dispatch(task["id"])
    row = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert "sess-abc" in [str(s) for s in (row.session_ids or [])]


# ── 2. 并发 CAS 冲突重试 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cas_conflict_retry_still_writes(wt_db, monkeypatch):
    """回写路上别人先动过任务行（version 撞车）→ record_dispatch 重读重试后仍落上。"""
    task = await _mk_task(assignee_type="squad", assignee_id="sq-1")
    tid = task["id"]
    svc = WorkTaskService()
    await svc.record_dispatch(
        task_id=tid, assignee_type="squad", assignee_id="sq-1", routed=True, note="n1",
    )

    # 撞车点：record_dispatch 读到任务行后、CAS 更新前，别人先改了一版
    # （version+1）。钩子数到第 3 次 get_or_none 才动手——前两次分别是
    # attach_session 与 get_unscoped 的读，第 3 次是 record_dispatch 的读。
    orig_get = WorkTask.get_or_none
    state = {"calls": 0}

    async def bumping_get_or_none(cls, *a, **kw):
        row = await orig_get.__func__(cls, *a, **kw)
        state["calls"] += 1
        if row is not None and state["calls"] == 3:
            await WorkTask.filter(id=row.id, version=row.version).update(
                version=row.version + 1, labels=["race"],
            )
        return row

    monkeypatch.setattr(
        WorkTask, "get_or_none", classmethod(bumping_get_or_none)
    )

    _patch_dispatch(monkeypatch, "sess-race")
    await _run_dispatch(tid)

    sd = await _sd(tid)
    assert sd["session_id"] == "sess-race"
    assert sd["routed"] is True
    assert sd["note"] == "n1"
    row = await WorkTask.get(id=uuid.UUID(tid))
    assert row.labels == ["race"]  # 并发方的改动也未被覆盖


# ── 3. 派发失败不写 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_failure_writes_nothing(wt_db, monkeypatch):
    """start_agent_brief 抛错 → SquadError，system_dispatch 不被碰。"""
    task = await _mk_task()
    tid = task["id"]
    svc = WorkTaskService()
    await svc.record_dispatch(
        task_id=tid, assignee_type="squad", assignee_id="sq-1", routed=True, note="keep",
    )

    _patch_dispatch(monkeypatch, fail=True)
    with pytest.raises(squad_svc.SquadError):
        await _run_dispatch(tid)

    sd = await _sd(tid)
    assert sd.get("session_id", "") == ""
    assert sd["routed"] is True
    assert sd["note"] == "keep"


@pytest.mark.asyncio
async def test_writeback_failure_does_not_break_dispatch(wt_db, monkeypatch):
    """回写环节炸（attach/record 全挂）→ 派发结果照常返回。"""
    task = await _mk_task()
    tid = task["id"]

    _patch_dispatch(monkeypatch, "sess-ok")
    # WorkTaskService.attach_session / record_dispatch / get_unscoped 全部炸
    async def boom(*a, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(WorkTaskService, "attach_session", boom)
    monkeypatch.setattr(WorkTaskService, "record_dispatch", boom)
    monkeypatch.setattr(WorkTaskService, "get_unscoped", boom)

    out = await _run_dispatch(tid)
    assert out["session_id"] == "sess-ok"
    assert out["run_started"] is True


# ── 4. 规则层路径复用 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_wakeup_route_fire_reuses_writeback(wt_db, monkeypatch):
    """规则层 ``_route_fire`` squad 分支走 ``_dispatch_to_leader`` → 同一回写生效。"""
    from user_platform.service_work_task_wakeup import _route_fire

    task = await _mk_task(assignee_type="squad", assignee_id="sq-1")
    tid = task["id"]
    svc = WorkTaskService()
    await svc.record_dispatch(
        task_id=tid, assignee_type="squad", assignee_id="sq-1", routed=True,
    )

    # _dispatch_squad_with_message 的前置校验打桩（squad 读 + briefing）
    squad_obj = type(
        "S", (),
        {"id": "sq-1", "enabled": True, "members": [{"type": "agent", "id": "3"}],
         "leader_agent_id": 3, "instructions": ""},
    )()

    async def fake_get(squad_id):
        return squad_obj

    async def fake_leader_check(members, leader_id):
        return None

    async def fake_briefing(squad, members):
        return "BRIEF"

    monkeypatch.setattr(squad_svc, "get", fake_get)
    monkeypatch.setattr(squad_svc, "_ensure_leader_in_members", fake_leader_check)
    monkeypatch.setattr(squad_svc, "_build_squad_briefing", fake_briefing)
    _patch_dispatch(monkeypatch, "sess-wake")

    ok = await _route_fire(parent=await WorkTask.get(id=uuid.UUID(tid)), message="wake up")
    assert ok is True

    sd = await _sd(tid)
    assert sd["session_id"] == "sess-wake"
    assert sd["routed"] is True


@pytest.mark.asyncio
async def test_wakeup_legacy_fallback_reuses_writeback(wt_db, monkeypatch):
    """规则层回退旧入口 assign_to_squad（无规则时）→ 同样经 _dispatch_to_leader 回写。"""
    task = await _mk_task(assignee_type="squad", assignee_id="sq-1")
    tid = task["id"]

    # assign_to_squad 的前置打桩
    squad_obj = type(
        "S", (),
        {"id": "sq-1", "enabled": True, "members": [{"type": "agent", "id": "3"}],
         "leader_agent_id": 3, "instructions": ""},
    )()

    async def fake_load(squad_id, actor, need_write=False):
        return squad_obj

    async def fake_leader_check(members, leader_id):
        return None

    async def fake_briefing(squad, members):
        return "BRIEF"

    async def fake_mark(task_id):
        return False

    monkeypatch.setattr(squad_svc, "_load_squad_for_actor", fake_load)
    monkeypatch.setattr(squad_svc, "_ensure_leader_in_members", fake_leader_check)
    monkeypatch.setattr(squad_svc, "_build_squad_briefing", fake_briefing)
    monkeypatch.setattr(squad_svc, "_mark_accepted_in_progress", fake_mark)
    _patch_dispatch(monkeypatch, "sess-legacy")

    out = await squad_svc.assign_to_squad(
        squad_id="sq-1", task_id=tid, requester_id=str(uuid.uuid4()),
    )
    assert out["session_id"] == "sess-legacy"

    sd = await _sd(tid)
    assert sd["session_id"] == "sess-legacy"
