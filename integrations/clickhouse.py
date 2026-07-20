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

        self._client = await asyncio.to_thread(
            clickhouse_connect.get_client,
            host=self.addr,
            username=self.username or None,
            password=self.password or None,
            database=self.database,
        )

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
