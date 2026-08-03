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
        await asyncio.to_thread(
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
        TTL created_at + INTERVAL {ttl_days} DAY
        """
        await asyncio.to_thread(self._client.command, query)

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
            created_at DateTime64(3),
            version UInt64
        )
        ENGINE = ReplacingMergeTree(version)
        ORDER BY (conversation_id, id)
        TTL toDateTime(created_at) + INTERVAL {ttl_days} DAY
        """
        await asyncio.to_thread(self._client.command, conv)
        await asyncio.to_thread(self._client.command, msgs)

    async def insert_conversation_row(self, row: list) -> None:
        """单行追加 agent_conversations（列顺序见 column_names）。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        await asyncio.to_thread(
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
        await asyncio.to_thread(
            self._client.insert,
            "agent_messages",
            [row],
            column_names=[
                "id", "conversation_id", "role", "content", "tool_calls",
                "tool_results", "turn_number", "status", "error", "media",
                "created_at", "version",
            ],
        )

    async def command(self, query: str, parameters: dict | None = None) -> Any:
        """执行任意 SQL（用于 FINAL 查询等）。同步 clickhouse-connect 包在 to_thread 里。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        if parameters:
            return await asyncio.to_thread(self._client.command, query, parameters)
        return await asyncio.to_thread(self._client.command, query)

    async def query(self, query: str, parameters: dict | None = None) -> list[dict]:
        """执行 SELECT，返回 dict 行列表。"""
        if self._client is None:
            raise RuntimeError("ClickHouse client is not connected")
        if parameters:
            rows = await asyncio.to_thread(self._client.query, query, parameters)
        else:
            rows = await asyncio.to_thread(self._client.query, query)
        cols = rows.column_names
        out = []
        for r in rows.result_rows:
            out.append({cols[i]: r[i] for i in range(len(cols))})
        return out
