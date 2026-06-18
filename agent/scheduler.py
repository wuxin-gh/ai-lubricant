"""PostgreSQL-backed scheduler persistence for GenericAgent."""
from __future__ import annotations

from typing import Any

from db import PostgresClient


class AgentScheduler:
    """Focused phase-3 scheduler API backed by ``agent_scheduled_tasks``.

    This layer persists cron metadata and due-run state only. It does not parse
    cron expressions or run background loops; callers are responsible for
    setting ``next_run_at`` through ``mark_result`` or direct migrations.
    """

    _FIELDS = (
        "id, name, cron_expression, task_prompt, skill_id, enabled, "
        "last_run_at, next_run_at, last_result, created_at"
    )

    def __init__(self, db: Any = PostgresClient):
        self.db = db

    @property
    def _pool(self) -> Any:
        return getattr(self.db, "pool", None)

    async def add_cron(
        self,
        name: str,
        cron_expression: str,
        task_prompt: str,
        skill_id: int | None = None,
        enabled: bool = True,
    ) -> int:
        """Persist a cron job definition and return its id, or 0 without DB."""
        if not self._pool:
            return 0
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO agent_scheduled_tasks(name, cron_expression, task_prompt, skill_id, enabled)
                VALUES($1, $2, $3, $4, $5)
                RETURNING id
                """,
                name, cron_expression, task_prompt, skill_id, enabled,
            )
        return int(row["id"]) if row else 0

    async def list_jobs(self, enabled: bool | None = None) -> list[dict]:
        """List scheduled jobs, optionally filtered by enabled state."""
        if not self._pool:
            return []
        if enabled is None:
            sql = (
                f"SELECT {self._FIELDS} "
                "FROM agent_scheduled_tasks "
                "ORDER BY next_run_at NULLS LAST, created_at DESC"
            )
            params: list[Any] = []
        else:
            sql = (
                f"SELECT {self._FIELDS} "
                "FROM agent_scheduled_tasks "
                "WHERE enabled=$1 "
                "ORDER BY next_run_at NULLS LAST, created_at DESC"
            )
            params = [enabled]
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [dict(row) for row in rows]

    async def cancel(self, job_id: int) -> bool:
        """Disable a scheduled job and report whether an enabled row changed."""
        if not self._pool:
            return False
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE agent_scheduled_tasks
                SET enabled=false
                WHERE id=$1 AND enabled=true
                RETURNING id
                """,
                job_id,
            )
        return row is not None

    async def due_jobs(self, now: Any = None, limit: int = 20) -> list[dict]:
        """Return enabled jobs with ``next_run_at`` due at or before ``now``."""
        if not self._pool:
            return []
        if now is None:
            sql = (
                f"SELECT {self._FIELDS} "
                "FROM agent_scheduled_tasks "
                "WHERE enabled=true AND next_run_at IS NOT NULL AND next_run_at <= now() "
                "ORDER BY next_run_at ASC, created_at ASC "
                "LIMIT $1"
            )
            params: list[Any] = [limit]
        else:
            sql = (
                f"SELECT {self._FIELDS} "
                "FROM agent_scheduled_tasks "
                "WHERE enabled=true AND next_run_at IS NOT NULL AND next_run_at <= $1 "
                "ORDER BY next_run_at ASC, created_at ASC "
                "LIMIT $2"
            )
            params = [now, limit]
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [dict(row) for row in rows]

    async def mark_result(
        self,
        job_id: int,
        result: str,
        next_run_at: Any = None,
    ) -> None:
        """Record a completed run result and caller-provided next run time."""
        if not self._pool:
            return None
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE agent_scheduled_tasks
                SET last_run_at=now(), last_result=$2, next_run_at=$3
                WHERE id=$1
                """,
                job_id, result, next_run_at,
            )
        return None
