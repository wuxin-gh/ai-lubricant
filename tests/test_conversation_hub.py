"""conversation_hub：进程内会话事件扇出。

覆盖：多订阅者同序列、慢消费者丢弃不阻塞生产者、退订清理、进程重启即空。
"""
from __future__ import annotations

import asyncio

import pytest

from agent import conversation_hub


@pytest.fixture(autouse=True)
def _clean():
    conversation_hub.reset()
    yield
    conversation_hub.reset()


@pytest.mark.asyncio
async def test_publish_fans_out_to_all_subscribers():
    a = conversation_hub.subscribe("c1")
    b = conversation_hub.subscribe("c1")
    other = conversation_hub.subscribe("c2")

    await conversation_hub.publish("c1", {"type": "content", "text": "hi"})

    assert await a.get() == {"type": "content", "text": "hi"}
    assert await b.get() == {"type": "content", "text": "hi"}
    assert other.empty()
    assert conversation_hub.watcher_count("c1") == 2
    assert conversation_hub.is_watching("c1")


@pytest.mark.asyncio
async def test_unsubscribe_removes_watcher():
    a = conversation_hub.subscribe("c1")
    conversation_hub.unsubscribe("c1", a)
    assert not conversation_hub.is_watching("c1")
    # 退订后 publish 不报错、不投递
    await conversation_hub.publish("c1", {"type": "content"})
    assert a.empty()


@pytest.mark.asyncio
async def test_slow_subscriber_is_dropped_without_blocking():
    """慢消费者满队即丢：publish 永不阻塞，agent 主循环不受假死客户端拖累。

    快的持续取走 → 一个不丢；慢的从不取 → 队列满后被摘除，但 publish 照常返回。
    """
    slow = conversation_hub.subscribe("c1")
    fast = conversation_hub.subscribe("c1")
    total = conversation_hub._QUEUE_SIZE + 5
    got = []
    for i in range(total):
        await conversation_hub.publish("c1", {"type": "content", "text": str(i)})
        got.append((await fast.get())["text"])

    assert got == [str(i) for i in range(total)], "持续消费的订阅者不该丢任何事件"
    assert conversation_hub.watcher_count("c1") == 1, "满队的订阅者已被摘除"
    assert slow.qsize() == conversation_hub._QUEUE_SIZE, "被摘除时队列里就是满的那么多"


@pytest.mark.asyncio
async def test_publish_to_empty_conversation_is_noop():
    await conversation_hub.publish("nobody", {"type": "content"})


@pytest.mark.asyncio
async def test_events_response_snapshot_first_then_live_until_end(monkeypatch):
    """GET /agent/conversations/{id}/events 的 SSE 生成器契约：首帧快照、随后增量、
    end 收口后流关闭。断言快照内容来自 conversation_store.get_messages，事件
    序列与 hub 发布顺序一致，end 之后生成器 StopAsyncIteration。"""
    import json as _json
    from agent import api as agent_api

    conversation_hub.reset()

    async def fake_get_messages(conv_id):
        return [
            {"id": 1, "role": "user", "content": "hi"},
            {"id": 2, "role": "assistant", "content": "", "status": "streaming"},
        ]

    monkeypatch.setattr(agent_api.conversation_store, "get_messages", fake_get_messages)

    resp = agent_api._conversation_events_response("c1")
    agen = resp.body_iterator

    first = await agen.__anext__()
    snap = _json.loads(first[len("data: "):])
    assert snap["type"] == "snapshot"
    assert [m["id"] for m in snap["messages"]] == [1, 2]

    await conversation_hub.publish("c1", {"type": "content", "text": "x", "message_id": 2, "offset": 0})
    await conversation_hub.publish("c1", {"type": "end"})

    content_frame = await asyncio.wait_for(agen.__anext__(), 2)
    ev = _json.loads(content_frame[len("data: "):])
    assert ev["type"] == "content" and ev["text"] == "x"

    end_frame = await asyncio.wait_for(agen.__anext__(), 2)
    end_ev = _json.loads(end_frame[len("data: "):])
    assert end_ev["type"] == "end"

    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()

    conversation_hub.reset()
