"""agent_dispatch 派发去重僵死窗口的可配置性（env / task / default 三级）。"""
from __future__ import annotations

import json
import pathlib
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from user_platform import agent_dispatch  # noqa: E402
import db  # noqa: E402  (server/db.py；PostgresClient.pool 去打补丁)


def _fake_conn(rows: list[dict]):
    """最小 asyncpg 连接替身：fetchrow 按调用序返回 ``rows`` 里的 dict。"""
    conn = MagicMock()
    conn.fetchrow = AsyncMock(side_effect=list(rows))
    return conn


def _fake_pool(conn) -> MagicMock:
    pool = MagicMock()
    acm = MagicMock()
    acm.__aenter__ = AsyncMock(return_value=conn)
    acm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire.return_value = acm
    return pool


# ── 纯函数：环境变量解析 ─────────────────────────────────────────────────


def test_env_parses_int(monkeypatch):
    monkeypatch.setenv("AGENT_DISPATCH_STALE_SECONDS", "7200")
    assert agent_dispatch._stale_seconds_from_env() == 7200


def test_env_absent_is_none(monkeypatch):
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    assert agent_dispatch._stale_seconds_from_env() is None


def test_env_garbage_is_none(monkeypatch):
    for raw in ("abc", "1.5", "", "   ", "0", "-10"):
        monkeypatch.setenv("AGENT_DISPATCH_STALE_SECONDS", raw)
        assert agent_dispatch._stale_seconds_from_env() is None, raw


# ── 纯函数：任务级 custom_props 解析 ─────────────────────────────────────


def test_task_props_reads_nested_key():
    assert (
        agent_dispatch._stale_seconds_from_task_props({"dispatch": {"stale_seconds": 900}})
        == 900
    )


def test_task_props_json_text_normalized():
    # asyncpg 无 jsonb codec 时返回 JSON 文本（同 service_work_task._jsonb_dict 的坑）
    raw = json.dumps({"dispatch": {"stale_seconds": 600}})
    assert agent_dispatch._stale_seconds_from_task_props(raw) == 600
    assert agent_dispatch._stale_seconds_from_task_props("not json{") is None


def test_task_props_missing_or_malformed_is_none():
    assert agent_dispatch._stale_seconds_from_task_props(None) is None
    assert agent_dispatch._stale_seconds_from_task_props({}) is None
    assert agent_dispatch._stale_seconds_from_task_props({"attrs": {"x": 1}}) is None
    assert (
        agent_dispatch._stale_seconds_from_task_props({"dispatch": {"other": 1}}) is None
    )
    assert (
        agent_dispatch._stale_seconds_from_task_props({"dispatch": {"stale_seconds": "abc"}})
        is None
    )
    assert (
        agent_dispatch._stale_seconds_from_task_props({"dispatch": {"stale_seconds": 0}})
        is None
    )
    assert (
        agent_dispatch._stale_seconds_from_task_props({"dispatch": {"stale_seconds": -5}})
        is None
    )


# ── 三级优先级：env > task > default ─────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_prefers_env(monkeypatch):
    """env 命中即短路——不查任务行（task 查询失败也必须放行）。"""
    monkeypatch.setenv("AGENT_DISPATCH_STALE_SECONDS", "60")
    with patch.object(db.PostgresClient, "pool", None):
        seconds, source = await agent_dispatch._resolve_stale_window("unused-issue")
    assert (seconds, source) == (60, "env")


@pytest.mark.asyncio
async def test_resolve_falls_back_to_task(monkeypatch):
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    conn = _fake_conn([{"custom_props": {"dispatch": {"stale_seconds": 1200}}}])
    with patch.object(db.PostgresClient, "pool", _fake_pool(conn)):
        seconds, source = await agent_dispatch._resolve_stale_window(
            "00000000-0000-0000-0000-000000000002"
        )
    assert (seconds, source) == (1200, "task")


@pytest.mark.asyncio
async def test_resolve_default_when_no_config(monkeypatch):
    """默认窗口与现网硬编码完全一致（3h），来源标 default。"""
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    conn = _fake_conn([{"custom_props": {}}])
    with patch.object(db.PostgresClient, "pool", _fake_pool(conn)):
        seconds, source = await agent_dispatch._resolve_stale_window(
            "00000000-0000-0000-0000-000000000003"
        )
    assert seconds == agent_dispatch._ACTIVE_STALE_SECONDS == 3 * 3600
    assert source == "default"


@pytest.mark.asyncio
async def test_resolve_default_when_task_lookup_fails(monkeypatch):
    """任务行查询异常 → 回默认放行（宁可多派不吞唤醒），不抛。"""
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    conn = MagicMock()
    conn.fetchrow = AsyncMock(side_effect=RuntimeError("boom"))
    with patch.object(db.PostgresClient, "pool", _fake_pool(conn)):
        seconds, source = await agent_dispatch._resolve_stale_window(
            "00000000-0000-0000-0000-000000000004"
        )
    assert (seconds, source) == (3 * 3600, "default")


@pytest.mark.asyncio
async def test_resolve_default_when_row_missing(monkeypatch):
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    conn = _fake_conn([None])
    with patch.object(db.PostgresClient, "pool", _fake_pool(conn)):
        seconds, source = await agent_dispatch._resolve_stale_window(
            "00000000-0000-0000-0000-000000000005"
        )
    assert (seconds, source) == (3 * 3600, "default")


@pytest.mark.asyncio
async def test_resolve_default_when_pool_missing(monkeypatch):
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    with patch.object(db.PostgresClient, "pool", None):
        seconds, source = await agent_dispatch._resolve_stale_window("whatever")
    assert (seconds, source) == (3 * 3600, "default")


# ── 查到的窗口确实喂进 mc_tasks 去重 SQL ─────────────────────────────────


@pytest.mark.asyncio
async def test_find_active_session_uses_resolved_window(monkeypatch):
    """去重 SQL 的窗口参数用的是解析出的窗口（此处 45s），而非 3h 硬编码。

    2026-11-21 起 SQL 改状态驱动（processing+running 不设窗，窗口只管
    pending/空闲放行），返回值也从裸 session_id 变 (session_id, issue_id) 元组。
    """
    monkeypatch.delenv("AGENT_DISPATCH_STALE_SECONDS", raising=False)
    session_conn = _fake_conn(
        [{"id": "11111111-1111-1111-1111-111111111111", "issue_id": "00000000-0000-0000-0000-000000000006"}]
    )
    task_conn = _fake_conn([{"custom_props": {"dispatch": {"stale_seconds": 45}}}])
    pool = MagicMock()
    acm_task = MagicMock()
    acm_task.__aenter__ = AsyncMock(return_value=task_conn)
    acm_task.__aexit__ = AsyncMock(return_value=False)
    acm_sess = MagicMock()
    acm_sess.__aenter__ = AsyncMock(return_value=session_conn)
    acm_sess.__aexit__ = AsyncMock(return_value=False)
    pool.acquire.side_effect = [acm_task, acm_sess]
    with patch.object(db.PostgresClient, "pool", pool):
        out = await agent_dispatch._find_active_issue_session(
            "00000000-0000-0000-0000-000000000006", 7
        )
    assert out == ("11111111-1111-1111-1111-111111111111", "00000000-0000-0000-0000-000000000006")
    # 第一次 acquire：任务行查询；第二次：会话去重查询
    sql = session_conn.fetchrow.await_args.args[0]
    assert "make_interval(secs => $4)" in sql
    assert session_conn.fetchrow.await_args.args[4] == 45
    # 状态驱动子句在 SQL 里（processing+running 不受窗口限制）
    assert "runtime_stage = 'running'" in sql
