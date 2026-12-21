"""_FrameMapper 流式增量合并（2026-11-15）。

同一逻辑块（连续 content / 连续 reasoning）共用一个 logical id——每帧领新 id
曾把一条回复拆成几百个单字 item 落库，回放炸成几百条气泡。工具调用终结当前块。
"""
import asyncio
import os
import sys

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent_service_v2.lubricant_service import _FrameMapper  # noqa: E402


def _collect():
    frames: list[dict] = []

    async def out(frame):
        frames.append(frame)

    return frames, _FrameMapper(out)


def test_content_deltas_share_one_logical_id():
    frames, mapper = _collect()

    async def run():
        for delta in ("你好", "，世", "界"):
            await mapper({"type": "content", "text": delta})
    asyncio.run(run())

    assert len(frames) == 3
    ids = {f["item"]["id"] for f in frames}
    assert len(ids) == 1  # 同一块共用一个 id
    logical = {f["item"]["logical_event_id"] for f in frames}
    assert logical == ids
    assert "".join(f["item"]["text"] for f in frames) == "你好，世界"


def test_reasoning_then_content_switch_ids():
    async def run():
        frames, mapper = _collect()
        await mapper({"type": "reasoning", "text": "想"})
        await mapper({"type": "content", "text": "答"})
        await mapper({"type": "content", "text": "案"})
        return frames
    frames = asyncio.run(run())

    reasoning = [f for f in frames if f["item"]["type"] == "reasoning"]
    content = [f for f in frames if f["item"]["type"] == "agent_message"]
    assert len(reasoning) == 1 and len(content) == 2
    assert reasoning[0]["item"]["id"] != content[0]["item"]["id"]
    assert content[0]["item"]["id"] == content[1]["item"]["id"]


def test_tool_call_ends_the_chunk():
    async def run():
        frames, mapper = _collect()
        await mapper({"type": "content", "text": "before"})
        await mapper({"type": "tool_call", "id": "call-1", "name": "Read", "args": {}})
        await mapper({"type": "tool_result", "id": "call-1", "data": "ok"})
        await mapper({"type": "content", "text": "after"})
        return frames
    frames = asyncio.run(run())

    content = [f for f in frames if f["item"]["type"] == "agent_message"]
    assert len(content) == 2
    # 工具调用两侧的正文属于不同逻辑块。
    assert content[0]["item"]["id"] != content[1]["item"]["id"]
