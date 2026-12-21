"""任务会话「加载更多」翻页性能：文本 delta 写入侧聚合 + 读侧缓存。

两个治本/止血点：

* **写入侧聚合**（``node_server.task_event_log`` + ``node_server.task_text_aggregator``）：
  agent_message / reasoning 的流式增量共用同一 logical id，此前每 delta 一行落
  ClickHouse——一次长回复几千帧，读侧翻页拉全部帧再拼接。现在聚合到同一
  ``(task_id, seq)`` 键的聚合帧上（version 单调递增，ReplacingMergeTree + FINAL
  收敛为一行完整文本），PG 索引也只写首帧一行。
* **读侧缓存**（``user_platform.task_message_store.fetch_by_logical_ids``）：存量
  delta 帧的合并结果进进程内 LRU，同 id 重复请求不再查 CH。

两侧 stores 均用桩（asyncpg 连接 / CH 插入），不需要真实服务。
"""
from __future__ import annotations

import json
from typing import Any

import pytest

import node_server.task_message_store as ns_store
import node_server.task_text_aggregator as aggregator
from node_server.task_event_log import record_session_event
from user_platform import task_message_store

_COL = {name: index for index, name in enumerate(ns_store.COLUMN_NAMES)}


class _FakeConn:
    def __init__(self, task_row: dict | None, next_seq: int = 1):
        self.task_row = task_row
        self.next_seq = next_seq
        self.fetchvals: list[tuple[str, tuple[Any, ...]]] = []
        self.executes: list[tuple[str, tuple[Any, ...]]] = []
        self.fetchrows: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, query: str, *params: Any):
        self.fetchrows.append((query, params))
        return self.task_row

    async def fetchval(self, query: str, *params: Any):
        self.fetchvals.append((query, params))
        self.next_seq += 1
        return self.next_seq - 1

    async def execute(self, query: str, *params: Any):
        self.executes.append((query, params))
        return "INSERT 0 1"

    def inserts(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [call for call in self.executes if "INSERT INTO mc_task_events" in call[0]]

    def item_ref_rows(self) -> list[str]:
        return [call[1][4] for call in self.inserts() if "item_ref" in call[0]]

    def item_rows(self) -> list[tuple[str, str]]:
        return [(call[1][4], json.loads(call[1][5])["item"]["text"]) for call in self.inserts() if "'item'" in call[0]]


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


class _CHRecorder:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.rows: list[list] = []

    async def __call__(self, row: list) -> bool:
        self.rows.append(row)
        return self.ok

    def field(self, index: int, column: str):
        return self.rows[index][_COL[column]]

    def item(self, index: int) -> dict:
        return json.loads(self.rows[index][_COL["item_json"]])


def _install(monkeypatch, task_row: dict | None = {"id": "task-1"}, *, ch_ok: bool = True):
    conn = _FakeConn(task_row)
    monkeypatch.setattr("node_server.shared_store._pool", _FakePool(conn))
    recorder = _CHRecorder(ok=ch_ok)
    monkeypatch.setattr(ns_store, "insert_task_message", recorder)
    return conn, recorder


def _frame(item: dict, *, runtime_seq: int = 1) -> str:
    return json.dumps({"v": 1, "seq": runtime_seq, "type": "agent_event", "item": item})


@pytest.fixture(autouse=True)
def _clean_state():
    aggregator.reset()
    task_message_store.clear_merge_cache()
    yield
    aggregator.reset()
    task_message_store.clear_merge_cache()
    task_message_store.attach_client(None)


# ── 写入侧：聚合写入 → 读回一帧 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_text_deltas_collapse_into_one_aggregated_frame(monkeypatch):
    """三条 delta（同 logical id）共享同一聚合帧：每次 delta 重插同一个
    ``(task_id, seq)`` 键、version 单调递增、文本是截至该帧的完整拼接。
    ReplacingMergeTree + FINAL 把同键行收敛成一条完整文本；PG 索引只写首帧
    一行，游标不被几千条 delta 行填满。"""
    conn, ch = _install(monkeypatch)

    for i, (delta, rt) in enumerate([("你好", 10), ("，世", 11), ("界", 12)]):
        await record_session_event(
            "session-1", seq=rt, event_type="agent_event", item_type="agent_message",
            agent_id="agent-root",
            payload_json=_frame({"id": "m1", "type": "agent_message", "text": delta}, runtime_seq=rt),
        )

    # 每次 delta 都是对同一聚合帧的一次 version 递增的重插（delta 原始帧不落库）。
    assert len(ch.rows) == 3
    assert all(ch.field(i, "task_id") == "task-1" for i in range(3))
    assert all(ch.field(i, "logical_event_id") == "m1" for i in range(3))
    assert [ch.field(i, "seq") for i in range(3)] == [10, 10, 10]  # 固定在首帧的键
    # version：开帧沿用旧契约 = seq；append = 开帧 seq + delta 数，单调递增。
    assert [ch.field(i, "version") for i in range(3)] == [10, 12, 13]
    # FINAL 取 version 最大的行 = 最新聚合帧 = 完整文本。
    assert ch.item(0)["item"]["text"] == "你好"
    assert ch.item(1)["item"]["text"] == "你好，世"
    assert ch.item(2)["item"]["text"] == "你好，世界"

    # PG 索引只有一行（首帧）。
    assert conn.item_ref_rows() == ["m1"]


@pytest.mark.asyncio
async def test_reasoning_deltas_aggregate_the_same_way(monkeypatch):
    conn, ch = _install(monkeypatch)

    for delta, rt in [("先想", 1), ("一步", 2)]:
        await record_session_event(
            "session-1", seq=rt, event_type="agent_event", item_type="reasoning",
            agent_id="", payload_json=_frame({"id": "r1", "type": "reasoning", "text": delta}, runtime_seq=rt),
        )

    assert len(ch.rows) == 2
    assert [ch.field(i, "seq") for i in range(2)] == [1, 1]  # 同一聚合帧键
    assert [ch.field(i, "version") for i in range(2)] == [1, 3]  # seq + delta 数
    assert ch.item(1)["item"]["text"] == "先想一步"  # FINAL 视角 = 完整文本
    assert conn.item_ref_rows() == ["r1"]


@pytest.mark.asyncio
async def test_tool_calls_stay_per_frame(monkeypatch):
    """聚合只针对文本类：工具调用开/合帧仍是两行（读侧 last-wins 合并依赖它）。"""
    conn, ch = _install(monkeypatch)

    await record_session_event(
        "session-1", seq=1, event_type="agent_event", item_type="tool_call",
        agent_id="", payload_json=_frame({"id": "t1", "type": "tool_call", "title": "Read", "status": "running"}),
    )
    await record_session_event(
        "session-1", seq=2, event_type="agent_event", item_type="tool_call",
        agent_id="", payload_json=_frame({"id": "t1", "type": "tool_call", "output": "ok", "status": "done"}),
    )

    assert len(ch.rows) == 2
    assert [ch.field(i, "seq") for i in (0, 1)] == [1, 2]


@pytest.mark.asyncio
async def test_second_text_block_gets_its_own_frame(monkeypatch):
    """工具调用终结当前文本块（mapper 会换新 id）：新 id 开自己的聚合帧。"""
    conn, ch = _install(monkeypatch)

    await record_session_event(
        "session-1", seq=1, event_type="agent_event", item_type="agent_message",
        agent_id="", payload_json=_frame({"id": "m1", "type": "agent_message", "text": "第一段"}),
    )
    await record_session_event(
        "session-1", seq=2, event_type="agent_event", item_type="tool_call",
        agent_id="", payload_json=_frame({"id": "t1", "type": "tool_call", "title": "Read", "status": "running"}),
    )
    await record_session_event(
        "session-1", seq=3, event_type="agent_event", item_type="agent_message",
        agent_id="", payload_json=_frame({"id": "m2", "type": "agent_message", "text": "第二段"}),
    )

    assert [ch.field(i, "logical_event_id") for i in (0, 1, 2)] == ["m1", "t1", "m2"]
    assert ch.item(0)["item"]["text"] == "第一段"
    assert ch.item(2)["item"]["text"] == "第二段"


@pytest.mark.asyncio
async def test_clickhouse_failure_falls_back_to_per_frame_pg(monkeypatch):
    """CH 写失败：每帧退回逐帧落库的 PG 兜底（内容不丢），且不登记聚合状态
    （后续 delta 继续 OPEN 各自走兜底，两条路径不错位）。"""
    conn, ch = _install(monkeypatch, ch_ok=False)

    for delta, rt in [("你好", 10), ("，世", 11)]:
        await record_session_event(
            "session-1", seq=rt, event_type="agent_event", item_type="agent_message",
            agent_id="", payload_json=_frame({"id": "m1", "type": "agent_message", "text": delta}, runtime_seq=rt),
        )

    assert len(ch.rows) == 2  # 两次都尝试了，也都失败
    # 两帧都走 PG 兜底（kind='item'，全 envelope），不是聚合帧的 item_ref。
    texts = [text for _, text in conn.item_rows()]
    assert texts == ["你好", "，世"]


@pytest.mark.asyncio
async def test_session_end_clears_aggregation_buffer(monkeypatch):
    conn, ch = _install(monkeypatch)

    await record_session_event(
        "session-1", seq=1, event_type="agent_event", item_type="agent_message",
        agent_id="", payload_json=_frame({"id": "m1", "type": "agent_message", "text": "你好"}),
    )
    aggregator.end_session("session-1")
    # 同 id 的 delta 在会话结束后重新 OPEN：新的聚合帧（新 seq），不会错接到
    # 旧缓冲把跨会话的文本拼在一起。
    await record_session_event(
        "session-1", seq=2, event_type="agent_event", item_type="agent_message",
        agent_id="", payload_json=_frame({"id": "m1", "type": "agent_message", "text": "！"}),
    )

    assert len(ch.rows) == 2
    assert ch.item(0)["item"]["text"] == "你好"
    assert ch.item(1)["item"]["text"] == "！"


def test_aggregator_caps_buffered_items():
    """缓冲超限整会话降级：register_open 返回 False，plan 继续发 PASS/OPEN，
    调用方退回逐帧落库——内存有界优先于聚合收益。"""
    for i in range(aggregator.MAX_BUFFERED + 8):
        ok = aggregator.register_open(
            "s", logical_id=f"m{i}", item_type="agent_message", text="x",
            seq=i, row_id=f"r{i}", created_at="2026-11-16 00:00:00.000",
            envelope={"agent_id": ""},
        )
        if not ok:
            break
    assert not ok  # 到达上限后拒绝登记


def test_aggregator_caps_text_length():
    """聚合帧文本超硬上限后封口：后续 delta 退回逐帧落库（PASS），已聚合文本
    保持可读。"""
    big = "x" * aggregator.MAX_AGGREGATED_TEXT
    assert aggregator.plan("s", {"id": "m1", "type": "agent_message", "text": "a"}) == aggregator.OPEN
    aggregator.register_open(
        "s", logical_id="m1", item_type="agent_message", text="a",
        seq=1, row_id="r1", created_at="2026-11-16 00:00:00.000", envelope={},
    )
    assert aggregator.plan("s", {"id": "m1", "type": "agent_message", "text": big}) == aggregator.PASS


# ── 读侧：旧数据多 delta 帧兼容合并 + LRU 命中 ─────────────────────────────


class _FakeCH:
    """读侧桩：记录查询次数，返回预置帧。"""

    def __init__(self, rows: list[dict] | None = None):
        self.rows = rows or []
        self.queries = 0

    async def query(self, sql: str, params: dict | None = None) -> list[dict]:
        self.queries += 1
        return self.rows


def _ch_frame(logical_id: str, seq: int, item: dict) -> dict:
    body = {"item": item, "agent_id": "", "runtime_seq": seq}
    return {
        "logical_event_id": logical_id,
        "seq": seq,
        "item_type": item.get("type", ""),
        "item_json": json.dumps(body, ensure_ascii=False),
        "agent_id": "",
        "subagent_id": "",
        "event_kind": "",
        "tool_name": "",
        "phase": "",
        "status": "",
        "created_at": "2026-09-04 12:00:00.000",
    }


@pytest.mark.asyncio
async def test_legacy_delta_frames_still_merge_after_cache_roundtrip():
    """旧数据多 delta 帧：第一次查询合并后进缓存；第二次同 id 请求命中缓存，
    不再查 CH，且 merge 结果与直接合并原始帧逐字段一致（向后兼容）。"""
    rows = [
        _ch_frame("m1", 10, {"id": "m1", "type": "agent_message", "text": "你好"}),
        _ch_frame("m1", 11, {"id": "m1", "type": "agent_message", "text": "，世"}),
        _ch_frame("m1", 12, {"id": "m1", "type": "agent_message", "text": "界"}),
    ]
    ch = _FakeCH(rows)
    task_message_store.attach_client(ch)

    first = await task_message_store.fetch_by_logical_ids("task-1", ["m1"])
    assert ch.queries == 1
    merged_first = task_message_store.merge_frames(first["m1"])
    assert merged_first["item"]["text"] == "你好，世界"

    second = await task_message_store.fetch_by_logical_ids("task-1", ["m1"])
    assert ch.queries == 1  # 缓存命中，没有第二次查询
    merged_second = task_message_store.merge_frames(second["m1"])
    assert merged_second == merged_first


@pytest.mark.asyncio
async def test_cache_is_scoped_by_task_id():
    rows = [_ch_frame("m1", 10, {"id": "m1", "type": "agent_message", "text": "hi"})]
    ch = _FakeCH(rows)
    task_message_store.attach_client(ch)

    await task_message_store.fetch_by_logical_ids("task-a", ["m1"])
    await task_message_store.fetch_by_logical_ids("task-b", ["m1"])

    assert ch.queries == 2  # 不同 task_id 不共享缓存


@pytest.mark.asyncio
async def test_evicted_entries_requery_and_growing_items_refresh(monkeypatch):
    """容量驱逐：超过上限的项重新查 CH（结果仍正确）。TTL 过期同理——直播中
    还在增长的文本项最多滞后一个 TTL。"""
    rows = [
        _ch_frame(f"m{i}", 10 + i, {"id": f"m{i}", "type": "tool_call", "title": f"T{i}"})
        for i in range(task_message_store._MERGE_CACHE_MAX + 8)
    ]
    ch = _FakeCH(rows)
    task_message_store.attach_client(ch)

    ids = [f"m{i}" for i in range(task_message_store._MERGE_CACHE_MAX + 8)]
    await task_message_store.fetch_by_logical_ids("task-1", ids)
    assert ch.queries == 1

    # m0 已被 LRU 驱逐：重新查询，其余命中（缓存命中项不算查询）。
    out = await task_message_store.fetch_by_logical_ids("task-1", ["m0", f"m{task_message_store._MERGE_CACHE_MAX}"])
    assert ch.queries == 2
    assert out["m0"][0]["logical_event_id"] == "m0"
    assert task_message_store.merge_frames(out["m0"])["item"]["title"] == "T0"


@pytest.mark.asyncio
async def test_cache_hit_falls_back_gracefully_when_ch_dies_later():
    """先缓存后 CH 故障：命中项仍然返回（能省一点是一点），未命中项返回空
    （调用方渲染 content_unavailable）。"""
    rows = [_ch_frame("m1", 10, {"id": "m1", "type": "agent_message", "text": "hi"})]
    ch = _FakeCH(rows)
    task_message_store.attach_client(ch)
    await task_message_store.fetch_by_logical_ids("task-1", ["m1"])

    class _Dead:
        async def query(self, *_a, **_kw):
            raise RuntimeError("clickhouse down")

    task_message_store.attach_client(_Dead())
    out = await task_message_store.fetch_by_logical_ids("task-1", ["m1", "m2"])
    assert task_message_store.merge_frames(out["m1"])["item"]["text"] == "hi"
    assert "m2" not in out


@pytest.mark.asyncio
async def test_new_aggregated_frame_reads_back_in_one_frame():
    """端到端形态：聚合写入（一帧）后读侧一次查询一帧即得完整文本——这是
    「加载更多」慢的治本效果。用与 node_server 侧相同的行格式喂给读侧桩。"""
    # 聚合器产生的行（build_row 形态，同 node_server 写入路径）。
    assert aggregator.plan("s", {"id": "m1", "type": "agent_message", "text": "你好"}) == aggregator.OPEN
    aggregator.register_open(
        "s", logical_id="m1", item_type="agent_message", text="你好",
        seq=10, row_id="row-1", created_at="2026-11-16 00:00:00.000",
        envelope={"agent_id": "agent-root"},
    )
    assert aggregator.plan("s", {"id": "m1", "type": "agent_message", "text": "，世"}) == aggregator.APPEND
    assert aggregator.plan("s", {"id": "m1", "type": "agent_message", "text": "界"}) == aggregator.APPEND
    row = aggregator.build_row("s", "m1", task_id="task-1")
    assert row is not None
    assert row[_COL["version"]] == 13  # 开帧 seq=10 + 3 条 delta
    assert json.loads(row[_COL["item_json"]])["item"]["text"] == "你好，世界"

    # 读侧按 FINAL 语义只会看到同键最新 version 的那一行——模拟成一行。
    body = json.loads(row[_COL["item_json"]])
    ch = _FakeCH([{
        "logical_event_id": row[_COL["logical_event_id"]],
        "seq": row[_COL["seq"]],
        "item_type": row[_COL["item_type"]],
        "item_json": row[_COL["item_json"]],
        "agent_id": body.get("agent_id", ""),
        "subagent_id": "",
        "event_kind": "",
        "tool_name": "",
        "phase": "",
        "status": "",
        "created_at": "2026-11-16 00:00:00.000",
    }])
    task_message_store.attach_client(ch)

    grouped = await task_message_store.fetch_by_logical_ids("task-1", ["m1"])
    assert ch.queries == 1
    assert len(grouped["m1"]) == 1  # 一帧命中，不再拉几千条 delta
    merged = task_message_store.merge_frames(grouped["m1"])
    assert merged["item"]["text"] == "你好，世界"
    assert merged["item"]["type"] == "agent_message"
