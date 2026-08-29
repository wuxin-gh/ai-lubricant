"""Durably persist normalized conversation items received from execution nodes.

The node control process sees every session frame, unlike the gateway SSE
follower which only sees frames while a browser is connected. Recording the
item trail here is what makes a task's conversation replayable when the page is
opened after a turn has already run — or failed.

Every runner normalizes its provider's output into the shared ``item`` shape
before it reaches this module, so exactly one row is written per completed
conversation item (a message, a thought, a tool call, an error) and no
provider-specific decoding happens here.
"""
from __future__ import annotations

import json
import uuid

from loguru import logger

# Items that belong in a task's conversation history. Lifecycle/telemetry frames
# (turn started/completed, usage, todo lists) drive live UI state but are not
# conversation content, so replaying them would add rows a reader cannot use.
_REPLAYABLE_ITEM_TYPES = frozenset({
    "user_input",
    "agent_message",
    "reasoning",
    "tool_call",
    "command_execution",
    "mcp_tool_call",
    "file_change",
    "web_search",
    "error",
})


def _item_of(payload: object) -> dict | None:
    """Extract the normalized item from a runtime frame payload."""
    if not isinstance(payload, dict):
        return None
    item = payload.get("item")
    if isinstance(item, dict):
        return item
    event = payload.get("event")
    if isinstance(event, dict):
        nested = event.get("item")
        if isinstance(nested, dict):
            return nested
    return None


async def record_session_event(
    session_id: str,
    *,
    seq: int,
    event_type: str,
    item_type: str,
    agent_id: str,
    payload_json: str,
) -> None:
    """Best-effort append of one conversation item to ``mc_task_events``.

    ``seq`` is the runtime stream's own sequence; the task-local replay cursor is
    allocated from the table so history orders correctly regardless of which
    runtime produced it. Only items in ``_REPLAYABLE_ITEM_TYPES`` are stored, and
    an item's ``id`` is preserved so a re-sent item updates the same entry on the
    client rather than appending a duplicate.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return
    try:
        from db import PostgresClient

        if PostgresClient.pool is None:
            return
        try:
            payload = json.loads(payload_json) if payload_json else None
        except (TypeError, ValueError):
            return
        item = _item_of(payload)
        if item is None:
            return
        resolved_type = str(item.get("type") or item_type or "").strip()
        if resolved_type not in _REPLAYABLE_ITEM_TYPES:
            return
        # Bound the row even when a tool returns an unusually large output; the
        # live stream still carries the untruncated item.
        blob = json.dumps(item, ensure_ascii=False, default=str)
        if len(blob) > 256 * 1024:
            item = {
                "id": item.get("id"),
                "type": resolved_type,
                "truncated": True,
                "size": len(blob),
            }

        payload_json_out = json.dumps({
            "item": item,
            "agent_id": agent_id or "",
            "runtime_seq": int(seq or 0),
        }, ensure_ascii=False, default=str)
        item_id = str(item.get("id") or "").strip()

        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT id FROM mc_tasks
                   WHERE deleted_at IS NULL
                     AND (node_session_id=$1 OR id::text=$1)
                   LIMIT 1""",
                session_id,
            )
            if row is None:
                return
            task_id = row["id"]
            # One row per logical item, not per frame. The runtime re-sends an item
            # as it advances (a tool call opens `running`, closes `done`), and a row
            # per frame made history disagree with the live stream in two ways: the
            # replayed transcript showed the same tool call twice, and the paging
            # cursor — which walks `seq` — had extra rows to walk, so a page
            # boundary could land between two reports of one item. Updating the
            # existing row keeps a turn's row count stable and its seq meaningful.
            if item_id:
                updated = await conn.fetchval(
                    """UPDATE mc_task_events
                       SET payload=$3::jsonb, event_type=$4
                       WHERE task_id=$1
                         AND kind='item'
                         AND payload->'item'->>'id'=$2
                       RETURNING seq""",
                    task_id,
                    item_id,
                    payload_json_out,
                    resolved_type[:64],
                )
                if updated is not None:
                    return
            next_seq = await conn.fetchval(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM mc_task_events WHERE task_id=$1",
                task_id,
            )
            await conn.execute(
                """INSERT INTO mc_task_events
                   (id, task_id, seq, kind, event_type, payload, created_at)
                   VALUES ($1, $2, $3, 'item', $4, $5::jsonb, now())""",
                uuid.uuid4(),
                task_id,
                int(next_seq or 1),
                resolved_type[:64],
                payload_json_out,
            )
    except Exception:  # noqa: BLE001
        # Diagnostics must never interrupt frame delivery to a live follower.
        logger.exception("[nodeserver] persist session item {} failed", session_id)
