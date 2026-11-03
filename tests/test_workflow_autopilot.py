"""Autopilot（D14）测试 —— 触发器并入工作流 + 两模式 + 单例闸门。

全程离线：不连 PG、不起真 APScheduler。覆盖：

1. ``TRIGGER_KINDS`` 含 cron/once/event；once/event 不强制 cron 表达式（回归：cron 仍强制）。
2. ``autopilot`` 段校验：缺省 = run-only（存量定义零影响）；非法 mode 报错；
   create-issue 缺 task 模板报错。
3. ``_schedulable_triggers_of``：cron/once 返回，event 不返回（事件驱动不挂 job）。
4. ``_autopilot_mode``：缺省 run-only，读到 create-issue。
5. ``build_trigger("once")`` → DateTrigger；cron 表达式 → CronTrigger。
6. 单例闸门：AsyncIOScheduler 默认 ``max_instances=1`` + ``coalesce=True``。

运行：``.venv/Scripts/python.exe -m pytest tests/test_workflow_autopilot.py -q``
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_PROJ = Path(__file__).resolve().parents[1]
if str(_PROJ) not in sys.path:
    sys.path.insert(0, str(_PROJ))
if str(_PROJ / "server") not in sys.path:
    sys.path.insert(0, str(_PROJ / "server"))

from agent_service_v2.workflow_schema import (
    AUTOPILOT_MODES,
    TRIGGER_KINDS,
    WorkflowDefError,
    validate_triggers,
    _validate_autopilot,
)


# ---------------------------------------------------------------------------
# 1. 触发器 kind 取值域
# ---------------------------------------------------------------------------
def test_trigger_kinds_declared():
    assert TRIGGER_KINDS == ("cron", "once", "event")


def test_once_trigger_needs_no_cron():
    triggers = validate_triggers({"triggers": [{"id": "nightly", "kind": "once"}]})
    assert triggers[0]["kind"] == "once"
    assert triggers[0]["enabled"] is True


def test_event_trigger_needs_no_cron():
    triggers = validate_triggers({"triggers": [{"id": "on_push", "kind": "event"}]})
    assert triggers[0]["kind"] == "event"


def test_cron_trigger_still_requires_expression():
    with pytest.raises(WorkflowDefError, match="needs a cron expression"):
        validate_triggers({"triggers": [{"id": "bad", "kind": "cron"}]})


def test_unknown_trigger_kind_rejected():
    with pytest.raises(WorkflowDefError, match="unknown kind"):
        validate_triggers({"triggers": [{"id": "x", "kind": "webhook"}]})


# ---------------------------------------------------------------------------
# 2. autopilot 段校验
# ---------------------------------------------------------------------------
def test_autopilot_absent_is_backwards_compatible():
    # 存量定义（无 autopilot 段）必须零影响。
    _validate_autopilot({"nodes": []})


def test_autopilot_default_run_only():
    _validate_autopilot({"autopilot": {}})


def test_autopilot_invalid_mode():
    with pytest.raises(WorkflowDefError, match="autopilot.mode must be one of"):
        _validate_autopilot({"autopilot": {"mode": "fire-and-forget"}})


def test_autopilot_create_issue_requires_task_template():
    with pytest.raises(WorkflowDefError, match="requires a non-empty 'task'"):
        _validate_autopilot({"autopilot": {"mode": "create-issue"}})
    # 给了模板就通过。
    _validate_autopilot({
        "autopilot": {"mode": "create-issue", "task": {"title": "standup"}}
    })


def test_autopilot_modes_declared():
    assert AUTOPILOT_MODES == ("run-only", "create-issue")


# ---------------------------------------------------------------------------
# 3/4. scheduler 侧纯函数（模块级，import 时不触发 db 连接）
# ---------------------------------------------------------------------------
def _sched_mod():
    """延迟 import：workflow_scheduler 顶层 import db，需 server/ 在 path 上。"""
    import agent_service_v2.workflow_scheduler as m
    return m


def test_schedulable_triggers_excludes_event():
    m = _sched_mod()
    definition = {
        "triggers": [
            {"id": "c1", "kind": "cron", "cron": "0 9 * * *"},
            {"id": "o1", "kind": "once"},
            {"id": "e1", "kind": "event"},
        ]
    }
    got = {t["id"] for t in m._schedulable_triggers_of(definition)}
    assert got == {"c1", "o1"}          # event 不挂 APS job
    assert "e1" not in got


def test_schedulable_triggers_skips_disabled():
    m = _sched_mod()
    definition = {
        "triggers": [{"id": "c1", "kind": "cron", "cron": "0 9 * * *", "enabled": False}]
    }
    assert m._schedulable_triggers_of(definition) == []


def test_schedulable_triggers_tolerates_bad_definition():
    m = _sched_mod()
    assert m._schedulable_triggers_of({"triggers": "not-an-array"}) == []
    assert m._schedulable_triggers_of(None) == []


def test_autopilot_mode_defaults_run_only():
    m = _sched_mod()
    assert m._autopilot_mode({"nodes": []}) == "run-only"
    assert m._autopilot_mode({"autopilot": {}}) == "run-only"


def test_autopilot_mode_reads_create_issue():
    m = _sched_mod()
    assert m._autopilot_mode({"autopilot": {"mode": "create-issue"}}) == "create-issue"


# ---------------------------------------------------------------------------
# 5/6. APS 触发器 + 单例闸门
# ---------------------------------------------------------------------------
def test_build_trigger_once_is_date_trigger():
    from apscheduler.triggers.date import DateTrigger
    m = _sched_mod()
    assert isinstance(m.build_trigger("once"), DateTrigger)


def test_build_trigger_cron():
    from apscheduler.triggers.cron import CronTrigger
    m = _sched_mod()
    assert isinstance(m.build_trigger("0 9 * * *"), CronTrigger)


def test_scheduler_is_singleton_with_max_instances_one():
    m = _sched_mod()
    sched = m.WorkflowScheduler()
    defaults = sched._scheduler._job_defaults
    # 同一 trigger 不重叠 = per-workflow 单例闸门（run-only 不与下次抢跑）。
    assert defaults["max_instances"] == 1
    assert defaults["coalesce"] is True


def test_get_workflow_scheduler_is_singleton():
    m = _sched_mod()
    assert m.get_workflow_scheduler() is m.get_workflow_scheduler()
