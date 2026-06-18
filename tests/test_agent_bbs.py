import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from db import PostgresClient
from agent.bbs import AgentBBS


def run(coro):
    return asyncio.run(coro)


def squash_sql(sql: str) -> str:
    return " ".join(sql.split())


class FakeConn:
    def __init__(self, fetch_rows=None, fetchrow_rows=None):
        self.fetch = AsyncMock(side_effect=list(fetch_rows or []))
        self.fetchrow = AsyncMock(side_effect=list(fetchrow_rows or []))


@pytest.fixture
def reset_pool():
    original = PostgresClient.pool
    PostgresClient.pool = None
    yield
    PostgresClient.pool = original


@pytest.fixture
def fake_db(reset_pool):
    conn = FakeConn()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    PostgresClient.pool = pool
    return conn


def test_post_inserts_correct_fields_and_returns_id(fake_db):
    fake_db.fetchrow.side_effect = [{"id": 123}]
    bbs = AgentBBS()

    result = run(bbs.post("alice", "hello", "world", tags=["qa", "gen"]))

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "INSERT INTO agent_bbs_posts(author, title, content, tags) "
        "VALUES($1, $2, $3, $4) RETURNING id"
    )
    assert params == ["alice", "hello", "world", ["qa", "gen"]]
    assert result == 123


def test_reply_inserts_correct_fields_and_parent_id(fake_db):
    fake_db.fetchrow.side_effect = [{"id": 456}]
    bbs = AgentBBS()

    result = run(bbs.reply(77, "bob", "nice"))

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "INSERT INTO agent_bbs_posts(author, title, content, tags, parent_id) "
        "VALUES($1, $2, $3, $4, $5) RETURNING id"
    )
    assert params == ["bob", "Re: 77", "nice", [], 77]
    assert result == 456


def test_get_posts_without_tag_filter_uses_correct_sql_order_and_limit(fake_db):
    rows = [
        {"id": 2, "author": "alice", "title": "second", "content": "two", "tags": [], "parent_id": None, "claimed_by": None, "claimed_at": None, "created_at": "later", "updated_at": "later"},
        {"id": 1, "author": "bob", "title": "first", "content": "one", "tags": ["qa"], "parent_id": None, "claimed_by": None, "claimed_at": None, "created_at": "earlier", "updated_at": "earlier"},
    ]
    fake_db.fetch.side_effect = [rows]
    bbs = AgentBBS()

    result = run(bbs.get_posts(since_id=10, limit=5))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "SELECT id, author, title, content, tags, parent_id, claimed_by, claimed_at, created_at, updated_at" in flat_sql
    assert "FROM agent_bbs_posts" in flat_sql
    assert "WHERE id > $1" in flat_sql
    assert "ORDER BY created_at DESC" in flat_sql
    assert "LIMIT $2" in flat_sql
    assert "tags &&" not in flat_sql
    assert params == [10, 5]
    assert result == rows


def test_get_posts_with_tags_filter_uses_overlap_operator(fake_db):
    rows = [
        {"id": 3, "author": "alice", "title": "qa", "content": "match", "tags": ["qa"], "parent_id": None, "claimed_by": None, "claimed_at": None, "created_at": "now", "updated_at": "now"}
    ]
    fake_db.fetch.side_effect = [rows]
    bbs = AgentBBS()

    result = run(bbs.get_posts(since_id=4, limit=3, tags=["qa", "urgent"]))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "FROM agent_bbs_posts" in flat_sql
    assert "WHERE id > $1 AND tags && $2" in flat_sql
    assert "ORDER BY created_at DESC" in flat_sql
    assert "LIMIT $3" in flat_sql
    assert params == [4, ["qa", "urgent"], 3]
    assert result == rows


def test_claim_task_uses_atomic_update_and_returns_true_when_row_updated(fake_db):
    fake_db.fetchrow.side_effect = [{"id": 9}]
    bbs = AgentBBS()

    result = run(bbs.claim_task(9, "worker-1"))

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "UPDATE agent_bbs_posts SET claimed_by=$1, claimed_at=now(), updated_at=now() "
        "WHERE id=$2 AND claimed_by IS NULL RETURNING id"
    )
    assert params == ["worker-1", 9]
    assert result is True


def test_claim_task_returns_false_when_no_row_updated(fake_db):
    fake_db.fetchrow.side_effect = [None]
    bbs = AgentBBS()

    result = run(bbs.claim_task(9, "worker-1"))

    assert result is False


def test_get_unread_filters_by_id_and_excludes_workers_own_posts(fake_db):
    rows = [
        {"id": 12, "author": "alice", "title": "task", "content": "do it", "tags": ["qa"], "parent_id": None, "claimed_by": None, "claimed_at": None, "created_at": "now", "updated_at": "now"}
    ]
    fake_db.fetch.side_effect = [rows]
    bbs = AgentBBS()

    result = run(bbs.get_unread("worker-1", last_seen_id=11))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "FROM agent_bbs_posts" in flat_sql
    assert "WHERE id > $1 AND author != $2" in flat_sql
    assert "ORDER BY created_at DESC" in flat_sql
    assert params == [11, "worker-1"]
    assert result == rows


def test_safe_behavior_when_pool_is_none(reset_pool):
    bbs = AgentBBS()

    assert run(bbs.post("alice", "hello", "world")) == 0
    assert run(bbs.reply(1, "bob", "nice")) == 0
    assert run(bbs.get_posts()) == []
    assert run(bbs.claim_task(1, "worker-1")) is False
    assert run(bbs.get_unread("worker-1")) == []
