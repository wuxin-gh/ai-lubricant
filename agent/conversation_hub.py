"""进程内对话事件扇出（任务侧 ``follow_session_events`` 的进程内等价物）。

聊天侧把「发送」与「订阅」拆开后，一轮 agent 运行产生的事件不再只进发起方那条
HTTP 响应的单消费者队列，而是广播给**当前订阅该会话的全部连接**——发起方与旁观方
（同浏览器其它标签页、Web 控制台、手机）消费同一条序列。

设计约束（有意为之）：

- **只存连接，不存事件**。``_watchers`` 是进程内存里的一张 ``conv_id → set[q]``，
  不是数据库表，也没有环形缓冲/seq 重放。断线的客户端自己重连 + REST 拉一次历史
  （``get_messages``，权威在 ClickHouse）再重新订阅，服务端不替任何客户端补数据。
- **绝不阻塞生产者**。``publish`` 跑在 agent 的事件回调里，只做 ``put_nowait``；
  慢消费者满队即丢（由 ``checkpoint`` 的落库兜底，重连时回读）——一个假死的手机
  不可能把 agent 主循环冻在半路。
- **进程重启即空**。客户端重连重拉，无需任何服务端恢复逻辑。
"""
from __future__ import annotations

import asyncio

from loguru import logger

# 每个订阅者队列的容量。够覆盖一次快照后的增量突发；满了宁可丢也不阻塞 agent。
_QUEUE_SIZE = 256

# conv_id -> 该会话当前的订阅者队列
_watchers: dict[str, set[asyncio.Queue]] = {}


def subscribe(conv_id: str) -> asyncio.Queue:
    """登记一个订阅者，返回它专属的出站队列。

    调用方负责在连接结束时 ``unsubscribe``——本模块不追踪谁还活着，
    谁断开谁清理（与「服务端不擦屁股」同一条边界）。
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_SIZE)
    _watchers.setdefault(conv_id, set()).add(queue)
    return queue


def unsubscribe(conv_id: str, queue: asyncio.Queue) -> None:
    subs = _watchers.get(conv_id)
    if subs is None:
        return
    subs.discard(queue)
    if not subs:
        _watchers.pop(conv_id, None)


async def publish(conv_id: str, event: dict) -> None:
    """把一个事件投递给该会话的全部订阅者。非阻塞：满队即丢该订阅者。

    同时转发给统一实时网关（``agent/realtime``，channel="agent"）：WS 订阅者
    与这里的 SSE 订阅者消费的是**同一条业务序列**，不是两条独立流。转发在
    本模块做而不是 15 个生产点各加一行——一处一行（方案 §10-2）。
    """
    from agent import realtime

    await realtime.publish("agent", conv_id, event)

    subs = _watchers.get(conv_id)
    if not subs:
        return
    for queue in tuple(subs):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            # 慢消费者：丢弃这条，让它重连时 REST 重拉。绝不 await，绝不阻塞 agent。
            logger.debug("[conversation_hub] subscriber lagged, dropping event conv={}", conv_id)
            subs.discard(queue)
        except Exception:  # noqa: BLE001 — 扇出失败不能影响 agent 运行
            subs.discard(queue)


def watcher_count(conv_id: str) -> int:
    """当前订阅该会话的连接数（诊断/测试用）。"""
    return len(_watchers.get(conv_id) or ())


def is_watching(conv_id: str) -> bool:
    """是否还有任何连接在看（测试与「是否需要广播」的快速判断用）。"""
    return bool(_watchers.get(conv_id))


def reset() -> None:
    """仅测试用：清空全部订阅。"""
    _watchers.clear()


__all__ = ["subscribe", "unsubscribe", "publish", "watcher_count", "is_watching", "reset"]
