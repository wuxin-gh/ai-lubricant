"""ClickHouse payload integration primitives.

This module deliberately contains no request-path calls. The writer owns its
own client and is only used by the optional background payload worker.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from loguru import logger


def _parse_addr(addr: str) -> tuple[str, int | None]:
    """Split ``host[:port]`` into (host, port). Allows IPv6 literals in brackets.

    Returns (host, None) when no port is given; the caller then falls back to
    clickhouse-connect's default HTTP port (8123).
    """
    text = addr.strip()
    if not text:
        return "", None
    # IPv6 literal: [::1]:8123 or [::1]
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return text, None
        host = text[1:end]
        rest = text[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None
    # IPv6 without brackets but multiple colons and no port: return as-is host
    if text.count(":") > 1 and not text.rsplit(":", 1)[-1].isdigit():
        return text, None
    if ":" in text:
        host, _, port = text.rpartition(":")
        if port.isdigit():
            return host, int(port)
    return text, None


@dataclass(frozen=True)
class ClickHousePayloadEvent:
    kind: str
    request_id: str
    attempt_key: str
    attempt_no: int
    version: int
    created_at: str
    metadata: dict[str, Any]
    payload: dict[str, Any]


class ClickHousePayloadClient:
    """Small async facade around clickhouse-connect's synchronous client."""

    def __init__(self, *, addr: str, database: str, username: str = "", password: str = ""):
        self.addr = addr
        self.database = database
        self.username = username
        self.password = password
        self._client = None
        # clickhouse-connect 的同步 Client 带 session，同一个实例不允许并发查询。
        # 本 facade 会被多个 FastAPI 请求同时 await；所有 to_thread 调用必须按 client
        # 实例串行化，否则会抛 "Attempt to execute concurrent queries within the same session"。
        self._operation_lock = asyncio.Lock()

    async def _call(self, func, /, *args, **kwargs):
        """在线程池中串行调用当前 clickhouse-connect 客户端。"""
        async with self._operation_lock:
            return await asyncio.to_thread(func, *args, **kwargs)

    async def connect(self) -> None:
        if not self.addr:
            return
        import clickhouse_connect

        host, port = _parse_addr(self.addr)
        kwargs: dict[str, Any] = {
            "host": host,
            "username": self.username or None,
            "password": self.password or None,
            "database": self.database,
        }
        # 只有显式解析出端口才传；否则交给 clickhouse-connect 用默认端口（8123）。
        if port is not None:
            kwargs["port"] = port
        self._client = await asyncio.to_thread(clickhouse_connect.get_client, **kwargs)

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            close = getattr(client, "close", None)
            if close is not None:
                await asyncio.to_thread(close)

    async def insert_events(self, events: list[ClickHousePayloadEvent]) -> None:
        if not events:
            return
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        rows = []
        for event in events:
            rows.append(
                [
                    event.created_at,
                    event.request_id,
                    event.attempt_key,
                    event.attempt_no,
                    event.kind,
                    event.version,
                    json.dumps(event.metadata, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")),
                ]
            )
        await self._call(
            self._client.insert,
            "request_log_payloads",
            rows,
            column_names=[
                "created_at",
                "request_id",
                "attempt_key",
                "attempt_no",
                "event_kind",
                "version",
                "metadata_json",
                "payload_json",
            ],
        )

    async def ensure_schema(self, *, ttl_days: int = 30) -> None:
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        ttl_days = max(1, int(ttl_days))
        query = f"""
        CREATE TABLE IF NOT EXISTS request_log_payloads
        (
            created_at DateTime64(3),
            request_id String,
            attempt_key String,
            attempt_no UInt32,
            event_kind LowCardinality(String),
            version UInt32,
            metadata_json String,
            payload_json String
        )
        ENGINE = MergeTree
        PARTITION BY toYYYYMM(created_at)
        ORDER BY (request_id, attempt_key, version)
        TTL toDateTime(created_at) + INTERVAL {ttl_days} DAY
        """
        await self._call(self._client.command, query)
        try:
            await self._call(
                self._client.command,
                f"ALTER TABLE request_log_payloads MODIFY TTL toDateTime(created_at) + INTERVAL {ttl_days} DAY",
            )
        except Exception:
            logger.warning("[clickhouse] request_log_payloads TTL update skipped (existing table may keep prior TTL)")

    async def delete_payloads_older_than(self, keep_days: int) -> dict[str, Any]:
        """删除超过 keep_days 天的 payload 行（与 Postgres 日志清理同口径）。

        表按 toYYYYMM(created_at) 月分区，所以分两段走：
        1. 整月早于保留边界（分区里最新行都 < cutoff）→ DROP PARTITION。这是元数据
           操作，立刻 unlink 文件回收磁盘，不重写 part。
        2. 跨边界的那个月里仍有旧行 → ALTER ... DELETE mutation。但只重写含旧行的
           part（边界月那一个），量很小；分区删除已经把整月过期的拿走。

        全量 ALTER DELETE 会把所有含旧行的 part 整个重写，删前还会新旧 part 共存
        导致短暂膨胀；改成分区删除后磁盘是立刻降的，不再让用户干等 mutation。
        """
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        keep_days = max(0, int(keep_days))
        if keep_days <= 0:
            return {"dropped_partitions": [], "mutation_submitted": False}
        cutoff = f"now() - INTERVAL {keep_days} DAY"
        # 1) 整月过期：分区里最新行都早于保留边界
        expired = await self.query(
            f"""
            SELECT partition
            FROM system.parts
            WHERE active AND table = 'request_log_payloads' AND database = currentDatabase()
            GROUP BY partition
            HAVING max(max_time) < {cutoff}
            """
        )
        dropped: list[str] = []
        for row in expired:
            partition = str(row["partition"])
            # toYYYYMM 的分区 ID 是 'YYYYMM' 数字串；非数字的不碰，避免拼出非法语句。
            if not partition.isdigit():
                continue
            await self._call(
                self._client.command,
                f"ALTER TABLE request_log_payloads DROP PARTITION {partition}",
            )
            dropped.append(partition)
        # 2) 边界月兜底：删完整月过期的分区后，跨边界的月里可能还剩旧行；
        #    没有整月过期的场景下，这一步负责删全部超期行。
        remaining = await self.query(
            f"SELECT count() AS c FROM request_log_payloads WHERE created_at < {cutoff}"
        )
        mutation_submitted = False
        if remaining and int(remaining[0].get("c") or 0) > 0:
            await self._call(
                self._client.command,
                "ALTER TABLE request_log_payloads DELETE "
                f"WHERE created_at < {cutoff}",
            )
            mutation_submitted = True
        # 不管这次删没删数据，都查积压的旧 part：之前 mutation/drop 留下的
        # active=0 part 占着磁盘等后台回收，删除长度为 0 不代表没有可回收空间。
        inactive = await self.query(
            """
            SELECT count() AS n, sum(bytes_on_disk) AS bytes
            FROM system.parts
            WHERE active = 0 AND table = 'request_log_payloads' AND database = currentDatabase()
            """
        )
        inactive_n = int(inactive[0].get("n") or 0) if inactive else 0
        inactive_bytes = int(inactive[0].get("bytes") or 0) if inactive else 0
        return {
            "dropped_partitions": dropped,
            "mutation_submitted": mutation_submitted,
            "inactive_parts": inactive_n,
            "inactive_bytes": inactive_bytes,
        }

    async def payload_disk_usage(self) -> dict[str, Any]:
        """返回 request_log_payloads 的行数与磁盘占用（只统计 active parts）。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        rows = await self.query(
            """
            SELECT
                sum(rows) AS rows,
                sum(bytes_on_disk) AS bytes_on_disk,
                min(min_time) AS oldest,
                max(max_time) AS newest
            FROM system.parts
            WHERE active AND table = 'request_log_payloads' AND database = currentDatabase()
            """
        )
        return dict(rows[0]) if rows else {}

    async def fetch_request_payloads(self, attempt_keys: list[str]) -> dict[str, dict[str, Any]]:
        """Load and merge started/finalized payload snapshots by attempt key."""
        keys = [str(key) for key in dict.fromkeys(attempt_keys) if key]
        if not keys:
            return {}
        rows = await self.query(
            """
            SELECT attempt_key, version, event_kind, payload_json
            FROM request_log_payloads
            WHERE attempt_key IN {attempt_keys:Array(String)}
            ORDER BY attempt_key, version ASC, event_kind ASC
            """,
            {"attempt_keys": keys},
        )
        merged: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(row["attempt_key"])
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                logger.warning("invalid request payload JSON for attempt_key={}", key)
                continue
            if isinstance(payload, dict):
                merged.setdefault(key, {}).update(payload)
        return merged

    # ── Agent / 聊天对话存储 ──────────────────────────────────────────
    # agent_conversations / agent_messages 用 ReplacingMergeTree + 版本列：
    # 每次「更新/删除」变成一次新插入（version 单调递增），读用 FINAL 取最新版本。
    # 软删 = 插一行同 id、status='deleted'、version=now 的新版本，避免重 mutation。
    # 详细策略见 agent/conversation_store.py。

    async def ensure_conversation_schema(self, *, ttl_days: int = 365) -> None:
        """建 agent_conversations / agent_messages 两张表（幂等）。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        ttl_days = max(1, int(ttl_days))
        conv = f"""
        CREATE TABLE IF NOT EXISTS agent_conversations
        (
            id String,
            title String,
            system_prompt String,
            model String,
            llm_model_id Nullable(Int32),
            status String,
            kind LowCardinality(String),
            agent_id Nullable(Int32),
            user_id Nullable(String),
            cdp_client_id Nullable(String),
            chat_settings String,
            created_at DateTime64(3),
            updated_at DateTime64(3),
            version UInt64
        )
        ENGINE = ReplacingMergeTree(version)
        ORDER BY id
        TTL toDateTime(created_at) + INTERVAL {ttl_days} DAY
        """
        msgs = f"""
        CREATE TABLE IF NOT EXISTS agent_messages
        (
            id UInt64,
            conversation_id String,
            role LowCardinality(String),
            content String,
            tool_calls String,
            tool_results String,
            turn_number Int32,
            status String,
            error Nullable(String),
            media String,
            model String DEFAULT '',
            usage String DEFAULT '',
            reasoning String DEFAULT '',
            created_at DateTime64(3),
            version UInt64
        )
        ENGINE = ReplacingMergeTree(version)
        ORDER BY (conversation_id, id)
        TTL toDateTime(created_at) + INTERVAL {ttl_days} DAY
        """
        await self._call(self._client.command, conv)
        await self._call(self._client.command, msgs)
        # 幂等 ALTER 覆盖已存在的表（CREATE IF NOT EXISTS 不加列）
        await self._call(self._client.command, "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS model String DEFAULT ''")
        await self._call(self._client.command, "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS usage String DEFAULT ''")
        await self._call(self._client.command, "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS reasoning String DEFAULT ''")

    async def insert_conversation_row(self, row: list) -> None:
        """单行追加 agent_conversations（列顺序见 column_names）。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        await self._call(
            self._client.insert,
            "agent_conversations",
            [row],
            column_names=[
                "id", "title", "system_prompt", "model", "llm_model_id",
                "status", "kind", "agent_id", "user_id", "cdp_client_id",
                "chat_settings", "created_at", "updated_at", "version",
            ],
        )

    async def insert_message_row(self, row: list) -> None:
        """单行追加 agent_messages（列顺序见 column_names）。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        await self._call(
            self._client.insert,
            "agent_messages",
            [row],
            column_names=[
                "id", "conversation_id", "role", "content", "tool_calls",
                "tool_results", "turn_number", "status", "error", "media",
                "model", "usage", "reasoning", "created_at", "version",
            ],
        )

    async def command(self, query: str, parameters: dict | None = None) -> Any:
        """执行任意 SQL（用于 FINAL 查询等）。同步 clickhouse-connect 包在 to_thread 里。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        if parameters:
            return await self._call(self._client.command, query, parameters)
        return await self._call(self._client.command, query)

    async def query(self, query: str, parameters: dict | None = None) -> list[dict]:
        """执行 SELECT，返回 dict 行列表。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        if parameters:
            rows = await self._call(self._client.query, query, parameters)
        else:
            rows = await self._call(self._client.query, query)
        cols = rows.column_names
        out = []
        for r in rows.result_rows:
            out.append({cols[i]: r[i] for i in range(len(cols))})
        return out
