"""系统工作流驱动任务（system:work-task-lifecycle）的行为测试。

运行：``.venv/Scripts/python.exe -m pytest tests/test_system_work_task_flow.py -q``

覆盖：
1. def 本体：build_definition 通过 validate_def；图可编译（入口 dispatch、
   wait/gate/notify 成环 = 状态机循环节）；节点注册表齐全。
2. ensure_system_def 幂等：首次 create；定义一致 → 复用不再写；定义漂移 → 存新版本。
3. dispatch_task 四分支（agent/squad/member/未指派·backlog）+ 改派幂等
   （custom_props.system_dispatch 指纹相同则跳过——防自激励）。
4. 唤醒收敛（防自激励的另一半）：task_review_leave 判据在「状态未变」时不唤醒、
   「状态变化」时给出 to ——同一 run 被 wake 后重新走到 wait 再停车即收敛。
5. 终态收口：retire_runs_for_task 的 SQL 只打系统 def 家族 + args.task_id 命中。
6. routes 删手写派发后：create/transition 不再直接建会话，而是起/唤醒系统 run
   （mock start_and_run / wake / retire 断言调用）。

真实图执行跑不了（环境缺 langgraph，预先存在）——引擎层契约绿即可。
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

_PROJECT = Path(__file__).resolve().parents[1]
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))
if str(_PROJECT / "server") not in sys.path:
    sys.path.insert(0, str(_PROJECT / "server"))

from tortoise import Tortoise  # noqa: E402

import agent.system_workflows as syswf  # noqa: E402
from agent.system_workflows import (  # noqa: E402
    SYSTEM_DEF_NAME,
    SYSTEM_OWNER,
    build_definition,
    dispatch_task_for_issue,
    retire_runs_for_task,
)
from agent.workflow_schema import validate_def  # noqa: E402
from db import PostgresClient  # noqa: E402
from user_platform.models_work_task import WorkTask  # noqa: E402
from user_platform.service_work_task import (  # noqa: E402
    TaskError,
    WorkTaskService,
)


def run(coro):
    return asyncio.run(coro)


# ── fixtures ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def wt_db():
    """sqlite::memory:，仅注册 work_task 模型（同 test_work_task_service_fixes）。"""
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"user_platform": ["user_platform.models_work_task"]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture
def reset_pool():
    original = PostgresClient.pool
    PostgresClient.pool = None
    yield
    PostgresClient.pool = original


@pytest.fixture(autouse=True)
def _reset_def_cache(monkeypatch):
    """每个用例独立的进程内 def_id 缓存。"""
    monkeypatch.setattr(syswf, "_SYSTEM_DEF_ID", None)
    yield
    monkeypatch.setattr(syswf, "_SYSTEM_DEF_ID", None)


def _fake_pool():
    conn = AsyncMock()
    pool = MagicMock()
    # ``async with pool.acquire()`` 是普通同步上下文管理器（asyncpg 风格）。
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    return pool, conn


class _StubService:
    """dispatch_task_for_issue 的 service stub（不连库）。"""

    def __init__(self, tasks: dict[str, dict]):
        self.tasks = tasks
        self.dispatched: list[tuple[str, str]] = []
        self.recorded: list[dict] = []

    async def get_unscoped(self, task_id: str) -> dict:
        task = self.tasks.get(str(task_id))
        if task is None:
            raise TaskError("任务不存在")
        return task

    async def dispatch_existing(self, *, user_id: str, task_id: str) -> dict:
        self.dispatched.append((user_id, str(task_id)))
        return {"action": "start_session", "session_id": f"sess-{task_id}", "env_id": None}

    async def record_dispatch(self, **kw) -> dict:
        self.recorded.append(kw)
        return self.tasks[str(kw["task_id"])]


async def _mk(svc: WorkTaskService, uid: str, **kw):
    return await svc.create(user_id=uid, title=kw.pop("title", "任务"), start_lifecycle=False, **kw)


# ── 1. def 本体 ──────────────────────────────────────────────────────────────


def test_system_def_passes_validate_def():
    defn = build_definition()
    validate_def(defn)  # 不抛 = 通过
    ids = {n["id"] for n in defn["nodes"]}
    assert {"dispatch", "wait", "gate", "notify_review", "notify_blocked",
            "notify_member", "done_leaf"} <= ids
    # 防自激励：系统 def 里不允许出现 transition_task（run 自己改状态会自喂）。
    kinds = {n["kind"] for n in defn["nodes"]}
    assert "transition_task" not in kinds


def test_system_def_kinds_registered():
    from agent.graph_workflow import _EXECUTOR_METHODS
    from agent.workflow_schema import NODE_KINDS, _KIND_MIN_PARAMS, _WAIT_CONDITIONS

    assert "dispatch_task" in NODE_KINDS
    assert _KIND_MIN_PARAMS["dispatch_task"] == ("task_id",)
    assert _EXECUTOR_METHODS["dispatch_task"] == "run_dispatch_task"
    assert "task_state_change" in _WAIT_CONDITIONS


def test_system_def_compiles_and_loops():
    """图可编译；dispatch/wait/gate/notify 构成状态机循环节（唤醒后按状态
    重新判派或回到 wait 再停车）。"""
    from agent.graph_workflow import compile_definition

    compiled = compile_definition(build_definition())
    assert compiled.cyclic_nodes == {
        "dispatch", "wait", "gate", "notify_member", "notify_review", "notify_blocked"}
    roots = [nid for nid in compiled.by_id if not compiled.incoming[nid]]
    # 纯环图没有无入边根；graph_workflow 按定义首节点（dispatch）作种子。
    assert roots == []
    assert next(iter(compiled.by_id)) == "dispatch"


def test_system_def_inputs_declared():
    defn = build_definition()
    keys = {i["key"] for i in defn["inputs"]}
    assert keys == {"task_id", "event"}
    assert next(i for i in defn["inputs"] if i["key"] == "task_id")["required"] is True


# ── 2. ensure_system_def 幂等 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ensure_system_def_creates_once_then_reuses(monkeypatch):
    created = {"n": 0}

    async def fake_create(name, description, definition, *, user_id=None, label="", retry_on_reboot=True, project_id=None):
        created["n"] += 1
        return {"id": 101, "version": 1}

    monkeypatch.setattr(syswf.workflow_store, "create_def", fake_create)

    async def no_row():
        return None

    monkeypatch.setattr(syswf, "_load_latest", no_row)
    first = await syswf.ensure_system_def()
    assert first == 101
    assert created["n"] == 1

    # 第二次（定义一致）：复用，不再 create
    async def same_row():
        return {"id": 101, "version": 1, "definition": build_definition()}

    monkeypatch.setattr(syswf, "_load_latest", same_row)
    again = await syswf.ensure_system_def()
    assert again == 101
    assert created["n"] == 1


@pytest.mark.asyncio
async def test_ensure_system_def_bumps_version_when_definition_drifts(monkeypatch):
    updated = {"n": 0}

    async def fake_update(def_id, definition, description=None, label=None, retry_on_reboot=None):
        updated["n"] += 1
        return {"id": 202, "version": 3}

    monkeypatch.setattr(syswf.workflow_store, "update_def", fake_update)

    async def stale_row():
        return {"id": 201, "version": 2, "definition": {"nodes": [], "inputs": []}}

    monkeypatch.setattr(syswf, "_load_latest", stale_row)
    got = await syswf.ensure_system_def()
    assert got == 202
    assert updated["n"] == 1


@pytest.mark.asyncio
async def test_get_system_def_id_is_cached(monkeypatch):
    async def same_row():
        return {"id": 55, "version": 1, "definition": build_definition()}

    monkeypatch.setattr(syswf, "_load_latest", same_row)
    assert await syswf.get_system_def_id() == 55
    # 缓存命中后不再查库
    async def boom():
        raise AssertionError("should not hit db again")

    monkeypatch.setattr(syswf, "_load_latest", boom)
    assert await syswf.get_system_def_id() == 55


# ── 3. dispatch_task 四分支 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_agent_branch_creates_session(monkeypatch):
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "agent", "assignee_id": "42",
                              "title": "t", "description": "d", "custom_props": {}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "start_session"
    assert out["owner_id"] == uid
    assert svc.dispatched == [(uid, tid)]
    assert svc.recorded[0]["session_id"] == f"sess-{tid}"


@pytest.mark.asyncio
async def test_dispatch_is_idempotent_on_same_assignee(monkeypatch):
    """改派幂等（防自激励）：指纹相同且已派过 → 不再建会话。"""
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "agent", "assignee_id": "42",
                              "title": "t", "description": "",
                              "custom_props": {"system_dispatch": {
                                  "assignee": "agent:42", "session_id": "sess-1"}}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "noop"
    assert "already dispatched" in out["reason"]
    assert svc.dispatched == []


@pytest.mark.asyncio
async def test_dispatch_member_branch_stamps_for_notify_node(monkeypatch):
    """member 承接：dispatch 节点只盖指纹（真正的 collab.assigned 通知由图的
    notify 节点按出边发出），不建会话。"""
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "member", "assignee_id": uid,
                              "title": "t", "description": "d", "custom_props": {}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "notify_member"
    assert svc.dispatched == []  # member 不建会话
    assert svc.recorded[0]["assignee_type"] == "member"

    # 幂等：指纹已盖（notified=True）→ 重入不再重复盖（图也不会再走到 notify_member）。
    svc.tasks[tid]["custom_props"] = {
        "system_dispatch": {"assignee": f"member:{uid}", "notified": True}}
    out2 = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out2["action"] == "noop"
    assert len(svc.recorded) == 1


@pytest.mark.asyncio
async def test_dispatch_agent_failure_does_not_crash_run(monkeypatch):
    """会话域炸了 → action='dispatch_failed' 记原因，不抛（run 保留，任务可手动推进）。"""
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "agent", "assignee_id": "42",
                              "title": "t", "description": "", "custom_props": {}}})

    async def boom(*, user_id, task_id):
        raise RuntimeError("node unreachable")

    svc.dispatch_existing = boom  # type: ignore[assignment]
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "dispatch_failed"
    assert "node unreachable" in out["error"]
    assert svc.recorded == []  # 没盖指纹，下次状态变化可重试


@pytest.mark.asyncio
async def test_dispatch_squad_branch_routes_to_leader(monkeypatch):
    routed = {}

    async def fake_assign(**kw):
        routed.update(kw)
        return {"routed_to": None, "run_started": True}

    import user_platform.service_squad as ss

    monkeypatch.setattr(ss, "assign_to_squad", fake_assign)
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    squad_id = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "squad", "assignee_id": squad_id,
                              "title": "t", "description": "d", "custom_props": {}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "route_to_squad"
    assert out["squad"]["run_started"] is True
    assert routed["squad_id"] == squad_id
    assert routed["task_id"] == tid
    assert routed["requester_id"] == uid
    assert svc.recorded[0]["routed"] is True


@pytest.mark.asyncio
async def test_dispatch_unassigned_and_backlog_are_noop():
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": None, "assignee_id": None,
                              "title": "t", "description": "", "custom_props": {}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "noop"
    assert svc.dispatched == []

    tid2 = str(uuid.uuid4())
    svc2 = _StubService({tid2: {"id": tid2, "user_id": uid, "status": "backlog",
                                "assignee_type": "agent", "assignee_id": "9",
                                "title": "t", "description": "", "custom_props": {}}})
    out2 = await dispatch_task_for_issue(task_id=tid2, service=svc2)
    assert out2["action"] == "noop"  # backlog 不触发执行
    assert svc2.dispatched == []


@pytest.mark.asyncio
async def test_dispatch_redispatches_on_assignee_change():
    """改派（指纹变化）→ 幂等再入重新分派。"""
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "agent", "assignee_id": "77",
                              "title": "t", "description": "",
                              "custom_props": {"system_dispatch": {
                                  "assignee": "agent:42", "session_id": "sess-1"}}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "start_session"
    assert svc.dispatched == [(uid, tid)]


# ── 4. 唤醒收敛（防自激励的另一半） ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_state_change_wait_does_not_self_wake(wt_db):
    """task_review_leave 判据：状态未变 → 不唤醒（None）；变了 → 带 to。

    这就是「同一 run 被 wake 后重新走到 wait 再停车即收敛」的证据：parked 时
    pending_status == 当前状态，只有外部 transition 才能让它醒来。"""
    from agent.workflow_service import _eval_wait_spec

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="自激励验证")
    tid = task["id"]
    spec = {"kind": "task_review_leave", "task_id": tid,
            "pending_status": "todo", "__owner__": uid, "deadline": 0, "timeout_s": 0}
    assert await _eval_wait_spec(spec) is None  # 停车中、状态未变 → 不唤醒
    await svc.transition(user_id=uid, task_id=tid, to_status="in_progress")
    verdict = await _eval_wait_spec(spec)
    assert verdict and verdict.get("to") == "in_progress"


# ── 5. 终态收口的查询逻辑 ────────────────────────────────────────────────────


def test_retire_runs_targets_system_family_only(reset_pool):
    pool, conn = _fake_pool()
    conn.execute = AsyncMock(return_value="UPDATE 3")
    PostgresClient.pool = pool

    n = run(retire_runs_for_task("task-abc"))
    assert n == 3
    sql = conn.execute.await_args.args[0]
    # 只动系统 def 家族 + args.task_id 命中 + 允许的活状态集合
    assert "workflow_defs WHERE user_id=$1 AND name=$2" in sql
    assert "args @> $3::jsonb" in sql
    assert "status='cancelled'" in sql
    params = conn.execute.await_args.args[1:]
    assert params[0] == SYSTEM_OWNER and params[1] == SYSTEM_DEF_NAME
    assert json.loads(params[2]) == {"task_id": "task-abc"}
    assert set(params[3]) <= {"queued", "dispatched", "running", "waiting"}


def test_retire_runs_zero_when_nothing_matched(reset_pool):
    pool, conn = _fake_pool()
    conn.execute = AsyncMock(return_value="UPDATE 0")
    PostgresClient.pool = pool
    assert run(retire_runs_for_task("task-none")) == 0


def test_retire_runs_without_pool_is_noop(reset_pool):
    PostgresClient.pool = None
    assert run(retire_runs_for_task("t")) == 0


# ── 6. routes / service 接线 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_starts_lifecycle_run_not_session(wt_db, monkeypatch):
    """routes 删手写派发后：create 起系统 run，不再直接建会话。"""
    import user_platform.routes_work_task as routes
    from agent import workflow_service

    assert getattr(routes, "_maybe_dispatch_session", None) is None, "手写派发必须已删"

    started: list[tuple[str, str]] = []

    async def fake_start(task_id, event):
        started.append((str(task_id), str(event)))
        return 9001

    monkeypatch.setattr(syswf, "start_lifecycle_run", fake_start)

    uid = str(uuid.uuid4())
    req = routes.WorkTaskCreateReq(title="系统流派发", assignee_type="agent", assignee_id="42")
    out = await routes.create_work_task(req, SimpleNamespace(id=uuid.UUID(uid)))
    assert started == [(out["id"], "created")]
    assert "dispatch_result" not in out


@pytest.mark.asyncio
async def test_transition_wakes_then_terminal_retires(wt_db, monkeypatch):
    """非终态 → 唤醒同一 parked run（不起第二条）；终态 → 收口。"""
    import user_platform.routes_work_task as routes
    from agent import workflow_service

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="流转验证")
    tid = task["id"]

    wakes, retires = [], []

    async def fake_wake(task_id):
        wakes.append(str(task_id))
        return 0

    async def fake_retire(task_id, **kw):
        retires.append((str(task_id), kw))
        return 1

    monkeypatch.setattr(workflow_service, "wake_runs_for_task", fake_wake)
    monkeypatch.setattr(syswf, "retire_runs_for_task", fake_retire)

    await routes.transition_work_task(
        tid, routes.WorkTaskTransitionReq(to_status="in_progress"),
        SimpleNamespace(id=uuid.UUID(uid)),
    )
    assert wakes == [tid] and retires == []

    await routes.transition_work_task(
        tid, routes.WorkTaskTransitionReq(to_status="done"),
        SimpleNamespace(id=uuid.UUID(uid)),
    )
    assert retires and retires[-1][0] == tid


@pytest.mark.asyncio
async def test_patch_assignee_starts_assigned_run(wt_db, monkeypatch):
    """PATCH 改 assignee → 收口旧 run + 起一条 assigned 事件的新 run（multica 语义）。"""
    import user_platform.routes_work_task as routes

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="改派验证")
    tid = task["id"]

    started, retired = [], []

    async def fake_start(task_id, event):
        started.append((str(task_id), str(event)))
        return 9002

    async def fake_retire(task_id, **kw):
        retired.append(str(task_id))
        return 1

    monkeypatch.setattr(syswf, "start_lifecycle_run", fake_start)
    monkeypatch.setattr(syswf, "retire_runs_for_task", fake_retire)

    out = await routes.update_work_task(
        tid,
        routes.WorkTaskUpdateReq(assignee_type="agent", assignee_id="42"),
        SimpleNamespace(id=uuid.UUID(uid)),
    )
    assert out["assignee_type"] == "agent"
    assert retired == [tid]
    assert started == [(tid, "assigned")]


@pytest.mark.asyncio
async def test_start_lifecycle_run_uses_system_trigger(monkeypatch):
    """start_lifecycle_run 的入队形状：def_id=系统 def、trigger=system、args 带 task_id/event。"""
    from db import PostgresClient
    from unittest.mock import MagicMock

    # sqlite 内存库：PostgresClient.pool 必须存在 start_lifecycle_run 才会真的调 start_and_run
    pool = MagicMock()
    PostgresClient.pool = pool
    try:
        from agent import workflow_service

        calls: dict = {}

        async def fake_start(def_id, *, args=None, version=None, trigger="manual", caller=None, **kw):
            calls.update({"def_id": def_id, "args": args, "trigger": trigger, "caller": caller})
            return 777

        monkeypatch.setattr(workflow_service, "start_and_run", fake_start)

        async def fake_def_id():
            return 55

        monkeypatch.setattr(syswf, "get_system_def_id", fake_def_id)
        rid = await syswf.start_lifecycle_run("task-xyz", "created")
        assert rid == 777
        assert calls == {"def_id": 55, "args": {"task_id": "task-xyz", "event": "created"},
                         "trigger": "system", "caller": None}
    finally:
        PostgresClient.pool = None


@pytest.mark.asyncio
async def test_start_lifecycle_run_skips_when_no_def(wt_db, monkeypatch):
    async def none_def():
        return None

    monkeypatch.setattr(syswf, "get_system_def_id", none_def)
    assert await syswf.start_lifecycle_run("t", "created") is None
