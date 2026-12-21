"""回归：用户侧 Key 列表只返回**根 Key**。

任务/编辑器等派生**子 Key**（``parent_id`` 非空）是会话级临时凭证，跑完任务留下的
子 Key 不该出现在「智能体选择 Key」等用户侧下拉（2026-11-30：list_api_keys_by_user
漏了 ``parent_id IS NULL`` 过滤，任务子 Key 混进选择器）。这里用假连接池断言生成的
SQL 仍带根 Key 过滤，防止回归。
"""
from __future__ import annotations

import pytest

from db import PostgresClient


class _FakeConn:
    def __init__(self) -> None:
        self.sql: str | None = None
        self.params: tuple = ()

    async def fetch(self, sql, *params):
        self.sql = sql
        self.params = params
        return []


class _FakeAcquire:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    def acquire(self):
        return _FakeAcquire(self.conn)


@pytest.mark.asyncio
async def test_list_api_keys_by_user_only_roots(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(PostgresClient, "pool", _FakePool(conn))
    await PostgresClient.list_api_keys_by_user("user-1")
    assert "parent_id IS NULL" in (conn.sql or "")
    assert "user_id=$1" in (conn.sql or "")
    assert conn.params == ("user-1",)


@pytest.mark.asyncio
async def test_list_api_keys_by_user_project_filter_keeps_root_guard(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(PostgresClient, "pool", _FakePool(conn))
    await PostgresClient.list_api_keys_by_user("user-1", project_id="proj-1")
    assert "parent_id IS NULL" in (conn.sql or "")
    assert "project_id=$2" in (conn.sql or "")
    assert conn.params == ("user-1", "proj-1")