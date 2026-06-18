import asyncio
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from db import PostgresClient
from agent.scheduler import AgentScheduler


def run(coro):
    return asyncio.run(coro)


def squash_sql(sql: str) -> str:
    return " ".join(sql.split())


class FakeConn:
    def __init__(self):
        self.execute = AsyncMock()
        self.fetch = AsyncMock()
        self.fetchrow = AsyncMock()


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


def test_add_cron_inserts_job_and_returns_id(fake_db):
    fake_db.fetchrow.return_value = {"id": 42}
    scheduler = AgentScheduler()

    result = run(
        scheduler.add_cron(
            name="daily triage",
            cron_expression="0 9 * * *",
            task_prompt="Summarize overnight incidents",
            skill_id=7,
            enabled=False,
        )
    )

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "INSERT INTO agent_scheduled_tasks(name, cron_expression, task_prompt, skill_id, enabled) "
        "VALUES($1, $2, $3, $4, $5) RETURNING id"
    )
    assert params == ["daily triage", "0 9 * * *", "Summarize overnight incidents", 7, False]
    assert result == 42


def test_add_cron_defaults_skill_none_and_enabled_true(fake_db):
    fake_db.fetchrow.return_value = {"id": 5}
    scheduler = AgentScheduler()

    result = run(scheduler.add_cron("hourly", "0 * * * *", "Do work"))

    sql, *params = fake_db.fetchrow.await_args.args
    assert "INSERT INTO agent_scheduled_tasks" in sql
    assert params == ["hourly", "0 * * * *", "Do work", None, True]
    assert result == 5


def test_list_jobs_without_filter_orders_by_next_run_then_created(fake_db):
    rows = [
        {"id": 1, "name": "a", "enabled": True, "next_run_at": "soon"},
        {"id": 2, "name": "b", "enabled": False, "next_run_at": None},
    ]
    fake_db.fetch.return_value = rows
    scheduler = AgentScheduler()

    result = run(scheduler.list_jobs())

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "SELECT id, name, cron_expression, task_prompt, skill_id, enabled, last_run_at, next_run_at, last_result, created_at" in flat_sql
    assert "FROM agent_scheduled_tasks" in flat_sql
    assert "WHERE" not in flat_sql
    assert "ORDER BY next_run_at NULLS LAST, created_at DESC" in flat_sql
    assert params == []
    assert result == rows


def test_list_jobs_with_enabled_filter_uses_param(fake_db):
    fake_db.fetch.return_value = [{"id": 3, "enabled": True}]
    scheduler = AgentScheduler()

    result = run(scheduler.list_jobs(enabled=True))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "FROM agent_scheduled_tasks" in flat_sql
    assert "WHERE enabled=$1" in flat_sql
    assert "ORDER BY next_run_at NULLS LAST, created_at DESC" in flat_sql
    assert params == [True]
    assert result == [{"id": 3, "enabled": True}]


def test_cancel_disables_job_and_reports_if_updated(fake_db):
    fake_db.fetchrow.return_value = {"id": 9}
    scheduler = AgentScheduler()

    result = run(scheduler.cancel(9))

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "UPDATE agent_scheduled_tasks SET enabled=false "
        "WHERE id=$1 AND enabled=true RETURNING id"
    )
    assert params == [9]
    assert result is True


def test_cancel_returns_false_when_no_row_updated(fake_db):
    fake_db.fetchrow.return_value = None
    scheduler = AgentScheduler()

    assert run(scheduler.cancel(9)) is False


def test_due_jobs_fetches_enabled_jobs_due_at_or_before_now(fake_db):
    now = datetime(2026, 6, 18, 12, 0, tzinfo=timezone.utc)
    rows = [{"id": 10, "name": "due", "next_run_at": now}]
    fake_db.fetch.return_value = rows
    scheduler = AgentScheduler()

    result = run(scheduler.due_jobs(now=now, limit=3))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "FROM agent_scheduled_tasks" in flat_sql
    assert "WHERE enabled=true AND next_run_at IS NOT NULL AND next_run_at <= $1" in flat_sql
    assert "ORDER BY next_run_at ASC, created_at ASC" in flat_sql
    assert "LIMIT $2" in flat_sql
    assert params == [now, 3]
    assert result == rows


def test_due_jobs_defaults_to_database_now(fake_db):
    fake_db.fetch.return_value = []
    scheduler = AgentScheduler()

    result = run(scheduler.due_jobs(limit=2))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "WHERE enabled=true AND next_run_at IS NOT NULL AND next_run_at <= now()" in flat_sql
    assert "LIMIT $1" in flat_sql
    assert params == [2]
    assert result == []


def test_mark_result_updates_last_run_result_and_next_run(fake_db):
    next_run_at = datetime(2026, 6, 19, 9, 0, tzinfo=timezone.utc)
    scheduler = AgentScheduler()

    run(scheduler.mark_result(11, "ok", next_run_at=next_run_at))

    sql, *params = fake_db.execute.await_args.args
    assert squash_sql(sql) == (
        "UPDATE agent_scheduled_tasks SET last_run_at=now(), last_result=$2, next_run_at=$3 "
        "WHERE id=$1"
    )
    assert params == [11, "ok", next_run_at]


def test_mark_result_can_clear_next_run(fake_db):
    scheduler = AgentScheduler()

    run(scheduler.mark_result(11, "done"))

    sql, *params = fake_db.execute.await_args.args
    assert "UPDATE agent_scheduled_tasks" in sql
    assert params == [11, "done", None]


def test_safe_behavior_when_pool_is_none(reset_pool):
    scheduler = AgentScheduler()

    assert run(scheduler.add_cron("n", "* * * * *", "task")) == 0
    assert run(scheduler.list_jobs()) == []
    assert run(scheduler.cancel(1)) is False
    assert run(scheduler.due_jobs()) == []
    assert run(scheduler.mark_result(1, "ok")) is None
