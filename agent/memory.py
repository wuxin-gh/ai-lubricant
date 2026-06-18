"""Phase-2 memory system: L1-L4 PostgreSQL persistence for GenericAgent.

L1: agent_insight_index  — quick key/value insights
L2: agent_global_facts   — JSONB global facts
L3: agent_skills         — skill tree
L4: agent_session_archives — session archives
"""
from __future__ import annotations

import json
from typing import Any

from db import PostgresClient


def _dumps(value: Any) -> str:
    """Serialize a JSON-compatible value exactly once for JSONB columns."""
    return json.dumps(value, ensure_ascii=False)


class MemorySystem:
    """Agent memory backed by PostgreSQL tables (phase-2 focused API).

    All methods are async and use ``PostgresClient.pool.acquire()`` directly,
    matching existing repo style. When the pool is not initialised, writes are
    no-ops and reads return empty lists.
    """

    # ==================== L1 Insights ====================

    async def get_l1_insights(
        self,
        category: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        if not PostgresClient.pool:
            return []
        if category:
            sql = (
                "SELECT id, key, value, category, priority, expires_at, created_at, updated_at "
                "FROM agent_insight_index "
                "WHERE category=$1 "
                "ORDER BY priority DESC, category ASC, updated_at DESC "
                "LIMIT $2"
            )
            params: list[Any] = [category, limit]
        else:
            sql = (
                "SELECT id, key, value, category, priority, expires_at, created_at, updated_at "
                "FROM agent_insight_index "
                "ORDER BY priority DESC, category ASC, updated_at DESC "
                "LIMIT $1"
            )
            params = [limit]
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [dict(row) for row in rows]

    async def upsert_l1_insight(
        self,
        key: str,
        value: str,
        category: str = "general",
        priority: int = 0,
        expires_at: Any = None,
    ) -> None:
        if not PostgresClient.pool:
            return
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO agent_insight_index(key, value, category, priority, expires_at, updated_at)
                VALUES($1, $2, $3, $4, $5, now())
                ON CONFLICT(key) DO UPDATE SET
                    value=EXCLUDED.value,
                    category=EXCLUDED.category,
                    priority=EXCLUDED.priority,
                    expires_at=EXCLUDED.expires_at,
                    updated_at=now()
                """,
                key, value, category, priority, expires_at,
            )

    # ==================== L2 Facts ====================

    async def get_l2_facts(
        self,
        source: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        if not PostgresClient.pool:
            return []
        if source:
            sql = (
                "SELECT id, fact_key, fact_value, source, confidence, verified, created_at, updated_at "
                "FROM agent_global_facts "
                "WHERE source=$1 "
                "ORDER BY updated_at DESC, created_at DESC "
                "LIMIT $2"
            )
            params: list[Any] = [source, limit]
        else:
            sql = (
                "SELECT id, fact_key, fact_value, source, confidence, verified, created_at, updated_at "
                "FROM agent_global_facts "
                "ORDER BY updated_at DESC, created_at DESC "
                "LIMIT $1"
            )
            params = [limit]
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [dict(row) for row in rows]

    async def upsert_l2_fact(
        self,
        fact_key: str,
        fact_value: dict | list | str | int | float | bool | None,
        source: str = "agent",
        confidence: float = 1.0,
        verified: bool = False,
    ) -> None:
        if not PostgresClient.pool:
            return
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO agent_global_facts(fact_key, fact_value, source, confidence, verified, updated_at)
                VALUES($1, $2::jsonb, $3, $4, $5, now())
                ON CONFLICT(fact_key) DO UPDATE SET
                    fact_value=EXCLUDED.fact_value,
                    source=EXCLUDED.source,
                    confidence=EXCLUDED.confidence,
                    verified=EXCLUDED.verified,
                    updated_at=now()
                """,
                fact_key, _dumps(fact_value), source, confidence, verified,
            )

    # ==================== L3 Skills ====================

    async def list_skills(
        self,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        if not PostgresClient.pool:
            return []
        if category:
            sql = (
                "SELECT id, name, description, category, content, trigger_patterns, version, "
                "parent_skill_id, usage_count, success_count, avg_duration_ms, created_at, updated_at, metadata "
                "FROM agent_skills "
                "WHERE category=$1 "
                "ORDER BY updated_at DESC, created_at DESC "
                "LIMIT $2"
            )
            params: list[Any] = [category, limit]
        else:
            sql = (
                "SELECT id, name, description, category, content, trigger_patterns, version, "
                "parent_skill_id, usage_count, success_count, avg_duration_ms, created_at, updated_at, metadata "
                "FROM agent_skills "
                "ORDER BY updated_at DESC, created_at DESC "
                "LIMIT $1"
            )
            params = [limit]
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [dict(row) for row in rows]

    async def learn_skill(
        self,
        name: str,
        content: str,
        trigger_patterns: list[str] | None = None,
        description: str = "",
        category: str = "general",
        metadata: dict | None = None,
    ) -> None:
        if not PostgresClient.pool:
            return
        patterns = trigger_patterns or []
        meta = metadata or {}
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO agent_skills(name, description, category, content, trigger_patterns, metadata)
                VALUES($1, $2, $3, $4, $5, $6::jsonb)
                """,
                name, description, category, content, patterns, _dumps(meta),
            )

    # ==================== L4 Session Archives ====================

    async def archive_session(
        self,
        session_id: str,
        task_description: str = "",
        summary: str = "",
        key_insights: list[str] | None = None,
        skills_used: list[int] | None = None,
        total_turns: int = 0,
        total_duration_ms: int = 0,
        success: bool | None = None,
        request_log_id: int | None = None,
        metadata: dict | None = None,
    ) -> None:
        if not PostgresClient.pool:
            return
        insights = key_insights or []
        skills = skills_used or []
        meta = metadata or {}
        async with PostgresClient.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO agent_session_archives(
                    session_id, request_log_id, task_description, summary,
                    key_insights, skills_used, total_turns, total_duration_ms,
                    success, metadata
                )
                VALUES($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
                """,
                session_id, request_log_id, task_description, summary,
                insights, skills, total_turns, total_duration_ms,
                success, _dumps(meta),
            )

    async def get_l4_archive(self, limit: int = 10) -> list[dict]:
        if not PostgresClient.pool:
            return []
        sql = (
            "SELECT id, session_id, request_log_id, task_description, summary, "
            "key_insights, skills_used, total_turns, total_duration_ms, success, "
            "archived_at, metadata "
            "FROM agent_session_archives "
            "ORDER BY archived_at DESC "
            "LIMIT $1"
        )
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(sql, limit)
        return [dict(row) for row in rows]
