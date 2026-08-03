from contextlib import asynccontextmanager
from typing import Union

from anyio import Event
from loguru import logger

from coredis import Redis
# 私有模块：coredis 未导出该 Queue。升级 coredis 时需重新确认此 import 与下面的修复。
from coredis._concurrency import Queue
from coredis.pool import ConnectionPool
from coredis.typing import StringT, ValueT

import config


class _CancellationSafeQueue(Queue):
    """修复上游 ``Queue.get()`` 在等待被取消后残留失效等待者的问题。

    上游把 ``Event`` 加入 ``_getters`` 后没有异常清理；一旦 ``get()`` 因
    ``pool_timeout``（anyio ``fail_after``）或任务取消而退出，该 Event 就永久留在队列里。
    之后每次 ``put_nowait`` 都会 ``popleft()`` 一个死 Event 并 ``set()`` 它，真正在等的
    协程收不到唤醒，只能等到自己超时——即"池里明明有空闲连接，请求仍然超时"。
    死等待者随运行时间累积，故障会越来越频繁，重启才恢复。
    """

    async def get(self):
        async with self._lock:
            while self.empty():
                ev = Event()
                self._getters.append(ev)
                try:
                    await ev.wait()
                except BaseException:
                    if ev in self._getters:
                        # 尚未被唤醒：摘掉自己，避免后续 put 唤醒一个死等待者。
                        self._getters.remove(ev)
                    elif self._getters and not self.empty():
                        # 已被唤醒但我们仍要退出：把这次唤醒转交下一个等待者，不丢事件。
                        self._getters.popleft().set()
                    raise
            item = self._queue.pop()
            if self._putters and not self.full():
                self._putters.popleft().set()
            return item


class RecyclingConnectionPool(ConnectionPool):
    """修复 coredis 6.6.1 三处"连接/容量不回收"，它们都会随运行时间单调恶化。

    池容量是一个固定长度队列（``Queue(max_connections)``，预填 ``None`` 占位符），
    每次 lease 取走一个槽。以下路径只减不增，累计到 ``max_connections`` 后所有命令都
    卡在 pool acquire，直到重启进程：

    1. ``release()``：上游只在 ``connection.usable`` 时把连接放回队列，失效连接既不放回
       也不补占位符（``pool/_basic.py`` 的 ``release``）。命令超时、连接被服务端关闭、
       ``max_idle_time`` 到期都会走到这里。
    2. ``acquire()``：上游是 ``yield`` 后直接 ``release``，没有 ``try/finally``
       （``pool/_basic.py:267``）。pubsub（``patterns/pubsub.py:182``）与 pipeline 走的正是
       这个入口，异常/取消时连接既不归还池，也留在服务端——``runtime_sync`` 每 3s 重连一次
       订阅，长期就会把 Redis 的客户端数顶满。
    3. 等待队列的死等待者，见 :class:`_CancellationSafeQueue`。

    普通命令走 ``Redis._execute_command``，它自己有 ``finally: pool.release(connection)``，
    因此不受第 2 点影响，但仍受第 1、3 点影响。
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        # 与上游初始状态等价（同 maxsize、同预填 None），此时池尚未使用，替换安全。
        self._available_connections = _CancellationSafeQueue(self.max_connections)

    @asynccontextmanager
    async def acquire(self, **kwargs):
        connection = await self.get_connection(**kwargs)
        try:
            yield connection
        finally:
            self.release(connection)

    def release(self, connection) -> None:
        if connection.usable:
            super().release(connection)
            return

        self.statistics.connection_released(connection)
        connection.invalidate()
        # 该连接被 lease 时已从固定容量队列取走一个槽；失效后必须补回占位符，
        # 否则队列容量永久少 1。若发生异常重复 release，队列可能已满，此时无需再补。
        if not self._available_connections.full():
            self._available_connections.put_nowait(None)


class RedisJdbc(Redis):

    def __init__(self, *args, prefix_key=None, **kwargs):
        kwargs.pop("is_cluster", False)
        kwargs.setdefault("connect_timeout", 10)
        kwargs.setdefault("connection_pool_cls", RecyclingConnectionPool)
        self.prefix_key = prefix_key
        super().__init__(*args, **kwargs)

    def get_key(self, key) -> str:
        """
        获取key
        :param key:
        :return:
        """
        if self.prefix_key is not None:
            return f"{self.prefix_key}:{key}"
        else:
            return key

    async def list_all(self, key) -> list:
        """
        所有列表内所有的值
        :param key:
        :return:
        """
        key = self.get_key(key)
        count = await self.llen(key)
        if count == 0:
            return []
        else:
            return await self.lrange(key, 0, count)

    async def lset(self, key, values) -> list:
        """
        所有列表内所有的值
        :param key:
        :return:
        """
        key = self.get_key(key)
        return await super().lset(key, values)

    def lock(self, key):
        return super().lock(self.get_key(key))

    async def get(self, key):
        return await super().get(self.get_key(key))

    async def set(self, key, *args, **kwargs):
        return await super().set(self.get_key(key), *args, **kwargs)

    async def delete(self, *keys):
        return await super().delete([self.get_key(key) for key in keys])

    async def hgetall(self, key):
        return await super().hgetall(self.get_key(key))

    async def hget(self, key, field):
        return await super().hget(self.get_key(key), field)

    async def hset(self, key, *args, **kwargs):
        return await super().hset(self.get_key(key), *args, **kwargs)

    async def hincrby(self, key, field, amount=1):
        return await super().hincrby(self.get_key(key), field, amount)

    async def expire(self, key, seconds):
        return await super().expire(self.get_key(key), seconds)

    async def zadd(self, key, *args, **kwargs):
        return await super().zadd(self.get_key(key), *args, **kwargs)

    async def zcard(self, key):
        return await super().zcard(self.get_key(key))

    async def zrange(self, key, *args, **kwargs):
        return await super().zrange(self.get_key(key), *args, **kwargs)

    async def zremrangebyscore(self, key, *args, **kwargs):
        return await super().zremrangebyscore(self.get_key(key), *args, **kwargs)

    async def zcount(self, key, *args, **kwargs):
        return await super().zcount(self.get_key(key), *args, **kwargs)


class JdbcClient(object):

    redis: Union[None, RedisJdbc] = None

    @classmethod
    def pool_snapshot(cls) -> dict[str, int | float | str | None]:
        """返回当前 coredis 连接池快照，供超时诊断日志使用。

        coredis 6.6.1 的 ``ConnectionPool.statistics`` 是公开统计接口，提供 active / in-use；
        等待者数量尚无公开接口，故不读取 ``Queue._getters`` 等私有实现，改由上层业务
        bulkhead 的 waiting 数量辅助判断。方法必须永不抛错，避免诊断反过来影响主链路。
        """
        redis = cls.redis
        pool = getattr(redis, "connection_pool", None) if redis is not None else None
        if pool is None:
            return {"active": 0, "in_use": 0, "max": 0, "pool_timeout": None}
        try:
            stats = pool.statistics
            return {
                "active": int(stats.active_connections),
                "in_use": int(stats.in_use_connections),
                "max": int(pool.max_connections),
                "pool_timeout": getattr(pool, "timeout", None),
            }
        except Exception as exc:
            return {
                "active": 0,
                "in_use": 0,
                "max": int(getattr(pool, "max_connections", 0) or 0),
                "pool_timeout": getattr(pool, "timeout", None),
                "snapshot_error": type(exc).__name__,
            }

    @classmethod
    async def ping(cls):
        redis_config = config.Config.get_redis_config()
        cls.redis = redis = RedisJdbc(**redis_config)
        await cls.redis.connection_pool.__aenter__()
        await redis.ping()
        logger.debug(f"redis连接成功")

    @classmethod
    async def close(cls) -> None:
        """显式关闭共享 Redis 池；必须在 pubsub/后台生产者停止后调用。"""
        redis = cls.redis
        cls.redis = None
        if redis is None:
            return
        pool = getattr(redis, "connection_pool", None)
        if pool is not None:
            pool.disconnect()
            try:
                await pool.__aexit__(None, None, None)
            except RuntimeError:
                # 兼容未进入 async context 的测试 client；disconnect 已使连接失效。
                pass
        logger.debug("redis连接池已关闭")
