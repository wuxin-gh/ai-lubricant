import asyncio
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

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


@pytest.fixture
def scheduler(reset_pool):
    """Create AgentScheduler with mocked APScheduler (no real scheduling)."""
    with patch("agent.scheduler.AsyncIOScheduler"):
        sched = AgentScheduler()
    return sched


# ---------------------------------------------------------------------------
# add_job tests
# ---------------------------------------------------------------------------


def test_add_job_inserts_and_registers(fake_db, scheduler):
    fake_db.fetchrow.return_value = {"id": 42}

    result = run(
        scheduler.add_job(
            name="daily triage",
            cron_expression="0 9 * * *",
            task_prompt="Summarize overnight incidents",
            skill_id=7,
            enabled=True,
        )
    )

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "INSERT INTO agent_scheduled_tasks(name, cron_expression, task_prompt, skill_id, enabled) "
        "VALUES($1, $2, $3, $4, $5) RETURNING id"
    )
    assert params == ["daily triage", "0 9 * * *", "Summarize overnight incidents", 7, True]
    assert result == 42
    # APScheduler.add_job was called (enabled=True)
    scheduler._scheduler.add_job.assert_called_once()


def test_add_job_disabled_skips_apscheduler(fake_db, scheduler):
    fake_db.fetchrow.return_value = {"id": 10}

    result = run(
        scheduler.add_job(
            name="draft",
            cron_expression="0 * * * *",
            task_prompt="test",
            enabled=False,
        )
    )

    assert result == 10
    # APScheduler.add_job NOT called (disabled)
    scheduler._scheduler.add_job.assert_not_called()


def test_add_job_returns_zero_without_pool(reset_pool, scheduler):
    result = run(scheduler.add_job("n", "* * * * *", "task"))
    assert result == 0


# ---------------------------------------------------------------------------
# cancel_job tests
# ---------------------------------------------------------------------------


def test_cancel_job_disables_and_removes_from_apscheduler(fake_db, scheduler):
    fake_db.fetchrow.return_value = {"id": 9}

    result = run(scheduler.cancel_job(9))

    sql, *params = fake_db.fetchrow.await_args.args
    assert squash_sql(sql) == (
        "UPDATE agent_scheduled_tasks SET enabled=false "
        "WHERE id=$1 AND enabled=true RETURNING id"
    )
    assert params == [9]
    assert result is True
    scheduler._scheduler.remove_job.assert_called_once_with("9")


def test_cancel_job_returns_false_when_not_found(fake_db, scheduler):
    fake_db.fetchrow.return_value = None

    assert run(scheduler.cancel_job(9)) is False


def test_cancel_job_noop_when_pool_is_none(reset_pool, scheduler):
    assert run(scheduler.cancel_job(1)) is False


# ---------------------------------------------------------------------------
# get_jobs tests
# ---------------------------------------------------------------------------


def test_get_jobs_fetches_from_db(fake_db, scheduler):
    rows = [
        {"id": 1, "name": "a", "enabled": True, "next_run_at": None, "last_run_at": None, "created_at": datetime.now(timezone.utc)},
    ]
    fake_db.fetch.return_value = rows

    result = run(scheduler.get_jobs())

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "FROM agent_scheduled_tasks" in flat_sql
    assert "WHERE" not in flat_sql
    assert params == []
    assert len(result) == 1
    # datetime fields should be serialized to strings
    assert isinstance(result[0]["created_at"], str)


def test_get_jobs_with_enabled_filter(fake_db, scheduler):
    fake_db.fetch.return_value = [{"id": 3, "enabled": True, "created_at": None, "last_run_at": None, "next_run_at": None}]

    result = run(scheduler.get_jobs(enabled=True))

    sql, *params = fake_db.fetch.await_args.args
    flat_sql = squash_sql(sql)
    assert "WHERE enabled=$1" in flat_sql
    assert params == [True]


def test_get_jobs_returns_empty_without_pool(reset_pool, scheduler):
    assert run(scheduler.get_jobs()) == []


# ---------------------------------------------------------------------------
# run_now tests
# ---------------------------------------------------------------------------


def test_run_now_returns_false_when_not_found(fake_db, scheduler):
    fake_db.fetchrow.return_value = None

    result = run(scheduler.run_now(99))
    assert result is False


def test_run_now_noop_when_pool_is_none(reset_pool, scheduler):
    assert run(scheduler.run_now(1)) is False


# ---------------------------------------------------------------------------
# mark_result / set_next_run tests
# ---------------------------------------------------------------------------


def test_mark_result_updates_db(fake_db, scheduler):
    next_run_at = datetime(2026, 6, 21, 9, 0, tzinfo=timezone.utc)
    run(scheduler.mark_result(11, "ok", next_run_at=next_run_at))

    sql, *params = fake_db.execute.await_args.args
    assert "UPDATE agent_scheduled_tasks" in sql
    assert params == [11, "ok", next_run_at]


def test_set_next_run_updates_only_next_run(fake_db, scheduler):
    next_time = datetime(2026, 6, 21, 9, 0, tzinfo=timezone.utc)
    run(scheduler.set_next_run(7, next_time))

    sql, *params = fake_db.execute.await_args.args
    assert squash_sql(sql) == "UPDATE agent_scheduled_tasks SET next_run_at=$2 WHERE id=$1"
    assert params == [7, next_time]


def test_mark_result_noop_when_pool_is_none(reset_pool, scheduler):
    run(scheduler.mark_result(1, "ok"))


def test_set_next_run_noop_when_pool_is_none(reset_pool, scheduler):
    run(scheduler.set_next_run(1, datetime.now(timezone.utc)))


# ---------------------------------------------------------------------------
# _reload_jobs_from_db tests
# ---------------------------------------------------------------------------


def test_reload_jobs_from_db_loads_enabled_jobs(fake_db, scheduler):
    fake_db.fetch.return_value = [
        {"id": 1, "cron_expression": "0 9 * * *"},
        {"id": 2, "cron_expression": "0 * * * *"},
    ]

    run(scheduler._reload_jobs_from_db())

    assert scheduler._scheduler.add_job.call_count == 2


def test_reload_jobs_skips_on_missing_pool(reset_pool, scheduler):
    # should not raise
    run(scheduler._reload_jobs_from_db())
