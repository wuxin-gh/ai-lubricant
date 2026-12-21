"""自动重试用尽的幂等终态化 + 通知去重。

历史事故：processing 行（运行期失败、auto_retry_count 已耗尽）不会被旧的
``_exhaust_auto_retry`` 终态化，worker 的 ``status__in=['pending','processing']``
扫描每轮把它捡起 → 探活旧句柄失败 → 再次耗尽 → 每次重发「自动重试 2 次后仍
失败」通知（生产同一任务 32 条）。修复后：

* 快照 ``auto_retry_exhausted=True`` 标记幂等——已标记直接 return；
* 标记时把所有非终态行收敛成 error（pending 走 _mark_dispatch_failed 原路，
  processing 走条件 UPDATE + 状态轨迹），error 行不动；
* 通知只发一次；
* node_server/task_finalize 的 task.ended 通知带 ``dedupe_key=task.ended:<id>``。

全部打桩 ORM 层，不碰真实数据库。
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from user_platform import task_service as task_service_module
from user_platform.task_service import AUTO_RETRY_MAX, TaskService

TASK_ID = uuid.uuid4()
USER_ID = uuid.uuid4()


def _task(**overrides):
    defaults = dict(
        id=TASK_ID,
        user_id=USER_ID,
        provider="claude",
        node_id="node-1",
        node_session_id="session-old",
        workspace_state="ready",
        status="processing",
        title="t",
        content="原始任务内容",
        config_snapshot={
            "failure_class": "agent_error",
            "auto_retry_count": AUTO_RETRY_MAX,
            "dispatch_error": "node_server_unavailable",
        },
        deleted_at=None,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _recording_filter(records: list):
    """Task.filter 打桩：update 记录 (filter_kwargs, update_kwargs) 并返回 1 行。"""

    class _Query:
        def __init__(self, **kw):
            self._kw = kw

        async def update(self, **kw):
            records.append((self._kw, kw))
            return 1

        def order_by(self, *a):
            return self

        async def first(self):
            return None

    def factory(**kw):
        return _Query(**kw)

    return factory


def _install(monkeypatch, task, records):
    factory = _recording_filter(records)
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: factory(**kw)))
    transitions: list[dict] = []

    async def fake_transition(self, task_id, field, to_val, *, frm="", reason=None, **kw):
        transitions.append({"field": field, "to": to_val, "frm": frm, "reason": reason})

    monkeypatch.setattr(TaskService, "_record_status_transition", fake_transition)
    marks: list[dict] = []

    async def fake_mark(self, t, message, *, terminal=False, failure_class=None):
        marks.append({"terminal": terminal, "class": failure_class})
        t.status = "error"

    monkeypatch.setattr(TaskService, "_mark_dispatch_failed", fake_mark)

    import user_platform.notify_core as notify_core
    notified: list[dict] = []

    def fake_emit(event_type, **kw):
        notified.append({"event_type": event_type, **kw})

    monkeypatch.setattr(notify_core, "emit_notification_background", fake_emit)
    return transitions, marks, notified


@pytest.mark.asyncio
async def test_processing_row_exhaust_finalizes_to_error_once(monkeypatch):
    """processing 行耗尽：终态 error + 标记 + 恰好一条通知 + 状态轨迹。"""
    task = _task()
    records = []
    transitions, marks, notified = _install(monkeypatch, task, records)

    await TaskService()._exhaust_auto_retry(task, "node_server_unavailable", AUTO_RETRY_MAX)

    # 快照标记 + 分类
    assert task.config_snapshot["auto_retry_exhausted"] is True
    assert task.config_snapshot["failure_class"] == "agent_error"
    # processing 行被条件 UPDATE 收敛为 error
    status_updates = [kw for fkw, kw in records if "status" in kw]
    assert status_updates and status_updates[0]["status"] == "error"
    assert status_updates[0].get("updated_at") is not None
    cond = [fkw for fkw, kw in records if "status" in kw]
    assert cond and cond[0].get("status__not_in") == ("finished", "error")
    # 状态轨迹
    assert transitions and transitions[0]["field"] == "status"
    assert transitions[0]["to"] == "error"
    assert "auto retry exhausted" in (transitions[0]["reason"] or "")
    # 通知恰好一条
    assert len(notified) == 1 and notified[0]["event_type"] == "task.ended"
    # 没走 pending 的 dispatch_failed 路径
    assert marks == []
    # worker 扫描条件（status in pending/processing）不再命中
    assert task.status not in ("pending", "processing")


@pytest.mark.asyncio
async def test_second_call_is_silent(monkeypatch):
    """已标记的行：二次调用不发通知、不改状态、不写库。"""
    task = _task(config_snapshot={
        "failure_class": "agent_error",
        "auto_retry_exhausted": True,
        "auto_retry_count": AUTO_RETRY_MAX,
    })
    records = []
    transitions, marks, notified = _install(monkeypatch, task, records)

    await TaskService()._exhaust_auto_retry(task, "again", AUTO_RETRY_MAX)

    assert records == []      # 零写库
    assert notified == []     # 零通知
    assert transitions == []  # 零轨迹
    assert task.status == "processing"  # 行本身也没被碰（调用方不负责改它）


@pytest.mark.asyncio
async def test_pending_row_keeps_dispatch_failed_path(monkeypatch):
    """pending（dispatch_failed 现场）行维持原 _mark_dispatch_failed(terminal=True) 路径。"""
    task = _task(status="pending", workspace_state="dispatch_failed")
    records = []
    transitions, marks, notified = _install(monkeypatch, task, records)

    await TaskService()._exhaust_auto_retry(task, "node offline", AUTO_RETRY_MAX)

    assert marks and marks[0]["terminal"] is True and marks[0]["class"] == "agent_error"
    assert task.status == "error"
    # 没有额外的条件 UPDATE（pending 不走那条分支）
    assert all("status__not_in" not in fkw for fkw, _ in records)
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_error_row_untouched_beyond_snapshot(monkeypatch):
    """error 行（已终态）不触发条件 UPDATE / 轨迹，只写快照 + 一条通知。"""
    task = _task(status="error")
    records = []
    transitions, marks, notified = _install(monkeypatch, task, records)

    await TaskService()._exhaust_auto_retry(task, "run failed", AUTO_RETRY_MAX)

    assert all("status" not in kw for _, kw in records)  # 只写快照
    assert transitions == []
    assert task.status == "error"
    assert len(notified) == 1


@pytest.mark.asyncio
async def test_node_finalize_notify_has_dedupe_key(monkeypatch):
    """node_server _notify_task_ended 的 envelope 带 task.ended:<task_id> 去重键。"""
    from node_server import task_finalize as tf

    captured: dict = {}

    class _FakeModule:
        pass

    async def fake_enqueue(**kw):
        captured.update(kw)

    import node_server.shared_store as shared_store
    monkeypatch.setattr(shared_store, "enqueue_notification", fake_enqueue)

    await tf._notify_task_ended(
        user_id=USER_ID, task_id=TASK_ID, title="t", status="error", reason="x",
    )

    envelope = captured["envelope"]
    assert envelope["dedupe_key"] == f"task.ended:{TASK_ID}"
    assert envelope["dedupe_window_seconds"] == 300
    assert captured["event_type"] == "task.ended"


@pytest.mark.asyncio
async def test_worker_scan_no_longer_picks_exhausted_row(monkeypatch):
    """模拟 worker 派发扫描条件：exhausted 收敛后 status='error' 不再命中。"""
    task = _task()
    records = []
    _install(monkeypatch, task, records)

    await TaskService()._exhaust_auto_retry(task, "node_server_unavailable", AUTO_RETRY_MAX)

    task_service_module.Task.filter(
        status__in=["pending", "processing"], node_id__not_isnull=True
    )
    # 扫描查询本身可执行（打桩链路无异常）；谓词对该行状态不成立
    assert not (task.status in ("pending", "processing"))
