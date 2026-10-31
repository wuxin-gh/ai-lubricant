"""Work-task (Issue) 域断点修复的行为测试（sqlite::memory:，无 PG、无外网）。

运行：``.venv/Scripts/python.exe -m pytest tests/test_work_task_service_fixes.py -q``

覆盖本批修复里能用内存库真跑的部分：
3. 乐观锁：并发 transition / update 的输家 raise VersionConflict
   （InvalidTransition 子类，route 层据此单列 409）；attach_session 撞车时
   重读重试，不对外报冲突。
4. (user_id, code) 唯一索引：unique_together 生效（撞号 raise IntegrityError）；
   create 捕获后换号重试；3 次仍撞 → TaskError；
   ensure_work_task_code_unique_index 幂等。
5. filter().update() 绕过 auto_now → 四个写路径显式刷 updated_at（对照组：
   裸 filter().update 不刷新，证明修复必要）。

dispatch_existing 的接口形状由 tests/test_workflow_task_node.py（stub）覆盖，
scheduler 的 owner=None / 模板过滤由 tests/test_workflow_scheduler_issue.py 覆盖。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime

import pytest
import pytest_asyncio

import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tortoise import Tortoise  # noqa: E402
from tortoise.exceptions import IntegrityError  # noqa: E402

import user_platform.service_work_task as swt  # noqa: E402
from user_platform.service_work_task import (  # noqa: E402
    InvalidTransition,
    TaskError,
    VersionConflict,
    WorkTaskService,
)
from user_platform.models_work_task import (  # noqa: E402
    WorkTask,
    ensure_work_task_code_unique_index,
)


@pytest_asyncio.fixture
async def wt_db():
    """sqlite::memory:，仅注册 work_task 模型（unique_together 由 ORM 建）。"""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"user_platform": ["user_platform.models_work_task"]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _mk(svc: WorkTaskService, uid: str, **kw):
    return await svc.create(user_id=uid, title=kw.pop("title", "任务"), **kw)


def _naive(dt):
    """统一成朴素 datetime 再比较：``_to_dict`` 给的是 ISO 字符串，ORM 行给的是
    datetime；sqlite 后端不带 tzinfo，PG 后端带。"""
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


# ---- 3. 状态机乐观锁 -----------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_transition_loser_gets_version_conflict(wt_db):
    """两个协程同时 transition 同一任务：一个赢，另一个 VersionConflict。

    真并发模拟——两条协程都在 ``get_or_none`` 处读到同一 version，先后写回；
    带 ``version=`` 条件的 update 让输家影响行数为 0。
    """
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="并发 transition")
    tid = task["id"]

    results = await asyncio.gather(
        svc.transition(user_id=uid, task_id=tid, to_status="in_progress"),
        svc.transition(user_id=uid, task_id=tid, to_status="done"),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    bad = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1, f"恰好一个赢家：{results}"
    assert len(bad) == 1, f"恰好一个输家：{results}"
    loser = bad[0]
    # 并发冲突类必须是 InvalidTransition/TaskError 的子类（老 except 仍兜得住），
    # 且是独立子类（route 层才能只把它映射 409）。
    assert isinstance(loser, VersionConflict)
    assert isinstance(loser, InvalidTransition)
    assert isinstance(loser, TaskError)
    assert "version" in str(loser)

    row = await WorkTask.get(id=uuid.UUID(tid))
    assert row.version == task["version"] + 1  # 只推进了一次，没有丢更新


@pytest.mark.asyncio
async def test_concurrent_update_loser_gets_version_conflict(wt_db):
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="并发 update")
    tid = task["id"]

    results = await asyncio.gather(
        svc.update(user_id=uid, task_id=tid, fields={"title": "A"}),
        svc.update(user_id=uid, task_id=tid, fields={"priority": 1}),
        return_exceptions=True,
    )
    bad = [r for r in results if isinstance(r, Exception)]
    assert len(bad) == 1, f"一个赢家一个输家：{results}"
    assert isinstance(bad[0], VersionConflict)


@pytest.mark.asyncio
async def test_illegal_edge_is_invalid_transition_not_conflict(wt_db):
    """状态机拒绝（非并发）仍是 InvalidTransition 且**不是** VersionConflict
    ——route 层据此把它留在 400。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="非法边")
    tid = task["id"]
    await svc.transition(user_id=uid, task_id=tid, to_status="in_progress")
    await svc.transition(user_id=uid, task_id=tid, to_status="done")
    with pytest.raises(InvalidTransition) as ei:
        # 终态无出边
        await svc.transition(user_id=uid, task_id=tid, to_status="in_progress")
    assert not isinstance(ei.value, VersionConflict)


@pytest.mark.asyncio
async def test_attach_session_survives_concurrent_bump(wt_db):
    """attach_session 撞车时重读重试：并发下两个 session 都落进 session_ids。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="并发回写")
    tid = task["id"]
    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())

    out = await asyncio.gather(
        svc.attach_session(task_id=tid, session_id=s1),
        svc.attach_session(task_id=tid, session_id=s2),
        return_exceptions=True,
    )
    assert not [o for o in out if isinstance(o, Exception)], out
    row = await WorkTask.get(id=uuid.UUID(tid))
    assert set(row.session_ids) == {s1, s2}


@pytest.mark.asyncio
async def test_attach_session_idempotent(wt_db):
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="幂等回写")
    sid = str(uuid.uuid4())
    await svc.attach_session(task_id=task["id"], session_id=sid)
    again = await svc.attach_session(task_id=task["id"], session_id=sid)
    assert again["session_ids"].count(sid) == 1


# ---- 4. (user_id, code) 唯一索引 + 重试 ----------------------------------


@pytest.mark.asyncio
async def test_unique_together_enforced_at_db_level(wt_db):
    """模型 Meta 的 unique_together 真的在库里生效（裸 ORM 撞号 → IntegrityError）。"""
    uid = uuid.uuid4()
    await WorkTask.create(
        id=uuid.uuid4(), code="WT-0001", user_id=uid, title="t",
        status="todo", status_category="unstarted", priority=2,
        labels=[], custom_props={}, session_ids=[], created_by=uid,
    )
    with pytest.raises(IntegrityError):
        await WorkTask.create(
            id=uuid.uuid4(), code="WT-0001", user_id=uid, title="dup",
            status="todo", status_category="unstarted", priority=2,
            labels=[], custom_props={}, session_ids=[], created_by=uid,
        )


@pytest.mark.asyncio
async def test_create_retries_when_code_collides(wt_db, monkeypatch):
    """_gen_code 第一次给出撞号码 → create 捕获 IntegrityError 换号重试成功。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    first = await _mk(svc, uid)

    real_gen = swt._gen_code
    calls = {"n": 0}

    async def flaky_gen(u):
        calls["n"] += 1
        if calls["n"] == 1:
            return first["code"]          # 故意撞号（模拟并发取到同一个 MAX+1）
        return await real_gen(u)

    monkeypatch.setattr(swt, "_gen_code", flaky_gen)
    second = await _mk(svc, uid, title="撞号重试")
    assert calls["n"] >= 2
    assert second["code"] != first["code"]
    assert await WorkTask.filter(user_id=uuid.UUID(uid)).count() == 2


@pytest.mark.asyncio
async def test_create_gives_up_after_three_retries(wt_db, monkeypatch):
    """每次都撞号 → 重试 3 次后抛 TaskError（不静默、不死循环）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    first = await _mk(svc, uid)

    calls = {"n": 0}

    async def always_collide(u):
        calls["n"] += 1
        return first["code"]

    monkeypatch.setattr(swt, "_gen_code", always_collide)
    with pytest.raises(TaskError):
        await _mk(svc, uid, title="必然撞号")
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_codes_are_sequential_per_user(wt_db):
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    codes = [(await _mk(svc, uid, title=f"T{i}"))["code"] for i in range(3)]
    assert codes == ["WT-0001", "WT-0002", "WT-0003"]


@pytest.mark.asyncio
async def test_ensure_unique_index_is_idempotent(wt_db):
    """补索引函数可反复调用且不炸（启动序列里每次 boot 都会跑）。"""
    conn = Tortoise.get_connection("default")
    a = await ensure_work_task_code_unique_index(conn)
    b = await ensure_work_task_code_unique_index(conn)
    assert isinstance(a, list) and isinstance(b, list)
    assert b == []  # 第二次发现已有等效唯一索引 → 不再执行
    # 补完仍然生效：撞号照样 IntegrityError
    uid = uuid.uuid4()
    await WorkTask.create(
        id=uuid.uuid4(), code="WT-9999", user_id=uid, title="t",
        status="todo", status_category="unstarted", priority=2,
        labels=[], custom_props={}, session_ids=[], created_by=uid,
    )
    with pytest.raises(IntegrityError):
        await WorkTask.create(
            id=uuid.uuid4(), code="WT-9999", user_id=uid, title="dup",
            status="todo", status_category="unstarted", priority=2,
            labels=[], custom_props={}, session_ids=[], created_by=uid,
        )


# ---- 5. updated_at 显式刷新 ---------------------------------------------


@pytest.mark.asyncio
async def test_bare_queryset_update_does_not_touch_updated_at(wt_db):
    """对照组：Tortoise 的 QuerySet.update() 确实**不**触发 auto_now（bug 前提）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="对照组")
    before = _naive((await WorkTask.get(id=uuid.UUID(task["id"]))).updated_at)
    await asyncio.sleep(0.01)
    await WorkTask.filter(id=uuid.UUID(task["id"])).update(title="裸写")
    after = _naive((await WorkTask.get(id=uuid.UUID(task["id"]))).updated_at)
    assert after == before, "裸 filter().update() 不该刷新 updated_at（这正是修复的动机）"


@pytest.mark.asyncio
async def test_service_writes_refresh_updated_at(wt_db):
    """四个 service 写路径都显式刷 updated_at：transition / update /
    attach_session / mark_duplicate。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="时间刷新")
    tid = task["id"]

    async def stamped() -> datetime:
        return _naive((await WorkTask.get(id=uuid.UUID(tid))).updated_at)

    seen: dict[str, datetime] = {}
    for label, coro in (
        ("transition", lambda: svc.transition(user_id=uid, task_id=tid, to_status="in_progress")),
        ("update", lambda: svc.update(user_id=uid, task_id=tid, fields={"title": "改"})),
        ("attach", lambda: svc.attach_session(task_id=tid, session_id=str(uuid.uuid4()))),
    ):
        await asyncio.sleep(0.01)
        await coro()
        seen[label] = await stamped()
        assert seen[label] > _naive(task["updated_at"]), f"{label} 没刷新 updated_at"

    # mark_duplicate 用另一条任务（tid 已进 in_progress，仍非终态可用）
    await asyncio.sleep(0.01)
    other = await _mk(svc, uid, title="重复体")
    otid = other["id"]
    base = _naive(other["updated_at"])
    await asyncio.sleep(0.01)
    await svc.mark_duplicate(user_id=uid, task_id=otid, original_task_id=tid)
    row = await WorkTask.get(id=uuid.UUID(otid))
    assert _naive(row.updated_at) > base
    assert row.status == "cancelled"
    assert str(row.duplicate_of_id) == tid


@pytest.mark.asyncio
async def test_version_bumped_by_every_write(wt_db):
    """每个写路径都 +1 version（乐观锁的计数前提）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="版本计数")
    tid = task["id"]
    assert task["version"] == 1
    await svc.update(user_id=uid, task_id=tid, fields={"title": "x"})
    assert (await WorkTask.get(id=uuid.UUID(tid))).version == 2
    await svc.transition(user_id=uid, task_id=tid, to_status="in_progress")
    assert (await WorkTask.get(id=uuid.UUID(tid))).version == 3
    await svc.attach_session(task_id=tid, session_id=str(uuid.uuid4()))
    assert (await WorkTask.get(id=uuid.UUID(tid))).version == 4


# ---- 1. dispatch_existing 存在于 service（接口契约） ---------------------


@pytest.mark.asyncio
async def test_dispatch_existing_signature_and_noop(wt_db):
    """workflow_exec 期望的接口存在，且 keyword-only(user_id, task_id)；
    member/未指派 → 返回 action 而非抛错（run_task 记 note 不崩）。"""
    svc = WorkTaskService()
    assert callable(getattr(svc, "dispatch_existing", None)), "dispatch_existing 必须落地"

    uid = str(uuid.uuid4())
    unassigned = await _mk(svc, uid, title="未指派")
    out = await svc.dispatch_existing(user_id=uid, task_id=unassigned["id"])
    assert out["action"] == "noop"

    member = await _mk(svc, uid, title="成员承接", assignee_type="member", assignee_id="7")
    out2 = await svc.dispatch_existing(user_id=uid, task_id=member["id"])
    assert out2["action"] == "noop"

    backlog = await _mk(
        svc, uid, title="搁置", status="backlog", assignee_type="agent", assignee_id="9"
    )
    out3 = await svc.dispatch_existing(user_id=uid, task_id=backlog["id"])
    assert out3["action"] == "noop"


@pytest.mark.asyncio
async def test_dispatch_existing_unknown_task_raises(wt_db):
    svc = WorkTaskService()
    with pytest.raises(TaskError):
        await svc.dispatch_existing(user_id=str(uuid.uuid4()), task_id=str(uuid.uuid4()))


@pytest.mark.asyncio
async def test_dispatch_existing_creates_session_and_attaches(wt_db, monkeypatch):
    """agent 指派 → 经 task_service.create_task(defer_dispatch=True) 建会话并
    回写 attach_session；返回 action=start_session + session_id。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="派给 agent", assignee_type="agent", assignee_id="42")

    created: dict = {}

    async def fake_create_task(user_id, req, *, defer_dispatch=False, no_dispatch=False):
        created["user_id"] = user_id
        created["req"] = req
        created["defer_dispatch"] = defer_dispatch
        return {"id": "sess-777"}

    import user_platform.task_service as ts

    monkeypatch.setattr(ts.task_service, "create_task", fake_create_task)

    out = await svc.dispatch_existing(user_id=uid, task_id=task["id"])
    assert out["action"] == "start_session"
    assert out["session_id"] == "sess-777"
    assert created["defer_dispatch"] is True
    assert created["user_id"] == uid
    assert created["req"]["content"] == "派给 agent"

    row = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert row.session_ids == ["sess-777"]


@pytest.mark.asyncio
async def test_dispatch_existing_wraps_session_failure_as_task_error(wt_db, monkeypatch):
    """会话域炸了 → TaskError（run_task 落 dispatch_failed，任务本体保留）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="派发失败", assignee_type="agent", assignee_id="42")

    import user_platform.task_service as ts

    async def boom(*a, **kw):
        raise RuntimeError("node unreachable")

    monkeypatch.setattr(ts.task_service, "create_task", boom)
    with pytest.raises(TaskError):
        await svc.dispatch_existing(user_id=uid, task_id=task["id"])
    # 任务仍在
    assert await WorkTask.filter(id=uuid.UUID(task["id"])).exists()
