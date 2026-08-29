import asyncio
from rd import RedisJdbc

async def main():
    redis = RedisJdbc(host="127.0.0.1", port=6379, max_connections=500,
                      prefix_key="t", connect_timeout=10, pool_timeout=30)
    pool = redis.connection_pool

    inflight = 0
    peak = 0
    constructs = 0

    class FakeConn:
        usable = True
        reusable = True
        def invalidate(self): pass

    async def fake_construct():
        nonlocal inflight, peak, constructs
        constructs += 1
        inflight += 1
        peak = max(peak, inflight)
        try:
            await asyncio.sleep(0.05)   # 模拟 TCP 握手耗时
            return FakeConn()
        finally:
            inflight -= 1

    class TG:
        async def start(self, *a, **k):
            return None

    pool._construct_connection = fake_construct
    type(pool).task_group = property(lambda self: TG())

    # 冷池 + 200 并发请求同时到达
    await asyncio.gather(*[pool.get_connection() for _ in range(200)])
    print(f"constructs={constructs} peak_concurrent_connects={peak}")
    print(f"available={len(pool._available_connections)} in_use={pool.statistics.in_use_connections}")

asyncio.run(main())
