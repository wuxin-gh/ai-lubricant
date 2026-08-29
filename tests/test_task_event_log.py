"""Normalized conversation items are durable without an SSE subscriber.

The node control process persists every replayable item at the single upstream
choke point, so a task page opened after a turn ran (or while no browser is
attached) still shows the conversation. These run against a stubbed asyncpg
pool, so no live Postgres is needed.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from node_server.task_event_log import record_session_event


class _FakeConn:
    """Stub asyncpg connection.

    Two different ``fetchval`` queries now run: the in-place update of an item
    already in history, and the seq allocation for a new one. They must return
    different things — ``existing_seq`` is the seq the update matched (None when
    the item is new, which is what makes the writer fall through to the insert).
    """

    def __init__(self, task_row: dict | None, next_seq: int = 1, existing_seq: int | None = None):
        self.task_row = task_row
        self.next_seq = next_seq
        self.existing_seq = existing_seq
        self.fetchrows: list[tuple[str, tuple[Any, ...]]] = []
        self.fetchvals: list[tuple[str, tuple[Any, ...]]] = []
        self.executes: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, query: str, *params: Any):
        self.fetchrows.append((query, params))
        return self.task_row

    async def fetchval(self, query: str, *params: Any):
        self.fetchvals.append((query, params))
        if "UPDATE mc_task_events" in query:
            return self.existing_seq
        return self.next_seq

    async def execute(self, query: str, *params: Any):
        self.executes.append((query, params))
        return "INSERT 0 1"

    def seq_allocations(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [call for call in self.fetchvals if "MAX(seq)" in call[0]]

    def item_updates(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [call for call in self.fetchvals if "UPDATE mc_task_events" in call[0]]


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Ctx:
            async def __aenter__(self_inner):
                return conn

            async def __aexit__(self_inner, *_exc):
                return False

        return _Ctx()


def _install(
    monkeypatch, task_row: dict | None, next_seq: int = 1, existing_seq: int | None = None
) -> _FakeConn:
    conn = _FakeConn(task_row, next_seq, existing_seq)
    monkeypatch.setattr("db.PostgresClient.pool", _FakePool(conn))
    return conn


def _frame(item: dict, *, agent_id: str = "", runtime_seq: int = 1) -> str:
    """A runtime agent_event frame wrapping one normalized item."""
    return json.dumps({
        "v": 1,
        "seq": runtime_seq,
        "type": "agent_event",
        "agent_id": agent_id,
        "item": item,
    })


@pytest.mark.asyncio
async def test_agent_message_item_is_persisted_without_follower(monkeypatch):
    conn = _install(monkeypatch, {"id": "task-1"}, next_seq=9)

    await record_session_event(
        "session-1",
        seq=17,
        event_type="agent_event",
        item_type="agent_message",
        agent_id="agent-root",
        payload_json=_frame({"id": "m1", "type": "agent_message", "text": "完成了"}, runtime_seq=17),
    )

    lookup, lookup_params = conn.fetchrows[0]
    assert "node_session_id=$1 OR id::text=$1" in lookup
    assert lookup_params == ("session-1",)
    assert conn.seq_allocations()[0][1] == ("task-1",)

    insert, params = conn.executes[0]
    assert "INSERT INTO mc_task_events" in insert
    assert params[1] == "task-1"
    assert params[2] == 9  # task-local replay seq allocated from the table
    assert params[3] == "agent_message"  # resolved item type, not the frame type
    payload = json.loads(params[4])
    assert payload["agent_id"] == "agent-root"
    assert payload["runtime_seq"] == 17
    assert payload["item"]["type"] == "agent_message"
    assert payload["item"]["text"] == "完成了"


@pytest.mark.asyncio
async def test_reported_item_updates_its_row_instead_of_appending(monkeypatch):
    """One row per logical item, not per frame.

    The runtime reports an item as it advances — a tool call opens ``running``,
    then closes ``done`` with its output. A row per frame made history disagree
    with the live stream: replay rendered the same tool call twice (the first copy
    stuck spinning), and the extra rows padded the paging cursor so a page
    boundary could fall between two reports of one item.
    """
    conn = _install(monkeypatch, {"id": "task-1"}, existing_seq=4)

    await record_session_event(
        "session-1", seq=18, event_type="agent_event", item_type="tool_call",
        agent_id="",
        payload_json=_frame({"id": "t1", "type": "tool_call", "output": "ok", "status": "done"}),
    )

    update, params = conn.item_updates()[0]
    assert "payload->'item'->>'id'=$2" in update
    assert params[0] == "task-1"
    assert params[1] == "t1"
    # Matching an existing row means no new row and no new seq.
    assert conn.executes == []
    assert conn.seq_allocations() == []


@pytest.mark.asyncio
async def test_first_report_of_an_item_inserts_a_row(monkeypatch):
    conn = _install(monkeypatch, {"id": "task-1"}, next_seq=3, existing_seq=None)

    await record_session_event(
        "session-1", seq=1, event_type="agent_event", item_type="tool_call",
        agent_id="",
        payload_json=_frame({"id": "t2", "type": "tool_call", "title": "Read", "status": "running"}),
    )

    # Update attempted, matched nothing, so the writer falls through to insert.
    assert len(conn.item_updates()) == 1
    insert, params = conn.executes[0]
    assert "INSERT INTO mc_task_events" in insert
    assert params[2] == 3


@pytest.mark.asyncio
async def test_item_without_id_always_inserts(monkeypatch):
    """No id means no way to match a prior row; appending is the only option."""
    conn = _install(monkeypatch, {"id": "task-1"}, next_seq=5)

    await record_session_event(
        "session-1", seq=1, event_type="agent_event", item_type="agent_message",
        agent_id="", payload_json=_frame({"type": "agent_message", "text": "no id"}),
    )

    assert conn.item_updates() == []
    assert "INSERT INTO mc_task_events" in conn.executes[0][0]


@pytest.mark.asyncio
async def test_unknown_session_writes_nothing(monkeypatch):
    conn = _install(monkeypatch, None)

    await record_session_event(
        "missing", seq=1, event_type="agent_event", item_type="agent_message",
        agent_id="", payload_json=_frame({"id": "x", "type": "agent_message", "text": "hi"}),
    )

    assert conn.fetchvals == []
    assert conn.executes == []


@pytest.mark.asyncio
async def test_non_replayable_items_are_skipped(monkeypatch):
    """Lifecycle/telemetry frames (turn started, usage, todos) drive live UI but
    are not conversation content — replaying them would add rows a reader can't
    use. The filter keeps only items that stand alone in history."""
    conn = _install(monkeypatch, {"id": "task-1"})

    await record_session_event(
        "session-1", seq=1, event_type="agent_turn_started", item_type="",
        agent_id="", payload_json=_frame({"id": "lc", "type": "turn_started"}),
    )
    await record_session_event(
        "session-1", seq=2, event_type="agent_event", item_type="usage",
        agent_id="", payload_json=_frame({"id": "u", "type": "usage", "tokens": 10}),
    )

    assert conn.executes == []


@pytest.mark.asyncio
async def test_large_tool_output_is_bounded(monkeypatch):
    conn = _install(monkeypatch, {"id": "task-1"})

    big = "x" * (257 * 1024)
    await record_session_event(
        "session-1", seq=2, event_type="agent_event", item_type="tool_call",
        agent_id="",
        payload_json=_frame({"id": "t1", "type": "tool_call", "title": "Bash", "output": big}),
    )

    payload = json.loads(conn.executes[0][1][4])
    assert payload["item"]["truncated"] is True
    assert payload["item"]["size"] > 256 * 1024
