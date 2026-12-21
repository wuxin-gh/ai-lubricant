"""同步版本源 DDL 的真实 PG 验证（重启时自动执行的那段）。

为什么需要它：ensure_sync_version_sources() 在 PostgresClient.create_tables() 里、
持 advisory lock、被所有服务进程启动时调用。它抛异常 = 全站起不来。这段 DDL 是
ALTER TABLE + DO 块 CREATE TRIGGER，mock 单测覆盖不到真实 SQL 语义，必须在真 PG 上跑。

运行方式（需要可达的 PG）：
    RUN_PG_INTEGRATION=1 POSTGRES_HOST=... POSTGRES_DATABASE=... .venv-test/bin/python -m pytest tests/test_sync_version_sources_pg.py -v

没有 PG 时整文件 skip（不阻塞常规测试）。
"""
import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PG_INTEGRATION") != "1",
    reason="需要真实 PG：设置 RUN_PG_INTEGRATION=1 并提供 POSTGRES_* 环境变量",
)


@pytest.fixture
async def conn():
    import asyncpg

    from db import get_db_config

    c = await asyncpg.connect(**get_db_config())
    try:
        yield c
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_ensure_sync_version_sources_is_idempotent(conn):
    """连跑两次不报错，且两张表都有 updated_at 与触发器。"""
    from db import PostgresClient

    await PostgresClient.ensure_sync_version_sources(conn)
    await PostgresClient.ensure_sync_version_sources(conn)

    for table in PostgresClient._SYNC_VERSION_TABLES:
        has_col = await conn.fetchval(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name=$1 AND column_name='updated_at'",
            table,
        )
        assert has_col == 1, table + " 缺 updated_at 列"

        has_trg = await conn.fetchval(
            "SELECT 1 FROM pg_trigger WHERE tgname='trg_sync_touch_updated_at' "
            "AND tgrelid=$1::regclass",
            table,
        )
        assert has_trg == 1, table + " 缺触发器"


@pytest.mark.asyncio
async def test_trigger_actually_bumps_updated_at(conn):
    """UPDATE 一行后 updated_at 必须前移——这是探针能工作的前提。"""
    from db import PostgresClient

    await PostgresClient.ensure_sync_version_sources(conn)

    # 显式事务 + 主动 rollback：绝不污染真实数据。
    tx = conn.transaction()
    await tx.start()
    try:
        await conn.execute(
            "INSERT INTO api_keys(key, name) VALUES($1, $2) ON CONFLICT (key) DO NOTHING",
            "__sync_probe_test_key__", "sync test",
        )
        before = await conn.fetchval(
            "SELECT updated_at FROM api_keys WHERE key=$1", "__sync_probe_test_key__"
        )
        await conn.execute(
            "UPDATE api_keys SET name=$2 WHERE key=$1",
            "__sync_probe_test_key__", "sync test 2",
        )
        after = await conn.fetchval(
            "SELECT updated_at FROM api_keys WHERE key=$1", "__sync_probe_test_key__"
        )
        assert after > before, "触发器没生效：updated_at 未前移"
    finally:
        await tx.rollback()
