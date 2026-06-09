"""Storage backends for runtime limit counters."""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timedelta, timezone


class RedisLimitBackend:
    """Small Redis helper for sliding counters and expiring concurrency leases."""

    @staticmethod
    def redis():
        try:
            from rd import JdbcClient
            return JdbcClient.redis
        except Exception:
            return None

    @classmethod
    async def count_events(cls, key: str, window_seconds: int) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:events:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            return int(await redis.zcard(redis_key) or 0)
        except Exception:
            return None

    @classmethod
    async def record_event(cls, key: str, window_seconds: int, amount: int = 1) -> None:
        redis = cls.redis()
        if redis is None:
            return
        redis_key = f"limit:events:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            await redis.zadd(redis_key, {f"{now}:{amount}:{random.random()}": now})
            await redis.expire(redis_key, window_seconds + 60)
        except Exception:
            pass

    @classmethod
    async def try_record_event(cls, key: str, window_seconds: int, limit: int, amount: int = 1) -> bool | None:
        if limit <= 0:
            await cls.record_event(key, window_seconds, amount)
            return True
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:events:{key}"
        now = time.time()
        member = f"{now}:{amount}:{random.random()}"
        script = """
        redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - ARGV[2])
        local count = redis.call('ZCARD', KEYS[1])
        if count >= tonumber(ARGV[3]) then
            return 0
        end
        redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
        redis.call('EXPIRE', KEYS[1], ARGV[2] + 60)
        return 1
        """
        try:
            result = await redis.eval(script, 1, redis_key, now, window_seconds, limit, member)
            return bool(int(result))
        except Exception:
            return None

    @classmethod
    async def sum_events(cls, key: str, window_seconds: int) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:events:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            members = await redis.zrange(redis_key, 0, -1)
            total = 0
            for member in members or []:
                if isinstance(member, bytes):
                    member = member.decode("utf-8")
                parts = str(member).split(":")
                if len(parts) >= 2:
                    try:
                        total += int(parts[1])
                    except ValueError:
                        pass
            return total
        except Exception:
            return None

    @classmethod
    async def acquire_concurrency(cls, key: str, limit: int, lease_id: str, ttl_seconds: int = 3600) -> bool | None:
        if limit <= 0:
            return True
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:concurrency:{key}"
        now = time.time()
        script = """
        redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
        local count = redis.call('ZCARD', KEYS[1])
        if count >= tonumber(ARGV[2]) then
            return 0
        end
        redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
        redis.call('EXPIRE', KEYS[1], ARGV[5])
        return 1
        """
        try:
            result = await redis.eval(
                script,
                1,
                redis_key,
                now,
                limit,
                now + ttl_seconds,
                lease_id,
                ttl_seconds + 60,
            )
            return bool(int(result))
        except Exception:
            return None

    @classmethod
    async def release_concurrency(cls, key: str, lease_id: str) -> None:
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.zrem(f"limit:concurrency:{key}", lease_id)
        except Exception:
            pass

    @classmethod
    async def concurrency_used(cls, key: str) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:concurrency:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now)
            return int(await redis.zcard(redis_key) or 0)
        except Exception:
            return None

    @classmethod
    async def set_account_cooldown(cls, provider: str, username: str, seconds: int, reason: str = "") -> None:
        """记账号限频冷却到 Redis，TTL 即剩余冷却时间，重启可恢复。"""
        redis = cls.redis()
        if redis is None or seconds <= 0:
            return
        try:
            until = int(time.time() + seconds)
            await redis.set(
                f"limit:cooldown:{provider}:{username}",
                json.dumps({"until": until, "reason": reason or ""}, ensure_ascii=False),
                ex=seconds,
            )
        except Exception:
            pass

    @classmethod
    async def get_account_cooldown_info(cls, provider: str, username: str) -> dict | None:
        """读取账号冷却信息；兼容旧版只保存时间戳的 Redis 值。"""
        redis = cls.redis()
        if redis is None:
            return None
        try:
            raw = await redis.get(f"limit:cooldown:{provider}:{username}")
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            ttl = await redis.ttl(f"limit:cooldown:{provider}:{username}")
            if isinstance(raw, str) and raw.strip().startswith("{"):
                data = json.loads(raw)
                until = float(data.get("until") or 0)
                reason = str(data.get("reason") or "")
            else:
                until = float(raw)
                reason = ""
            remaining = int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else max(0, int(until - time.time()))
            if remaining <= 0:
                return None
            return {"until": until, "remaining": remaining, "reason": reason}
        except Exception:
            return None

    @classmethod
    async def get_account_cooldown_until(cls, provider: str, username: str) -> float | None:
        """读取账号冷却到期时间戳；不在冷却中返回 None。"""
        info = await cls.get_account_cooldown_info(provider, username)
        return float(info["until"]) if info else None

    @classmethod
    async def clear_account_cooldown(cls, provider: str, username: str) -> None:
        """清除账号冷却状态（解冻）。"""
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.delete(f"limit:cooldown:{provider}:{username}")
        except Exception:
            pass

    @classmethod
    async def get_account_cooldown_remaining(cls, provider: str, username: str) -> int:
        """直接以 Redis TTL 作为剩余冷却秒数；非冷却或无 Redis 返回 0。"""
        info = await cls.get_account_cooldown_info(provider, username)
        return int(info["remaining"]) if info else 0

    @staticmethod
    def calendar_window_id(calendar: str, now: datetime | None = None) -> tuple[str, int]:
        now = now or datetime.now(timezone.utc)
        if calendar == "week":
            year, week, _ = now.isocalendar()
            start = datetime.fromisocalendar(year, week, 1).replace(tzinfo=timezone.utc)
            end = start + timedelta(days=7)
            return f"{year}-W{week:02d}", int((end - now).total_seconds()) + 3600
        if calendar == "month":
            start_next = datetime(now.year + (1 if now.month == 12 else 0), 1 if now.month == 12 else now.month + 1, 1, tzinfo=timezone.utc)
            return f"{now.year}-{now.month:02d}", int((start_next - now).total_seconds()) + 3600
        end = datetime(now.year, now.month, now.day, tzinfo=timezone.utc) + timedelta(days=1)
        return now.strftime("%Y-%m-%d"), int((end - now).total_seconds()) + 3600

    @classmethod
    async def get_calendar_count(cls, key: str, calendar: str) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        window_id, _ = cls.calendar_window_id(calendar)
        try:
            value = await redis.get(f"limit:counter:{key}:{calendar}:{window_id}")
            return int(value or 0)
        except Exception:
            return None

    @classmethod
    async def incr_calendar_count(cls, key: str, calendar: str, amount: int = 1) -> None:
        redis = cls.redis()
        if redis is None or amount <= 0:
            return
        window_id, ttl = cls.calendar_window_id(calendar)
        redis_key = f"limit:counter:{key}:{calendar}:{window_id}"
        try:
            await redis.incrby(redis_key, amount)
            await redis.expire(redis_key, ttl)
        except Exception:
            pass

    @classmethod
    async def set_snapshot(cls, key: str, payload: dict, ttl_seconds: int = 86400) -> None:
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.set(f"limit:snapshot:{key}", json.dumps(payload, ensure_ascii=False), ex=ttl_seconds)
        except Exception:
            pass

    @classmethod
    async def get_snapshot(cls, key: str) -> dict | None:
        redis = cls.redis()
        if redis is None:
            return None
        try:
            raw = await redis.get(f"limit:snapshot:{key}")
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return json.loads(raw)
        except Exception:
            return None
