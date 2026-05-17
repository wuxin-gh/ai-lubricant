"""限额追踪抽象层"""
import asyncio
import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Callable


class QuotaTracker(ABC):
    @abstractmethod
    async def check(self, model_id: str = None, tokens: int = 0) -> bool: ...
    @abstractmethod
    async def record(self, model_id: str = None, tokens: int = 0) -> None: ...


class CountQuota(QuotaTracker):
    """ModelScope 每日次数 + 每模型子限制，通过 Redis 缓存并用内存降级。"""

    def __init__(
        self,
        daily_limit=2000,
        per_model_limit=500,
        provider_name: str = "modelscope",
        username: str = "",
        redis_getter: Callable | None = None,
    ):
        self.daily_limit = daily_limit
        self.daily_remaining = daily_limit
        self.per_model_limit = per_model_limit
        self.model_remaining = {}
        self.provider_name = provider_name
        self.username = username
        self.redis_getter = redis_getter
        self.quota_source = "memory"
        self.quota_updated_at = 0
        self.redis_available = False
        self._lock = asyncio.Lock()

    def _redis(self):
        if not self.redis_getter:
            return None
        try:
            return self.redis_getter()
        except Exception:
            return None

    @staticmethod
    def _date_str() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    @staticmethod
    def _ttl_seconds() -> int:
        now = datetime.now()
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
        return max(3600, int((tomorrow - now).total_seconds()) + 3600)

    def _daily_key(self) -> str:
        return f"quota:{self.provider_name}:{self.username}:daily:{self._date_str()}"

    def _model_key(self, model_id: str) -> str:
        return f"quota:{self.provider_name}:{self.username}:model:{model_id}:{self._date_str()}"

    def _models_key(self) -> str:
        return f"quota:{self.provider_name}:{self.username}:models:{self._date_str()}"

    @staticmethod
    def _decode(value):
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return value

    @classmethod
    def _to_int(cls, value, default: int | None = None) -> int | None:
        value = cls._decode(value)
        if value is None:
            return default
        try:
            return int(value)
        except (ValueError, TypeError):
            return default

    @classmethod
    def _decode_hash(cls, data: dict | None) -> dict:
        result = {}
        for k, v in (data or {}).items():
            result[str(cls._decode(k))] = cls._decode(v)
        return result

    async def _hset(self, redis, key: str, mapping: dict):
        try:
            await redis.hset(key, mapping=mapping)
        except TypeError:
            for field, value in mapping.items():
                await redis.hset(key, field, value)
        await redis.expire(key, self._ttl_seconds())

    async def _read_hash(self, redis, key: str) -> dict:
        return self._decode_hash(await redis.hgetall(key))

    def _mark_redis_error(self):
        self.redis_available = False
        self.quota_source = "memory_fallback"

    async def _ensure_daily(self, redis) -> dict:
        data = await self._read_hash(redis, self._daily_key())
        if not data:
            data = {
                "limit": self.daily_limit,
                "remaining": self.daily_remaining,
                "used": max(0, self.daily_limit - self.daily_remaining),
                "updated_at": int(time.time()),
                "source": "default",
            }
            await self._hset(redis, self._daily_key(), data)
        return data

    async def _ensure_model(self, redis, model_id: str) -> dict:
        key = self._model_key(model_id)
        data = await self._read_hash(redis, key)
        if not data:
            remaining = self.model_remaining.get(model_id, self.per_model_limit)
            data = {
                "limit": self.per_model_limit,
                "remaining": remaining,
                "used": max(0, self.per_model_limit - remaining),
                "updated_at": int(time.time()),
                "source": "default",
            }
            await self._hset(redis, key, data)
        await self._hset(redis, self._models_key(), {model_id: self._to_int(data.get("remaining"), self.per_model_limit)})
        return data

    async def check(self, model_id=None, tokens=0) -> bool:
        redis = self._redis()
        if redis is None:
            return self.daily_remaining > 0 and (not model_id or self.model_remaining.get(model_id, self.per_model_limit) > 0)

        try:
            daily = await self._ensure_daily(redis)
            daily_remaining = self._to_int(daily.get("remaining"), self.daily_limit)
            self.daily_remaining = daily_remaining
            self.daily_limit = self._to_int(daily.get("limit"), self.daily_limit)
            if daily_remaining <= 0:
                self.redis_available = True
                self.quota_source = daily.get("source") or "redis"
                return False

            if model_id:
                model = await self._ensure_model(redis, model_id)
                model_remaining = self._to_int(model.get("remaining"), self.per_model_limit)
                self.model_remaining[model_id] = model_remaining
                if model_remaining <= 0:
                    self.redis_available = True
                    self.quota_source = model.get("source") or "redis"
                    return False

            self.redis_available = True
            self.quota_source = daily.get("source") or "redis"
            return True
        except Exception:
            self._mark_redis_error()
            return self.daily_remaining > 0 and (not model_id or self.model_remaining.get(model_id, self.per_model_limit) > 0)

    async def record(self, model_id=None, tokens=0) -> None:
        async with self._lock:
            self.daily_remaining -= 1
            if model_id:
                if model_id not in self.model_remaining:
                    self.model_remaining[model_id] = self.per_model_limit
                self.model_remaining[model_id] -= 1

            redis = self._redis()
            if redis is None:
                self.quota_source = "memory"
                self.quota_updated_at = int(time.time())
                return

            try:
                now = int(time.time())
                daily_key = self._daily_key()
                daily = await self._ensure_daily(redis)
                daily_limit = self._to_int(daily.get("limit"), self.daily_limit)
                daily_remaining = max(0, self._to_int(daily.get("remaining"), daily_limit) - 1)
                await self._hset(redis, daily_key, {
                    "limit": daily_limit,
                    "remaining": daily_remaining,
                    "used": max(0, daily_limit - daily_remaining),
                    "updated_at": now,
                    "source": "local_record",
                })
                self.daily_limit = daily_limit
                self.daily_remaining = daily_remaining

                if model_id:
                    model_key = self._model_key(model_id)
                    model = await self._ensure_model(redis, model_id)
                    model_limit = self._to_int(model.get("limit"), self.per_model_limit)
                    model_remaining = max(0, self._to_int(model.get("remaining"), model_limit) - 1)
                    await self._hset(redis, model_key, {
                        "limit": model_limit,
                        "remaining": model_remaining,
                        "used": max(0, model_limit - model_remaining),
                        "updated_at": now,
                        "source": "local_record",
                    })
                    await self._hset(redis, self._models_key(), {model_id: model_remaining})
                    self.model_remaining[model_id] = model_remaining

                self.redis_available = True
                self.quota_source = "redis"
                self.quota_updated_at = now
            except Exception:
                self._mark_redis_error()
                self.quota_updated_at = int(time.time())

    async def update_from_headers(self, headers: dict, model_id: str | None = None) -> None:
        headers_lower = {str(k).lower(): v for k, v in headers.items()}
        remaining = headers_lower.get("x-ratelimit-remaining") or headers_lower.get("modelscope-ratelimit-requests-remaining")
        limit = headers_lower.get("x-ratelimit-limit") or headers_lower.get("modelscope-ratelimit-requests-limit")
        model_remaining = headers_lower.get("modelscope-ratelimit-model-requests-remaining")
        model_limit = headers_lower.get("modelscope-ratelimit-model-requests-limit")

        daily_remaining = self._to_int(remaining)
        daily_limit = self._to_int(limit)
        per_model_remaining = self._to_int(model_remaining)
        per_model_limit = self._to_int(model_limit)
        now = int(time.time())

        if daily_limit is not None:
            self.daily_limit = daily_limit
        if daily_remaining is not None:
            self.daily_remaining = daily_remaining
        if per_model_limit is not None:
            self.per_model_limit = per_model_limit
        if model_id and per_model_remaining is not None:
            self.model_remaining[model_id] = per_model_remaining

        redis = self._redis()
        if redis is None:
            self.quota_source = "memory"
            self.quota_updated_at = now
            return

        try:
            if daily_remaining is not None or daily_limit is not None:
                existing = await self._ensure_daily(redis)
                final_limit = daily_limit if daily_limit is not None else self._to_int(existing.get("limit"), self.daily_limit)
                final_remaining = daily_remaining if daily_remaining is not None else self._to_int(existing.get("remaining"), final_limit)
                await self._hset(redis, self._daily_key(), {
                    "limit": final_limit,
                    "remaining": final_remaining,
                    "used": max(0, final_limit - final_remaining),
                    "updated_at": now,
                    "source": "headers",
                })

            if model_id and (per_model_remaining is not None or per_model_limit is not None):
                existing = await self._ensure_model(redis, model_id)
                final_limit = per_model_limit if per_model_limit is not None else self._to_int(existing.get("limit"), self.per_model_limit)
                final_remaining = per_model_remaining if per_model_remaining is not None else self._to_int(existing.get("remaining"), final_limit)
                await self._hset(redis, self._model_key(model_id), {
                    "limit": final_limit,
                    "remaining": final_remaining,
                    "used": max(0, final_limit - final_remaining),
                    "updated_at": now,
                    "source": "headers",
                })
                await self._hset(redis, self._models_key(), {model_id: final_remaining})

            self.redis_available = True
            self.quota_source = "redis"
            self.quota_updated_at = now
        except Exception:
            self._mark_redis_error()
            self.quota_updated_at = now

    async def snapshot(self) -> dict:
        redis = self._redis()
        model_remaining = dict(self.model_remaining)
        if redis is None:
            return {
                "daily_requests_limit": self.daily_limit,
                "daily_requests_remaining": self.daily_remaining,
                "model_daily_remaining": model_remaining,
                "quota_source": self.quota_source,
                "quota_updated_at": self.quota_updated_at,
                "quota_redis_available": False,
            }

        try:
            daily = await self._ensure_daily(redis)
            models = self._decode_hash(await redis.hgetall(self._models_key()))
            for model_id, remaining in models.items():
                model_remaining[model_id] = self._to_int(remaining, self.per_model_limit)
            self.redis_available = True
            self.quota_source = daily.get("source") or "redis"
            self.quota_updated_at = self._to_int(daily.get("updated_at"), self.quota_updated_at) or 0
            self.daily_limit = self._to_int(daily.get("limit"), self.daily_limit)
            self.daily_remaining = self._to_int(daily.get("remaining"), self.daily_remaining)
            return {
                "daily_requests_limit": self.daily_limit,
                "daily_requests_remaining": self.daily_remaining,
                "model_daily_remaining": model_remaining,
                "quota_source": self.quota_source,
                "quota_updated_at": self.quota_updated_at,
                "quota_redis_available": True,
            }
        except Exception:
            self._mark_redis_error()
            return {
                "daily_requests_limit": self.daily_limit,
                "daily_requests_remaining": self.daily_remaining,
                "model_daily_remaining": model_remaining,
                "quota_source": self.quota_source,
                "quota_updated_at": self.quota_updated_at,
                "quota_redis_available": False,
            }
