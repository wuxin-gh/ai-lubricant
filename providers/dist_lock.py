"""跨进程账号互斥锁（Redis）。

为什么需要
----------
``providers/singleflight.py`` 是**进程内**单飞（它自己的注释写的是「main.py 单
uvicorn worker」）。但生产是拆分部署：main + llm-gateway(4 worker) + llm-scheduler，
同一账号的换票可能同时发生在三个进程里——进程内的 Future 互相看不见，单次有效的
refresh_token 会被并发消耗（烧号）。

本模块只做一件事：同一 (provider, username) 同一时刻只允许一个「换票类」动作执行。
- 获取：``SET key token NX EX ttl``，默认 ttl=120s。
- 续期：持有期间每 ttl/3（默认 40s）续一次，所以 **TTL 不是「能占多久」，而是
  「持有者崩了之后多久自动解锁」**——正常跑的动作靠续期一直有效。
- 硬上限 ``max_hold``（默认 600s）：续期最多续到这么久就停，防一个卡死的刷新
  进程无限续期把账号锁死；到点后 key 自然过期、锁可被其它进程拿到（记 warning）。
- 释放：Lua 比对 token 再 DEL，避免误删别的持有者的锁。
- 降级：Redis 不可用时直通（返回 degraded 句柄）并告警——刷新动作不能因为锁不可用
  就整体失败，与库内其它 best-effort 组件同口径。

调用方拿到 ``None`` 表示等待超时（别人正在换票）：定时/队列路径跳过本轮，手动端点
返回 409，都不重复打上游。
"""
from __future__ import annotations

import asyncio
import time
import uuid

from loguru import logger

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""


def account_lock_key(provider: str, username: str, family: str = "refresh") -> str:
    """账号级锁 key；family 预留（refresh/checkin/quota），换票类统一用 refresh。"""
    return f"lock:{family}:{provider}:{username}"


def _redis():
    try:
        from rd import JdbcClient
        return JdbcClient.redis
    except Exception:  # noqa: BLE001 — 未初始化/导入失败都按不可用处理
        return None


def _full_key(redis, key: str) -> str:
    getter = getattr(redis, "get_key", None)
    return getter(key) if callable(getter) else key


async def _renew_loop(redis, key: str, token: str, ttl: float, max_hold: float) -> None:
    interval = max(5.0, float(ttl) / 3.0)
    deadline = time.monotonic() + max(0.0, float(max_hold))
    while True:
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return
        if time.monotonic() >= deadline:
            logger.warning(
                "[dist-lock] {} 持有超过 max_hold={}s，停止续期（key 到期后其它进程可重新获取）",
                key, int(max_hold),
            )
            return
        try:
            await redis.eval(_RENEW_LUA, 1, _full_key(redis, key), token, int(float(ttl) * 1000))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 续期失败交给 TTL 兜底
            logger.warning("[dist-lock] 续期失败 key={} err={}", key, exc)
            return


async def acquire(key: str, *, ttl: float = 120.0, wait: float = 0.0,
                max_hold: float = 600.0):
    """尝试获取锁。返回句柄（dict）或 None（等待 wait 秒仍被占用）。

    TTL 只管「持有者崩溃后多久自动解锁」（默认 120s），持有期间靠续期维持；
    续期最多续到 max_hold（默认 600s），防卡死进程无限占锁。
    句柄字段：key / token / degraded / renew（续期 task）。Redis 不可用时返回
    degraded 句柄（直通，不互斥），保证刷新动作本身不受锁服务影响。
    """
    redis = _redis()
    if redis is None:
        logger.warning("[dist-lock] Redis 不可用，{} 退化为直通（不互斥）", key)
        return {"key": key, "token": "", "degraded": True, "renew": None}
    token = uuid.uuid4().hex
    deadline = time.monotonic() + max(0.0, float(wait))
    while True:
        try:
            ok = await redis.set(key, token, ex=max(1, int(ttl)), nx=True)
        except Exception as exc:  # noqa: BLE001 — 锁服务异常不阻断业务
            logger.warning("[dist-lock] 获取失败 key={} err={}（退化为直通）", key, exc)
            return {"key": key, "token": "", "degraded": True, "renew": None}
        if ok:
            handle = {"key": key, "token": token, "degraded": False, "renew": None}
            handle["renew"] = asyncio.create_task(
                _renew_loop(redis, key, token, ttl, max_hold)
            )
            return handle
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(0.1, remaining))


async def release(handle) -> None:
    """释放锁（幂等）。degraded 句柄无副作用。"""
    if not handle or handle.get("degraded") or not handle.get("token"):
        return
    task = handle.get("renew")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass
    redis = _redis()
    if redis is None:
        return
    try:
        await redis.eval(_RELEASE_LUA, 1, _full_key(redis, handle["key"]), handle["token"])
    except Exception as exc:  # noqa: BLE001 — 释放失败由 TTL 兜底
        logger.warning("[dist-lock] 释放失败 key={} err={}", handle.get("key"), exc)


async def acquire_account_lock(provider: str, username: str, *, ttl: float = 120.0,
                               wait: float = 0.0, family: str = "refresh",
                               max_hold: float = 600.0):
    """账号级锁的便捷入口；username 为空时直接返回 degraded 句柄（没有可锁的对象）。"""
    if not username:
        return {"key": "", "token": "", "degraded": True, "renew": None}
    return await acquire(account_lock_key(provider, username, family),
                         ttl=ttl, wait=wait, max_hold=max_hold)


async def release_account_lock(handle) -> None:
    await release(handle)
