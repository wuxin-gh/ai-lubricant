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

import agent_service_v2.system_workflows as syswf  # noqa: E402
from agent_service_v2.system_workflows import (  # noqa: E402
    SYSTEM_DEF_CATEGORY,
    SYSTEM_DEF_NAME,
    build_definition,
    dispatch_task_for_issue,
    retire_runs_for_task,
)
from agent_service_v2.workflow_schema import validate_def  # noqa: E402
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
        self.failed_marks: list[dict] = []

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

    async def mark_dispatch_failed(self, **kw) -> bool:
        self.failed_marks.append(kw)
        return True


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
    from agent_service_v2.graph_workflow import _EXECUTOR_METHODS
    from agent_service_v2.workflow_schema import NODE_KINDS, _KIND_MIN_PARAMS, _WAIT_CONDITIONS

    assert "dispatch_task" in NODE_KINDS
    assert _KIND_MIN_PARAMS["dispatch_task"] == ("task_id",)
    assert _EXECUTOR_METHODS["dispatch_task"] == "run_dispatch_task"
    assert "task_state_change" in _WAIT_CONDITIONS


def test_system_def_compiles_and_loops():
    """图可编译；dispatch/wait/gate/notify 构成状态机循环节（唤醒后按状态
    重新判派或回到 wait 再停车）。"""
    from agent_service_v2.graph_workflow import compile_definition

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
    created: list[dict] = []

    async def fake_create(name, description, definition, *, user_id=None, label="",
                          retry_on_reboot=True, project_id=None, is_system=False,
                          category=None):
        created.append({"name": name, "user_id": user_id, "is_system": is_system,
                        "category": category})
        return {"id": 101, "version": 1}

    monkeypatch.setattr(syswf.workflow_store, "create_def", fake_create)

    async def no_row():
        return None

    monkeypatch.setattr(syswf, "_load_latest", no_row)
    first = await syswf.ensure_system_def()
    assert first == 101
    # 新口径：user_id=NULL + is_system=true + category='task_lifecycle'
    assert created[0]["user_id"] is None
    assert created[0]["is_system"] is True
    assert created[0]["category"] == SYSTEM_DEF_CATEGORY == "task_lifecycle"

    # 第二次（定义一致）：复用，不再 create
    async def same_row():
        return {"id": 101, "version": 1, "definition": build_definition()}

    monkeypatch.setattr(syswf, "_load_latest", same_row)
    again = await syswf.ensure_system_def()
    assert again == 101
    assert len(created) == 1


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
    # TASK-009：异常绝不能吞——必须显式落盘（转 blocked + 页面显示原因）。
    assert len(svc.failed_marks) == 1
    assert svc.failed_marks[0]["task_id"] == tid
    assert "node unreachable" in svc.failed_marks[0]["message"]


@pytest.mark.asyncio
async def test_dispatch_squad_route_failure_marks_task(monkeypatch):
    """小队路由失败（如 model_not_available_for_key）→ 不炸图、记 squad_error，
    且必须把失败显式落盘（转 blocked + 原因），任务不再无声吊死在待办。"""
    import user_platform.service_squad as ss

    async def boom(**kw):
        raise ss.SquadError("创建队员会话失败：model_not_available_for_key")

    monkeypatch.setattr(ss, "assign_to_squad", boom)
    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    squad_id = str(uuid.uuid4())
    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "squad", "assignee_id": squad_id,
                              "title": "t", "description": "d", "custom_props": {}}})
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "route_to_squad"
    assert "model_not_available_for_key" in out["squad_error"]
    assert svc.recorded == []  # 路由失败不盖指纹（否则永远判幂等、再不重派）
    assert len(svc.failed_marks) == 1
    assert svc.failed_marks[0]["task_id"] == tid
    assert "model_not_available_for_key" in svc.failed_marks[0]["message"]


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
    from agent_service_v2.workflow_service import _eval_wait_spec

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
    # 只动系统 def 家族（is_system 列，不再按 user_id 哨兵）+ args.task_id 命中
    # + 允许的活状态集合
    assert "workflow_defs" in sql
    assert "is_system = TRUE" in sql
    assert "name=$1" in sql
    assert "args @> $2::jsonb" in sql
    assert "status='cancelled'" in sql
    params = conn.execute.await_args.args[1:]
    assert params[0] == SYSTEM_DEF_NAME
    assert json.loads(params[1]) == {"task_id": "task-abc"}
    assert set(params[2]) <= {"queued", "dispatched", "running", "waiting"}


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
    from agent_service_v2 import workflow_service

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
    from agent_service_v2 import workflow_service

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
        from agent_service_v2 import workflow_service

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


# ── 7. 异常路径：分档 / 回写 / 超时善后 / 列表宽进 / 系统def只读闸 ─────────────


def test_classify_dispatch_error_waitable():
    """节点侧暂时不可达 → waitable（自动重试可恢复）。"""
    from user_platform.node_client import NodeServerUnavailable, RPCError
    from user_platform.node_client.errors import Code

    from agent_service_v2.system_workflows import (
        DISPATCH_WAITABLE,
        classify_dispatch_error,
    )

    # 直接异常
    assert classify_dispatch_error(NodeServerUnavailable("offline")) == DISPATCH_WAITABLE
    assert classify_dispatch_error(RPCError(Code.UNAVAILABLE, "heartbeat stale")) == DISPATCH_WAITABLE
    assert classify_dispatch_error(ValueError("node_server_unavailable")) == DISPATCH_WAITABLE
    # dispatch_existing 把传输异常包进 TaskError（cause 链上）——不能塌成 blocked
    wrapped = TaskError("派发会话失败")
    wrapped.__cause__ = NodeServerUnavailable("offline")
    assert classify_dispatch_error(wrapped) == DISPATCH_WAITABLE


def test_classify_dispatch_error_blocked():
    """校验类/永久拒绝/未知异常 → blocked（需人介入）。"""
    from agent_service_v2.system_workflows import (
        DISPATCH_BLOCKED,
        classify_dispatch_error,
    )

    assert classify_dispatch_error(ValueError("parent_api_key_required")) == DISPATCH_BLOCKED
    assert classify_dispatch_error(RuntimeError("anything")) == DISPATCH_BLOCKED
    assert classify_dispatch_error(TaskError("派发会话失败")) == DISPATCH_BLOCKED


@pytest.mark.asyncio
async def test_dispatch_failed_carries_dispatch_status():
    """dispatch_failed 节点输出带 dispatch_status（图输出可见），且不覆盖 issue
    状态键 ``status``。"""
    from agent_service_v2.system_workflows import (
        DISPATCH_BLOCKED,
        DISPATCH_WAITABLE,
        classify_dispatch_error,
    )

    assert classify_dispatch_error(ValueError("x")) == DISPATCH_BLOCKED  # sanity

    uid = str(uuid.uuid4())
    tid = str(uuid.uuid4())

    async def offline(*, user_id, task_id):
        from user_platform.node_client import NodeServerUnavailable

        raise NodeServerUnavailable("node offline")

    svc = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                              "assignee_type": "agent", "assignee_id": "42",
                              "title": "t", "description": "", "custom_props": {}}})
    svc.dispatch_existing = offline  # type: ignore[assignment]
    out = await dispatch_task_for_issue(task_id=tid, service=svc)
    assert out["action"] == "dispatch_failed"
    assert out["dispatch_status"] == DISPATCH_WAITABLE
    assert out["status"] == "todo"  # issue 状态键未被分档键覆盖

    async def rejected(*, user_id, task_id):
        raise ValueError("parent_api_key_required")

    svc2 = _StubService({tid: {"id": tid, "user_id": uid, "status": "todo",
                               "assignee_type": "agent", "assignee_id": "42",
                               "title": "t", "description": "", "custom_props": {}}})
    svc2.dispatch_existing = rejected  # type: ignore[assignment]
    out2 = await dispatch_task_for_issue(task_id=tid, service=svc2)
    assert out2["dispatch_status"] == DISPATCH_BLOCKED


def _mk_dispatch_stub_task(issue_id, *, status="pending", workspace_state="pending"):
    """_mark_dispatch_failed 的最小 Task stub（不连库；save/record 全 stub）。"""
    from unittest.mock import AsyncMock

    stub = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status=status,
        workspace_state=workspace_state,
        config_snapshot={},
        api_key_id=None,   # _park_task_api_key 直接 return
        issue_id=issue_id,
        save=AsyncMock(return_value=None),
    )
    return stub


@pytest.mark.asyncio
async def test_writeback_issue_dispatch_error(wt_db, monkeypatch):
    """会话域派发失败 → 合并回 issue 行 custom_props.system_dispatch.last_error：
    terminal=blocked / 可重试=waitable；assignee 指纹保留；无 issue_id 不动。"""
    from user_platform.task_service import TaskService

    notified: list[dict] = []

    async def fake_notify(*, task_id, event_type, title, message, **kw):
        notified.append({"task_id": str(task_id), "event_type": event_type,
                         "title": title, "message": message})
        return 1

    import user_platform.service_collab as sc

    monkeypatch.setattr(sc, "activity_notify", fake_notify)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    issue = await _mk(svc, uid, title="回写锚点", assignee_type="agent", assignee_id="42")
    iid = issue["id"]
    # 既有指派指纹（record_dispatch 盖的）——回写必须保留
    await WorkTask.filter(id=uuid.UUID(iid)).update(
        custom_props={"system_dispatch": {"assignee": "agent:42", "session_id": "sess-1"}}
    )

    ts = TaskService()
    stub = _mk_dispatch_stub_task(uuid.UUID(iid))
    await ts._writeback_issue_dispatch_error(stub, "节点离线：heartbeat stale", terminal=False)

    row = await WorkTask.get(id=uuid.UUID(iid))
    sd = row.custom_props["system_dispatch"]
    assert sd["assignee"] == "agent:42" and sd["session_id"] == "sess-1"  # 指纹保留
    le = sd["last_error"]
    assert le["status"] == "waitable" and le["reason"] == "dispatch_retryable"
    assert "heartbeat stale" in le["error"] and le["at"]
    assert notified == []  # 可重试不打扰人

    await ts._writeback_issue_dispatch_error(stub, "agent 已禁用", terminal=True)
    row = await WorkTask.get(id=uuid.UUID(iid))
    sd = row.custom_props["system_dispatch"]
    assert sd["assignee"] == "agent:42"  # 指纹仍保留
    assert sd["last_error"]["status"] == "blocked"
    assert sd["last_error"]["reason"] == "dispatch_terminal_rejected"
    assert len(notified) == 1 and notified[0]["task_id"] == iid
    assert notified[0]["event_type"] == "collab.status_changed"

    # 无 issue_id（自由会话）→ 回写是 no-op
    free = _mk_dispatch_stub_task(None)
    before = dict(row.custom_props)
    await ts._writeback_issue_dispatch_error(free, "x", terminal=True)
    row2 = await WorkTask.get(id=uuid.UUID(iid))
    assert row2.custom_props == before and len(notified) == 1

    # issue 行不存在（CAS 读不到行）→ 静默放弃，不抛
    ghost = _mk_dispatch_stub_task(uuid.uuid4())
    await ts._writeback_issue_dispatch_error(ghost, "x", terminal=True)
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_mark_dispatch_failed_wires_writeback(wt_db, monkeypatch):
    """_mark_dispatch_failed 尾部接线：terminal/可重试都会调回写 hook（带同一
    terminal 标志）；无 issue_id 的旧任务路径完全不进 hook（透明）。"""
    from user_platform.task_service import TaskService

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    issue = await _mk(svc, uid, title="接线锚点")
    iid = uuid.UUID(issue["id"])

    ts = TaskService()
    monkeypatch.setattr(ts, "_record_status_transition", AsyncMock())
    monkeypatch.setattr(ts, "_park_task_api_key", AsyncMock())
    calls: list[tuple] = []

    async def spy_writeback(task, message, *, terminal):
        calls.append((getattr(task, "issue_id", None), message, terminal))

    monkeypatch.setattr(ts, "_writeback_issue_dispatch_error", spy_writeback)

    stub = _mk_dispatch_stub_task(iid)
    await ts._mark_dispatch_failed(stub, "节点离线", terminal=False)
    assert calls == [(iid, "节点离线", False)]

    await ts._mark_dispatch_failed(stub, "永久拒绝", terminal=True)
    assert calls[-1] == (iid, "永久拒绝", True)

    # terminal 走 _park_task_api_key（真实分支：api_key_id 非空才 park；这里 stub）
    free = _mk_dispatch_stub_task(None)
    await ts._mark_dispatch_failed(free, "x", terminal=True)
    assert calls[-1] == (None, "x", True)  # hook 收到 issue_id=None，内部自查 no-op


@pytest.mark.asyncio
async def test_wait_timeout_finishes_and_notifies_system_only(monkeypatch):
    """超时善后：系统 def 的 waiting run 超时 → finish_run(failed) + 对 issue 发
    collab 活动通知；用户 def 同样超时只 finish，不打扰。任务状态不动（无断言
    之外的状态写路径即证明——helper 只发通知）。"""
    from agent_service_v2 import workflow_service

    sys_row = {"id": 11, "def_id": 100, "wait_spec": {"kind": "task_state_change"},
               "args": {"task_id": "sys-task"}, "wait_reason": None}
    user_row = {"id": 12, "def_id": 200, "wait_spec": {"kind": "time"},
                "args": {"task_id": "user-task"}, "wait_reason": None}

    async def fake_list_waiting(limit=200):
        return [sys_row, user_row]

    async def fake_eval(spec):
        return {"__timeout__": True, "reason": "deadline passed"}

    async def fake_get_def(def_id, version=None):
        if def_id == 100:
            return {"id": 100, "user_id": None, "is_system": True}
        return {"id": 200, "user_id": "user-1"}

    finished: list[tuple[int, str]] = []

    async def fake_finish(run_id, status, error=None):
        finished.append((run_id, status))

    notified: list[str] = []

    async def fake_notify(*, task_id, event_type, title, message, **kw):
        notified.append(str(task_id))
        return 1

    monkeypatch.setattr(workflow_service.workflow_store, "list_waiting_runs", fake_list_waiting)
    monkeypatch.setattr(workflow_service, "_eval_wait_spec", fake_eval)
    monkeypatch.setattr(workflow_service.workflow_store, "get_def", fake_get_def)
    monkeypatch.setattr(workflow_service.workflow_store, "finish_run", fake_finish)
    import user_platform.service_collab as sc

    monkeypatch.setattr(sc, "activity_notify", fake_notify)

    handled = await workflow_service.wake_scan_once(limit=10)
    assert handled == 2
    assert finished == [(11, "failed"), (12, "failed")]  # 都收口
    assert notified == ["sys-task"]  # 只有系统 def 喊人

    # 直接断言 helper 的通知文案（护栏语义）
    from agent_service_v2.workflow_service import _notify_system_timeout_if_system

    captured: list[dict] = []

    async def capture_notify(**kw):
        captured.append(kw)
        return 1

    monkeypatch.setattr(sc, "activity_notify", capture_notify)
    await _notify_system_timeout_if_system(sys_row)
    await _notify_system_timeout_if_system(user_row)
    assert [c["task_id"] for c in captured] == ["sys-task"]
    assert "30 天" in captured[0]["title"]


def test_maybe_uuid_lenient_parsing():
    """_maybe_uuid：空串/非法 → None（当没传）；合法（含带空白）→ UUID。"""
    from user_platform.service_work_task import _maybe_uuid

    assert _maybe_uuid(None) is None
    assert _maybe_uuid("") is None
    assert _maybe_uuid("   ") is None
    assert _maybe_uuid("not-a-uuid") is None
    good = str(uuid.uuid4())
    assert _maybe_uuid(good) == uuid.UUID(good)
    assert _maybe_uuid(f"  {good}  ") == uuid.UUID(good)


@pytest.mark.asyncio
async def test_list_with_bad_uuid_params_no_500(wt_db):
    """列表 500 修复：垃圾/空 UUID 查询参数当没传（宽进），不抛不 500。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    t1 = await _mk(svc, uid, title="宽进1")
    await _mk(svc, uid, title="宽进2", parent_task_id=t1["id"])

    # 垃圾参数 → 当没传 → 全量（含子任务合表）
    out = await svc.list(user_id=uid, project_id="garbage", team_id="%%%",
                         created_by="not-uuid", version_id="zz")
    assert {i["title"] for i in out["items"]} >= {"宽进1", "宽进2"}
    # 空串 → 同样当没传
    out2 = await svc.list(user_id=uid, project_id="", team_id="", parent_task_id="")
    assert out2["total"] == 2
    # 合法参数照常过滤（parent 命中子任务：include_subtasks 默认 True）
    out3 = await svc.list(user_id=uid, parent_task_id=t1["id"], include_subtasks=False)
    assert [i["title"] for i in out3["items"]] == ["宽进2"]
    # include_subtasks=False + 垃圾 parent → 顶层过滤仍生效
    out4 = await svc.list(user_id=uid, parent_task_id="garbage", include_subtasks=False)
    assert out4["total"] == 1 and out4["items"][0]["title"] == "宽进1"


def test_resolve_workflow_access_system_gate(reset_pool):
    """系统 def 访问闸（2026-11-13 页面化后）：默认（不带 allow_system）404——
    DELETE/run/export 等写/执行入口仍关死；``allow_system=True`` 对所有调用方
    放行**读**（页面展示用）；管理员改动的写路径由 PATCH 端点自带
    ``allow_system=caller is None``（见 endpoints 测试）。非系统 def 归属不变。
    判定走 is_system 数据列（is_system_def helper），旧哨兵 user_id 兜底。"""
    from fastapi import HTTPException

    from agent_service_v2.api import _resolve_workflow_access

    pool, conn = _fake_pool()
    sys_def = {"id": 999, "user_id": None, "is_system": True, "name": SYSTEM_DEF_NAME}
    conn.fetchrow = AsyncMock(return_value=sys_def)
    PostgresClient.pool = pool

    # 默认：404（写路径/列表等一切未放行入口）
    with pytest.raises(HTTPException) as e1:
        run(_resolve_workflow_access(999, None))
    assert e1.value.status_code == 404

    # allow_system + 管理员 → 放行
    d = run(_resolve_workflow_access(999, None, allow_system=True))
    assert d["id"] == 999

    # allow_system + 普通用户 → 也放行（只读展示，PATCH 端点自己限管理员）
    d2 = run(_resolve_workflow_access(999, "user-1", allow_system=True))
    assert d2["id"] == 999

    # 旧哨兵口径行（迁移没跑到）：同样被 is_system_def 兜底识别
    conn.fetchrow = AsyncMock(return_value={"id": 998, "user_id": "__system__"})
    with pytest.raises(HTTPException):
        run(_resolve_workflow_access(998, None))

    # 非 owner 用户访问非系统 def → 404（原归属规则不变）
    conn.fetchrow = AsyncMock(return_value={"id": 7, "user_id": "user-2"})
    with pytest.raises(HTTPException):
        run(_resolve_workflow_access(7, "user-1"))
    # owner 本人 → 放行
    assert run(_resolve_workflow_access(7, "user-2"))["id"] == 7


def test_workflow_endpoints_system_readonly_gate(monkeypatch):
    """端点层（2026-11-13 页面化）：系统 def 对所有调用方可读（列表默认附加、
    GET 单个放行且回包带 system:true）；PATCH 仅管理员放行（普通用户 404）；
    DELETE/run/export 不放行。"""
    from fastapi import HTTPException

    from agent_service_v2 import api
    from agent_service_v2 import workflow_store as wstore

    sys_def = {"id": 999, "user_id": None, "is_system": True, "name": SYSTEM_DEF_NAME,
               "definition": {"nodes": [], "inputs": []}}
    user_def = {"id": 7, "user_id": "user-1", "definition": {"nodes": [], "inputs": []}}

    async def fake_list_system_defs(limit=100):
        return [sys_def]

    async def fake_list_defs(owner, project_id=None, **kw):
        return [user_def]

    monkeypatch.setattr(wstore, "list_defs", fake_list_defs)
    monkeypatch.setattr(wstore, "list_system_defs", fake_list_system_defs)

    # 列表：默认（不带 include_system 参数也）附加系统 def（system:true）
    admin_rows = run(api.list_workflows(caller=None))
    sys_items = [r for r in admin_rows if r.get("system")]
    assert len(sys_items) == 1 and sys_items[0]["id"] == 999
    assert len([r for r in admin_rows if not r.get("system")]) == 1  # 用户 def 也在

    # 列表：显式 include_system=False → 只有用户 def
    plain_rows = run(api.list_workflows(caller=None, include_system=False))
    assert not any(r.get("system") for r in plain_rows) and plain_rows[0]["id"] == 7

    # 列表：普通用户也看得到系统 def（页面化：工作流页对所有人展示）
    user_rows = run(api.list_workflows(caller="user-1", include_system=True))
    assert any(r.get("system") for r in user_rows) and len(user_rows) == 2

    # GET 单个：管理员读系统 def → 放行 + system:true
    async def fake_get_def(def_id, version=None):
        return dict(sys_def) if def_id == 999 else dict(user_def)

    monkeypatch.setattr(wstore, "get_def", fake_get_def)
    # _resolve 用 fake 池（PostgresClient.pool 在本文件默认无池，真闸单独有测试）
    pool, conn = _fake_pool()
    conn.fetchrow = AsyncMock(return_value=dict(sys_def))
    PostgresClient.pool = pool
    try:
        row = run(api.get_workflow(999, caller=None))
        assert row["system"] is True

        # GET 单个：普通用户读系统 def → 也放行（页面化：可看不可改）
        row2 = run(api.get_workflow(999, caller="user-1"))
        assert row2["system"] is True
    finally:
        PostgresClient.pool = None

    # PATCH：管理员 → 放行（allow_system=True）；普通用户 → 仍 404
    seen: list[dict] = []

    async def fake_resolve(def_id, caller, **kw):
        seen.append({"caller": caller, **kw})
        if not kw.get("allow_system"):
            raise HTTPException(status_code=404, detail="workflow not found")
        return dict(sys_def)

    monkeypatch.setattr(api, "_resolve_workflow_access", fake_resolve)
    # 管理员路径会走到真实 update_def：打桩（否则要真实 PG 池 + 全图校验）。
    async def fake_update_def(def_id, definition, **kw):
        return {"id": 999, "version": 2, "name": SYSTEM_DEF_NAME, "label": ""}

    monkeypatch.setattr(wstore, "update_def", fake_update_def)
    req = api.WorkflowUpdateRequest(definition={"nodes": [], "inputs": []})
    run(api.update_workflow(999, req, caller=None))
    assert seen[-1] == {"caller": None, "allow_system": True, "need_write": True}
    with pytest.raises(HTTPException) as e3:
        run(api.update_workflow(999, req, caller="user-1"))
    assert e3.value.status_code == 404
    assert seen[-1] == {"caller": "user-1", "allow_system": False, "need_write": True}  # 普通用户：闸仍是 404

    # 对照：GET 单个确实带 allow_system=True
    seen.clear()

    async def fake_get_def2(def_id, version=None):
        return dict(sys_def)

    monkeypatch.setattr(wstore, "get_def", fake_get_def2)
    run(api.get_workflow(999, caller=None))
    assert seen == [{"caller": None, "allow_system": True}]


# ── 任务本体小改（2026-11-19）：派发首条 message = 任务指针 + 自读指引 ───────


@pytest.mark.asyncio
async def test_dispatch_existing_content_is_task_pointer_only(wt_db, monkeypatch):
    """dispatch_existing 拼派发 content：只给任务 id + 自读指引（对齐 multica
    assignment 分支）；title/description/AC 不内嵌——agent 用 worktask.get 自读。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(
        svc, uid, title="登录改造", description="实现登录",
        assignee_type="agent", assignee_id="42",
        acceptance_criteria=["登录成功", "非法输入被拒绝"],
    )
    created: dict = {}

    async def fake_create_task(user_id, req, *, defer_dispatch=False, no_dispatch=False):
        created["req"] = req
        return {"id": "sess-ac"}

    import user_platform.task_service as ts

    monkeypatch.setattr(ts.task_service, "create_task", fake_create_task)
    out = await svc.dispatch_existing(user_id=uid, task_id=task["id"])
    assert out["action"] == "start_session"
    content = created["req"]["content"]
    assert content == (
        f"Task id: {task['id']}\n\n"
        "Start by reading the task (title, description, comments, custom attributes, "
        "acceptance criteria) with the worktask tools (`worktask.get` takes this id as "
        "`task_id`), then complete it."
    )
    # 本体不内嵌：标题/描述/AC 文案都不在首条 message 里。
    for body in ("登录改造", "实现登录", "Acceptance criteria", "登录成功"):
        assert body not in content
    assert created["req"]["extra"] == {"issue_id": task["id"]}


@pytest.mark.asyncio
async def test_mark_dispatch_failed_blocks_and_records_reason(wt_db):
    """派发异常→ 任务行直接 blocked + last_error 存原因（页面可见），绝不吞异常。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    task = await _mk(svc, uid, title="派发失败落盘", assignee_type="squad", assignee_id="squad-x")
    moved = await svc.mark_dispatch_failed(
        task_id=task["id"],
        message="SquadError: 创建队员会话失败：model_not_available_for_key",
    )
    assert moved is True
    row = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert row.status == "blocked"
    assert row.status_category == "started"  # blocked 属于 started
    sd = (row.custom_props or {}).get("system_dispatch") or {}
    le = sd.get("last_error") or {}
    assert le.get("status") == "blocked"
    assert "model_not_available_for_key" in str(le.get("error") or "")
    # 幂等：已 blocked 再调一次不重复挪状态（moved=False），原因仍刷新。
    moved2 = await svc.mark_dispatch_failed(task_id=task["id"], message="again")
    assert moved2 is False
    row2 = await WorkTask.get(id=uuid.UUID(task["id"]))
    assert row2.status == "blocked"
    assert "again" in str(((row2.custom_props or {}).get("system_dispatch") or {}).get("last_error", {}).get("error"))


@pytest.mark.asyncio
async def test_advance_stage_squad_returns_wake_dispatch(wt_db):
    """父任务承接方是 squad：stage 收口（should_wake）时 wake_dispatch 给出
    route_to_squad / squad / squad_id，由调用方路由。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队父任务", assignee_type="squad", assignee_id="3")
    c1 = await _mk(svc, uid, title="第一批", parent_task_id=parent["id"], stage=1)
    await _mk(svc, uid, title="第二批", parent_task_id=parent["id"], stage=2)
    await svc.transition(user_id=uid, task_id=c1["id"], to_status="done")

    out = await svc.advance_stage(user_id=uid, parent_task_id=parent["id"])
    assert out["should_wake"] is True
    wd = out["wake_dispatch"]
    assert wd is not None
    assert wd["action"] == "route_to_squad"
    assert wd["assignee_type"] == "squad"
    assert wd["assignee_id"] == "3"

    # 对照：agent 承接口径不变（仍是 start_session / agent）
    parent2 = await _mk(svc, uid, title="agent 父任务", assignee_type="agent", assignee_id="9")
    a1 = await _mk(svc, uid, title="第一批", parent_task_id=parent2["id"], stage=1)
    await _mk(svc, uid, title="第二批", parent_task_id=parent2["id"], stage=2)
    await svc.transition(user_id=uid, task_id=a1["id"], to_status="done")
    out2 = await svc.advance_stage(user_id=uid, parent_task_id=parent2["id"])
    assert out2["wake_dispatch"]["action"] == "start_session"
    assert out2["wake_dispatch"]["assignee_type"] == "agent"


@pytest.mark.asyncio
async def test_squad_wake_fires_once_on_child_terminal(wt_db, monkeypatch):
    """防叠加：子任务终态 → transition 里 assign_to_squad 只被调一次；
    advance_stage 只给结论（不消费 wake_dispatch），不会二次唤醒。"""
    import user_platform.service_squad as squad_svc

    calls: list[dict] = []

    async def fake_assign_to_squad(**kw):
        calls.append(kw)
        return {}

    monkeypatch.setattr(squad_svc, "assign_to_squad", fake_assign_to_squad)

    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="小队父任务", assignee_type="squad", assignee_id="5")
    c1 = await _mk(svc, uid, title="唯一批", parent_task_id=parent["id"], stage=1)
    await svc.transition(user_id=uid, task_id=c1["id"], to_status="done")
    assert len(calls) == 1, f"assign_to_squad 期望恰好 1 次，实际 {len(calls)}"


@pytest.mark.asyncio
async def test_flow_nodes_carry_progress_fields(wt_db):
    """flow() 节点带 status / updated_at / due_date（同一查询带出，无 N+1）。"""
    svc = WorkTaskService()
    uid = str(uuid.uuid4())
    parent = await _mk(svc, uid, title="流程根", due_date="2030-01-01")
    child = await _mk(
        svc, uid, title="下一棒", parent_task_id=parent["id"], due_date="2030-02-01"
    )
    out = await svc.flow(user_id=uid, task_id=child["id"])
    by_id = {n["id"]: n for n in out["nodes"]}
    assert set(by_id) == {parent["id"], child["id"]}
    for tid, node in by_id.items():
        assert node["status"] == "todo"
        assert node["updated_at"], f"节点 {tid} 缺 updated_at"
    assert by_id[parent["id"]]["due_date"].startswith("2030-01-01T00:00:00")
    assert by_id[child["id"]]["due_date"].startswith("2030-02-01T00:00:00")

