#!/usr/bin/env python3
"""Resumable backfill of legacy ``mc_task_events`` content into ClickHouse.

Background
----------
Before the storage split (see the ``task-storage-refactor`` plan/memory), every
conversation frame lived as a full jsonb ``payload`` on its ``mc_task_events``
row in PostgreSQL. Phase 3 moved that content to ClickHouse ``task_messages``
(append-only, one row per frame) and thinned the PG row to ``kind='item_ref'``
with a NULL payload — the ``logical_event_id`` column is the join key back to
the content. Rows written *after* the cutover already follow the new shape;
this script rewrites the rows written *before* it so a reopened task does not
split its history across two storage shapes.

What it does
------------
For each ``mc_task_events`` row with ``kind='item'`` and a non-NULL ``payload``:

1. Derive the canonical envelope fields from the legacy payload, mirroring the
   resolution ``node_server.task_event_log.record_session_event`` does on the
   live write path (prefer the explicit top-level field, fall back to the
   nested ``item``). This normalizes pre-split rows to the same envelope shape
   a live frame would have produced, so the read-side merge sees one shape.
2. Append one row to ClickHouse ``task_messages`` via
   ``monkeycode_compat.task_message_store.build_row`` (the parity anchor for
   column order — ``TASK_MESSAGES_COLUMNS``).
3. Thin the PG row: ``kind='item_ref'``, ``payload=NULL``, and set
   ``logical_event_id`` to the join key (idempotent if it was already set).

Write order is ClickHouse-then-PostgreSQL, the same as the live path. If the
script dies between the two, the next run re-inserts the CH row
(``ReplacingMergeTree(version=seq)`` collapses the duplicate by ``(task_id,
seq)``) and then thins the PG row. The PG ``payload`` column is left NULLable
on purpose — it is the rollback safety net for one version after cutover and is
dropped separately.

What it does NOT touch
----------------------
* ``stage`` / ``error`` / ``message`` transport rows — they carry small inline
  state payloads that belong with the rest of the PG state, not in the content
  store. They are skipped by the ``kind='item'`` filter.
* ``delivery_status`` / ``client_message_id`` / ``delivery_attempt`` — these are
  the delivery state machine, which stays in PG (ClickHouse cannot do a
  conditional UPDATE). Only ``kind``, ``payload``, ``logical_event_id`` move.
* Rows in a ``(task_id, seq)`` tie group — two or more legacy rows sharing one
  ``seq``, left behind by the pre-Phase-1 ``MAX(seq)+1`` race. ``task_messages``
  is ``ReplacingMergeTree`` sorted on ``(task_id, seq)``, so migrating tied rows
  would collapse them into one and lose the losers' content. They stay as inline
  ``kind='item'`` payloads instead, which the read path already renders without
  branching — zero loss, they just keep the pre-split shape. The count is logged.
* Rows whose payload yields no logical id at all — same treatment, for the same
  reason: minting a synthetic id would produce a join key no operator could
  trace back to a frame.

Idempotency
-----------
Resumable by construction:

* The keyset walks ``(seq, id)`` ascending and rewrites each row in-place to
  ``kind='item_ref'``, so on restart the ``WHERE kind='item'`` filter skips
  everything already migrated. A crash mid-batch simply resumes from the last
  untouched row.
* A CH re-insert of a frame already written is collapsed by
  ``ReplacingMergeTree(version=seq)`` (same ``(task_id, seq)`` → one row after
  ``FINAL``), so the redundant insert after an interrupted batch is free.

Run from the project root, with the application environment configured:

    python script/migrate_task_events_to_clickhouse.py [--dry-run] [--batch-size N] [--task-id <uuid>]

Per the ``no-reset-no-stash-in-shared-worktree`` and ``tests-need-postgres-baseline``
memories, never run this in the shared worktree — run it against a staging or
production-shaped database only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── sys.path bootstrap (mirror main.py: repo root + server/ both on path) ──
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "server"))

# Load .env so bootstrap_config's os.getenv lookups resolve. override=False
# keeps any variables the process already exported, matching main.py.
from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

import asyncpg  # noqa: E402

from loguru import logger  # noqa: E402

from bootstrap_config import get_clickhouse_config, get_postgres_config  # noqa: E402
from integrations.clickhouse import ClickHousePayloadClient  # noqa: E402
from monkeycode_compat import task_message_store  # noqa: E402

# Same 256 KiB cap as the live write path (``record_session_event`` applies it
# inline — see ``node_server/task_event_log.py``). Legacy rows are already
# bounded by what fit in a jsonb column, but truncate defensively so a
# pathological payload cannot blow up the CH insert.
_MAX_ITEM_BYTES = 256 * 1024


def _parse_pg_dt(value: Any) -> str:
    """PG datetime → ClickHouse ``DateTime64(3)`` string (UTC, ms).

    ``mc_*`` tables are naive UTC (``use_tz=False``); asyncpg may still hand
    back a tz-aware value for timestamptz columns, so strip tz to UTC first.
    """
    if value is None:
        return "1970-01-01 00:00:00.000"
    try:
        dt = value
        if isinstance(dt, datetime) and dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        if isinstance(dt, datetime):
            ms = dt.microsecond // 1000
            return dt.strftime("%Y-%m-%d %H:%M:%S") + f".{ms:03d}"
    except Exception:
        pass
    return "1970-01-01 00:00:00.000"


def _str(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.strip()


def _resolve_envelope(payload: dict, *, row_logical_id: str, row_event_type: str) -> dict:
    """Pull the canonical envelope fields out of a legacy ``payload`` jsonb.

    Mirrors ``record_session_event``'s resolution: the explicit top-level field
    wins, then the nested ``item``'s field, then an empty default. Returns the
    pieces ``build_row`` needs plus the ``item`` to persist.
    """
    item = payload.get("item") if isinstance(payload.get("item"), dict) else None
    if item is None:
        # Pre-canonical rows stored the raw item at the root. Wrap it so the
        # envelope shape is canonical after migration.
        item = dict(payload)
        # Drop routing fields that are now top-level envelope members, so they
        # do not get duplicated inside the item.
        for key in (
            "agent_id", "subagent_id", "logical_event_id", "event_kind",
            "tool_name", "phase", "status", "runtime_seq",
        ):
            item.pop(key, None)

    def pick(field: str) -> str:
        """Explicit envelope field wins, then the item's own copy of it."""
        return _str(payload.get(field)) or _str(item.get(field))

    # The PG ``logical_event_id`` column arrived with the split, so pre-split rows
    # have it NULL and the id only exists inside the payload. When the column *is*
    # set the live path owns it and it is authoritative; otherwise fall back the
    # way ``record_session_event`` does (envelope field → item's own id).
    logical_id = (
        row_logical_id
        or _str(payload.get("logical_event_id"))
        or _str(item.get("logical_event_id"))
        or _str(item.get("id"))
    )

    agent_id = pick("agent_id")
    subagent_id = pick("subagent_id") or agent_id
    event_kind = pick("event_kind")
    tool_name = pick("tool_name") or _str(item.get("title"))
    phase = pick("phase")
    status = pick("status")
    # Same precedence as the live path: the item's own type is the truth, the
    # row's ``event_type`` column only a cached projection of it.
    item_type = _str(item.get("type")) or _str(row_event_type) or event_kind

    # Truncate oversized items, same guard as the live path.
    persisted_item: dict = dict(item)
    try:
        blob = json.dumps(persisted_item, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        blob = ""
        persisted_item = {"id": item.get("id"), "type": item_type, "truncated": True}
    if len(blob) > _MAX_ITEM_BYTES:
        persisted_item = {
            "id": item.get("id"),
            "type": item_type,
            "truncated": True,
            "size": len(blob),
        }

    return {
        "logical_id": logical_id,
        "item": persisted_item,
        "item_type": item_type,
        "agent_id": agent_id,
        "subagent_id": subagent_id,
        "event_kind": event_kind,
        "tool_name": tool_name,
        "phase": phase,
        "status": status,
    }


async def _count_source(pg, *, task_id: str | None) -> int:
    # ($1::text = '' OR task_id::text = $1) keeps one query shape for both the
    # scoped and unscoped run, so asyncpg's prepared-statement cache is reused.
    return await pg.fetchval(
        "SELECT count(*) FROM mc_task_events "
        "WHERE kind='item' AND payload IS NOT NULL "
        "AND ($1::text = '' OR task_id::text = $1)",
        task_id or "",
    )


async def _detect_seq_ties(pg, *, task_id: str | None) -> list[tuple[str, int]]:
    """List ``(task_id, seq)`` groups that have more than one legacy item row.

    These ties are the pre-Phase-1 ``MAX(seq)+1`` race: two concurrent writers
    on the same task each read the same max and both insert max+1. They are
    pre-existing (not introduced by this migration) and rare outside
    concurrent multi-writer tasks. ``ReplacingMergeTree`` sorts on
    ``(task_id, seq)`` and keeps one row per key after ``FINAL``, so migrating
    every tied frame would collapse the tie and lose the content of the rows
    that lose the merge. Leaving those rows as inline-payload ``kind='item'``
    in PostgreSQL sidesteps the collapse with zero data loss — the read path
    already renders inline payloads without branching.
    """
    rows = await pg.fetch(
        "SELECT task_id::text AS task_id, seq FROM mc_task_events "
        "WHERE kind='item' AND payload IS NOT NULL "
        "AND ($1::text = '' OR task_id::text = $1) "
        "GROUP BY task_id, seq HAVING count(*) > 1",
        task_id or "",
    )
    return [(r["task_id"], int(r["seq"])) for r in rows]


_SELECT_SQL = (
    "SELECT id, task_id, seq, kind, event_type, logical_event_id, payload, created_at "
    "FROM mc_task_events "
    "WHERE kind='item' AND payload IS NOT NULL "
    "AND (seq, id) > ($1::bigint, $2::uuid) "
    "AND ($3::text = '' OR task_id::text = $3) "
    "ORDER BY seq, id LIMIT $4"
)

_UPDATE_SQL = (
    "UPDATE mc_task_events "
    "SET kind='item_ref', payload=NULL, logical_event_id=$1 "
    "WHERE id=$2::uuid AND kind='item'"
)


def _decode_payload(raw: Any) -> dict | None:
    """``mc_task_events.payload`` is jsonb; asyncpg returns it as a ``str``.

    Tortoise's own connection registers a jsonb codec that hands back dicts,
    but a raw ``asyncpg.connect`` (used here, as in the sibling migrate
    scripts) does not. Handle both so the script works against either.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None
    return None


def _make_ch_row(row, fields: dict) -> list:
    """Assemble one CH row via the shared builder (parity anchor for column order)."""
    return task_message_store.build_row(
        task_id=str(row["task_id"]),
        logical_event_id=fields["logical_id"],
        seq=int(row["seq"] or 0),
        item_type=fields["item_type"],
        item=fields["item"],
        agent_id=fields["agent_id"],
        subagent_id=fields["subagent_id"],
        event_kind=fields["event_kind"],
        tool_name=fields["tool_name"],
        phase=fields["phase"],
        status=fields["status"],
        created_at=_parse_pg_dt(row["created_at"]),
    )


async def migrate(*, dry_run: bool, batch_size: int, task_id: str | None) -> None:
    pgcfg = get_postgres_config()
    chcfg = get_clickhouse_config()
    if not chcfg["enabled"] or not chcfg["addr"]:
        raise RuntimeError(
            "ClickHouse 未启用，无法回填。请先配置 CLICKHOUSE_REQUEST_PAYLOAD_ENABLED=true "
            "与 CLICKHOUSE_ADDR 等再跑本脚本；若无历史对话数据要保留，则无需跑此脚本。"
        )

    # Open connections with their own guard: connect() /
    # ensure_task_messages_schema() run *before* the main try/finally below is
    # entered, so a failure here would leak whatever handle got opened. Close
    # what opened, then re-raise — the main try/finally owns the rest.
    pg: Any = None
    client: Any = None
    try:
        pg = await asyncpg.connect(
            host=pgcfg["host"], port=pgcfg["port"], user=pgcfg["user"],
            password=pgcfg["password"], database=pgcfg["database"],
        )
        client = ClickHousePayloadClient(
            addr=chcfg["addr"], database=chcfg["database"],
            username=chcfg["username"], password=chcfg["password"],
        )
        await client.connect()
        await client.ensure_task_messages_schema()
    except BaseException:
        if pg is not None:
            await pg.close()
        if client is not None:
            await client.close()
        raise
    logger.info("[migrate] ClickHouse connected, task_messages schema ensured")

    scope = task_id or "(all tasks)"
    try:
        total = await _count_source(pg, task_id=task_id)
        tie_groups = await _detect_seq_ties(pg, task_id=task_id)
        # Every row in a tie group stays as an inline-payload ``kind='item'`` row.
        # ``ReplacingMergeTree`` keeps one row per ``(task_id, seq)`` after
        # ``FINAL``, so migrating any of them would collapse the tie and lose the
        # others' content. Inline payloads render through the read path without
        # branching (``payload IS NOT NULL`` ⇒ use it directly), so leaving them
        # is zero data loss — they just keep their pre-split shape.
        tie_skip: set[tuple[str, int]] = {
            (str(tid), int(seq)) for tid, seq in tie_groups
        }
        if tie_groups:
            logger.warning(
                "[migrate] {} (task_id, seq) tie group(s) found (pre-Phase-1 MAX+1 race); "
                "all tied rows kept as inline PG payloads to avoid CH collapse "
                "(see script docstring)",
                len(tie_groups),
            )
        logger.info("[migrate] {} legacy item rows to backfill, scope={}", total, scope)
        if dry_run:
            logger.info("[migrate] --dry-run: no rows written")
            return

        last_seq = 0
        last_id = uuid.UUID("00000000-0000-0000-0000-000000000000")
        written = 0
        skipped_tie = 0
        skipped_decode = 0
        skipped_noid = 0
        while True:
            rows = await pg.fetch(_SELECT_SQL, last_seq, last_id, task_id or "", batch_size)
            if not rows:
                break
            ch_batch: list[list] = []
            pg_updates: list[tuple[str, uuid.UUID]] = []
            for row in rows:
                tie_key = (str(row["task_id"]), int(row["seq"] or 0))
                if tie_key in tie_skip:
                    skipped_tie += 1
                    continue
                payload = _decode_payload(row["payload"])
                if payload is None:
                    # Non-object jsonb (or undecodable): nothing to split into a
                    # CH frame. Leave the PG row untouched so the index cursor
                    # still sees it rather than dropping a gap.
                    skipped_decode += 1
                    continue
                fields = _resolve_envelope(
                    payload,
                    row_logical_id=_str(row["logical_event_id"]),
                    row_event_type=_str(row["event_type"]),
                )
                if not fields["logical_id"]:
                    # No stable join key and no content id: leave as inline item
                    # row (read path handles it) rather than minting an opaque id
                    # the operator could never trace back to a frame.
                    skipped_noid += 1
                    continue
                ch_batch.append(_make_ch_row(row, fields))
                pg_updates.append((fields["logical_id"], row["id"]))

            # Content → ClickHouse first (one batched insert per PG page), then
            # thin the PG rows. A CH failure here surfaces before any PG row
            # claims its content lives there. The ``kind='item'`` guard on the
            # UPDATE makes each row idempotent to retry.
            if ch_batch:
                await client.insert_task_message_rows(ch_batch)
            for logical_id, row_id in pg_updates:
                await pg.execute(_UPDATE_SQL, logical_id, row_id)
            written += len(pg_updates)

            last_seq = int(rows[-1]["seq"] or 0)
            last_id = rows[-1]["id"]
            logger.info(
                "[migrate] {}/{} rows backfilled (last seq={}), skipped tie={} decode={} noid={}",
                written, total, last_seq, skipped_tie, skipped_decode, skipped_noid,
            )
        logger.info(
            "[migrate] DONE  backfilled={}  skipped(tie={} decode={} noid={})  scope={}",
            written, skipped_tie, skipped_decode, skipped_noid, scope,
        )
    finally:
        await pg.close()
        await client.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写")
    ap.add_argument("--batch-size", type=int, default=500, help="每批 PG 行数")
    ap.add_argument("--task-id", default="", help="只回填指定任务（默认全部）")
    args = ap.parse_args()
    if args.batch_size < 1:
        ap.error("--batch-size 必须 >= 1")
    asyncio.run(migrate(
        dry_run=args.dry_run,
        batch_size=args.batch_size,
        task_id=args.task_id or None,
    ))
