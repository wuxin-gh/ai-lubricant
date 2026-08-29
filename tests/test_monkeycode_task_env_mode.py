"""env_mode/env_id 下发字段：_build_session 按 task.config_snapshot 填档位。

环境档位（system/shared/isolated）决定节点上 session.home 指向哪。这里只验服务端
组装的下发包是否带上正确字段 + 拒非法值；节点侧重定向 home 的行为由 Go 侧覆盖。
"""
from __future__ import annotations

import uuid

import pytest

from monkeycode_compat.models_task import Task
from monkeycode_compat.task_service import TaskService


def _task(env_mode: str | None, env_id: str | None) -> Task:
    cfg: dict = {}
    if env_mode:
        cfg["env_mode"] = env_mode
    if env_id:
        cfg["env_id"] = env_id
    return Task(id=uuid.uuid4(), config_snapshot=cfg)


def test_build_session_isolated_omits_env_fields():
    """isolated/空档不下发 env_mode：节点默认就是 isolated，省字段更干净。"""
    s = TaskService()._build_session({"cli_name": "claude"}, _task(None, None))
    assert "envMode" not in s
    assert "envId" not in s


def test_build_session_shared_carries_env_id():
    s = TaskService()._build_session({"cli_name": "claude"}, _task("shared", "prod"))
    assert s["envMode"] == "shared"
    assert s["envId"] == "prod"


def test_build_session_system_carries_mode_only():
    s = TaskService()._build_session({"cli_name": "claude"}, _task("system", None))
    assert s["envMode"] == "system"
    assert "envId" not in s


def test_build_session_shared_without_env_id_is_rejected():
    """shared 必须带 env_id，否则派发到节点会被解析成空目录——在服务端就拦。"""
    with pytest.raises(ValueError, match="env_id"):
        TaskService()._build_session({"cli_name": "claude"}, _task("shared", None))


def test_build_session_rejects_unknown_mode():
    with pytest.raises(ValueError, match="unsupported env_mode"):
        TaskService()._build_session({"cli_name": "claude"}, _task("kubernetes", "x"))


def test_build_session_normalizes_case():
    s = TaskService()._build_session({"cli_name": "claude"}, _task("SHARED", "prod"))
    assert s["envMode"] == "shared"
