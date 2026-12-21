"""任务派发 A/B 档 MCP 恒挂（2026-11-15）：worktask/collab/squad 不进勾选框，
派发时自动补进下发集——任务会话内读任务/发评论/看小队是协作前提。

口径与 memory 恒挂同构（_principal_mcp_specs 内追加）；grants 有就保留、没有就补。
"""
from __future__ import annotations

import sys
import pathlib
import types
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from user_platform.task_service import TaskService  # noqa: E402


def _mk_task(issue_id: str | None = None) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id="00000000-0000-0000-0000-00000000000a",
        mcp_user_id=160,
        config_snapshot={},
        issue_id=issue_id,
    )


class _FakeConn:
    """executemany 捕获连接（tool_kind upsert 断言用）。"""

    def __init__(self, upserted: list[tuple]):
        self._upserted = upserted

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self._upserted.extend(rows)


class _FakePool:
    def __init__(self, upserted: list[tuple]):
        self._upserted = upserted

    def acquire(self):
        return _FakeConn(self._upserted)


def _install_mcp_store(monkeypatch, granted_ids: list[int]):
    """stub mcp_plugin_store 的三个读取点（服务目录 → grant → wire spec）。"""
    import mcp_plugin_store

    catalog = {
        "memory": {"id": 1, "enabled": True, "name": "memory", "kind": "builtin"},
        "worktask": {"id": 2, "enabled": True, "name": "worktask", "kind": "builtin"},
        "collab": {"id": 3, "enabled": True, "name": "collab", "kind": "builtin"},
        "squad": {"id": 4, "enabled": True, "name": "squad", "kind": "builtin"},
        "cdp-bridge": {"id": 9, "enabled": True, "name": "cdp-bridge", "kind": "builtin"},
    }

    # tool_kind upsert 的捕获池：executemany 调用记到这里（B 档 write 行断言用）。
    upserted: list[tuple] = []

    async def get_service_by_name(name):
        return catalog.get(name)

    async def get_service(sid):
        for svc in catalog.values():
            if svc["id"] == sid:
                return svc
        return None

    async def list_for_user(user_id):
        return list(granted_ids)

    # 真实 _mcp_service_wire_spec 是同步函数（返回 dict），stub 必须同形。
    def wire_spec(service, identity_token=None, gateway_base_url=""):
        return {"name": service["name"], "transport": "sse", "url": "/mcp/x/sse"}

    def is_stdio(service):
        return False

    # 身份 token 签发（每次派发轮换明文）——测试不连库，stub 成直接发一个假明文。
    import builtin_tool_store

    async def fake_get_token_by_target(*a, **k):
        return None

    async def fake_issue_token(*a, **k):
        return (object(), "tok-test")

    async def fake_rotate_token(*a, **k):
        return (object(), "tok-test")

    monkeypatch.setattr(builtin_tool_store, "get_token_by_target", fake_get_token_by_target)
    monkeypatch.setattr(builtin_tool_store, "issue_token", fake_issue_token)
    monkeypatch.setattr(builtin_tool_store, "rotate_token", fake_rotate_token)

    monkeypatch.setattr(mcp_plugin_store, "get_service_by_name", get_service_by_name)
    monkeypatch.setattr(mcp_plugin_store, "get_service", get_service)
    monkeypatch.setattr(mcp_plugin_store, "list_services_for_mcp_user", list_for_user)
    monkeypatch.setattr(
        "user_platform.resource_reference_service._mcp_service_wire_spec", wire_spec
    )
    monkeypatch.setattr(
        "user_platform.resource_reference_service.mcp_service_is_stdio", is_stdio
    )
    # pool 只被 tool_kind upsert 用到（agents 反查仅在 config_snapshot 有 env_id
    # 时触发；本测试的任务行没有）；用捕获池拿 write 授权行。
    from db import PostgresClient

    monkeypatch.setattr(PostgresClient, "pool", _FakePool(upserted))
    return upserted


@pytest.mark.asyncio
async def test_task_core_services_always_injected(monkeypatch):
    """principal 零授权 → worktask/collab/squad + memory 恒挂（A/B 档 + 基础能力）。
    同时断言 B 档：恒挂三件套的 write 方法级授权行被幂等补进 mcp_grants。"""
    from user_platform import config as up_config

    upserted = _install_mcp_store(monkeypatch, granted_ids=[])
    monkeypatch.setattr(
        up_config, "_explicit_gateway_origin", lambda: "", raising=False
    )
    svc = TaskService()
    with patch.object(svc, "_attach_agent_repos", AsyncMock(return_value=None)):
        specs = await svc._principal_mcp_specs(_mk_task())
    names = {s.get("name") for s in specs}
    assert {"memory", "worktask", "collab", "squad"} <= names
    # B 档：write 方法级授权（sse_gateway 的 write 闸门需要 '<svc>:write' 行）。
    assert sorted(upserted) == sorted([
        (160, "tool_kind", "worktask:write"),
        (160, "tool_kind", "collab:write"),
        (160, "tool_kind", "squad:write"),
    ])


@pytest.mark.asyncio
async def test_task_core_injection_keeps_user_grants(monkeypatch):
    """用户勾了 cdp-bridge → 恒挂集与勾选集并集下发，勾选不被挤掉。"""
    from user_platform import config as up_config

    _install_mcp_store(monkeypatch, granted_ids=[9])
    monkeypatch.setattr(
        up_config, "_explicit_gateway_origin", lambda: "", raising=False
    )
    svc = TaskService()
    with patch.object(svc, "_attach_agent_repos", AsyncMock(return_value=None)):
        specs = await svc._principal_mcp_specs(_mk_task())
    names = {s.get("name") for s in specs}
    assert {"memory", "worktask", "collab", "squad", "cdp-bridge"} <= names
