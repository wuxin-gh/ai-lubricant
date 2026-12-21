"""智能体 × 浏览器直绑（agent_cdp_client_bindings）：读写与迁移。

锁住三条语义：
1. 「谁能驱动这个浏览器」只认直绑表（不再 join principal 的 grants）；
2. 浏览器详情弹框的保存是差量写入（新增行 / 删除行），不碰其它 agent；
3. 启动迁移把 agent principal 的 cdp_client_id grants 搬进直绑表并摘除旧行，
   且 flag 守卫下只跑一次。

不依赖真 PG：用 AsyncMock 池记录 SQL 调用。真实表的 DDL 在 server/db.py 的
create_builtin_tool_tables 里，另有 SQL 级验收走部署环境。
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mcp_plugin_store as store
from db import PostgresClient


class _FakeTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _fake_conn(**kwargs):
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=kwargs.get("execute", "INSERT 0 1"))
    conn.fetch = AsyncMock(return_value=kwargs.get("fetch", []))
    conn.fetchval = AsyncMock(return_value=kwargs.get("fetchval", None))
    conn.executemany = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=_FakeTxn())
    return conn


def _fake_pool(conn):
    pool = MagicMock()
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=acquire)
    return pool


@pytest.fixture
def pg(monkeypatch):
    original = PostgresClient.pool
    holder: dict = {}

    def install(**kwargs):
        conn = _fake_conn(**kwargs)
        PostgresClient.pool = _fake_pool(conn)
        holder["conn"] = conn
        return conn

    yield install
    PostgresClient.pool = original


@pytest.mark.asyncio
async def test_authorized_agents_read_from_direct_bind_table(pg, monkeypatch):
    import builtin_tool_store

    conn = pg(fetch=[{"agent_id": 3}, {"agent_id": 9}])

    async def resource(res):
        return {"id": 11, "resource_type": "cdp_client", "enabled": True}

    monkeypatch.setattr(builtin_tool_store, "find_cdp_client", resource)

    agents = await store.list_agent_ids_authorized_for_cdp_client("cc_abc")
    assert agents == {3, 9}
    sql, *args = conn.fetch.await_args.args
    assert "agent_cdp_client_bindings" in sql
    assert "mcp_grants" not in sql
    assert 11 in args  # 归一后的资源行 id 才是绑定键


@pytest.mark.asyncio
async def test_set_binds_diffs_add_and_remove(pg, monkeypatch):
    conn = pg(fetch=[{"agent_id": 2}, {"agent_id": 5}])

    async def service(name):
        assert name == "cdp-bridge"
        return {"id": 44}

    monkeypatch.setattr(store, "get_service_by_name", service)
    # 新绑定 agent 的 principal 行（补 service grant 用）
    conn.fetch.side_effect = [
        [{"agent_id": 2}, {"agent_id": 5}],  # 现绑定
        [{"id": 900}],                        # to_add 的 principal
    ]

    await store.set_cdp_client_agent_binds(11, [2, 7], agent_enabled_ids={2, 5, 7})

    executes = [c.args[0] for c in conn.execute.await_args_list]
    joined = "\n".join(executes)
    assert "DELETE FROM agent_cdp_client_bindings" in joined  # 5 被解绑
    # 新增走批量 executemany（不是逐条 execute）
    insert_sql = conn.executemany.await_args.args[0]
    added = [row[0] for row in conn.executemany.await_args.args[1]]
    assert "INSERT INTO agent_cdp_client_bindings" in insert_sql
    assert added == [7], "只新增 7：2 已绑、5 是解绑对象"
    assert "INSERT INTO mcp_grants" in joined  # 新绑定补 cdp-bridge service 行
    delete_args = next(c.args for c in conn.execute.await_args_list
                       if "DELETE FROM agent_cdp_client_bindings" in c.args[0])
    assert delete_args[2] == [5]


@pytest.mark.asyncio
async def test_set_binds_filters_invisible_agents(pg, monkeypatch):
    conn = pg(fetch=[])

    async def service(name):
        return {"id": 44}

    monkeypatch.setattr(store, "get_service_by_name", service)
    await store.set_cdp_client_agent_binds(11, [2, 999], agent_enabled_ids={2})
    insert_sql = conn.executemany.await_args.args[0]
    rows = conn.executemany.await_args.args[1]
    assert "INSERT INTO agent_cdp_client_bindings" in insert_sql
    assert [r[0] for r in rows] == [2], "不可见的 999 必须被候选集过滤掉"


@pytest.mark.asyncio
async def test_migration_copies_then_removes_legacy_grants_once(pg):
    # execute 三次返回计数：显式 2 行、隐式 0 行、delete 无计数。
    conn = pg(execute="INSERT 0 2", fetchval=None)  # flag 不存在

    result = await store.migrate_agent_cdp_binds_from_grants()
    joined = "\n".join(c.args[0] for c in conn.execute.await_args_list)
    # 显式 param 行 → 直绑（JOIN agents on mcp_user_id）
    assert "JOIN agents a ON a.mcp_user_id = g.principal_id" in joined
    assert "g.grant_key = 'cdp_client_id'" in joined
    # 隐式 owner 全量物化（service 行 + 无 param + 直绑为空）
    assert "NOT EXISTS (SELECT 1 FROM mcp_grants g" in joined
    assert "NOT EXISTS (SELECT 1 FROM agent_cdp_client_bindings b" in joined
    # 旧行同事务删除，且只删 agent principal 的（join agents）
    del_sql = next(c.args[0] for c in conn.execute.await_args_list if "DELETE FROM mcp_grants" in c.args[0])
    assert "USING agents a" in del_sql
    assert "'cdp_client_id'" in del_sql
    # flag 落库 → 下次直接跳过
    assert "agent_cdp_binds_v1" in joined


@pytest.mark.asyncio
async def test_migration_is_noop_once_flagged(pg):
    conn = pg(fetchval="agent_cdp_binds_v1")
    result = await store.migrate_agent_cdp_binds_from_grants()
    assert result["migrated"] == 0
    conn.execute.assert_not_awaited()

# ── 已删列回归：agents 表 team_id/is_team_shared/auto_compact 等已随
#    「统一智能体」迁移 DROP，任何 SELECT 再引用都会 UndefinedColumnError。

DROPPED_AGENT_COLUMNS = ("is_team_shared", "team_id", "auto_compact", "compact_threshold")


@pytest.mark.asyncio
async def test_candidate_list_query_uses_live_schema(pg, monkeypatch):
    import builtin_tool_store
    import user_platform.agent_access as agent_access

    conn = pg()
    conn.fetch.side_effect = [
        [{"agent_id": 2}],  # list_agent_ids_authorized_for_cdp_client
        [                   # 候选行（access 口径）
            {"id": 2, "name": "a", "display_name": "A", "mcp_user_id": 9,
             "user_id": "u1", "access": "only_me", "access_members": [], "access_squad_id": None},
            {"id": 5, "name": "b", "display_name": "B", "mcp_user_id": None,
             "user_id": "u2", "access": "entire_workspace", "access_members": [], "access_squad_id": None},
        ],
    ]

    async def resource(cid):
        return {"id": 11, "resource_type": "cdp_client", "enabled": True}

    async def can_use(row, caller_uid):
        return str(row.get("user_id")) == str(caller_uid) or row.get("access") == "entire_workspace"

    async def caller_uid(caller):
        return str(caller)

    monkeypatch.setattr(builtin_tool_store, "find_cdp_client", resource)
    monkeypatch.setattr(agent_access, "agent_can_use", can_use)
    monkeypatch.setattr(agent_access, "resolve_caller_uid", caller_uid)

    agents = await store.list_agents_authorized_for_cdp_client("cc_x", caller="u1")
    sql = conn.fetch.await_args_list[1].args[0]
    for col in DROPPED_AGENT_COLUMNS:
        assert col not in sql, f"候选查询又引用了已删列 {col}"
    assert "access" in sql
    assert [a["id"] for a in agents] == [2, 5]
    assert agents[0]["authorized"] is True    # 直绑表里命中
    assert agents[1]["authorized"] is False


@pytest.mark.asyncio
async def test_list_agents_by_ids_never_selects_dropped_columns(pg):
    conn = pg(fetch=[{"id": 1, "name": "a", "display_name": "A", "description": ""}])
    rows = await store.list_agents_by_ids([1])
    sql = conn.fetch.await_args.args[0]
    for col in DROPPED_AGENT_COLUMNS:
        assert col not in sql, f"list_agents_by_ids 又查了已删列 {col}"
    # 前端契约：两个压缩键仍要回（默认值），只是不再从 DB 取。
    assert rows[0]["auto_compact"] is True
    assert rows[0]["compact_threshold"] == 0.8
