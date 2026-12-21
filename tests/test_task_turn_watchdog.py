"""死轮次看门狗（``TaskRuntimeWorker.reap_dead_turns``）语义。

``reap_dead_turns`` 复查「节点说活着但轮次死了」的会话：processing 行的在途
消息（received/running），若事件帧（mc_task_events）与 LLM 请求（request_logs）
双双静默超过阈值 → 消息行收口 cancelled（带原因），任务行不动（runtime 还活着，
下一条消息照常投递）。判据扫描走 raw SQL，这里打桩 pool 与状态机，验证：
命中才收口、不命中零动作、收口走消息状态机。
"""
from __future__ import annotations

import uuid

import pytest

from user_platform.task_runtime_worker import TaskRuntimeWorker, _WATCHDOG_STALE_SECONDS

TASK_ID = uuid.uuid4()
MSG_ID = "msg-dead-1"


class _FakeConn:
    """asyncpg 连接桩：fetch 返回预置行。"""

    def __init__(self, rows):
        self._rows = rows
        self.fetch_calls = []

    async def fetch(self, sql, *params):
        self.fetch_calls.append((sql, params))
        return self._rows


class _FakePool:
    def __init__(self, conn):
        self._conn = conn
        self.acquire_calls = 0

    def acquire(self):
        self.acquire_calls += 1
        return self

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


def _row(task_id=TASK_ID, msg=MSG_ID, attempt=1, status="running"):
    return {
        "id": uuid.uuid4(),
        "task_id": str(task_id),
        "client_message_id": msg,
        "delivery_attempt": attempt,
        "delivery_status": status,
    }


async def _run_reap(monkeypatch, rows, moved=True):
    """打桩 pool + 状态机 + 观感收口，跑一次 reap，返回 (reaped, transition_calls, conn, idle_calls)。"""
    conn = _FakeConn(rows)
    # pool 桩：db.PostgresClient.pool
    import db as db_module

    monkeypatch.setattr(db_module.PostgresClient, "pool", _FakePool(conn))
    calls: list[dict] = []
    idle_calls: list = []

    async def fake_transition(self, task_id, client_message_id, to_status, **kw):
        calls.append({
            "task_id": task_id, "msg": client_message_id, "to": to_status, **kw,
        })
        return moved

    async def fake_idle_reset(task_id):
        idle_calls.append(task_id)

    from user_platform.task_service import TaskService

    monkeypatch.setattr(TaskService, "_transition_message_status", fake_transition)
    monkeypatch.setattr(
        TaskService, "_clear_runtime_stage_on_dead_turn", staticmethod(fake_idle_reset)
    )
    worker = TaskRuntimeWorker()
    reaped = await worker.reap_dead_turns()
    return reaped, calls, conn, idle_calls


@pytest.mark.asyncio
async def test_reap_closes_out_stale_in_flight_turns(monkeypatch):
    reaped, calls, _, idle_calls = await _run_reap(monkeypatch, [_row()])
    assert reaped == 1
    assert len(calls) == 1
    c = calls[0]
    assert c["task_id"] == TASK_ID
    assert c["msg"] == MSG_ID
    assert c["to"] == "cancelled"
    assert c["delivery_attempt"] == 1
    assert "看门狗" in (c["failure_reason"] or "")
    # 观感收口：runtime_stage 翻 idle（2026-11-19），否则任务页永久「进行中」。
    assert idle_calls == [TASK_ID]


@pytest.mark.asyncio
async def test_reap_no_rows_means_no_transition(monkeypatch):
    reaped, calls, conn, idle_calls = await _run_reap(monkeypatch, [])
    assert reaped == 0
    assert calls == []
    assert idle_calls == []
    # SQL 传的是阈值秒数
    assert conn.fetch_calls[0][1] == (_WATCHDOG_STALE_SECONDS,)


@pytest.mark.asyncio
async def test_reap_transition_failure_skips_idle_reset(monkeypatch):
    """状态机推进失败只记日志，本轮不炸；也不做观感收口（消息行没真收口）。"""
    conn = _FakeConn([_row()])
    import db as db_module

    monkeypatch.setattr(db_module.PostgresClient, "pool", _FakePool(conn))
    from user_platform.task_service import TaskService

    async def boom(self, *a, **kw):
        raise RuntimeError("db down")

    idle_calls: list = []

    async def fake_idle_reset(task_id):
        idle_calls.append(task_id)

    monkeypatch.setattr(TaskService, "_transition_message_status", boom)
    monkeypatch.setattr(
        TaskService, "_clear_runtime_stage_on_dead_turn", staticmethod(fake_idle_reset)
    )
    worker = TaskRuntimeWorker()
    reaped = await worker.reap_dead_turns()
    assert reaped == 0
    assert idle_calls == []


@pytest.mark.asyncio
async def test_reap_skips_when_pool_missing(monkeypatch):
    import db as db_module

    monkeypatch.setattr(db_module.PostgresClient, "pool", None)
    worker = TaskRuntimeWorker()
    reaped = await worker.reap_dead_turns()
    assert reaped == 0
