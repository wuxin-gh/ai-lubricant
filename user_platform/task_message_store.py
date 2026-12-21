"""Gateway-side access to the ClickHouse ``task_messages`` content store.

The task surface splits its storage by what the data *is*: PostgreSQL
``mc_task_events`` holds state and index (delivery status machine, ordering
``seq``, the ``logical_event_id`` join key), and ClickHouse ``task_messages``
holds the conversation content itself — one row per runtime frame for most item
types, and **one aggregated row** for a streamed text item's deltas (the node
control plane folds ``agent_message``/``reasoning`` increments into a single
frame keyed at the opening seq, version increasing; see
``node_server/task_text_aggregator.py``). See
:class:`user_platform.models_task.TaskEvent` for why the split exists.

Two processes write that table, and they deliberately share no code: the node
control plane has its own facade (``node_server/task_message_store.py`` — it
cannot import the data service, see ``node_server/shared_store.py``), and this
module is the gateway's. This one does not own a client; it borrows the already
connected :class:`~integrations.clickhouse.ClickHousePayloadClient` that
``main.py`` builds for the agent conversation store, since the rows live in the
same database.

Every function degrades instead of raising: when ClickHouse is not configured
the gateway keeps writing the content into the PostgreSQL ``payload`` column,
which is exactly how rows written before the split read, so the read path needs
no special case for a degraded install.
"""
from __future__ import annotations

import json
import time
import uuid
from collections import OrderedDict
from typing import Any

from loguru import logger

_client = None  # ClickHousePayloadClient, attached by main.py's lifespan


# ── 读侧合并结果缓存（止血：旧数据同 id 几千条 delta 帧的合并只做一次）──────
#
# 写入侧聚合（node_server/task_text_aggregator）落地后，新数据的文本逻辑项在
# ClickHouse 里只有一个聚合帧，读回即命中。存量数据仍是每 delta 一帧，合并要
# 拉全帧再拼接——这里按 (task_id, logical_event_id) 缓存合并结果（merged
# envelope 是不可变快照），同页重复请求/来回翻页直接命中，不再查 CH 也不再重
# 合并。容量 2048 项、TTL 60s：TTL 保证直播中还在增长的文本项最多滞后一分钟，
# 之后重新合并拿到最新聚合帧。
_MERGE_CACHE_MAX = 2048
_MERGE_CACHE_TTL = 60.0
_merge_cache: "OrderedDict[tuple[str, str], tuple[float, dict]]" = OrderedDict()


def _merge_cache_get(task_id: str, logical_id: str) -> dict | None:
    entry = _merge_cache.get((task_id, logical_id))
    if entry is None:
        return None
    at, envelope = entry
    if time.monotonic() - at > _MERGE_CACHE_TTL:
        try:
            del _merge_cache[(task_id, logical_id)]
        except KeyError:  # pragma: no cover
            pass
        return None
    _merge_cache.move_to_end((task_id, logical_id))
    return envelope


def _merge_cache_put(task_id: str, logical_id: str, envelope: dict) -> None:
    _merge_cache[(task_id, logical_id)] = (time.monotonic(), envelope)
    _merge_cache.move_to_end((task_id, logical_id))
    while len(_merge_cache) > _MERGE_CACHE_MAX:
        _merge_cache.popitem(last=False)


def clear_merge_cache() -> None:
    """清空合并结果缓存（测试用；进程内缓存无需运行期失效入口）。"""
    _merge_cache.clear()


def attach_client(client) -> None:
    """Borrow the connected client ``main.py`` already built. ``None`` detaches."""
    global _client
    _client = client


def is_ready() -> bool:
    return _client is not None


def now_ch() -> str:
    """ClickHouse ``DateTime64(3)`` wants ``'YYYY-MM-DD HH:MM:SS.mmm'`` in UTC."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + f".{int((time.time() % 1) * 1000):03d}"


def build_row(
    *,
    task_id: str,
    logical_event_id: str,
    seq: int,
    item_type: str,
    item: dict,
    row_id: str = "",
    agent_id: str = "",
    subagent_id: str = "",
    event_kind: str = "",
    tool_name: str = "",
    phase: str = "",
    status: str = "",
    created_at: str = "",
) -> list:
    """Assemble one ``task_messages`` row in ``TASK_MESSAGES_COLUMNS`` order.

    ``item_json`` carries the canonical envelope — the item plus the routing
    fields the read path needs — byte-compatible with what node_server writes
    (``node_server.task_message_store.build_row``) and with the legacy
    PostgreSQL ``payload`` shape, so a page can mix rows from either writer and
    from either era without the reader branching on origin.
    """
    envelope: dict[str, Any] = {
        "item": item,
        "agent_id": agent_id or "",
        "runtime_seq": int(seq or 0),
    }
    if logical_event_id:
        envelope["logical_event_id"] = logical_event_id
    if event_kind:
        envelope["event_kind"] = event_kind
    if tool_name:
        envelope["tool_name"] = tool_name
    if subagent_id:
        envelope["subagent_id"] = subagent_id
    if phase:
        envelope["phase"] = phase
    if status:
        envelope["status"] = status
    return [
        str(row_id or uuid.uuid4()),
        str(task_id),
        str(logical_event_id or ""),
        int(seq or 0),
        str(item_type or "")[:64],
        json.dumps(envelope, ensure_ascii=False, default=str),
        str(agent_id or ""),
        str(subagent_id or ""),
        str(event_kind or ""),
        str(tool_name or ""),
        str(phase or ""),
        str(status or ""),
        str(created_at or now_ch()),
        int(seq or 0),  # version = seq; a re-insert of the same frame collapses
    ]


async def insert_row(row: list) -> bool:
    """Append one frame. ``False`` means "not stored" — caller keeps the PG payload.

    Never raises: a ClickHouse hiccup must not fail the user's send. The caller
    treats ``False`` as "content stays in PostgreSQL", which is a supported
    (degraded) state, not an error.
    """
    if _client is None:
        return False
    try:
        await _client.insert_task_message_row(row)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("[task-messages] clickhouse insert failed; content stays in postgres")
        return False


async def fetch_by_logical_ids(task_id: str, logical_ids: list[str]) -> dict[str, list[dict]]:
    """Load every frame of the given logical items, grouped by ``logical_event_id``.

    The read path pages PostgreSQL (the ordered index) and then asks for the
    content of the ids on that page. Fetching *all* frames of an id — not just
    the ones whose ``seq`` fell inside the page — is what keeps a page boundary
    from splitting a tool call: the opening frame carries the title and input,
    the closing one the output, and a page that showed only the latter would
    render an untitled card. Returned frames are oldest-first per id, which is
    the order the field-level last-wins merge expects.

    性能边界（2026-11-16）：写入侧聚合落地后，文本逻辑项在 ClickHouse 里只有
    一个聚合帧（同一 ``(task_id, seq)`` 键、version 单调递增），一帧即完整文本。
    存量 delta 帧仍按全帧拉回合并（merge_frames 保留拼接逻辑，向后兼容），但
    合并结果进了进程内 LRU（见模块顶部），同 id 重复请求不再查 CH 也不再重
    合并——命中项以"单合成帧"返回，调用方 :meth:`merge_frames` 对它做一次
    O(1) 合并得到的 envelope 与缓存逐字段一致（单帧文本拼接 = 原文），调用
    契约（返回 grouped frames）不变。

    ``FINAL`` 保留且必要：聚合帧同键多 version 靠它取最新，ReplacingMergeTree
    的重复插入收敛也依赖它——这里是真正需要 FINAL 的读点。
    """
    ids = [str(x) for x in dict.fromkeys(logical_ids) if x]
    if _client is None or not ids:
        return {}
    task_key = str(task_id)
    grouped: dict[str, list[dict]] = {}
    cached: dict[str, list[dict]] = {}
    pending: list[str] = []
    for logical in ids:
        envelope = _merge_cache_get(task_key, logical)
        if envelope is None:
            pending.append(logical)
        else:
            # 缓存命中：包一层合成帧（item_json 即缓存信封），调用方 merge 一
            # 次即得原信封——单帧合并等价于不合并，契约不变。
            cached[logical] = [{
                "logical_event_id": logical,
                "item_json": json.dumps(envelope, ensure_ascii=False, default=str),
                "item_type": "",
            }]
    if pending:
        try:
            rows = await _client.query(
                "SELECT logical_event_id, seq, item_type, item_json, agent_id, subagent_id, "
                "event_kind, tool_name, phase, status, created_at "
                "FROM task_messages FINAL "
                "WHERE task_id = {task_id:String} "
                "AND logical_event_id IN {ids:Array(String)} "
                "ORDER BY seq ASC",
                {"task_id": task_key, "ids": pending},
            )
        except Exception:  # noqa: BLE001
            logger.warning("[task-messages] clickhouse read failed; falling back to postgres payload")
            # 缓存命中的部分仍然可用——CH 故障时能省一点是一点。
            return {**grouped, **cached}
        for row in rows:
            grouped.setdefault(str(row.get("logical_event_id") or ""), []).append(dict(row))
        # 合并一次并入缓存：旧数据同 id 几千条 delta 帧的拼接只付一次代价。
        for logical, frames in grouped.items():
            envelope = merge_frames(frames)
            if envelope is not None:
                _merge_cache_put(task_key, logical, envelope)
                cached[logical] = [{
                    "logical_event_id": logical,
                    "item_json": json.dumps(envelope, ensure_ascii=False, default=str),
                    "item_type": "",
                }]
    # 命中项返回合成帧、未命中项返回原始帧——调用方统一走 merge_frames，结果
    # 与"原始帧直接返回"完全一致。
    return {**grouped, **cached}


def merge_frames(frames: list[dict]) -> dict | None:
    """Fold one logical item's frames into the envelope the API returns.

    The runtime reports an item as it advances: a tool call opens with
    ``{id, type, title, input, status:'running'}`` and closes with a sparse
    ``{id, type, output, status:'done'}``. Later frames win field by field, and
    an absent or empty field never overwrites a populated one — the same
    last-wins rule the client applies in ``mergeNormalizedItem``, so live and
    replayed transcripts converge on the same item.

    ``text`` is the exception: text items (agent_message / reasoning) stream as
    incremental deltas sharing ONE logical id (lubricant mapper, 2026-11-15) —
    last-wins would leave only the final token. Frames of a text item
    concatenate in seq order instead.

    This used to happen on the *write* side, which cost a read per frame and
    erased the trail. Doing it here keeps the stored frames honest about what
    the runtime actually said and still hands the client one item per call.
    """
    if not frames:
        return None
    merged_item: dict[str, Any] = {}
    envelope: dict[str, Any] = {}
    text_parts: list[str] = []
    text_kind = ""
    for frame in frames:
        try:
            parsed = json.loads(frame.get("item_json") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        for key, value in parsed.items():
            if key == "item":
                continue
            if value is None or (isinstance(value, str) and not value):
                continue
            envelope[key] = value
        item = parsed.get("item")
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            if key == "text":
                # Text concatenates across frames of the same logical id (see
                # docstring); other fields keep last-wins.
                kind = str(frame.get("item_type") or item.get("type") or "")
                if kind in ("agent_message", "reasoning"):
                    text_kind = kind
                    text_parts.append(str(value))
                    continue
            if value is None or (isinstance(value, str) and not value):
                continue
            merged_item[key] = value
    if text_parts:
        merged_item["text"] = "".join(text_parts)
        if text_kind:
            merged_item.setdefault("type", text_kind)
    if not merged_item and not envelope:
        return None
    envelope["item"] = merged_item
    envelope.setdefault("agent_id", "")
    return envelope
