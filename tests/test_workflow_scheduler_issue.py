"""workflow_scheduler 的 create-issue（autopilot）修复行为测试（无 DB、全 mock）。

运行：``.venv/Scripts/python.exe -m pytest tests/test_workflow_scheduler_issue.py -q``

覆盖：
- ``_create_issue_and_link`` 是**实例方法调用**（修复点：原来 getattr 模块级
  ``create`` 恒为 None，create-issue 模式永远降级 run-only）。
- kwargs 过滤：模板里的 note 等展示性键不透传（**kwargs 会 TypeError）。
- user_id 来自 def 的 owner（``def_row["user_id"]``），缺 owner → 不建任务、
  返回 None（落 run-only）并告警，不编造用户。
- 模板缺 title → None。
- service.create 抛 TaskError → 原样上抛（由 _fire 的 try/except 落 run-only）。
"""
from __future__ import annotations

import sys
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from agent_service_v2 import workflow_scheduler  # noqa: E402
from user_platform import service_work_task as workflow_scheduler_service_work_task  # noqa: E402


DEF_ROW = {"id": 101, "user_id": "user-owner-1", "version": 3}
TRIGGER = {"id": "nightly", "kind": "cron", "cron": "0 2 * * *", "enabled": True}


def _def(autopilot: dict) -> dict:
    return {"autopilot": autopilot}


@pytest.mark.asyncio
async def test_create_issue_uses_owner_and_instance_method():
    captured: dict = {}

    async def fake_create(self, **kwargs):
        captured.update(kwargs)
        return {"id": "task-uuid-1", "code": "WT-0001"}

    with patch.object(
        workflow_scheduler_service_work_task.WorkTaskService, "create", fake_create
    ):
        out = await workflow_scheduler._create_issue_and_link(
            DEF_ROW,
            _def({"mode": "create-issue", "task": {"title": "夜巡", "priority": 3, "note": "展示用"}}),
            TRIGGER,
        )
    assert out == "task-uuid-1"
    # user_id 必须是 def 的 owner
    assert captured["user_id"] == "user-owner-1"
    # 模板字段透传，展示性键被过滤
    assert captured["title"] == "夜巡"
    assert captured["priority"] == 3
    assert "note" not in captured


@pytest.mark.asyncio
async def test_create_issue_without_owner_returns_none_and_skips():
    """owner=None（管理员/无主 def）：不建任务、不编造 user_id。"""
    with patch.object(
        workflow_scheduler_service_work_task.WorkTaskService, "create", AsyncMock()
    ) as mk:
        out = await workflow_scheduler._create_issue_and_link(
            {**DEF_ROW, "user_id": None},
            _def({"mode": "create-issue", "task": {"title": "夜巡"}}),
            TRIGGER,
        )
    assert out is None
    mk.assert_not_called()


@pytest.mark.asyncio
async def test_create_issue_missing_template_returns_none():
    assert await workflow_scheduler._create_issue_and_link(DEF_ROW, {}, TRIGGER) is None
    assert await workflow_scheduler._create_issue_and_link(
        DEF_ROW, _def({"mode": "create-issue"}), TRIGGER
    ) is None


@pytest.mark.asyncio
async def test_create_issue_empty_title_returns_none():
    with patch.object(
        workflow_scheduler_service_work_task.WorkTaskService, "create", AsyncMock()
    ) as mk:
        out = await workflow_scheduler._create_issue_and_link(
            DEF_ROW,
            _def({"mode": "create-issue", "task": {"title": "   "}}),
            TRIGGER,
        )
    assert out is None
    mk.assert_not_called()


@pytest.mark.asyncio
async def test_create_issue_service_failure_propagates_to_fire_fallback():
    """service.create 抛 TaskError → 上抛；_fire 的 try/except 会落 run-only。"""
    from user_platform.service_work_task import TaskError

    async def fake_create(self, **kwargs):
        raise TaskError("标题不能为空")

    with patch.object(
        workflow_scheduler_service_work_task.WorkTaskService, "create", fake_create
    ):
        with pytest.raises(TaskError):
            await workflow_scheduler._create_issue_and_link(
                DEF_ROW,
                _def({"mode": "create-issue", "task": {"title": "会炸的任务"}}),
                TRIGGER,
            )


@pytest.mark.asyncio
async def test_fire_falls_back_to_run_only_when_owner_missing(monkeypatch):
    """端到端语义：owner 缺失时 _fire 不中断，落回 run-only 路径。

    _fire 在函数体内 ``from agent_service_v2 import workflow_service, workflow_store``，
    所以打桩要打在**真实模块**上；``PostgresClient.pool`` 为空会提前 return，
    也要补一个真值。
    """
    fired: dict = {}
    definition = {
        "autopilot": {"mode": "create-issue", "task": {"title": "夜巡"}},
        "triggers": [TRIGGER],
    }

    class _FakeStore:
        @staticmethod
        async def get_def(def_id):
            return {**DEF_ROW, "user_id": None, "definition": definition}

    async def fake_run(*args, **kwargs):
        fired["called"] = True

    async def fake_validate_ok(*args, **kwargs):
        return [TRIGGER]

    import agent_service_v2.workflow_service as wfs
    import agent_service_v2.workflow_store as store
    from db import PostgresClient

    monkeypatch.setattr(store, "get_def", _FakeStore.get_def, raising=False)
    monkeypatch.setattr(wfs, "start_and_run_multi", fake_run, raising=False)
    monkeypatch.setattr(PostgresClient, "pool", object(), raising=False)

    await workflow_scheduler._fire(DEF_ROW["id"], TRIGGER["id"])
    assert fired.get("called") is True
