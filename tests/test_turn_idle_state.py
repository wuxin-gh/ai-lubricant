"""Turn-idle runtime_stage: a finished turn must stop reading as 运行中.

Bug (TASK-004, session e638fbbf): the leader's turn ended at 06:10 and the
session sat waiting for a human reply — but ``mc_tasks.runtime_stage`` stayed
``running`` (written once by the node's SESSION_STAGE_RUNNING frame at
bring-up) and nothing ever moved it, so the task page kept showing「运行中」
for an agent that had already stopped.

The minimal semantics landed here:

* ``node_server.task_message_status.sync_turn_runtime_stage`` — the same
  subscriber-independent choke point that advances ``delivery_status`` — flips
  the stage ``running → idle`` on ``agent_turn_completed`` (status completed)
  and ``idle → running`` on ``agent_turn_started``. Only the two real turn
  boundary frames qualify: tool/model frames inside a long turn never emit
  ``agent_turn_completed``, so a long tool run cannot be mistaken for idleness;
  cancelled/failed turns keep the existing cancel/error semantics.
* ``status`` is NOT touched (the session is still alive; the status domain is
  unchanged) and terminal rows (finished/error) are never flipped.
* Every landed write gets a ``runtime_stage`` row in ``mc_task_status_history``.
* The gateway's ``_task_runtime_stage`` projects ``idle`` as non-preparing with
  the label 等待输入, and the send path restores running on the next delivered
  turn so the badge recovers immediately.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from node_server import shared_store  # noqa: E402
from node_server.task_message_status import (  # noqa: E402
    sync_turn_runtime_stage,
    turn_stage_target,
)
from user_platform import task_service as task_service_module  # noqa: E402
from user_platform.task_service import _task_runtime_stage  # noqa: E402

SESSION_ID = "session-1"
TASK_ID = "0f0e0d0c-0b0a-49f8-8f7e-6d5c4b3a2918"


class _Conn:
    """asyncpg stand-in: record every statement, return a winning row."""

    _MISSING = object()

    def __init__(self, row=_MISSING):
        self.row = {
            "id": TASK_ID,
            "prev_stage": "running",
        } if row is _Conn._MISSING else row
        self.updates: list[tuple[str, tuple]] = []
        self.executes: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql: str, *args):
        self.updates.append((sql, args))
        return self.row

    async def execute(self, sql: str, *args):
        self.executes.append((sql, args))
        return "INSERT 0 1"


class _Acquire:
    def __init__(self, conn: _Conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_args):
        return False


class _Pool:
    def __init__(self, conn: _Conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def _install_pool(monkeypatch, conn):
    pool = _Pool(conn)
    monkeypatch.setattr(shared_store, "pool", lambda: pool)
    return pool


def _history_rows(conn: _Conn) -> list[tuple]:
    """Extract (field, from_val, to_val) tuples from recorded history inserts."""
    rows = []
    for sql, args in conn.executes:
        if "mc_task_status_history" not in sql:
            continue
        # record_status_transition params: (id, task_id, field, from_val, to_val, ...)
        rows.append((args[2], args[3], args[4]))
    return rows


# ── pure mapping ─────────────────────────────────────────────────────────────


def test_completed_turn_maps_to_idle() -> None:
    assert turn_stage_target("agent_turn_completed", {"status": "completed"}) == "idle"
    # Older runtimes omitted the status field on success — treat as completed.
    assert turn_stage_target("agent_turn_completed", {}) == "idle"
    assert turn_stage_target("agent_turn_completed", {"status": ""}) == "idle"


def test_failed_and_cancelled_turns_never_map_to_idle() -> None:
    # A dead turn must keep the existing cancel/error semantics, not be masked
    # as "waiting for input".
    assert turn_stage_target("agent_turn_completed", {"status": "failed"}) is None
    assert turn_stage_target("agent_turn_completed", {"status": "cancelled"}) is None


def test_turn_start_maps_to_running_and_other_frames_to_none() -> None:
    assert turn_stage_target("agent_turn_started", {}) == "running"
    # Tool/model frames and transport errors never move the stage — this is the
    # 误判防护: a long tool run only ever emits agent_event frames, and this
    # function rejects them.
    for event_type in ("agent_event", "error", "input_status", "usage_update", "llm_call_retry", ""):
        assert turn_stage_target(event_type, {"status": "completed"}) is None


# ── durable node_server writes ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_completed_turn_writes_idle_stage(monkeypatch):
    conn = _Conn()
    _install_pool(monkeypatch, conn)

    await sync_turn_runtime_stage(
        SESSION_ID, "agent_turn_completed",
        json.dumps({"status": "completed", "messageId": "m-1", "threadId": "t-1"}),
    )

    assert len(conn.updates) == 1
    sql, args = conn.updates[0]
    assert "runtime_stage='idle'" in sql
    # Only a live, non-terminal session flips: finished/error keep their
    # semantics (finalizer writes status + completed_at; the stage must not
    # resurrect a terminal row into "waiting for input").
    assert "status='processing'" in sql
    assert "deleted_at IS NULL" in sql
    assert "runtime_stage IS DISTINCT FROM 'idle'" in sql
    assert args == (SESSION_ID,)
    # The new stage value must be readable in the status history trail.
    assert _history_rows(conn) == [("runtime_stage", "running", "idle")]


@pytest.mark.asyncio
async def test_turn_start_restores_running_from_idle_only(monkeypatch):
    conn = _Conn(row={"id": TASK_ID, "prev_stage": "idle"})
    _install_pool(monkeypatch, conn)

    await sync_turn_runtime_stage(
        SESSION_ID, "agent_turn_started",
        json.dumps({"provider": "claude", "messageId": "m-2"}),
    )

    assert len(conn.updates) == 1
    sql, args = conn.updates[0]
    assert "runtime_stage='running'" in sql
    # Guard: never clobber a bring-up stage (git_clone/runtime_start/…); only
    # the idle value may flip back to running.
    assert "AND runtime_stage='idle'" in sql
    assert "status='processing'" in sql
    assert args == (SESSION_ID,)
    assert _history_rows(conn) == [("runtime_stage", "idle", "running")]


@pytest.mark.asyncio
async def test_failed_turn_does_not_write_anything(monkeypatch):
    conn = _Conn()
    _install_pool(monkeypatch, conn)

    await sync_turn_runtime_stage(
        SESSION_ID, "agent_turn_completed", json.dumps({"status": "failed"}),
    )

    assert conn.updates == []
    assert conn.executes == []


@pytest.mark.asyncio
async def test_tool_and_error_frames_do_not_touch_stage(monkeypatch):
    conn = _Conn()
    _install_pool(monkeypatch, conn)

    # A long tool run: the runtime streams agent_event frames (tool start/stop)
    # while the turn is executing. None of them is a turn boundary, so none may
    # move runtime_stage — otherwise a multi-minute tool (装 APK / 等 WDA) would
    # flash the task into「等待输入」mid-execution.
    for event_type in ("agent_event", "error", "input_status", "usage_update"):
        await sync_turn_runtime_stage(
            SESSION_ID, event_type,
            json.dumps({"type": event_type, "tool_name": "install_apk"}),
        )

    assert conn.updates == []
    assert conn.executes == []


@pytest.mark.asyncio
async def test_no_matching_row_is_silent(monkeypatch):
    # Unknown session handle, already-idle row, or terminal status: the
    # conditional UPDATE matches nothing (row None) and no history is written.
    conn = _Conn(row=None)
    _install_pool(monkeypatch, conn)

    await sync_turn_runtime_stage(
        SESSION_ID, "agent_turn_completed", json.dumps({"status": "completed"}),
    )

    assert len(conn.updates) == 1
    assert conn.executes == []


@pytest.mark.asyncio
async def test_pool_missing_never_raises(monkeypatch):
    monkeypatch.setattr(shared_store, "pool", lambda: None)

    # Must not raise — stage reporting is diagnostics and must not disturb the
    # frame loop it rides on.
    await sync_turn_runtime_stage(
        SESSION_ID, "agent_turn_completed", json.dumps({"status": "completed"}),
    )


@pytest.mark.asyncio
async def test_garbage_payload_never_raises(monkeypatch):
    conn = _Conn()
    _install_pool(monkeypatch, conn)

    # Unparseable payload: swallowed (the frame loop must keep running), no write.
    await sync_turn_runtime_stage(SESSION_ID, "agent_turn_completed", "{not json")
    # Empty session handle: no write.
    await sync_turn_runtime_stage("", "agent_turn_completed", json.dumps({"status": "completed"}))

    assert conn.updates == []


# ── gateway projection ───────────────────────────────────────────────────────


def _stage_task(stage: str, *, ok: bool = True, detail=None, workspace_state="ready"):
    return SimpleNamespace(
        id=TASK_ID,
        workspace_state=workspace_state,
        runtime_stage=stage,
        runtime_stage_ok=ok,
        runtime_stage_detail=detail,
    )


def test_idle_stage_is_not_preparing_and_has_label() -> None:
    dto = _task_runtime_stage(_stage_task("idle", detail="轮次已结束，等待下一条消息"))
    assert dto is not None
    # preparing=True here would render 准备环境 and lock the composer — the
    # exact opposite of what idle means (ready, waiting for the next message).
    assert dto["preparing"] is False
    assert dto["ok"] is True
    assert dto["label"] == "等待输入"
    assert dto["detail"] == "轮次已结束，等待下一条消息"
    # Not a bring-up step: no n/N counter.
    assert dto["index"] == 0


def test_ready_stage_still_not_preparing_and_preparing_stages_are() -> None:
    assert _task_runtime_stage(_stage_task("running"))["preparing"] is False
    assert _task_runtime_stage(_stage_task("git_clone"))["preparing"] is True
    assert _task_runtime_stage(_stage_task("git_clone", ok=False))["preparing"] is False
    # Unknown stage values degrade to the raw key (existing fallback), never
    # crash the DTO.
    unknown = _task_runtime_stage(_stage_task("some_future_stage"))
    assert unknown["label"] == "some_future_stage"


def test_no_stage_dispatching_gap_unchanged() -> None:
    task = _stage_task("", workspace_state="dispatching")
    dto = _task_runtime_stage(task)
    assert dto == {
        "stage": "dispatching",
        "label": "正在连接执行节点",
        "ok": True,
        "detail": None,
        "index": 0,
        "total": task_total(),
        "preparing": True,
    }


def task_total() -> int:
    from user_platform.task_service import _RUNTIME_STAGE_TOTAL

    return _RUNTIME_STAGE_TOTAL


# ── gateway send path: next input flips idle → running ──────────────────────


def _gateway_task(**overrides):
    base = dict(
        id=TASK_ID,
        user_id=uuid.uuid4(),
        provider="claude",
        node_id="node-1",
        node_session_id="session-1",
        workspace_state="ready",
        status="processing",
        title="t",
        mode=None,
        models_snapshot=["m1"],
        config_snapshot={},
        mcp_config=[],
        skill_config=[],
        plugin_config=[],
        api_key_id=None,
        mcp_user_id=None,
        runtime_stage="idle",
        runtime_stage_ok=True,
        runtime_stage_detail="轮次已结束，等待下一条消息",
    )
    base.update(overrides)
    task = SimpleNamespace(**base)

    # SimpleNamespace has no ``save``; the send path calls it. Bind a no-op.
    async def _save(**_kw):
        return None

    task.save = _save
    return task


class _SendClient:
    enabled = True

    def __init__(self):
        self.sent = []

    async def send_session_input(self, session_id, kind, content, **kwargs):
        self.sent.append((session_id, kind, content, kwargs))
        return {"accepted": True}


@pytest.mark.asyncio
async def test_next_delivered_turn_restores_running(monkeypatch):
    from user_platform.task_service import TaskService

    task = _gateway_task()
    filter_calls: list[dict] = []
    history: list[tuple] = []

    def fake_filter(**kw):
        filter_calls.append(kw)

        async def update(**u):
            return 1

        return SimpleNamespace(update=update)

    async def record(_self, task_id, field, to_val, *, frm="", reason=None, **_kw):
        history.append((field, frm, to_val, reason))

    async def send(*_a, **_kw):
        return ""

    monkeypatch.setattr(task_service_module.Task, "filter", staticmethod(fake_filter))
    monkeypatch.setattr(TaskService, "_record_status_transition", record)
    monkeypatch.setattr(TaskService, "_resolve_task_active_model", send)
    monkeypatch.setattr(task_service_module, "get_local_node_client", lambda: _SendClient())

    service = TaskService()
    result = await service._deliver_turn(
        task, "session-1", "hello", "cmid-1", 1, "",
    )

    assert result.get("accepted") is True
    # The send path flips idle → running immediately (badge recovers without
    # waiting for the node's agent_turn_started frame).
    assert filter_calls and filter_calls[0].get("runtime_stage") == "idle"
    assert filter_calls[0].get("status__not_in") == ("finished", "error")
    assert task.runtime_stage == "running"
    assert task.runtime_stage_detail is None
    assert history == [("runtime_stage", "idle", "running", "next turn delivered")]


@pytest.mark.asyncio
async def test_send_leaves_preparing_stage_alone(monkeypatch):
    from user_platform.task_service import TaskService

    task = _gateway_task(runtime_stage="git_clone", runtime_stage_detail="拉取代码")
    filter_calls: list[dict] = []

    def fake_filter(**kw):
        filter_calls.append(kw)

        async def update(**u):
            return 1

        return SimpleNamespace(update=update)

    async def send(*_a, **_kw):
        return ""

    monkeypatch.setattr(task_service_module.Task, "filter", staticmethod(fake_filter))
    monkeypatch.setattr(TaskService, "_record_status_transition", send)
    monkeypatch.setattr(TaskService, "_resolve_task_active_model", send)
    monkeypatch.setattr(task_service_module, "get_local_node_client", lambda: _SendClient())

    service = TaskService()
    await service._deliver_turn(task, "session-1", "hello", "cmid-2", 1, "")

    # A mid-bring-up stage must not be overwritten by the send path — only the
    # idle value flips back to running.
    assert task.runtime_stage == "git_clone"
    assert filter_calls == []
