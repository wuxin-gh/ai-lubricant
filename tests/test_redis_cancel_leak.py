"""coredis 6.6.1 连接池容量/等待者回收回归测试（不依赖真实 Redis）。"""
import asyncio

import pytest

from rd import RecyclingConnectionPool, RedisJdbc, _CancellationSafeQueue


class _FakeConnection:
    def __init__(self, *, usable: bool):
        self.usable = usable
        self.invalidated = False

    def invalidate(self):
        self.invalidated = True
        self.usable = False


@pytest.mark.asyncio
async def test_cancelled_pool_waiter_is_removed():
    """等待连接时被取消，Event 不得残留在 _getters 里吞掉后续唤醒。"""
    queue = _CancellationSafeQueue(1)
    assert queue.get_nowait() is None  # 取走初始容量槽，让后续 get 进入等待

    waiter = asyncio.create_task(queue.get())
    for _ in range(50):
        if queue._getters:
            break
        await asyncio.sleep(0)
    assert len(queue._getters) == 1

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert len(queue._getters) == 0
    queue.put_nowait(None)
    assert queue.get_nowait() is None


def test_unusable_connection_restores_capacity_slot():
    """失效连接 release 后必须补回 None 槽，池容量不能永久减少。"""
    redis = RedisJdbc(
        host="127.0.0.1", port=6379, max_connections=2,
        prefix_key="test", connect_timeout=1, pool_timeout=1,
    )
    pool = redis.connection_pool
    assert isinstance(pool, RecyclingConnectionPool)
    assert len(pool._available_connections) == 2

    assert pool._available_connections.get_nowait() is None
    connection = _FakeConnection(usable=False)
    pool.statistics.connection_leased(connection)
    pool.release(connection)

    assert connection.invalidated is True
    assert pool.statistics.in_use_connections == 0
    assert len(pool._available_connections) == 2


@pytest.mark.asyncio
async def test_acquire_releases_connection_when_body_is_cancelled(monkeypatch):
    """pubsub/pipeline 的 acquire 块被取消时也必须执行 release。"""
    redis = RedisJdbc(
        host="127.0.0.1", port=6379, max_connections=1,
        prefix_key="test", connect_timeout=1, pool_timeout=1,
    )
    pool = redis.connection_pool
    connection = _FakeConnection(usable=True)
    released = []

    async def fake_get_connection(**_kwargs):
        return connection

    def fake_release(conn):
        released.append(conn)

    monkeypatch.setattr(pool, "get_connection", fake_get_connection)
    monkeypatch.setattr(pool, "release", fake_release)

    entered = asyncio.Event()

    async def use_connection():
        async with pool.acquire():
            entered.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(use_connection())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert released == [connection]
