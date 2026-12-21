"""跨进程账号锁（providers/dist_lock.py）契约。

锁是「同一账号的换票在集群内串行」的唯一保障：进程内 singleflight 在拆分部署
（main + 4 gateway worker + scheduler）下互相看不见，单次有效 refresh_token 会被
并发消耗。这里用假 Redis 验证 acquire/释放/降级三条语义。
"""
import asyncio

import pytest

import providers.dist_lock as dist_lock


class _FakeRedis:
    """够用的假 Redis：set(nx) / eval(del|pexpire)，键按 get_key 加前缀。"""

    def __init__(self):
        self.data: dict[str, str] = {}

    def get_key(self, key):
        return f"pfx:{key}"

    async def set(self, key, value, ex=None, nx=False):
        key = self.get_key(key)
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def eval(self, script, numkeys, key, *args):
        if "del" in script:
            if self.data.get(key) == args[0]:
                self.data.pop(key, None)
                return 1
            return 0
        if "pexpire" in script:
            return 1 if self.data.get(key) == args[0] else 0
        return 0


def _run(coro):
    return asyncio.run(coro)


def test_second_acquire_is_busy_until_release(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(dist_lock, "_redis", lambda: fake)

    async def scenario():
        first = await dist_lock.acquire("lock:refresh:prov:u", ttl=30, wait=0)
        assert first is not None and not first["degraded"]
        # 第二个调用方（模拟另一进程）在 wait 窗口内拿不到锁
        assert await dist_lock.acquire("lock:refresh:prov:u", ttl=30, wait=0.05) is None
        await dist_lock.release(first)
        third = await dist_lock.acquire("lock:refresh:prov:u", ttl=30, wait=0)
        assert third is not None and not third["degraded"]
        await dist_lock.release(third)

    _run(scenario())


def test_release_with_foreign_token_keeps_lock(monkeypatch):
    """锁里存的不是自己的 token（已被 TTL 过期后别人拿到）→ 释放不能误删。"""
    fake = _FakeRedis()
    monkeypatch.setattr(dist_lock, "_redis", lambda: fake)

    async def scenario():
        fake.data["pfx:lock:refresh:prov:u"] = "someone-else"
        await dist_lock.release({"key": "lock:refresh:prov:u", "token": "mine", "degraded": False, "renew": None})
        assert fake.data["pfx:lock:refresh:prov:u"] == "someone-else"

    _run(scenario())


def test_redis_unavailable_degrades_to_pass_through(monkeypatch):
    """Redis 不可用 → degraded 句柄（直通），刷新动作不因锁不可用而失败。"""
    monkeypatch.setattr(dist_lock, "_redis", lambda: None)

    async def scenario():
        handle = await dist_lock.acquire("lock:refresh:prov:u", ttl=30, wait=0)
        assert handle is not None and handle["degraded"] is True
        await dist_lock.release(handle)  # 幂等，无副作用

    _run(scenario())
