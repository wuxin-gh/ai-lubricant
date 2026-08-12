#!/usr/bin/env python3
"""Resumable PostgreSQL request-payload migration to ClickHouse.

Run with the application environment configured. This script only copies data;
cleanup/drop-column operations are intentionally separate.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg
import clickhouse_connect

from bootstrap_config import get_clickhouse_config, get_postgres_config
from request_payload_writer import _PAYLOAD_FIELDS

FIELDS = _PAYLOAD_FIELDS


def event_payload(row: asyncpg.Record, fields: tuple[str, ...]) -> dict:
    return {name: row[name] for name in fields if row[name] is not None}


def ch_client(cfg):
    host, _, port = cfg["addr"].rpartition(":")
    return clickhouse_connect.get_client(
        host=host or cfg["addr"], port=int(port) if port.isdigit() else 8123,
        username=cfg["username"] or None, password=cfg["password"] or None,
        database=cfg["database"],
    )


def ensure_schema(client, cfg):
    days = max(1, int(cfg["ttl_days"]))
    client.command(f"""
        CREATE TABLE IF NOT EXISTS request_log_payloads
        (created_at DateTime64(3), request_id String, attempt_key String,
         attempt_no UInt32, event_kind LowCardinality(String), version UInt32,
         metadata_json String, payload_json String)
        ENGINE = MergeTree PARTITION BY toYYYYMM(created_at)
        ORDER BY (request_id, attempt_key, version)
        TTL toDateTime(created_at) + INTERVAL {days} DAY
    """)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    pgcfg = get_postgres_config()
    poolcfg = {**pgcfg}
    chcfg = get_clickhouse_config()
    pg = await asyncpg.connect(**poolcfg)
    ch = await asyncio.to_thread(ch_client, chcfg)
    try:
        await asyncio.to_thread(ensure_schema, ch, chcfg)
        total = await pg.fetchval("SELECT count(*) FROM request_logs WHERE request_body IS NOT NULL OR response_body IS NOT NULL")
        print(f"payload rows: {total}")
        if args.verify_only:
            print("verify-only: no rows written")
            return
        last_id = 0
        copied = 0
        columns = ", ".join(["id", "request_id", "attempt_key", "attempt_no", "created_at", *FIELDS])
        while True:
            rows = await pg.fetch(
                f"SELECT {columns} FROM request_logs WHERE id > $1 ORDER BY id LIMIT $2",
                last_id, args.batch_size,
            )
            if not rows:
                break
            values = []
            for row in rows:
                metadata = {k: row[k] for k in ("request_id", "attempt_key", "attempt_no")}
                payload = event_payload(row, FIELDS)
                if not payload:
                    continue
                values.append([row["created_at"], row["request_id"] or "", row["attempt_key"], row["attempt_no"], "migrated", 1, encode(metadata), encode(payload)])
            if values:
                await asyncio.to_thread(ch.insert, "request_log_payloads", values, column_names=["created_at", "request_id", "attempt_key", "attempt_no", "event_kind", "version", "metadata_json", "payload_json"])
                copied += len(values)
            last_id = rows[-1]["id"]
            print(f"copied {last_id}/{total} rows", flush=True)
        print(f"copied payload events: {copied}")
    finally:
        await pg.close()
        await asyncio.to_thread(ch.close)


if __name__ == "__main__":
    asyncio.run(main())
