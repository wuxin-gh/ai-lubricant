"""失败分类与「续 session」重试语义。

``_classify_task_failure`` 把失败原因文本分成 transient / poisoned / agent_error
三类；``retry_failed_task`` 按分类决定「原会话行重派 / 续原 session / 同工作目录
新开 session」，TaskRuntimeWorker 只对 transient 做限次自动重试（60s→300s 退避，
上限 2 次，超限转 agent_error + 通知）。

这些测试打桩 Task/TaskEvent 的 ORM 层（对齐 test_task_runtime_dispatch.py 的做法），
不碰真实数据库。
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from user_platform import task_runtime_worker as worker_module
from user_platform import task_service as task_service_module
from user_platform.task_service import (
    AUTO_RETRY_BACKOFF_SECONDS,
    AUTO_RETRY_MAX,
    TaskService,
    _classify_task_failure,
)

TASK_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
NODE_ID = "node-1"


def _task(**overrides):
    defaults = dict(
        id=TASK_ID,
        user_id=USER_ID,
        provider="claude",
        node_id=NODE_ID,
        node_session_id=None,
        workspace_state="pending",
        status="error",
        title="t",
        content="原始任务内容",
        mode=None,
        models_snapshot=["m1"],
        config_snapshot={},
        api_key_id=42,
        mcp_user_id=None,
        issue_id=None,
        deleted_at=None,
        runtime_stage="",
        runtime_stage_detail=None,
        runtime_stage_ok=True,
        save=lambda **kw: _return(None),
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


async def _return(value):
    return value


def _filter_stub(recorder: list | None = None):
    """Task.filter 打桩：update 记录 kwargs 并返回影响 1 行。"""

    class _Query:
        def __init__(self, **kw):
            if recorder is not None:
                recorder.append(("filter", kw))

        def order_by(self, *a):
            return self

        def exclude(self, **kw):
            return self

        async def update(self, **kw):
            if recorder is not None:
                recorder.append(("update", kw))
            return 1

        async def first(self):
            return None

    return _Query()


def _install_service_stubs(monkeypatch, task: SimpleNamespace):
    """打桩归属/重派/投递链，让 retry_failed_task 只跑判定与编排。"""
    monkeypatch.setattr(task_service_module.Task, "get_or_none", classmethod(
        lambda cls, **kw: _return(task)))
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub()))
    monkeypatch.setattr(TaskService, "_owned_task_or_raise",
                        lambda self, uid, tid, role=None: _return(task))
    # 状态机副链打桩：_exhaust_auto_retry 终态化分支会走 _mark_dispatch_failed
    # → park key / 记历史，这些是 IO，测试只关心分类改写。
    monkeypatch.setattr(TaskService, "_record_status_transition",
                        lambda self, *a, **kw: _return(None))
    monkeypatch.setattr(TaskService, "_park_task_api_key",
                        lambda self, t: _return(None))
    monkeypatch.setattr(TaskService, "_disable_task_mcp_principal",
                        lambda self, t: _return(None))
    dispatch_calls: list[SimpleNamespace] = []

    async def fake_dispatch(self, t):
        dispatch_calls.append(t)
        t.node_session_id = "session-retry"
        return "session-retry"

    monkeypatch.setattr(TaskService, "_dispatch_persisted_task_runtime", fake_dispatch)
    sent: list[dict] = []

    async def fake_send(self, uid, tid, content, *, attachments=None, role=None,
                        client_message_id=None):
        sent.append({"user_id": uid, "content": content})
        return {}

    monkeypatch.setattr(TaskService, "send_task_message", fake_send)
    cleared_threads: list[str] = []

    class _PG:
        @classmethod
        async def clear_task_provider_thread(cls, tid):
            cleared_threads.append(tid)

    import db as db_module

    monkeypatch.setattr(db_module.PostgresClient, "clear_task_provider_thread",
                        classmethod(lambda cls, tid: _PG.clear_task_provider_thread(tid)))
    return dispatch_calls, sent, cleared_threads


# ── 分类器 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "执行节点离线（node-1 is offline）",
        "节点控制面暂不可用，请确认节点服务已启动后重试",
        "执行节点心跳超时（heartbeat stale）",
        "执行节点连接中断（disconnected）",
        "connect error: connection refused",
        "agent-compose-runtime not found on node",
        "节点上的 Agent 运行环境不可用（未安装或依赖缺失）",
        "请求超时 etimedout",
    ],
)
def test_classify_transient(text):
    assert _classify_task_failure(text) == "transient"


@pytest.mark.parametrize(
    "text",
    [
        "prompt is too long",
        "Your request exceeded the context_length_exceeded limit",
        "maximum context length is 202752 tokens",
        "上游返回：输入太长",
        "对话过长，请压缩",
        "invalid_request_error: tools[0] schema invalid",
        "request too large",
        "413 Payload Too Large",
        "messages is too long",
    ],
)
def test_classify_poisoned(text):
    assert _classify_task_failure(text) == "poisoned"


@pytest.mark.parametrize(
    "text",
    [
        "401 Unauthorized",
        "HTTP 403 Forbidden",
        "invalid api key",
        "quota exceeded for this account",
        "配额不足，请充值",
        "429 rate limit exceeded",
        "登录态已过期",
    ],
)
def test_classify_agent_error(text):
    assert _classify_task_failure(text) == "agent_error"


def test_classify_unknown_defaults_to_agent_error():
    # 分类不明确保守归 agent_error：不自动重试，人看得见原因。
    assert _classify_task_failure("有些没见过的失败") == "agent_error"
    assert _classify_task_failure("") == "agent_error"


def test_classify_poisoned_beats_transient():
    # 一条文本同时带瞬态词与超限词：续 session 必死，poisoned 优先。
    assert _classify_task_failure("node disconnected: context length exceeded") == "poisoned"


def test_classify_status_code_word_boundary():
    # "14137 tokens" 里的 "413" 不该被词边界正则误吞成超限。
    assert _classify_task_failure("estimated 14137 tokens, node offline") == "transient"


# ── _mark_dispatch_failed 的分类落盘与保守升格 ─────────────────────────


@pytest.mark.asyncio
async def test_mark_dispatch_failed_records_class_and_stays_pending():
    task = _task(status="pending")
    await TaskService()._mark_dispatch_failed(task, "节点控制面暂不可用")
    assert task.status == "pending"
    assert task.config_snapshot["failure_class"] == "transient"


@pytest.mark.asyncio
async def test_mark_dispatch_failed_promotes_non_transient_to_terminal():
    # 非 terminal 的失败若被分类判成 agent_error，保守升格 terminal（status=error）。
    task = _task(status="pending")
    await TaskService()._mark_dispatch_failed(task, "quota exceeded")
    assert task.status == "error"
    assert task.config_snapshot["failure_class"] == "agent_error"


@pytest.mark.asyncio
async def test_mark_dispatch_failed_explicit_transient_wins_over_text():
    # caller 已判 retryable（UNAVAILABLE）时显式传 transient，"down" 这种裸文本
    # 不会被默认分类推成 terminal。
    task = _task(status="pending")
    await TaskService()._mark_dispatch_failed(task, "down", failure_class="transient")
    assert task.status == "pending"
    assert task.config_snapshot["failure_class"] == "transient"


# ── retry_failed_task 判定链 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retry_never_ran_redispatches_without_notice(monkeypatch):
    task = _task(status="pending", workspace_state="dispatch_failed",
                 node_session_id=None,
                 config_snapshot={"dispatch_error": "节点控制面暂不可用",
                                  "failure_class": "transient"})
    dispatch_calls, sent, _ = _install_service_stubs(monkeypatch, task)

    result = await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID))

    assert result["retried"] is True
    assert result["mode"] == "redispatch"
    assert len(dispatch_calls) == 1
    assert sent == []  # 未开跑的会话不投任何续跑消息
    assert task.config_snapshot["retry_count"] == 1


@pytest.mark.asyncio
async def test_retry_transient_resumes_session_and_delivers_notice(monkeypatch):
    task = _task(status="error", workspace_state="ready", node_session_id="session-live",
                 config_snapshot={"dispatch_error": "执行节点离线（offline）",
                                  "failure_class": "transient"})
    _install_service_stubs(monkeypatch, task)

    result = await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID))

    assert result["mode"] == "resume"
    # 续 session：不清运行时句柄（_dispatch_persisted_task_runtime 对停掉的会话
    # 按同 workspace/状态拉起，provider 上下文延续）。
    assert task.node_session_id == "session-live"


@pytest.mark.asyncio
async def test_retry_transient_notice_carries_failure_reason(monkeypatch):
    task = _task(status="error", workspace_state="ready",
                 config_snapshot={"dispatch_error": "执行节点离线",
                                  "failure_class": "transient"})
    _, sent, _ = _install_service_stubs(monkeypatch, task)

    await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID))

    assert len(sent) == 1
    assert "执行节点离线" in sent[0]["content"]


@pytest.mark.asyncio
async def test_retry_poisoned_fresh_session_clears_handle_and_thread(monkeypatch):
    task = _task(status="error", workspace_state="ready", node_session_id="session-dead",
                 config_snapshot={"dispatch_error": "prompt is too long",
                                  "failure_class": "poisoned"})
    dispatch_calls, sent, cleared = _install_service_stubs(monkeypatch, task)

    result = await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID))

    assert result["mode"] == "fresh_session"
    assert cleared == [str(TASK_ID)]  # provider 线程绑定清掉，新开上下文
    assert task.node_session_id is None  # 运行时句柄清掉 → 同一工作目录重派新 session
    assert len(sent) == 1
    assert "既有产物" in sent[0]["content"]
    assert len(dispatch_calls) == 0  # 新 session 由 send_task_message 内部派发（此处已打桩）


@pytest.mark.asyncio
async def test_retry_manual_is_not_capped_and_logged(monkeypatch):
    task = _task(status="pending", workspace_state="dispatch_failed",
                 config_snapshot={"dispatch_error": "节点控制面暂不可用",
                                  "failure_class": "transient",
                                  "auto_retry_count": AUTO_RETRY_MAX})
    _install_service_stubs(monkeypatch, task)

    # 手动重试不受 auto_retry_count 上限约束。
    result = await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID))
    assert result["retried"] is True


@pytest.mark.asyncio
async def test_retry_auto_requires_transient(monkeypatch):
    task = _task(status="pending", workspace_state="dispatch_failed",
                 config_snapshot={"dispatch_error": "quota exceeded",
                                  "failure_class": "agent_error"})
    _install_service_stubs(monkeypatch, task)

    with pytest.raises(ValueError) as exc:
        await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID), auto=True)
    assert str(exc.value) == "retry_not_auto_eligible"


@pytest.mark.asyncio
async def test_retry_auto_exhausted_converts_to_agent_error(monkeypatch):
    task = _task(status="pending", workspace_state="dispatch_failed",
                 config_snapshot={"dispatch_error": "节点控制面暂不可用",
                                  "failure_class": "transient",
                                  "auto_retry_count": AUTO_RETRY_MAX})
    _install_service_stubs(monkeypatch, task)
    notified: list[dict] = []

    import user_platform.notify_core as notify_core

    def fake_emit(event_type, **kw):
        notified.append({"event_type": event_type, "message": kw.get("message")})

    monkeypatch.setattr(notify_core, "emit_notification_background", fake_emit)

    with pytest.raises(ValueError) as exc:
        await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID), auto=True)

    assert str(exc.value) == "retry_limit_reached"
    assert task.config_snapshot["failure_class"] == "agent_error"
    assert "自动重试" in task.config_snapshot["dispatch_error"]
    assert notified and notified[0]["event_type"] == "task.ended"


@pytest.mark.asyncio
async def test_retry_auto_stamps_backoff_by_attempt(monkeypatch):
    task = _task(status="pending", workspace_state="dispatch_failed",
                 config_snapshot={"dispatch_error": "节点控制面暂不可用",
                                  "failure_class": "transient",
                                  "auto_retry_count": 1})
    _install_service_stubs(monkeypatch, task)
    updates: list[dict] = []
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub(updates)))

    await TaskService().retry_failed_task(str(USER_ID), str(TASK_ID), auto=True)

    snaps = [kw for _, kw in updates if "config_snapshot" in kw]
    assert snaps and snaps[0]["config_snapshot"]["auto_retry_count"] == 2
    # 第 2 次自动重试的退避档位是 300s。
    assert AUTO_RETRY_BACKOFF_SECONDS[1] == 300
    due = datetime.fromisoformat(snaps[0]["config_snapshot"]["session_retry_at"])
    assert due > datetime.now(UTC) + timedelta(seconds=200)


@pytest.mark.asyncio
async def test_retry_budget_resets_when_turn_starts(monkeypatch):
    # 轮次真的开跑 → 预算归零：连续失败计数，恢复过一次的会话重新拥有完整预算。
    task = _task(status="processing", workspace_state="ready",
                 config_snapshot={"failure_class": "transient",
                                  "auto_retry_count": 1,
                                  "retry_count": 3,
                                  "session_retry_at": "2020-01-01T00:00:00+00:00"})
    updates: list[dict] = []
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub(updates)))
    monkeypatch.setattr(task_service_module.Task, "get_or_none", classmethod(
        lambda cls, **kw: _return(task)))
    monkeypatch.setattr(TaskService, "_owned_task_or_raise",
                        lambda self, uid, tid, role=None: _return(task))
    monkeypatch.setattr(TaskService, "_record_status_transition",
                        lambda self, *a, **kw: _return(None))
    monkeypatch.setattr(TaskService, "_persist_task_event",
                        lambda self, *a, **kw: _return(None))
    monkeypatch.setattr(TaskService, "_deliver_turn",
                        lambda self, *a, **kw: _return({"accepted": True}))
    monkeypatch.setattr(TaskService, "_resolve_task_active_model",
                        lambda self, *a, **kw: _return("m1"))
    monkeypatch.setattr(TaskService, "_message_send_lock",
                        lambda self, tid: _NullAsyncContext())
    monkeypatch.setattr(TaskService, "_claim_message_for_dispatch",
                        lambda self, t, row: _return(("pending", 1)))
    monkeypatch.setattr(TaskService, "_persist_user_input_item",
                        lambda self, *a, **kw: _return(SimpleNamespace(
                            id=uuid.uuid4(), client_message_id="cmid",
                            delivery_status="pending", delivery_attempt=1)))

    class _Client:
        enabled = True

        async def send_session_input(self, *a, **kw):
            return {"accepted": True}

    monkeypatch.setattr(task_service_module, "get_local_node_client", lambda: _Client())

    # turn_started 事件流过 task_events 生成器：预算应被清空。
    task.node_session_id = "session-live"

    class _EventsClient(_Client):
        async def follow_session_events(self, session_id):
            yield {"kind": "structured", "event_type": "agent_turn_started"}
            yield {"kind": "message", "payload": {}}

    monkeypatch.setattr(task_service_module, "get_local_node_client", lambda: _EventsClient())
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub(updates)))

    consumed = [event async for event in TaskService().task_events(str(USER_ID), str(TASK_ID))]

    assert any(e.get("kind") == "structured" for e in consumed)
    snaps = [kw for _, kw in updates if "config_snapshot" in kw]
    assert snaps and all(
        key not in snaps[-1]["config_snapshot"]
        for key in ("auto_retry_count", "session_retry_at", "failure_class")
    )


class _NullAsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


# ── TaskRuntimeWorker：自动重试边界 ─────────────────────────────────────


def _worker_with_stub_service(monkeypatch, service_stub):
    monkeypatch.setattr(worker_module, "TaskService", lambda: service_stub)


@pytest.mark.asyncio
async def test_worker_auto_retries_transient_failed_session(monkeypatch):
    task = _task(status="error", workspace_state="ready",
                 config_snapshot={"dispatch_error": "执行节点离线",
                                  "failure_class": "transient"})
    retried: list[str] = []

    class _StubService:
        async def _dispatch_persisted_task_runtime(self, t):
            raise ValueError("node_server_unavailable")

        async def retry_failed_task(self, uid, tid, *, auto=False):
            retried.append((str(tid), auto))
            return {}

    _worker_with_stub_service(monkeypatch, _StubService())
    monkeypatch.setattr(worker_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub().order_by().__class__() if False else _SeqStub([task])))
    monkeypatch.setattr(worker_module, "get_local_node_client",
                        lambda: SimpleNamespace(enabled=True))

    await worker_module.task_runtime_worker.recover_pending()

    assert retried == [(str(TASK_ID), True)]


class _SeqStub:
    """Task.filter(...).order_by(...) 链返回给定列表。"""

    def __init__(self, rows):
        self._rows = rows

    def order_by(self, *a):
        return self

    def exclude(self, **kw):
        return self

    def __await__(self):
        async def _coro():
            return self._rows
        return _coro().__await__()

    def __aiter__(self):
        async def _gen():
            for row in self._rows:
                yield row
        return _gen()


@pytest.mark.asyncio
async def test_worker_skips_poisoned_and_agent_error_sessions(monkeypatch):
    task = _task(status="error", workspace_state="ready",
                 config_snapshot={"dispatch_error": "prompt is too long",
                                  "failure_class": "poisoned"})
    retried: list[str] = []

    class _StubService:
        async def _dispatch_persisted_task_runtime(self, t):
            return "session-x"

        async def retry_failed_task(self, uid, tid, *, auto=False):
            retried.append(str(tid))
            return {}

    _worker_with_stub_service(monkeypatch, _StubService())
    monkeypatch.setattr(worker_module.Task, "filter", classmethod(
        lambda cls, **kw: _SeqStub([task])))
    monkeypatch.setattr(worker_module, "get_local_node_client",
                        lambda: SimpleNamespace(enabled=True))

    await worker_module.task_runtime_worker.recover_pending()

    assert retried == []  # poisoned 不自动，等人工


@pytest.mark.asyncio
async def test_worker_lazy_classifies_unclassified_transient(monkeypatch):
    # node_server/task_finalize 落盘的失败不带分类（另一进程）。worker 对显式
    # 命中 transient 的原因懒分类并续跑；分类不明仍保守不动。
    task = _task(status="error", workspace_state="ready",
                 config_snapshot={"dispatch_error": "执行节点离线（offline）"})
    retried: list[str] = []
    updates: list[dict] = []

    class _StubService:
        async def _dispatch_persisted_task_runtime(self, t):
            return "session-x"

        async def retry_failed_task(self, uid, tid, *, auto=False):
            retried.append((str(tid), auto))
            return {}

    _worker_with_stub_service(monkeypatch, _StubService())
    monkeypatch.setattr(worker_module.Task, "filter", classmethod(
        lambda cls, **kw: _SeqStub([])
        if "status__in" in kw else
        (_SeqStub([task]) if "status" in kw else _filter_stub(updates))))
    monkeypatch.setattr(worker_module, "get_local_node_client",
                        lambda: SimpleNamespace(enabled=True))

    await worker_module.task_runtime_worker.recover_pending()

    assert retried == [(str(TASK_ID), True)]
    # 分类已回写快照，下一轮不再重算。
    assert task.config_snapshot["failure_class"] == "transient"

    # 分类不明的行不动。
    unclear = _task(id=uuid.uuid4(), status="error", workspace_state="ready",
                    config_snapshot={"dispatch_error": "有些没见过的失败"})
    retried.clear()
    monkeypatch.setattr(worker_module.Task, "filter", classmethod(
        lambda cls, **kw: _SeqStub([unclear])))
    await worker_module.task_runtime_worker.recover_pending()
    assert retried == []


@pytest.mark.asyncio
async def test_worker_respects_session_retry_backoff(monkeypatch):
    future = (datetime.now(UTC) + timedelta(seconds=600)).isoformat()
    task = _task(status="error", workspace_state="ready",
                 config_snapshot={"dispatch_error": "执行节点离线",
                                  "failure_class": "transient",
                                  "session_retry_at": future})
    retried: list[str] = []

    class _StubService:
        async def _dispatch_persisted_task_runtime(self, t):
            return "session-x"

        async def retry_failed_task(self, uid, tid, *, auto=False):
            retried.append(str(tid))
            return {}

    _worker_with_stub_service(monkeypatch, _StubService())
    monkeypatch.setattr(worker_module.Task, "filter", classmethod(
        lambda cls, **kw: _SeqStub([task])))
    monkeypatch.setattr(worker_module, "get_local_node_client",
                        lambda: SimpleNamespace(enabled=True))

    await worker_module.task_runtime_worker.recover_pending()

    assert retried == []  # 退避未到期，不重试


@pytest.mark.asyncio
async def test_worker_dispatch_retry_counts_and_backs_off(monkeypatch):
    # 第一次 dispatch 失败：auto_retry_count 0→1，退避 60s。
    task = _task(status="pending", workspace_state="pending", content="",
                 config_snapshot={})
    updates: list[dict] = []
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub(updates)))
    # worker 模块引用的是同一份 Task 类，patch 一次两边都生效。
    monkeypatch.setattr(worker_module.Task, "filter", task_service_module.Task.filter)

    class _StubService:
        async def _dispatch_persisted_task_runtime(self, t):
            raise ValueError("node_server_unavailable")

        async def _exhaust_auto_retry(self, t, reason, count):
            raise AssertionError("首次失败不应触发上限转人工")

    worker = worker_module.task_runtime_worker
    await worker._schedule_retry(_StubService(), task)

    snaps = [kw.get("config_snapshot") for _, kw in updates if "config_snapshot" in kw]
    assert snaps and snaps[0]["auto_retry_count"] == 1
    assert "dispatch_retry_at" in snaps[0]


@pytest.mark.asyncio
async def test_worker_dispatch_retry_gives_up_after_limit(monkeypatch):
    # 上限用尽：转 agent_error（落 error + 通知），不再排退避。
    task = _task(status="pending", workspace_state="dispatch_failed",
                 config_snapshot={"dispatch_error": "节点控制面暂不可用",
                                  "failure_class": "transient",
                                  "auto_retry_count": AUTO_RETRY_MAX})
    exhausted: list[int] = []
    monkeypatch.setattr(task_service_module.Task, "filter", classmethod(
        lambda cls, **kw: _filter_stub()))
    monkeypatch.setattr(TaskService, "_record_status_transition",
                        lambda self, *a, **kw: _return(None))
    monkeypatch.setattr(TaskService, "_park_task_api_key",
                        lambda self, t: _return(None))
    monkeypatch.setattr(TaskService, "_disable_task_mcp_principal",
                        lambda self, t: _return(None))

    class _StubService:
        async def _exhaust_auto_retry(self, t, reason, count):
            exhausted.append(count)
            # 真实现走 task_service._exhaust_auto_retry：本地模拟分类改写 +
            # 终态化（用打过桩的类方法，绕开 IO）。
            snap = dict(t.config_snapshot or {})
            snap["failure_class"] = "agent_error"
            t.config_snapshot = snap
            if (t.status or "") == "pending":
                await TaskService()._mark_dispatch_failed(
                    t, "自动重试 2 次后仍失败", terminal=True, failure_class="agent_error"
                )

    await worker_module.task_runtime_worker._schedule_retry(_StubService(), task)

    assert exhausted == [AUTO_RETRY_MAX]
    assert task.config_snapshot["failure_class"] == "agent_error"


@pytest.mark.asyncio
async def test_worker_loop_survives_retry_failure(monkeypatch):
    # 单个任务的重试失败不能把 worker 循环搞挂：异常被吞掉并记日志。
    task = _task(status="error", workspace_state="ready",
                 config_snapshot={"dispatch_error": "执行节点离线",
                                  "failure_class": "transient"})

    class _StubService:
        async def _dispatch_persisted_task_runtime(self, t):
            return "session-x"

        async def retry_failed_task(self, uid, tid, *, auto=False):
            raise RuntimeError("boom")

    _worker_with_stub_service(monkeypatch, _StubService())
    monkeypatch.setattr(worker_module.Task, "filter", classmethod(
        lambda cls, **kw: _SeqStub([task])))
    monkeypatch.setattr(worker_module, "get_local_node_client",
                        lambda: SimpleNamespace(enabled=True))

    # 不抛异常即通过。
    await worker_module.task_runtime_worker.recover_pending()
