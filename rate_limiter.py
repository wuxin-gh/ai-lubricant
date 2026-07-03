"""速率限制和账号池管理"""
import asyncio
import hashlib
import json
import random
import time
import traceback
import uuid
from collections import defaultdict
from contextlib import suppress
from typing import Optional

from fastapi import HTTPException
from loguru import logger

import config
from db import PostgresClient
from limit_policy_store import get_effective_provider_policy, get_effective_provider_policy_sync, match_freeze_rules, normalize_freeze_policy
from limits import LimitManager
from limits.backend import RedisLimitBackend
from model_metadata import FALLBACK_DEFAULT_MODEL_METADATA, apply_model_metadata, get_model_metadata, has_explicit_metadata
from notice import NoticeUtil
from providers.base import BaseProvider
from usage_utils import estimate_request_part_tokens


_MEDIA_OPERATION_CONFIG = {
    "image_generation": {"method": "generate_image", "modality": "image"},
    "video_generation": {"method": "generate_video", "modality": "video"},
    "tts_generation": {"method": "generate_speech", "modality": "audio"},
}

# 冻结/冷却原因在下游（Redis 冷却记录、内存 cooldown_reason、日志、管理端展示）展示时的最大长度。
# 数据库请求日志仍记录完整错误，这里只截取关键字段，避免整段上游响应体到处透传。
_FREEZE_REASON_MAX_LENGTH = 200


def _pick_reason_message(value) -> str:
    """从 JSON 解析后的错误体里递归抽取 message/detail 文本。"""
    if isinstance(value, dict):
        for key in ("message", "detail", "error"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
            if isinstance(inner, (dict, list)):
                picked = _pick_reason_message(inner)
                if picked:
                    return picked
        return ""
    if isinstance(value, list):
        for item in value:
            picked = _pick_reason_message(item)
            if picked:
                return picked
    return ""


def summarize_freeze_reason(reason) -> str:
    """从上游错误文本中提取简短原因，供冻结/冷却记录与下游展示使用。

    数据库请求日志仍记录完整错误；本函数只抽取 message/detail 等关键字段并截断，
    避免 Redis 冷却记录、日志打印和管理端页面携带整段上游响应体。
    """
    if reason is None:
        return ""
    if isinstance(reason, (dict, list)):
        try:
            reason = json.dumps(reason, ensure_ascii=False)
        except Exception:
            reason = str(reason)
    text = str(reason).strip()
    if not text:
        return ""
    # 上游错误体常以 JSON 形式出现，尝试抽出其中的 message/detail 字段
    if text[0] in "{[":
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if parsed is not None:
            extracted = _pick_reason_message(parsed)
            if extracted:
                text = extracted
    text = " ".join(text.split())
    if len(text) > _FREEZE_REASON_MAX_LENGTH:
        text = text[:_FREEZE_REASON_MAX_LENGTH].rstrip() + "…"
    return text


class NoAvailableAccountError(HTTPException):
    """acquisition 阶段就失败：没有任何账号可用 / TPM 超限 / 专用线路不可用。
    未发起任何上游请求，重试无意义，且不写请求日志。"""
    pass


class LegacyRateLimiter:
    """API Key 速率限制器"""

    _minute_requests: dict[str, list[float]] = defaultdict(list)
    _day_requests: dict[str, list[float]] = defaultdict(list)
    _lock = asyncio.Lock()

    @classmethod
    async def check(cls, api_key: str) -> bool:
        """检查速率限制"""
        rate_config = await config.Config.get_api_key_rate_limit(api_key)
        rpm = rate_config.get("requests_per_minute", 60)
        rpd = rate_config.get("requests_per_day", 1000)

        redis = RedisRateTracker._redis()
        if redis is not None:
            return await RedisRateTracker.check_and_record_rpm(f"api-key:{api_key}", rpm) and await RedisRateTracker.check_and_record_rpm(f"api-key-day:{api_key}", rpd, 86400)

        async with cls._lock:
            now = time.time()

            cls._minute_requests[api_key] = [
                t for t in cls._minute_requests[api_key] if now - t < 60
            ]
            cls._day_requests[api_key] = [
                t for t in cls._day_requests[api_key] if now - t < 86400
            ]

            if rpm > 0 and len(cls._minute_requests[api_key]) >= rpm:
                return False

            if rpd > 0 and len(cls._day_requests[api_key]) >= rpd:
                return False

            if rpm > 0:
                cls._minute_requests[api_key].append(now)
            if rpd > 0:
                cls._day_requests[api_key].append(now)
            return True

    @classmethod
    async def acquire(cls, api_key: str):
        """获取许可，超过报 429"""
        if not await cls.check(api_key):
            raise HTTPException(status_code=429, detail="Rate limit exceeded")

    @classmethod
    async def get_usage(cls, api_key: str) -> dict:
        """获取当前使用情况（不记录请求）"""
        rate_config = await config.Config.get_api_key_rate_limit(api_key)
        rpm = rate_config.get("requests_per_minute", 60)
        rpd = rate_config.get("requests_per_day", 1000)
        now = time.time()
        minute_used = await RedisRateTracker.get_rpm_usage(f"api-key:{api_key}")
        day_used = await RedisRateTracker.get_rpm_usage(f"api-key-day:{api_key}", 86400)
        if minute_used is None:
            minute_used = len([t for t in cls._minute_requests.get(api_key, []) if now - t < 60])
        if day_used is None:
            day_used = len([t for t in cls._day_requests.get(api_key, []) if now - t < 86400])
        return {"rpm_limit": rpm, "rpm_used": minute_used, "rpd_limit": rpd, "rpd_used": day_used}


class RedisRateTracker:
    """Redis-backed RPM/TPM tracking - survives restarts"""

    @staticmethod
    def _redis():
        from rd import JdbcClient
        return JdbcClient.redis

    @staticmethod
    def _member_token(member) -> int:
        if isinstance(member, bytes):
            member = member.decode("utf-8")
        parts = str(member).split(":")
        if len(parts) < 2:
            return 0
        try:
            return int(parts[1])
        except ValueError:
            return 0

    @classmethod
    async def check_rpm(cls, key: str, rpm_limit: int, window_seconds: int = 60) -> bool:
        if rpm_limit <= 0:
            return True
        redis = cls._redis()
        if redis is None:
            return True
        redis_key = f"ratelimit:rpm:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            count = await redis.zcard(redis_key) or 0
            return count < rpm_limit
        except Exception:
            return True

    @classmethod
    async def record_rpm(cls, key: str, window_seconds: int = 60) -> None:
        redis = cls._redis()
        if redis is None:
            return
        redis_key = f"ratelimit:rpm:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            await redis.zadd(redis_key, {f"{now}:{random.random()}": now})
            await redis.expire(redis_key, window_seconds + 60)
        except Exception:
            pass

    @classmethod
    async def check_and_record_rpm(cls, key: str, rpm_limit: int, window_seconds: int = 60) -> bool:
        if not await cls.check_rpm(key, rpm_limit, window_seconds):
            return False
        await cls.record_rpm(key, window_seconds)
        return True

    @classmethod
    async def get_rpm_usage(cls, key: str, window_seconds: int = 60) -> int | None:
        redis = cls._redis()
        if redis is None:
            return None
        redis_key = f"ratelimit:rpm:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            return int(await redis.zcard(redis_key) or 0)
        except Exception:
            return None

    @classmethod
    async def check_tpm(cls, key: str, tpm_limit: int) -> bool:
        if tpm_limit <= 0:
            return True
        redis = cls._redis()
        if redis is None:
            return True
        redis_key = f"ratelimit:tpm:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - 60)
            members = await redis.zrange(redis_key, 0, -1, withscores=True)
            current = sum(cls._member_token(member) for member, _ in (members or []))
            return current < tpm_limit
        except Exception:
            return True

    @classmethod
    async def record_tpm(cls, key: str, tokens: int):
        if tokens <= 0:
            return
        redis = cls._redis()
        if redis is None:
            return
        redis_key = f"ratelimit:tpm:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - 60)
            await redis.zadd(redis_key, {f"{now}:{tokens}:{random.random()}": now})
            await redis.expire(redis_key, 120)
        except Exception:
            pass

    @classmethod
    async def check_and_record_tpm(cls, account_key: str, tpm_limit: int, tokens: int) -> bool:
        if not await cls.check_tpm(account_key, tpm_limit):
            return False
        await cls.record_tpm(account_key, tokens)
        return True


class RateLimiter:
    """API Key request, token, and concurrency limiter."""

    _request_events: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    _token_events: dict[str, dict[str, list[tuple[float, int]]]] = defaultdict(lambda: defaultdict(list))
    _in_flight: dict[str, int] = defaultdict(int)
    _lock = asyncio.Lock()
    REQUEST_WINDOWS = {
        "requests_per_minute": ("rpm", 60),
        "requests_per_5h": ("rp5h", 5 * 3600),
        "requests_per_day": ("rpd", 86400),
        "requests_per_week": ("rpw", 7 * 86400),
    }
    TOKEN_WINDOWS = {
        "tokens_per_minute": ("tpm", 60),
        "tokens_per_day": ("tpd", 86400),
        "tokens_per_week": ("tpw", 7 * 86400),
    }

    @classmethod
    def _subject(cls, api_key: str) -> str:
        return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:32]

    @classmethod
    async def _limits(cls, api_key: str) -> dict:
        rate_config = await config.Config.get_api_key_rate_limit(api_key)
        return {
            "requests_per_minute": int(rate_config.get("requests_per_minute", rate_config.get("rpm", 0)) or 0),
            "requests_per_5h": int(rate_config.get("requests_per_5h", rate_config.get("requests_per_5_hours", 0)) or 0),
            "requests_per_day": int(rate_config.get("requests_per_day", rate_config.get("rpd", 0)) or 0),
            "requests_per_week": int(rate_config.get("requests_per_week", rate_config.get("rpw", 0)) or 0),
            "tokens_per_minute": int(rate_config.get("tokens_per_minute", rate_config.get("tpm", 0)) or 0),
            "tokens_per_day": int(rate_config.get("tokens_per_day", rate_config.get("tpd", 0)) or 0),
            "tokens_per_week": int(rate_config.get("tokens_per_week", rate_config.get("tpw", 0)) or 0),
            "concurrent_requests": int(rate_config.get("concurrent_requests", rate_config.get("concurrent", 0)) or 0),
        }

    @staticmethod
    def _prune(values: list[float], now: float, window_seconds: int) -> list[float]:
        return [t for t in values if now - t < window_seconds]

    @staticmethod
    def _prune_tokens(values: list[tuple[float, int]], now: float, window_seconds: int) -> list[tuple[float, int]]:
        return [(t, n) for t, n in values if now - t < window_seconds]

    @classmethod
    async def check(cls, api_key: str) -> bool:
        """Check API Key limits without recording a new request."""
        limits = await cls._limits(api_key)
        subject = cls._subject(api_key)

        for field, (_, window) in cls.REQUEST_WINDOWS.items():
            limit = limits[field]
            if limit <= 0:
                continue
            used = await RedisLimitBackend.count_events(f"api-key:{subject}:{field}", window)
            if used is not None and used >= limit:
                return False
        for field, (_, window) in cls.TOKEN_WINDOWS.items():
            limit = limits[field]
            if limit <= 0:
                continue
            used = await RedisLimitBackend.sum_events(f"api-key:{subject}:{field}", window)
            if used is not None and used >= limit:
                return False
        concurrent_limit = limits["concurrent_requests"]
        if concurrent_limit > 0:
            used = await RedisLimitBackend.concurrency_used(f"api-key:{subject}")
            if used is not None and used >= concurrent_limit:
                return False

        async with cls._lock:
            now = time.time()
            for field, (_, window) in cls.REQUEST_WINDOWS.items():
                limit = limits[field]
                if limit <= 0:
                    continue
                values = cls._prune(cls._request_events[subject][field], now, window)
                cls._request_events[subject][field] = values
                if len(values) >= limit:
                    return False
            for field, (_, window) in cls.TOKEN_WINDOWS.items():
                limit = limits[field]
                if limit <= 0:
                    continue
                values = cls._prune_tokens(cls._token_events[subject][field], now, window)
                cls._token_events[subject][field] = values
                if sum(n for _, n in values) >= limit:
                    return False
            if concurrent_limit > 0 and cls._in_flight[subject] >= concurrent_limit:
                return False
            return True

    @classmethod
    async def acquire(cls, api_key: str) -> dict:
        """Reserve request and concurrency capacity for an API Key."""
        if not await cls.check(api_key):
            raise HTTPException(status_code=429, detail="API Key rate limit exceeded")

        limits = await cls._limits(api_key)
        subject = cls._subject(api_key)
        lease = {"subject": subject, "lease_id": f"api-key-lease:{uuid.uuid4().hex}", "concurrency_acquired": False}
        concurrent_limit = limits["concurrent_requests"]
        if concurrent_limit > 0:
            acquired = await RedisLimitBackend.acquire_concurrency(f"api-key:{subject}", concurrent_limit, lease["lease_id"])
            if acquired is False:
                raise HTTPException(status_code=429, detail="API Key concurrent limit exceeded")
            lease["concurrency_acquired"] = acquired is True

        try:
            now = time.time()
            for field, (_, window) in cls.REQUEST_WINDOWS.items():
                limit = limits[field]
                if limit <= 0:
                    continue
                recorded = await RedisLimitBackend.try_record_event(f"api-key:{subject}:{field}", window, limit)
                if recorded is False:
                    raise HTTPException(status_code=429, detail=f"API Key {field} exceeded")
            async with cls._lock:
                redis_available = RedisLimitBackend.redis() is not None
                for field, (_, window) in cls.REQUEST_WINDOWS.items():
                    limit = limits[field]
                    if limit <= 0:
                        continue
                    values = cls._prune(cls._request_events[subject][field], now, window)
                    if not redis_available and len(values) >= limit:
                        raise HTTPException(status_code=429, detail=f"API Key {field} exceeded")
                    values.append(now)
                    cls._request_events[subject][field] = values
                if concurrent_limit > 0:
                    if not lease["concurrency_acquired"] and cls._in_flight[subject] >= concurrent_limit:
                        raise HTTPException(status_code=429, detail="API Key concurrent limit exceeded")
                    cls._in_flight[subject] += 1
            return lease
        except Exception:
            await cls.release(lease)
            raise

    @classmethod
    async def release(cls, lease: dict | None) -> None:
        if not lease:
            return
        subject = lease.get("subject")
        if lease.get("concurrency_acquired"):
            await RedisLimitBackend.release_concurrency(f"api-key:{subject}", lease.get("lease_id", ""))
        async with cls._lock:
            if subject and cls._in_flight.get(subject, 0) > 0:
                cls._in_flight[subject] -= 1

    @classmethod
    async def record_usage(cls, api_key: str, total_tokens: int = 0) -> None:
        tokens = int(total_tokens or 0)
        if not api_key or tokens <= 0:
            return
        limits = await cls._limits(api_key)
        subject = cls._subject(api_key)
        now = time.time()
        for field, (_, window) in cls.TOKEN_WINDOWS.items():
            if limits[field] > 0:
                await RedisLimitBackend.record_event(f"api-key:{subject}:{field}", window, tokens)
        async with cls._lock:
            for field, (_, window) in cls.TOKEN_WINDOWS.items():
                if limits[field] <= 0:
                    continue
                values = cls._prune_tokens(cls._token_events[subject][field], now, window)
                values.append((now, tokens))
                cls._token_events[subject][field] = values

    @classmethod
    async def get_usage(cls, api_key: str) -> dict:
        """Return current API Key usage without recording a request."""
        limits = await cls._limits(api_key)
        subject = cls._subject(api_key)
        now = time.time()
        result = {}
        for field, (prefix, window) in cls.REQUEST_WINDOWS.items():
            used = await RedisLimitBackend.count_events(f"api-key:{subject}:{field}", window)
            if used is None:
                used = len(cls._prune(cls._request_events[subject].get(field, []), now, window))
            result[f"{prefix}_limit"] = limits[field]
            result[f"{prefix}_used"] = used
        for field, (prefix, window) in cls.TOKEN_WINDOWS.items():
            used = await RedisLimitBackend.sum_events(f"api-key:{subject}:{field}", window)
            if used is None:
                used = sum(n for _, n in cls._prune_tokens(cls._token_events[subject].get(field, []), now, window))
            result[f"{prefix}_limit"] = limits[field]
            result[f"{prefix}_used"] = used
        concurrent_used = await RedisLimitBackend.concurrency_used(f"api-key:{subject}")
        if concurrent_used is None:
            concurrent_used = cls._in_flight.get(subject, 0)
        result["concurrent_limit"] = limits["concurrent_requests"]
        result["concurrent_used"] = concurrent_used
        return result


class AccountClient:
    """单个账号客户端"""

    def __init__(self, provider: BaseProvider, rpm_limit: int, priority: int = 0, weight: int = 0, tpm_limit: int = 0, concurrent_limit: int = 0, balance: float | None = None, balance_threshold: float = 0, is_frozen: bool = False):
        self.provider = provider
        self.rpm_limit = rpm_limit
        self.tpm_limit = tpm_limit
        self.concurrent_limit = concurrent_limit
        self._in_flight = 0
        self.priority = priority
        self.weight = max(1, weight)
        self.disabled = False
        self.disable_reason = ""
        self._requests: list[float] = []
        self._token_usages: list[tuple[float, int]] = []
        self._limit_leases = []
        self._lock = asyncio.Lock()
        self._cooldown_until: float = 0  # 冷却时间戳
        # auth 状态缓存
        self.auth_ok: bool | None = None       # True=认证通过, False=认证失败, None=未检查
        self.auth_checked_at: float = 0        # 上次检查时间戳
        self.auth_error: str = ""              # 最近一次检查的错误信息
        self.last_route_info: dict = {}
        # Provider-reported daily quota state (e.g. from upstream headers)
        self._provider_daily_remaining: int | None = None
        self._provider_daily_limit: int | None = None
        self._provider_quota_disabled_until: float = 0  # timestamp; >0 means quota-exhaustion cooldown
        # Balance / frozen state for intelligent routing
        self.balance = balance
        self.balance_threshold = float(balance_threshold or 0)
        self.is_frozen = bool(is_frozen)
        # Intelligent routing: short-window frequency penalty & account-level error rate
        self._recent_picks: list[float] = []    # timestamps of successful reserve (被选中)
        self._recent_success: list[float] = []  # timestamps of successful requests (any non-stream/stream)
        self._recent_failure: list[float] = []  # timestamps of failed requests
        # Consecutive-failure penalty: 成功清零；连续账号级失败指数降权 + 秒级熔断
        self._consecutive_failures: int = 0
        self._failure_cooldown_until: float = 0  # 连续失败熔断到期时间戳；>now 则评分短路为 0

    async def _generic_available_locked(self, now: float) -> bool:
        decision = await self.provider.check_limits(context={"account_client": self})
        return decision.allowed

    async def can_accept(self, model_id: str, messages: list[dict] | None = None) -> bool:
        """检查账号是否可接收新请求，不记录请求"""
        async with self._lock:
            decision = await self.provider.check_limits(
                model_id,
                messages,
                context={"account_client": self},
            )
            return decision.allowed

    async def reserve(self, model_id: str, messages: list[dict] | None = None) -> bool:
        """预占账号请求名额"""
        async with self._lock:
            lease = await self.provider.reserve_limits(
                model_id,
                messages,
                context={"account_client": self},
            )
            return lease is not None

    async def release(self):
        """释放账号并发占用"""
        async with self._lock:
            await self.provider.release_limits(context={"account_client": self})

    async def is_available(
        self,
        record_request: bool = True,
        model_id: str | None = None,
        messages: list[dict] | None = None,
    ) -> bool:
        """检查是否可用"""
        if model_id is None:
            now = time.time()
            async with self._lock:
                return await self._generic_available_locked(now)
        if record_request:
            return await self.reserve(model_id, messages)
        return await self.can_accept(model_id, messages)

    async def record_tokens(self, tokens: int):
        if tokens <= 0:
            return
        async with self._lock:
            await self.provider.record_limit_usage(
                "",
                {"total_tokens": tokens},
                context={"account_client": self},
            )

    def set_cooldown(self, seconds: int = 60, reason: str = ""):
        """设置冷却时间（429 后暂时不可用）"""
        self._cooldown_until = time.time() + seconds
        self.cooldown_reason = reason or ""

    def _has_provider_quota(self) -> bool:
        """是否启用 provider-reported 每日限额检查"""
        return self._provider_daily_limit is not None

    def update_provider_quota(self, remaining: int | None, limit: int | None) -> None:
        """从上游响应头更新 provider-reported 每日限额。"""
        if remaining is not None:
            self._provider_daily_remaining = remaining
        if limit is not None:
            self._provider_daily_limit = limit
        if remaining is not None and remaining <= 0:
            # 限额耗尽，禁用至次日（近似 24h，上游重置时会通过 headers 恢复）
            self._provider_quota_disabled_until = time.time() + 86400
        elif remaining is not None and remaining > 0:
            self._provider_quota_disabled_until = 0

    def sync_provider_quota(self) -> None:
        """从 provider.quotas (WindowQuota/CountQuota) 同步到 AccountClient 字段。"""
        quota = getattr(self.provider, "quotas", None)
        if quota is None:
            return
        # 兼容旧 CountQuota
        daily_remaining = getattr(quota, "daily_remaining", None)
        daily_limit = getattr(quota, "daily_limit", None)
        if daily_remaining is not None or daily_limit is not None:
            self.update_provider_quota(daily_remaining, daily_limit)
        # 同步 WindowQuota 维度到 AccountClient 快照字段
        if hasattr(quota, "dimensions"):
            for dim in quota.dimensions():
                if dim.name == "requests_daily":
                    self.update_provider_quota(dim.remaining, dim.limit)

    def is_model_available(self, model_id: str) -> bool:
        """兼容旧调用，真实配额由 provider.check_message 判断"""
        return True

    @property
    def daily_requests_limit(self) -> int | None:
        quota = getattr(self.provider, "quotas", None)
        if quota and hasattr(quota, "dimension"):
            dim = quota.dimension("requests_daily")
            if dim:
                return dim.limit
        return getattr(quota, "daily_limit", None) if quota else None

    @property
    def daily_requests_remaining(self) -> int | None:
        quota = getattr(self.provider, "quotas", None)
        if quota and hasattr(quota, "dimension"):
            dim = quota.dimension("requests_daily")
            if dim:
                return dim.remaining
        return getattr(quota, "daily_remaining", None) if quota else None

    @property
    def model_daily_remaining(self) -> dict[str, int]:
        quota = getattr(self.provider, "quotas", None)
        if quota and hasattr(quota, "dimensions"):
            model_remaining: dict[str, int] = {}
            for dim in quota.dimensions():
                if isinstance(dim.name, str) and dim.name.startswith("requests_daily_model:"):
                    model_remaining[dim.name.split(":", 1)[1]] = dim.remaining or 0
            if model_remaining:
                return model_remaining
        if quota and hasattr(quota, "model_remaining"):
            return quota.model_remaining
        return {}

    @property
    def concurrent_used(self) -> int:
        return self._in_flight

    @property
    def username(self) -> str:
        return self.provider.username


class ProviderPool:
    """单个提供商的账号池"""

    def __init__(self, provider_name: str, client_class: type[BaseProvider]):
        self.provider_name = provider_name
        self.client_class = client_class
        self.clients: list[AccountClient] = []
        self._current_index = 0
        self._lock = asyncio.Lock()
        self.event = asyncio.Event()
    def add_accounts(self, accounts: list[dict], rpm_limit: int, provider_extra: dict = None):
        """添加账号"""
        provider_extra = provider_extra or {}
        rate_limit = provider_extra.get("rate_limit", {})
        policy = provider_extra.get("limit_policy") or {}
        policy_enabled = policy.get("enabled", True) is not False
        if policy and not policy_enabled:
            tpm_limit = 0
            concurrent_limit = 0
            rpm_limit = 0
        else:
            tpm_limit = int(policy.get("account_tpm", rate_limit.get("tpm_per_account", 0)) or 0)
            concurrent_limit = int(policy.get("account_concurrent", rate_limit.get("concurrent_per_account", 0)) or 0)
            rpm_limit = int(policy.get("account_rpm", rpm_limit) or 0)
        for acc in accounts:
            if acc.get('switch') is False:
                continue

            extra = dict(provider_extra)
            extra.update({k: v for k, v in acc.items() if k not in ("username", "password", "proxy", "switch")})

            provider = self.client_class(
                username=acc["username"],
                password=acc.get("password", ""),
                proxy=acc.get("proxy"),
                **extra
            )
            account_rpm_limit = rpm_limit if getattr(provider, "USES_ACCOUNT_RPM", True) else 0
            self.clients.append(AccountClient(
                provider,
                account_rpm_limit,
                int(acc.get("priority", provider_extra.get("account_priority", 0)) or 0),
                int(acc.get("weight", provider_extra.get("account_weight", 1)) or 1),
                int(acc.get("tpm_limit", acc.get("tpm_per_account", tpm_limit)) or 0),
                int(acc.get("concurrent_limit", acc.get("concurrent_per_account", concurrent_limit)) or 0),
                balance=float(acc.get("balance") or 0) if acc.get("balance") is not None else None,
                balance_threshold=float(acc.get("balance_threshold") or 0),
                is_frozen=bool(acc.get("is_frozen") or False),
            ))
            logger.info(f"添加({self.provider_name}) 账号: {acc['username']}")

    async def restore_cooldowns(self):
        """从 Redis 恢复账号冷却状态（重启后调用）。"""
        for client in self.clients:
            try:
                until = await RedisLimitBackend.get_account_cooldown_until(self.provider_name, client.username)
                if until is not None and until > time.time():
                    client._cooldown_until = until
            except Exception:
                pass

    async def get_available_client(self, exclude_accounts: list[str] = None) -> BaseProvider | None:
        """轮询获取可用客户端，可排除指定账号"""
        if not self.clients:
            return None

        exclude_accounts = exclude_accounts or []

        async with self._lock:
            if not self.clients:
                return None
            # 账号被增删后 _current_index 可能越界，访问前先归一
            if self._current_index >= len(self.clients) or self._current_index < 0:
                self._current_index = 0
            # 遍历所有账号
            for _ in range(len(self.clients)):
                client = self.clients[self._current_index]
                self._current_index = (self._current_index + 1) % len(self.clients)

                # 排除指定账号
                if client.username in exclude_accounts:
                    continue

                if await client.is_available():
                    return client.provider

            # 所有账号都不可用
            return None

    async def get_initialized_provider(self) -> BaseProvider | None:
        """拉上游模型列表专用：只看账号凭据是否已初始化，不走请求级限流（冷却/RPM/TPM/并发）。"""
        if not self.clients:
            return None
        async with self._lock:
            if not self.clients:
                return None
            if self._current_index >= len(self.clients) or self._current_index < 0:
                self._current_index = 0
            for _ in range(len(self.clients)):
                client = self.clients[self._current_index]
                self._current_index = (self._current_index + 1) % len(self.clients)
                if client.provider.is_init():
                    return client.provider
            return None

    def mark_account_cooldown(self, username: str, seconds: int, reason: str = ""):
        seconds = max(0, int(seconds or 0))
        if seconds <= 0:
            return
        reason = summarize_freeze_reason(reason)
        for client in self.clients:
            if client.username == username:
                client.set_cooldown(seconds, reason)
                asyncio.create_task(RedisLimitBackend.set_account_cooldown(self.provider_name, username, seconds, reason))
                suffix = f"，原因: {reason}" if reason else ""
                logger.warning(f"[{self.provider_name}] 账号 {username} 已设置 {seconds} 秒冷却{suffix}")
                break

    def mark_account_429(self, username: str, cooldown_seconds: int | None = None, reason: str = "") -> str:
        """标记账号遇到限频状态码，按 freeze_policy 设置冻结。"""
        return self.apply_freeze_policy(username, status_code=429, reason=reason or "rate_limit")

    def mark_account_exception(self, username: str, cooldown_seconds: int | None = None, reason: str = "", error_code: str | None = None, model_id: str | None = None) -> str:
        """标记账号遇到异常，按 freeze_policy 设置冻结；未命中时按全局配置兜底。"""
        result = self.apply_freeze_policy(username, exception=True, reason=reason or "exception", error_code=error_code, model_id=model_id)
        if not result:
            try:
                raw = config.Config._load().get("rate_limit", {}).get("exception_cooldown_seconds")
                seconds = int(raw) if raw is not None else 300
            except (TypeError, ValueError):
                seconds = cooldown_seconds if cooldown_seconds and cooldown_seconds > 0 else 60
            if seconds > 0:
                self.mark_account_cooldown(username, seconds, reason or "exception")
                return "freeze"
        return result

    def clear_account_cooldown(self, username: str):
        """清除账号冷却（解冻），同时清除 Redis 中的冷却记录"""
        for client in self.clients:
            if client.username == username:
                client._cooldown_until = 0
                client.cooldown_reason = ""
                break
        asyncio.create_task(RedisLimitBackend.clear_account_cooldown(self.provider_name, username))

    def clear_all_cooldowns(self) -> int:
        """批量清除本渠道下所有账号的冷却（内存 + Redis）。

        返回 clearable 账号数（即使全部为 0 也会扫描 Redis）。
        Redis 端使用 SCAN+DEL，避免阻塞 Redis。
        """
        cleared = 0
        for client in self.clients:
            client._cooldown_until = 0
            client.cooldown_reason = ""
            cleared += 1
        asyncio.create_task(RedisLimitBackend.clear_all_provider_cooldowns(self.provider_name))
        return cleared

    def apply_freeze_policy(self, username: str, status_code: int | None = None, headers: dict | None = None, model_id: str | None = None, reason: str | None = None, exception: bool = False, error_code: str | None = None) -> str:
        """根据 freeze_policy 规则评估是否冻结该账号。

        返回值:
        - "freeze" : 命中冻结规则，已写入 Redis 冷却
        - ""       : 未命中或规则未启用
        """
        if not username:
            return ""
        try:
            policy = get_effective_provider_policy_sync(self.provider_name)
        except Exception:
            return ""
        matched = match_freeze_rules(policy.get("freeze_policy"), status_code=status_code, headers=headers, exception=exception, error_code=error_code)
        if not matched:
            return ""
        scope = matched["scope"]
        seconds = matched["seconds"]
        freeze_mode = matched["freeze_mode"]
        freeze_reason = summarize_freeze_reason(reason) or f"freeze_policy:{freeze_mode}"
        # 若是 model scope 但 model_id 缺失，降级为 account scope
        if scope == "account_model" and not model_id:
            scope = "account"
        if scope == "account_model":
            asyncio.create_task(RedisLimitBackend.set_account_model_cooldown(self.provider_name, username, model_id, seconds, freeze_reason))
            logger.warning(f"[{self.provider_name}] 账号 {username} 模型 {model_id} 已冻结 {seconds} 秒，原因: {freeze_reason}")
        else:
            asyncio.create_task(RedisLimitBackend.set_account_cooldown(self.provider_name, username, seconds, freeze_reason))
            for client in self.clients:
                if client.username == username:
                    client.set_cooldown(seconds, freeze_reason)
                    break
            logger.warning(f"[{self.provider_name}] 账号 {username} 已冻结 {seconds} 秒，原因: {freeze_reason}")
        return "freeze"

    def handle_response_error(self, username: str | None, status_code: int, reason: str = "") -> str:
        """请求异常的统一入口，按 freeze_policy 冻结该账号；未命中时按全局配置兜底。

        返回值：
        - ``"freeze"``: 已写入 Redis 冷却
        - ``""``: 未命中或未启用
        """
        if not username:
            return ""
        try:
            code = int(status_code)
        except (TypeError, ValueError):
            return ""
        result = self.apply_freeze_policy(username, status_code=code, reason=reason)
        if not result:
            try:
                raw = config.Config._load().get("rate_limit", {}).get("cooldown_seconds")
                seconds = int(raw) if raw is not None else 60
            except (TypeError, ValueError):
                seconds = 60
            if seconds > 0:
                self.mark_account_cooldown(username, seconds, reason or f"http_{code}")
                return "freeze"
        return result

    async def init_all(self):
        """初始化所有账号"""
        if len(self.clients) == 0:
            self.event.set()
            logger.info(f"{self.provider_name} 账号池初始化完成")
            return
        for c in self.clients:
            try:
                await asyncio.wait_for(c.provider.init_auth(True), timeout=30)
                c.auth_ok = True
                c.auth_checked_at = time.time()
                c.auth_error = ""
                if not self.event.is_set():
                    self.event.set()
            except asyncio.TimeoutError:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化超时"
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化超时")
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化失败"
                await NoticeUtil.send_title_notice(f"{c.provider.PROVIDER_NAME}渠道 {self.provider_name} 账号初始化失败", f"账号 {c.username} 初始化失败", 'wechat')
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化失败: {traceback.format_exc()}")
            await asyncio.sleep(c.provider.invitation_interval)
        self.event.set()

        logger.info(f"{self.provider_name} 账号池初始化完成")

    async def clean_message(self, max_age_hours):
        for c in self.clients:
            try:
                # 每个账号初始化间隔随机化，避免突发限制
                if c.provider.is_init():
                    await c.provider.clear_conversations(max_age_hours)
            except:
                logger.error(f"{self.provider_name} 账号 {c.username} 清除历史消息失败: {traceback.format_exc()}")
            await asyncio.sleep(c.provider.invitation_interval)

    async def check_account(self):
        is_not_auth_list = {}
        for c in self.clients:
            try:
                if c.provider.is_init():
                    is_auth = await c.provider.check_auth()
                    c.auth_ok = is_auth
                    c.auth_checked_at = time.time()
                    c.auth_error = "" if is_auth else "认证已失效"
                    if is_auth is False:
                        is_not_auth_list.setdefault(c.provider.PROVIDER_NAME, []).append(c.provider.username)
                else:
                    c.auth_ok = False
                    c.auth_checked_at = time.time()
                    c.auth_error = "未初始化"
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = traceback.format_exc()
                logger.error(f"{self.provider_name} 账号 {c.username} 校验过期报错: {traceback.format_exc()}")
            await asyncio.sleep(random.uniform(2, 5))
        for provider_name, not_auth_user_list in is_not_auth_list.items():
            if len(not_auth_user_list) > 0:
                message = f"渠道： {provider_name}, 这些账号({','.join(not_auth_user_list)})已经退登，请检查原因"
                await NoticeUtil.send_title_notice("模型平台账号检查异常", message, 'wechat')


class ModelClientPool:
    """模型客户端池 - 一个模型可有多个提供商"""

    _provider_pools: dict[str, ProviderPool] = {}
    _models: list[dict] = []
    _model_routes: dict[str, list[dict]] = {}  # model_id -> [{provider, upstream_model_id}]
    _model_providers: dict[str, list[str]] = {}  # model_id -> providers (兼容旧路径)
    _model_upstream_map: dict[tuple[str, str], str] = {}  # 兼容旧路径，route_info 中的 upstream_model_id 是新路径真相源
    _model_rr_index: dict[str, int] = {}  # model_id -> 轮询索引
    _model_token_usages: dict[str, list[tuple[float, int]]] = defaultdict(list)
    _channel_scores: dict[str, dict] = {}
    _provider_billing_mode: dict[str, str] = {}  # provider_name -> "token" | "request"
    # Per-model per-provider daily quota remaining (from upstream response headers)
    _model_provider_quota: dict[str, dict[str, int]] = {}  # model_id -> {provider_name: remaining}
    # Intelligent routing tuning constants
    PICK_WINDOW_SECONDS = 20   # 频率惩罚滑窗长度
    PICK_SOFT_CAP = 3          # 窗口内选中次数达到此值开始降权
    ERROR_WINDOW_SECONDS = 60  # 账号级错误率滑窗长度
    # Consecutive-failure circuit breaker
    CONSECUTIVE_CIRCUIT_THRESHOLD = 5  # 连续失败达到此值触发秒级熔断
    CONSECUTIVE_CIRCUIT_BASE = 30      # 熔断基础冷却秒数
    CONSECUTIVE_CIRCUIT_STEP = 15      # 每多 1 次失败递增的冷却秒数
    CONSECUTIVE_CIRCUIT_MAX = 120      # 熔断冷却上限
    CONSECUTIVE_DECAY_INTELLIGENT = 0.8   # intelligent: error_score *= 0.8^n
    CONSECUTIVE_DECAY_FAST = 0.7          # fast_intelligent: 对失败更不宽容
    # Session affinity / anti-affinity
    SESSION_AFFINITY_TTL = 600   # session 成功亲和 10 分钟内有效
    SESSION_FAILURE_TTL = 300    # session 失败反亲和 5 分钟内有效
    SESSION_FAILURE_EXCLUDE = 4  # session 内某账号连续失败达此值，该 session 直接排除该账号
    # session_id -> {account_key, last_success_ts, model}
    _session_affinity: dict[str, dict] = {}
    # session_id -> {account_key -> {count, last_ts}}
    _session_failures: dict[str, dict[str, dict]] = {}
    _lock = asyncio.Lock()
    _rr_lock = asyncio.Lock()
    _refresh_task: Optional[asyncio.Task] = None
    _delete_task: Optional[asyncio.Task] = None
    _check_task: Optional[asyncio.Task] = None
    _clean_response_task: Optional[asyncio.Task] = None
    _last_response_clean_date: Optional[str] = None
    _hourly_stats_task: Optional[asyncio.Task] = None
    _last_aggregated_hour: Optional[str] = None

    @classmethod
    def register_provider(cls, provider_name: str, client_class: type[BaseProvider]):
        """注册提供商"""
        cls._provider_pools[provider_name] = ProviderPool(provider_name, client_class)

    @classmethod
    async def add_accounts(cls, provider_name: str, accounts: list[dict]):
        """添加账号"""
        pool = cls._provider_pools.get(provider_name)
        if pool:
            rpm = await config.Config.get_provider_rpm_limit(provider_name)
            provider_config = (await config.Config.get_providers()).get(provider_name, {})
            cls._provider_billing_mode[provider_name] = provider_config.get("billing_mode", "token")
            policy = await get_effective_provider_policy(provider_name)
            provider_extra = {k: v for k, v in provider_config.items() if k not in ("accounts", "enabled", "rate_limit")}
            provider_extra.update({
                "rate_limit": provider_config.get("rate_limit", {}),
                "limit_policy": policy,
                "provider_name": provider_name
            })
            pool.add_accounts(accounts, rpm, provider_extra)

    @classmethod
    def register_model(cls, model_id: str, providers: list[str]):
        """注册模型"""
        cls._model_providers[model_id] = providers

    @classmethod
    def resolve_upstream_id(cls, provider_name: str, model_id: str) -> str:
        """根据 (provider, model_id) 查上游真实 id；找不到返回 model_id 本身。"""
        return cls._model_upstream_map.get((provider_name, model_id), model_id)

    @staticmethod
    def _provider_model_mapping(model: dict) -> tuple[str, str]:
        upstream_id = (model.get("upstream_model_id") or model.get("id") or "").strip()
        model_id = (model.get("model_id") or model.get("id") or upstream_id).strip()
        return upstream_id, model_id or upstream_id

    @classmethod
    async def initialize(cls):
        """初始化"""
        for pool in cls._provider_pools.values():
            await pool.restore_cooldowns()
        init_tasks = [asyncio.create_task(pool.init_all()) for pool in cls._provider_pools.values()]
        wait_tasks = [asyncio.create_task(pool.event.wait()) for pool in cls._provider_pools.values()]
        if wait_tasks:
            done, pending = await asyncio.wait(wait_tasks, timeout=30)
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError):
                    await task
            if pending:
                ready = len(done)
                logger.warning(f"账号池初始化等待超时: {ready}/{len(wait_tasks)} 个渠道已就绪，继续启动")

        await cls.refresh_models()
        logger.info(f"模型初始化完成，加载 {len(cls._models)} 个模型")

        await ModelClientPool.clean_message()

        cls._refresh_task = asyncio.create_task(cls.refresh_models_loop())

        if config.Config.message_delete_enabled():
            cls._delete_task = asyncio.create_task(cls.delete_message_loop())

        cls._clean_response_task = asyncio.create_task(cls.clean_response_loop())

        cls._check_task = asyncio.create_task(cls.check_account_loop())

        cls._hourly_stats_task = asyncio.create_task(cls._hourly_stats_loop())

    @classmethod
    async def check_account_loop(cls):
        last_check: dict[str, float] = {}
        while True:
            await asyncio.sleep(60)
            try:
                now = time.time()
                for provider_name in list(cls._provider_pools.keys()):
                    interval_minutes = await config.Config.get_provider_check_interval(provider_name)
                    if now - last_check.get(provider_name, 0) < interval_minutes * 60:
                        continue
                    last_check[provider_name] = now
                    pool = cls._provider_pools.get(provider_name)
                    if not pool:
                        continue
                    try:
                        # logger.info(f"定时刷新账号状态: {provider_name} (interval={interval_minutes}min)")
                        await pool.check_account()
                    except Exception as e:
                        logger.error(f"刷新 {provider_name} 失败: {e}")
                # 顺手清理过期的 session 亲和/反亲和记录，避免内存泄漏
                cls.cleanup_session_state()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"刷新失败: {e}")

    @classmethod
    async def refresh_models_loop(cls):
        interval = config.Config.model_refresh_interval()
        logger.info(f"模型列表定时刷新启动，间隔 {interval} 分钟")
        while True:
            await asyncio.sleep(interval * 60)
            try:
                logger.info("定时刷新模型列表...")
                await cls.refresh_models()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"刷新失败: {e}")

    @classmethod
    async def delete_message_loop(cls):
        interval = config.Config.message_delete_interval()
        logger.info(f"模型列表定时刷新启动，间隔 {interval} 分钟")
        while True:
            await asyncio.sleep(interval * 60)
            try:
                logger.info("删除历史消息信息...")
                await cls.clean_message()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"刷新失败: {e}")

    @classmethod
    async def clean_response_data(cls):
        """执行 response_body 数据清理"""
        from db import PostgresClient
        keep_hours = config.Config.keep_response_hours()
        keep_days = config.Config.get_log_retention_days()
        logger.info(f"清理响应数据: keep_response_hours={keep_hours}, log_retention_days={keep_days}")
        try:
            await PostgresClient.cleanup_request_logs(keep_hours, keep_days)
        except Exception as e:
            logger.error(f"响应数据清理失败: {e}")

    @classmethod
    async def clean_response_loop(cls):
        """定时清理过期的 response_body 数据（每日 2:00 AM）"""
        logger.info("响应数据定时清理启动，每日 2:00 执行")
        while True:
            await asyncio.sleep(3600)
            try:
                from datetime import datetime
                today = datetime.now().strftime("%Y-%m-%d")
                if datetime.now().hour == 2 and cls._last_response_clean_date != today:
                    cls._last_response_clean_date = today
                    logger.info("执行定时 response_body 清理...")
                    await cls.clean_response_data()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"定时清理失败: {e}")

    @classmethod
    async def _aggregate_hourly_stats(cls):
        """聚合上一个完整小时的请求日志到 hourly_log_stats 表"""
        from datetime import datetime, timezone, timedelta
        try:
            now_utc = datetime.now(timezone.utc)
            # Truncate to the start of the current hour
            current_hour_start = now_utc.replace(minute=0, second=0, microsecond=0)
            # We only aggregate the PREVIOUS hour (which is now complete)
            prev_hour_start = current_hour_start - timedelta(hours=1)
            prev_hour_end = prev_hour_start + timedelta(hours=1)

            prev_hour_key = prev_hour_start.strftime("%Y-%m-%dT%H:%M:%SZ")

            # Guard: skip if we already aggregated this hour in this process run
            if cls._last_aggregated_hour == prev_hour_key:
                return

            logger.info(f"聚合上一小时日志: {prev_hour_start.isoformat()} -> {prev_hour_end.isoformat()}")
            await PostgresClient.aggregate_hourly_logs(prev_hour_start, prev_hour_end)
            cls._last_aggregated_hour = prev_hour_key
            logger.info("上一小时日志聚合完成")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"小时日志聚合失败: {e}")

    @classmethod
    async def _hourly_stats_loop(cls):
        """后台循环：每小时聚合已完成小时的请求日志到 hourly_log_stats。"""
        logger.info("小时统计聚合定时任务启动，每小时执行一次")
        while True:
            await asyncio.sleep(3600)
            try:
                await cls._aggregate_hourly_stats()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"_hourly_stats_loop 异常: {e}")

    @classmethod
    def stop(cls):
        """停止定时刷新"""
        if cls._refresh_task:
            cls._refresh_task.cancel()
            cls._refresh_task = None
        if cls._delete_task:
            cls._delete_task.cancel()
            cls._delete_task = None
        if cls._clean_response_task:
            cls._clean_response_task.cancel()
            cls._clean_response_task = None
        if cls._check_task:
            cls._check_task.cancel()
            cls._check_task = None
        if cls._hourly_stats_task:
            cls._hourly_stats_task.cancel()
            cls._hourly_stats_task = None

    @classmethod
    def _metadata_for_model(cls, model_id: str, by_id: dict, groups_by_id: dict, default: dict) -> tuple[dict, bool]:
        metadata = {**FALLBACK_DEFAULT_MODEL_METADATA, **(default or {})}
        record = by_id.get(model_id) or groups_by_id.get(model_id)
        if not record:
            return metadata, True
        metadata.update({k: v for k, v in record.items() if k != "model_id"})
        return metadata, False

    @classmethod
    def _apply_metadata_from_indices(cls, item: dict, by_id: dict, groups_by_id: dict, default: dict) -> bool:
        metadata, is_default_only = cls._metadata_for_model(item.get("id"), by_id, groups_by_id, default)
        for key, value in metadata.items():
            if item.get(key) is None:
                item[key] = value
        if "multimodal" not in item and "input_modalities" in item:
            item["multimodal"] = item["input_modalities"]
        return not is_default_only

    @classmethod
    def _groups_index_from_loaded_data(cls, by_id: dict, default: dict, enabled_groups: dict) -> dict:
        try:
            default_max = int(default.get("max_tokens") or 0)
        except (TypeError, ValueError):
            default_max = 0
        groups_by_id: dict = {}
        group_names = set(enabled_groups or {})
        for name, group in (enabled_groups or {}).items():
            best_record = None
            best_max = None
            members = [m for m in group.get("models", []) if isinstance(m, str) and m and m not in group_names]
            for member in members:
                record = by_id.get(member)
                if not record:
                    continue
                try:
                    eff = int(record.get("max_tokens") or default_max or 0)
                except (TypeError, ValueError):
                    eff = default_max
                if best_record is None or eff < best_max:
                    best_record = record
                    best_max = eff
            if best_record is not None:
                groups_by_id[name] = {k: v for k, v in best_record.items() if k != "model_id"}
        return groups_by_id

    @classmethod
    def _apply_group_member_min_tokens_from_indices(cls, item: dict, members: list[str], by_id: dict, groups_by_id: dict, default: dict) -> None:
        for field in ("max_tokens", "max_context_tokens"):
            values = []
            for member in members:
                metadata, _ = cls._metadata_for_model(member, by_id, groups_by_id, default)
                try:
                    value = int(metadata.get(field) or 0)
                except (TypeError, ValueError):
                    value = 0
                if value > 0:
                    values.append(value)
            if values:
                item[field] = min(values)

    @classmethod
    async def _apply_group_member_min_tokens(cls, item: dict, members: list[str]) -> None:
        for field in ("max_tokens", "max_context_tokens"):
            values = []
            for member in members:
                metadata, _ = await get_model_metadata(member)
                try:
                    value = int(metadata.get(field) or 0)
                except (TypeError, ValueError):
                    value = 0
                if value > 0:
                    values.append(value)
            if values:
                item[field] = min(values)

    @classmethod
    async def _build_models_from_routes(cls) -> list[dict]:
        model_list: list[dict] = []
        default = await PostgresClient.get_model_metadata_default() or {}
        metadata_items = await PostgresClient.list_model_metadata() or []
        by_id = {
            (m.get("model_id") or m.get("id")): m
            for m in metadata_items
            if isinstance(m, dict) and (m.get("model_id") or m.get("id"))
        }
        all_groups = await config.Config.get_model_groups()
        enabled_groups = {
            name: group for name, group in (all_groups or {}).items()
            if isinstance(group, dict) and group.get("enabled", True) and isinstance(group.get("models"), list) and group.get("models")
        }
        groups_by_id = cls._groups_index_from_loaded_data(by_id, default, enabled_groups)

        for model_id in cls._model_routes:
            if model_id not in by_id:
                continue
            item = {
                "id": model_id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "model-api",
            }
            cls._apply_metadata_from_indices(item, by_id, groups_by_id, default)
            model_list.append(item)

        group_names = set(enabled_groups)
        for group_name, group in enabled_groups.items():
            if group_name in cls._model_routes or group_name not in groups_by_id:
                continue
            group_models = [m for m in group.get("models", []) if isinstance(m, str) and m and m not in group_names]
            members = [m for m in group_models if m in by_id and cls._model_routes.get(m)]
            if not members:
                continue
            item = {
                "id": group_name,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "model-group",
                "type": "model_group",
                "models": members,
            }
            remark = str(group.get("remark") or group.get("display_name") or "").strip()
            if remark:
                item["remark"] = remark
                item["name"] = remark
            cls._apply_metadata_from_indices(item, by_id, groups_by_id, default)
            cls._apply_group_member_min_tokens_from_indices(item, members, by_id, groups_by_id, default)
            model_list.append(item)
        return model_list

    @classmethod
    async def rebuild_model_response_cache(cls) -> None:
        cls._models = await cls._build_models_from_routes()

    @classmethod
    async def get_models_response(cls) -> dict:
        """获取 OpenAI 格式模型列表。列表由 refresh/rebuild 路径维护，请求时不做重建。"""
        return {
            "object": "list",
            "data": [dict(m) for m in cls._models]
        }

    @classmethod
    async def get_admin_models_response(cls) -> dict:
        return {
            "object": "list",
            "data": [
                m for m in cls._models
                if not (m.get("type") == "model_group" and await config.Config.model_group_hidden_in_admin(m.get("id")))
            ]
        }

    @classmethod
    async def get_admin_model_route_options(cls, enabled_groups: dict | None = None) -> list[dict]:
        """轻量管理端模型选项：只用于路由/分组配置，不重建 /v1/models 元数据缓存。"""
        options: list[dict] = []
        for model_id in sorted(cls._model_routes):
            if not model_id:
                continue
            options.append({
                "id": model_id,
                "object": "model",
                "owned_by": "model-api",
            })

        groups = enabled_groups if enabled_groups is not None else await config.Config.get_enabled_model_groups()
        route_model_ids = set(cls._model_routes)
        for group_name, group in sorted((groups or {}).items()):
            if not group_name or group_name in route_model_ids:
                continue
            if not isinstance(group, dict) or group.get("hidden_in_admin") or group.get("extra_cache"):
                continue
            members = [m for m in group.get("models", []) if isinstance(m, str) and m in route_model_ids]
            if not members:
                continue
            item = {
                "id": group_name,
                "object": "model",
                "owned_by": "model-group",
                "type": "model_group",
                "models": members,
            }
            remark = str(group.get("remark") or group.get("display_name") or "").strip()
            if remark:
                item["remark"] = remark
                item["name"] = remark
            options.append(item)
        return options

    @classmethod
    def get_model_routes(cls, model_id: str) -> list[dict]:
        return [dict(r) for r in cls._model_routes.get(model_id, [])]

    @classmethod
    def get_runtime_routes_snapshot(cls) -> dict[str, list[dict]]:
        return {model_id: [dict(route) for route in routes] for model_id, routes in cls._model_routes.items()}

    @classmethod
    def get_model_route_providers(cls, model_id: str) -> list[str]:
        providers = []
        seen = set()
        for route in cls._model_routes.get(model_id, []):
            provider = route.get("provider")
            if provider and provider not in seen:
                seen.add(provider)
                providers.append(provider)
        return providers

    @classmethod
    def get_provider_routes(cls, provider_name: str) -> list[dict]:
        routes = []
        for model_id, model_routes in cls._model_routes.items():
            for route in model_routes:
                if route.get("provider") == provider_name:
                    routes.append({"model_id": model_id, **dict(route)})
        return routes

    @classmethod
    async def fetch_provider_upstream_models(cls, provider_name: str) -> dict:
        """打上游拉全量模型列表，与 provider_models 表中该渠道已有行做 join，供管理端选择导入。"""
        pool = cls.get_provider_pool(provider_name)
        if not pool:
            raise HTTPException(status_code=404, detail=f"渠道 '{provider_name}' 不存在")
        if not pool.clients:
            raise HTTPException(status_code=400, detail=f"渠道 '{provider_name}' 未配置任何账号")

        client = await pool.get_initialized_provider()
        logger.debug(f"获取 {provider_name} 上游模型列表, {client}...")
        if client is None:
            raise HTTPException(status_code=429, detail=f"渠道 '{provider_name}' 没有可用账号（均未完成初始化）")

        models = await client.fetch_upstream_model_list()
        if not models:
            fetch_err = getattr(client, "_last_fetch_models_error", "") or ""
            if fetch_err:
                logger.warning(f"[{provider_name}] 上游模型列表获取失败: {fetch_err}")
                raise HTTPException(status_code=502, detail=f"上游模型列表获取失败: {fetch_err}")

        existing_rows = await PostgresClient.list_provider_models(provider_name)
        # provider_models 行以 upstream_model_id 为键
        tracked_map = {r["upstream_model_id"]: r["model_id"] for r in existing_rows}

        upstream_models = []
        for model in models:
            upstream_id, public_model_id = cls._provider_model_mapping(model)
            if not upstream_id:
                continue
            current_model_id = tracked_map.get(upstream_id)
            if current_model_id is None or current_model_id == upstream_id:
                current_model_id = public_model_id
            upstream_models.append({
                "upstream_model_id": upstream_id,
                "model_id": public_model_id,
                "name": model.get("name") or public_model_id or upstream_id,
                "tracked": upstream_id in tracked_map,
                "current_model_id": current_model_id,
                "raw": model.get("raw"),
            })
        return {
            "provider": provider_name,
            "upstream_models": upstream_models,
        }

    @classmethod
    async def check_account(cls):
        """刷新所有模型列表（全量）"""
        for provider_name in ModelClientPool.get_provider_names():
            pool = ModelClientPool.get_provider_pool(provider_name)
            if not pool:
                continue
            try:
                await pool.check_account()
            except:
                logger.error(f"获取 {provider_name} 模型列表失败: {traceback.format_exc()}")

    @classmethod
    async def refresh_models(cls, sync_upstream: bool = True):
        """刷新所有模型列表。

        语义：
        1. sync_upstream=True 时，每个 auto_update_models=True 的渠道：拉上游，信任渠道模型列表，将新 upstream 自动加入 provider_models。
        2. 从 provider_models 全表重建运行时 _model_routes。
        3. /v1/models 响应只从 routes 中返回有显式 model_metadata 的模型。
        """
        if sync_upstream:
            for provider_name in cls.get_provider_names():
                pool = cls.get_provider_pool(provider_name)
                if not pool or not pool.clients:
                    continue

                any_provider = pool.clients[0].provider
                if not getattr(any_provider, "auto_update_models", True):
                    # logger.debug(f"{provider_name} auto_update_models=False，跳过上游拉取")
                    continue

                try:
                    client = await pool.get_initialized_provider()
                    if client is None:
                        logger.info(f"{provider_name} 没有可用账号，跳过模型刷新")
                        continue
                    upstream = await client.fetch_upstream_model_list()
                except Exception:
                    logger.error(f"获取 {provider_name} 上游模型列表失败: {traceback.format_exc()}")
                    continue

                upstream_map = {}
                for model in upstream:
                    upstream_id, public_model_id = cls._provider_model_mapping(model)
                    if upstream_id:
                        upstream_map[upstream_id] = public_model_id
                upstream_ids = set(upstream_map)
                existing = await PostgresClient.list_provider_models(provider_name)
                existing_map = {r["upstream_model_id"]: r["model_id"] for r in existing}
                existing_ids = set(existing_map)
                to_add = upstream_ids - existing_ids
                to_remove = existing_ids - upstream_ids
                to_update = {
                    uid for uid in (upstream_ids & existing_ids)
                    if existing_map.get(uid) == uid
                    and upstream_map.get(uid) != uid
                    and upstream_map.get(uid) in existing_ids
                }

                for uid in to_add | to_update:
                    await PostgresClient.upsert_provider_model(provider_name, uid, upstream_map[uid])
                for uid in to_remove:
                    await PostgresClient.delete_provider_model(provider_name, uid)

                # 新增模型自动加入专用线路 entries
                for uid in to_add:
                    model_id = upstream_map[uid]
                    try:
                        all_routes = await config.Config.get_model_routes()
                        for rt in all_routes:
                            if not isinstance(rt, dict) or not rt.get("enabled"):
                                continue
                            if rt.get("model") != model_id:
                                continue
                            entries = rt.get("entries") or []
                            if any(e.get("provider") == provider_name for e in entries):
                                continue
                            entries.append({"provider": provider_name, "account": ""})
                            rt["entries"] = entries
                            await PostgresClient.upsert_model_route(rt["id"], rt)
                            logger.info(f"[自动加入] 渠道 {provider_name} 新增模型 {model_id}，已自动加入专用线路 {rt['id']}")
                    except Exception as e:
                        logger.warning(f"[自动加入] 检查专用线路失败: {e}")

                logger.debug(
                    f"{provider_name} 同步：上游 {len(upstream_ids)} 个，"
                    f"新增 {len(to_add)} 个，更新映射 {len(to_update)} 个，删除失效渠道模型 {len(to_remove)} 个，表中原有 {len(existing_ids)} 个"
                )

        rows = await PostgresClient.list_provider_models(None)
        routes: dict[str, list[dict]] = {}
        by_model: dict[str, list[str]] = {}
        upstream_map: dict[tuple[str, str], str] = {}
        for r in rows:
            model_id = r["model_id"]
            provider = r["provider"]
            upstream_model_id = r["upstream_model_id"]
            routes.setdefault(model_id, []).append({
                "provider": provider,
                "upstream_model_id": upstream_model_id,
                "max_tokens": int(r.get("max_tokens") or 0),
                "thinking_mode": r.get("thinking_mode") or "",
                "thinking_max_tokens": int(r.get("thinking_max_tokens") or r.get("max_thinking_tokens") or 0),
                "max_thinking_tokens": int(r.get("max_thinking_tokens") or r.get("thinking_max_tokens") or 0),
                "extra_config": r.get("extra_config") if isinstance(r.get("extra_config"), dict) else {},
            })
            if provider not in by_model.setdefault(model_id, []):
                by_model[model_id].append(provider)
            upstream_map.setdefault((provider, model_id), upstream_model_id)

        cls._model_routes = routes
        cls._model_providers = by_model
        cls._model_upstream_map = upstream_map
        await cls.rebuild_model_response_cache()

    @classmethod
    async def clean_message(cls):
        providers_config = await config.Config.get_providers()
        clean_task = []
        for provider_name, provider_config in providers_config.items():
            if not provider_config.get("enabled", True):
                continue

            clear_config = await config.Config.get_provider_clear_conversation_config(provider_name)
            if not clear_config.get("enabled", False):
                continue

            pool = ModelClientPool.get_provider_pool(provider_name)
            max_age_hours = clear_config.get("max_age_hours", 2)
            clean_task.append(pool.clean_message(max_age_hours))
        asyncio.gather(*clean_task)

    @classmethod
    async def _model_tpm_available(cls, model_id: str) -> bool:
        providers = cls.get_model_route_providers(model_id)
        limits = []
        for provider_name in providers:
            policy = get_effective_provider_policy_sync(provider_name)
            limit = int(policy.get("model_tpm") or 0)
            if limit <= 0:
                cfg = (await config.Config.get_providers()).get(provider_name, {})
                limit = int(cfg.get("rate_limit", {}).get("tpm_per_model", 0) or 0)
            if limit > 0:
                limits.append(limit)
        if not limits:
            return True
        limit = max(limits)
        now = time.time()
        cls._model_token_usages[model_id] = [(t, n) for t, n in cls._model_token_usages[model_id] if now - t < 60]
        return await LimitManager.model_tpm_available(model_id, limit, cls._model_token_usages[model_id])

    @classmethod
    def _has_model_provider_quota(cls, provider_name: str) -> bool:
        """是否对指定提供商启用模型级 provider 限额检查。"""
        return False  # 模型级 provider 限额功能已禁用

    @classmethod
    def _model_provider_quota_available(cls, model_id: str, provider_name: str) -> bool:
        """检查模型在指定提供商下的每日限额是否可用。"""
        if not cls._has_model_provider_quota(provider_name):
            return True
        per_provider = cls._model_provider_quota.get(model_id)
        if per_provider is None:
            return True  # 无限额数据时默认放行
        remaining = per_provider.get(provider_name)
        if remaining is None:
            return True
        return remaining > 0

    @classmethod
    def update_account_provider_quota(cls, provider_name: str, username: str, remaining: int | None, limit: int | None = None) -> None:
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return
        for client in pool.clients:
            if client.username == username:
                client.update_provider_quota(remaining, limit)
                return

    @classmethod
    def update_model_provider_quota(cls, model_id: str, provider_name: str, remaining: int) -> None:
        """更新模型在指定提供商下的每日限额余量。"""
        if model_id not in cls._model_provider_quota:
            cls._model_provider_quota[model_id] = {}
        cls._model_provider_quota[model_id][provider_name] = remaining

    @classmethod
    async def record_token_usage(cls, model_id: str, provider_name: str, username: str, tokens: int):
        if tokens <= 0:
            return
        now = time.time()
        await LimitManager.record_model_tokens(model_id, tokens)
        cls._model_token_usages[model_id] = [(t, n) for t, n in cls._model_token_usages[model_id] if now - t < 60]
        cls._model_token_usages[model_id].append((now, tokens))
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return
        for client in pool.clients:
            if client.username == username:
                await client.record_tokens(tokens)
                return

    @classmethod
    def _score_enabled(cls, provider_name: str) -> bool:
        pool = cls._provider_pools.get(provider_name)
        return bool(pool and pool.client_class.__name__ == "CustomProvider")

    @classmethod
    def get_channel_score(cls, provider_name: str) -> float:
        return float(cls._channel_scores.get(provider_name, {}).get("score", 1.0))

    @classmethod
    def record_channel_ttft(cls, provider_name: str, username: str | None, model_id: str, ttft_ms: int) -> None:
        if ttft_ms <= 0 or not cls._score_enabled(provider_name):
            return
        current = cls._channel_scores.get(provider_name, {})
        old_ewma = current.get("ttft_ewma_ms")
        ewma = float(ttft_ms) if old_ewma is None else float(old_ewma) * 0.8 + float(ttft_ms) * 0.2
        score = min(10.0, max(0.1, 1000 / max(ewma, 50)))
        # Track error rate: success count
        recent_requests = current.get("recent_requests", 0) + 1
        recent_failures = current.get("recent_failures", 0)
        if recent_requests > 100:
            recent_requests = 50
            recent_failures = int(recent_failures * 0.5)
        error_rate = recent_failures / recent_requests if recent_requests > 0 else 0.0
        cls._channel_scores[provider_name] = {
            "provider": provider_name,
            "last_account": username,
            "last_model": model_id,
            "ttft_ewma_ms": ewma,
            "score": score,
            "recent_requests": recent_requests,
            "recent_failures": recent_failures,
            "error_rate": error_rate,
            "updated_at": time.time(),
        }

    @classmethod
    def record_channel_failure(cls, provider_name: str | None, username: str | None, reason: str = "") -> None:
        if not provider_name or not cls._score_enabled(provider_name):
            return
        reason = summarize_freeze_reason(reason)
        current = cls._channel_scores.get(provider_name, {})
        score = max(0.1, float(current.get("score", 1.0)) * 0.9)
        # Track error rate: failure count
        recent_requests = current.get("recent_requests", 0) + 1
        recent_failures = current.get("recent_failures", 0) + 1
        if recent_requests > 100:
            recent_requests = 50
            recent_failures = int(recent_failures * 0.5)
        error_rate = recent_failures / recent_requests if recent_requests > 0 else 0.0
        cls._channel_scores[provider_name] = {
            **current,
            "provider": provider_name,
            "last_account": username,
            "score": score,
            "last_failure": reason,
            "recent_requests": recent_requests,
            "recent_failures": recent_failures,
            "error_rate": error_rate,
            "updated_at": time.time(),
        }

    @classmethod
    def _find_account_client(cls, provider_name: str | None, username: str | None) -> AccountClient | None:
        """按 provider_name -> pool -> username 定位 AccountClient。"""
        if not provider_name or not username:
            return None
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return None
        for client in pool.clients:
            if client.username == username:
                return client
        return None

    @classmethod
    def _is_account_level_failure(cls, reason: str) -> bool:
        """判断失败是否归因于账号本身（应计入连续失败惩罚）。

        参数错误 / 请求体非法等 4xx body 不是账号问题，不计入；
        429/超时/5xx/认证/余额/限流类才累加 _consecutive_failures。
        """
        if not reason:
            return True  # 未知原因默认计入，保守降权
        text = summarize_freeze_reason(reason).lower()
        # 明确非账号问题：4xx 客户端参数类
        non_account_markers = (
            "invalid_request", "bad_request", "parameter", "param",
            "context_length", "too long", "model_not_found", "not found",
            "unsupported", "invalid_api", "invalid model",
        )
        if any(m in text for m in non_account_markers):
            return False
        return True

    @classmethod
    def record_account_success(cls, provider_name: str | None, username: str | None, model_id: str | None = None, session_id: str | None = None) -> None:
        """记录一次账号级成功（流式/非流式均计），用于账号级错误率分母。
        与 record_channel_ttft 职责分离：TTFT 仍只在首 token 记，本方法记全量成功。
        成功清零连续失败计数，并记录 session 亲和。"""
        if cls._score_enabled(provider_name):
            client = cls._find_account_client(provider_name, username)
            if client is not None:
                client._recent_success.append(time.time())
                client._consecutive_failures = 0
        cls.record_session_success(session_id, provider_name, username, model_id)

    @classmethod
    def record_account_failure(cls, provider_name: str | None, username: str | None, reason: str = "", session_id: str | None = None) -> None:
        """记录一次账号级失败，用于账号级错误率分子。渠道级冻结逻辑仍由 record_channel_failure 处理。
        账号级失败累加连续计数并触发秒级熔断；session 级记录反亲和。"""
        if cls._score_enabled(provider_name):
            client = cls._find_account_client(provider_name, username)
            if client is not None:
                client._recent_failure.append(time.time())
                if cls._is_account_level_failure(reason):
                    client._consecutive_failures += 1
                    n = client._consecutive_failures
                    if n >= cls.CONSECUTIVE_CIRCUIT_THRESHOLD:
                        seconds = min(
                            cls.CONSECUTIVE_CIRCUIT_MAX,
                            cls.CONSECUTIVE_CIRCUIT_BASE + (n - cls.CONSECUTIVE_CIRCUIT_THRESHOLD) * cls.CONSECUTIVE_CIRCUIT_STEP,
                        )
                        client._failure_cooldown_until = time.time() + seconds
                        client.set_cooldown(seconds, reason=f"consecutive_failures={n}")
        cls.record_session_failure(session_id, provider_name, username)

    @classmethod
    def _account_key(cls, provider_name: str | None, username: str | None) -> str:
        return f"{provider_name or ''}:{username or ''}"

    @classmethod
    def record_session_success(cls, session_id: str | None, provider_name: str | None, username: str | None, model_id: str | None = None) -> None:
        """记录 session → 账号亲和（成功后该 session 倾向复用同一账号），并清除该 session 对该账号的失败记录。"""
        if not session_id:
            return
        key = cls._account_key(provider_name, username)
        cls._session_affinity[session_id] = {
            "account_key": key,
            "last_success_ts": time.time(),
            "model": model_id or "",
        }
        cls._session_failures.get(session_id, {}).pop(key, None)

    @classmethod
    def record_session_failure(cls, session_id: str | None, provider_name: str | None, username: str | None) -> None:
        """记录 session → 账号反亲和（同一 session 在某账号连续失败，下次降权/排除）。"""
        if not session_id:
            return
        key = cls._account_key(provider_name, username)
        sess = cls._session_failures.setdefault(session_id, {})
        rec = sess.get(key, {"count": 0, "last_ts": 0})
        rec["count"] += 1
        rec["last_ts"] = time.time()
        sess[key] = rec

    @classmethod
    def _session_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient) -> float:
        """session 维度系数：反亲和（连续失败降权/排除）× 亲和（成功复用升权）。无 session 或无记录返回 1.0。"""
        if not session_id:
            return 1.0
        factor = 1.0
        now = time.time()
        account_key = cls._account_key(provider_name, account_client.username)
        # 反亲和
        fail_rec = cls._session_failures.get(session_id, {}).get(account_key)
        if fail_rec and now - fail_rec["last_ts"] < cls.SESSION_FAILURE_TTL:
            if fail_rec["count"] >= cls.SESSION_FAILURE_EXCLUDE:
                return 0.0  # 该 session 直接排除此账号
            factor *= 0.3 ** fail_rec["count"]
        # 亲和
        aff = cls._session_affinity.get(session_id)
        if aff and now - aff["last_success_ts"] < cls.SESSION_AFFINITY_TTL and aff["account_key"] == account_key:
            factor *= 1.3
        return factor

    @classmethod
    def cleanup_session_state(cls) -> None:
        """周期性清理过期的 session 亲和/反亲和记录，避免内存泄漏。"""
        now = time.time()
        # 亲和：TTL 外删除
        expired_aff = [sid for sid, rec in cls._session_affinity.items() if now - rec.get("last_success_ts", 0) > cls.SESSION_AFFINITY_TTL]
        for sid in expired_aff:
            cls._session_affinity.pop(sid, None)
        # 反亲和：整 session 最近一次失败超过 TTL 则清空
        for sid in list(cls._session_failures.keys()):
            recs = cls._session_failures[sid]
            for key in list(recs.keys()):
                if now - recs[key].get("last_ts", 0) > cls.SESSION_FAILURE_TTL:
                    recs.pop(key, None)
            if not recs:
                cls._session_failures.pop(sid, None)

    @classmethod
    def _quota_factor(cls, account_client: AccountClient, model_id: str, provider_name: str | None = None) -> float:
        factors = []
        daily_remaining = account_client.daily_requests_remaining
        daily_limit = account_client.daily_requests_limit
        if daily_remaining is not None:
            if daily_remaining <= 0:
                return 0.0
            if daily_limit and daily_limit > 0:
                factors.append(0.5 + min(1.0, daily_remaining / daily_limit))
            else:
                factors.append(1.0 + min(1.0, daily_remaining / 1000))

        model_remaining = account_client.model_daily_remaining.get(model_id)
        if model_remaining is not None:
            if model_remaining <= 0:
                return 0.0
            factors.append(1.0 + min(1.0, model_remaining / 1000))

        result = sum(factors) / len(factors) if factors else 1.0

        # 余量联动保护：按次计费账号日额度快耗尽（<20%）时强制让出，避免被大请求打爆。
        if provider_name and daily_limit and daily_limit > 0 and daily_remaining is not None:
            billing_mode = cls._provider_billing_mode.get(provider_name, "token")
            if billing_mode == "request" and daily_remaining / daily_limit < 0.2:
                result *= 0.3

        return result

    @classmethod
    def _headroom_factor(cls, account_client: AccountClient) -> float:
        now = time.time()
        factors = []
        if account_client.rpm_limit > 0:
            used = len([t for t in account_client._requests if now - t < 60])
            remaining = account_client.rpm_limit - used
            if remaining <= 0:
                return 0.0
            factors.append(0.5 + min(1.0, remaining / account_client.rpm_limit))
        if account_client.tpm_limit > 0:
            used = sum(n for t, n in account_client._token_usages if now - t < 60)
            remaining = account_client.tpm_limit - used
            if remaining <= 0:
                return 0.0
            factors.append(0.5 + min(1.0, remaining / account_client.tpm_limit))
        if account_client.concurrent_limit > 0:
            remaining = account_client.concurrent_limit - account_client.concurrent_used
            if remaining <= 0:
                return 0.0
            factors.append(0.5 + min(1.0, remaining / account_client.concurrent_limit))
        return sum(factors) / len(factors) if factors else 1.0

    @classmethod
    def _frequency_factor(cls, account_client: AccountClient) -> float:
        """短期滑窗频率惩罚：窗口内被选中次数越多分越低。
        0~SOFT_CAP 次为 1.0（不惩罚）；之后线性衰减到 0.3 封底，避免饿死。"""
        now = time.time()
        picks = [t for t in account_client._recent_picks if now - t < cls.PICK_WINDOW_SECONDS]
        account_client._recent_picks = picks  # 顺手清理过期时间戳
        n = len(picks)
        if n <= cls.PICK_SOFT_CAP:
            return 1.0
        excess = n - cls.PICK_SOFT_CAP
        return max(0.3, 1.0 - excess * 0.15)

    @classmethod
    def _account_error_rate(cls, account_client: AccountClient) -> float:
        """账号级错误率：ERROR_WINDOW_SECONDS 滑窗内 failure / (success + failure)。"""
        now = time.time()
        s = [t for t in account_client._recent_success if now - t < cls.ERROR_WINDOW_SECONDS]
        f = [t for t in account_client._recent_failure if now - t < cls.ERROR_WINDOW_SECONDS]
        account_client._recent_success = s
        account_client._recent_failure = f
        total = len(s) + len(f)
        return len(f) / total if total > 0 else 0.0

    @classmethod
    def _candidate_weight(cls, provider_name: str, account_client: AccountClient, model_id: str) -> dict:
        channel_score = cls.get_channel_score(provider_name)
        priority_factor = 1 / (1 + max(0, account_client.priority))
        quota_factor = cls._quota_factor(account_client, model_id, provider_name)
        headroom_factor = cls._headroom_factor(account_client)
        score = account_client.weight * priority_factor * channel_score * quota_factor * headroom_factor
        return {
            "score": score,
            "channel_score": channel_score,
            "priority_factor": priority_factor,
            "quota_factor": quota_factor,
            "headroom_factor": headroom_factor,
            "weight": account_client.weight,
        }

    @classmethod
    def _weighted_pick(cls, candidates: list[dict]) -> dict:
        total = sum(max(0.0, c["route_info"]["score"]) for c in candidates)
        if total <= 0:
            return random.choice(candidates)
        target = random.uniform(0, total)
        cursor = 0.0
        for candidate in candidates:
            cursor += max(0.0, candidate["route_info"]["score"])
            if cursor >= target:
                return candidate
        return candidates[-1]

    @classmethod
    def _intelligent_score(cls, provider_name: str, account_client: AccountClient, model_id: str, session_id: str | None = None) -> dict:
        """智能评分：多维度加权（速度、错误率、余额、优先级、权重）。"""
        # Check frozen
        if account_client.is_frozen:
            return {"score": 0, "frozen": True}
        # 连续失败秒级熔断：熔断期内不参与选择
        if account_client._failure_cooldown_until > time.time():
            return {"score": 0, "consecutive_cooldown": True}
        # Check balance
        if account_client.balance is not None and account_client.balance_threshold > 0:
            if account_client.balance < account_client.balance_threshold:
                return {"score": 0, "frozen": True, "balance_low": True}
        # Speed score (0-1)
        channel_data = cls._channel_scores.get(provider_name, {})
        ttft_ewma = channel_data.get("ttft_ewma_ms")
        if ttft_ewma and ttft_ewma > 0:
            speed_score = min(1.0, max(0.0, 1000 / ttft_ewma / 10))
        else:
            speed_score = 0.5
        # Error score (0-1) — 账号级错误率，修复分母不对称 + 时间窗口过期
        error_rate = cls._account_error_rate(account_client)
        # 连续失败指数降权：连续报错比间隔报错惩罚更重
        consecutive_factor = cls.CONSECUTIVE_DECAY_INTELLIGENT ** account_client._consecutive_failures
        error_score = max(0.0, 1.0 - error_rate) * consecutive_factor
        # Balance score (0-1)
        if account_client.balance is not None and account_client.balance_threshold > 0:
            balance_score = min(1.0, max(0.0, account_client.balance / max(account_client.balance_threshold, 1)))
        else:
            balance_score = 1.0
        # Priority score (0-1), higher priority = higher score
        priority_score = 1.0 / (1 + max(0, account_client.priority))
        # Weight score (0-1)
        weight_score = min(1.0, account_client.weight / 100)
        # Quota and headroom
        quota_score = cls._quota_factor(account_client, model_id, provider_name)
        headroom_score = cls._headroom_factor(account_client)
        # Frequency penalty — 用多了降权（短期滑窗），打破粘性
        frequency_score = cls._frequency_factor(account_client)
        # Session 维度：亲和（成功复用升权）/ 反亲和（连续失败降权/排除）
        session_score = cls._session_factor(session_id, provider_name, account_client)
        # Total score — priority 提到 25%，用多了/接近限流的账号被乘性因子压低
        total_score = (
            speed_score * 0.20 +
            error_score * 0.25 +
            balance_score * 0.15 +
            priority_score * 0.25 +
            weight_score * 0.15
        ) * quota_score * headroom_score * frequency_score * session_score
        return {
            "score": total_score,
            "speed_score": speed_score,
            "error_score": error_score,
            "balance_score": balance_score,
            "priority_score": priority_score,
            "weight_score": weight_score,
            "quota_score": quota_score,
            "headroom_score": headroom_score,
            "frequency_score": frequency_score,
            "consecutive_failures": account_client._consecutive_failures,
            "consecutive_factor": consecutive_factor,
            "session_score": session_score,
            "frozen": False,
        }

    @classmethod
    def _fast_intelligent_score(cls, provider_name: str, account_client: AccountClient, model_id: str, session_id: str | None = None) -> dict:
        """快速智能评分：速度权重 0.7，其他维度 0.3。"""
        # Check frozen
        if account_client.is_frozen:
            return {"score": 0, "frozen": True}
        # 连续失败秒级熔断：熔断期内不参与选择
        if account_client._failure_cooldown_until > time.time():
            return {"score": 0, "consecutive_cooldown": True}
        # Check balance
        if account_client.balance is not None and account_client.balance_threshold > 0:
            if account_client.balance < account_client.balance_threshold:
                return {"score": 0, "frozen": True, "balance_low": True}
        # Speed score (0-1)
        channel_data = cls._channel_scores.get(provider_name, {})
        ttft_ewma = channel_data.get("ttft_ewma_ms")
        if ttft_ewma and ttft_ewma > 0:
            speed_score = min(1.0, max(0.0, 1000 / ttft_ewma / 10))
        else:
            speed_score = 0.5
        # Error score (0-1) — 账号级错误率
        error_rate = cls._account_error_rate(account_client)
        # 连续失败指数降权：速度优先策略对失败更不宽容，衰减更激进
        consecutive_factor = cls.CONSECUTIVE_DECAY_FAST ** account_client._consecutive_failures
        error_score = max(0.0, 1.0 - error_rate) * consecutive_factor
        # Balance score (0-1)
        if account_client.balance is not None and account_client.balance_threshold > 0:
            balance_score = min(1.0, max(0.0, account_client.balance / max(account_client.balance_threshold, 1)))
        else:
            balance_score = 1.0
        # Priority score (0-1)
        priority_score = 1.0 / (1 + max(0, account_client.priority))
        # Weight score (0-1)
        weight_score = min(1.0, account_client.weight / 100)
        # Quota and headroom
        quota_score = cls._quota_factor(account_client, model_id, provider_name)
        headroom_score = cls._headroom_factor(account_client)
        # Frequency penalty
        frequency_score = cls._frequency_factor(account_client)
        # Session 维度：亲和 / 反亲和
        session_score = cls._session_factor(session_id, provider_name, account_client)
        # Total score: speed 主导（0.67），priority 微调到 0.08
        total_score = (
            speed_score * 0.67 +
            error_score * 0.10 +
            balance_score * 0.10 +
            priority_score * 0.08 +
            weight_score * 0.05
        ) * quota_score * headroom_score * frequency_score * session_score
        return {
            "score": total_score,
            "speed_score": speed_score,
            "error_score": error_score,
            "balance_score": balance_score,
            "priority_score": priority_score,
            "weight_score": weight_score,
            "quota_score": quota_score,
            "headroom_score": headroom_score,
            "frequency_score": frequency_score,
            "consecutive_failures": account_client._consecutive_failures,
            "consecutive_factor": consecutive_factor,
            "session_score": session_score,
            "frozen": False,
        }

    @classmethod
    def _close_score_random_pick(cls, candidates: list[dict]) -> dict:
        """评分相近时（差距 5% 内）随机选择。"""
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        # Sort by score descending
        sorted_candidates = sorted(candidates, key=lambda c: c["route_info"]["score"], reverse=True)
        top_score = sorted_candidates[0]["route_info"]["score"]
        # Find candidates within 5% of top score
        threshold = top_score * 0.95
        close_candidates = [c for c in sorted_candidates if c["route_info"]["score"] >= threshold]
        if len(close_candidates) > 1:
            return random.choice(close_candidates)
        return sorted_candidates[0]

    @classmethod
    async def _candidate_models(cls, model_id: str, route: dict | None = None) -> list[str]:
        if await config.Config.is_model_group(model_id):
            group_models = await config.Config.get_model_group_models(model_id)
            return [m for m in group_models if await has_explicit_metadata(m) and cls._model_routes.get(m)]
        return [model_id]

    @classmethod
    def _pick_start_index(cls, strategy: str, member_count: int) -> int:
        if member_count <= 0:
            return 0
        if strategy == "random_member":
            return random.randrange(member_count)
        return 0

    @classmethod
    def _route_entries(cls, route: dict | None) -> list[dict]:
        if not route:
            return []
        entries = route.get("entries")
        if isinstance(entries, list) and entries:
            return [
                {"provider": (entry.get("provider") or "").strip(), "account": (entry.get("account") or entry.get("username") or "").strip()}
                for entry in entries if isinstance(entry, dict) and (entry.get("provider") or "").strip()
            ]
        provider = (route.get("provider") or "").strip()
        if not provider:
            return []
        return [{"provider": provider, "account": (route.get("account") or route.get("username") or "").strip()}]

    @classmethod
    def _operation_spec(cls, operation: str | None) -> dict | None:
        if not operation or operation == "chat":
            return None
        return _MEDIA_OPERATION_CONFIG.get(operation)

    @classmethod
    def _provider_supports_operation(cls, provider: BaseProvider, provider_name: str, operation: str | None) -> bool:
        spec = cls._operation_spec(operation)
        if not spec:
            return True
        method_name = spec["method"]
        provider_method = getattr(type(provider), method_name, None)
        base_method = getattr(BaseProvider, method_name, None)
        return provider_method is not None and provider_method is not base_method

    @staticmethod
    def _metadata_allows_operation(metadata: dict | None, operation: str | None) -> bool:
        if not operation or operation == "chat":
            return True
        spec = _MEDIA_OPERATION_CONFIG.get(operation)
        if not spec:
            return True
        metadata = metadata or {}
        output_modalities = metadata.get("output_modalities")
        if isinstance(output_modalities, list) and output_modalities:
            return spec["modality"] in output_modalities
        return True

    @classmethod
    async def _route_supports_operation(cls, model_route: dict, routed_model: str, operation: str | None) -> bool:
        spec = cls._operation_spec(operation)
        if not spec:
            return True
        extra = model_route.get("extra_config") if isinstance(model_route.get("extra_config"), dict) else {}
        modalities = extra.get("output_modalities") or extra.get("modalities")
        if isinstance(modalities, list) and modalities and spec["modality"] not in modalities:
            return False
        metadata, is_default_only = await get_model_metadata(routed_model)
        return True if is_default_only else cls._metadata_allows_operation(metadata, operation)

    @classmethod
    def _format_skip_reasons(cls, reasons: dict[str, int], limit: int = 6) -> str:
        labels = {
            "no_model_route": "模型未配置 provider_models 路由",
            "entry_provider_missing": "专用线路 provider 不在模型路由中",
            "model_tpm_limited": "模型达到 TPM 限制",
            "operation_mismatch": "output_modalities 不匹配当前媒体操作",
            "group_provider_filtered": "模型组 provider 白/黑名单过滤",
            "api_key_provider_filtered": "API Key provider 白/黑名单过滤",
            "provider_quota_limited": "provider 模型配额不足",
            "provider_pool_missing": "provider 未启用或账号池不存在",
            "provider_method_missing": "provider 未实现媒体生成方法",
            "system_model_unsupported": "provider 不支持该模型",
            "entry_account_mismatch": "专用线路账号不匹配",
            "excluded_account": "账号已在重试中排除",
            "account_unavailable": "账号限流、冷却、未初始化或不可接收请求",
            "candidate_score_zero": "候选账号权重或余量为 0",
        }
        items = [(key, count) for key, count in reasons.items() if count > 0]
        if not items:
            return ""
        items.sort(key=lambda item: item[1], reverse=True)
        return "；".join(f"{labels.get(key, key)} x{count}" for key, count in items[:limit])

    @classmethod
    def _media_unavailable_detail(cls, model_id: str, operation: str | None, reasons: dict[str, int], prefix: str | None = None) -> str:
        if not operation or operation == "chat":
            return prefix or f"模型 '{model_id}' 所有账号不可用"
        spec = cls._operation_spec(operation) or {}
        modality = spec.get("modality") or operation
        reason_text = cls._format_skip_reasons(reasons)
        base = prefix or f"模型 '{model_id}' 没有可用于 {operation} 的账号"
        detail = f"{base}：已按 output_modalities={modality} 筛选"
        if reason_text:
            detail += f"；{reason_text}"
        return detail

    @classmethod
    async def pick_operation_compatible_route(cls, model_id: str, routes: list[dict], operation: str | None) -> tuple[dict | None, list[str]]:
        if not routes or not cls._operation_spec(operation):
            return (routes[0] if routes else None), []
        diagnostics = []
        for route in routes:
            entries = cls._route_entries(route)
            if not entries:
                diagnostics.append(f"route {route.get('id') or '*'} 无有效 provider entry")
                continue
            route_reasons = []
            for entry in entries:
                provider = entry.get("provider")
                matched_model_routes = [r for r in (cls._model_routes.get(model_id) or []) if r.get("provider") == provider]
                if not matched_model_routes:
                    route_reasons.append(f"{provider}: 模型未配置到该 provider")
                    continue
                operation_routes = [r for r in matched_model_routes if await cls._route_supports_operation(r, model_id, operation)]
                if not operation_routes:
                    route_reasons.append(f"{provider}: output_modalities 不匹配 {operation}")
                    continue
                pool = cls._provider_pools.get(provider)
                if not pool or not pool.clients:
                    route_reasons.append(f"{provider}: provider 未启用或无账号")
                    continue
                if not any(cls._provider_supports_operation(c.provider, provider, operation) for c in pool.clients):
                    method = (cls._operation_spec(operation) or {}).get("method") or operation
                    route_reasons.append(f"{provider}: provider 未实现 {method}")
                    continue
                return route, diagnostics
            diagnostics.append(f"route {route.get('id') or '*'} 跳过：" + "；".join(route_reasons))
        return None, diagnostics

    # ── 候选收集（提取为独立方法，所有策略共用）──────────────────────

    @classmethod
    async def _collect_candidates(
        cls,
        model_id: str,
        candidate_models: list[str],
        exclude_accounts: list,
        messages: list[dict] | None,
        operation: str | None,
        group_whitelist: set,
        group_blacklist: set,
        key_whitelist: set,
        key_blacklist: set,
        route: dict | None = None,
        restrict_to_entries: list[dict] | None = None,
    ) -> tuple[list[dict], list[str], dict[str, int]]:
        """收集所有可用候选（provider, account）。

        Args:
            restrict_to_entries: 限制只收集这些 provider/account 的候选（用于专用线路和模型组+专用线路交互）
        """
        now = time.time()
        route_type = "route" if route else "smart"
        candidates = []
        tpm_limited_models = []
        skip_reasons: dict[str, int] = defaultdict(int)

        # 专用线路 provider 集合（用于过滤）
        route_provider_set = None
        if restrict_to_entries:
            route_provider_set = {e.get("provider") for e in restrict_to_entries if e.get("provider")}

        for routed_model in candidate_models:
            routes = cls._model_routes.get(routed_model) or []
            if not routes:
                skip_reasons["no_model_route"] += 1
                continue
            if not await cls._model_tpm_available(routed_model):
                tpm_limited_models.append(routed_model)
                skip_reasons["model_tpm_limited"] += 1
                continue

            for model_route in routes:
                if not await cls._route_supports_operation(model_route, routed_model, operation):
                    skip_reasons["operation_mismatch"] += 1
                    continue
                provider_name = model_route.get("provider")
                upstream_model_id = model_route.get("upstream_model_id") or routed_model

                # 专用线路过滤：只取线路内的 provider
                if route_provider_set and provider_name not in route_provider_set:
                    skip_reasons["entry_provider_missing"] += 1
                    continue
                # 模型组白名单/黑名单
                if group_whitelist and provider_name not in group_whitelist:
                    skip_reasons["group_provider_filtered"] += 1
                    continue
                if group_blacklist and provider_name in group_blacklist:
                    skip_reasons["group_provider_filtered"] += 1
                    continue
                # API Key 白名单/黑名单
                if key_whitelist and provider_name not in key_whitelist:
                    skip_reasons["api_key_provider_filtered"] += 1
                    continue
                if key_blacklist and provider_name in key_blacklist:
                    skip_reasons["api_key_provider_filtered"] += 1
                    continue
                if not cls._model_provider_quota_available(routed_model, provider_name):
                    skip_reasons["provider_quota_limited"] += 1
                    continue
                pool = cls._provider_pools.get(provider_name)
                if not pool:
                    skip_reasons["provider_pool_missing"] += 1
                    continue

                for account_client in pool.clients:
                    if not cls._provider_supports_operation(account_client.provider, provider_name, operation):
                        skip_reasons["provider_method_missing"] += 1
                        continue
                    supports_system_model = getattr(account_client.provider, "supports_system_model", None)
                    if supports_system_model and not supports_system_model(routed_model):
                        skip_reasons["system_model_unsupported"] += 1
                        continue
                    if (provider_name, account_client.username) in exclude_accounts:
                        skip_reasons["excluded_account"] += 1
                        continue
                    # 选择阶段过滤：冻结 + 冷却 + RPM + TPM（不含并发，并发在 reserve 时检查）
                    if account_client.is_frozen:
                        skip_reasons["account_frozen"] += 1
                        continue
                    if now < account_client._cooldown_until:
                        skip_reasons["account_cooldown"] += 1
                        continue
                    if account_client.rpm_limit > 0:
                        recent = len([t for t in account_client._requests if now - t < 60])
                        if recent >= account_client.rpm_limit:
                            skip_reasons["account_rpm_limited"] += 1
                            continue
                    if account_client.tpm_limit > 0:
                        used = sum(n for t, n in account_client._token_usages if now - t < 60)
                        if used >= account_client.tpm_limit:
                            skip_reasons["account_tpm_limited"] += 1
                            continue

                    route_info = {
                        "provider": provider_name,
                        "account": account_client.username,
                        "requested_model": model_id,
                        "routed_model": routed_model,
                        "public_model_id": routed_model,
                        "upstream_model_id": upstream_model_id,
                        "route_type": route_type,
                        "operation": operation or "chat",
                        "score": 1.0,
                    }
                    if route:
                        route_info["route_id"] = route.get("id")
                    candidates.append({
                        "provider_name": provider_name,
                        "account_client": account_client,
                        "routed_model": routed_model,
                        "upstream_model_id": upstream_model_id,
                        "route_info": route_info,
                    })
        return candidates, tpm_limited_models, dict(skip_reasons)

    # ── 6 种选择策略（每种一个独立方法）──────────────────────

    @classmethod
    async def _select_sequential(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """顺序：按优先级从小到大，同优先级按权重从大到小，取第一个。"""
        if not candidates:
            return None
        sorted_candidates = sorted(
            candidates,
            key=lambda c: (c["account_client"].priority, -c["account_client"].weight)
        )
        return sorted_candidates[0]

    @classmethod
    async def _select_channel_random(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """渠道随机：先随机一个渠道（provider），取该渠道第一个候选。"""
        if not candidates:
            return None
        by_provider: dict[str, list[dict]] = defaultdict(list)
        for c in candidates:
            by_provider[c["provider_name"]].append(c)
        provider_names = list(by_provider.keys())
        random.shuffle(provider_names)
        for pname in provider_names:
            group = by_provider[pname]
            group.sort(key=lambda c: (c["account_client"].priority, -c["account_client"].weight))
            return group[0]
        return None

    @classmethod
    async def _select_model_random(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """模型随机：先随机一个模型，在该模型内走渠道随机。"""
        if not candidates:
            return None
        by_model: dict[str, list[dict]] = defaultdict(list)
        for c in candidates:
            by_model[c["routed_model"]].append(c)
        model_names = list(by_model.keys())
        random.shuffle(model_names)
        for mname in model_names:
            result = await cls._select_channel_random(by_model[mname], messages, session_id)
            if result:
                return result
        return None

    @classmethod
    async def _select_all_random(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """全部随机：随机选一个。"""
        if not candidates:
            return None
        return random.choice(candidates)

    @classmethod
    def _estimate_prompt_tokens(cls, messages: list[dict] | None, model_id: str = "") -> int:
        """估算 prompt token：复用主流程 tokenizer（按模型规则选 tiktoken），短请求退化为字符粗估避免开销。"""
        if not messages:
            return 0
        total_chars = sum(len(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
        if total_chars < 500:
            # 短请求走快速路径，字符粗估即可
            return total_chars // 3
        total = 0
        for m in messages:
            if isinstance(m, dict):
                total += estimate_request_part_tokens(model_id, m.get("content"))
        return total

    @classmethod
    def _billing_preference(cls, provider_name: str, messages: list[dict] | None, model_id: str = "") -> float:
        """计费偏好系数：连续平滑曲线，2000 token 为 token/request 计费的交叉点。

        token 计费账号：请求越大越不划算 → 偏好随 token 上升而下降（1.2 → 0.3）
        request 计费账号：请求越大越划算 → 偏好随 token 上升而上升（0.8 → 2.0）
        取代旧的硬编码阈值分档（<1000 / >4000 / 中间 1.0 死区）。
        """
        billing_mode = cls._provider_billing_mode.get(provider_name, "token")
        if not messages:
            return 1.0
        estimated_tokens = cls._estimate_prompt_tokens(messages, model_id)
        # 2000 token 为交叉点；ratio 钳制在 [0, 3]
        ratio = max(0.0, min(3.0, estimated_tokens / 2000.0))
        if billing_mode == "token":
            return 1.2 - 0.3 * ratio          # 1.2 → 0.3
        return 0.8 + 0.4 * ratio              # 0.8 → 2.0（request 计费）

    @classmethod
    async def _select_intelligent(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """智能选择：多维度评分，速度 25% + 错误率 25% + 余额 20% + 优先级 15% + 权重 15%。"""
        if not candidates:
            return None
        for c in candidates:
            score_info = cls._intelligent_score(c["provider_name"], c["account_client"], c["routed_model"], session_id)
            billing_factor = cls._billing_preference(c["provider_name"], messages, c["routed_model"])
            c["route_info"]["score"] = score_info.get("score", 0) * billing_factor
        valid = [c for c in candidates if c["route_info"]["score"] > 0]
        if not valid:
            return None
        return cls._close_score_random_pick(valid)

    @classmethod
    async def _select_fast_intelligent(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """智能快速选择：速度优先（70%），没有速度数据的也有机会。"""
        if not candidates:
            return None
        for c in candidates:
            score_info = cls._fast_intelligent_score(c["provider_name"], c["account_client"], c["routed_model"], session_id)
            billing_factor = cls._billing_preference(c["provider_name"], messages, c["routed_model"])
            c["route_info"]["score"] = score_info.get("score", 0) * billing_factor
        valid = [c for c in candidates if c["route_info"]["score"] > 0]
        if not valid:
            return None
        return cls._close_score_random_pick(valid)

    @classmethod
    async def _try_reserve(cls, candidate: dict, messages: list[dict] | None) -> tuple[BaseProvider, str, AccountClient] | None:
        """尝试占位，成功返回 (provider, provider_name, account_client)。"""
        if await candidate["account_client"].reserve(candidate["routed_model"], messages):
            candidate["account_client"].last_route_info = candidate["route_info"]
            candidate["account_client"]._recent_picks.append(time.time())  # 频率惩罚：记录被选中
            return candidate["account_client"].provider, candidate["provider_name"], candidate["account_client"]
        return None

    # ── 主选择方法（重构后）──────────────────────

    @classmethod
    async def _get_available_client_with_provider(
        cls,
        model_id: str,
        exclude_accounts: list[tuple[str, str]] = None,
        messages: list[dict] | None = None,
        route: dict | None = None,
        api_key: str | None = None,
        operation: str | None = None,
        session_id: str | None = None,
    ) -> tuple[BaseProvider, str, AccountClient]:
        """获取模型的可用客户端及提供商名称"""
        exclude_accounts = exclude_accounts or []
        is_group = await config.Config.is_model_group(model_id)

        # 1. 判断模型类型，确定策略
        if route:
            strategy = route.get("selection_strategy", "sequential")
        elif is_group:
            strategy = await config.Config.get_model_group_strategy(model_id)
        else:
            strategy = "sequential"

        # 2. 解析候选模型
        candidate_models = await cls._candidate_models(model_id, route)
        if not candidate_models:
            raise HTTPException(status_code=400, detail=f"模型 `{model_id}` 不存在或模型组为空")

        # 3. 白名单/黑名单
        group_whitelist, group_blacklist = (set(), set())
        if is_group:
            group_whitelist, group_blacklist = await config.Config.get_model_group_provider_filter(model_id)
        key_whitelist, key_blacklist = await config.Config.get_api_key_provider_filter(api_key)

        # 策略方法映射
        strategy_methods = {
            "sequential": cls._select_sequential,
            "random_member": cls._select_channel_random,
            "model_random": cls._select_model_random,
            "random_all": cls._select_all_random,
            "intelligent": cls._select_intelligent,
            "fast_intelligent": cls._select_fast_intelligent,
        }
        select_fn = strategy_methods.get(strategy, cls._select_sequential)

        # 4. 根据模型类型收集候选并选择
        route_entries = cls._route_entries(route)

        if route:
            # ── 专用线路 ──
            merged_reasons: dict[str, int] = defaultdict(int)
            tpm_limited_all = []
            for entry in route_entries:
                candidates, tpm_limited, reasons = await cls._collect_candidates(
                    model_id, candidate_models, exclude_accounts, messages, operation,
                    group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                    route=route, restrict_to_entries=[entry],
                )
                for k, v in reasons.items():
                    merged_reasons[k] += v
                tpm_limited_all.extend(tpm_limited)
                if not candidates:
                    continue
                selected = await select_fn(candidates, messages, session_id)
                if selected:
                    reserved = await cls._try_reserve(selected, messages)
                    if reserved:
                        return reserved
            entries_desc = ", ".join(f"{e.get('provider')}/{e.get('account') or '*'}" for e in route_entries) or "*"
            prefix = f"模型 '{model_id}' 专用线路不可用: {entries_desc}"
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons), prefix))

        if is_group and strategy == "model_random":
            # ── 模型随机：先随机模型，再在该模型内走渠道随机 ──
            shuffled_models = list(candidate_models)
            random.shuffle(shuffled_models)
            merged_reasons: dict[str, int] = defaultdict(int)
            for member_model in shuffled_models:
                candidates, _, reasons = await cls._collect_candidates(
                    model_id, [member_model], exclude_accounts, messages, operation,
                    group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                )
                for k, v in reasons.items():
                    merged_reasons[k] += v
                if not candidates:
                    continue
                selected = await cls._select_channel_random(candidates, messages)
                if selected:
                    reserved = await cls._try_reserve(selected, messages)
                    if reserved:
                        return reserved
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons)))

        if is_group:
            # ── 模型组（其他策略）──
            all_candidates = []
            tpm_limited_all = []
            merged_reasons: dict[str, int] = defaultdict(int)
            for member_model in candidate_models:
                candidates, tpm_limited, reasons = await cls._collect_candidates(
                    model_id, [member_model], exclude_accounts, messages, operation,
                    group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                )
                all_candidates.extend(candidates)
                tpm_limited_all.extend(tpm_limited)
                for k, v in reasons.items():
                    merged_reasons[k] += v

            if not all_candidates:
                if tpm_limited_all and len(tpm_limited_all) == len(candidate_models):
                    raise NoAvailableAccountError(status_code=429, detail=f"模型 '{model_id}' 达到 TPM 限制")
                raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons)))

            selected = await select_fn(all_candidates, messages, session_id)
            if selected:
                reserved = await cls._try_reserve(selected, messages)
                if reserved:
                    return reserved
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons)))

        # ── 普通模型 ──
        candidates, tpm_limited, reasons = await cls._collect_candidates(
            model_id, candidate_models, exclude_accounts, messages, operation,
            group_whitelist, group_blacklist, key_whitelist, key_blacklist,
        )
        if not candidates:
            if tpm_limited and len(tpm_limited) == len(candidate_models):
                raise NoAvailableAccountError(status_code=429, detail=f"模型 '{model_id}' 达到 TPM 限制")
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, reasons))

        selected = await select_fn(candidates, messages, session_id)
        if selected:
            reserved = await cls._try_reserve(selected, messages)
            if reserved:
                return reserved
        return await cls._get_available_client_with_provider(model_id, exclude_accounts, messages, route, api_key, operation)

    @classmethod
    async def get_client(cls, model_id: str) -> BaseProvider | None:
        """轮询获取模型的可用客户端"""
        client, _, account_client = await cls._get_available_client_with_provider(model_id)
        await account_client.release()
        return client

    @classmethod
    async def get_client_with_provider(cls, model_id: str, exclude_accounts: list[tuple[str, str]] = None) -> tuple[BaseProvider, str]:
        """轮询获取模型的可用客户端及提供商名称，支持排除账号"""
        client, provider_name, account_client = await cls._get_available_client_with_provider(model_id, exclude_accounts)
        await account_client.release()
        return client, provider_name

    @classmethod
    async def acquire_client_with_provider(
        cls,
        model_id: str,
        exclude_accounts: list[tuple[str, str]] = None,
        messages: list[dict] | None = None,
        route: dict | None = None,
        api_key: str | None = None,
        operation: str | None = None,
        session_id: str | None = None,
    ) -> tuple[BaseProvider, str, AccountClient]:
        """获取模型客户端并保留账号并发占用，调用方需 release"""
        return await cls._get_available_client_with_provider(model_id, exclude_accounts, messages, route, api_key, operation, session_id)

    @classmethod
    async def get_model_group_available_members(cls, model_id: str) -> list[str]:
        if not await config.Config.is_model_group(model_id):
            return []
        group_models = await config.Config.get_model_group_models(model_id)
        return [m for m in group_models if await has_explicit_metadata(m) and cls._model_routes.get(m)]

    @classmethod
    def get_model_providers(cls, model_id: str) -> list[str]:
        """获取模型对应的提供商列表"""
        return cls.get_model_route_providers(model_id)

    @classmethod
    def get_provider_names(cls) -> list[str]:
        """获取所有提供商名称"""
        return list(cls._provider_pools.keys())

    @classmethod
    def get_provider_pool(cls, provider_name: str) -> ProviderPool:
        """获取提供商账号池"""
        return cls._provider_pools.get(provider_name)

    @classmethod
    def get_model_info(cls, model_id: str) -> dict | None:
        """获取模型信息"""
        for model in cls._models:
            if model.get("id") == model_id:
                return model
        return None

    @classmethod
    async def update_account_quota_from_headers(cls, provider_name: str, username: str, headers: dict, model_id: str | None = None):
        """通过 provider + username 更新账号配额（大小写不敏感）"""
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return
        for client in pool.clients:
            if client.username == username:
                await client.provider.update_quota_from_headers(headers, model_id)
                # 同步 AccountClient provider-reported 字段
                client.sync_provider_quota()
                return
