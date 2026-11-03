"""工作流队列（方案 B）——store 原语 + service 调度循环的隔离测试。

不连真 PG：mock ``PostgresClient.pool`` 断言 SQL/参数，或用纯函数测 dispatch
信封的往返。真正的「跨进程声明/心跳/回收」端到端行为属于集成测试范畴（要有真
PG + 多进程），这里守的是**契约**：status 门、dispatch 信封字段、并发闸、停止语义。
"""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "server") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "server"))

from agent_service_v2 import workflow_service, workflow_store
from db import PostgresClient


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def reset_pool():
    original = PostgresClient.pool
    PostgresClient.pool = None
    yield
    PostgresClient.pool = original


def _fake_pool():
    conn = AsyncMock()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    return pool, conn


# ── store 原语 ────────────────────────────────────────────────────────────────

def test_ensure_queue_columns_issues_all_ddl(reset_pool):
    """队列列补齐：4 个 ALTER 列 + 2 个部分索引，全部 IF NOT EXISTS（幂等）。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    run(workflow_store.ensure_queue_columns())

    sqls = [c.args[0] for c in conn.execute.await_args_list]
    joined = "\n".join(sqls)
    for col in ("dispatch", "worker_id", "last_heartbeat_at", "cancel_requested"):
        assert col in joined, f"缺列 DDL: {col}"
    assert "ix_workflow_runs_queued" in joined
    assert "ix_workflow_runs_alive" in joined
    # 幂等：每条都是 IF NOT EXISTS（重复启动零副作用）。
    assert all("IF NOT EXISTS" in s for s in sqls), sqls


def test_enqueue_run_writes_queued_with_dispatch(reset_pool):
    """enqueue 落 status='queued' 且 dispatch JSON 带上执行上下文。"""
    pool, conn = _fake_pool()
    conn.fetchval = AsyncMock(return_value=42)
    PostgresClient.pool = pool

    dispatch = {"caller": "u-1", "trigger_id": "cron-1", "prepare_item": {"username": "a"}}
    rid = run(workflow_store.enqueue_run(7, 3, "cron", {"x": 1}, dispatch))
    assert rid == 42

    args, kwargs = conn.fetchval.await_args
    sql = args[0]
    assert "'queued'" in sql
    assert "dispatch" in sql
    # 参数顺序：(def_id, version, trigger, args_json, dispatch_json, runtime_target)
    _, version, trigger, args_json, dispatch_json, _rt = args[1:]
    assert version == 3 and trigger == "cron"
    assert json.loads(args_json) == {"x": 1}
    assert json.loads(dispatch_json) == dispatch


def test_claim_next_run_parses_and_scopes_unscoped(reset_pool):
    """claim 返回解析后的 args/dispatch；无 target_runtime 时只吃无目标行。"""
    pool, conn = _fake_pool()
    conn.fetchrow = AsyncMock(return_value={
        "id": 5, "def_id": 2, "version": 1, "trigger": "manual",
        "args": json.dumps({"k": "v"}), "dispatch": json.dumps({"caller": "u"}),
        "status": "dispatched",
    })
    PostgresClient.pool = pool

    row = run(workflow_store.claim_next_run("w-1"))
    assert row["id"] == 5
    assert row["args"] == {"k": "v"}
    assert row["dispatch"] == {"caller": "u"}
    # 无 target → SQL 限定 runtime_target IS NULL（不抢走定向 run）。
    sql = conn.fetchrow.await_args.args[0]
    assert "runtime_target IS NULL" in sql
    assert "SKIP LOCKED" in sql


def test_claim_next_run_empty_queue_returns_none(reset_pool):
    pool, conn = _fake_pool()
    conn.fetchrow = AsyncMock(return_value=None)
    PostgresClient.pool = pool
    assert run(workflow_store.claim_next_run("w-1")) is None


def test_enqueue_run_sets_runtime_target_for_run_session(reset_pool):
    """def 含 run_session 节点 → runtime_target='main'（ModelClientPool 主进程专属）。"""
    definition = {"nodes": [{"id": "n1", "name": "s", "kind": "run_session", "params": {}}]}
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchval = AsyncMock(return_value=42)

    run(workflow_service._start_single(
        {"id": 7, "version": 3}, definition, {},
        trigger="cron", caller="u", cron="* * * * *", trigger_id="cron-1",
        single_account=None,
    ))
    assert conn.fetchval.await_args.args[-1] == "main", "run_session 节点的 run 必须路由回主进程"


def test_enqueue_run_sets_runtime_target_for_run_mcp(reset_pool):
    """def 含 run_mcp 节点 → runtime_target='main'（MCP registry + 扩展连接）。"""
    definition = {"nodes": [{"id": "n1", "name": "m", "kind": "run_mcp", "params": {}}]}
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchval = AsyncMock(return_value=42)

    run(workflow_service._start_single(
        {"id": 7, "version": 3}, definition, {},
        trigger="cron", caller="u", cron="* * * * *", trigger_id="cron-1",
        single_account=None,
    ))
    assert conn.fetchval.await_args.args[-1] == "main"


def test_enqueue_run_sets_runtime_target_for_web_browser(reset_pool):
    """web 浏览器分支（非 read_page，或 read_page 带 tab）→ runtime_target='main'。"""
    for params in ({"operation": "navigate"}, {"operation": "read_page", "tab": "t1"}):
        definition = {"nodes": [{"id": "n1", "name": "w", "kind": "web", "params": dict(params)}]}
        pool, conn = _fake_pool()
        PostgresClient.pool = pool
        conn.fetchval = AsyncMock(return_value=42)

        run(workflow_service._start_single(
            {"id": 7, "version": 3}, definition, {},
            trigger="cron", caller="u", cron="* * * * *", trigger_id="cron-1",
            single_account=None,
        ))
        assert conn.fetchval.await_args.args[-1] == "main", params


def test_enqueue_run_no_runtime_target_for_web_read_page(reset_pool):
    """web 纯 read_page 无 tab（aiohttp 直连）→ 不打 target，独立 worker 可跑。"""
    definition = {"nodes": [{"id": "n1", "name": "w", "kind": "web", "params": {"operation": "read_page"}}]}
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchval = AsyncMock(return_value=42)

    run(workflow_service._start_single(
        {"id": 7, "version": 3}, definition, {},
        trigger="cron", caller="u", cron="* * * * *", trigger_id="cron-1",
        single_account=None,
    ))
    assert conn.fetchval.await_args.args[-1] is None


def test_enqueue_run_no_runtime_target_for_plain_def(reset_pool):
    """普通 def（code_run/http 等无主进程专属节点）→ 不打 target。"""
    definition = {
        "nodes": [
            {"id": "n1", "name": "c", "kind": "code_run", "params": {}},
            {"id": "n2", "name": "h", "kind": "http", "params": {}},
        ]
    }
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchval = AsyncMock(return_value=42)

    run(workflow_service._start_single(
        {"id": 7, "version": 3}, definition, {},
        trigger="cron", caller="u", cron="* * * * *", trigger_id="cron-1",
        single_account=None,
    ))
    assert conn.fetchval.await_args.args[-1] is None


def test_claim_next_run_with_target_takes_unscoped_and_matching(reset_pool):
    """带 target_runtime 的 worker：SQL 放行「无目标」+「目标匹配」两类行。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchrow = AsyncMock(return_value=None)

    run(workflow_store.claim_next_run("embedded-main", target_runtime="main"))
    sql = conn.fetchrow.await_args.args[0]
    assert "runtime_target IS NULL OR runtime_target = $2" in sql
    # 参数：worker_id + target
    assert conn.fetchrow.await_args.args[1:] == ("embedded-main", "main")


def test_claim_next_run_without_target_only_unscoped(reset_pool):
    """无 target 的独立 worker：只吃 runtime_target IS NULL 的行，不抢定向 run。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchrow = AsyncMock(return_value=None)

    run(workflow_store.claim_next_run("standalone-worker"))
    sql = conn.fetchrow.await_args.args[0]
    assert "runtime_target IS NULL" in sql
    assert "runtime_target = $" not in sql, "无 target 时不得出现匹配分支"
    assert conn.fetchrow.await_args.args[1:] == ("standalone-worker",)


def test_claim_next_run_with_target_matches_only_main(reset_pool):
    """target='main' 的 SQL 匹配串必须是 'main'（$2 绑定），别打错 tag。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchrow = AsyncMock(return_value=None)

    run(workflow_store.claim_next_run("w", target_runtime="main"))
    sql = conn.fetchrow.await_args.args[0]
    assert "runtime_target IS NULL OR runtime_target = $2" in sql
    assert conn.fetchrow.await_args.args[2] == "main"


def test_heartbeat_run_three_states(reset_pool):
    """心跳：None=行不归本 worker；True=要求取消；False=正常。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool

    conn.fetchrow = AsyncMock(return_value=None)
    assert run(workflow_store.heartbeat_run(1, "w")) is None

    conn.fetchrow = AsyncMock(return_value={"cancel_requested": True})
    assert run(workflow_store.heartbeat_run(1, "w")) is True

    conn.fetchrow = AsyncMock(return_value={"cancel_requested": False})
    assert run(workflow_store.heartbeat_run(1, "w")) is False


def test_claim_stale_run_guards_on_heartbeat(reset_pool):
    """接管只对心跳过期的行成功；被抢走/新鲜心跳返回 False。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchrow = AsyncMock(return_value={"?column?": 1})
    assert run(workflow_store.claim_stale_run(9, "w", stale_seconds=180)) is True
    sql = conn.fetchrow.await_args.args[0]
    assert "last_heartbeat_at < now()" in sql
    assert "status IN ('running','dispatched')" in sql

    conn.fetchrow = AsyncMock(return_value=None)
    assert run(workflow_store.claim_stale_run(9, "w", stale_seconds=180)) is False


def test_reap_stale_runs_default_scopes_main(reset_pool):
    """reap_stale_runs 默认 target='main'：收「无目标 + main」两类行（主进程 reaper）。"""
    pool, conn = _fake_pool()
    conn.fetch = AsyncMock(return_value=[])
    PostgresClient.pool = pool
    run(workflow_store.reap_stale_runs(180))
    sql = conn.fetch.await_args.args[0]
    assert "runtime_target IS NULL OR runtime_target = $2" in sql
    assert conn.fetch.await_args.args[1:] == (180, "main")


def test_reap_stale_runs_none_target_only_unscoped(reset_pool):
    """独立 worker reaper（target=None）：只扫无目标行，绝不抢定向 run。"""
    pool, conn = _fake_pool()
    conn.fetch = AsyncMock(return_value=[])
    PostgresClient.pool = pool
    run(workflow_store.reap_stale_runs(180, target_runtime=None))
    sql = conn.fetch.await_args.args[0]
    assert "AND runtime_target IS NULL" in sql
    assert "runtime_target = $" not in sql


def test_claim_stale_run_none_target_refuses_directed_row(reset_pool):
    """claim_stale_run(target=None) 的 UPDATE 带 runtime_target IS NULL 守卫——
    即便候选被串扰，也抢不到 runtime_target='main' 的行（双保险）。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetchrow = AsyncMock(return_value=None)
    run(workflow_store.claim_stale_run(9, "w", stale_seconds=180, target_runtime=None))
    sql = conn.fetchrow.await_args.args[0]
    assert "runtime_target IS NULL" in sql
    assert "runtime_target = $" not in sql
    # 参数只有 (run_id, worker_id, stale)，没多塞 target
    assert conn.fetchrow.await_args.args[1:] == (9, "w", 180)


# ── dispatch 信封往返（纯函数）────────────────────────────────────────────────

def test_dispatch_roundtrip_covers_execute_params():
    """enqueue 写进 dispatch 的字段，_dispatch_from_run_row 能原样还原。"""
    original = {
        "caller": "u-1", "trigger": "cron", "cron": "*/5 * * * *",
        "trigger_id": "t1", "single_account": {"username": "a"},
        "accounts_override": [{"username": "b"}], "prepare_item": {"i": 1},
        "prepare_as": "row",
    }
    row = {"trigger": "cron", "dispatch": original}
    kwargs = workflow_service._dispatch_from_run_row(row)
    assert kwargs["caller"] == "u-1"
    assert kwargs["trigger"] == "cron"
    assert kwargs["cron"] == "*/5 * * * *"
    assert kwargs["trigger_id"] == "t1"
    assert kwargs["single_account"] == {"username": "a"}
    assert kwargs["accounts_override"] == [{"username": "b"}]
    assert kwargs["prepare_item"] == {"i": 1}
    assert kwargs["prepare_as"] == "row"


def test_dispatch_empty_is_safe_defaults():
    """老数据（dispatch 空）也能跑：caller=None（管理员），trigger 取行上的。"""
    kwargs = workflow_service._dispatch_from_run_row({"trigger": "manual", "dispatch": {}})
    assert kwargs["caller"] is None
    assert kwargs["trigger"] == "manual"
    assert kwargs["cron"] == ""
    assert kwargs["prepare_as"] == "item"
    assert kwargs["single_account"] is None


def test_dispatch_accepts_json_string():
    """asyncpg 无 codec 时 dispatch 是 str——必须能解。"""
    row = {"trigger": "manual", "dispatch": json.dumps({"caller": "u", "prepare_as": "x"})}
    kwargs = workflow_service._dispatch_from_run_row(row)
    assert kwargs["caller"] == "u" and kwargs["prepare_as"] == "x"


# ── 调度循环 ──────────────────────────────────────────────────────────────────

def test_worker_loop_claims_then_stops(reset_pool, monkeypatch):
    """循环：声明到活 → 交给执行；无活 → 轮询；stop_event 置位 → 退出。"""
    claimed = []
    executed = []

    async def fake_claim(worker_id, **kw):
        if len(claimed) < 2:
            rid = len(claimed) + 1
            claimed.append(rid)
            return {"id": rid, "def_id": 1, "version": 1, "trigger": "manual",
                    "args": "{}", "dispatch": "{}", "status": "dispatched",
                    "cancel_requested": False}
        return None

    async def fake_exec(row, *, worker_id=None):
        executed.append(int(row["id"]))
        return True

    monkeypatch.setattr(workflow_store, "claim_next_run", fake_claim)
    monkeypatch.setattr(workflow_service, "execute_run_from_row", fake_exec)
    # 心跳间隔拉大：短测试里不该触发（run 秒完，hb task 会被 cancel）。
    monkeypatch.setattr(workflow_service, "WORKER_HEARTBEAT_INTERVAL", 3600.0)
    monkeypatch.setattr(workflow_service, "WORKER_POLL_INTERVAL", 0.01)

    stop = asyncio.Event()

    async def driver():
        loop_task = asyncio.create_task(
            workflow_service.run_worker_loop("w-test", concurrency=2, stop_event=stop))
        # 等两条都被处理
        for _ in range(200):
            if len(executed) >= 2:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(loop_task, timeout=5.0)

    run(driver())
    assert sorted(executed) == [1, 2]


def test_worker_loop_respects_stop_before_claim(reset_pool, monkeypatch):
    """stop_event 已置位时不再声明任何活（停机先从源头断）。"""
    claim_calls = 0

    async def fake_claim(worker_id, **kw):
        nonlocal claim_calls
        claim_calls += 1
        return None

    monkeypatch.setattr(workflow_store, "claim_next_run", fake_claim)
    monkeypatch.setattr(workflow_service, "WORKER_POLL_INTERVAL", 0.01)

    stop = asyncio.Event()
    stop.set()
    run(asyncio.wait_for(
        workflow_service.run_worker_loop("w-test", concurrency=1, stop_event=stop), timeout=5.0))
    assert claim_calls == 0


def test_worker_loop_default_target_is_main(reset_pool, monkeypatch):
    """默认（主进程内嵌循环）以 target='main' 声明：既吃无目标行也吃定向 main 行。"""
    seen = []

    async def fake_claim(worker_id, **kw):
        seen.append(kw.get("target_runtime"))
        return None

    monkeypatch.setattr(workflow_store, "claim_next_run", fake_claim)
    monkeypatch.setattr(workflow_service, "WORKER_POLL_INTERVAL", 0.01)

    stop = asyncio.Event()

    async def driver():
        t = asyncio.create_task(workflow_service.run_worker_loop("embedded-main", stop_event=stop))
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(t, timeout=5.0)

    run(driver())
    assert seen and seen[0] == "main"


def test_worker_loop_explicit_none_target(reset_pool, monkeypatch):
    """独立 worker 显式 target_runtime=None → claim 透传 None（只吃无目标行）。"""
    seen = []

    async def fake_claim(worker_id, **kw):
        seen.append(kw.get("target_runtime"))
        return None

    monkeypatch.setattr(workflow_store, "claim_next_run", fake_claim)
    monkeypatch.setattr(workflow_service, "WORKER_POLL_INTERVAL", 0.01)

    stop = asyncio.Event()

    async def driver():
        t = asyncio.create_task(
            workflow_service.run_worker_loop("w-standalone", stop_event=stop, target_runtime=None))
        for _ in range(200):
            if seen:
                break
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(t, timeout=5.0)

    run(driver())
    assert seen and seen[0] is None


def test_cancel_run_async_sets_db_flag_when_no_local_task(reset_pool, monkeypatch):
    """本地没有 task（跨进程/排队中）→ 走 DB 取消信号。"""
    called = {}

    async def fake_request_cancel(run_id):
        called["run_id"] = run_id
        return True

    monkeypatch.setattr(workflow_store, "request_cancel", fake_request_cancel)
    # 确保没有同名本地 task
    workflow_service._TASKS.pop(99, None)
    assert run(workflow_service.cancel_run_async(99)) is True
    assert called["run_id"] == 99


def test_worker_bootstrap_restores_mcp_plugins(monkeypatch):
    """worker _bootstrap 恢复 MCP 插件（run_mcp 依赖）；恢复失败只记日志、不阻断启动。

    顺带验证独立 worker 的启动收割用 target=None（只收无目标行，不抢定向 run）。
    """
    from agent_service_v2 import workflow_worker

    calls = {"restore": 0, "ensure": 0, "reap_targets": []}

    async def fake_shared_init(*a, **k):
        return None

    async def fake_restore():
        calls["restore"] += 1

    async def fake_ensure():
        calls["ensure"] += 1

    async def fake_reap(*, target_runtime=None, **kw):
        calls["reap_targets"].append(target_runtime)
        return 0

    monkeypatch.setattr("shared_init.init_shared_services", fake_shared_init)
    monkeypatch.setattr("mcp_runtime.startup.restore_active_plugins", fake_restore)
    monkeypatch.setattr(workflow_store, "ensure_queue_columns", fake_ensure)
    monkeypatch.setattr(workflow_service, "reap_stale_runs_once", fake_reap)
    monkeypatch.delenv("WORKFLOW_WORKER_TARGET", raising=False)

    run(workflow_worker._bootstrap())
    assert calls == {"restore": 1, "ensure": 1, "reap_targets": [None]}, \
        "独立 worker bootstrap：补 MCP + 补列 + 收割 target=None（不吃定向行）"

    # 恢复失败不得抛出（worker 仍可跑非 MCP 节点），后续步骤照常执行。
    async def broken_restore():
        raise RuntimeError("mcp runtime down")

    monkeypatch.setattr("mcp_runtime.startup.restore_active_plugins", broken_restore)
    run(workflow_worker._bootstrap())
    assert calls["ensure"] == 2, "MCP 恢复失败后 bootstrap 必须继续补齐队列列"


def test_cancel_run_async_false_when_terminal(reset_pool, monkeypatch):
    """已终态的 run：本地无 task + DB 改不动 → False。"""
    async def fake_request_cancel(run_id):
        return False

    monkeypatch.setattr(workflow_store, "request_cancel", fake_request_cancel)
    workflow_service._TASKS.pop(98, None)
    assert run(workflow_service.cancel_run_async(98)) is False


# ── 唤醒（wait 判定）──────────────────────────────────────────────────────────

def test_wait_spec_time_encodes_wake_and_deadline():
    """time 条件：wake_at=now+seconds、deadline=now+timeout_s（都 epoch 秒）。"""
    import time
    from agent_service_v2.workflow_exec import WorkflowStepExecutors

    spec = WorkflowStepExecutors._wait_spec("time", {"seconds": 30}, 100)
    assert spec["kind"] == "time"
    assert abs(spec["wake_at"] - (time.time() + 30)) < 2
    assert abs(spec["deadline"] - (time.time() + 100)) < 2


def test_eval_time_not_due_then_due(monkeypatch):
    """time 条件：未到点 → None；到点 → 唤醒载荷。"""
    import time
    future = workflow_service._eval_wait_spec({"kind": "time", "wake_at": time.time() + 999,
                                               "deadline": time.time() + 9999})
    assert run(future) is None
    now = workflow_service._eval_wait_spec({"kind": "time", "wake_at": time.time() - 1,
                                            "deadline": time.time() + 9999})
    assert run(now) == {"kind": "time", "waited": True}


def test_eval_time_timeout(monkeypatch):
    """time 条件过期（deadline 已到但仍未 wake）→ 超时载荷。"""
    import time
    v = workflow_service._eval_wait_spec({"kind": "time", "wake_at": time.time() + 999,
                                          "deadline": time.time() - 1})
    out = run(v)
    assert out and out.get("__timeout__")


def test_eval_task_review_leave_not_woken_on_empty_status(monkeypatch):
    """task_review_leave 的关键闸：任务状态读不到（空）**不当作离开**——
    否则任务从未进过 review 就会被误唤醒。"""
    async def fake_status(svc, spec, task_id):
        return ""

    monkeypatch.setattr(workflow_service, "_task_status_for_spec", fake_status)
    # 用一个永不超时的 deadline
    import time
    v = run(workflow_service._eval_wait_spec({
        "kind": "task_review_leave", "task_id": "T-1", "pending_status": "in_review",
        "deadline": time.time() + 9999, "__owner__": "u",
    }))
    assert v is None, "空状态不得唤醒"


def test_eval_task_review_leave_woken_on_leave(monkeypatch):
    """任务已离开 pending（人推进）→ 唤醒，带 to。"""
    async def fake_status(svc, spec, task_id):
        return "done"

    monkeypatch.setattr(workflow_service, "_task_status_for_spec", fake_status)
    import time
    v = run(workflow_service._eval_wait_spec({
        "kind": "task_review_leave", "task_id": "T-1", "pending_status": "in_review",
        "deadline": time.time() + 9999, "__owner__": "u",
    }))
    assert v == {"kind": "task_review_leave", "task_id": "T-1", "to": "done"}


def test_eval_task_review_leave_still_pending_not_woken(monkeypatch):
    """任务仍在 pending → 不唤醒（人还没动）。"""
    async def fake_status(svc, spec, task_id):
        return "in_review"

    monkeypatch.setattr(workflow_service, "_task_status_for_spec", fake_status)
    import time
    v = run(workflow_service._eval_wait_spec({
        "kind": "task_review_leave", "task_id": "T-1", "pending_status": "in_review",
        "deadline": time.time() + 9999, "__owner__": "u",
    }))
    assert v is None


def test_eval_task_review_reach(monkeypatch):
    """reach 阶段：任务进入 pending 才唤醒。"""
    async def fake_status(svc, spec, task_id):
        return "in_review"

    monkeypatch.setattr(workflow_service, "_task_status_for_spec", fake_status)
    import time
    v = run(workflow_service._eval_wait_spec({
        "kind": "task_review_reach", "task_id": "T-1", "pending_status": "in_review",
        "deadline": time.time() + 9999, "__owner__": "u",
    }))
    assert v == {"kind": "task_review_reach", "task_id": "T-1", "status": "in_review"}


def test_run_session_executor_param_flow(monkeypatch):
    """run_session 执行器管线：sop/agent_id/max_turns/model 透传 + 统一输出形状。

    路由决策依据（非 ClickHouse）：执行器本身只依赖 PG（挑 agent）+ GenericAgent；
    但 GenericAgent → GatewayLLMBridge → main.dispatch_entry 读 ModelClientPool——
    该内存路由只在主进程 lifespan 填充，独立 worker 里是空池（404 模型不存在），
    worker 侧补任何运行时都绕不开。所以 run_session 的 run 必须 enqueue 打
    runtime_target='main'（见 test_enqueue_run_sets_runtime_target_for_run_session）。
    这里 mock 掉 GenericAgent，验证执行器自己那层的参数透传与 _session_result 契约。
    """
    from agent_service_v2.workflow_exec import WorkflowStepExecutors

    ex = WorkflowStepExecutors(owner="u-1")

    # _pick_agent：mock PG 池，返回 agent 行（agent_id="any" 走 DB 挑选路径）。
    pool, conn = _fake_pool()
    conn.fetchrow = AsyncMock(return_value={"id": 7})
    monkeypatch.setattr(PostgresClient, "pool", pool, raising=False)

    # GenericAgent：记录构造参数，run_task 返回 CURRENT_TASK_DONE 输出。
    created = {}

    class _FakeAgent:
        def __init__(self, agent_id=None, **kw):
            created["agent_id"] = agent_id
            created["kw"] = kw

        async def _ensure_llm(self):
            class _B:
                def fork(self, model):
                    created["model"] = model
                    return self
            return _B()

        async def run_task(self, sop, max_turns=None, llm=None):
            created["sop"] = sop
            created["max_turns"] = max_turns
            return [{"result": "CURRENT_TASK_DONE", "data": "did it"}]

    monkeypatch.setattr("agent_service_v2.agent_main.GenericAgent", _FakeAgent)

    out = run(ex.run_session(
        {"kind": "run_session"}, None,
        {"sop": "check quota", "agent_id": "any", "max_turns": 5, "model": "gpt-x"},
    ))
    assert out == {"status": "ok", "agent_id": 7, "result": "did it"}
    assert created == {"agent_id": 7, "kw": {}, "sop": "check quota", "max_turns": 5, "model": "gpt-x"}


def test_run_session_rejects_missing_sop():
    """sop 缺失 → 明确报错（不静默跑空提示）。"""
    from agent_service_v2.workflow_exec import WorkflowStepExecutors

    ex = WorkflowStepExecutors(owner=None)
    with pytest.raises(RuntimeError, match="sop is required"):
        run(ex.run_session({"kind": "run_session"}, None, {}))


def test_eval_task_status_target_met(monkeypatch):
    async def fake_status(svc, spec, task_id):
        return "done"

    monkeypatch.setattr(workflow_service, "_task_status_for_spec", fake_status)
    import time
    v = run(workflow_service._eval_wait_spec({
        "kind": "task_status", "task_id": "T-1", "target_status": "done",
        "deadline": time.time() + 9999, "__owner__": "u",
    }))
    assert v == {"kind": "task_status", "task_id": "T-1", "status": "done"}


# ── store：park / wake / enqueue_resume 契约 ──────────────────────────────────

def test_park_run_writes_waiting_and_spec(reset_pool):
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    run(workflow_store.park_run(5, {"kind": "task_review_leave", "task_id": "T-1"}, reason="review"))
    sql, *params = conn.execute.await_args.args
    assert "status='waiting'" in sql
    assert "wait_spec" in sql
    # worker_id/last_heartbeat 清空（等待态不归任何 worker，reaper 不该回收）
    assert "worker_id=NULL" in sql and "last_heartbeat_at=NULL" in sql


def test_enqueue_resume_guards_on_waiting(reset_pool):
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.execute = AsyncMock(return_value="UPDATE 1")
    assert run(workflow_store.enqueue_resume(5, {"kind": "task_review_leave", "to": "done"})) is True
    sql, *params = conn.execute.await_args.args
    assert "status='queued'" in sql
    assert "status='waiting'" in sql  # 状态守卫
    assert "dispatch || " in sql       # resume_value 并进 dispatch

    conn.execute = AsyncMock(return_value="UPDATE 0")
    assert run(workflow_store.enqueue_resume(5, {})) is False


def test_find_waiting_for_task_uses_jsonb_contains(reset_pool):
    pool, conn = _fake_pool()
    PostgresClient.pool = pool
    conn.fetch = AsyncMock(return_value=[{
        "id": 9, "def_id": 1, "version": 1, "trigger": "manual",
        "args": "{}", "dispatch": "{}", "wait_spec": json.dumps({"kind": "task_status", "task_id": "T-1"}),
        "wait_reason": "task_status",
    }])
    rows = run(workflow_store.find_waiting_for_task("T-1"))
    assert rows[0]["id"] == 9
    assert rows[0]["wait_spec"]["task_id"] == "T-1"
    sql, param = conn.fetch.await_args.args
    assert "@>" in sql and "status='waiting'" in sql
    assert json.loads(param) == {"task_id": "T-1"}