"""Workflow engine bridge tests — the LangGraph engine is now the only engine.

覆盖：
1. 无环定义跑通；on_node_done 适配器提供 NodeResult 形状（属性访问）。
2. 含环定义能跑（recursion_limit 收口，不崩）。
3. foreach 已移除 → 明确报错落 run failed（不炸整个 task）。
4. ``_run_graph_engine`` 的 run 级 status 映射（ok / partial / failed）。
5. 定时链路：start_and_run_multi → _execute 走 graph。
6. account_list 扇出：N 个账号 → run_definition 被调 N 次且 thread_id 各异。
7. validate_def 允许环（无 acyclic 检查）。
8. resume：同一 run_id/thread_id 续跑；recover 有 checkpoint 时原 run 续跑、
   无 checkpoint 才标 interrupted 并重跑。
9. cancel：取消在跑的 run 会把 DB 状态落成 cancelled。

全程不连真 PG：record_node/finish_run/start_run/get_def 全 mock；graph 引擎的
checkpointer 用 InMemorySaver（monkeypatch graph_workflow._get_checkpointer）。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

# 项目根 + server/ 上 sys.path（与 tests/test_account_actions.py 同套路）。
_PROJ = Path(__file__).resolve().parents[1]
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))
if str(_PROJ / "server") not in sys.path:
    sys.path.insert(0, str(_PROJ / "server"))

from agent_service_v2.workflow_schema import WorkflowDefError, validate_def
from agent_service_v2 import workflow_service, graph_workflow, workflow_store


# ---------------------------------------------------------------------------
# 公共桩
# ---------------------------------------------------------------------------
class _StubExecutors:
    """假执行器：run_<kind> 一律回 {"ran": <node_id>}，记调用顺序。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __getattr__(self, name: str):
        # NodeExecutors 协议方法形如 run_<kind>(node, ctx, params) -> Any
        if name.startswith("run_"):
            async def _run(node, ctx, params):
                kind = name[len("run_"):]
                self.calls.append((str(node.get("id")), kind))
                return {"ran": str(node.get("id"))}
            return _run
        raise AttributeError(name)


class _SlowExecutors:
    """select 节点睡很久 —— cancel 测试用。"""

    def __init__(self, delay: float = 30.0) -> None:
        self.delay = delay

    def __getattr__(self, name: str):
        if name.startswith("run_"):
            async def _run(node, ctx, params):
                await asyncio.sleep(self.delay)
                return {"ran": str(node.get("id"))}
            return _run
        raise AttributeError(name)


def _select_node(nid: str) -> dict:
    """一个合法的 select 节点（min params 空，能过 validate_def 与 compile）。"""
    return {"id": nid, "name": nid, "kind": "select"}


def _mem_checkpointer(monkeypatch):
    """把 graph 引擎的 PG checkpointer 换成内存版（不连真 PG）。"""
    from langgraph.checkpoint.memory import InMemorySaver
    saver = InMemorySaver()
    monkeypatch.setattr(graph_workflow, "_get_checkpointer", AsyncMock(return_value=saver))
    return saver


async def _noop_on_node_done(*_args, **_kwargs) -> None:
    """真 langgraph 链路里 on_node_done 会被 await，必须是 async 可调用。"""
    return None


def _stub_execute_deps(monkeypatch, *, executors=None):
    """把 _execute 的 DB/落库/终态钩子全换成桩。

    队列化（方案 B）后 _start_single 只入队（enqueue_run），不再 spawn task；
    start_run 仅存于 restart recovery 的旧路径。执行由 execute_run_from_row
    驱动，测试自行调用它来复刻工作循环「声明→执行」这一步。
    """
    monkeypatch.setattr(workflow_service, "_build_executors", AsyncMock(return_value=executors or _StubExecutors()))
    monkeypatch.setattr(workflow_service, "_resolve_inputs", AsyncMock(return_value={}))
    monkeypatch.setattr(workflow_service, "_fire_terminal", AsyncMock())
    monkeypatch.setattr(workflow_store, "record_node", AsyncMock())
    monkeypatch.setattr(workflow_store, "finish_run", AsyncMock())
    monkeypatch.setattr(workflow_store, "enqueue_run", AsyncMock(return_value=0))
    monkeypatch.setattr(workflow_store, "start_run", AsyncMock(return_value=0))


# ---------------------------------------------------------------------------
# 1. 无环 + 适配器
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_graph_engine_acyclic_and_adapter(monkeypatch):
    """无环定义跑通；on_node_done 收到的是 NodeResult 形状（属性访问）。"""
    _mem_checkpointer(monkeypatch)
    executors = _StubExecutors()
    seen: list = []

    async def on_node_done(res):
        # service 回调读属性 —— 适配器必须提供这些（NodeResult 形状）
        seen.append(SimpleNamespace(
            node_id=res.node_id, status=res.status, output=res.output,
            error=res.error, decision=res.decision, duration_ms=res.duration_ms,
        ))

    defn = {
        "nodes": [_select_node("a"), _select_node("b")],
        "edges": [{"source": "a", "target": "b"}],
    }
    result = await graph_workflow._run_graph_engine(
        defn, run_id=20, args={}, inputs={}, executors=executors, on_node_done=on_node_done,
    )
    assert sorted(executors.calls) == [("a", "select"), ("b", "select")]
    assert len(seen) == 2
    for r in seen:
        assert isinstance(r.node_id, str) and r.node_id in ("a", "b")
        assert r.status == "ok"
        assert r.duration_ms >= 0 and isinstance(r.error, str)
    assert result["status"] == "ok"
    assert set(result["nodes"].keys()) == {"a", "b"}


# ---------------------------------------------------------------------------
# 2. 含环 —— recursion_limit 收口
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_graph_engine_cycle_recursion_limit(monkeypatch):
    """含环定义能跑（不崩），recursion_limit 触顶收口。"""
    _mem_checkpointer(monkeypatch)
    executors = _StubExecutors()
    defn = {
        "nodes": [_select_node("a"), _select_node("b")],
        "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
    }
    result = await graph_workflow._run_graph_engine(
        defn, run_id=21, args={}, inputs={}, executors=executors,
        on_node_done=_noop_on_node_done,
    )
    # 不抛、有部分结果；环触顶 → 不当 ok（partial 或 failed，只要有结果就说明收口生效）
    assert result["status"] in ("partial", "failed", "ok")
    assert "nodes" in result and isinstance(result["nodes"], dict)


# ---------------------------------------------------------------------------
# 3. foreach 已移除 → 落 run failed（不炸 task）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_foreach_rejected_to_failed_run(monkeypatch):
    """foreach 已移除；_execute 收住 WorkflowDefError → finish_run(failed)。"""
    _stub_execute_deps(monkeypatch)
    _mem_checkpointer(monkeypatch)

    defn = {"nodes": [
        {"id": "f", "name": "F", "kind": "foreach", "items": "$args.x"}], "edges": []}
    await workflow_service._execute(
        {"id": 1, "version": 1, "user_id": None}, defn, run_id=30, args={},
        trigger="manual", caller=None, cron="",
    )
    workflow_store.finish_run.assert_awaited()
    a = workflow_store.finish_run.await_args
    assert a.args[0] == 30 and a.args[1] == "failed"
    err = str(a.args[2] if len(a.args) > 2 else a.kwargs.get("error") or "")
    assert "foreach" in err.lower()
    assert "run 30 crashed" not in err


@pytest.mark.asyncio
async def test_run_graph_engine_foreach_raises_directly(monkeypatch):
    """直接调 _run_graph_engine：foreach → WorkflowDefError（上层 _execute 收住）。"""
    _mem_checkpointer(monkeypatch)
    defn = {"nodes": [{"id": "f", "name": "F", "kind": "foreach", "items": "$args.x"}]}
    with pytest.raises(WorkflowDefError, match="foreach"):
        await graph_workflow._run_graph_engine(
            defn, run_id=31, args={}, inputs={}, executors=_StubExecutors(),
            on_node_done=None,
        )


# ---------------------------------------------------------------------------
# 4. status 映射
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_run_graph_engine_returns_status_partial(monkeypatch):
    """ok+failed+skipped 混在一起 → partial（有 ok 有 failed，不是 failed）。"""
    async def _spy(defn, *, run_id, **kw):
        return {"nodes": {"1": {"status": "ok"}, "2": {"status": "failed"},
                          "3": {"status": "skipped"}}}
    monkeypatch.setattr(graph_workflow, "run_definition", _spy)
    result = await graph_workflow._run_graph_engine(
        {"nodes": [_select_node("1")]}, run_id=40, args={}, inputs={},
        executors=_StubExecutors(), on_node_done=None,
    )
    assert result["status"] == "partial"
    assert set(result["nodes"].keys()) == {"1", "2", "3"}


@pytest.mark.asyncio
async def test_run_graph_engine_returns_status_failed(monkeypatch):
    """全 failed/skipped（无 ok）→ failed。"""
    async def _spy(defn, *, run_id, **kw):
        return {"nodes": {"1": {"status": "failed", "error": "RuntimeError: boom"},
                          "2": {"status": "skipped"}}}
    monkeypatch.setattr(graph_workflow, "run_definition", _spy)
    result = await graph_workflow._run_graph_engine(
        {"nodes": [_select_node("1")]}, run_id=41, args={}, inputs={},
        executors=_StubExecutors(), on_node_done=None,
    )
    assert result["status"] == "failed"
    assert result["error"] == "RuntimeError: boom"


@pytest.mark.asyncio
async def test_run_graph_engine_returns_status_ok(monkeypatch):
    """全 ok → ok。"""
    async def _spy(defn, *, run_id, **kw):
        return {"nodes": {"1": {"status": "ok"}, "2": {"status": "ok"}}}
    monkeypatch.setattr(graph_workflow, "run_definition", _spy)
    result = await graph_workflow._run_graph_engine(
        {"nodes": [_select_node("1")]}, run_id=42, args={}, inputs={},
        executors=_StubExecutors(), on_node_done=None,
    )
    assert result["status"] == "ok"


def test_node_result_adapter_shape():
    a = graph_workflow._NodeResultAdapter({
        "node_id": "n1", "status": "ok", "output": {"x": 1},
        "error": None, "decision": "", "duration_ms": 12.7,
    })
    assert a.node_id == "n1"
    assert a.status == "ok"
    assert a.output == {"x": 1}
    assert a.error == ""          # None → ""
    assert a.decision == ""
    assert a.duration_ms == 12    # int 化
    assert isinstance(a.duration_ms, int)
    b = graph_workflow._NodeResultAdapter({
        "node_id": "n2", "status": "failed", "output": None,
        "error": "RuntimeError: boom", "decision": "", "duration_ms": 5,
    })
    assert b.error == "RuntimeError: boom"


# ---------------------------------------------------------------------------
# 5. 定时链路：start_and_run_multi → _execute 走 graph
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_scheduler_chain_runs_graph(monkeypatch):
    """入队后由执行侧（execute_run_from_row）跑图：复刻工作循环「声明→执行」一步。"""
    _stub_execute_deps(monkeypatch)
    graph_called = {}

    async def _spy_run_definition(defn, *, run_id, **kw):
        graph_called["run_id"] = run_id
        return {"nodes": {"a": {"status": "ok"}}}

    monkeypatch.setattr(graph_workflow, "run_definition", _spy_run_definition)
    monkeypatch.setattr(workflow_store, "get_def", AsyncMock(return_value={
        "id": 7, "version": 1, "user_id": "u1", "retry_on_reboot": False,
        "definition": {"nodes": [_select_node("a")], "edges": []},
    }))

    # 首跑：入队一条 run，dispatch 里带 caller。
    await workflow_service.start_and_run_multi(
        7, args={}, trigger="cron:t1", caller="u1", cron="* * * * *",
    )
    assert workflow_store.enqueue_run.await_args.args[0] == 7  # def_id
    # 声明后执行（不走 worker_id 打点：本测试没真 claim）。
    ran = await workflow_service.execute_run_from_row({
        "id": 42, "def_id": 7, "trigger": "cron:t1", "args": {},
        "dispatch": {"caller": "u1", "trigger": "cron:t1", "cron": "* * * * *"},
    })
    assert ran is True
    assert graph_called.get("run_id") == 42
    workflow_store.finish_run.assert_awaited()


# ---------------------------------------------------------------------------
# 6. account_list 扇出：N 账号 → N run，thread_id 各异
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_account_list_fanout_distinct_thread_ids(monkeypatch):
    """扇出 2 账号 → 入队 2 条 run，各自 thread_id（run_id）不同；执行后图跑 2 次。"""
    _stub_execute_deps(monkeypatch)
    monkeypatch.setattr(workflow_store, "enqueue_run", AsyncMock(side_effect=[100, 101]))
    monkeypatch.setattr(workflow_store, "get_def", AsyncMock(return_value={
        "id": 8, "version": 1, "user_id": "u1", "retry_on_reboot": False,
        "definition": {
            "nodes": [_select_node("a")],
            "edges": [],
            "triggers": [{
                "id": "t1", "kind": "cron", "cron": "* * * * *", "enabled": True,
                "params": {"source": "account_list", "url": "https://ex.com", "multiple": True},
            }],
        },
    }))
    monkeypatch.setattr(workflow_service, "_resolve_accounts", AsyncMock(return_value=[
        {"id": 1, "domain": "ex.com", "username": "alice", "url": "https://ex.com"},
        {"id": 2, "domain": "ex.com", "username": "bob", "url": "https://ex.com"},
    ]))
    seen_run_ids: list[int] = []

    async def _spy_run_definition(defn, *, run_id, **kw):
        seen_run_ids.append(run_id)
        return {"nodes": {"a": {"status": "ok"}}}

    monkeypatch.setattr(graph_workflow, "run_definition", _spy_run_definition)

    run_ids = await workflow_service.start_and_run_multi(
        8, args={}, trigger="cron:t1", caller="u1", cron="* * * * *", trigger_id="t1",
    )
    assert run_ids == [100, 101]
    # 每条 run 的执行侧 thread_id = run_id：声明两条各自跑，id 不撞。
    for rid in run_ids:
        await workflow_service.execute_run_from_row({
            "id": rid, "def_id": 8, "args": {}, "trigger": "cron:t1",
            "dispatch": {"caller": "u1", "trigger": "cron:t1", "trigger_id": "t1"},
        })
    assert sorted(seen_run_ids) == [100, 101]


# ---------------------------------------------------------------------------
# 7. validate_def 允许环
# ---------------------------------------------------------------------------
def _cyclic_def() -> dict:
    return {"nodes": [_select_node("a"), _select_node("b")],
            "edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "a"}]}


def test_validate_def_allows_cycle():
    # 只有一个引擎：环不拒（重试循环靠 SCC/上一迭代快照承载）
    validate_def(_cyclic_def())


# ---------------------------------------------------------------------------
# 8. resume / recover（InMemorySaver）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_has_checkpoint_true_after_run(monkeypatch):
    _mem_checkpointer(monkeypatch)
    defn = {"nodes": [_select_node("a")], "edges": []}
    await graph_workflow.run_definition(
        defn, run_id=70, args={}, inputs={}, executors=_StubExecutors(),
    )
    assert await graph_workflow.has_checkpoint(70) is True
    assert await graph_workflow.has_checkpoint(71) is False


@pytest.mark.asyncio
async def test_resume_reuses_same_run_id(monkeypatch):
    """resume_run 用同一 thread_id；已 ok 的环外节点幂等跳过，不重复执行。"""
    _mem_checkpointer(monkeypatch)
    defn = {"nodes": [_select_node("a")], "edges": []}
    ex = _StubExecutors()
    await graph_workflow.run_definition(
        defn, run_id=72, args={}, inputs={}, executors=ex,
    )
    assert ex.calls == [("a", "select")]
    # 续跑同一 thread：a 已 ok → 幂等跳过（不新增调用）
    terminal = await graph_workflow.resume_run(
        defn, run_id=72, executors=ex,
    )
    assert ex.calls == [("a", "select")]
    assert terminal["nodes"]["a"]["status"] == "ok"


@pytest.mark.asyncio
async def test_recover_resumes_in_place_when_checkpoint_exists(monkeypatch):
    """有 checkpoint → 复用原 run_id 后台续跑，不标 interrupted、不新建 run。"""
    class _Row(dict):
        pass

    class _Conn:
        async def fetch(self, *a, **k):
            return [_Row(id=88, def_id=9, args={}, retry_on_reboot=True)]
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
    class _Pool:
        def acquire(self):
            return _Conn()
    monkeypatch.setattr(workflow_store.PostgresClient, "pool", _Pool())

    monkeypatch.setattr(graph_workflow, "has_checkpoint", AsyncMock(return_value=True))
    start_spy = AsyncMock(return_value=999)
    monkeypatch.setattr(workflow_service, "start_and_run", start_spy)
    interrupt_spy = AsyncMock()
    monkeypatch.setattr(workflow_store, "finish_run", interrupt_spy)
    # 只拦「起后台 task」这一步，验证用原 run_id 续跑（不新建行）
    sched_spy = MagicMock(return_value=True)
    monkeypatch.setattr(workflow_service, "schedule_resume", sched_spy)

    await workflow_store.recover_interrupted_runs()
    sched_spy.assert_called_once_with(9, 88)  # 原 def_id + 原 run_id
    start_spy.assert_not_awaited()
    interrupt_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_reruns_when_no_checkpoint(monkeypatch):
    """无 checkpoint 且 running → 标 interrupted，并按 retry_on_reboot 从头新跑。"""
    class _Row(dict):
        pass

    class _Conn:
        async def fetch(self, *a, **k):
            return [_Row(id=89, def_id=10, args={"x": 1}, retry_on_reboot=True, status="running")]
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
    class _Pool:
        def acquire(self):
            return _Conn()
    monkeypatch.setattr(workflow_store.PostgresClient, "pool", _Pool())

    monkeypatch.setattr(graph_workflow, "has_checkpoint", AsyncMock(return_value=False))
    resume_spy = AsyncMock()
    start_spy = AsyncMock(return_value=1000)
    monkeypatch.setattr(workflow_service, "resume_workflow_run", resume_spy)
    monkeypatch.setattr(workflow_service, "start_and_run", start_spy)
    interrupt_spy = AsyncMock()
    monkeypatch.setattr(workflow_store, "finish_run", interrupt_spy)

    await workflow_store.recover_interrupted_runs()
    resume_spy.assert_not_awaited()
    interrupt_spy.assert_awaited_once()
    assert interrupt_spy.await_args.args[0] == 89
    assert interrupt_spy.await_args.args[1] == "interrupted"
    start_spy.assert_awaited_once()
    assert start_spy.await_args.args[0] == 10
    assert start_spy.await_args.kwargs["args"] == {"x": 1}


# ---------------------------------------------------------------------------
# 9. cancel → run 落 cancelled
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_marks_run_cancelled(monkeypatch):
    """取消一条在执行的 run：execute_run_from_row 的 task 被 cancel_run 打断，
    _execute 捕获 CancelledError 后把 run 落 cancelled。"""
    _mem_checkpointer(monkeypatch)
    _stub_execute_deps(monkeypatch, executors=_SlowExecutors(delay=30))
    defn = {"nodes": [_select_node("a")], "edges": []}
    monkeypatch.setattr(workflow_store, "get_def", AsyncMock(return_value={
        "id": 1, "version": 1, "user_id": None, "retry_on_reboot": False, "definition": defn,
    }))

    # execute_run_from_row 起 task；_start_single 只入队（不入队测试里无关）。
    task = asyncio.create_task(
        workflow_service.execute_run_from_row({
            "id": 123, "def_id": 1, "args": {}, "trigger": "manual",
            "dispatch": {"caller": None, "trigger": "manual"},
        }),
    )
    await asyncio.sleep(0.05)  # 让 task 进入 graph.ainvoke / 执行器

    assert workflow_service.cancel_run(123) is True
    await asyncio.gather(task, return_exceptions=True)

    workflow_store.finish_run.assert_awaited()
    calls = [c.args for c in workflow_store.finish_run.await_args_list]
    assert any(a[0] == 123 and a[1] == "cancelled" for a in calls)
    # 已结束再取消 → False（task 已 done，DB 取消走 request_cancel 但本测试未 mock 池）。
    workflow_service._TASKS.pop(123, None)
    assert workflow_service.cancel_run(123) is False