"""认领核心的 Redis 原语（锁 / 冷却）与归属解析。

Redis 用 fake 实现 RedisJdbc 的前缀不对称：set/get/delete 覆写方法自动加前缀
（传裸 key），eval 原生方法（传完整 key）——这是 store.py:107-121 记录的既有
设计，锁的 token 校验释放就依赖它。
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform import device_claim_core as core  # noqa: E402


class _FakeRedis:
    """对齐 RedisJdbc 前缀不对称的最小实现。"""

    def __init__(self, prefix: str = "p:"):
        self.data: dict[str, str] = {}
        self.prefix = prefix

    def get_key(self, key: str) -> str:
        return f"{self.prefix}{key}"

    async def set(self, key, value, nx=False, ex=None):
        full = self.get_key(key)
        if nx and full in self.data:
            return None
        self.data[full] = str(value)
        return True

    async def get(self, key):
        return self.data.get(self.get_key(key))

    async def delete(self, key):
        return self.data.pop(self.get_key(key), None)

    async def eval(self, script, keys=None, args=None):
        full = keys[0]
        token = args[0]
        if self.data.get(full) == token:
            self.data.pop(full, None)
            return 1
        return 0


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(core.dc_store, "get_redis", lambda: redis)
    return redis


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


# ── 认领锁 ───────────────────────────────────────────────────────────────────


def test_lock_is_exclusive_and_token_release(fake_redis):
    t1 = _run(core.acquire_claim_lock("ios:u1"))
    assert t1  # 拿到 token
    assert _run(core.acquire_claim_lock("ios:u1")) is None  # 第二次被挡
    _run(core.release_claim_lock("ios:u1", t1))
    t2 = _run(core.acquire_claim_lock("ios:u1"))
    assert t2  # 释放后可再抢
    # 错误 token 不能释放别人的锁
    _run(core.release_claim_lock("ios:u1", "wrong-token"))
    assert _run(core.acquire_claim_lock("ios:u1")) is None


def test_lock_released_on_redis_down_proceeds(monkeypatch):
    """Redis 不可用：锁放行（"" 计划），认领本身随后 mint 会显式失败。"""
    monkeypatch.setattr(core.dc_store, "get_redis", lambda: None)
    assert _run(core.acquire_claim_lock("ios:u1")) == ""


# ── 冷却 ─────────────────────────────────────────────────────────────────────


def test_cooldown_roundtrip(fake_redis):
    assert _run(core.cooldown_active("ios:u1")) is False
    _run(core.set_cooldown("ios:u1", 300))
    assert _run(core.cooldown_active("ios:u1")) is True


def test_cooldown_and_lock_keys_dont_collide(fake_redis):
    """锁/冷却两种 key 互不串扰。"""
    _run(core.set_cooldown("ios:u1", 60))
    assert _run(core.acquire_claim_lock("ios:u1")) not in (None, "")


# ── 批量归属解析 ─────────────────────────────────────────────────────────────


def test_resolve_owner_map_follows_manager_chain(monkeypatch):
    class _Owner:
        def __init__(self, node_id, user_id):
            self.node_id = node_id
            self.user_id = user_id

    from user_platform import models_team_admin as mta

    async def fake_all():
        return [_Owner("m-1", "user-boss"), _Owner("exec-own", "user-a")]

    monkeypatch.setattr(mta.NodeOwner, "all", staticmethod(fake_all))
    nodes = [
        {"node_id": "exec-own", "role": "execution"},
        {"node_id": "exec-child", "role": "execution", "manager_node_id": "m-1"},
        {"node_id": "exec-orph", "role": "execution", "manager_node_id": "m-gone"},
        {"node_id": "m-1", "role": "management"},
    ]
    got = _run(core.resolve_owner_map(nodes))
    assert got == {"exec-own": "user-a", "exec-child": "user-boss", "m-1": "user-boss"}
