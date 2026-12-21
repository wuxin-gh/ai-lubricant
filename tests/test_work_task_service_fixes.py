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
    """sqlite::memory:，仅注册 work_task + project 模型（unique_together 由 ORM 建）。

    models_project 是给 create 路径的 `_validate_task_attrs`（按项目属性定义校验
    attrs）用的——Project 模型自包含、注册进 Tortoise 只是建表，不引其他域。"""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={
            "user_platform": [
                "user_platform.models_work_task",
                "user_platform.models_project",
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

    async def flaky_gen(u, project_id=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return first["code"]          # 故意撞号（模拟并发取到同一个 MAX+1）
        return await real_gen(u, project_id)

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

    async def always_collide(u, project_id=None):
        calls["n"] += 1
        return first["code"]

    monkeypatch.setattr(swt, "_gen_code", always_collide)
    with pytest.raises(TaskError):
        await _mk(svc, uid, title="必然撞号")
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_codes_are_sequential_per_user(wt_db):
    """无项目任务：回退旧口径（WT-xxxx，user 内自增）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    codes = [(await _mk(svc, uid, title=f"T{i}"))["code"] for i in range(3)]
    assert codes == ["WT-0001", "WT-0002", "WT-0003"]


@pytest.mark.asyncio
async def test_codes_are_sequential_per_project(wt_db):
    """有项目任务：项目内自增 TASK-001 起（补零 3 位），项目间各自从 001 计数；
    (user_id, code) 唯一索引兜底——后建的项目顺延到未被占用的号。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    p1, p2 = str(uuid.uuid4()), str(uuid.uuid4())
    codes_p1 = [(await _mk(svc, uid, title=f"P1-{i}", project_id=p1))["code"] for i in range(2)]
    assert codes_p1 == ["TASK-001", "TASK-002"]
    # 第二个项目：max(TASK-*) 是 002 → 从 003 起（唯一索引顺延，不与 p1 撞）
    code_p2 = (await _mk(svc, uid, title="P2-A", project_id=p2))["code"]
    assert code_p2 == "TASK-003"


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
    # 首条 message = 任务指针 + 自读指引（multica assignment 口径），不内嵌本体。
    assert created["req"]["content"] == (
        f"Task id: {task['id']}\n\n"
        "Start by reading the task (title, description, comments, custom attributes, "
        "acceptance criteria) with the worktask tools (`worktask.get` takes this id as "
        "`task_id`), then complete it."
    )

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


# ---- 6. acceptance_criteria / due_date（2026-11-13 新增字段） --------------


@pytest.mark.asyncio
async def test_acceptance_criteria_create_and_get(wt_db):
    """create 接受字符串数组；get / list 的返回体带上该字段（对齐 multica）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, acceptance_criteria=["登录成功", "非法输入被拒绝"])
    assert task["acceptance_criteria"] == ["登录成功", "非法输入被拒绝"]

    got = await svc.get(user_id=uid, task_id=task["id"])
    assert got["acceptance_criteria"] == ["登录成功", "非法输入被拒绝"]

    listed = await svc.list(user_id=uid)
    assert listed["items"][0]["acceptance_criteria"] == ["登录成功", "非法输入被拒绝"]


@pytest.mark.asyncio
async def test_acceptance_criteria_create_validation(wt_db):
    """非数组 / 空项 / 非字符串 / 超 50 条 / 单项超 2000 → TaskError（400）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    with pytest.raises(TaskError):
        await _mk(svc, uid, acceptance_criteria="不是数组")
    with pytest.raises(TaskError):
        await _mk(svc, uid, acceptance_criteria=["合法", "   "])
    with pytest.raises(TaskError):
        await _mk(svc, uid, acceptance_criteria=[1, 2])
    with pytest.raises(TaskError):
        await _mk(svc, uid, acceptance_criteria=["x"] * 51)
    with pytest.raises(TaskError):
        await _mk(svc, uid, acceptance_criteria=["长" * 2001])


@pytest.mark.asyncio
async def test_acceptance_criteria_update_incremental(wt_db):
    """update 按 key 增量：缺省 / 显式 None 不动；数组整体替换；[] 清空。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, acceptance_criteria=["A"])
    tid = task["id"]

    out = await svc.update(user_id=uid, task_id=tid, fields={"title": "改名"})
    assert out["acceptance_criteria"] == ["A"], "缺省 key 不动"
    out = await svc.update(user_id=uid, task_id=tid, fields={"acceptance_criteria": None})
    assert out["acceptance_criteria"] == ["A"], "显式 None 不动（与 attrs 增量口径一致）"

    out = await svc.update(
        user_id=uid, task_id=tid, fields={"acceptance_criteria": ["B", "C"]}
    )
    assert out["acceptance_criteria"] == ["B", "C"]
    out = await svc.update(user_id=uid, task_id=tid, fields={"acceptance_criteria": []})
    assert out["acceptance_criteria"] == []


@pytest.mark.asyncio
async def test_due_date_create_update_and_clear(wt_db):
    """due_date：create 接受 ISO 字符串；无效格式抛 TaskError；update 换值、
    空串清空。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, due_date="2026-12-31T18:00:00+08:00")
    assert task["due_date"] is not None
    assert task["due_date"].startswith("2026-12-31")

    with pytest.raises(TaskError):
        await _mk(svc, uid, due_date="下周三")
    with pytest.raises(TaskError):
        await svc.update(user_id=uid, task_id=task["id"], fields={"due_date": "not-a-date"})

    out = await svc.update(user_id=uid, task_id=task["id"], fields={"due_date": "2027-01-15"})
    assert out["due_date"].startswith("2027-01-15")
    out = await svc.update(user_id=uid, task_id=task["id"], fields={"due_date": ""})
    assert out["due_date"] is None


@pytest.mark.asyncio
async def test_list_order_by_due_date(wt_db):
    """order_by=due_date / -due_date 生效；非法取值静默回落默认排序。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    late = await _mk(svc, uid, title="晚", due_date="2027-03-01")
    early = await _mk(svc, uid, title="早", due_date="2027-01-01")
    none = await _mk(svc, uid, title="无期限")

    asc = await svc.list(user_id=uid, order_by="due_date")
    asc_ids = [i["id"] for i in asc["items"]]
    assert asc_ids.index(early["id"]) < asc_ids.index(late["id"])

    desc = await svc.list(user_id=uid, order_by="-due_date")
    desc_ids = [i["id"] for i in desc["items"]]
    assert desc_ids.index(late["id"]) < desc_ids.index(early["id"])

    # 白名单外取值不炸、回落默认排序（只断言能返回全部）
    fallback = await svc.list(user_id=uid, order_by="code; DROP TABLE")
    assert {i["id"] for i in fallback["items"]} == {late["id"], early["id"], none["id"]}


# ---- 自定义属性多类型（select/multiselect/text/number/date/datetime + 颜色） ----


@pytest.mark.asyncio
async def test_attrs_multiselect_and_text_number_date(wt_db):
    """六种类型各自收口：multiselect 数组逐项校验去重；text/number/date/datetime 直存；
    number 非数字报错；type 缺省按 select（存量兼容）。"""
    from user_platform.models_project import Project

    pid = uuid.uuid4()
    await Project.create(
        id=pid,
        user_id=str(uuid.uuid4()),
        name="属性项目",
        custom_attrs=[
            {"key": "env", "label": "环境", "type": "multiselect", "enum": ["web", "api", "app"]},
            {"key": "note", "label": "备注", "type": "text", "enum": []},
            {"key": "score", "label": "分数", "type": "number", "enum": []},
            {"key": "plan_at", "label": "计划", "type": "datetime", "enum": []},
            {"key": "phase", "label": "环节", "enum": ["a", "b"]},  # 缺省 select
        ],
    )
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(
        svc, uid, project_id=str(pid),
        custom_props={"attrs": {
            "env": ["web", "api", "web"],  # 去重保序
            "note": "随便写",
            "score": 42,
            "plan_at": "2026-12-01T10:00",
            "phase": "a",
        }},
    )
    attrs = task["attrs"]
    assert attrs["env"] == ["web", "api"], "multiselect 去重保序"
    assert attrs["note"] == "随便写"
    assert attrs["score"] == 42
    assert attrs["plan_at"] == "2026-12-01T10:00"
    assert attrs["phase"] == "a"

    # multiselect 收到单值自动包数组（旧数据/前端漏包兼容）
    task2 = await _mk(svc, uid, project_id=str(pid), custom_props={"attrs": {"env": "app"}})
    assert task2["attrs"]["env"] == ["app"]

    # number 非数字 → TaskError；select 越界 → TaskError
    with pytest.raises(TaskError):
        await _mk(svc, uid, project_id=str(pid), custom_props={"attrs": {"score": "abc"}})
    with pytest.raises(TaskError):
        await _mk(svc, uid, project_id=str(pid), custom_props={"attrs": {"phase": "z"}})


@pytest.mark.asyncio
async def test_attrs_colors_and_unknown_key_dropped(wt_db):
    """option_colors 仅展示用不校验；未定义 key 静默丢弃；空值（None/空串/空数组）不落。"""
    from user_platform.models_project import Project

    pid = uuid.uuid4()
    await Project.create(
        id=pid,
        user_id=str(uuid.uuid4()),
        name="颜色项目",
        custom_attrs=[
            {"key": "env", "label": "环境", "type": "multiselect", "enum": ["web", "api"],
             "option_colors": {"web": "#6366f1", "api": "#10b981"}},
        ],
    )
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(
        svc, uid, project_id=str(pid),
        custom_props={"attrs": {"env": ["web"], "ghost": "未定义被丢", "note": ""}},
    )
    assert task["attrs"] == {"env": ["web"]}


# ---- 7. blocked→done 边 + dispatch_existing 会话级去重（2026-11-21） --------


@pytest.mark.asyncio
async def test_blocked_to_done_transition_allowed(wt_db):
    """审批人可从 blocked 直接确认 done（对齐 multica workflow 成员模型）。

    此前 blocked→done 不在边表（blocked 属 started、done 属 done 类，跨类别
    只走显式边），审批人被卡死必须先绕回 in_progress/in_review——multica 的
    blocked 是 workflow 固定尾列、可直接 confirm。
    """
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="卡住后直接确认")
    await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    await svc.transition(
        user_id=uid, task_id=task["id"], to_status="blocked", reason="等用户确认口径"
    )
    out = await svc.transition(
        user_id=uid, task_id=task["id"], to_status="done", reason="口径已定，直接收口"
    )
    assert out["status"] == "done"


@pytest.mark.asyncio
async def test_blocked_transition_notifies_subscribers(wt_db, monkeypatch):
    """transition → blocked 直调 activity_notify（不再依赖 lifecycle run 存活）。"""
    import user_platform.service_collab as collab_svc

    notified: list[dict] = []

    async def fake_notify(**kw):
        notified.append(kw)
        return 1

    monkeypatch.setattr(collab_svc, "activity_notify", fake_notify)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="blocked 必达通知")
    await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    notified.clear()
    await svc.transition(
        user_id=uid, task_id=task["id"], to_status="blocked", reason="缺输入"
    )
    assert len(notified) == 1
    kw = notified[0]
    assert kw["event_type"] == "collab.status_changed"
    assert kw["to_status"] == "blocked"
    assert kw["message"] == "缺输入"


@pytest.mark.asyncio
async def test_dispatch_existing_dedupes_to_active_session(wt_db, monkeypatch):
    """同任务同 agent 已有在途会话 → dispatch_existing 不新建第二个会话。

    此前该路径裸奔（只有 assignee 指纹幂等挡同 assignee 二次派发），改派回
    同一 agent 会造出双会话并发跑（token 互踩 MCP 403），执行记录也多一条。
    """
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="改派回来", assignee_type="agent", assignee_id="42")

    import user_platform.service_work_task as swt

    async def fake_find(issue_id, agent_id):
        return ("sess-live", issue_id)

    delivered: dict = {}

    async def fake_deliver(*, session_id, owner_user_id, content):
        delivered["session_id"] = session_id
        delivered["content"] = content
        return True

    created: dict = {}

    async def fake_create_task(*a, **kw):
        created["called"] = True
        return {"id": "sess-dup"}

    import user_platform.agent_dispatch as ad_mod

    monkeypatch.setattr(ad_mod, "_find_active_issue_session", fake_find)
    monkeypatch.setattr(ad_mod, "_deliver_to_active_session", fake_deliver)
    import user_platform.task_service as ts
    monkeypatch.setattr(ts.task_service, "create_task", fake_create_task)

    out = await svc.dispatch_existing(user_id=uid, task_id=task["id"])
    assert out["action"] == "deduped"
    assert out["session_id"] == "sess-live"
    assert created.get("called") is not True  # 不新建
    assert f"Task id: {task['id']}" in delivered["content"]  # 内容已投进在途会话
    # deduped 也 attach（2026-11-22 补页面可见性）：会话 issue 绑定不换，
    # 但新任务的 session_ids 追加该会话——否则任务页执行记录为空。
    row = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert row.session_ids == ["sess-live"]


@pytest.mark.asyncio
async def test_dispatch_existing_deliver_failure_falls_through(wt_db, monkeypatch):
    """在途会话投递失败（runtime 不可用）→ 放行新建，不吞唤醒。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="投递失败放行", assignee_type="agent", assignee_id="42")

    import user_platform.service_work_task as swt

    async def fake_find(issue_id, agent_id):
        return ("sess-live", issue_id)

    async def fake_deliver(**kw):
        return False

    async def fake_create_task(*a, **kw):
        return {"id": "sess-fresh"}

    async def fake_bind(session_id, issue_id):
        return None

    import user_platform.agent_dispatch as ad_mod

    monkeypatch.setattr(ad_mod, "_find_active_issue_session", fake_find)
    monkeypatch.setattr(ad_mod, "_deliver_to_active_session", fake_deliver)
    import user_platform.task_service as ts
    monkeypatch.setattr(ts.task_service, "create_task", fake_create_task)
    monkeypatch.setattr(swt, "_bind_session_issue", fake_bind)

    out = await svc.dispatch_existing(user_id=uid, task_id=task["id"])
    assert out["action"] == "start_session"
    assert out["session_id"] == "sess-fresh"


# ---- 8. 子任务 blocked 直通通知 + 自动评论（2026-11-21 复跑实证） --------


@pytest.mark.asyncio
async def test_subtask_blocked_bypasses_inbox_gate(wt_db, monkeypatch):
    """子任务 blocked 不被"子任务闸门"吞：收件箱行必须落（管理者知情）。"""
    import user_platform.service_collab as collab_svc

    writes: list[dict] = []

    async def fake_inbox_write(**kw):
        writes.append(kw)

    monkeypatch.setattr(collab_svc, "_inbox_write", fake_inbox_write)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务")
    child = await _mk(svc, uid, title="子任务",
                      parent_task_id=parent["id"], assignee_type="agent", assignee_id="42")
    # 订阅一个成员（闸门只影响订阅者投递）
    from user_platform.models_collab import TaskSubscription

    sub = await TaskSubscription.get_or_none(task_id=uuid.UUID(child["id"]), user_id=uuid.UUID(uid))
    if sub is None:
        await TaskSubscription.create(
            id=uuid.uuid4(), task_id=uuid.UUID(child["id"]), user_id=uuid.UUID(uid), reason="creator"
        )
    await svc.transition(user_id=uid, task_id=child["id"], to_status="in_progress")
    writes.clear()
    await svc.transition(user_id=uid, task_id=child["id"], to_status="blocked", reason="设备离线")
    assert len(writes) == 1
    assert writes[0]["event_type"] == "collab.status_changed"
    assert writes[0]["to_status"] == "blocked"


@pytest.mark.asyncio
async def test_subtask_in_progress_still_gated(wt_db, monkeypatch):
    """对照：子任务普通流转仍被闸门挡（blocked 只是例外，不放开全部）。"""
    import user_platform.service_collab as collab_svc

    writes: list[dict] = []

    async def fake_inbox_write(**kw):
        writes.append(kw)

    monkeypatch.setattr(collab_svc, "_inbox_write", fake_inbox_write)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="父任务2")
    child = await _mk(svc, uid, title="子任务2", parent_task_id=parent["id"])
    from user_platform.models_collab import TaskSubscription

    sub = await TaskSubscription.get_or_none(task_id=uuid.UUID(child["id"]), user_id=uuid.UUID(uid))
    if sub is None:
        await TaskSubscription.create(
            id=uuid.uuid4(), task_id=uuid.UUID(child["id"]), user_id=uuid.UUID(uid), reason="creator"
        )
    await svc.transition(user_id=uid, task_id=child["id"], to_status="in_progress")
    assert writes == []


@pytest.mark.asyncio
async def test_blocked_transition_writes_system_comment(wt_db):
    """blocked 流转落一条 status_changed 动态（原因可读，不只藏在 reviews 里）。

    2026-11-23：blocked 自动系统评论退役（与动态事实重复），事实统一落
    ``mc_work_task_activity``——本用例改为钉住 activity 行。
    """
    from user_platform.models_collab import TaskActivity, TaskComment

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="blocked 评论")
    await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    await svc.transition(
        user_id=uid, task_id=task["id"], to_status="blocked", reason="缺测试账号"
    )
    # 不再写系统评论
    rows = await TaskComment.filter(task_id=uuid.UUID(task["id"]))
    assert [r for r in rows if r.author_id == "task-transition"] == []
    # 状态事实落 activity（reason 完整可读）
    acts = await TaskActivity.filter(
        task_id=uuid.UUID(task["id"]), action="status_changed"
    ).order_by("created_at")
    blocked = [a for a in acts if a.details.get("to") == "blocked"]
    assert len(blocked) == 1
    assert blocked[0].details["reason"] == "缺测试账号"


# ---- 2026-11-23 新增：no-op 静默 / 归档软删 / 直派路径协作规约 ----


@pytest.mark.asyncio
async def test_transition_same_status_is_silent_noop(wt_db):
    """no-op 同状态流转：静默接受、不报错、不改状态、不写动态、不唤醒（对齐 multica）。"""
    from user_platform.models_collab import TaskActivity

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="no-op")
    await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    before = await TaskActivity.filter(task_id=uuid.UUID(task["id"])).count()
    out = await svc.transition(user_id=uid, task_id=task["id"], to_status="in_progress")
    assert out.get("noop") is True
    assert out["status"] == "in_progress"
    assert out["dispatch"]["action"] == "noop"
    after = await TaskActivity.filter(task_id=uuid.UUID(task["id"])).count()
    assert after == before  # 没有新增动态


@pytest.mark.asyncio
async def test_delete_is_soft_archive(wt_db):
    """删除 = 归档（软删）：行还在、deleted_at 落时间戳；列表默认不可见。"""
    from user_platform.models_work_task import WorkTask

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="归档我")
    out = await svc.delete(user_id=uid, task_id=task["id"])
    assert out["deleted"] is True and out["archived"] is True
    row = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert row.deleted_at is not None
    listed = await svc.list(user_id=uid, limit=100, offset=0)
    assert all(i["id"] != task["id"] for i in listed["items"])


@pytest.mark.asyncio
async def test_dispatch_existing_appends_collab_protocol(wt_db, monkeypatch):
    """直派单 agent 路径也必须带协作规约（评论汇报/禁 ask_user/never done）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="直派带规约", assignee_type="agent", assignee_id="42")

    created: dict = {}

    async def fake_create_task(user_id, req, *, defer_dispatch=False, no_dispatch=False):
        created["req"] = req
        return {"id": "sess-proto"}

    import user_platform.task_service as ts

    monkeypatch.setattr(ts.task_service, "create_task", fake_create_task)
    await svc.dispatch_existing(user_id=uid, task_id=task["id"])
    prompt = created["req"].get("system_prompt") or ""
    assert "Task Communication Protocol" in prompt
    assert "Never set `done`" in prompt
