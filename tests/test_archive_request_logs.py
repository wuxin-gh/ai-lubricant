"""Tests for request-log archival (archive_request_logs / cleanup_archive_logs).

全局保留最新 N 条完整日志（request_logs 主表），超出的行「元数据搬进 request_logs_archive
+ 主表 DELETE 整行」（body 随之删除，TOAST 可被 autovacuum 回收）。归档表按
「日志保留条数 / 数据保留天数」清理。
覆盖：源码结构 + mock pool 行为（关闭早退 / 单事务 CTE 形态 / 参数透传 / advisory lock）。
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from db import PostgresClient

# 归档表不得包含的 7 个大字段（只留元数据）
BIG_FIELDS = (
    "request_body",
    "router_request_body",
    "router_response_body",
    "response_body",
    "request_headers",
    "router_request_headers",
    "response_headers",
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def reset_pool():
    original = PostgresClient.pool
    PostgresClient.pool = None
    yield
    PostgresClient.pool = original


def _fake_pool(execute_return="DELETE 0", advisory_locked=True):
    conn = AsyncMock()
    conn.execute = AsyncMock(return_value=execute_return)
    # pg_try_advisory_lock -> True / pg_advisory_unlock -> True
    conn.fetchval = AsyncMock(return_value=advisory_locked)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    return pool, conn


# ── 源码结构 ────────────────────────────────────────────────────────────────

def test_archive_table_ddl_excludes_big_fields():
    """归档表 request_logs_archive 只留元数据，不得含 7 个大 JSONB 字段。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    start = source.index("CREATE TABLE IF NOT EXISTS request_logs_archive")
    end = source.index(")", source.index("archived_at", start))
    ddl = source[start:end]
    for field in BIG_FIELDS:
        assert field not in ddl, f"归档表不应包含大字段 {field}"
    # 元数据关键列在（attempt_key/attempt_no 取代旧 parent_log_id）
    for col in ("id BIGINT PRIMARY KEY", "attempt_key TEXT NOT NULL", "attempt_no INTEGER NOT NULL", "provider_name", "archived_at"):
        assert col in ddl, f"归档表缺少列 {col}"


def test_archive_method_moves_then_deletes():
    """archive_request_logs：先 INSERT 归档表 RETURNING，再按 moved 的 id DELETE 主表（单事务 CTE）。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    start = source.index("async def archive_request_logs")
    end = source.index("\n    @classmethod", start + 1)
    body = source[start:end]
    # CTE：victims -> moved(INSERT ... RETURNING) -> DELETE ... IN (moved)
    assert "INSERT INTO request_logs_archive" in body
    assert "RETURNING id" in body
    assert "DELETE FROM request_logs WHERE id IN (SELECT id FROM moved)" in body
    # 按 id DESC OFFSET N 定位归档水位线
    assert "ORDER BY id DESC OFFSET $1 LIMIT 1" in body
    # advisory lock 防并发
    assert "pg_try_advisory_lock" in body
    assert "pg_advisory_unlock" in body


def test_cleanup_archive_logs_by_days_and_entries():
    """cleanup_archive_logs：按 archived_at 天数 + 按条数（id DESC OFFSET）删归档表。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    start = source.index("async def cleanup_archive_logs")
    end = source.index("\n    @classmethod", start + 1)
    body = source[start:end]
    assert "DELETE FROM request_logs_archive" in body
    assert "archived_at <" in body
    assert "ORDER BY id DESC OFFSET" in body


def test_cleanup_chain_wires_archive():
    """cleanup_request_logs 依次归档 + 清理归档表。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    start = source.index("async def cleanup_request_logs")
    end = source.index("\n    @classmethod", start + 1)
    body = source[start:end]
    assert "archive_request_logs" in body
    assert "cleanup_archive_logs" in body


def test_trim_per_provider_removed():
    """旧的按渠道 UPDATE=NULL 瘦身实现应已移除。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    assert "async def trim_logs_per_provider" not in source


def test_config_accessor_exists():
    config = (PROJECT_ROOT / "config.py").read_text(encoding="utf-8")
    assert "get_archive_keep_entries" in config
    assert "archive_keep_entries" in config


def test_detail_falls_back_to_archive():
    """get_request_log_detail 查不到实时行时回退归档表，标记 archived。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    start = source.index("async def get_request_log_detail")
    end = source.index("\n    @classmethod", start + 1)
    body = source[start:end]
    assert "request_logs_archive" in body
    assert 'data["archived"]' in body or '"archived"' in body


def test_query_supports_source_filter():
    """query_request_logs 支持 source=live/archive/all。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    start = source.index("async def query_request_logs")
    end = source.index("\n    @classmethod", start + 1)
    body = source[start:end]
    assert "request_logs_archive" in body
    assert "UNION ALL" in body


def test_stats_union_archive():
    """B 类累计统计合并归档表，避免归档后漏数。"""
    source = (PROJECT_ROOT / "db.py").read_text(encoding="utf-8")
    # 至少总成功数与 token 榜合并了归档表
    assert source.count("request_logs_archive") >= 5


def test_admin_archive_endpoint_is_non_blocking():
    """/archive-logs 端点后台触发、立即返回，不在请求内 await 全表 SQL。"""
    admin = (PROJECT_ROOT / "admin.py").read_text(encoding="utf-8")
    assert "/config/main/archive-logs" in admin
    # 兼容别名保留
    assert "/config/main/trim-logs" in admin
    start = admin.index("async def _trigger_archive_logs")
    end = admin.index("\n@router", start + 1)
    body = admin[start:end]
    assert "asyncio.create_task(_run_archive_logs" in body
    assert "await PostgresClient.archive_request_logs" not in body


def test_cleanup_loop_uses_configurable_hour():
    """clean_response_loop 用 get_cleanup_hour() 判定触发整点，而非硬编码 == 2。"""
    rl = (PROJECT_ROOT / "rate_limiter.py").read_text(encoding="utf-8")
    assert "get_cleanup_hour" in rl
    assert "datetime.now().hour == 2" not in rl


# ── mock pool 行为 ───────────────────────────────────────────────────────────

def test_archive_disabled_short_circuits(reset_pool):
    """keep_entries <= 0（含默认关闭）时不应触碰连接池，返回 0。"""
    pool, conn = _fake_pool()
    PostgresClient.pool = pool

    assert run(PostgresClient.archive_request_logs(0)) == 0
    assert run(PostgresClient.archive_request_logs(-5)) == 0

    pool.acquire.assert_not_called()
    conn.execute.assert_not_awaited()


def test_archive_no_pool_returns_zero(reset_pool):
    """无连接池时安全早退，返回 0。"""
    PostgresClient.pool = None
    assert run(PostgresClient.archive_request_logs(5)) == 0


def test_archive_skips_when_lock_unavailable(reset_pool):
    """拿不到 advisory lock 时跳过，返回 0，不执行归档 SQL。"""
    pool, conn = _fake_pool(advisory_locked=False)
    PostgresClient.pool = pool

    assert run(PostgresClient.archive_request_logs(3)) == 0

    # 只调用了 pg_try_advisory_lock（fetchval），未执行归档 execute
    conn.fetchval.assert_awaited()
    conn.execute.assert_not_awaited()


def test_archive_runs_cte_with_keep_entries_param(reset_pool):
    """keep_entries > 0：执行归档 CTE，N 作为参数透传（不字符串拼接），返回归档行数。"""
    # 第一批删 42 行，第二批 0 行终止循环；末尾一项供 finally 的 pg_advisory_unlock
    conn = AsyncMock()
    conn.execute = AsyncMock(side_effect=["DELETE 42", "DELETE 0", "SELECT 1"])
    conn.fetchval = AsyncMock(return_value=True)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    PostgresClient.pool = pool

    archived = run(PostgresClient.archive_request_logs(3))

    # 首个 execute 应为归档 CTE
    first_sql = conn.execute.await_args_list[0].args[0]
    assert "INSERT INTO request_logs_archive" in first_sql
    assert "DELETE FROM request_logs" in first_sql
    # N 与 batch_size 通过参数传入
    assert conn.execute.await_args_list[0].args[1] == 3
    assert "$1" in first_sql and "$2" in first_sql
    for field in BIG_FIELDS:
        assert f"{field} = NULL" not in first_sql  # 不再 UPDATE 大字段
    assert archived == 42


def test_archive_defaults_to_config(reset_pool, monkeypatch):
    """keep_entries=None 时读取 Config.get_archive_keep_entries()。"""
    import config as config_mod
    monkeypatch.setattr(
        config_mod.Config, "get_archive_keep_entries", classmethod(lambda cls: 4)
    )
    conn = AsyncMock()
    # 首批 DELETE 0 终止循环；末项供 finally 的 pg_advisory_unlock
    conn.execute = AsyncMock(side_effect=["DELETE 0", "SELECT 1"])
    conn.fetchval = AsyncMock(return_value=True)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    PostgresClient.pool = pool

    run(PostgresClient.archive_request_logs())

    # 归档 CTE 的第一个参数应为 config 返回的 4
    assert conn.execute.await_args_list[0].args[1] == 4


def test_cleanup_archive_disabled_when_no_pool(reset_pool):
    PostgresClient.pool = None
    assert run(PostgresClient.cleanup_archive_logs(10, 5)) == 0
