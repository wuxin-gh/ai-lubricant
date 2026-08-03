"""速率限制和账号池管理"""
import asyncio
import contextvars
import hashlib
import json
import random
import time
import traceback
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from loguru import logger

import config
import model_catalog
from db import PostgresClient
from channel import Channel
from limit_policy_store import get_effective_provider_policy, get_effective_provider_policy_sync, match_freeze_rules, normalize_freeze_policy
from limits import LimitManager
from limits.manager import (
    ROUTING_AUX_REDIS_TIMEOUT_SECONDS,
    _freeze_account_local_and_broadcast,
    aux_redis_call,
    begin_routing_redis_scope,
    end_routing_redis_scope,
    routing_redis_call,
    routing_redis_state,
)
from limits.backend import RedisLimitBackend
from model_metadata import FALLBACK_DEFAULT_MODEL_METADATA, apply_model_metadata, get_model_metadata, has_explicit_metadata, _mutable
from providers.base import BaseProvider
from providers.custom import CustomProvider
from usage_utils import estimate_request_part_tokens


def _unsupported_snapshot_keyword(exc: TypeError) -> bool:
    message = str(exc)
    return "unexpected keyword argument" in message and "snapshot" in message


async def _catalog_call(callable_, *args, snapshot):
    """Call snapshot-aware APIs while preserving legacy monkeypatched tests."""
    try:
        return await callable_(*args, snapshot=snapshot)
    except TypeError as exc:
        if not _unsupported_snapshot_keyword(exc):
            raise
        return await callable_(*args)


async def _catalog_method_call(callable_, *args, snapshot, **kwargs):
    """Snapshot-aware call helper for overridable internal selection methods."""
    try:
        return await callable_(*args, snapshot=snapshot, **kwargs)
    except TypeError as exc:
        if not _unsupported_snapshot_keyword(exc):
            raise
        return await callable_(*args, **kwargs)


_MEDIA_OPERATION_CONFIG = {
    "image_generation": {"method": "generate_image", "modality": "image"},
    "video_generation": {"method": "generate_video", "modality": "video"},
    "tts_generation": {"method": "generate_speech", "modality": "audio"},
}

# 冻结/冷却原因在下游（Redis 冷却记录、内存 cooldown_reason、日志、管理端展示）展示时的最大长度。
# 数据库请求日志仍记录完整错误，这里只截取关键字段，避免整段上游响应体到处透传。
_FREEZE_REASON_MAX_LENGTH = 200

_ROUTING_TIMING: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "routing_timing", default=None
)


def begin_routing_timing(timing: dict | None = None):
    timing = timing if isinstance(timing, dict) else {}
    return _ROUTING_TIMING.set(timing)


def end_routing_timing(token) -> None:
    _ROUTING_TIMING.reset(token)


def _routing_stage_started() -> float:
    return time.monotonic()


def _record_routing_stage(name: str, started: float) -> None:
    timing = _ROUTING_TIMING.get()
    if timing is None:
        return
    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    timing[name] = int(timing.get(name) or 0) + elapsed_ms


def _record_routing_stage_once(name: str, started: float) -> None:
    timing = _ROUTING_TIMING.get()
    if timing is None or name in timing:
        return
    timing[name] = max(0, int((time.monotonic() - started) * 1000))


async def _timed_routing_call(name: str, awaitable):
    started = _routing_stage_started()
    try:
        return await awaitable
    finally:
        _record_routing_stage(name, started)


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
    """API Key request, token, and concurrency limiter（触线即拒绝 + 固定窗口计数）。"""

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

    # 触线即拒绝语义（与账号侧"触线即冻结"同构，只是 API Key 越线直接 429 而非冻结账号）：
    # 入口只判内存 blocked_until 布尔（pubsub 同步）；计数走 Redis 固定窗口，越线设 blocked + 广播。
    # 并发保留 Redis 原子占用。token 瞬时超发可接受。
    _blocked_until: dict[str, dict[str, float]] = defaultdict(dict)  # subject -> {field: 到期时间戳}

    @classmethod
    def _window_ttl(cls, window_seconds: int, now: float) -> int:
        """把滑窗秒数映射成固定窗口 TTL：日/周对齐到自然边界，其余用原秒数。"""
        if window_seconds >= 7 * 86400:
            dt = datetime.fromtimestamp(now)
            days_ahead = 7 - dt.weekday()
            nxt = (dt + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
            return max(1, int((nxt - dt).total_seconds()))
        if window_seconds >= 86400:
            dt = datetime.fromtimestamp(now)
            nxt = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return max(1, int((nxt - dt).total_seconds()))
        return window_seconds

    @classmethod
    def _is_blocked(cls, subject: str, now: float) -> bool:
        blocks = cls._blocked_until.get(subject)
        if not blocks:
            return False
        for field in list(blocks.keys()):
            if blocks[field] <= now:
                del blocks[field]
        return bool(blocks)

    @classmethod
    def _set_blocked(cls, subject: str, field: str, ttl: int, now: float) -> None:
        cls._blocked_until[subject][field] = now + ttl
        try:
            import runtime_sync
            asyncio.create_task(runtime_sync.publish(
                runtime_sync.EVENT_APIKEY, subject,
                extra={"blocked_field": field, "until": now + ttl},
            ))
        except Exception:
            pass

    @classmethod
    def apply_block_event(cls, subject: str, field: str, until: float) -> None:
        """pubsub apikey-block 事件落到本实例内存。"""
        cls._blocked_until[subject][field] = until

    @classmethod
    def clear_block_event(cls, subject: str, field: str) -> None:
        """pubsub apikey-block 回源发现 Redis 已无该 block 时，清本实例内存。"""
        blocks = cls._blocked_until.get(subject)
        if blocks is None:
            return
        blocks.pop(field, None)
        if not blocks:
            cls._blocked_until.pop(subject, None)

    @classmethod
    async def acquire(cls, api_key: str) -> dict:
        """预占：入口只判内存 blocked 布尔 + 并发原子占用；请求计数固定窗口累加，越线设 blocked。"""
        subject = cls._subject(api_key)
        now = time.time()
        if cls._is_blocked(subject, now):
            raise HTTPException(status_code=429, detail="API Key rate limit exceeded")

        limits = await cls._limits(api_key)
        lease = {"subject": subject, "lease_id": f"api-key-lease:{uuid.uuid4().hex}", "concurrency_acquired": False}
        concurrent_limit = limits["concurrent_requests"]
        if concurrent_limit > 0:
            acquired = await RedisLimitBackend.acquire_concurrency(f"api-key:{subject}", concurrent_limit, lease["lease_id"])
            if acquired is False:
                raise HTTPException(status_code=429, detail="API Key concurrent limit exceeded")
            lease["concurrency_acquired"] = acquired is True

        # 请求数固定窗口累加（发送即计），越线设 blocked（本次仍放行，接受瞬时超发）
        for field, (_, window) in cls.REQUEST_WINDOWS.items():
            limit = limits[field]
            if limit <= 0:
                continue
            ttl = cls._window_ttl(window, now)
            result = await RedisLimitBackend.incr_window(f"api-key:{subject}:{field}", ttl)
            if result is not None:
                count, real_ttl = result
                if count >= limit:
                    cls._set_blocked(subject, field, real_ttl, now)
        return lease

    @classmethod
    async def release(cls, lease: dict | None) -> None:
        if not lease:
            return
        subject = lease.get("subject")
        if lease.get("concurrency_acquired"):
            await RedisLimitBackend.release_concurrency(f"api-key:{subject}", lease.get("lease_id", ""))

    @classmethod
    async def record_usage(cls, api_key: str, total_tokens: int = 0) -> None:
        tokens = int(total_tokens or 0)
        if not api_key or tokens <= 0:
            return
        limits = await cls._limits(api_key)
        subject = cls._subject(api_key)
        now = time.time()
        for field, (_, window) in cls.TOKEN_WINDOWS.items():
            limit = limits[field]
            if limit <= 0:
                continue
            ttl = cls._window_ttl(window, now)
            result = await RedisLimitBackend.incrby_window(f"api-key:{subject}:{field}", tokens, ttl)
            if result is not None:
                used, real_ttl = result
                if used >= limit:
                    cls._set_blocked(subject, field, real_ttl, now)

    @classmethod
    async def get_usage(cls, api_key: str) -> dict:
        """Return current API Key usage without recording a request（展示用，读固定窗口）。"""
        limits = await cls._limits(api_key)
        subject = cls._subject(api_key)
        result = {}
        for field, (prefix, _window) in cls.REQUEST_WINDOWS.items():
            used, _ttl = await RedisLimitBackend.get_window(f"api-key:{subject}:{field}")
            result[f"{prefix}_limit"] = limits[field]
            result[f"{prefix}_used"] = used
        for field, (prefix, _window) in cls.TOKEN_WINDOWS.items():
            used, _ttl = await RedisLimitBackend.get_window(f"api-key:{subject}:{field}")
            result[f"{prefix}_limit"] = limits[field]
            result[f"{prefix}_used"] = used
        concurrent_used = await RedisLimitBackend.concurrency_used(f"api-key:{subject}")
        if concurrent_used is None:
            concurrent_used = 0
        result["concurrent_limit"] = limits["concurrent_requests"]
        result["concurrent_used"] = concurrent_used
        return result


class AccountClient:
    """单个账号客户端"""

    def __init__(self, provider: BaseProvider, rpm_limit: int, priority: int = 0, weight: int = 0, tpm_limit: int = 0, concurrent_limit: int = 0, balance: float | None = None, balance_threshold: float = 0, is_frozen: bool = False, disabled: bool = False, disable_reason: str = "", rpd_limit: int = 0):
        self.provider = provider
        self.rpm_limit = rpm_limit
        self.rpd_limit = rpd_limit  # 每账号每日请求上限（触线即冻结到当天结束）
        self.tpm_limit = tpm_limit
        self.concurrent_limit = concurrent_limit
        self._in_flight = 0
        # 仅用于池外/测试 stub：正式运行账号会 attach Channel，priority/weight 从渠道读取。
        self._legacy_priority = int(priority or 0)
        self._legacy_weight = max(1, int(weight or 1))
        self.disabled = bool(disabled)
        self.disable_reason = disable_reason
        self._requests: list[float] = []
        self._token_usages: list[tuple[float, int]] = []
        self._limit_leases: dict[str, object] = {}
        self._lease_context: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
            f"account_limit_leases:{id(self)}", default=()
        )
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
        # Consecutive-success rotation: 失败清零；连续成功超过 grace 后指数让权，
        # 把流量主动让给其它健康渠道，避免一直粘在同一个成功账号上。
        self._consecutive_successes: int = 0
        # Windowed-failure circuit：独立窗口（FAILURE_WINDOW_SECONDS）累计账号级失败次数，用于短冷却判定。
        # 与 _recent_failure（60s 错误率窗口）分离——后者会被 _account_error_rate 裁剪到 60s，不能承载 5 分钟熔断。
        self._circuit_failures: list[float] = []

    async def _generic_available_locked(self, now: float) -> bool:
        decision = await self.provider.check_limits(context={"account_client": self})
        return decision.allowed

    async def can_accept(self, model_id: str, messages: list[dict] | None = None) -> bool:
        """检查账号是否可接收新请求，不记录请求"""
        async with self._lock:
            decision = await self.provider.check_limits(
                model_id,
                messages,
                context=self._limit_context(),
            )
            return decision.allowed

    async def reserve_with_decision(self, model_id: str, messages: list[dict] | None = None):
        """Redis 原子预占在账号锁外执行；返回结构化拒绝原因。"""
        reserve_with_decision = getattr(self.provider, "reserve_limits_with_decision", None)
        if reserve_with_decision is not None:
            result = await reserve_with_decision(
                model_id,
                messages,
                context=self._limit_context(),
            )
        else:
            from limits.rules import LimitDecision, LimitReservation
            lease = await self.provider.reserve_limits(
                model_id,
                messages,
                context=self._limit_context(),
            )
            result = LimitReservation(lease, LimitDecision(lease is not None, "" if lease is not None else "reservation_denied"))
        lease = result.lease
        if lease is None:
            return result
        async with self._lock:
            if lease.local_fallback and self.concurrent_limit > 0 and self._in_flight >= self.concurrent_limit:
                from limits.rules import LimitDecision, LimitReservation
                return LimitReservation(None, LimitDecision(False, "concurrent_limit"))
            self._limit_leases[lease.lease_id] = lease
            self._lease_context.set((*self._lease_context.get(), lease.lease_id))
            self._requests.append(time.time())
            self._in_flight += 1
        try:
            await self.provider.record_message(model_id, messages)
        except BaseException:
            async with self._lock:
                rollback = LimitManager.detach_account_lease_locked(self, lease.lease_id)
            await LimitManager.release_account_lease(rollback)
            lease_ids = self._lease_context.get()
            self._lease_context.set(tuple(x for x in lease_ids if x != lease.lease_id))
            raise
        return result

    async def reserve(self, model_id: str, messages: list[dict] | None = None) -> bool:
        result = await self.reserve_with_decision(model_id, messages)
        return result.allowed

    def _limit_context(self) -> dict:
        """构造下传给 LimitManager 的 context；is_test 时透传标记，
        使 account_available_locked 跳过 disabled/cooldown 等硬状态。"""
        ctx = {"account_client": self}
        if getattr(self, "_is_test", False):
            ctx["is_test"] = True
        return ctx

    async def release(self):
        """释放账号并发占用；本地状态在锁内更新，Redis lease 在锁外释放。"""
        lease_ids = self._lease_context.get()
        lease_id = lease_ids[-1] if lease_ids else None
        if lease_id:
            self._lease_context.set(lease_ids[:-1])
        async with self._lock:
            lease = LimitManager.detach_account_lease_locked(self, lease_id)
        await LimitManager.release_account_lease(lease)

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

    @property
    def channel(self):
        """所属渠道领域对象（由 ProviderPool 注入的共享 Channel）。"""
        return getattr(self.provider, "_channel", None)

    @property
    def priority(self) -> int:
        ch = self.channel
        return getattr(ch, "priority", self._legacy_priority) if ch else self._legacy_priority

    @property
    def weight(self) -> int:
        ch = self.channel
        return max(1, getattr(ch, "weight", self._legacy_weight)) if ch else self._legacy_weight


class ProviderPool:
    """单个提供商的账号池"""

    def __init__(self, provider_name: str, client_class: type[BaseProvider]):
        self.provider_name = provider_name
        self.client_class = client_class
        self.clients: list[AccountClient] = []
        self._current_index = 0
        self._lock = asyncio.Lock()
        # 渠道领域对象：承载渠道级配置与行为，所有账号共享同一实例。
        self.channel: Channel = Channel(provider_name)

    @property
    def enabled(self) -> bool:
        """渠道是否启用（正式发送/定时任务读这个；手动测试/拉模型列表 bypass）。"""
        return getattr(self.channel, "enabled", True)

    def add_accounts(self, accounts: list[dict], rpm_limit: int, provider_extra: dict = None):
        """添加账号"""
        provider_extra = dict(provider_extra or {})
        # 先建/更新共享 Channel：把渠道级配置（含 enabled/priority/weight/billing_mode/协议/路径/能力）原子快照到渠道对象。
        self.channel.update(provider_extra)
        rate_limit = provider_extra.get("rate_limit", {})
        policy = provider_extra.get("limit_policy") or {}
        policy_enabled = policy.get("enabled", True) is not False
        if policy and not policy_enabled:
            tpm_limit = 0
            concurrent_limit = 0
            rpm_limit = 0
            rpd_limit = 0
        else:
            tpm_limit = int(policy.get("account_tpm", rate_limit.get("tpm_per_account", 0)) or 0)
            concurrent_limit = int(policy.get("account_concurrent", rate_limit.get("concurrent_per_account", 0)) or 0)
            rpm_limit = int(policy.get("account_rpm", rpm_limit) or 0)
            rpd_limit = int(policy.get("account_rpd", rate_limit.get("rpd_per_account", 0)) or 0)
        for acc in accounts:
            # 账号禁用（switch=False）只软跳过发送消息路由；账号依旧加载，保证可测试/拉模型列表/认证。
            is_disabled = acc.get("switch") is False

            # 账号级配置只保留凭证/代理/账号覆盖；渠道级字段由 self.channel 提供。
            account_only_keys = ("username", "password", "proxy", "url_prefix", "switch", "balance", "balance_threshold",
                                 "tpm_limit", "tpm_per_account", "concurrent_limit", "concurrent_per_account",
                                 "is_frozen", "priority", "weight", "account_priority", "account_weight",
                                 "enabled", "rate_limit", "limit_policy")
            extra = {k: v for k, v in provider_extra.items() if k not in account_only_keys}
            extra.update({k: v for k, v in acc.items() if k not in account_only_keys})

            provider = self.client_class(
                username=acc["username"],
                password=acc.get("password", ""),
                proxy=acc.get("proxy"),
                url_prefix=acc.get("url_prefix"),
                **extra
            )
            # 同渠道账号共享同一 Channel 实例；attach 后 provider 的渠道级 property 直接读它。
            provider.attach_channel(self.channel)
            account_rpm_limit = rpm_limit if getattr(provider, "USES_ACCOUNT_RPM", True) else 0
            self.clients.append(AccountClient(
                provider,
                account_rpm_limit,
                tpm_limit=int(acc.get("tpm_limit", acc.get("tpm_per_account", tpm_limit)) or 0),
                concurrent_limit=int(acc.get("concurrent_limit", acc.get("concurrent_per_account", concurrent_limit)) or 0),
                rpd_limit=int(acc.get("rpd_limit", acc.get("rpd_per_account", rpd_limit)) or 0),
                balance=float(acc.get("balance") or 0) if acc.get("balance") is not None else None,
                balance_threshold=float(acc.get("balance_threshold") or 0),
                is_frozen=bool(acc.get("is_frozen") or False),
                disabled=bool(is_disabled),
                disable_reason="switch_off" if is_disabled else "",
            ))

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
                self._apply_fallback_cooldown(username, seconds, reason or "exception", model_id)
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

    def clear_runtime_freeze_on_success(self, username: str, model_id: str | None = None) -> bool:
        """请求/测试成功后，自动解除该账号的运行时冻结，让账号恢复正常。

        只清运行时冻结（账号级冷却 _cooldown_until、连续失败熔断 _failure_cooldown_until /
        _circuit_failures / _consecutive_failures、以及成功模型的模型级冷却）；
        绝不动 is_frozen（管理员手动 / 余额过低）与 disabled（账号开关关闭）——那是账号关闭，不是冻结。

        成功即证明账号可达：账号级冷却存在时清整账号（含其所有模型级冷却）；
        仅模型级冷却时只清成功的这个模型，其余模型的冷却保留。

        返回是否确实清除了任何冻结（未冻结时直接返回 False，避免无谓广播）。
        """
        if not username:
            return False
        client = None
        for c in self.clients:
            if c.username == username:
                client = c
                break
        if client is None:
            return False
        now = time.time()
        account_cooling = client._cooldown_until > now
        circuit = (
            client._failure_cooldown_until > now
            or bool(client._circuit_failures)
            or client._consecutive_failures > 0
        )
        model_cooling = bool(model_id) and ModelClientPool._is_account_model_cooling(
            self.provider_name, username, model_id, now
        )
        if not (account_cooling or circuit or model_cooling):
            return False
        # 清账号级运行时冷却 + 连续失败熔断（纯内存评分状态一并归零）
        client._cooldown_until = 0
        client.cooldown_reason = ""
        client._failure_cooldown_until = 0
        client._circuit_failures = []
        client._consecutive_failures = 0
        # Redis 清除是 I/O，仅在有事件循环时调度（同步单测无 loop 时纯内存清除即可）。
        try:
            asyncio.get_running_loop()
            has_loop = True
        except RuntimeError:
            has_loop = False
        if account_cooling:
            # 整账号冷却过：账号已证明可达，Redis 侧账号级 + 全部模型级冷却键一并清除，并账号级广播。
            ModelClientPool.clear_account_model_cooldown_mirror(self.provider_name, username)
            if has_loop:
                asyncio.create_task(RedisLimitBackend.clear_account_cooldown(self.provider_name, username))
                self._broadcast_cooldown_cleared(username)
        elif model_cooling:
            # 只有成功的这个模型被冷却：只清它，别的模型冷却保留。
            ModelClientPool.clear_account_model_cooldown_mirror(self.provider_name, username, model_id)
            if has_loop:
                asyncio.create_task(RedisLimitBackend.clear_account_model_cooldown(self.provider_name, username, model_id))
                self._broadcast_cooldown_cleared(username, model_id=model_id)
        suffix = f" 模型 {model_id}" if (model_cooling and not account_cooling) else ""
        logger.info(f"[{self.provider_name}] 账号 {username}{suffix} 请求成功，自动解除运行时冻结")
        return True

    def _broadcast_cooldown_cleared(self, username: str, model_id: str | None = None) -> None:
        """广播解冻事件，让其它实例同步清内存冷却（与 _freeze_account 的冻结广播对称）。"""
        try:
            import runtime_sync
            extra = {"provider": self.provider_name, "username": username, "cleared": True}
            if model_id:
                extra["model_id"] = model_id
            asyncio.create_task(runtime_sync.publish(
                runtime_sync.EVENT_COOLDOWN,
                f"{self.provider_name}:{username}",
                extra=extra,
            ))
        except Exception:
            pass

    def apply_freeze_policy(self, username: str, status_code: int | None = None, headers: dict | None = None, model_id: str | None = None, reason: str | None = None, exception: bool = False, error_code: str | None = None) -> str:
        """根据 freeze_policy 规则评估是否冻结该账号。

        返回值:
        - "freeze" : 命中冻结规则，已写入 Redis 冷却
        - ""       : 未命中或规则未启用
        """
        if not username:
            return ""
        # 冻结决策交给渠道领域对象（规则本就是渠道级）；池外/无渠道时兜底旧路径。
        channel = getattr(self, "channel", None)
        if channel is not None:
            matched = channel.match_freeze(status_code=status_code, headers=headers, exception=exception, error_code=error_code)
        else:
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
        permanent = bool(matched.get("permanent"))
        freeze_reason = summarize_freeze_reason(reason) or f"freeze_policy:{freeze_mode}"
        # 若是 model scope 但 model_id 缺失，降级到更宽的 scope（account_model→account，channel_model→channel）
        if scope == "channel_model" and not model_id:
            scope = "channel"
        if scope == "account_model" and not model_id:
            scope = "account"

        if scope == "channel_model":
            # 渠道-模型固定时长：冻结本渠道所有账号的该模型（不冻结账号本身）
            for client in self.clients:
                self._freeze_account_model(client.username, model_id, seconds, freeze_reason)
            logger.warning(f"[{self.provider_name}] 渠道所有账号模型 {model_id} 已冻结 {seconds} 秒，原因: {freeze_reason}")
        elif scope == "channel":
            # 渠道固定时长：冻结本渠道所有账号
            for client in self.clients:
                self._freeze_account(client, seconds, freeze_reason)
            logger.warning(f"[{self.provider_name}] 渠道所有账号已冻结 {seconds} 秒，原因: {freeze_reason}")
        elif scope == "account_model":
            self._freeze_account_model(username, model_id, seconds, freeze_reason)
            logger.warning(f"[{self.provider_name}] 账号 {username} 模型 {model_id} 已冻结 {seconds} 秒，原因: {freeze_reason}")
        else:
            for client in self.clients:
                if client.username == username:
                    self._freeze_account(client, seconds, freeze_reason)
                    break
            logger.warning(f"[{self.provider_name}] 账号 {username} 已冻结 {seconds} 秒，原因: {freeze_reason}")
        # 仅渠道级冻结需人工介入，落通知中心；单账号级冻结不发，避免刷屏。
        self._notify_freeze(scope, username, model_id, seconds, freeze_reason, permanent)
        return "freeze"

    def _notify_freeze(self, scope: str, username: str, model_id: str | None,
                       seconds: int, reason: str, permanent: bool) -> None:
        """仅渠道级冻结落通知中心（best-effort，绝不影响冻结主流程）。

        单账号及单账号模型冻结不通知，避免账号级故障反复刷屏；只有 scope
        以 channel 开头（整渠道或整渠道模型停摆）时才需要管理员介入。
        通知写入是 I/O，仅在有事件循环时调度（同步单测无 loop 时直接跳过）。
        """
        channel_scope = scope.startswith("channel")
        if not channel_scope:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if permanent:
            severity = "critical"
            title = f"渠道 {self.provider_name} 已被永久冻结"
            message = f"渠道所有账号{('模型 ' + model_id) if model_id else ''}已被永久冻结，需人工解冻，原因: {reason}"
        else:
            severity = "error"
            if model_id:
                title = f"渠道 {self.provider_name} 模型 {model_id} 已被冻结"
                message = f"渠道所有账号模型 {model_id} 已冻结 {seconds} 秒，原因: {reason}"
            else:
                title = f"渠道 {self.provider_name} 已被冻结"
                message = f"渠道所有账号已冻结 {seconds} 秒，原因: {reason}"
        data = {
            "severity": severity,
            "kind": "account",
            "source": "freeze_policy",
            "title": title,
            "message": message,
            "dedupe_key": f"freeze:{self.provider_name}:{scope}:{model_id or ''}",
            "dedupe_window_seconds": 3600 if permanent else 300,
            "provider_name": self.provider_name,
            "account_username": None,
            "model": model_id or None,
            "metadata": {"scope": scope, "permanent": permanent, "seconds": seconds, "reason": reason},
        }

        async def _write():
            try:
                await PostgresClient.upsert_notification(data)
            except Exception as e:
                logger.warning(f"冻结通知写入失败: {e}")

        asyncio.create_task(_write())

    def _freeze_account(self, client, seconds: int, reason: str) -> None:
        """冻结单账号：内存 cooldown + Redis + pubsub 广播。"""
        client.set_cooldown(seconds, reason)
        asyncio.create_task(RedisLimitBackend.set_account_cooldown(
            self.provider_name, client.username, seconds, reason))
        self._broadcast_cooldown(client.username, model_id=None, seconds=seconds, reason=reason)

    def _freeze_account_model(self, username: str, model_id: str, seconds: int, reason: str) -> None:
        """冻结账号+模型：内存镜像 + Redis + pubsub 广播。"""
        until = time.time() + seconds
        ModelClientPool.set_account_model_cooldown_mirror(self.provider_name, username, model_id, until)
        asyncio.create_task(RedisLimitBackend.set_account_model_cooldown(
            self.provider_name, username, model_id, seconds, reason))
        self._broadcast_cooldown(username, model_id=model_id, seconds=seconds, reason=reason)

    def _apply_fallback_cooldown(self, username: str, seconds: int, reason: str, model_id: str | None) -> None:
        """兜底冷却：有 model_id 时只冻结账号+模型，否则退回整账号冷却。"""
        seconds = max(0, int(seconds or 0))
        if seconds <= 0:
            return
        if model_id:
            freeze_reason = summarize_freeze_reason(reason)
            self._freeze_account_model(username, model_id, seconds, freeze_reason)
            suffix = f"，原因: {freeze_reason}" if freeze_reason else ""
            logger.warning(f"[{self.provider_name}] 账号 {username} 模型 {model_id} 兜底冻结 {seconds} 秒{suffix}")
        else:
            self.mark_account_cooldown(username, seconds, reason)

    def _broadcast_cooldown(self, username: str, model_id: str | None, seconds: int, reason: str) -> None:
        try:
            import runtime_sync
            asyncio.create_task(runtime_sync.publish(
                runtime_sync.EVENT_COOLDOWN,
                f"{self.provider_name}:{username}",
                extra={"provider": self.provider_name, "username": username,
                       "model_id": model_id, "until": time.time() + seconds, "reason": reason},
            ))
        except Exception:
            pass

    def handle_response_error(self, username: str | None, status_code: int, reason: str = "", model_id: str | None = None) -> str:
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
        result = self.apply_freeze_policy(username, status_code=code, reason=reason, model_id=model_id)
        if not result:
            try:
                raw = config.Config._load().get("rate_limit", {}).get("cooldown_seconds")
                seconds = int(raw) if raw is not None else 60
            except (TypeError, ValueError):
                seconds = 60
            if seconds > 0:
                self._apply_fallback_cooldown(username, seconds, reason or f"http_{code}", model_id)
                return "freeze"
        return result

    async def init_all(self, *, use_invitation_interval: bool = True):
        """初始化所有账号"""
        if not self.clients:
            return
        # 定时/后台初始化路径（Path B）：渠道禁用时整体跳过 init_auth。
        if self.channel is not None and not self.channel.enabled:
            return
        for c in self.clients:
            # 账号 switch off（Path B）：跳过定时初始化，账号仍留在池中供手动测试/拉模型。
            if c.disabled:
                continue
            try:
                ok = await asyncio.wait_for(c.provider.init_auth(True), timeout=30)
                c.auth_ok = bool(ok)
                c.auth_checked_at = time.time()
                if ok:
                    c.auth_error = ""
                elif getattr(c.provider, "SUPPORTS_TOKEN_AUTO_REFRESH", False):
                    c.auth_error = "认证已过期，等待自动刷新"
                else:
                    c.auth_error = "认证已失效，需人工更新凭据"
            except asyncio.TimeoutError:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化超时"
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化超时")
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化失败"
                try:
                    await PostgresClient.upsert_notification({
                        "severity": "error",
                        "kind": "account",
                        "source": "account_init",
                        "title": f"{c.provider.PROVIDER_NAME}渠道 {self.provider_name} 账号初始化失败",
                        "message": f"账号 {c.username} 初始化失败",
                        "detail": traceback.format_exc(),
                        "dedupe_key": f"account_init:{self.provider_name}:{c.username}",
                        "dedupe_window_seconds": 300,
                        "provider_name": self.provider_name,
                        "account_username": c.username,
                    })
                except Exception as e:
                    logger.warning(f"账号初始化失败通知写入失败: {e}")
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化失败: {traceback.format_exc()}")
            if use_invitation_interval:
                await asyncio.sleep(c.provider.invitation_interval)

    async def clean_message(self, max_age_hours):
        for c in self.clients:
            try:
                if c.disabled or c.auth_ok is not True:
                    continue
                if c.provider.is_init():
                    await c.provider.clear_conversations(max_age_hours)
            except:
                logger.error(f"{self.provider_name} 账号 {c.username} 清除历史消息失败: {traceback.format_exc()}")
            await asyncio.sleep(c.provider.invitation_interval)

    async def check_account(self, *, force: bool = False):
        # 定时/后台校验路径（Path B）：渠道禁用整体跳过；账号 switch off 单个跳过。
        # 手动检查可绕过渠道级门禁，但仍尊重账号自身的 switch。
        if not force and self.channel is not None and not self.channel.enabled:
            logger.info(f"{self.provider_name} 渠道已禁用，跳过账号状态检查")
            return
        health_cfg = getattr(self.channel, "health_check", {}) if self.channel is not None else {}
        if not force and isinstance(health_cfg, dict) and health_cfg.get("enabled") is False:
            return
        is_not_auth_list = {}
        for c in self.clients:
            if c.disabled:
                continue
            try:
                supports_auto_refresh = bool(getattr(c.provider, "SUPPORTS_TOKEN_AUTO_REFRESH", False))
                if supports_auto_refresh:
                    # 可自愈渠道定时体检时先走 init_auth(True)：它会在 access_token
                    # 过期/缺失时用 refresh_token、账号密码或设备指纹主动刷新。
                    # 只跑 health_check 会让 Atomcode/CodeBuddy/Codex 等永远停在过期态。
                    is_auth = bool(await c.provider.init_auth(True))
                elif c.provider.is_init():
                    # jiekou/xiaomi/puter/qoder/cloudflare 等人工凭据渠道只验证，
                    # 不执行任何隐藏的重新登录或 cookie 获取动作。
                    is_auth = bool(await c.provider.health_check())
                else:
                    is_auth = False
                c.auth_ok = is_auth
                c.auth_checked_at = time.time()
                if is_auth:
                    c.auth_error = ""
                elif supports_auto_refresh:
                    c.auth_error = "认证已过期，等待自动刷新"
                else:
                    c.auth_error = "认证已失效，需人工更新凭据"
                if is_auth is False:
                    is_not_auth_list.setdefault(c.provider.PROVIDER_NAME, []).append(c.provider.username)
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = traceback.format_exc()
                logger.error(f"{self.provider_name} 账号 {c.username} 校验过期报错: {traceback.format_exc()}")
            await asyncio.sleep(random.uniform(2, 5))
        for provider_name, not_auth_user_list in is_not_auth_list.items():
            if len(not_auth_user_list) > 0:
                message = f"渠道： {provider_name}, 这些账号({','.join(not_auth_user_list)})已经退登，请检查原因"
                try:
                    await PostgresClient.upsert_notification({
                        "severity": "warning",
                        "kind": "account",
                        "source": "account_check",
                        "title": "模型平台账号检查异常",
                        "message": message,
                        "dedupe_key": f"account_check:{provider_name}",
                        "dedupe_window_seconds": 300,
                        "provider_name": provider_name,
                        "metadata": {"usernames": list(not_auth_user_list)},
                    })
                except Exception as e:
                    logger.warning(f"账号检查异常通知写入失败: {e}")


class ModelClientPool:
    """模型客户端池 - 一个模型可有多个提供商"""

    _provider_pools: dict[str, ProviderPool] = {}
    _models: list[dict] = []
    _models_by_id: dict[str, dict] = {}
    # 模型路由已下沉为各渠道 Channel.models 属性（内存真相源，请求分发时扫描）；
    # 全局 _model_routes/_model_providers/_model_upstream_map 已删除。
    _models_dirty: bool = False  # /v1/models 缓存脏标记：模型/元数据/分组变更时置脏，GET 时惰性重建
    _models_requested_generation: int = 0
    _models_built_generation: int = -1
    _models_rebuild_lock = asyncio.Lock()
    # 账号-模型冷却镜像：(provider, username, model) -> 到期时间戳。
    _account_model_cooldowns: dict[tuple[str, str, str], float] = {}
    # 模型 TPM 固定窗口触线镜像：model -> 到期时间戳。选路只读内存，Redis 仅在 token 回写时累加。
    _model_tpm_cooldowns: dict[str, float] = {}
    _model_rr_index: dict[str, int] = {}  # model_id -> 轮询索引
    _channel_scores: dict[str, dict] = {}
    _provider_billing_mode: dict[str, str] = {}  # provider_name -> "token" | "request"
    # Header 模板库缓存：id -> headers(dict)；由 admin 写入后失效，provider 运行时读
    _header_templates: dict[str, dict] = {}
    _header_templates_loaded: bool = False
    # Per-model per-provider daily quota remaining (from upstream response headers)
    _model_provider_quota: dict[str, dict[str, int]] = {}  # model_id -> {provider_name: remaining}
    _provider_recent_picks: dict[str, list[float]] = {}  # provider_name -> reserve 成功时间戳（渠道级频率惩罚）
    _provider_pick_history: list[tuple[float, str]] = []  # 最近成功 reserve 的 (时间戳, provider_name) 序列，用于连续同渠道惩罚
    # Intelligent routing tuning constants
    PICK_WINDOW_SECONDS = 180  # 账号级频率惩罚滑窗长度（3 分钟）
    PICK_SOFT_CAP = 5          # 账号级线性惩罚软上限（窗口内命中 ≤ 此值不降权）
    ERROR_WINDOW_SECONDS = 60  # 账号级错误率滑窗长度（低错误期基线；高错误期由 ERROR_WINDOW_TIERS 动态缩短）
    # 全局错误水位 → 账号级错误率窗口阶梯缩短：失败是系统性的而非账号特异性时，加快账号恢复，避免高错误期饿死所有账号。
    # 阈值取 _global_recent_failure_count()（聚合 _channel_scores 各渠道 recent_failures 计数）。
    ERROR_WINDOW_TIERS = [(240, 15.0), (120, 25.0), (60, 40.0)]  # (全局近期失败阈值, 窗口秒) 由高到低
    # API Key 流量越高，对近期错误的渠道/账号越保守：error_rate × volume_factor 抑制
    VOLUME_RPM_TIERS = [(30, 0.0), (120, 0.3), (300, 0.6)]      # (RPM 用量阈值, volume_factor) 阶梯递增
    VOLUME_RPM_MAX = 0.8                                          # 封顶抑制强度
    VOLUME_ERROR_FLOOR = 0.2                                      # volume_error_factor 封底，避免完全饿死
    # Channel-level frequency penalty (exponential): 3 分钟内该渠道命中越多, factor 越低
    PROVIDER_PICK_THRESHOLD = 5     # 达到此值开始降权（第 5 次 0.55、第 6 次 0.30、第 8 次触底）
    PROVIDER_PICK_DECAY_BASE = 0.55 # 指数降权底数：(0.55)^(n-5+1)
    PROVIDER_PICK_FLOOR = 0.10      # 渠道级因子封底，避免完全饿死
    # 单次 attempt 内选择-预占循环的总时限与退避：防高并发下对 Redis 的热循环打点。
    # deadline 到点即停止本轮（返回 None，交由上层切下一 attempt/组）；backoff 只在 reserve
    # 失败后、下一次 select 前生效，指数增长带上限，测试模式（is_test）跳过以免拖慢。
    SELECTION_DEADLINE_MS = 3000    # 本轮选择-预占总时限（毫秒）
    SELECTION_BACKOFF_BASE_MS = 5   # reserve 失败首次退避基数（毫秒）
    SELECTION_BACKOFF_CAP_MS = 50   # 退避上限（毫秒）
    # Recent provider usage bucket penalty: 最近 10 分钟内的最近 20 次选择，用多的 provider 降到概率档
    PROVIDER_USAGE_HISTORY_WINDOW_SECONDS = 600  # 只看最近 10 分钟内的成功选择
    PROVIDER_USAGE_HISTORY_MAX_ROUNDS = 20       # 最多保留最近 20 轮成功选择
    PROVIDER_USAGE_5_COUNT = 3                   # 最近 5 轮命中 >=3：权重打折
    PROVIDER_USAGE_5_FACTOR = 0.65
    PROVIDER_USAGE_10_COUNT = 5                  # 最近 10 轮命中 >=5：进入低概率池
    PROVIDER_USAGE_10_FACTOR = 0.45
    PROVIDER_USAGE_10_MEDIAN_CAP = 0.35
    PROVIDER_USAGE_20_COUNT = 8                  # 最近 20 轮命中 >=8：极小概率池
    PROVIDER_USAGE_20_FACTOR = 0.25
    PROVIDER_USAGE_20_MEDIAN_CAP = 0.12
    # Consecutive-failure decay（仅用于 error_score 指数降权；一次成功即清零）
    CONSECUTIVE_DECAY_INTELLIGENT = 0.8   # intelligent: error_score *= 0.8^n
    CONSECUTIVE_DECAY_FAST = 0.7          # fast_intelligent: 对失败更不宽容
    # Windowed-failure circuit breaker：近期窗口累计失败即短冷却，不再要求"连续"。
    # 间歇性失败（10 次错 5 次但不连续）也会触发，避免老在重试 flaky 账号。
    FAILURE_WINDOW_SECONDS = 300          # 窗口长度（5 分钟）
    WINDOW_CIRCUIT_THRESHOLD = 2          # 窗口内账号级失败达此值即短冷却（1-2 次就降权）
    WINDOW_CIRCUIT_BASE = 15              # 基础冷却秒数
    WINDOW_CIRCUIT_STEP = 15              # 每多 1 次窗口失败递增的冷却秒数
    WINDOW_CIRCUIT_MAX = 120              # 冷却上限
    # Daily reliability factor（Redis 日级成功/失败计数，跨重启）
    RELIABILITY_MIN_SAMPLES = 5           # 当天样本不足此值返回中性 1.0，不压新账号
    RELIABILITY_FLOOR = 0.2               # 可靠性下限，避免单候选被完全饿死
    # Exploration：带权随机中给次优候选留极小概率，避免一味死磕最快那一条
    EXPLORE_EPSILON = 0.05
    SPEED_NO_DATA_BASELINE = 0.7
    # fast_intelligent 间歇性探索轮：每轮以此概率忽略速度权重、在所有已进池的健康渠道间
    # 均匀随机撒一次流量，打破"top1/top2 两个渠道来回锁死、其余渠道拿不到机会"的粘性。
    # 只对 fast_intelligent 生效；不做冷渠道/坏渠道主动探测——池内候选已过健康过滤。
    FAST_EXPLORATION_RATE = 0.20
    # Session affinity / anti-affinity
    SESSION_AFFINITY_TTL = 600   # session 成功亲和 10 分钟内有效
    SESSION_AFFINITY_FACTOR = 1.3   # session 成功复用升权（与 upstream 亲和同量级，二者取最大值，不再连乘）
    SESSION_FAILURE_TTL = 300    # session 失败反亲和 5 分钟内有效
    SESSION_FAILURE_EXCLUDE = 4  # session 内某账号连续失败达此值，该 session 直接排除该账号
    # 连续成功让权：成功 streak 超过 grace 后指数衰减让权，失败即清零。
    # 与连续失败衰减对称，避免流量长期粘在同一个持续成功的账号上。
    CONSECUTIVE_SUCCESS_GRACE = 3    # 连续成功 ≤ 此值不让权
    CONSECUTIVE_SUCCESS_DECAY = 0.8  # 每超 1 次 ×0.8
    CONSECUTIVE_SUCCESS_FLOOR = 0.3  # 让权地板，避免完全饿死（与频率地板一致）
    # 同上游模型亲和：全局（跨 session）按 upstream_model_id 记录最近成功命中的账号，
    # 复用同一上游账号+同模型才有 prompt cache 命中收益，故同 account+upstream 时升权。
    UPSTREAM_MODEL_AFFINITY_TTL = 600   # 10 分钟内成功过的同模型同账号亲和升权
    UPSTREAM_MODEL_AFFINITY_FACTOR = 1.3
    # 短期成功率/响应均衡窗口：4 分钟内最近 10 次请求。
    # 报错后短期内偏向高成功率账号；某次响应远超自身历史均值则短期降权，均衡到响应短的账号。
    SHORT_WINDOW_SECONDS = 240
    SHORT_WINDOW_MAX_SAMPLES = 10
    SHORT_TERM_SUCCESS_BOOST = 1.2   # 窗口内全成功（且有失败记录）时的最高升权
    SHORT_TERM_SUCCESS_FLOOR = 0.6   # 窗口内全失败时的最低降权
    SHORT_TERM_LATENCY_OVERSHOOT = 1.8  # 最近一次耗时 > 中位×此值视为远超均值
    SHORT_TERM_LATENCY_PENALTY = 0.6    # 远超均值时短期降权因子
    # 绝对慢兜底：渠道 TTFT EWMA 或 账号近期成功中位耗时超过此值即重罚。
    # 30s 阈值兜底极端慢（公益站排队/卡死），避免误伤 opus 等正常慢响应（2-5s）。
    ABSOLUTE_SLOW_THRESHOLD_MS = 30000
    ABSOLUTE_SLOW_PENALTY = 0.5
    # 亲和封顶（仅在 score 函数内封顶 reuse_score，不改动底层 _session_factor /
    # _upstream_model_affinity_factor）。fast 更倾向快速切换，intelligent 保留一定复用稳定性。
    FAST_AFFINITY_CAP = 1.1
    INTELLIGENT_AFFINITY_CAP = 1.2
    # session_id -> {account_key, last_success_ts, model}
    _session_affinity: dict[str, dict] = {}
    # session_id -> {account_key -> {count, last_ts}}
    _session_failures: dict[str, dict[str, dict]] = {}
    # upstream_model_id -> {account_key, last_success_ts}（全局同模型亲和，跨 session）
    _upstream_model_affinity: dict[str, dict] = {}
    # account_key -> list[{ts, success, duration_ms}]（短期窗口成功/失败/耗时）
    _short_term_outcomes: dict[str, list[dict]] = {}
    _lock = asyncio.Lock()
    _rr_lock = asyncio.Lock()
    _account_init_task: Optional[asyncio.Task] = None
    _refresh_task: Optional[asyncio.Task] = None
    _delete_task: Optional[asyncio.Task] = None
    _check_task: Optional[asyncio.Task] = None
    _clean_response_task: Optional[asyncio.Task] = None
    _last_response_clean_date: Optional[str] = None
    _hourly_stats_task: Optional[asyncio.Task] = None
    _last_aggregated_hour: Optional[str] = None
    # 可靠性计数是可降级辅助数据：有界合并，避免每个请求结果都创建 Redis task。
    RELIABILITY_QUEUE_MAX = 4096
    RELIABILITY_FLUSH_INTERVAL = 0.25
    _reliability_pending: dict[str, int] = {}
    _reliability_dropped: int = 0
    _reliability_flush_task: Optional[asyncio.Task] = None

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
            provider_extra = {k: v for k, v in provider_config.items() if k not in ("accounts", "rate_limit")}
            provider_extra.update({
                "rate_limit": provider_config.get("rate_limit", {}),
                "limit_policy": policy,
                "provider_name": provider_name
            })
            pool.add_accounts(accounts, rpm, provider_extra)

    @classmethod
    def resolve_upstream_id(cls, provider_name: str, model_id: str) -> str:
        """根据 (provider, model_id) 查上游真实 id；找不到返回 model_id 本身。"""
        pool = cls._provider_pools.get(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        if channel is not None:
            return channel.resolve_upstream_id(model_id)
        return model_id

    @staticmethod
    def _provider_model_mapping(model: dict) -> tuple[str, str]:
        upstream_id = (model.get("upstream_model_id") or model.get("id") or "").strip()
        model_id = (model.get("model_id") or model.get("id") or upstream_id).strip()
        return upstream_id, model_id or upstream_id

    @classmethod
    async def _initialize_builtin_pools(cls, pools: list[ProviderPool]):
        try:
            restore_results = await asyncio.gather(
                *(pool.restore_cooldowns() for pool in cls._provider_pools.values()),
                return_exceptions=True,
            )
            for pool, result in zip(cls._provider_pools.values(), restore_results):
                if isinstance(result, Exception):
                    logger.error(f"恢复账号冷却失败 provider={getattr(pool, 'provider_name', '?')}: {result}")

            init_results = await asyncio.gather(
                *(pool.init_all() for pool in pools),
                return_exceptions=True,
            )
            for pool, result in zip(pools, init_results):
                if isinstance(result, Exception):
                    logger.error(f"后台账号初始化失败 provider={getattr(pool, 'provider_name', '?')}: {result}")
            await cls.restore_model_tpm_cooldowns()
            await cls.clean_message()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(f"后台账号初始化失败: {traceback.format_exc()}")

    @classmethod
    async def initialize(cls):
        """初始化账号，并启动模型管理定时任务。"""
        custom_pools = [
            pool for pool in cls._provider_pools.values()
            if pool.client_class is CustomProvider
        ]
        builtin_pools = [
            pool for pool in cls._provider_pools.values()
            if pool.client_class is not CustomProvider
        ]

        if custom_pools:
            await asyncio.gather(*(
                pool.init_all(use_invitation_interval=False)
                for pool in custom_pools
            ))

        # Route rows are local persisted state and must exist before inference routing starts.
        await cls.refresh_models(sync_upstream=False)

        cls._account_init_task = asyncio.create_task(
            cls._initialize_builtin_pools(builtin_pools)
        )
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
        try:
            while True:
                try:
                    await cls.refresh_models()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"模型列表刷新失败: {e}")
                await asyncio.sleep(interval * 60)
        except asyncio.CancelledError:
            return

    @classmethod
    async def delete_message_loop(cls):
        interval = config.Config.message_delete_interval()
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
        """执行每日日志清理：按「日志保留天数」直接删除主表 request_logs 旧行。

        归档表与归档逻辑已下线，日志统一按天数清理主表（可叠加条数上限）。
        删除行数写 loguru + 通知中心。
        """
        from db import PostgresClient
        keep_hours = config.Config.keep_response_hours()
        keep_days = config.Config.get_log_retention_days()
        logger.info(f"执行每日日志清理: log_retention_days={keep_days}, keep_hours={keep_hours}")
        try:
            archived = await PostgresClient.cleanup_request_logs(keep_hours, keep_days)
            try:
                await PostgresClient.upsert_notification({
                    "severity": "info",
                    "kind": "system",
                    "source": "log_cleanup",
                    "title": "定时日志清理完成",
                    "message": f"按 {keep_days} 天保留清理请求日志，本次删除 {archived or 0} 行",
                    "dedupe_key": "log_cleanup:daily",
                    "dedupe_window_seconds": 3600,
                    "metadata": {"keep_days": keep_days, "deleted": archived or 0},
                })
            except Exception as e:
                logger.warning(f"定时清理通知写入失败: {e}")
        except Exception as e:
            logger.error(f"日志清理失败: {e}")

    @classmethod
    async def clean_response_loop(cls):
        """定时清理过期的 response_body 数据（每日在 data_retention.cleanup_hour 整点执行，默认 2:00 AM）"""
        logger.info("响应数据定时清理启动，每日按配置整点执行（默认 2:00）")
        while True:
            await asyncio.sleep(3600)
            try:
                from datetime import datetime
                today = datetime.now().strftime("%Y-%m-%d")
                cleanup_hour = config.Config.get_cleanup_hour()
                if datetime.now().hour == cleanup_hour and cls._last_response_clean_date != today:
                    cls._last_response_clean_date = today
                    logger.info(f"执行定时数据清理（{cleanup_hour}:00）...")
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
    async def stop(cls):
        """停止定时刷新，并关闭各 provider 复用的长连接 aiohttp session。

        每个 BaseProvider 在流式转发时复用 self._session（仅当 closed 才重建，
        见 providers/base.py），进程退出若不主动关闭，解释器回收时会由 aiohttp
        打印 "Unclosed client session" 警告。这里在 shutdown 阶段统一收尾。
        """
        tasks = []
        for task_attr in (
            "_account_init_task", "_refresh_task", "_delete_task",
            "_clean_response_task", "_check_task", "_hourly_stats_task",
        ):
            task = getattr(cls, task_attr, None)
            setattr(cls, task_attr, None)
            if task:
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        flush_task = cls._reliability_flush_task
        cls._reliability_flush_task = None
        if flush_task is not None:
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)
        try:
            await asyncio.wait_for(cls._flush_reliability_counts(), timeout=1.0)
        except asyncio.TimeoutError:
            logger.warning("[reliability] shutdown flush 超时，剩余计数丢弃")

        await LimitManager.shutdown()

        # 关闭各 provider 实例复用的长连接 session
        for pool in cls._provider_pools.values():
            for account_client in pool.clients:
                provider = getattr(account_client, "provider", None)
                if provider is None:
                    continue
                try:
                    close = getattr(provider, "close", None)
                    if close is not None:
                        result = close()
                        if asyncio.iscoroutine(result):
                            await result
                except Exception as e:
                    logger.warning(f"关闭 provider session 失败 provider={getattr(provider, 'PROVIDER_NAME', '?')}: {e}")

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
        for name, group in (enabled_groups or {}).items():
            metadata_model = str(group.get("metadata_model") or "").strip()
            best_record = by_id.get(metadata_model) if metadata_model else None
            best_max = None
            members = [m for m in group.get("models", []) if isinstance(m, str) and m]
            if best_record is None:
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
            # 别名继承同组 same best_record
            for alias in group.get("aliases", []) or []:
                if isinstance(alias, str) and alias and alias != name and alias not in groups_by_id:
                    if best_record is not None:
                        groups_by_id[alias] = {k: v for k, v in best_record.items() if k != "model_id"}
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
    async def _build_models_from_routes(cls, snapshot=None) -> list[dict]:
        snapshot = snapshot or model_catalog.current_snapshot()
        model_list: list[dict] = []
        # snapshot 的嵌套结构被 model_catalog._freeze 冻成 MappingProxyType/tuple。
        # dict() 只做浅拷贝，嵌套字段（如 capabilities）仍是 mappingproxy，
        # 会随 item 一路带进 _models，最终 pydantic 序列化时抛
        # "Unable to serialize unknown type: <class 'mappingproxy'>"。
        # 用 _mutable 递归还原为可变 dict/list，从源头杜绝。
        default = _mutable(snapshot.default)
        by_id = {model_id: _mutable(item) for model_id, item in snapshot.metadata.items()}
        enabled_groups = {name: _mutable(group) for name, group in snapshot.groups.items() if group.get("enabled", True) and group.get("models")}
        groups_by_id = {model_id: _mutable(item) for model_id, item in snapshot.group_metadata.items()}

        emitted_ids = set()
        for model_id in cls.all_model_ids():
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
            emitted_ids.add(model_id)

        # 自定义模型（组主名 + 别名）条目：解析索引按创建时间建，重名时先创建者胜。
        group_index = snapshot.group_index
        custom_emitted = set()
        for display_id, group in group_index.items():
            if display_id in custom_emitted:
                continue
            members = [m for m in group.get("models", []) if isinstance(m, str) and m and m in by_id and cls.has_model_route(m)]
            if not members:
                continue
            custom_emitted.add(display_id)
            # 如有同名真实模型条目，用自定义条目替换（组优先）。
            if display_id in emitted_ids:
                model_list[:] = [m for m in model_list if m.get("id") != display_id]
                emitted_ids.discard(display_id)
            item = {
                "id": display_id,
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
            # 仅当未显式指定「模型元数据」来源时，才按成员逐字段取最小值；
            # 显式指定时直接采用该模型的原值，不做最小值折算。
            if not str(group.get("metadata_model") or "").strip():
                cls._apply_group_member_min_tokens_from_indices(item, members, by_id, groups_by_id, default)
            model_list.append(item)
        return model_list

    @classmethod
    async def rebuild_model_response_cache(cls, snapshot=None) -> None:
        snapshot = snapshot or model_catalog.current_snapshot()
        # Explicit rebuild callers (startup/route refresh) request a new build too.
        if not cls._models_dirty and cls._models_built_generation >= cls._models_requested_generation:
            cls._models_requested_generation += 1
        next_snapshot = snapshot
        async with cls._models_rebuild_lock:
            while cls._models_built_generation < cls._models_requested_generation:
                target_generation = cls._models_requested_generation
                build_snapshot = next_snapshot or model_catalog.current_snapshot()
                next_snapshot = None
                models = await cls._build_models_from_routes(snapshot=build_snapshot)
                cls._models = models
                cls._models_by_id = {item.get("id"): item for item in models if item.get("id")}
                cls._models_built_generation = target_generation
            cls._models_dirty = cls._models_built_generation < cls._models_requested_generation

    @classmethod
    def _mark_models_dirty(cls) -> None:
        """Advance the requested build generation so concurrent dirties are not lost."""
        cls._models_requested_generation += 1
        cls._models_dirty = True

    @classmethod
    async def _ensure_models_fresh(cls) -> None:
        if cls._models_dirty or cls._models_built_generation < cls._models_requested_generation:
            await cls.rebuild_model_response_cache(snapshot=model_catalog.current_snapshot())

    @classmethod
    async def _ensure_header_templates_loaded(cls) -> None:
        if cls._header_templates_loaded:
            return
        cls._header_templates_loaded = True
        cls._header_templates = {}
        try:
            templates = await PostgresClient.get_header_templates()
        except Exception:
            return
        for t in templates:
            tid = str(t.get("id") or "")
            headers = t.get("headers")
            if tid and isinstance(headers, dict):
                cls._header_templates[tid] = headers

    @classmethod
    async def get_header_template(cls, template_id: str | None) -> dict:
        """按模板 id 取一组 header 覆盖。不存在或空 id 返回 {}。"""
        if not template_id:
            return {}
        await cls._ensure_header_templates_loaded()
        return dict(cls._header_templates.get(template_id) or {})

    @classmethod
    def set_header_template_cache(cls, templates: list[dict]) -> None:
        """用已规范化的 header 模板列表替换运行态同步视图。"""
        loaded: dict[str, dict] = {}
        for template in templates:
            if not isinstance(template, dict):
                continue
            template_id = str(template.get("id") or "")
            headers = template.get("headers")
            if template_id and isinstance(headers, dict):
                loaded[template_id] = dict(headers)
        cls._header_templates = loaded
        cls._header_templates_loaded = True

    @classmethod
    async def invalidate_header_template_cache(cls) -> None:
        """admin 写入 header 模板后调用，下次读取时重新加载。"""
        cls._header_templates_loaded = False
        cls._header_templates = {}

    @classmethod
    async def get_models_response(cls) -> dict:
        """获取 OpenAI 格式模型列表。脏标记置位时惰性重建，否则直接读缓存。"""
        await cls._ensure_models_fresh()
        return {
            "object": "list",
            "data": [dict(m) for m in cls._models]
        }

    @classmethod
    async def get_admin_models_response(cls) -> dict:
        # 管理端模型广场只展示真实模型；自定义模型（组主名/别名）不进列表。
        await cls._ensure_models_fresh()
        return {
            "object": "list",
            "data": [m for m in cls._models if m.get("type") != "model_group"],
        }

    @classmethod
    async def get_admin_model_route_options(cls, enabled_groups: dict | None = None) -> list[dict]:
        """轻量管理端模型选项：只用于路由/分组配置，不重建 /v1/models 元数据缓存。"""
        options: list[dict] = []
        route_model_ids = cls.all_model_ids()
        for model_id in sorted(route_model_ids):
            if not model_id:
                continue
            options.append({
                "id": model_id,
                "object": "model",
                "owned_by": "model-api",
            })

        groups = enabled_groups if enabled_groups is not None else await config.Config.get_enabled_model_groups()
        for group_name, group in sorted((groups or {}).items()):
            if not group_name or group_name in route_model_ids:
                continue
            if not isinstance(group, dict):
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
        """扫各渠道 Channel.models，聚合出该模型的路由列表（等价旧 _model_routes[model_id]）。"""
        return [dict(row) for _prov, _pool, row in cls.iter_model_candidates(model_id)]

    @classmethod
    def get_runtime_routes_snapshot(cls) -> dict[str, list[dict]]:
        snapshot: dict[str, list[dict]] = defaultdict(list)
        for provider_name, pool in cls._provider_pools.items():
            channel = getattr(pool, "channel", None)
            if channel is None:
                continue
            for row in channel.models:
                model_id = row.get("model_id")
                if model_id:
                    snapshot[model_id].append(dict(row))
        return dict(snapshot)

    @classmethod
    def get_model_route_providers(cls, model_id: str) -> list[str]:
        providers = []
        seen = set()
        for provider_name, _pool, _row in cls.iter_model_candidates(model_id):
            if provider_name and provider_name not in seen:
                seen.add(provider_name)
                providers.append(provider_name)
        return providers

    @classmethod
    def get_provider_routes(cls, provider_name: str) -> list[dict]:
        pool = cls._provider_pools.get(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        if channel is None:
            return []
        return [dict(row) for row in channel.models]

    @classmethod
    def all_model_ids(cls) -> set[str]:
        """所有渠道当前具备的公开模型名并集（替代旧 set(_model_routes)）。"""
        ids: set[str] = set()
        for pool in cls._provider_pools.values():
            channel = getattr(pool, "channel", None)
            if channel is not None:
                ids.update(row.get("model_id") for row in channel.models if row.get("model_id"))
        return ids

    @classmethod
    def has_model_route(cls, model_id: str) -> bool:
        """任一渠道是否具备该模型（替代旧 _model_routes.get(m) 真值门）。"""
        for pool in cls._provider_pools.values():
            channel = getattr(pool, "channel", None)
            if channel is not None and any(row.get("model_id") == model_id for row in channel.models):
                return True
        return False

    @classmethod
    async def fetch_provider_upstream_models(cls, provider_name: str) -> dict:
        """打上游拉全量模型列表，与 provider_models 表中该渠道已有行做 join，供管理端选择导入。"""
        pool = cls.get_provider_pool(provider_name)
        if not pool:
            raise HTTPException(status_code=404, detail=f"渠道 '{provider_name}' 不存在")
        if not pool.clients:
            raise HTTPException(status_code=400, detail=f"渠道 '{provider_name}' 未配置任何账号")

        client = await pool.get_initialized_provider()
        if client is None:
            # 定时 init 失败/被跳过（渠道禁用、账号 switch off、登录一次性失败）后池里可能没有
            # 已初始化账号；拉模型列表属 Path A（bypass 渠道/账号开关），先按需兜底初始化，
            # 避免"init 失败过一次就永远拉不到模型列表"的死锁。
            last_init_error = ""
            for c in pool.clients:
                if c.disabled:
                    continue
                try:
                    await asyncio.wait_for(c.provider.init_auth(False), timeout=30)
                    if c.provider.is_init():
                        c.auth_ok = True
                        c.auth_checked_at = time.time()
                        c.auth_error = ""
                        client = c.provider
                        break
                except asyncio.TimeoutError:
                    last_init_error = "初始化超时"
                    logger.warning(f"[{provider_name}] 兜底初始化账号 {c.username} 超时")
                except Exception as e:
                    last_init_error = str(e)
                    logger.warning(f"[{provider_name}] 兜底初始化账号 {c.username} 失败: {e}")
        logger.debug(f"获取 {provider_name} 上游模型列表, {client}...")
        if client is None:
            detail = f"渠道 '{provider_name}' 没有可用账号（均未完成初始化）"
            if last_init_error:
                detail += f"，最后错误: {last_init_error}"
            raise HTTPException(status_code=503, detail=detail)

        models = await client.fetch_upstream_model_list()
        if not models:
            fetch_err = getattr(client, "_last_fetch_models_error", "") or ""
            if fetch_err:
                # 上游真的请求失败（网络/HTTP 错误）：502
                logger.warning(f"[{provider_name}] 上游模型列表获取失败: {fetch_err}")
                raise HTTPException(status_code=502, detail=f"上游模型列表获取失败: {fetch_err}")
            # 上游返回 200 但无可导入模型（例如全部被策略过滤、或上游列表为空）：
            # 返回空列表给前端，不报错，由前端提示“无可用模型”。
            logger.info(f"[{provider_name}] 上游返回 200 但模型列表为空，返回空列表给前端")
            return {"provider": provider_name, "upstream_models": []}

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
                auto_update_models = getattr(any_provider, "auto_update_models", True)
                logger.debug(
                    f"[model-refresh] provider={provider_name} auto_update_models={auto_update_models!r} "
                    f"channel_auto_update_models={getattr(pool.channel, 'auto_update_models', None)!r} "
                    f"provider_channel_attached={getattr(any_provider, '_channel', None) is pool.channel}"
                )
                if not auto_update_models:
                    # logger.debug(f"{provider_name} auto_update_models=False，跳过上游拉取")
                    continue

                try:
                    client = await pool.get_initialized_provider()
                    if client is None:
                        continue
                    upstream = await client.fetch_upstream_model_list()
                except Exception:
                    logger.error(f"获取 {provider_name} 上游模型列表失败: {traceback.format_exc()}")
                    continue

                upstream_map = {}
                for model in upstream or []:
                    upstream_id, public_model_id = cls._provider_model_mapping(model)
                    if upstream_id:
                        upstream_map[upstream_id] = public_model_id
                if not upstream_map:
                    # 统一规则：只有真正解析出至少一个模型才允许做对账。
                    # 请求失败、空响应、空列表、响应结构异常、列表项均无有效 ID，
                    # 一律视为本次没有正常返回，整轮不增、不改、不删。
                    fetch_err = getattr(client, "_last_fetch_models_error", "") or ""
                    logger.warning(
                        f"[{provider_name}] 上游未正常返回模型列表，跳过本轮同步（不增/不改/不删）"
                        + (f": {fetch_err}" if fetch_err else "")
                    )
                    continue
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

                if to_add or to_update or to_remove:
                    logger.debug(
                        f"{provider_name} 同步：上游 {len(upstream_ids)} 个，"
                        f"新增 {len(to_add)} 个，更新映射 {len(to_update)} 个，删除失效渠道模型 {len(to_remove)} 个，表中原有 {len(existing_ids)} 个"
                    )
                    # 定时刷新拉到实际模型变更时落通知中心（best-effort，无变更不发，避免刷屏）。
                    try:
                        added = sorted(upstream_map[uid] for uid in to_add)
                        updated = sorted(upstream_map[uid] for uid in to_update)
                        removed = sorted(existing_map[uid] for uid in to_remove)
                        parts = []
                        if added:
                            parts.append(f"新增 {len(added)} 个")
                        if updated:
                            parts.append(f"更新映射 {len(updated)} 个")
                        if removed:
                            parts.append(f"下线 {len(removed)} 个")
                        await PostgresClient.upsert_notification({
                            "severity": "info",
                            "kind": "system",
                            "source": "model_catalog",
                            "title": f"{provider_name} 模型列表已更新",
                            "message": f"渠道 {provider_name} 模型列表变更：{('，'.join(parts)) or '无'}",
                            "dedupe_key": f"model_catalog:{provider_name}",
                            "dedupe_window_seconds": 3600,
                            "provider_name": provider_name,
                            "metadata": {"added": added, "updated": updated, "removed": removed},
                        })
                    except Exception as e:
                        logger.warning(f"模型列表更新通知写入失败: {e}")

        rows = await PostgresClient.list_provider_models(None)
        # 按渠道分组，灌入各 Channel.models（每渠道模型表 = 内存真相源）。
        # 不再维护全局 _model_routes/_model_providers/_model_upstream_map；请求分发扫 Channel.models。
        per_channel: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            per_channel[r["provider"]].append(cls._route_row_from_db(r))
        for provider_name in cls.get_provider_names():
            pool = cls._provider_pools.get(provider_name)
            channel = getattr(pool, "channel", None) if pool else None
            if channel is not None:
                channel.register_models(per_channel.get(provider_name, []))
        await cls.rebuild_model_response_cache()

    @staticmethod
    def _route_row_from_db(r: dict) -> dict:
        """把 provider_models 单行 DB 记录转成 Channel.models 的运行时 row。"""
        extra = r.get("extra_config") if isinstance(r.get("extra_config"), dict) else {}
        return {
            "provider": r["provider"],
            "model_id": r["model_id"],
            "upstream_model_id": r["upstream_model_id"],
            "max_tokens": int(r.get("max_tokens") or 0),
            "thinking_mode": r.get("thinking_mode") or "",
            "thinking_max_tokens": int(r.get("thinking_max_tokens") or r.get("max_thinking_tokens") or 0),
            "max_thinking_tokens": int(r.get("max_thinking_tokens") or r.get("thinking_max_tokens") or 0),
            "extra_config": extra,
            "client_preset": extra.get("client_preset"),
        }

    @classmethod
    def reload_channel_models(cls, provider_name: str, rows: list[dict]) -> None:
        """只重灌单个渠道的 Channel.models（保存模型列表后调用，数据来自 payload，不查库）。"""
        pool = cls._provider_pools.get(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        if channel is None:
            return
        models: list[dict] = []
        for r in rows:
            model_id = r.get("model_id") or r.get("upstream_model_id")
            if not model_id:
                continue
            row = dict(r)
            row.setdefault("model_id", model_id)
            row.setdefault("provider", provider_name)
            models.append(cls._route_row_from_db(row))
        channel.register_models(models)
        cls._mark_models_dirty()

    @classmethod
    def iter_model_candidates(cls, model_id: str):
        """遍历所有渠道，产出能跑该 model_id 的 (provider_name, pool, row)。纯内存扫描，零查库。"""
        for provider_name, pool in cls._provider_pools.items():
            channel = getattr(pool, "channel", None)
            if channel is None:
                continue
            for row in channel.models:
                if row.get("model_id") == model_id:
                    yield provider_name, pool, row

    # ── 模型级冷却内存镜像 ──
    @classmethod
    def set_account_model_cooldown_mirror(cls, provider: str, username: str, model: str, until: float) -> None:
        cls._account_model_cooldowns[(provider, username, model)] = until

    @classmethod
    def clear_account_model_cooldown_mirror(cls, provider: str, username: str, model: str | None = None) -> None:
        if model is not None:
            cls._account_model_cooldowns.pop((provider, username, model), None)
            return
        # 清该账号所有模型级镜像
        for key in [k for k in cls._account_model_cooldowns if k[0] == provider and k[1] == username]:
            cls._account_model_cooldowns.pop(key, None)

    @classmethod
    def _is_account_model_cooling(cls, provider: str, username: str, model: str, now: float) -> bool:
        until = cls._account_model_cooldowns.get((provider, username, model))
        if not until:
            return False
        if until <= now:
            cls._account_model_cooldowns.pop((provider, username, model), None)
            return False
        return True

    @classmethod
    def apply_cooldown_event(cls, provider: str, username: str, model_id: str | None, until: float, reason: str = "") -> None:
        """pubsub cooldown 事件落到本实例内存（账号级写 _cooldown_until，模型级写镜像）。"""
        if model_id:
            cls.set_account_model_cooldown_mirror(provider, username, model_id, until)
            return
        client = cls._find_account_client(provider, username)
        if client is not None and until > time.time():
            client._cooldown_until = until
            client.cooldown_reason = reason

    @classmethod
    def clear_cooldown_event(cls, provider: str, username: str, model_id: str | None = None) -> None:
        """pubsub 解冻事件：清本实例内存冷却（账号级 + 该账号模型级镜像）。

        带 model_id 时只清该模型镜像（模型级成功解除冻结）；否则清账号级 + 全部模型镜像。
        """
        client = cls._find_account_client(provider, username)
        if model_id is not None:
            if client is not None:
                client._failure_cooldown_until = 0
                client._circuit_failures = []
            cls.clear_account_model_cooldown_mirror(provider, username, model_id)
            return
        if client is not None:
            client._cooldown_until = 0
            client.cooldown_reason = ""
            client._failure_cooldown_until = 0
            client._circuit_failures = []
        cls.clear_account_model_cooldown_mirror(provider, username)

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
        if clean_task:
            await asyncio.gather(*clean_task)

    @classmethod
    def _is_model_tpm_cooling(cls, model_id: str, now: float | None = None) -> bool:
        now = now or time.time()
        until = cls._model_tpm_cooldowns.get(model_id)
        if not until:
            return False
        if until <= now:
            cls._model_tpm_cooldowns.pop(model_id, None)
            return False
        return True

    @classmethod
    def apply_model_tpm_cooldown_event(cls, model_id: str, until: float) -> None:
        if not model_id:
            return
        if until > time.time():
            cls._model_tpm_cooldowns[model_id] = until
        else:
            cls._model_tpm_cooldowns.pop(model_id, None)

    @classmethod
    def clear_model_tpm_cooldown_event(cls, model_id: str) -> None:
        """pubsub model_tpm 回源发现 Redis 已无该窗口时，清本实例内存冷却。"""
        if not model_id:
            return
        cls._model_tpm_cooldowns.pop(model_id, None)

    @classmethod
    async def restore_model_tpm_cooldowns(cls) -> None:
        """启动时按仍存活的 Redis 固定窗口恢复已触线模型；不进入请求热路径。"""
        windows = await RedisLimitBackend.list_model_tpm_windows()
        now = time.time()
        for model_id, used, ttl in windows:
            limit = cls._model_tpm_limit(model_id)
            if limit > 0 and used >= limit and ttl > 0:
                cls._model_tpm_cooldowns[model_id] = now + ttl

    @classmethod
    def _model_tpm_limit(cls, model_id: str) -> int:
        """从运行时内存策略/渠道快照计算模型 TPM；零数据库、零 Redis。"""
        limits = []
        providers_config = config.Config.get_providers_snapshot()
        for provider_name in cls.get_model_route_providers(model_id):
            policy = get_effective_provider_policy_sync(provider_name)
            limit = int(policy.get("model_tpm") or 0)
            if limit <= 0:
                cfg = providers_config.get(provider_name, {})
                limit = int(cfg.get("rate_limit", {}).get("tpm_per_model", 0) or 0)
            if limit > 0:
                limits.append(limit)
        return max(limits) if limits else 0

    @classmethod
    async def _model_tpm_available(cls, model_id: str) -> bool:
        """选路热路径仅看本进程冷却镜像，不查询 Redis。"""
        return not cls._is_model_tpm_cooling(model_id)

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
        pool = cls._provider_pools.get(provider_name)
        account_client = next((client for client in (getattr(pool, "clients", None) or []) if client.username == username), None)
        model_limit = cls._model_tpm_limit(model_id)
        if account_client is not None:
            tpm_result = await LimitManager.record_tpm_and_maybe_freeze(
                account_client, model_id, tokens, model_limit
            )
        else:
            model_window = await LimitManager.record_model_tokens(model_id, tokens)
            tpm_result = None if model_window is None else {
                "account_used": 0,
                "account_ttl": 0,
                "model_used": model_window[0],
                "model_ttl": model_window[1],
            }
        if tpm_result is not None:
            account_used = int(tpm_result.get("account_used") or 0)
            account_ttl = int(tpm_result.get("account_ttl") or 0)
            account_limit = int(getattr(account_client, "tpm_limit", 0) or 0) if account_client else 0
            if account_limit > 0 and account_used >= account_limit and account_ttl > 0:
                _freeze_account_local_and_broadcast(
                    account_client, account_ttl, f"tpm 触线 {account_used}/{account_limit}"
                )
            model_used = int(tpm_result.get("model_used") or 0)
            model_ttl = int(tpm_result.get("model_ttl") or 0)
            if model_limit > 0 and model_used >= model_limit and model_ttl > 0:
                until = time.time() + model_ttl
                cls._model_tpm_cooldowns[model_id] = until
                try:
                    import runtime_sync
                    asyncio.create_task(runtime_sync.publish(
                        runtime_sync.EVENT_COOLDOWN,
                        f"model-tpm:{model_id}",
                        extra={
                            "scope": "model_tpm",
                            "model_id": model_id,
                            "until": until,
                            "used": model_used,
                            "limit": model_limit,
                        },
                    ))
                except Exception:
                    pass
        if account_client is not None:
            now = time.time()
            account_client._token_usages = [
                (t, n) for t, n in account_client._token_usages if now - t < 60
            ]
            account_client._token_usages.append((now, tokens))

    @classmethod
    def _score_enabled(cls, provider_name: str) -> bool:
        return bool(cls._provider_pools.get(provider_name))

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
        # 同步渠道领域对象的 TTFT/评分（渠道级统计归位）。
        pool = cls._provider_pools.get(provider_name)
        if pool and pool.channel is not None:
            pool.channel.record_ttft(ewma)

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
        # 同步渠道领域对象的失败降权。
        pool = cls._provider_pools.get(provider_name)
        if pool and pool.channel is not None:
            pool.channel.record_failure()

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
    def record_account_success(cls, provider_name: str | None, username: str | None, model_id: str | None = None, session_id: str | None = None, upstream_model_id: str | None = None, duration_ms: int = 0) -> None:
        """记录一次账号级成功（流式/非流式均计），用于账号级错误率分母。
        与 record_channel_ttft 职责分离：TTFT 仍只在首 token 记，本方法记全量成功。
        成功清零连续失败计数，并记录 session 亲和与全局同上游模型亲和。"""
        if cls._score_enabled(provider_name):
            client = cls._find_account_client(provider_name, username)
            if client is not None:
                client._recent_success.append(time.time())
                client._consecutive_failures = 0
                client._consecutive_successes += 1  # 连续成功让权计数：成功 streak +1
        # 成功即证明账号可达：自动解除运行时冻结（账号级冷却 / 熔断 / 成功模型的模型级冷却），
        # 让账号恢复正常。绝不动 is_frozen（管理员/余额）与 disabled（账号开关关闭）。
        pool = cls._provider_pools.get(provider_name)
        if pool is not None and hasattr(pool, "clear_runtime_freeze_on_success"):
            pool.clear_runtime_freeze_on_success(username, model_id)
        cls._incr_daily_outcome(provider_name, username, success=True)
        cls.record_session_success(session_id, provider_name, username, model_id)
        cls.record_upstream_model_affinity(upstream_model_id, provider_name, username)
        cls.record_short_term_outcome(provider_name, username, success=True, duration_ms=duration_ms)

    @classmethod
    def record_account_failure(cls, provider_name: str | None, username: str | None, reason: str = "", session_id: str | None = None) -> None:
        """记录一次账号级失败，用于账号级错误率分子。渠道级冻结逻辑仍由 record_channel_failure 处理。
        账号级失败累加连续计数并触发秒级熔断；session 级记录反亲和；短期窗口记失败。"""
        if cls._score_enabled(provider_name):
            client = cls._find_account_client(provider_name, username)
            if client is not None:
                client._recent_failure.append(time.time())
                client._consecutive_successes = 0  # 任意失败即清零成功 streak（连续成功让权）
                if cls._is_account_level_failure(reason):
                    client._consecutive_failures += 1
                    # 窗口式短冷却：5 分钟内账号级失败累计 >= 2 即降权冷却，间歇性失败也能触发
                    now = time.time()
                    client._circuit_failures = [t for t in client._circuit_failures if now - t < cls.FAILURE_WINDOW_SECONDS]
                    client._circuit_failures.append(now)
                    window_n = len(client._circuit_failures)
                    if window_n >= cls.WINDOW_CIRCUIT_THRESHOLD:
                        seconds = min(
                            cls.WINDOW_CIRCUIT_MAX,
                            cls.WINDOW_CIRCUIT_BASE + (window_n - cls.WINDOW_CIRCUIT_THRESHOLD) * cls.WINDOW_CIRCUIT_STEP,
                        )
                        client._failure_cooldown_until = time.time() + seconds
                        reason_text = f"windowed_failures={window_n}"
                        # 窗口熔断即一次账号级冻结：复用 _freeze_account 走内存 cooldown + Redis + pubsub 广播，
                        # 与 apply_freeze_policy 的冻结路径对称，使管理端 cooldown_account_count 能统计到该账号
                        # （否则熔断只落内存，选路把账号剔除但页面仍显示"正常"）。
                        # 无运行事件循环（同步单测）时降级为纯内存冷却，保留熔断语义不写 Redis。
                        try:
                            asyncio.get_running_loop()
                            has_loop = True
                        except RuntimeError:
                            has_loop = False
                        pool = cls._provider_pools.get(provider_name)
                        if has_loop and pool is not None and hasattr(pool, "_freeze_account"):
                            pool._freeze_account(client, seconds, reason_text)
                        else:
                            client.set_cooldown(seconds, reason=reason_text)
        cls._incr_daily_outcome(provider_name, username, success=False)
        cls.record_session_failure(session_id, provider_name, username)
        cls.record_short_term_outcome(provider_name, username, success=False, duration_ms=0)

    @classmethod
    def _incr_daily_outcome(cls, provider_name: str | None, username: str | None, success: bool) -> None:
        """合并累加 Redis 当天成功/失败计数（每渠道×账号一 key），用于长期可靠性因子。

        不再每个结果起一个 task 直写 Redis：重试风暴下那会同时产生大量后台 task 和
        ``2 × 事件数`` 条命令。这里只在进程内有界缓冲里合并增量，由 :meth:`_reliability_flush_loop`
        定期用一次 pipeline 批量落盘。缓冲满则丢弃新增量（可靠性统计是可降级数据，
        绝不能反压消息主链路）。无事件循环（同步单测）时直接返回，保持原有降级语义。
        """
        if not provider_name or not username:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        kind = "success" if success else "failure"
        key = f"routing:daily:{provider_name}:{username}:{kind}"
        pending = cls._reliability_pending
        if key not in pending and len(pending) >= cls.RELIABILITY_QUEUE_MAX:
            cls._reliability_dropped += 1
            return
        pending[key] = pending.get(key, 0) + 1
        cls._ensure_reliability_flush_task()

    @classmethod
    def _ensure_reliability_flush_task(cls) -> None:
        """惰性启动可靠性计数 flush 任务（首个事件到达时启动）。"""
        task = cls._reliability_flush_task
        if task is not None and not task.done():
            return
        try:
            cls._reliability_flush_task = asyncio.create_task(cls._reliability_flush_loop())
        except RuntimeError:
            cls._reliability_flush_task = None

    @classmethod
    async def _flush_reliability_counts(cls) -> None:
        """把缓冲里的增量一次性写 Redis（单次 pipeline）。失败即丢弃，不重排回缓冲。"""
        if not cls._reliability_pending:
            return
        batch = cls._reliability_pending
        cls._reliability_pending = {}
        dropped = cls._reliability_dropped
        cls._reliability_dropped = 0
        if dropped:
            logger.warning(
                f"[reliability] 可靠性计数缓冲溢出，丢弃 {dropped} 次增量"
                f"（上限 {cls.RELIABILITY_QUEUE_MAX}）"
            )
        try:
            await RedisLimitBackend.batch_incr_calendar_counts(batch, "day")
        except Exception as exc:
            logger.warning(f"[reliability] 批量写日级计数失败，丢弃本批 {len(batch)} 个 key: {exc}")

    @classmethod
    async def _reliability_flush_loop(cls) -> None:
        while True:
            try:
                await asyncio.sleep(cls.RELIABILITY_FLUSH_INTERVAL)
                await cls._flush_reliability_counts()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[reliability] flush 循环异常: {exc}")

    @classmethod
    async def _account_daily_reliability(cls, provider_name: str | None, username: str | None) -> float:
        """从 Redis 当天计数读长期可靠性（success / max(success+failure, min_samples)）。
        样本不足返回中性 1.0；Redis 不可用返回 1.0。钳到 [RELIABILITY_FLOOR, 1.0]。"""
        if not provider_name or not username:
            return 1.0
        succ, fail = await asyncio.gather(
            RedisLimitBackend.get_calendar_count(f"routing:daily:{provider_name}:{username}:success", "day"),
            RedisLimitBackend.get_calendar_count(f"routing:daily:{provider_name}:{username}:failure", "day"),
        )
        succ = int(succ or 0)
        fail = int(fail or 0)
        total = succ + fail
        if total < cls.RELIABILITY_MIN_SAMPLES:
            return 1.0
        reliability = succ / total
        return max(cls.RELIABILITY_FLOOR, min(1.0, reliability))

    @classmethod
    async def _candidate_reliability(cls, candidates: list[dict]) -> dict[tuple[str, str], float]:
        """批量取候选当天可靠性；Redis 慢时 250ms 内退化为中性值。

        单次 pipeline 读取所有候选的 success/failure 当天计数（``2 × 候选数`` 个 key
        合并到一次往返），替代原先对每个候选并发调用 ``_account_daily_reliability``
        （各自 2 次 GET）——大并发 + 多轮重试会把逐候选扇出乘法放大。可靠性钳制口径
        与 :meth:`_account_daily_reliability` 保持一致。
        """
        keys: dict[tuple[str, str], None] = {}
        for c in candidates:
            keys.setdefault((c["provider_name"], c["account_client"].username), None)
        if not keys:
            return {}
        neutral = {key: 1.0 for key in keys}
        # 每个候选两个日历计数 key：success / failure。用列表保持与候选一一对应的顺序。
        count_keys: list[str] = []
        for provider_name, username in keys:
            count_keys.append(f"routing:daily:{provider_name}:{username}:success")
            count_keys.append(f"routing:daily:{provider_name}:{username}:failure")
        counts = await aux_redis_call(
            RedisLimitBackend.batch_get_calendar_counts(count_keys, "day"),
            stage="candidate_reliability",
            timeout=ROUTING_AUX_REDIS_TIMEOUT_SECONDS,
            default=None,
        )
        if not counts:
            return neutral
        out: dict[tuple[str, str], float] = {}
        for provider_name, username in keys:
            succ = int(counts.get(f"routing:daily:{provider_name}:{username}:success", 0) or 0)
            fail = int(counts.get(f"routing:daily:{provider_name}:{username}:failure", 0) or 0)
            total = succ + fail
            if total < cls.RELIABILITY_MIN_SAMPLES:
                out[(provider_name, username)] = 1.0
            else:
                out[(provider_name, username)] = max(
                    cls.RELIABILITY_FLOOR, min(1.0, succ / total)
                )
        return out

    @classmethod
    def _candidate_ttft_min(cls, candidates: list[dict]) -> float | None:
        """候选集中最快 ttft_ewma；用于相对速度排名。无任何 ttft 数据返回 None。"""
        ttft_values = []
        for c in candidates:
            ewma = cls._channel_scores.get(c["provider_name"], {}).get("ttft_ewma_ms")
            if ewma and ewma > 0:
                ttft_values.append(float(ewma))
        return min(ttft_values) if ttft_values else None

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
    def _session_anti_affinity_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient) -> float:
        """session 反亲和：连续失败降权/排除。无 session 或无失败记录返回 1.0。"""
        if not session_id:
            return 1.0
        now = time.time()
        account_key = cls._account_key(provider_name, account_client.username)
        fail_rec = cls._session_failures.get(session_id, {}).get(account_key)
        if fail_rec and now - fail_rec["last_ts"] < cls.SESSION_FAILURE_TTL:
            if fail_rec["count"] >= cls.SESSION_FAILURE_EXCLUDE:
                return 0.0  # 该 session 直接排除此账号
            return 0.3 ** fail_rec["count"]
        return 1.0

    @classmethod
    def _session_affinity_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient) -> float:
        """session 亲和：成功复用升权（1.3）。无 session 或未命中返回 1.0。"""
        if not session_id:
            return 1.0
        now = time.time()
        account_key = cls._account_key(provider_name, account_client.username)
        aff = cls._session_affinity.get(session_id)
        if aff and now - aff["last_success_ts"] < cls.SESSION_AFFINITY_TTL and aff["account_key"] == account_key:
            return cls.SESSION_AFFINITY_FACTOR
        return 1.0

    @classmethod
    def _session_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient) -> float:
        """session 维度系数：反亲和（连续失败降权/排除）× 亲和（成功复用升权）。无 session 或无记录返回 1.0。
        保留组合语义供历史调用/测试；评分主链路改用 _session_anti_affinity_factor × _reuse_affinity_factor
        （亲和与 upstream 亲和取最大值，不再连乘）。"""
        return cls._session_anti_affinity_factor(session_id, provider_name, account_client) * cls._session_affinity_factor(session_id, provider_name, account_client)

    @classmethod
    def _reuse_affinity_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient, upstream_model_id: str | None = None) -> float:
        """复用升权因子：session 亲和与 upstream 模型亲和取最大值（不再连乘）。
        二者目标高度重叠（都是"最近成功的继续用"），取最大保留复用收益但不放大概率达 >1.6 的叠加粘性。"""
        account_key = cls._account_key(provider_name, account_client.username)
        session_aff = cls._session_affinity_factor(session_id, provider_name, account_client)
        upstream_aff = cls._upstream_model_affinity_factor(upstream_model_id, provider_name, account_key)
        return max(session_aff, upstream_aff)

    @classmethod
    def _success_rotation_factor(cls, account_client: AccountClient) -> float:
        """连续成功让权：成功 streak 超过 grace 后指数衰减让权，把流量让给其它健康渠道。
        ≤ grace → 1.0；超 1 次 → ×0.8，依此衰减到 CONSECUTIVE_SUCCESS_FLOOR 封底。失败清零回到 1.0。"""
        n = account_client._consecutive_successes
        if n <= cls.CONSECUTIVE_SUCCESS_GRACE:
            return 1.0
        excess = n - cls.CONSECUTIVE_SUCCESS_GRACE
        return max(cls.CONSECUTIVE_SUCCESS_FLOOR, cls.CONSECUTIVE_SUCCESS_DECAY ** excess)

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
        # 同上游模型亲和：TTL 外删除
        expired_model_aff = [
            umid for umid, rec in cls._upstream_model_affinity.items()
            if now - rec.get("last_success_ts", 0) > cls.UPSTREAM_MODEL_AFFINITY_TTL
        ]
        for umid in expired_model_aff:
            cls._upstream_model_affinity.pop(umid, None)
        # 短期窗口：裁剪每个账号窗口外样本，空列表回收
        for key in list(cls._short_term_outcomes.keys()):
            recs = cls._short_term_outcomes[key]
            recs[:] = [r for r in recs if now - r.get("ts", 0) < cls.SHORT_WINDOW_SECONDS]
            if not recs:
                cls._short_term_outcomes.pop(key, None)

    @classmethod
    def record_upstream_model_affinity(cls, upstream_model_id: str | None, provider_name: str | None, username: str | None) -> None:
        """记录全局同上游模型亲和：该 upstream_model_id 最近被哪个账号成功命中。
        选路时候选若同 upstream_model_id 且同 account，获亲和升权（prompt cache 复用前提）。"""
        if not upstream_model_id:
            return
        cls._upstream_model_affinity[upstream_model_id] = {
            "account_key": cls._account_key(provider_name, username),
            "last_success_ts": time.time(),
        }

    @classmethod
    def _upstream_model_affinity_factor(cls, upstream_model_id: str | None, provider_name: str, account_key: str) -> float:
        """同上游模型亲和因子：候选的 upstream_model_id 最近被本账号成功命中过且在 TTL 内 → UPSTREAM_MODEL_AFFINITY_FACTOR；
        upstream_model_id 未命中或 account 不同 → 1.0（cache 命中要同账号同模型才有效，account 不同不升权）。"""
        if not upstream_model_id:
            return 1.0
        rec = cls._upstream_model_affinity.get(upstream_model_id)
        if not rec:
            return 1.0
        if time.time() - rec.get("last_success_ts", 0) >= cls.UPSTREAM_MODEL_AFFINITY_TTL:
            return 1.0
        if rec.get("account_key") == account_key:
            return cls.UPSTREAM_MODEL_AFFINITY_FACTOR
        return 1.0

    @classmethod
    def record_short_term_outcome(cls, provider_name: str | None, username: str | None, success: bool, duration_ms: int = 0) -> None:
        """记录短期窗口（4分钟/10次）内的成功/失败/耗时样本，供短期成功率偏好与响应均衡因子读取。"""
        if not provider_name or not username:
            return
        key = cls._account_key(provider_name, username)
        now = time.time()
        recs = cls._short_term_outcomes.setdefault(key, [])
        recs[:] = [r for r in recs if now - r.get("ts", 0) < cls.SHORT_WINDOW_SECONDS]
        recs.append({"ts": now, "success": bool(success), "duration_ms": int(duration_ms or 0)})
        # 只保留最近 SHORT_WINDOW_MAX_SAMPLES 条
        if len(recs) > cls.SHORT_WINDOW_MAX_SAMPLES:
            del recs[: len(recs) - cls.SHORT_WINDOW_MAX_SAMPLES]

    @classmethod
    def _short_term_samples(cls, account_key: str) -> list[dict]:
        """读取并就地裁剪账号短期窗口样本到窗口内，返回列表（不截断到 10 条，读取侧按需取最近 N 条）。"""
        recs = cls._short_term_outcomes.get(account_key)
        if not recs:
            return []
        now = time.time()
        recs[:] = [r for r in recs if now - r.get("ts", 0) < cls.SHORT_WINDOW_SECONDS]
        if not recs:
            cls._short_term_outcomes.pop(account_key, None)
            return []
        return recs

    @classmethod
    def _short_term_success_factor(cls, account_key: str) -> float:
        """短期成功率偏好因子（4分钟/10次窗口）。
        窗口内有失败记录时（报错触发），成功率越高因子越高（[FLOOR, BOOST]）；
        窗口内无失败记录时返回 1.0（正常基线，不额外扰动）。"""
        recs = cls._short_term_samples(account_key)
        if not recs:
            return 1.0
        recent = recs[-cls.SHORT_WINDOW_MAX_SAMPLES:]
        total = len(recent)
        failures = sum(1 for r in recent if not r.get("success"))
        if failures == 0:
            return 1.0
        success_rate = (total - failures) / total
        return cls.SHORT_TERM_SUCCESS_FLOOR + (cls.SHORT_TERM_SUCCESS_BOOST - cls.SHORT_TERM_SUCCESS_FLOOR) * success_rate

    @classmethod
    def _short_term_latency_factor(cls, account_key: str) -> float:
        """短期响应均衡因子：取该账号窗口内最近 10 次成功的中位耗时，
        最近一次成功耗时若 > 中位×OVERSHOOT（远超均值）则短期降权；否则 1.0。
        样本不足（<2 条成功）返回 1.0。"""
        recs = cls._short_term_samples(account_key)
        if not recs:
            return 1.0
        recent = recs[-cls.SHORT_WINDOW_MAX_SAMPLES:]
        success_durations = [int(r.get("duration_ms") or 0) for r in recent if r.get("success") and r.get("duration_ms")]
        if len(success_durations) < 2:
            return 1.0
        last_duration = success_durations[-1]
        sorted_d = sorted(success_durations[:-1])  # 历史样本（不含本次）做中位基准
        if not sorted_d:
            return 1.0
        mid = len(sorted_d) // 2
        median = float(sorted_d[mid])
        if median <= 0:
            return 1.0
        # 绝对慢分支：最近一次成功耗时本身超阈值即罚，堵「一直慢->中位也慢->相对分支永不触发」漏洞。
        if last_duration > cls.ABSOLUTE_SLOW_THRESHOLD_MS:
            return cls.SHORT_TERM_LATENCY_PENALTY
        if last_duration > median * cls.SHORT_TERM_LATENCY_OVERSHOOT:
            return cls.SHORT_TERM_LATENCY_PENALTY
        return 1.0

    @classmethod
    def _absolute_slow_factor(cls, provider_name: str, account_key: str) -> float:
        """绝对慢兜底：渠道 TTFT EWMA 或 账号近期成功样本中位耗时超阈值 -> 重罚。
        相对速度排名只看池内相对快慢；本因子补「绝对慢」维度，避免一直慢的渠道
        因相对最快而持续被选中。任一信号超阈值即罚。"""
        # 信号1：渠道级 TTFT EWMA（首 token 慢）
        ttft_ewma = cls._channel_scores.get(provider_name, {}).get("ttft_ewma_ms")
        if ttft_ewma and float(ttft_ewma) > cls.ABSOLUTE_SLOW_THRESHOLD_MS:
            return cls.ABSOLUTE_SLOW_PENALTY
        # 信号2：账号级近期成功样本中位全量耗时（整体慢）
        recs = cls._short_term_samples(account_key)
        if recs:
            durations = [int(r.get("duration_ms") or 0) for r in recs if r.get("success") and r.get("duration_ms")]
            if len(durations) >= 2:
                durations.sort()
                mid = len(durations) // 2
                if float(durations[mid]) > cls.ABSOLUTE_SLOW_THRESHOLD_MS:
                    return cls.ABSOLUTE_SLOW_PENALTY
        return 1.0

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
            channel = getattr(account_client, "channel", None)
            billing_mode = getattr(channel, "billing_mode", cls._provider_billing_mode.get(provider_name, "token"))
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
    def _pick_window_factor(cls, picks: list[float], now: float) -> tuple[float, list[float]]:
        """账号级滑窗计数 → 频率因子（线性）。返回 (factor, 清理后的近期时间戳)。
        0~SOFT_CAP 次为 1.0（不惩罚）；之后线性衰减到 0.3 封底，避免饿死。"""
        recent = [t for t in picks if now - t < cls.PICK_WINDOW_SECONDS]
        n = len(recent)
        if n <= cls.PICK_SOFT_CAP:
            return 1.0, recent
        excess = n - cls.PICK_SOFT_CAP
        return max(0.3, 1.0 - excess * 0.15), recent

    @classmethod
    def _provider_pick_window_factor(cls, picks: list[float], now: float) -> tuple[float, list[float]]:
        """渠道级滑窗计数 → 频率因子（指数）。返回 (factor, 清理后的近期时间戳)。
        命中 < PROVIDER_PICK_THRESHOLD 不降权；达到阈值起按指数衰减到 PROVIDER_PICK_FLOOR 封底。
        指数衰减比线性更激进，避免高分渠道在被高频命中后仍持续垄断。"""
        recent = [t for t in picks if now - cls.PICK_WINDOW_SECONDS < t <= now]
        n = len(recent)
        if n < cls.PROVIDER_PICK_THRESHOLD:
            return 1.0, recent
        exponent = n - cls.PROVIDER_PICK_THRESHOLD + 1
        factor = cls.PROVIDER_PICK_DECAY_BASE ** exponent
        return max(cls.PROVIDER_PICK_FLOOR, factor), recent

    @classmethod
    def _clean_provider_pick_history(cls, now: float) -> list[tuple[float, str]]:
        """清理 provider pick history：只保留最近 10 分钟内的最近 20 轮成功选择。"""
        cutoff = now - cls.PROVIDER_USAGE_HISTORY_WINDOW_SECONDS
        recent = [(t, p) for (t, p) in cls._provider_pick_history if t >= cutoff]
        if len(recent) > cls.PROVIDER_USAGE_HISTORY_MAX_ROUNDS:
            recent = recent[-cls.PROVIDER_USAGE_HISTORY_MAX_ROUNDS:]
        cls._provider_pick_history = recent
        return recent

    @classmethod
    def _last_used_provider(cls, now: float | None = None) -> str | None:
        """最近一次成功 reserve 的渠道名；用于非智能策略相邻两轮避让同渠道。"""
        history = cls._clean_provider_pick_history(now if now is not None else time.time())
        return history[-1][1] if history else None

    @classmethod
    def _avoid_last_provider(cls, candidates: list[dict]) -> list[dict]:
        """排除上一次命中的渠道；若排除后为空则回退原候选，避免单渠道被饿死。"""
        if not candidates:
            return candidates
        last_provider = cls._last_used_provider()
        if not last_provider:
            return candidates
        filtered = [c for c in candidates if c.get("provider_name") != last_provider]
        return filtered or candidates

    @classmethod
    def _provider_recent_usage_counts(cls, provider_name: str, history: list[tuple[float, str]] | None = None) -> dict[int, int]:
        """统计 provider 在最近 3/5/10/20 轮成功选择中的出现次数。"""
        if history is None:
            history = cls._provider_pick_history
        providers = [p for _t, p in history]
        return {
            3: sum(1 for p in providers[-3:] if p == provider_name),
            5: sum(1 for p in providers[-5:] if p == provider_name),
            10: sum(1 for p in providers[-10:] if p == provider_name),
            20: sum(1 for p in providers[-20:] if p == provider_name),
        }

    @classmethod
    def _provider_recent_usage_score(cls, provider_name: str, base_score: float, median_score: float, now: float | None = None) -> float:
        """按最近轮次使用频率把 provider 权重降到概率档。

        最近 3 轮保持基本正常；最近 5/10/20 轮命中过多时逐级降档。
        高频档用 min(base_score * factor, median_score * cap) 限制高分渠道继续碾压。"""
        if base_score <= 0 or not provider_name:
            return max(0.0, base_score)
        history = cls._clean_provider_pick_history(now if now is not None else time.time())
        counts = cls._provider_recent_usage_counts(provider_name, history)
        cap_base = median_score if median_score > 0 else base_score

        if counts[20] >= cls.PROVIDER_USAGE_20_COUNT:
            return min(base_score * cls.PROVIDER_USAGE_20_FACTOR, cap_base * cls.PROVIDER_USAGE_20_MEDIAN_CAP)
        if counts[10] >= cls.PROVIDER_USAGE_10_COUNT:
            return min(base_score * cls.PROVIDER_USAGE_10_FACTOR, cap_base * cls.PROVIDER_USAGE_10_MEDIAN_CAP)
        if counts[5] >= cls.PROVIDER_USAGE_5_COUNT:
            return base_score * cls.PROVIDER_USAGE_5_FACTOR
        return base_score

    @classmethod
    def _frequency_factor(cls, account_client: AccountClient, provider_name: str | None = None) -> float:
        """短期滑窗频率惩罚：账号级（线性） + 渠道级（指数），任一维度高频都会降权。

        账号级：该账号窗口内被选中次数过多 → 降权（打破单账号粘性）。
        渠道级：该 provider 窗口内被选中次数过多 → 指数降权（打破同渠道多账号轮转绕过账号级惩罚的粘性）。
        取两者更严一方，避免相乘跌破封底饿死。"""
        now = time.time()

        account_factor, account_picks = cls._pick_window_factor(account_client._recent_picks, now)
        account_client._recent_picks = account_picks  # 顺手清理过期时间戳

        if not provider_name:
            return account_factor

        provider_picks = cls._provider_recent_picks.get(provider_name, [])
        provider_factor, provider_picks = cls._provider_pick_window_factor(provider_picks, now)
        if provider_picks:
            cls._provider_recent_picks[provider_name] = provider_picks  # 顺手清理过期时间戳
        else:
            cls._provider_recent_picks.pop(provider_name, None)  # 清空则移除 key，避免长期积累空列表

        return min(account_factor, provider_factor)

    @classmethod
    def _account_error_rate(cls, account_client: AccountClient) -> float:
        """账号级错误率：当前有效错误率滑窗内 failure / (success + failure)。

        窗口长度由全局错误水位动态伸缩（_effective_error_window）：高错误期缩短，
        加快账号恢复，避免系统性失败时把所有账号饿死。"""
        now = time.time()
        window = cls._effective_error_window()
        s = [t for t in account_client._recent_success if now - t < window]
        f = [t for t in account_client._recent_failure if now - t < window]
        account_client._recent_success = s
        account_client._recent_failure = f
        total = len(s) + len(f)
        return len(f) / total if total > 0 else 0.0

    @classmethod
    def _global_recent_failure_count(cls) -> int:
        """全局近期失败计数：聚合各渠道 _channel_scores 的 recent_failures 累计计数。
        用于错误率窗口阶梯伸缩的输入。无数据返回 0。"""
        total = 0
        for provider_name, scores in cls._channel_scores.items():
            try:
                total += int(scores.get("recent_failures", 0) or 0)
            except (TypeError, ValueError):
                continue
        return total

    @classmethod
    def _effective_error_window(cls) -> float:
        """账号级错误率滑窗长度：全局错误水位越高窗口越短（阶梯），低错误期返回 ERROR_WINDOW_SECONDS 基线。

        ⚠️ 只影响账号级错误率窗口，绝不触碰熔断窗口 FAILURE_WINDOW_SECONDS（两者必须解耦）。
        """
        global_fail = cls._global_recent_failure_count()
        for threshold, window in cls.ERROR_WINDOW_TIERS:
            if global_fail >= threshold:
                return float(window)
        return float(cls.ERROR_WINDOW_SECONDS)

    @classmethod
    def _channel_error_rate(cls, provider_name: str | None) -> float:
        """渠道级近期错误率：取 _channel_scores 维护的 error_rate（由 record_channel_ttft/failure 更新）。
        补全用户强调缺失的"渠道级"维度。无数据返回 0.0（不惩罚）。"""
        if not provider_name:
            return 0.0
        try:
            return float(cls._channel_scores.get(provider_name, {}).get("error_rate", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    async def _api_key_volume_factor(cls, api_key: str | None) -> float:
        """读当前请求所用 API Key 的 RPM 窗口用量 → 阶梯映射出 volume_factor（0.0~MAX）。

        流量越高 volume_factor 越大 → 评分时对近期错误渠道/账号抑制越狠。
        api_key 为空 / Redis 不可用 / 读取出错时返回 0.0（退化为旧行为，不额外抑制）。
        只查单窗口（requests_per_minute），不调完整的 get_usage，轻量。"""
        if not api_key:
            return 0.0
        subject = RateLimiter._subject(api_key)
        # 请求级缓存：同一请求因模型组/重试会多次算 volume，但同一 API key 的 RPM 窗口
        # 一次请求内读一次即可。缓存挂在 begin_routing_redis_scope 建立的 state 上，
        # 随请求结束自然失效，绝不跨请求共享陈旧值。
        scope = routing_redis_state()
        cache = scope.get("cache") if isinstance(scope, dict) else None
        cache_key = f"api_key_volume:{subject}"
        if isinstance(cache, dict) and cache_key in cache:
            return cache[cache_key]
        result = await aux_redis_call(
            RedisLimitBackend.get_window(f"api-key:{subject}:requests_per_minute"),
            stage="api_key_volume",
            timeout=ROUTING_AUX_REDIS_TIMEOUT_SECONDS,
            default=(0, 0),
        )
        used, _ttl = result or (0, 0)
        rpm = int(used or 0)
        if rpm <= 0:
            factor = 0.0
        else:
            factor = 0.0
            for threshold, tier_factor in cls.VOLUME_RPM_TIERS:
                if rpm >= threshold:
                    factor = tier_factor
            # 超过最高阶梯阈值按封顶计；负值兜底
            if rpm > cls.VOLUME_RPM_TIERS[-1][0]:
                factor = cls.VOLUME_RPM_MAX
            factor = max(0.0, factor)
        if isinstance(cache, dict):
            cache[cache_key] = factor
        return factor

    @classmethod
    def _volume_error_factor(cls, volume_factor: float, account_error_rate: float, channel_error_rate: float) -> float:
        """流量驱动的近期错误抑制因子（渠道级 + 账号级，取更严一方）。

        1 - volume_factor * max(acct_err, chan_err)：流量越高且错误越高 → 抑制越狠。
        volume_factor=0（低流量或无 RPM 数据）→ 1.0 不抑制（旧行为）。封底 VOLUME_ERROR_FLOOR。"""
        if volume_factor <= 0:
            return 1.0
        combined = max(account_error_rate, channel_error_rate)
        if combined <= 0:
            return 1.0
        return max(cls.VOLUME_ERROR_FLOOR, 1.0 - volume_factor * combined)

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
    def _provider_first_weighted_pick(cls, candidates: list[dict], *, explore: bool = False) -> dict | None:
        """provider-first 带权随机：先按 provider 聚合选渠道，再在该渠道内选账号。

        - provider 聚合用该渠道内候选的最大分（max），不按账号数线性放大渠道中奖率。
        - 最近 10 分钟内的最近 20 轮里使用频繁的 provider 会进入概率降档，不再完全靠高分碾压。
        - 用降档后的 provider 权重带权随机选 provider；选中后在其候选内再用 `_weighted_pick` 选账号。
        - 只有一个 provider 时仍会选中它，避免误伤可用性。
        - explore=True 时忽略速度权重与使用降档，在所有已进池的 provider 间均匀随机选一个
          （intermittent exploration），给非 top 渠道间歇性打一次流量，避免流量锁死在少数渠道上。
        """
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        if explore:
            # 间歇性探索轮：不按分加权，池内 provider 均匀随机。账号仍在选中 provider 内带权选。
            groups: dict[str, list[dict]] = {}
            for c in candidates:
                groups.setdefault(c["provider_name"], []).append(c)
            chosen_provider_name = random.choice(list(groups.keys()))
            return cls._weighted_pick(groups[chosen_provider_name])

        now = time.time()
        # 1) 按 provider 分组
        groups: dict[str, list[dict]] = {}
        for c in candidates:
            groups.setdefault(c["provider_name"], []).append(c)

        # 2) 每个 provider 聚合分数 = max(候选 score)，避免同 provider 多账号/多模型候选放大中奖率
        base_scores: dict[str, float] = {}
        for provider_name, members in groups.items():
            base_scores[provider_name] = max(max(0.0, m["route_info"]["score"]) for m in members)
        sorted_scores = sorted(base_scores.values())
        mid = len(sorted_scores) // 2
        median_score = sorted_scores[mid] if len(sorted_scores) % 2 else (sorted_scores[mid - 1] + sorted_scores[mid]) / 2

        # 3) 最近轮次使用过多的 provider 降到概率档
        summaries: list[dict] = []
        for provider_name, members in groups.items():
            base_score = base_scores[provider_name]
            adjusted_score = cls._provider_recent_usage_score(provider_name, base_score, median_score, now)
            summaries.append({"provider_name": provider_name, "weight": adjusted_score, "members": members})

        # 3.5) Exploration：给每个 provider 权重一个相对全局最高分的 epsilon 下限，
        # 让最快那条大概率命中，但偶尔（约 EXPLORE_EPSILON）轮转给次优候选，避免一味死磕。
        top_weight = max((s["weight"] for s in summaries), default=0.0)
        if top_weight > 0:
            floor = top_weight * cls.EXPLORE_EPSILON
            for s in summaries:
                if s["weight"] < floor:
                    s["weight"] = floor

        # 4) 带权随机选 provider
        total = sum(s["weight"] for s in summaries)
        if total <= 0:
            chosen_provider = random.choice(summaries)
        else:
            target = random.uniform(0, total)
            cursor = 0.0
            chosen_provider = summaries[-1]
            for s in summaries:
                cursor += s["weight"]
                if cursor >= target:
                    chosen_provider = s
                    break

        # 5) 在选中 provider 内带权随机选账号
        return cls._weighted_pick(chosen_provider["members"])

    @classmethod
    def _speed_score(cls, provider_name: str, ttft_min: float | None, no_data_baseline: float = 0.5) -> float:
        """速度分：给了候选集 ttft_min 时按相对排名（最快=1.0，慢的按比例衰减，下限 0.1）；
        否则退化为旧的绝对值曲线（向后兼容同步测试）。无 ttft 数据给 no_data_baseline
        （默认 0.5 向后兼容；score 主链路传 SPEED_NO_DATA_BASELINE=0.7 以缩小冷渠道差距）。"""
        ttft_ewma = cls._channel_scores.get(provider_name, {}).get("ttft_ewma_ms")
        if not ttft_ewma or ttft_ewma <= 0:
            return no_data_baseline
        if ttft_min and ttft_min > 0:
            return min(1.0, max(0.1, ttft_min / ttft_ewma))
        return min(1.0, max(0.0, 1000 / ttft_ewma / 10))

    @classmethod
    def _intelligent_score(cls, provider_name: str, account_client: AccountClient, model_id: str, session_id: str | None = None, reliability_factor: float = 1.0, ttft_min: float | None = None, upstream_model_id: str | None = None, volume_factor: float = 0.0) -> dict:
        """智能评分：多维度加权（速度、错误率、余额、优先级、权重）× 长期可靠性。

        reliability_factor / ttft_min 由异步选择器传入（读 Redis 日级成功率 + 候选集最快 ttft）；
        缺省 1.0 / None 时退化为旧行为，供同步单测直接调用。"""
        # Check frozen
        if account_client.is_frozen:
            return {"score": 0, "frozen": True}
        # 近期窗口失败短冷断：冷却期内不参与选择
        if account_client._failure_cooldown_until > time.time():
            return {"score": 0, "consecutive_cooldown": True}
        # Check balance
        if account_client.balance is not None and account_client.balance_threshold > 0:
            if account_client.balance < account_client.balance_threshold:
                return {"score": 0, "frozen": True, "balance_low": True}
        # Speed score (0-1) — 相对排名（有 ttft_min 时）
        speed_score = cls._speed_score(provider_name, ttft_min, cls.SPEED_NO_DATA_BASELINE)
        # Error score (0-1) — 账号级即时错误率（动态窗口，瞬时波动信号）
        error_rate = cls._account_error_rate(account_client)
        # 连续失败指数降权：连续报错比间隔报错惩罚更重
        consecutive_factor = cls.CONSECUTIVE_DECAY_INTELLIGENT ** account_client._consecutive_failures
        error_score = max(0.0, 1.0 - error_rate) * consecutive_factor
        # 流量驱动的近期错误抑制（渠道级 + 账号级）：高 QPS 的 key 对最近报错的渠道/账号更保守
        volume_error_factor = cls._volume_error_factor(volume_factor, error_rate, cls._channel_error_rate(provider_name))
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
        # Frequency penalty — 用多了降权（短期滑窗），打破粘性（账号级 + 渠道级）
        frequency_score = cls._frequency_factor(account_client, provider_name)
        # Session 维度拆分：反亲和（失败降权/排除）单独乘；亲和与 upstream 亲和取最大值（见 reuse_factor）
        session_anti_score = cls._session_anti_affinity_factor(session_id, provider_name, account_client)
        account_key = cls._account_key(provider_name, account_client.username)
        # 复用升权：session 亲和 × upstream 亲和 → 取最大值，不再连乘（避免 1.3×1.3 叠加粘性）
        reuse_score = min(cls._reuse_affinity_factor(session_id, provider_name, account_client, upstream_model_id), cls.INTELLIGENT_AFFINITY_CAP)
        upstream_model_score = cls._upstream_model_affinity_factor(upstream_model_id, provider_name, account_key)
        short_term_success_score = cls._short_term_success_factor(account_key)
        short_term_latency_score = cls._short_term_latency_factor(account_key)
        # 绝对慢兜底：渠道 TTFT / 账号近期成功中位超阈值即重罚，补相对速度排名缺的「绝对慢」维度
        absolute_slow_score = cls._absolute_slow_factor(provider_name, account_key)
        # 连续成功让权：成功 streak 超过 grace 后指数衰减，主动把流量让给其它健康渠道
        success_rotation_score = cls._success_rotation_factor(account_client)
        # Total score — priority 提到 25%，用多了/接近限流的账号被乘性因子压低；
        # reliability_factor 把"当天长期失败率"作为乘性因子叠加（解冻 ≠ 回满血）
        total_score = (
            speed_score * 0.20 +
            error_score * 0.25 +
            balance_score * 0.15 +
            priority_score * 0.25 +
            weight_score * 0.15
        ) * quota_score * headroom_score * frequency_score * session_anti_score * reuse_score * reliability_factor * short_term_success_score * short_term_latency_score * success_rotation_score * volume_error_factor * absolute_slow_score
        return {
            "score": total_score,
            "speed_score": speed_score,
            "error_score": error_score,
            "balance_score": balance_score,
            "priority_score": priority_score,
            "weight_score": weight_score,
            "quota_score": quota_score,
            "headroom_score": headroom_score,
            "volume_error_factor": volume_error_factor,
            "frequency_score": frequency_score,
            "consecutive_failures": account_client._consecutive_failures,
            "consecutive_factor": consecutive_factor,
            "session_score": cls._session_factor(session_id, provider_name, account_client),
            "session_anti_affinity_score": session_anti_score,
            "reuse_score": reuse_score,
            "reliability_factor": reliability_factor,
            "upstream_model_score": upstream_model_score,
            "short_term_success_score": short_term_success_score,
            "short_term_latency_score": short_term_latency_score,
            "absolute_slow_score": absolute_slow_score,
            "success_rotation_score": success_rotation_score,
            "frozen": False,
        }

    @classmethod
    def _fast_intelligent_score(cls, provider_name: str, account_client: AccountClient, model_id: str, session_id: str | None = None, reliability_factor: float = 1.0, ttft_min: float | None = None, upstream_model_id: str | None = None, volume_factor: float = 0.0) -> dict:
        """快速智能评分：速度 × 可靠性 乘性主导（快但 flaky 会被可靠性直接压下去），辅以少量加性微调。

        reliability_factor / ttft_min 由异步选择器传入；缺省退化为旧行为供同步单测直接调用。"""
        # Check frozen
        if account_client.is_frozen:
            return {"score": 0, "frozen": True}
        # 近期窗口失败短冷断：冷却期内不参与选择
        if account_client._failure_cooldown_until > time.time():
            return {"score": 0, "consecutive_cooldown": True}
        # Check balance
        if account_client.balance is not None and account_client.balance_threshold > 0:
            if account_client.balance < account_client.balance_threshold:
                return {"score": 0, "frozen": True, "balance_low": True}
        # Speed score (0-1) — 相对排名（有 ttft_min 时）
        speed_score = cls._speed_score(provider_name, ttft_min, cls.SPEED_NO_DATA_BASELINE)
        # Error score (0-1) — 账号级即时错误率（动态窗口）
        error_rate = cls._account_error_rate(account_client)
        # 连续失败指数降权：速度优先策略对失败更不宽容，衰减更激进
        consecutive_factor = cls.CONSECUTIVE_DECAY_FAST ** account_client._consecutive_failures
        error_score = max(0.0, 1.0 - error_rate) * consecutive_factor
        # 流量驱动的近期错误抑制（渠道级 + 账号级）
        volume_error_factor = cls._volume_error_factor(volume_factor, error_rate, cls._channel_error_rate(provider_name))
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
        # Frequency penalty — 用多了降权（短期滑窗），打破粘性（账号级 + 渠道级）
        frequency_score = cls._frequency_factor(account_client, provider_name)
        # Session 维度拆分：反亲和单独乘；亲和与 upstream 亲和取最大值（见 reuse_score）
        session_anti_score = cls._session_anti_affinity_factor(session_id, provider_name, account_client)
        account_key = cls._account_key(provider_name, account_client.username)
        reuse_score = min(cls._reuse_affinity_factor(session_id, provider_name, account_client, upstream_model_id), cls.FAST_AFFINITY_CAP)
        upstream_model_score = cls._upstream_model_affinity_factor(upstream_model_id, provider_name, account_key)
        short_term_success_score = cls._short_term_success_factor(account_key)
        short_term_latency_score = cls._short_term_latency_factor(account_key)
        # 绝对慢兜底：渠道 TTFT / 账号近期成功中位超阈值即重罚，补相对速度排名缺的「绝对慢」维度
        absolute_slow_score = cls._absolute_slow_factor(provider_name, account_key)
        # 连续成功让权：成功 streak 超过 grace 后指数衰减，主动把流量让给其它健康渠道
        success_rotation_score = cls._success_rotation_factor(account_client)
        # Total score：速度 × 可靠性 乘性主导（快但 flaky 不再碾压稳定渠道）；
        # 其余维度降为小权重加性微调，避免完全忽略 priority/balance。
        base = (
            error_score * 0.10 +
            balance_score * 0.10 +
            priority_score * 0.08 +
            weight_score * 0.05
        )
        total_score = (speed_score * 0.67 + base) * reliability_factor * quota_score * headroom_score * frequency_score * session_anti_score * reuse_score * short_term_success_score * short_term_latency_score * success_rotation_score * volume_error_factor * absolute_slow_score
        return {
            "score": total_score,
            "speed_score": speed_score,
            "error_score": error_score,
            "balance_score": balance_score,
            "priority_score": priority_score,
            "weight_score": weight_score,
            "quota_score": quota_score,
            "headroom_score": headroom_score,
            "volume_error_factor": volume_error_factor,
            "frequency_score": frequency_score,
            "consecutive_failures": account_client._consecutive_failures,
            "consecutive_factor": consecutive_factor,
            "session_score": cls._session_factor(session_id, provider_name, account_client),
            "session_anti_affinity_score": session_anti_score,
            "reuse_score": reuse_score,
            "reliability_factor": reliability_factor,
            "upstream_model_score": upstream_model_score,
            "short_term_success_score": short_term_success_score,
            "short_term_latency_score": short_term_latency_score,
            "absolute_slow_score": absolute_slow_score,
            "success_rotation_score": success_rotation_score,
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
    async def _candidate_models(
        cls,
        model_id: str,
        route: dict | None = None,
        *,
        is_group: bool | None = None,
        snapshot=None,
    ) -> list[str]:
        snapshot = snapshot or model_catalog.current_snapshot()
        if is_group is None:
            is_group = await _timed_routing_call(
                "model_group_check_ms", _catalog_call(config.Config.is_model_group, model_id, snapshot=snapshot)
            )
        if is_group:
            group_models = await _timed_routing_call(
                "candidate_group_members_ms", _catalog_call(config.Config.get_model_group_models, model_id, snapshot=snapshot)
            )
            candidates = []
            for member_model in group_models:
                has_metadata = await _timed_routing_call(
                    "candidate_metadata_ms", _catalog_call(has_explicit_metadata, member_model, snapshot=snapshot)
                )
                if has_metadata and cls.has_model_route(member_model):
                    candidates.append(member_model)
            return candidates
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
                {
                    "provider": (entry.get("provider") or "").strip(),
                    "accounts": cls._entry_accounts(entry),
                }
                for entry in entries
                if isinstance(entry, dict) and (entry.get("provider") or "").strip()
            ]
        provider = (route.get("provider") or "").strip()
        if not provider:
            return []
        return [{"provider": provider, "accounts": cls._entry_accounts(route)}]

    @staticmethod
    def _entry_accounts(entry: dict) -> list[str]:
        """解析专用线路 entry 允许的账号：兼容老式单数 account/username 和新式 accounts 数组。

        accounts 为空表示该 provider 下所有账号都允许（兼容旧配置）。
        """
        accounts = entry.get("accounts")
        if isinstance(accounts, str):
            accounts = [accounts]
        if not isinstance(accounts, (list, tuple)):
            accounts = []
        names: list[str] = []
        for name in accounts:
            name = (str(name) or "").strip()
            if name and name not in names:
                names.append(name)
        single = (entry.get("account") or entry.get("username") or "").strip()
        if single and single not in names:
            names.append(single)
        return names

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
    async def _route_supports_operation(cls, model_route: dict, routed_model: str, operation: str | None, snapshot=None) -> bool:
        spec = cls._operation_spec(operation)
        if not spec:
            return True
        extra = model_route.get("extra_config") if isinstance(model_route.get("extra_config"), dict) else {}
        modalities = extra.get("output_modalities") or extra.get("modalities")
        if isinstance(modalities, list) and modalities and spec["modality"] not in modalities:
            return False
        metadata, is_default_only = await _catalog_call(
            get_model_metadata, routed_model, snapshot=snapshot or model_catalog.current_snapshot()
        )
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
            "provider_disabled": "provider 已禁用（仅跳过发送消息）",
            "provider_pool_missing": "provider 未注册或账号池不存在",
            "provider_method_missing": "provider 未实现媒体生成方法",
            "system_model_unsupported": "provider 不支持该模型",
            "entry_account_mismatch": "专用线路账号不匹配",
            "excluded_account": "账号已在重试中排除",
            "account_disabled": "账号已禁用（仅跳过发送消息）",
            "account_frozen": "账号被持久冻结",
            "account_cooldown": "账号处于冷却期",
            "account_model_cooldown": "账号的当前模型处于冷却期",
            "channel_disabled": "渠道已禁用",
            "provider_not_initialized": "账号尚未完成初始化",
            "provider_quota_cooldown": "上游配额处于冷却期",
            "provider_daily_quota_exhausted": "上游每日配额耗尽",
            "provider_quota_exhausted": "上游配额耗尽",
            "provider_message_quota_exceeded": "消息级上游配额不足",
            "concurrent_limit": "账号并发已满",
            "model_frozen": "模型达到 TPM 冻结",
            "account_model_frozen": "账号的当前模型被冻结",
            "redis_uncertain": "Redis 预占结果不确定",
            "reservation_denied": "账号预占失败",
            "selection_returned_none": "选择策略未返回候选",
        }
        items = [(key, count) for key, count in reasons.items() if count > 0]
        if not items:
            return ""
        items.sort(key=lambda item: item[1], reverse=True)
        return "；".join(f"{labels.get(key, key)} x{count}" for key, count in items[:limit])

    @classmethod
    def _media_unavailable_detail(cls, model_id: str, operation: str | None, reasons: dict[str, int], prefix: str | None = None) -> str:
        if not operation or operation == "chat":
            base = prefix or f"模型 '{model_id}' 所有账号不可用"
            reason_text = cls._format_skip_reasons(reasons)
            return f"{base}：{reason_text}" if reason_text else base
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
                matched_model_routes = [r for r in cls.get_model_routes(model_id) if r.get("provider") == provider]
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
        request_protocol: str | None = None,
        account_whitelist: set[str] | None = None,
        is_test: bool = False,
        snapshot=None,
    ) -> tuple[list[dict], list[str], dict[str, int]]:
        """收集所有可用候选（provider, account）。

        Args:
            restrict_to_entries: 限制只收集这些 provider/account 的候选（用于专用线路和模型组+专用线路交互）
            account_whitelist: 账号白名单（测试专用），非空时只收集这些账号的候选。
            is_test: 测试模式，为真时跳过渠道 enabled / 账号 disabled / 冻结 / 冷却 / RPM / TPM 状态过滤，
                     使冷却中 / 禁用的账号也能被选中做测试。
        """
        now = time.time()
        route_type = "route" if route else "smart"
        candidates = []
        tpm_limited_models = []
        skip_reasons: dict[str, int] = defaultdict(int)

        # 专用线路 provider/account 集合（用于过滤）。账号集合为空表示该 provider 下所有账号可用。
        route_provider_set = None
        route_account_map: dict[str, set[str]] = {}
        if restrict_to_entries:
            route_provider_set = set()
            for entry in restrict_to_entries:
                provider = (entry.get("provider") or "").strip()
                if not provider:
                    continue
                route_provider_set.add(provider)
                accounts = entry.get("accounts")
                if isinstance(accounts, str):
                    accounts = [accounts]
                if not isinstance(accounts, (list, tuple, set)):
                    accounts = []
                account_set = route_account_map.setdefault(provider, set())
                for account in accounts:
                    account = (str(account) or "").strip()
                    if account:
                        account_set.add(account)
                account = (entry.get("account") or entry.get("username") or "").strip()
                if account:
                    account_set.add(account)

        for routed_model in candidate_models:
            # 扫各渠道 Channel.models 现找（内存，零查库）；替代旧全局 _model_routes 索引。
            model_candidates = list(cls.iter_model_candidates(routed_model))
            if not model_candidates:
                skip_reasons["no_model_route"] += 1
                continue
            if not await _timed_routing_call(
                "candidate_tpm_check_ms", cls._model_tpm_available(routed_model)
            ):
                tpm_limited_models.append(routed_model)
                skip_reasons["model_tpm_limited"] += 1
                continue

            for provider_name, pool, model_route in model_candidates:
                if not await _timed_routing_call(
                    "candidate_operation_check_ms",
                    cls._route_supports_operation(model_route, routed_model, operation, snapshot=snapshot),
                ):
                    skip_reasons["operation_mismatch"] += 1
                    continue
                upstream_model_id = model_route.get("upstream_model_id") or routed_model

                # 专用线路过滤：只取线路内的 provider
                if route_provider_set and provider_name not in route_provider_set:
                    skip_reasons["entry_provider_missing"] += 1
                    continue
                # 专用线路账号白名单：accounts 非空表示只允许这些账号；为空表示整 provider 全量账号（兼容旧配置）
                route_allowed_accounts = route_account_map.get(provider_name) if route_provider_set is not None else None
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
                # pool 已由 iter_model_candidates 给出
                # 渠道启用开关软跳过：禁用渠道不参与发送消息，但账号仍可被测试/拉模型列表。
                channel = getattr(pool, "channel", None)
                if not is_test and channel is not None and not channel.enabled:
                    skip_reasons["provider_disabled"] += 1
                    continue

                # 协议候选按渠道取一次，池内账号复用（媒体操作不走对话协议行）。
                operation_kind = {
                    "image_generation": "image",
                    "video_generation": "video",
                    "tts_generation": "speech",
                }.get(operation or "", "chat")
                channel_protocol_candidates = None
                if operation_kind == "chat" and channel is not None:
                    channel_protocol_candidates = channel.get_chat_protocol_candidates(routed_model, request_protocol)
                if not channel_protocol_candidates:
                    channel_protocol_candidates = [None]

                for account_client in pool.clients:
                    if not cls._provider_supports_operation(account_client.provider, provider_name, operation):
                        skip_reasons["provider_method_missing"] += 1
                        continue
                    supports_system_model = getattr(account_client.provider, "supports_system_model", None)
                    if supports_system_model and not supports_system_model(routed_model):
                        skip_reasons["system_model_unsupported"] += 1
                        continue
                    # 专用线路账号过滤：accounts 白名单非空时只允许指定账号，空集合表示全量（兼容旧配置）
                    if route_allowed_accounts is not None and account_client.username not in route_allowed_accounts:
                        skip_reasons["entry_account_missing"] += 1
                        continue
                    # 测试账号白名单：非空时只允许指定账号（测试专用）
                    if account_whitelist and account_client.username not in account_whitelist:
                        skip_reasons["account_whitelist_missing"] += 1
                        continue
                    if (provider_name, account_client.username) in exclude_accounts:
                        skip_reasons["excluded_account"] += 1
                        continue
                    # 选择阶段只看内存布尔：禁用 + 冻结 + 冷却。rpm/tpm 改"触线即冻结"——
                    # 计数在请求收尾写 Redis 并判触线，越线则给账号打 cooldown，冻结即被此处过滤。
                    # 选账号阶段不再逐账号读 rpm/tpm 计数（零 Redis 查询）；并发在 reserve 阶段原子占用。
                    # is_test 时全部跳过：冷却中 / 禁用账号也能被测试选中。
                    if not is_test:
                        if account_client.disabled:
                            skip_reasons["account_disabled"] += 1
                            continue
                        if account_client.is_frozen:
                            skip_reasons["account_frozen"] += 1
                            continue
                        if now < account_client._cooldown_until:
                            skip_reasons["account_cooldown"] += 1
                            continue
                        # 模型级冷却（内存镜像）：该账号该模型是否在冷却
                        if cls._is_account_model_cooling(provider_name, account_client.username, routed_model, now):
                            skip_reasons["account_model_cooldown"] += 1
                            continue

                    for endpoint_config in channel_protocol_candidates:
                        endpoint_protocol = None
                        if isinstance(endpoint_config, dict):
                            endpoint_protocol = endpoint_config.get("protocol")
                        endpoint_protocol = endpoint_protocol or getattr(account_client.provider, "protocol", None) or getattr(account_client.provider, "channel_protocol", None) or "openai"
                        route_info = {
                            "provider": provider_name,
                            "account": account_client.username,
                            "requested_model": model_id,
                            "routed_model": routed_model,
                            "public_model_id": routed_model,
                            "upstream_model_id": upstream_model_id,
                            "route_type": route_type,
                            "operation": operation or "chat",
                            "catalog_generation": (snapshot or model_catalog.current_snapshot()).generation,
                            "protocol": str(endpoint_protocol).lower(),
                            "same_protocol": bool(request_protocol and str(endpoint_protocol).lower() == str(request_protocol).lower()),
                            "score": 1.0,
                        }
                        if isinstance(endpoint_config, dict):
                            route_info["endpoint_config"] = endpoint_config
                            route_info["endpoint_config_id"] = endpoint_config.get("id")
                            route_info["endpoint_path"] = endpoint_config.get("path")
                            if endpoint_config.get("client_preset"):
                                route_info["client_preset"] = endpoint_config.get("client_preset")
                        if route:
                            route_info["route_id"] = route.get("id")
                        if model_route.get("client_preset"):
                            route_info["client_preset"] = model_route.get("client_preset")
                        candidates.append({
                            "provider_name": provider_name,
                            "account_client": account_client,
                            "routed_model": routed_model,
                            "upstream_model_id": upstream_model_id,
                            "route_info": route_info,
                        })
        return candidates, tpm_limited_models, dict(skip_reasons)

    @staticmethod
    def _prefer_same_protocol_candidates(candidates: list[dict], request_protocol: str | None) -> list[dict]:
        if not request_protocol:
            return candidates
        same = [c for c in candidates if (c.get("route_info") or {}).get("same_protocol")]
        return same or candidates

    @classmethod
    def _prefer_same_upstream_model_candidates(cls, candidates: list[dict], strategy: str | None = None) -> list[dict]:
        """全策略同上游模型亲和。
        非评分策略（sequential/random_*）不读 score，命中亲和时收缩候选集提升 prompt cache 命中率；
        intelligent/fast_intelligent 已通过 reuse_score 软升权表达同模型优先，不能硬收缩，否则连续成功让权无处切换。"""
        if strategy in {"intelligent", "fast_intelligent"}:
            return candidates
        if not candidates:
            return candidates
        now = time.time()
        best_ts = 0.0
        preferred: list[dict] = []
        for c in candidates:
            upstream_model_id = c.get("upstream_model_id") or (c.get("route_info") or {}).get("upstream_model_id")
            rec = cls._upstream_model_affinity.get(upstream_model_id)
            if not rec:
                continue
            last_ts = float(rec.get("last_success_ts") or 0)
            if now - last_ts >= cls.UPSTREAM_MODEL_AFFINITY_TTL:
                continue
            account_client = c.get("account_client")
            account_key = cls._account_key(c.get("provider_name"), getattr(account_client, "username", None))
            if rec.get("account_key") != account_key:
                continue
            if last_ts > best_ts:
                best_ts = last_ts
                preferred = [c]
            elif last_ts == best_ts:
                preferred.append(c)
        return preferred or candidates

    # ── 6 种选择策略（每种一个独立方法）──────────────────────

    @classmethod
    async def _select_sequential(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """顺序：先避让上一轮命中的渠道（相邻两轮尽量交叉），再按优先级从小到大、同优先级按权重从大到小取第一个。"""
        if not candidates:
            return None
        candidates = cls._avoid_last_provider(candidates)
        sorted_candidates = sorted(
            candidates,
            key=lambda c: (c["account_client"].priority, -c["account_client"].weight)
        )
        return sorted_candidates[0]

    @classmethod
    async def _select_channel_random(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """渠道随机：先避让上一轮命中的渠道，再随机一个渠道（provider），取该渠道第一个候选。"""
        if not candidates:
            return None
        candidates = cls._avoid_last_provider(candidates)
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
        """模型随机：先随机一个模型，在该模型内走渠道随机（渠道交叉由 _select_channel_random 负责，避免双重过滤）。"""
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
        """全部随机：先避让上一轮命中的渠道，再随机选一个。"""
        if not candidates:
            return None
        candidates = cls._avoid_last_provider(candidates)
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
    def _billing_preference(cls, provider_name: str, messages: list[dict] | None, model_id: str = "", estimated_tokens: int | None = None) -> float:
        """计费偏好系数：仅“按次（request）计费”渠道需要按请求大小调偏好。

        request 计费账号：请求越大越划算 → 偏好随 token 上升而上升（0.8 → 2.0）。
        token 计费账号（绝大多数、默认）：请求大小不改变计费性价比 → 中性 1.0，
        直接短路，不触碰 tiktoken 估算（选路热路径 O(N) 候选 × 多轮重试会放大成本）。

        estimated_tokens：调用方在请求级已算好的 prompt token（复用，避免每候选每轮重算）；
        未传时才按需惰性估算，且仅在 request 计费分支才会真正计算。
        """
        pool = cls._provider_pools.get(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        billing_mode = getattr(channel, "billing_mode", cls._provider_billing_mode.get(provider_name, "token"))
        # token 计费（默认）不依赖请求大小，直接中性，跳过 token 估算。
        if billing_mode == "token":
            return 1.0
        if not messages:
            return 1.0
        tokens = estimated_tokens if estimated_tokens is not None else cls._estimate_prompt_tokens(messages, model_id)
        # 2000 token 为交叉点；ratio 钳制在 [0, 3]
        ratio = max(0.0, min(3.0, tokens / 2000.0))
        return 0.8 + 0.4 * ratio              # 0.8 → 2.0（request 计费）

    @classmethod
    def _prompt_tokens_once(cls, candidates: list[dict], messages: list[dict] | None) -> int:
        """整轮选路只估算一次 prompt token（评分用的计费偏好惰性复用）。

        缓存在候选集共享的 route_info 之外——挂到本次 _select_* 调用的局部；
        因评分只在首轮跑（见 _scored 缓存），实际每请求只计算一次。tokenizer 规则用首个候选
        的 routed_model（billing 偏好只需量级，规则差异可忽略）。"""
        if not messages:
            return 0
        model_id = candidates[0].get("routed_model", "") if candidates else ""
        return cls._estimate_prompt_tokens(messages, model_id)

    @classmethod
    async def _select_intelligent(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """智能选择：多维度评分（速度 25% + 错误率 25% + 余额 15% + 优先级 25% + 权重 15%）× 长期可靠性。

        评分只对“尚未评分”的候选执行一次并缓存到候选 dict；reserve 失败后 remaining 剔除该账号、
        再次进入本方法时，其余候选直接复用缓存分数（不重跑 Redis 可靠性查询 / token 估算），
        彻底消除“异常重试导致每轮 O(N) 重评分”的 O(N²) 开销。加权随机挑选仍逐轮在当前有效集上进行。"""
        if not candidates:
            return None
        unscored = [c for c in candidates if not c.get("_scored")]
        if unscored:
            reliability = await cls._candidate_reliability(unscored)
            ttft_min = cls._candidate_ttft_min(candidates)
            est_tokens = cls._prompt_tokens_once(unscored, messages)
            for c in unscored:
                rel = reliability.get((c["provider_name"], c["account_client"].username), 1.0)
                score_info = cls._intelligent_score(c["provider_name"], c["account_client"], c["routed_model"], session_id, rel, ttft_min, c.get("upstream_model_id"), c.get("volume_factor", 0.0))
                billing_factor = cls._billing_preference(c["provider_name"], messages, c["routed_model"], estimated_tokens=est_tokens)
                c["route_info"]["score"] = score_info.get("score", 0) * billing_factor
                c["_scored"] = True
        # 评分全 0（全部冻结 / 熔断冷却 / 余额不足）时不再做"恢复性探测"：选路无时间成本，
        # LRU 探测没有意义，反而会反复重试已知在报错的渠道。直接返回 None，交由组回退 / 429。
        valid = [c for c in candidates if c["route_info"]["score"] > 0]
        if not valid:
            return None
        return cls._provider_first_weighted_pick(valid)

    @classmethod
    async def _select_fast_intelligent(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """智能快速选择：速度 × 可靠性 乘性主导（最快 + 低失败率），无速度数据给中位分。

        与 _select_intelligent 相同的“评分一次 + 缓存复用”策略：见其 docstring。"""
        if not candidates:
            return None
        unscored = [c for c in candidates if not c.get("_scored")]
        if unscored:
            reliability = await cls._candidate_reliability(unscored)
            ttft_min = cls._candidate_ttft_min(candidates)
            est_tokens = cls._prompt_tokens_once(unscored, messages)
            for c in unscored:
                rel = reliability.get((c["provider_name"], c["account_client"].username), 1.0)
                score_info = cls._fast_intelligent_score(c["provider_name"], c["account_client"], c["routed_model"], session_id, rel, ttft_min, c.get("upstream_model_id"), c.get("volume_factor", 0.0))
                billing_factor = cls._billing_preference(c["provider_name"], messages, c["routed_model"], estimated_tokens=est_tokens)
                c["route_info"]["score"] = score_info.get("score", 0) * billing_factor
                c["_scored"] = True
        # 评分全 0（全部冻结 / 熔断冷却 / 余额不足）时不再做"恢复性探测"：选路无时间成本，
        # LRU 探测没有意义，反而会反复重试已知在报错的渠道。直接返回 None，交由组回退 / 429。
        valid = [c for c in candidates if c["route_info"]["score"] > 0]
        if not valid:
            return None
        # 间歇性探索：小概率忽略速度权重，在池内所有健康渠道间均匀随机撒一次流量，
        # 防止流量锁死在 top1/top2 两个渠道上、其余已进池渠道永远拿不到机会更新自己的健康度数据。
        # （无 ttft 数据的渠道本就给中位 0.5 分、不会被饿死；这里只解决"进了池但权重太小抽不中"。）
        if random.random() < cls.FAST_EXPLORATION_RATE:
            # explore 轮不避让，保持池内均匀随机撒流量
            return cls._provider_first_weighted_pick(valid, explore=True)
        # 正常轮：避开上一轮命中的渠道，打破连续命中同一渠道的粘性。
        # _avoid_last_provider 在仅剩单渠道时回退原候选（filtered or candidates），不会饿死。
        avoided = cls._avoid_last_provider(valid)
        return cls._provider_first_weighted_pick(avoided)

    # 分数被短路为 0 的原因标记（评分函数返回 dict 里的布尔键 → 诊断标签 key）。
    # 用于路由预演：让"账号进了候选、但分数为 0 不会被选中"的原因可见。
    _SCORE_ZERO_FLAGS = ("frozen", "consecutive_cooldown", "balance_low")
    _SCORE_ZERO_LABELS = {
        "frozen": "账号被冻结（持久冻结 / 余额低于阈值）",
        "consecutive_cooldown": "连续失败熔断冷却中",
        "balance_low": "余额低于阈值",
    }

    # 候选被淘汰原因（_collect_candidates 的 skip_reasons key）→ 中文标签。
    _SKIP_REASON_LABELS = {
        "no_model_route": "该模型未在任何渠道注册路由",
        "model_tpm_limited": "模型级 TPM 已触顶",
        "operation_mismatch": "渠道不支持该操作 / 模态",
        "group_provider_filtered": "被模型组渠道白/黑名单过滤",
        "api_key_provider_filtered": "被 API Key 渠道白/黑名单过滤",
        "provider_quota_limited": "上游渠道配额受限",
        "provider_disabled": "渠道已禁用",
        "provider_method_missing": "渠道不支持该操作方法",
        "system_model_unsupported": "渠道不支持该系统模型",
        "excluded_account": "账号本轮已被排除",
        "account_disabled": "账号已禁用",
        "account_frozen": "账号被持久冻结",
        "account_cooldown": "账号处于冷却期",
        "account_model_cooldown": "账号的当前模型处于冷却期",
        # 专用线路 / 测试专用维度（预演不绑线路/白名单，通常不出现，保留兜底）
        "entry_provider_missing": "不在专用线路的渠道范围内",
        "entry_account_missing": "不在专用线路的账号范围内",
        "account_whitelist_missing": "不在账号白名单内",
    }

    @classmethod
    def _skip_reason_label(cls, reason: str) -> str:
        return cls._SKIP_REASON_LABELS.get(reason, reason)

    @classmethod
    async def preview_routing(
        cls,
        model_id: str,
        strategy: str,
        *,
        snapshot=None,
    ) -> dict:
        """只读「路由预演」：跑真实的候选收集 + 评分，但**不 reserve**（零副作用）。

        给定一个模型（真实模型或模型组），跨所有注册该模型的渠道展开
        ``(provider, account, routed_model)`` 候选，按所选策略排名，返回：
        - 候选排名 + 完整评分分项（intelligent/fast_intelligent）
        - priority→weight 排序依据（sequential）
        - 随机策略只列候选、不排名
        - 被淘汰候选的原因汇总（skip_reasons）

        预演口径：不绑定具体 API Key → ``volume_factor=0``、无 key 白/黑名单、
        无 session 亲和。这些差异在返回的 ``preview_context`` 里注明。
        """
        snapshot = snapshot or model_catalog.current_snapshot()
        strategy = strategy if strategy in config.SELECTION_STRATEGIES else config.DEFAULT_SELECTION_STRATEGY

        is_group = await _catalog_call(config.Config.is_model_group, model_id, snapshot=snapshot)
        if is_group:
            member_models = await _catalog_call(config.Config.get_model_group_models, model_id, snapshot=snapshot)
            group_whitelist, group_blacklist = await config.Config.get_model_group_provider_filter(model_id, snapshot=snapshot)
        else:
            member_models = [model_id]
            group_whitelist, group_blacklist = set(), set()

        candidate_models = await _catalog_method_call(
            cls._candidate_models, model_id, None, is_group=is_group, snapshot=snapshot
        )

        candidates, tpm_limited_models, skip_reasons = await cls._collect_candidates(
            model_id,
            candidate_models,
            exclude_accounts=[],
            messages=None,
            operation="chat",
            group_whitelist=group_whitelist,
            group_blacklist=group_blacklist,
            key_whitelist=set(),
            key_blacklist=set(),
            route=None,
            request_protocol=None,
            is_test=False,
            snapshot=snapshot,
        )
        # tpm_limited_models 的计数已由 _collect_candidates 记入 skip_reasons["model_tpm_limited"]，
        # 此处无需再叠加。

        ranked = strategy in {"intelligent", "fast_intelligent", "sequential"}
        preview_context = {
            "api_key_bound": False,
            "volume_factor": 0,
            "session": None,
        }

        result_candidates: list[dict] = []
        if strategy in {"intelligent", "fast_intelligent"}:
            score_fn = cls._intelligent_score if strategy == "intelligent" else cls._fast_intelligent_score
            reliability = await cls._candidate_reliability(candidates)
            ttft_min = cls._candidate_ttft_min(candidates)
            scored: list[dict] = []
            for c in candidates:
                account_client = c["account_client"]
                rel = reliability.get((c["provider_name"], account_client.username), 1.0)
                score_info = score_fn(
                    c["provider_name"], account_client, c["routed_model"],
                    None, rel, ttft_min, c.get("upstream_model_id"), 0.0,
                )
                # 计费偏好：messages=None → token 计费中性 1.0（见 _billing_preference）
                billing_factor = cls._billing_preference(c["provider_name"], None, c["routed_model"])
                final_score = score_info.get("score", 0) * billing_factor
                zeroed_by = next((f for f in cls._SCORE_ZERO_FLAGS if score_info.get(f)), None)
                breakdown = {k: v for k, v in score_info.items() if k not in ("score", "frozen")}
                scored.append({
                    "candidate": c,
                    "score": final_score,
                    "breakdown": breakdown,
                    "zeroed_by": zeroed_by,
                    "billing_factor": billing_factor,
                })
            scored.sort(key=lambda s: s["score"], reverse=True)
            for rank, s in enumerate(scored, start=1):
                c = s["candidate"]
                ri = c["route_info"]
                result_candidates.append({
                    "rank": rank,
                    "provider": c["provider_name"],
                    "account": c["account_client"].username,
                    "routed_model": c["routed_model"],
                    "upstream_model_id": c.get("upstream_model_id"),
                    "protocol": ri.get("protocol"),
                    "score": round(s["score"], 6),
                    "score_breakdown": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in s["breakdown"].items()},
                    "billing_factor": round(s["billing_factor"], 4),
                    "zeroed_by": s["zeroed_by"],
                    "zeroed_by_label": cls._SCORE_ZERO_LABELS.get(s["zeroed_by"]) if s["zeroed_by"] else None,
                })
        elif strategy == "sequential":
            ordered = sorted(candidates, key=lambda c: (c["account_client"].priority, -c["account_client"].weight))
            for rank, c in enumerate(ordered, start=1):
                ac = c["account_client"]
                ri = c["route_info"]
                result_candidates.append({
                    "rank": rank,
                    "provider": c["provider_name"],
                    "account": ac.username,
                    "routed_model": c["routed_model"],
                    "upstream_model_id": c.get("upstream_model_id"),
                    "protocol": ri.get("protocol"),
                    "priority": ac.priority,
                    "weight": ac.weight,
                })
        else:
            # 随机策略：不排名，仅列出命中的候选。
            for c in candidates:
                ac = c["account_client"]
                ri = c["route_info"]
                result_candidates.append({
                    "provider": c["provider_name"],
                    "account": ac.username,
                    "routed_model": c["routed_model"],
                    "upstream_model_id": c.get("upstream_model_id"),
                    "protocol": ri.get("protocol"),
                    "priority": ac.priority,
                    "weight": ac.weight,
                })

        skipped = [
            {"reason": reason, "label": cls._skip_reason_label(reason), "count": count}
            for reason, count in sorted(skip_reasons.items(), key=lambda kv: kv[1], reverse=True)
            if count > 0
        ]

        return {
            "ok": True,
            "model": model_id,
            "is_group": bool(is_group),
            "member_models": member_models,
            "strategy": strategy,
            "ranked": ranked,
            "preview_context": preview_context,
            "candidates": result_candidates,
            "skipped": skipped,
        }

    @classmethod
    async def _try_reserve(cls, candidate: dict, messages: list[dict] | None, *, is_test: bool = False):
        """尝试占位，返回 ``(成功元组, LimitDecision)``。"""
        account_client = candidate["account_client"]
        account_client._is_test = is_test
        reserve_started = _routing_stage_started()
        try:
            reserve_with_decision = getattr(account_client, "reserve_with_decision", None)
            if reserve_with_decision is not None:
                result = await reserve_with_decision(candidate["routed_model"], messages)
            else:
                from limits.rules import LimitDecision, LimitLease, LimitReservation, LimitSubject
                allowed = await account_client.reserve(candidate["routed_model"], messages)
                compatibility_lease = LimitLease(LimitSubject(model=candidate["routed_model"]), "compat") if allowed else None
                result = LimitReservation(compatibility_lease, LimitDecision(bool(allowed), "" if allowed else "reservation_denied"))
            if result.allowed:
                now = time.time()
                provider_name = candidate["provider_name"]
                account_client.last_route_info = candidate["route_info"]
                account_client._recent_picks.append(now)
                cls._provider_recent_picks.setdefault(provider_name, []).append(now)
                cls._provider_pick_history.append((now, provider_name))
                cls._clean_provider_pick_history(now)
                return (account_client.provider, provider_name, account_client), result.decision
            # 预占拒绝不再逐条打日志：拒绝原因已在 [模型组不可用] 汇总行按 reason 计数聚合，
            # 逐候选细节会刷屏且对排查无增益。需要时看汇总行的 reason 分布即可。
            return None, result.decision
        finally:
            _record_routing_stage("account_reserve_ms", reserve_started)
            account_client._is_test = False

    @classmethod
    async def _select_and_reserve_candidates(
        cls,
        candidates: list[dict],
        select_fn,
        messages: list[dict] | None,
        session_id: str | None,
        reasons: dict[str, int],
        *,
        is_test: bool = False,
    ):
        remaining = list(candidates)
        # 正常情况下每次 reserve 拒绝都会缩减 remaining；显式上限用于防御自定义策略
        # 返回集合外候选或未来改动漏删，避免高并发下形成无界 while/Redis 热循环。
        max_selection_attempts = len(remaining)
        selection_attempts = 0
        # 请求级选择时限：到点即停，避免单个 attempt 在 reserve 循环里久等拖垮整体 deadline。
        # 测试模式不设时限（用例常构造大量候选、又要确定性遍历完）。
        deadline = None if is_test else time.monotonic() + cls.SELECTION_DEADLINE_MS / 1000.0
        reserve_failures = 0
        while remaining and selection_attempts < max_selection_attempts:
            if deadline is not None and time.monotonic() >= deadline:
                reasons["selection_deadline"] = reasons.get("selection_deadline", 0) + len(remaining)
                logger.warning(
                    "[路由选择超时] attempts={} remaining={} elapsed_ms>={} reasons={}",
                    selection_attempts, len(remaining), cls.SELECTION_DEADLINE_MS, dict(reasons),
                )
                return None
            selection_attempts += 1
            select_started = _routing_stage_started()
            selected = await select_fn(remaining, messages, session_id)
            _record_routing_stage("strategy_select_ms", select_started)
            if not selected:
                # 测试模式：只验证账号/模型连通性，不看评分门槛。策略因冻结/冷却/
                # 余额不足把候选全打 0 分而返回 None 时，直接取当前有效集第一个强制预占，
                # 让测试真的把请求打到目标账号（is_test 已保证不写健康度/冷却）。
                if is_test:
                    selected = remaining[0]
                else:
                    reasons["selection_returned_none"] = reasons.get("selection_returned_none", 0) + 1
                    return None
            reserved, decision = await cls._try_reserve(selected, messages, is_test=is_test)
            if reserved:
                return reserved
            reason = decision.reason or "reservation_denied"
            reasons[reason] = reasons.get(reason, 0) + 1
            # reserve 失败后、下一次 select 前轻量退避，削减高并发下对 Redis 的热循环压力。
            # 指数增长带上限；测试模式跳过以免拖慢用例。
            if not is_test:
                backoff_ms = min(
                    cls.SELECTION_BACKOFF_BASE_MS * (2 ** reserve_failures),
                    cls.SELECTION_BACKOFF_CAP_MS,
                )
                reserve_failures += 1
                await asyncio.sleep(backoff_ms / 1000.0)
            provider_name = selected.get("provider_name")
            username = getattr(selected.get("account_client"), "username", None)
            routed_model = selected.get("routed_model")
            if reason in {"account_model_cooldown", "account_model_frozen"}:
                remaining = [
                    c for c in remaining
                    if not (
                        c.get("provider_name") == provider_name
                        and getattr(c.get("account_client"), "username", None) == username
                        and c.get("routed_model") == routed_model
                    )
                ]
            else:
                remaining = [
                    c for c in remaining
                    if not (
                        c.get("provider_name") == provider_name
                        and getattr(c.get("account_client"), "username", None) == username
                    )
                ]
        if remaining:
            reasons["selection_exhausted"] = reasons.get("selection_exhausted", 0) + len(remaining)
            logger.warning(
                "[路由选择耗尽] attempts={} remaining={} reasons={}",
                selection_attempts, len(remaining), dict(reasons),
            )
        return None

    @classmethod
    async def _prepare_and_reserve(
        cls,
        candidates: list[dict],
        *,
        select_fn,
        request_protocol: str | None,
        strategy: str | None,
        volume_factor: float,
        messages: list[dict] | None,
        session_id: str | None,
        reasons: dict[str, int],
        candidate_started,
        is_test: bool = False,
    ):
        """候选公共尾部：协议偏好 → 上游模型偏好 → 打 volume_factor → 记阶段 → 选择预占。

        原 _get_available_client_with_provider 的 4 个分支（专用线路/model_random/
        模型组/普通模型）尾部逻辑完全一致，此处收敛成一处，杜绝复制粘贴漂移。
        命中返回成功元组，否则返回 None（各分支据此决定继续或抛无可用）。
        """
        if not candidates:
            return None
        candidates = cls._prefer_same_protocol_candidates(candidates, request_protocol)
        candidates = cls._prefer_same_upstream_model_candidates(candidates, strategy)
        for c in candidates:
            c["volume_factor"] = volume_factor
        _record_routing_stage_once("candidate_collect_ms", candidate_started)
        return await cls._select_and_reserve_candidates(
            candidates, select_fn, messages, session_id, reasons, is_test=is_test
        )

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
        request_protocol: str | None = None,
        provider_whitelist: set[str] | None = None,
        provider_blacklist: set[str] | None = None,
        account_whitelist: set[str] | None = None,
        is_test: bool = False,
        snapshot=None,
    ) -> tuple[BaseProvider, str, AccountClient]:
        """获取模型的可用客户端及提供商名称。

        渠道白/黑名单由调用方显式传入（``provider_whitelist`` / ``provider_blacklist``），
        选账号层不再从 api_key 内部推导。``account_whitelist`` / ``is_test`` 为测试专用。
        """
        snapshot = snapshot or model_catalog.current_snapshot()
        exclude_accounts = exclude_accounts or []
        provider_whitelist = provider_whitelist or set()
        provider_blacklist = provider_blacklist or set()
        candidate_started = _routing_stage_started()
        is_group = await _timed_routing_call(
            "model_group_check_ms", _catalog_call(config.Config.is_model_group, model_id, snapshot=snapshot)
        )

        # 1. 选择策略已收敛到 API Key（不再挂在组/专线上）。
        strategy = await _timed_routing_call(
            "strategy_config_ms", config.Config.get_api_key_strategy(api_key)
        )

        # 2. 解析候选模型
        candidate_models = await _catalog_method_call(
            cls._candidate_models, model_id, route, is_group=is_group, snapshot=snapshot
        )
        if not candidate_models:
            raise HTTPException(status_code=400, detail=f"模型 `{model_id}` 不存在或模型组为空")

        # 3. 白名单/黑名单
        group_whitelist, group_blacklist = (set(), set())
        if is_group:
            group_whitelist, group_blacklist = await _timed_routing_call(
                "provider_filter_ms", _catalog_call(config.Config.get_model_group_provider_filter, model_id, snapshot=snapshot)
            )
        # 渠道白/黑名单由调用方显式传入（无内部回退推导）。
        key_whitelist, key_blacklist = provider_whitelist, provider_blacklist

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
        # 仅智能策略读取当前 API Key 的 RPM 用量；其他策略不增加 Redis 查询。
        volume_factor = await _timed_routing_call(
            "candidate_volume_factor_ms", cls._api_key_volume_factor(api_key)
        ) if strategy in {"intelligent", "fast_intelligent"} else 0.0

        # 4. 根据模型类型收集候选并选择
        route_entries = cls._route_entries(route)

        if route:
            # ── 专用线路 ──
            merged_reasons: dict[str, int] = defaultdict(int)
            tpm_limited_all = []
            for entry in route_entries:
                candidates, tpm_limited, reasons = await _timed_routing_call(
                    "candidate_scan_ms",
                    cls._collect_candidates(
                        model_id, candidate_models, exclude_accounts, messages, operation,
                        group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                        route=route, restrict_to_entries=[entry], request_protocol=request_protocol,
                        account_whitelist=account_whitelist, is_test=is_test, snapshot=snapshot,
                    ),
                )
                for k, v in reasons.items():
                    merged_reasons[k] += v
                tpm_limited_all.extend(tpm_limited)
                if not candidates:
                    continue
                reserved = await cls._prepare_and_reserve(
                    candidates, select_fn=select_fn, request_protocol=request_protocol,
                    strategy=strategy, volume_factor=volume_factor, messages=messages,
                    session_id=session_id, reasons=merged_reasons,
                    candidate_started=candidate_started, is_test=is_test,
                )
                if reserved:
                    return reserved
            def _entry_label(e: dict) -> str:
                accounts = e.get("accounts") or []
                if isinstance(accounts, str):
                    accounts = [accounts]
                accounts = [a for a in (accounts or []) if str(a).strip()]
                acct = ",".join(accounts) if accounts else "*"
                return f"{e.get('provider')}/{acct}"
            entries_desc = ", ".join(_entry_label(e) for e in route_entries) or "*"
            prefix = f"模型 '{model_id}' 专用线路不可用: {entries_desc}"
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons), prefix))

        if is_group and strategy == "model_random":
            # ── 模型随机：先随机模型，再在该模型内走渠道随机 ──
            shuffled_models = list(candidate_models)
            random.shuffle(shuffled_models)
            merged_reasons: dict[str, int] = defaultdict(int)
            for member_model in shuffled_models:
                candidates, _, reasons = await _timed_routing_call(
                    "candidate_scan_ms",
                    cls._collect_candidates(
                        model_id, [member_model], exclude_accounts, messages, operation,
                        group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                        request_protocol=request_protocol,
                        account_whitelist=account_whitelist, is_test=is_test, snapshot=snapshot,
                    ),
                )
                for k, v in reasons.items():
                    merged_reasons[k] += v
                if not candidates:
                    continue
                reserved = await cls._prepare_and_reserve(
                    candidates, select_fn=cls._select_channel_random, request_protocol=request_protocol,
                    strategy=strategy, volume_factor=volume_factor, messages=messages,
                    session_id=session_id, reasons=merged_reasons,
                    candidate_started=candidate_started, is_test=is_test,
                )
                if reserved:
                    return reserved
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons)))

        if is_group:
            # ── 模型组（其他策略）──
            all_candidates = []
            tpm_limited_all = []
            merged_reasons: dict[str, int] = defaultdict(int)
            for member_model in candidate_models:
                candidates, tpm_limited, reasons = await _timed_routing_call(
                    "candidate_scan_ms",
                    cls._collect_candidates(
                        model_id, [member_model], exclude_accounts, messages, operation,
                        group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                        request_protocol=request_protocol,
                        account_whitelist=account_whitelist, is_test=is_test, snapshot=snapshot,
                    ),
                )
                all_candidates.extend(candidates)
                tpm_limited_all.extend(tpm_limited)
                for k, v in reasons.items():
                    merged_reasons[k] += v

            if not all_candidates:
                if tpm_limited_all and len(tpm_limited_all) == len(candidate_models):
                    raise NoAvailableAccountError(status_code=429, detail=f"模型 '{model_id}' 达到 TPM 限制")
                raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons)))

            reserved = await cls._prepare_and_reserve(
                all_candidates, select_fn=select_fn, request_protocol=request_protocol,
                strategy=strategy, volume_factor=volume_factor, messages=messages,
                session_id=session_id, reasons=merged_reasons,
                candidate_started=candidate_started, is_test=is_test,
            )
            if reserved:
                return reserved
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, dict(merged_reasons)))

        # ── 普通模型 ──
        candidates, tpm_limited, reasons = await _timed_routing_call(
            "candidate_scan_ms",
            cls._collect_candidates(
                model_id, candidate_models, exclude_accounts, messages, operation,
                group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                request_protocol=request_protocol,
                account_whitelist=account_whitelist, is_test=is_test, snapshot=snapshot,
            ),
        )
        if not candidates:
            if tpm_limited and len(tpm_limited) == len(candidate_models):
                raise NoAvailableAccountError(status_code=429, detail=f"模型 '{model_id}' 达到 TPM 限制")
            raise NoAvailableAccountError(status_code=429, detail=cls._media_unavailable_detail(model_id, operation, reasons))

        reserved = await cls._prepare_and_reserve(
            candidates, select_fn=select_fn, request_protocol=request_protocol,
            strategy=strategy, volume_factor=volume_factor, messages=messages,
            session_id=session_id, reasons=reasons,
            candidate_started=candidate_started, is_test=is_test,
        )
        if reserved:
            return reserved
        status_code = 503 if reasons.get("redis_uncertain") or reasons.get("provider_not_initialized") else 429
        raise NoAvailableAccountError(
            status_code=status_code,
            detail=cls._media_unavailable_detail(model_id, operation, reasons),
        )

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
        request_protocol: str | None = None,
        provider_whitelist: set[str] | None = None,
        provider_blacklist: set[str] | None = None,
        account_whitelist: set[str] | None = None,
        is_test: bool = False,
        snapshot=None,
    ) -> tuple[BaseProvider, str, AccountClient]:
        """获取模型客户端并保留账号并发占用，调用方需 release。

        渠道白/黑名单由调用方显式传入；``account_whitelist`` / ``is_test`` 为测试专用。
        """
        return await cls._get_available_client_with_provider(
            model_id, exclude_accounts, messages, route, api_key, operation, session_id, request_protocol,
            provider_whitelist=provider_whitelist, provider_blacklist=provider_blacklist,
            account_whitelist=account_whitelist, is_test=is_test, snapshot=snapshot,
        )

    @classmethod
    async def get_model_group_available_members(cls, model_id: str, snapshot=None) -> list[str]:
        snapshot = snapshot or model_catalog.current_snapshot()
        if not await _catalog_call(config.Config.is_model_group, model_id, snapshot=snapshot):
            return []
        group_models = await _catalog_call(config.Config.get_model_group_models, model_id, snapshot=snapshot)
        return [
            m for m in group_models
            if await _catalog_call(has_explicit_metadata, m, snapshot=snapshot) and cls.has_model_route(m)
        ]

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
        """Return current catalog-backed model metadata without DB or lazy cache I/O."""
        snapshot = model_catalog.current_snapshot()
        record = snapshot.metadata.get(model_id) or snapshot.group_metadata.get(model_id)
        if record is not None:
            return {
                **FALLBACK_DEFAULT_MODEL_METADATA,
                **dict(snapshot.default),
                **{key: value for key, value in record.items() if key != "model_id"},
            }
        return cls._models_by_id.get(model_id)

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
