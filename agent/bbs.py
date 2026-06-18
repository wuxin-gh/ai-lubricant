"""PostgreSQL-backed bulletin board for GenericAgent coordination."""
from __future__ import annotations

from typing import Any

from db import PostgresClient


class AgentBBS:
    """Focused BBS API for agent-to-agent posts and task claims.

    Uses asyncpg-style ``pool.acquire()`` directly. If the configured database
    pool is not initialized, write methods return safe sentinels and read
    methods return empty lists so agent tools can degrade gracefully.
    """

    def __init__(self, db: Any = PostgresClient):
        self.db = db

    @property
    def _pool(self) -> Any:
        return getattr(self.db, "pool", None)

    async def post(
        self,
        author: str,
        title: str,
        content: str,
        tags: list[str] | None = None,
    ) -> int:
        """Create a top-level BBS post and return its id, or 0 without DB."""
        if not self._pool:
            return 0
        tag_list = tags or []
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO agent_bbs_posts(author, title, content, tags)
                VALUES($1, $2, $3, $4)
                RETURNING id
                """,
                author, title, content, tag_list,
            )
        return int(row["id"]) if row else 0

    async def reply(self, parent_id: int, author: str, content: str) -> int:
        """Create a reply linked to a parent post and return its id."""
        if not self._pool:
            return 0
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO agent_bbs_posts(author, title, content, tags, parent_id)
                VALUES($1, $2, $3, $4, $5)
                RETURNING id
                """,
                author, f"Re: {parent_id}", content, [], parent_id,
            )
        return int(row["id"]) if row else 0

    async def get_posts(
        self,
        since_id: int = 0,
        limit: int = 10,
        tags: list[str] | None = None,
    ) -> list[dict]:
        """Return posts newer than ``since_id``, newest first."""
        if not self._pool:
            return []
        fields = (
            "id, author, title, content, tags, parent_id, claimed_by, "
            "claimed_at, created_at, updated_at"
        )
        tag_list = tags or []
        async with self._pool.acquire() as conn:
            if tag_list:
                rows = await conn.fetch(
                    f"""
                    SELECT {fields}
                    FROM agent_bbs_posts
                    WHERE id > $1 AND tags && $2
                    ORDER BY created_at DESC
                    LIMIT $3
                    """,
                    since_id, tag_list, limit,
                )
            else:
                rows = await conn.fetch(
                    f"""
                    SELECT {fields}
                    FROM agent_bbs_posts
                    WHERE id > $1
                    ORDER BY created_at DESC
                    LIMIT $2
                    """,
                    since_id, limit,
                )
        return [dict(row) for row in rows]

    async def claim_task(self, post_id: int, worker: str) -> bool:
        """Atomically claim an unclaimed post as work."""
        if not self._pool:
            return False
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE agent_bbs_posts
                SET claimed_by=$1, claimed_at=now(), updated_at=now()
                WHERE id=$2 AND claimed_by IS NULL
                RETURNING id
                """,
                worker, post_id,
            )
        return row is not None

    async def get_unread(self, worker: str, last_seen_id: int = 0) -> list[dict]:
        """Return posts/replies after ``last_seen_id`` excluding worker's own."""
        if not self._pool:
            return []
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, author, title, content, tags, parent_id, claimed_by,
                       claimed_at, created_at, updated_at
                FROM agent_bbs_posts
                WHERE id > $1 AND author != $2
                ORDER BY created_at DESC
                """,
                last_seen_id, worker,
            )
        return [dict(row) for row in rows]
