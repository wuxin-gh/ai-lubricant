"""一次性迁移：把 Postgres 的 agent 对话/消息搬到 ClickHouse。

前置：ClickHouse 已启用（CLICKHOUSE_REQUEST_PAYLOAD_ENABLED=true + ADDR 等环境变量
或 env.ini [clickhouse] 配置），且本机 Postgres 可连。

幂等：按 id+version 写入。ReplacingMergeTree 对同 (id) 且相同 version 会去重，
重复跑不会产生重复行（但会留下多份物理行直到后台 merge，可接受）。注意若迁移
后又跑了一次且期间有新数据，旧 version < 新数据 version，FINAL 仍取最新，安全。

用法（项目根目录）：
    python script/migrate_agent_conversations_to_clickhouse.py

可选：--dry-run 只统计不写。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from loguru import logger  # noqa: E402
from datetime import timezone  # noqa: E402


def _parse_pg_dt(value) -> str:
    """把 PG timestamptz 转 ClickHouse DateTime64(3) 字符串（UTC, 毫秒）。"""
    if value is None:
        return "1970-01-01 00:00:00.000"
    # asyncpg 返回 datetime（带 tz）
    try:
        dt = value
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        ms = dt.microsecond // 1000
        return dt.strftime("%Y-%m-%d %H:%M:%S") + f".{ms:03d}"
    except Exception:
        return "1970-01-01 00:00:00.000"


def _dt_to_ns(value) -> int:
    """PG datetime -> 纳秒时间戳（作为 version）。"""
    if value is None:
        return 0
    try:
        d = value
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1_000_000_000)
    except Exception:
        return 0


async def migrate(dry_run: bool) -> None:
    from db import PostgresClient
    from clickhouse_config import get_settings
    from integrations.clickhouse import ClickHousePayloadClient

    await PostgresClient.init()
    pool = PostgresClient.pool
    if not pool:
        raise RuntimeError("Postgres 连接池未初始化")

    ch = get_settings()
    if not ch.enabled or not ch.addr:
        raise RuntimeError(
            "ClickHouse 未启用，无法迁移。请先配置 [clickhouse]（request_payload_enabled=true + addr 等）"
            "再跑本脚本；若无历史对话数据要保留，则无需跑此脚本。"
        )

    client = ClickHousePayloadClient(
        addr=ch.addr, database=ch.database, username=ch.username, password=ch.password,
    )
    await client.connect()
    await client.ensure_conversation_schema(ttl_days=365)
    logger.info("[migrate] ClickHouse connected, schema ensured")

    # ── agent_conversations ──
    async with pool.acquire() as conn:
        conv_rows = await conn.fetch("SELECT * FROM agent_conversations")
    logger.info("[migrate] conversations from PG: {}", len(conv_rows))

    conv_written = 0
    for r in conv_rows:
        d = dict(r)
        chat_settings = d.get("chat_settings")
        if isinstance(chat_settings, str):
            try:
                chat_settings = json.loads(chat_settings)
            except (json.JSONDecodeError, TypeError):
                chat_settings = None
        cdp_id = None
        if isinstance(chat_settings, dict):
            cdp_id = chat_settings.get("cdp_client_id") or None
        cs_json = json.dumps(chat_settings, ensure_ascii=False) if chat_settings else ""
        ver = _dt_to_ns(d.get("updated_at")) or _dt_to_ns(d.get("created_at"))
        row = [
            str(d["id"]),
            d.get("title") or "新对话",
            d.get("system_prompt") or "",
            d.get("model") or "",
            d.get("llm_model_id"),
            d.get("status") or "active",
            d.get("kind") or "agent",
            d.get("agent_id"),
            str(d.get("user_id")) if d.get("user_id") is not None else None,
            cdp_id,
            cs_json,
            _parse_pg_dt(d.get("created_at")),
            _parse_pg_dt(d.get("updated_at")),
            ver,
        ]
        if not dry_run:
            await client.insert_conversation_row(row)
        conv_written += 1
    logger.info("[migrate] conversations written: {}", conv_written)

    # ── agent_messages ──（分批读，避免一次性全量进内存）
    async with pool.acquire() as conn:
        msg_total = await conn.fetchval("SELECT count(*) FROM agent_messages")
    logger.info("[migrate] messages from PG: {}", msg_total)

    batch = 1000
    offset = 0
    msg_written = 0
    while offset < msg_total:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM agent_messages ORDER BY id ASC LIMIT $1 OFFSET $2",
                batch, offset,
            )
        for r in rows:
            d = dict(r)
            ver = _dt_to_ns(d.get("created_at"))
            row = [
                int(d["id"]),
                str(d["conversation_id"]),
                d.get("role") or "user",
                d.get("content") or "",
                json.dumps(d["tool_calls"], ensure_ascii=False) if d.get("tool_calls") else "",
                json.dumps(d["tool_results"], ensure_ascii=False) if d.get("tool_results") else "",
                int(d.get("turn_number") or 0),
                d.get("status") or "done",
                d.get("error"),
                json.dumps(d["media"], ensure_ascii=False) if d.get("media") else "",
                d.get("model") or "",
                json.dumps(d["usage"], ensure_ascii=False) if d.get("usage") else "",
                d.get("reasoning") or "",
                _parse_pg_dt(d.get("created_at")),
                ver,
            ]
            if not dry_run:
                await client.insert_message_row(row)
            msg_written += 1
        offset += batch
        logger.info("[migrate] messages progress: {}/{}", msg_written, msg_total)

    await client.close()
    await PostgresClient.close()

    logger.info("[migrate] DONE  conversations={}  messages={}  dry_run={}",
               conv_written, msg_written, dry_run)

    # ── 校验：对比 PG 与 CH 行数 ──
    if not dry_run:
        logger.info("[migrate] verifying counts...")
        # 重新连 CH 做校验（close 后重连）
        client2 = ClickHousePayloadClient(
            addr=ch.addr, database=ch.database, username=ch.username, password=ch.password,
        )
        await client2.connect()
        ch_conv = await client2.query("SELECT count() AS c FROM agent_conversations")
        ch_msg = await client2.query("SELECT count() AS c FROM agent_messages")
        await client2.close()
        logger.info("[migrate] CH conversations rows={} (PG={})", ch_conv[0]["c"], len(conv_rows))
        logger.info("[migrate] CH messages rows={} (PG={})", ch_msg[0]["c"], msg_total)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计不写")
    args = ap.parse_args()
    asyncio.run(migrate(args.dry_run))
