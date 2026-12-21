"""速率限制和账号池管理"""
import asyncio
import contextvars
import hashlib
import inspect
import json
import os
import random
import time
import traceback
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from enum import Enum
from typing import Mapping, Optional

from fastapi import HTTPException
from loguru import logger

import config
import model_catalog
from db import PostgresClient
from channel import Channel, strip_model_owner_prefix
from limit_policy_store import get_effective_provider_policy, get_effective_provider_policy_sync, match_freeze_rules, normalize_freeze_policy, freeze_rule_to_action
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
from model_metadata import apply_model_metadata, get_model_metadata, _mutable
from providers.base import BaseProvider, normalize_upstream_http_error
from providers.custom import CustomProvider
from usage_utils import estimate_request_tokens


def _scheduled_test_interval_seconds(cfg: dict) -> int:
    """把 scheduled_test 频率配置换算成「到下次可执行」的最小间隔秒数。

    - daily：固定按 24h 近似（避免引入本地时钟对齐，循环本身 60s tick 会自然到点）。
    - minutes/hours：value * 单位。最小兜底 60s，防止配置成 0/负数时高频打上游。
    """
    unit = (cfg.get("frequency_unit") or "minutes").strip().lower()
    try:
        value = int(cfg.get("frequency_value") or 0)
    except (TypeError, ValueError):
        value = 0
    if unit == "daily":
        return 24 * 3600
    if unit == "hours":
        seconds = value * 3600
    else:  # minutes / 兜底
        seconds = value * 60
    return max(60, seconds)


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
    "embedding": {"method": "create_embedding", "modality": "embedding"},
    # 网页工具：不是模态，而是「模型能力标记」——modality=None 表示不按 output_modalities
    # 过滤，改由 capability 指定用哪个元数据键筛。
    # web_search：候选只认模型元数据 auto_search=true（没配 = 不是搜索模型，宁不选不兜底）。
    "web_search": {"method": "web_search", "modality": None, "capability": "auto_search"},
    # web_fetch：不看任何模型元数据，只看渠道是否实现 web_fetch（能抓就抓，不挑模型）。
    "web_fetch": {"method": "web_fetch", "modality": None, "capability": None},
}

# 冻结/冷却原因在下游（Redis 冷却记录、内存 cooldown_reason、日志、管理端展示）展示时的最大长度。
# 数据库请求日志仍记录完整错误，这里只截取关键字段，避免整段上游响应体到处透传。
_FREEZE_REASON_MAX_LENGTH = 200

# 永久冻结的兜底原因：永久冻结必须有原因可展示。
# 历史数据里存在「无 TTL 键 + 空 value」的永久冻结（旧版本写入时没带原因），回灌/事件
# 还原时 reason 为空，管理端只能显示成「账号（无原因）（永久）」——既无法归因，也让人
# 以为状态坏了。这里给它一个明确出处，避免任何永久冻结以空原因落地。
LEGACY_PERMANENT_FREEZE_REASON = "历史永久冻结（无原因记录）"

_ROUTING_TIMING: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "routing_timing", default=None
)

# 哨兵：区分「调用方没传 deadline（走默认 per-call 时限）」与「调用方显式传 None
# （不要时限）」。_prepare_and_reserve 两段式回退时把同一个总时限传进两批选择，
# 避免「优先批 + 回退批」各自计时把总耗时翻倍。
_DEFAULT_SELECTION_DEADLINE = object()


def begin_routing_timing(timing: dict | None = None):
    timing = timing if isinstance(timing, dict) else {}
    return _ROUTING_TIMING.set(timing)


def end_routing_timing(token) -> None:
    _ROUTING_TIMING.reset(token)


# 请求级出站上下文：选路前由编排层 set（messages/tools/tool_choice——足够渠道复现
# 自己实际发供应商的请求体），reserve 阶段的 check_message 按需读。渠道在**选路时**就能
# 算出「这条请求发到我这儿到底多大」，超限即拒绝该候选、换下一个渠道/账号，全部候选都
# 拒才按主因收口成业务码（见 _REASON_TO_BUSINESS_CODE 的 context_window_exceeded）。
# 任务级 ContextVar（同 _ROUTING_TIMING 先例），请求结束由编排层 finally reset，不跨请求泄漏。
_ROUTING_REQUEST_CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "routing_request_ctx", default=None
)


def begin_routing_request_ctx(ctx: dict | None = None):
    return _ROUTING_REQUEST_CTX.set(ctx if isinstance(ctx, dict) else {})


def end_routing_request_ctx(token) -> None:
    _ROUTING_REQUEST_CTX.reset(token)


def current_routing_request_ctx() -> dict | None:
    """当前请求的出站上下文；未 set（admin 只读预检、单测等）返回 None——
    调用方据此退回老签名钩子调用，绝不拿半个上下文去猜渠道的出站形态。"""
    return _ROUTING_REQUEST_CTX.get()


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


# 顶层候选键顺序即优先级：OpenAI 用 message，腾讯系业务信封（codebuddy/workbuddy 的
# {code,msg}）用 msg，FastAPI 风格用 detail，error 需向下递归。同时存在时先取更「人类
# 可读」的 message，再 msg——所以把 msg 排在 detail/error 前、message 后。
_REASON_MESSAGE_KEYS = ("message", "msg", "detail", "error")


def _pick_reason_message(value) -> str:
    """从 JSON 解析后的错误体里递归抽取 message/msg/detail 文本。"""
    if isinstance(value, dict):
        for key in _REASON_MESSAGE_KEYS:
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
            if isinstance(inner, (dict, list)):
                picked = _pick_reason_message(inner)
                if picked:
                    return picked
        # displayMsg/display_message：多语言文案 dict（{en, zh, zh-hant}），键名不在上面
        # 候选里，递归取不到——上游只给 displayMsg 不给 msg 时仍能拿到英文文案兜底。
        for dm_key in ("displayMsg", "display_message"):
            dm = value.get(dm_key)
            if isinstance(dm, dict):
                for lang in ("en", "zh", "zh-hant"):
                    text = dm.get(lang)
                    if isinstance(text, str) and text.strip():
                        return text.strip()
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
    未发起任何上游请求，重试无意义，且不写请求日志。

    选路失败立即交给外层 _run_group_fallback_pipeline 走备份链（主→主备→备→备备），
    不消耗 max_retries 名额。code/reasons 供终端 429 归一映射业务码与 Retry-After。
    """

    def __init__(self, status_code: int = 429, detail="", *, code: str = "", reasons: dict | None = None):
        super().__init__(status_code=status_code, detail=detail)
        self.code = code or "no_available_account"
        self.reasons = reasons or {}


# reason code → 业务码映射（按 _collect_candidates / _select_and_reserve_candidates
# 产生的 reason 取主因）。selection 级失败统一归 no_available_account；瞬态并发/限频单列。
_REASON_TO_BUSINESS_CODE = {
    "account_frozen": "no_available_account",
    "account_cooldown": "no_available_account",
    "account_model_cooldown": "no_available_account",
    "account_model_frozen": "no_available_account",
    "account_disabled": "no_available_account",
    "model_frozen": "no_available_account",
    "concurrent_limit": "concurrent_limit_exceeded",
    "model_tpm_limited": "rate_limit_exceeded",
    "provider_quota_exhausted": "quota_exhausted",
    "provider_daily_quota_exhausted": "quota_exhausted",
    "provider_quota_cooldown": "quota_exhausted",
    "provider_message_quota_exceeded": "quota_exhausted",
    "redis_uncertain": "service_busy",
    "provider_not_initialized": "service_busy",
    "selection_deadline": "no_available_account",
    "selection_exhausted": "no_available_account",
    "selection_returned_none": "no_available_account",
    # 窗口超限是配置/载荷类问题，无重试意义：归专用码 context_too_large，由调用方
    # 转 400（与入口预检 _validate_context_budget 同码），客户端据此调整输入或压缩，
    # 而不是按 429 退避重试。
    "context_window_exceeded": "context_too_large",
    # 会话已被钉在某个账号上，而那个账号当前选不到（冻结/额度/禁用）。这类渠道换号会被上游
    # 判成账号共享，所以宁可报无可用账号，也不静默轮换。
    "session_pinned_account_unavailable": "no_available_account",
}


def _dominant_reason_code(reasons: dict | None) -> tuple[str, dict]:
    """按计数最大的 reason 映射业务码；返回 (code, reasons_snapshot)。"""
    if not reasons:
        return "no_available_account", {}
    items = [(k, v) for k, v in reasons.items() if v]
    if not items:
        return "no_available_account", dict(reasons)
    top = max(items, key=lambda kv: kv[1])[0]
    return _REASON_TO_BUSINESS_CODE.get(top, "no_available_account"), dict(reasons)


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
            "max_ips": int(rate_config.get("max_ips", 0) or 0),
            "ip_window_seconds": int(rate_config.get("ip_window_seconds", 0) or 0),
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
    async def acquire(cls, api_key: str, client_ip: str | None = None) -> dict:
        """预占：入口只判内存 blocked 布尔 + 并发原子占用；请求计数固定窗口累加，越线设 blocked。"""
        subject = cls._subject(api_key)
        now = time.time()
        if cls._is_blocked(subject, now):
            raise HTTPException(
                status_code=429,
                detail={"message": "API key rate limit exceeded; please retry later.", "code": "api_key_rate_limit_exceeded", "kind": "api_key_rate_limit_exceeded", "retry_after": 1},
            )

        limits = await cls._limits(api_key)
        max_ips = limits["max_ips"]
        if max_ips > 0 and client_ip:
            window = limits["ip_window_seconds"] or 3600
            verdict = await RedisLimitBackend.check_and_add_ip(
                f"api-key:{subject}",
                client_ip,
                max_ips,
                window,
            )
            if verdict is not None and verdict[0] is False:
                raise HTTPException(
                    status_code=429,
                    detail={"message": "API key IP limit exceeded.", "code": "api_key_ip_limit_exceeded", "kind": "api_key_ip_limit_exceeded"},
                )

        lease = {"subject": subject, "lease_id": f"api-key-lease:{uuid.uuid4().hex}", "concurrency_acquired": False}
        concurrent_limit = limits["concurrent_requests"]
        if concurrent_limit > 0:
            acquired = await RedisLimitBackend.acquire_concurrency(f"api-key:{subject}", concurrent_limit, lease["lease_id"])
            if acquired is False:
                raise HTTPException(
                    status_code=429,
                    detail={"message": "API key concurrency limit exceeded; please retry.", "code": "api_key_concurrent_limit_exceeded", "kind": "api_key_concurrent_limit_exceeded", "retry_after": 1},
                )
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
        ip_used = 0
        if limits["max_ips"] > 0:
            ip_used = await RedisLimitBackend.set_cardinality(f"api-key:{subject}") or 0
        result["ip_limit"] = limits["max_ips"]
        result["ip_used"] = ip_used
        return result


class AccountState(str, Enum):
    """账号此刻的规范状态——「账号处于什么状态」的唯一判据。

    取代散落各处的布尔组合（is_frozen / cooldown / disabled / auth_ok 各自拼），
    由 :meth:`AccountClient.state` 一次算出，前端/移动端只读它做展示与筛选，
    选路过滤同样读它（:data:`ROUTABLE_STATES` = 可参与选路的状态集合）。

    优先级（高→低）：
      disabled > credential_invalid > quota_exhausted > frozen > checking > available

    互斥：任一时刻账号只落一个状态，由 :meth:`AccountClient.state` 的 if-elif 链保证。
    实时性：每次调用都拿 now 重算 until，时间冻结 TTL 到期后同一方法会立刻改判回
    available，无需外部刷新。

    两种「此刻不可用」的本质区别（改架构时最容易混的地方）：
    - **条件态**（credential_invalid / quota_exhausted）：不会自己好，只能由特定动作
      清掉（重新授权 / 探测成功 / 签到成功 / 请求成功）。存 ``_condition``，不进冻结桶。
    - **时间态**（frozen）：到点自动清。存 ``_freeze_state``，until=None 表示无到期点，
      ``cooldown_remaining()`` 读剩余秒数——永久/临时只是同一状态的时长差异，不再分两个枚举。
    - 模型级冻结不是账号状态：由 ``is_model_frozen(model_id)`` / ``frozen_model_ids()``
      二维判，账号级 state 不体现它（否则「部分模型在冻」会与账号级冻结互相吞并）。
    - auth_ok 是纯诊断字段（体检结论，可能误判），不产状态、不拦路。

    2026-10-25 收敛：原 cooling/model_frozen/uninitialized/auth_failed 四个状态并入
    上述六态（凭证失效/额度耗尽改存 _condition，见 AccountClient 与 apply_channel_error）。
    """

    DISABLED = "disabled"                    # 账号开关关闭 / 未加载（是禁用，不是冻结）
    CREDENTIAL_INVALID = "credential_invalid"  # 凭证不可用（字段不全或已失效）：条件态，只有重新授权/探测成功能清
    QUOTA_EXHAUSTED = "quota_exhausted"      # 额度耗尽：条件态，签到成功（或请求成功）恢复
    FROZEN = "frozen"                        # 时间态冻结（含原永久冻结与临时冷却）：until 到期自动清
    CHECKING = "checking"                    # 尚未体检（auth_ok is None；仅诊断，不拦路）
    AVAILABLE = "available"                  # 可用


#: 可参与正常选路的账号状态。选路过滤唯一判据（非此集合即候选剔除）。
#: - CHECKING 放行：auth_ok 纯内存、重启归 None，拦住 = 重启后全平台无号可选；
#: - 账号级未冻但部分模型在冻的账号，账号级 state 是 AVAILABLE（放行），
#:   具体模型由 is_model_frozen(model_id) 二维判，不在此集合体现。
ROUTABLE_STATES = frozenset({
    AccountState.AVAILABLE,
    AccountState.CHECKING,
})


class FailureWindow:
    """账号滑动窗口统计件。纯内存、单实例本地统计。

    只记录被选中、成功、失败和连续成功/失败，统计结果供评分使用；
    不负责冻结，也不维护独立的“熔断”状态。
    """

    #: 连续成功计数的空闲回落步长（秒）：每空闲这么久，streak 减 1。
    #: 只在读写 streak 时惰性结算，不额外起定时器——账号被让权后不再被选中，
    #: 时间自然流逝，streak 回落，让权因子随之恢复。
    SUCCESS_IDLE_DECAY_SECONDS = 60.0

    def __init__(self, *, window_seconds: float = 300):
        self._picks: list[float] = []
        self._success: list[float] = []
        self._failure: list[float] = []
        self._consecutive_failures: int = 0
        self._consecutive_successes: int = 0
        self._last_success_ts: float = 0.0
        self._window = window_seconds

    def record_pick(self, now: float) -> None:
        """记一次被选中（reserve 成功）。"""
        self._picks.append(now)

    def pick_factor(self, now: float, soft_cap: int, window_seconds: float) -> float:
        """账号级被选中频率因子（线性）：<= soft_cap 为 1.0，超出按 0.15/次线性衰减到 0.3 封底。
        顺手清理过期时间戳。"""
        recent = [t for t in self._picks if now - t < window_seconds]
        self._picks = recent
        n = len(recent)
        if n <= soft_cap:
            return 1.0
        return max(0.3, 1.0 - (n - soft_cap) * 0.15)

    def _effective_consecutive_successes(self, now: float) -> int:
        """按空闲时长惰性回落连续成功计数：每空闲 SUCCESS_IDLE_DECAY_SECONDS 减 1。

        ``_last_success_ts`` 为 0（旧数据/测试直接写计数）时不做回落，保持原值。
        """
        n = self._consecutive_successes
        if n <= 0 or self._last_success_ts <= 0:
            return n
        idle = now - self._last_success_ts
        if idle <= 0:
            return n
        return max(0, n - int(idle // self.SUCCESS_IDLE_DECAY_SECONDS))

    def record_success(self, now: float) -> None:
        """记一次成功：先按空闲时长回落 streak 再 +1，清连续失败。"""
        self._consecutive_successes = self._effective_consecutive_successes(now) + 1
        self._last_success_ts = now
        self._success.append(now)
        self._consecutive_failures = 0

    def record_failure(self, now: float, account_level: bool, threshold: int | None = None,
                       base: int | None = None, step: int | None = None,
                       max_seconds: int | None = None) -> None:
        """记录一次失败；账号级失败增加连续失败计数，供评分降权使用。"""
        self._failure.append(now)
        self._consecutive_successes = 0
        if account_level:
            self._consecutive_failures += 1

    def error_rate(self, now: float, window: float) -> float:
        """账号级错误率：window 窗口内 failure / (success + failure)。顺手清理过期。"""
        s = [t for t in self._success if now - t < window]
        f = [t for t in self._failure if now - t < window]
        self._success = s
        self._failure = f
        total = len(s) + len(f)
        return len(f) / total if total > 0 else 0.0

    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def consecutive_successes(self, now: float | None = None) -> int:
        """当前有效连续成功数（已按空闲时长回落）。"""
        return self._effective_consecutive_successes(time.time() if now is None else now)

    def circuit_failure_count(self, now: float) -> int:
        """兼容统计查询：返回当前窗口内账号级失败次数，供诊断使用，不代表冻结。"""
        failures = [t for t in self._failure if now - t < self._window]
        self._failure = failures
        return len(failures)

    def clear_circuit(self) -> None:
        """兼容重置入口：清除窗口统计，不改变冻结状态。"""
        self._failure = []

    def reset_failures(self) -> None:
        """清连续失败计数（成功解冻时）；连续成功计数保留——那是让权信号，由 record_success 维护。"""
        self._consecutive_failures = 0

    def reset_streaks(self) -> None:
        """清连续成功/失败计数（重置账号评分状态时）。"""
        self._consecutive_failures = 0
        self._consecutive_successes = 0
        self._last_success_ts = 0.0

    def clear_all(self) -> None:
        """清全部统计（账号彻底重置时）。"""
        self._picks = []
        self._success = []
        self._failure = []
        self._consecutive_failures = 0
        self._consecutive_successes = 0
        self._last_success_ts = 0.0


class AccountClient:
    """单个账号客户端"""

    def __init__(self, provider: BaseProvider, rpm_limit: int, priority: int = 0, weight: int = 0, tpm_limit: int = 0, concurrent_limit: int = 0, balance: float | None = None, balance_threshold: float = 0, is_frozen: bool = False, disabled: bool = False, disable_reason: str = "", rpd_limit: int = 0, rph_limit: int = 0, tph_limit: int = 0, tpd_limit: int = 0, metadata: dict | None = None):
        self.provider = provider
        self.rpm_limit = rpm_limit
        self.rpd_limit = rpd_limit  # 每账号每日请求上限（触线即冻结到当天结束）
        # 到量冻结维度：每小时次数 / 每小时 tokens / 每天 tokens（触线即冻结账号到窗口末）
        self.rph_limit = rph_limit
        self.tph_limit = tph_limit
        self.tpd_limit = tpd_limit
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
        # 账号元数据：用户自定义键值对，apply diff 更新（热更新），供 headers 模板 {{account.metadata.*}} 取用。
        self.metadata: dict = dict(metadata if isinstance(metadata, dict) else {})
        # 冻结态桶：账号级 + 账号×模型级冻结，内存为准、Redis 兜底（重启/跨实例回灌）。
        # 内部结构对外不暴露，只通过 freeze/unfreeze/is_frozen 访问。
        #   until: None=永久冻结, float>0=临时到期点, 0=没冻
        # 构造期兼容 is_frozen=True 的旧调用路径：按永久冻结初始化进桶。
        self._freeze_state: dict = {"account": {"until": 0, "reason": ""}, "models": {}}
        if is_frozen:
            self._freeze_state["account"]["until"] = None
            # 永久冻结必须带原因，否则管理端只能显示「无原因·永久」（见常量注释）。
            self._freeze_state["account"]["reason"] = LEGACY_PERMANENT_FREEZE_REASON
        # 条件态桶（credential / quota）：不会自己好，只能由特定动作清（重新授权/探测/
        # 签到/请求成功）。与 _freeze_state（时间冻结）分离——credential_invalid 不再
        # 借 until=None 表达「永久」，避免任何请求成功都把它当冻结清掉。
        #   kind ∈ {"", "credential", "quota"}；reason/at 供展示与日志。
        self._condition: dict = {"kind": "", "reason": "", "at": 0.0}
        # 滑动窗口统计件：被选中频率 / 成功失败计数 / 连续计数。纯统计供评分用。
        # 纯统计不触发冻结，调用方读结果再调 freeze。
        self._stats = FailureWindow()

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

    async def reserve_with_decision(self, model_id: str, messages: list[dict] | None = None, *, token_estimate: int = 0):
        """Redis 原子预占在账号锁外执行；返回结构化拒绝原因。

        ``token_estimate`` 是本次请求的 token 预占量（prompt 估算 + 有界预期输出），
        由主链路在选路前算好传入；成功后用真实 usage 补差，失败时按 reservation 精确回滚。
        """
        reserve_with_decision = getattr(self.provider, "reserve_limits_with_decision", None)
        if reserve_with_decision is not None:
            result = await reserve_with_decision(
                model_id,
                messages,
                context=self._limit_context(token_estimate=token_estimate),
            )
        else:
            from limits.rules import LimitDecision, LimitReservation
            lease = await self.provider.reserve_limits(
                model_id,
                messages,
                context=self._limit_context(token_estimate=token_estimate),
            )
            result = LimitReservation(lease, LimitDecision(lease is not None, "" if lease is not None else "reservation_denied"))
        lease = result.lease
        if lease is None:
            return result
        test_probe = bool(getattr(self, "_is_test", False))
        async with self._lock:
            if lease.local_fallback and self.concurrent_limit > 0 and self._in_flight >= self.concurrent_limit:
                from limits.rules import LimitDecision, LimitReservation
                return LimitReservation(None, LimitDecision(False, "concurrent_limit"))
            self._limit_leases[lease.lease_id] = lease
            self._lease_context.set((*self._lease_context.get(), lease.lease_id))
            if not test_probe:
                # 本地频次窗口是评分信号（也喂 last_request_at → 定时检测 skip_if_requested_within），
                # 测试/探测不计入，避免一次手动测试把该账号下轮探测跳过、污染频率评分。
                self._requests.append(time.time())
            self._in_flight += 1
        if test_probe:
            # 测试/探测只占并发：不写渠道侧 message 配额账本（预占侧 ledger 已在
            # acquire_account 按 is_test 清零）。
            return result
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

    def current_limit_lease(self):
        """当前任务最近一次预占的 lease（供 CandidateReservation 结算/回滚用）。

        与 :meth:`release` 同源：都读 ``_lease_context``（每个请求任务独立的 contextvar），
        因此并发请求各自拿到自己的 lease，不会互相错认。
        """
        lease_ids = self._lease_context.get()
        if not lease_ids:
            return None
        return self._limit_leases.get(lease_ids[-1])

    async def reserve(self, model_id: str, messages: list[dict] | None = None) -> bool:
        result = await self.reserve_with_decision(model_id, messages)
        return result.allowed

    def _limit_context(self, token_estimate: int = 0) -> dict:
        """构造下传给 LimitManager 的 context；is_test 时透传标记，
        使 account_available_locked 跳过 disabled/cooldown 等硬状态。"""
        ctx = {"account_client": self}
        if getattr(self, "_is_test", False):
            ctx["is_test"] = True
        if token_estimate:
            ctx["token_estimate"] = int(token_estimate)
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

    async def check_available(
        self,
        record_request: bool = True,
        model_id: str | None = None,
        messages: list[dict] | None = None,
    ) -> bool:
        """执行异步限额检查；无 model_id 时走 provider 通用检查。"""
        if model_id is None:
            now = time.time()
            async with self._lock:
                return await self._generic_available_locked(now)
        if record_request:
            return await self.reserve(model_id, messages)
        return await self.can_accept(model_id, messages)

    # ── 冻结态：唯一入口 freeze/unfreeze，内部 _freeze_state 桶不对外暴露 ──
    def freeze(self, *, kind: str = "account", model_id: str | None = None,
               seconds: int | None = 0, reason: str = "", refresh: bool = True,
               category: str = "") -> bool:
        """冻结账号（或账号×模型）。内存为准，Redis 兜底由调用方/广播负责落 key。

        kind ∈ {"account", "account_model"}：
          - account：冻结整账号。model_id 被忽略。seconds=None 永久，>0 临时到 now+seconds。
          - account_model：冻结该账号的该模型，账号其他模型不受影响。model_id 必填。
        seconds=0 等价于「不冻结」（无操作）。

        category：冻结类别（""=普通规则冻结 / "credential"=凭证失效 / "quota"=额度耗尽 /
        "temporary"=临时冻结）。供 status 属性计算账号状态与恢复动作精确匹配
        （凭证失效只认重新授权、额度耗尽只认签到成功，见 clear_runtime_freeze_on_success）。
        仅账号级有意义，随桶条目持久化到 Redis。

        refresh=False（渠道「失败刷新冻结周期」关）时，若该对象已处于生效冻结中则不改动，
        保留原到期时间。返回是否真的写了冻结态——调用方据此决定要不要落 Redis TTL 与广播，
        因为 Redis 的 SET EX 会无条件重设 TTL，光靠内存不变拦不住刷新。

        **时间冻结只增不减（refresh=True 亦然）**：已有生效冻结（永久=None 或到期点在未来）
        若到期点**不早于**本次，则保留更长的那个、返回 False（不缩短、不改 reason/category）。
        否则渠道级短惩罚会把 spec 显式长冻结冲没——现网 2026-11-03 ch-28 即栽在此：codebuddy
        429/6004 把账号冻到上游重置时刻（数小时），2ms 后另一路请求的 ServerDisconnectedError
        触发「渠道所有账号已冻结 120 秒」，逐账号 `_freeze_account(120)` 把到期点从 22:24 冲成
        now+120、category 抹成空，账号每 2 分钟解冻复发、一上午被 6004 重打 40+ 次。
        延长仍照常：反复失败时新 until(now+周期) 晚于残余到期点 → 覆盖刷新，行为不变。
        永久=None 视为最晚；已过期(until≤now)的旧冻结按「未冻」处理，新冻结正常写入。

        本方法只改内存桶；Redis 兜底 key（临时带 TTL / 永久无 TTL）与跨实例 pubsub 广播
        由调用方在 ProviderPool 层完成（freeze 需要渠道上下文与 Redis 句柄，故下沉到 pool）。
        """
        now = time.time()
        until = None if seconds is None else (now + seconds if seconds and seconds > 0 else 0)
        if until == 0:
            return False  # 0 = 不冻结
        if not refresh:
            already = self.is_model_frozen(model_id) if (kind == "account_model" and model_id) else self.is_frozen
            if already:
                return False
        # 时间冻结只增不减：保留更长（或等长）的现有到期点；None=永久视为最晚，缺失/0=未冻。
        existing = (self._freeze_state["models"].get(model_id)
                    if (kind == "account_model" and model_id)
                    else self._freeze_state.get("account"))
        cur_until = existing.get("until") if isinstance(existing, dict) and "until" in existing else 0
        existing_frozen = cur_until is None or (isinstance(cur_until, (int, float)) and cur_until > now)
        if existing_frozen:
            _late = lambda x: float("inf") if x is None else x  # noqa: E731
            if _late(cur_until) >= _late(until):
                return False
        if until is None and not reason:
            # 永久冻结必须有原因：历史 Redis 键（无 TTL + 空 value）回灌/事件还原时
            # reason 为空，这里统一补出处，杜绝「账号（无原因）（永久）」这种不可归因状态。
            reason = LEGACY_PERMANENT_FREEZE_REASON
        entry = {"until": until, "reason": reason or ""}
        if category:
            entry["category"] = category
        if kind == "account_model" and model_id:
            self._freeze_state["models"][model_id] = entry
        else:
            self._freeze_state["account"] = entry
        return True

    def unfreeze(self, *, kind: str = "account", model_id: str | None = None) -> bool:
        """解冻。返回是否确实清除了冻结态（未冻结返 False）。
        kind=account：清整账号冻结（**含其全部模型级冻结**）——账号已证明可达。
        kind=account_model：只清该模型冻结，其余保留。Redis 兜底由调用方负责。"""
        now = time.time()
        changed = False
        if kind == "account_model" and model_id:
            if model_id in self._freeze_state["models"]:
                del self._freeze_state["models"][model_id]
                changed = True
            return changed
        # account：清账号级 + 全部模型级
        acc = self._freeze_state["account"]
        if acc.get("until") is not None or (acc.get("until", 0) and acc["until"] > now) or self._freeze_state["models"]:
            changed = True
        self._freeze_state["account"] = {"until": 0, "reason": ""}
        self._freeze_state["models"] = {}
        return changed

    def set_freeze_state_raw(self, *, account_until=None, model_untils: dict | None = None,
                             reason: str = "", category: str = "") -> None:
        """内部/回灌用：直接写桶（从 Redis 兜底回灌时调用，绕过时间戳计算）。
        account_until: None=永久, float=到期点, 0=没冻。model_untils: {model_id: float|None}。
        category: 冻结类别（credential/quota/temporary/""），回灌时从 Redis 还原账号状态类别。"""
        if account_until is not None and account_until != 0:
            entry = {"until": account_until, "reason": reason}
            if category:
                entry["category"] = category
            self._freeze_state["account"] = entry
        if model_untils:
            for mid, u in model_untils.items():
                # 模型级永久冻结（u=None）同样必须有原因。
                entry_reason = reason or (LEGACY_PERMANENT_FREEZE_REASON if u is None else "")
                entry = {"until": u, "reason": entry_reason}
                if category:
                    entry["category"] = category
                self._freeze_state["models"][mid] = entry

    @property
    def is_frozen(self) -> bool:
        """账号级是否**处于冻结中**（永久(None)与未到期临时都算 True）。

        注意命名陷阱：True 不等于「永久冻结」。永久/临时只是同一 frozen 状态的时长差异
        （until=None → 永久，剩余秒数由 cooldown_remaining() 读）。
        模型级用 is_model_frozen(model_id)。
        """
        now = time.time()
        u = self._freeze_state["account"].get("until", 0)
        return u is None or (u > now)

    def is_model_frozen(self, model_id: str) -> bool:
        """该账号的指定模型是否冻结。"""
        now = time.time()
        m = self._freeze_state["models"].get(model_id)
        if m is None:
            return False
        u = m.get("until", 0)
        return u is None or (u > now)

    def cooldown_remaining(self, now: float | None = None) -> int:
        """账号级临时冻结剩余秒数；永久冻结(None)与未冻结返回 0（永久≠冷却）。"""
        now = now or time.time()
        u = self._freeze_state["account"].get("until", 0)
        if u is None or u <= now:
            return 0
        return int(u - now)

    def freeze_reason(self) -> str:
        """账号级冻结原因（未冻结返回空串）。"""
        return self._freeze_state["account"].get("reason", "")

    def last_request_at(self) -> float:
        """最近一次真实请求（预占成功）的时间戳；从未请求过返回 0。

        _requests 在预占成功时 append，是唯一的「账号被真实流量打过」信号。
        定时检测据此实现「最近请求过就跳过本轮」，省一次无意义的上游探测。
        """
        return self._requests[-1] if self._requests else 0.0

    def is_available(self, model_id: str | None = None) -> bool:
        """账号（对该模型）是否可选：未禁用、未冻结。选路用。"""
        if self.disabled:
            return False
        if self.is_frozen:
            return False
        if model_id and self.is_model_frozen(model_id):
            return False
        return True

    def frozen_model_ids(self, now: float | None = None) -> list[str]:
        """当前仍在冻结中的模型 id 列表（顺带惰性剔除已到期条目）。

        `is_model_frozen` 只能问单个模型，状态判定与「按被冻模型探测」都需要枚举。
        过期条目只有 unfreeze 才会删，会一直堆在桶里，这里顺手清掉：桶里剩下的都是
        真在冻的，`state()` 判 model_frozen 才不会被僵尸条目误导。
        返回顺序按剩余时间升序（最快到期的在前），探测封顶时优先测最快恢复的那些。
        """
        now = now or time.time()
        alive: list[tuple[float, str]] = []
        expired: list[str] = []
        for mid, entry in self._freeze_state["models"].items():
            u = entry.get("until", 0)
            if u is None:
                alive.append((float("inf"), mid))  # 永久冻结排最后
            elif u > now:
                alive.append((u, mid))
            else:
                expired.append(mid)
        for mid in expired:
            self._freeze_state["models"].pop(mid, None)
        alive.sort(key=lambda item: item[0])
        return [mid for _, mid in alive]

    def prune_freeze_for_models(self, valid_model_ids: set[str]) -> list[str]:
        """删除不在 valid_model_ids 内的模型冻结条目，返回被清掉的 model_id。

        模型从渠道模型表里被删/改名后，它的冻结条目就成了幽灵：既让账号永远显示
        model_frozen，探测也无从下手（选路里没有这个模型）。模型表每次灌入后调用本方法，
        调用方拿返回值同步清 Redis 兜底键。
        """
        removed = [mid for mid in self._freeze_state["models"] if mid not in valid_model_ids]
        for mid in removed:
            self._freeze_state["models"].pop(mid, None)
        return removed

    # ── 条件态（credential / quota）：与时间冻结分离的「不会自己好」阻塞 ──
    def set_condition(self, kind: str, reason: str = "") -> bool:
        """写入条件态（credential / quota）。返回是否真的变更（同类同因幂等）。

        只在内存落桶；Redis 兜底与跨实例广播由调用方（ProviderPool 层）完成，
        复用账号级冷却的 key 与 pubsub 事件（category=kind），结构不变。
        """
        kind = str(kind or "").strip()
        if kind not in ("credential", "quota"):
            return False
        if self._condition["kind"] == kind and self._condition["reason"] == (reason or ""):
            return False
        self._condition = {"kind": kind, "reason": reason or "", "at": time.time()}
        return True

    def set_condition_raw(self, *, kind: str, reason: str = "", at: float = 0.0) -> None:
        """回灌专用：直接铺条件态（不做幂等判断），供 restore_cooldowns / 广播接收端用。"""
        self._condition = {"kind": str(kind or ""), "reason": str(reason or ""), "at": float(at or 0)}

    def clear_condition(self, kind: str | None = None) -> bool:
        """清除条件态。kind=None 清任意；指定 kind 只清同类。返回是否真的清了。"""
        if not self._condition["kind"]:
            return False
        if kind is not None and self._condition["kind"] != kind:
            return False
        self._condition = {"kind": "", "reason": "", "at": 0.0}
        return True

    @property
    def condition_kind(self) -> str:
        """当前生效的条件态类别（""=无）。"""
        return str(self._condition.get("kind") or "")

    @property
    def condition_reason(self) -> str:
        return str(self._condition.get("reason") or "")

    def is_blocked(self, model_id: str | None = None) -> bool:
        """账号此刻能否被**消费类操作**（聊天/拉模型/签到/刷新账号信息）选中。

        选路/限流/评分统一读它，替代各自散读 is_init()/is_frozen——任何一处漏判
        都会让凭证失效的账号反复撞墙。恢复类操作（重新授权/体检/测试）不走它。
        """
        if self.disabled:
            return True
        if self._condition["kind"]:
            return True
        if self.is_frozen:
            return True
        is_init = getattr(self.provider, "is_init", None)
        if callable(is_init):
            try:
                if not is_init():
                    return True
            except Exception:  # noqa: BLE001 - is_init 抛错按不可用处理（保守拦路）
                return True
        if model_id and self.is_model_frozen(model_id):
            return True
        return False

    def state(self) -> AccountState:
        """账号此刻的规范状态（唯一判据，见 :class:`AccountState`）。

        判定链（高→低）：disabled > 条件态(credential/quota) > frozen > 字段不全 >
        checking > available。

        - 条件态先于时间冻结：spec 抛语义异常写入的 credential/quota 决定展示与
          恢复语义（凭证失效=等重新授权，额度耗尽=等签到/刷新），不会被冻结时长概念盖掉。
        - 时间态不再区分永久/临时（原 frozen+cooling 合一为 frozen），剩余秒数由
          :meth:`cooldown_remaining` 读；模型级冻结不进账号状态（由 is_model_frozen 二维判）。
        - is_init() False（凭证字段不全）= 凭证不可用，并入 credential_invalid。
        - auth_ok=False 不再产状态：它只是体检诊断，可能误判，展示走 auth_error 字段。
        """
        if self.disabled:
            return AccountState.DISABLED
        kind = str(self._condition.get("kind") or "")
        if not kind and self.is_frozen:
            # 兼容回灌/升级前的存量数据：category 还写在冻结桶里
            legacy = self.freeze_category
            kind = legacy if legacy in ("credential", "quota") else ""
        if kind == "credential":
            return AccountState.CREDENTIAL_INVALID
        if kind == "quota":
            return AccountState.QUOTA_EXHAUSTED
        if self.is_frozen:
            return AccountState.FROZEN
        # 没有 is_init 方法（测试桩/第三方 provider）按「已初始化」处理，不误判。
        is_init = getattr(self.provider, "is_init", None)
        if callable(is_init):
            try:
                if not is_init():
                    return AccountState.CREDENTIAL_INVALID
            except Exception:  # noqa: BLE001 - is_init 抛错按凭证不可用处理（保守拦路）
                return AccountState.CREDENTIAL_INVALID
        if self.auth_ok is None:
            return AccountState.CHECKING
        return AccountState.AVAILABLE

    @property
    def freeze_category(self) -> str:
        """当前账号级生效冻结的类别（""=普通规则 / credential / quota / temporary）。
        未冻结返回 ""。"""
        if not self.is_frozen:
            return ""
        return str(self._freeze_state["account"].get("category") or "")

    # cooldown_until / cooldown_reason 旧读写点（admin 显示、pubsub、clear_runtime_freeze）
    # 在桶化后仍被多处直接读写，这里做兼容 shim 转发，阶段三清理完外部调用点后删除。
    @property
    def _cooldown_until(self) -> float:
        acc = self._freeze_state["account"]
        u = acc.get("until", 0)
        return 0 if u is None else (u or 0)

    @_cooldown_until.setter
    def _cooldown_until(self, value: float) -> None:
        # 旧代码 set_cooldown/restore/clear 直接写 _cooldown_until；转发进桶。
        # value>0=临时到期点，0=没冻。永久(None)不通过此 setter 设置（走 freeze）。
        self._freeze_state["account"]["until"] = value or 0

    @property
    def cooldown_reason(self) -> str:
        return self._freeze_state["account"].get("reason", "")

    @cooldown_reason.setter
    def cooldown_reason(self, value: str) -> None:
        self._freeze_state["account"]["reason"] = value or ""

    def set_cooldown(self, seconds: int = 60, reason: str = ""):
        """设置冷却时间（429 后暂时不可用）。兼容旧入口，转发到 freeze。"""
        self.freeze(kind="account", seconds=seconds, reason=reason)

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
        # 渠道级配置快照：add_accounts 写入，tool_client()（无账号工具渠道）读取。
        self.provider_extra: dict = {}
        self._current_index = 0
        self._lock = asyncio.Lock()
        # 渠道领域对象：承载渠道级配置与行为，所有账号共享同一实例。
        self.channel: Channel = Channel(provider_name)

    @property
    def enabled(self) -> bool:
        """渠道是否启用（正式发送/定时任务读这个；手动测试/拉模型列表 bypass）。"""
        return getattr(self.channel, "enabled", True)

    def freeze_refresh_on_failure(self) -> bool:
        """渠道级「失败刷新冻结周期」：关时已冻结对象保留现有到期时间，不被后续失败刷新。

        只看渠道配置，与请求模式无关。池外无渠道时兜底默认开（宁刷新不静默留住过长冻结）。
        """
        channel = getattr(self, "channel", None)
        if channel is None or not hasattr(channel, "freeze_refresh_on_failure"):
            return True
        try:
            return bool(channel.freeze_refresh_on_failure())
        except Exception:
            return True

    def add_accounts(self, accounts: list[dict], rpm_limit: int, provider_extra: dict = None):
        """添加账号"""
        provider_extra = dict(provider_extra or {})
        # 留存渠道级配置：工具型渠道（web_search / web_fetch，免 key 搜索 API）没有账号，
        # 但渠道仍是正常渠道（有地址/开关/占位模型行）。tool_client() 按这份配置现造实例。
        self.provider_extra = provider_extra
        # 先建/更新共享 Channel：把渠道级配置（含 enabled/priority/weight/billing_mode/协议/路径/能力）原子快照到渠道对象。
        self.channel.apply(provider_extra)
        rate_limit = provider_extra.get("rate_limit", {})
        policy = provider_extra.get("limit_policy") or {}
        policy_enabled = policy.get("enabled", True) is not False
        if policy and not policy_enabled:
            tpm_limit = 0
            concurrent_limit = 0
            rpm_limit = 0
            rpd_limit = 0
            rph_limit = 0
            tph_limit = 0
            tpd_limit = 0
        else:
            tpm_limit = int(policy.get("account_tpm", rate_limit.get("tpm_per_account", 0)) or 0)
            concurrent_limit = int(policy.get("account_concurrent", rate_limit.get("concurrent_per_account", 0)) or 0)
            rpm_limit = int(policy.get("account_rpm", rpm_limit) or 0)
            rpd_limit = int(policy.get("account_rpd", rate_limit.get("rpd_per_account", 0)) or 0)
            rph_limit = int(policy.get("account_rph") or 0)
            tph_limit = int(policy.get("account_tph") or 0)
            tpd_limit = int(policy.get("account_tpd") or 0)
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
                rpd_limit=rpd_limit,
                rph_limit=int(acc.get("rph_limit", rph_limit) or 0),
                tph_limit=int(acc.get("tph_limit", tph_limit) or 0),
                tpd_limit=int(acc.get("tpd_limit", tpd_limit) or 0),
                balance=float(acc.get("balance") or 0) if acc.get("balance") is not None else None,
                balance_threshold=float(acc.get("balance_threshold") or 0),
                # **不从 DB is_frozen 播种永久冻结**：当前版本没有任何写入路径会把该字段
                # 置 True（永久冻结只走 _apply_permanent_freeze，它明确不写 DB），所以库里的
                # True 一定是旧版遗留。当种子用会得到一个 reason 空、until=None 的永久冻结：
                # 管理端显示「账号（无原因）（永久）」、选路永远拦这个账号，且每次重建池/
                # 重启都复发（僵尸种子）。运行期冻结真相是内存桶 + Redis 回灌，
                # 陈旧标记由 admin._purge_legacy_account_frozen_flags 清理。
                is_frozen=False,
                disabled=bool(is_disabled),
                disable_reason="switch_off" if is_disabled else "",
                metadata=dict(acc.get("metadata") or {}),
            ))

    async def restore_cooldowns(self):
        """从 Redis 兜底回灌账号冻结态到内存桶（重启后调用）。

        账号级 / 模型级冻结都写进对应 AccountClient 的 _freeze_state（内存为准）。
        永久冻结（Redis 无 TTL key）回灌为 until=None；临时冻结回灌为到期点。
        模型级若不在启动时回灌，重启后 Redis 里到月底的冻结 key 仍在、却会被选号
        重新选中——冻结名存实亡。
        """
        now = time.time()
        # 账号级回灌：冻结/条件态 + 最近一次认证结果（auth_ok/auth_error，由 scheduler
        # 进程认证后写 Redis；本进程只读回灌，避免「初始化了但状态不同步」）。
        for client in self.clients:
            try:
                info = await RedisLimitBackend.get_account_cooldown_info(self.provider_name, client.username)
                if info is None:
                    pass
                else:
                    reason = str(info.get("reason") or "")
                    category = str(info.get("category") or "")
                    if category in ("credential", "quota"):
                        # 条件态回灌进 _condition 桶（Redis key 结构不变，按 category 分流）。
                        client.set_condition_raw(kind=category, reason=reason)
                    elif info.get("permanent"):
                        client.freeze(kind="account", seconds=None,
                                      reason=reason or LEGACY_PERMANENT_FREEZE_REASON,
                                      category=category)
                    else:
                        until = float(info.get("until") or 0)
                        if until > now:
                            client.set_freeze_state_raw(account_until=until, reason=reason, category=category)
                # 认证状态回灌（与冻结独立：认证成功不代表没额度，反之亦然）。
                auth = await RedisLimitBackend.get_account_auth_state(self.provider_name, client.username)
                if auth is not None:
                    client.auth_ok = bool(auth.get("ok"))
                    client.auth_error = str(auth.get("error") or "")
                    client.auth_checked_at = float(auth.get("checked_at") or 0)
            except Exception:
                pass
        # 模型级回灌：Redis 是跨重启真相源，内存桶必须从冻结索引重建。
        try:
            model_map = await RedisLimitBackend.batch_get_provider_model_cooldowns(self.provider_name)
            for username, entries in (model_map or {}).items():
                client = ModelClientPool._find_account_client(self.provider_name, username)
                if client is None:
                    continue
                for e in entries:
                    model = e.get("model") or ""
                    if not model:
                        continue
                    reason = str(e.get("reason") or "")
                    category = str(e.get("category") or "")
                    if e.get("permanent"):
                        client.freeze(kind="account_model", model_id=model, seconds=None,
                                      reason=reason or LEGACY_PERMANENT_FREEZE_REASON,
                                      category=category)
                    else:
                        until = float(e.get("until") or 0)
                        if until > now:
                            client.set_freeze_state_raw(model_untils={model: until}, reason=reason, category=category)
        except Exception:
            logger.exception(f"[{self.provider_name}] 模型级冷却回灌失败")

    def tool_client(self):
        """渠道级工具实例：给没有账号的搜索/抓取渠道用（web_search / web_fetch）。

        免 key 搜索 API 不需要登录，但渠道本身仍是正常渠道（地址/开关/占位模型行）。
        这类渠道的 clients 为空，不能走账号池；按 add_accounts 留存的渠道级配置现造
        一个实例，不占账号并发槽、不计账号用量、不做冻结（没有账号可冻）。
        有账号的渠道仍走账号池，保持限流/冻结语义不变。
        """
        extra = {
            k: v for k, v in (getattr(self, "provider_extra", None) or {}).items()
            if k not in ("accounts", "username", "password", "proxy", "url_prefix", "switch")
        }
        extra.setdefault("provider_name", self.provider_name)
        client = self.client_class(
            username=f"{self.provider_name}-tool",
            password="",
            proxy=None,
            url_prefix=None,
            **extra,
        )
        client.attach_channel(self.channel)
        return client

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

                if await client.check_available():
                    return client.provider

            # 所有账号都不可用
            return None

    async def get_initialized_provider(self) -> BaseProvider | None:
        """拉上游模型列表专用：只看账号凭据是否已初始化，不走请求级限流（冷却/RPM/TPM/并发）。

        但**排除 disabled 账号**：禁用是手动开关（"别用这个账号"），不是限流状态，
        与冷却/冻结两码事。与本函数下游 fetch_provider_upstream_models 的兜底
        初始化循环同源——那里也跳过 disabled。
        """
        if not self.clients:
            # 工具型渠道（SEARCH_CHANNEL=True，无账号）：渠道级实例没有凭据可初始化，
            # 直接可用（fetch_models 由 spec 自己声明，多为静态行）。
            if (getattr(self.client_class, "SEARCH_CHANNEL", False)
                    or getattr(self.client_class, "TOOL_CHANNEL", False)):
                return self.tool_client()
            return None
        async with self._lock:
            if not self.clients:
                return None
            if self._current_index >= len(self.clients) or self._current_index < 0:
                self._current_index = 0
            for _ in range(len(self.clients)):
                client = self.clients[self._current_index]
                self._current_index = (self._current_index + 1) % len(self.clients)
                if client.disabled:
                    continue
                # 凭证失效态跳过：refresh_token 已死，拉模型列表会先换票撞墙（120s 超时）。
                # 拉模型不消耗额度，frozen/quota 放行；只有 credential 不可恢复。
                # getattr 兜底：选号路径上的 client 可能是鸭子类型桩（单测/第三方），
                # 没有 condition_kind 时按「无条件态」放行，绝不因缺属性炸掉整轮。
                if getattr(client, "condition_kind", "") == "credential":
                    continue
                if client.provider.is_init():
                    return client.provider
            return None

    def mark_account_cooldown(self, username: str, seconds: int, reason: str = ""):
        seconds = max(0, int(seconds or 0))
        if seconds <= 0:
            return
        reason = summarize_freeze_reason(reason)
        refresh = self.freeze_refresh_on_failure()
        for client in self.clients:
            if client.username == username:
                changed = client.freeze(kind="account", seconds=seconds, reason=reason, refresh=refresh)
                if not changed:
                    logger.debug(f"[{self.provider_name}] 账号 {username} 已在冷却中，保留现有到期时间")
                    return
                asyncio.create_task(RedisLimitBackend.set_account_cooldown(self.provider_name, username, seconds, reason))
                suffix = f"，原因: {reason}" if reason else ""
                logger.warning(f"[{self.provider_name}] 账号 {username} 已设置 {seconds} 秒冷却{suffix}")
                break

    def mark_account_429(self, username: str, cooldown_seconds: int | None = None, reason: str = "") -> str:
        """标记账号遇到限频状态码，按 freeze_policy 设置冻结。"""
        return self.apply_freeze_policy(username, status_code=429, reason=reason or "rate_limit")

    def mark_account_exception(self, username: str, cooldown_seconds: int | None = None, reason: str = "", error_code: str | None = None, model_id: str | None = None, body=None) -> str:
        """标记账号遇到异常，按 freeze_policy 设置冻结；未命中时按全局配置兜底。

        body 供 condition="body" 规则匹配（如空流/半截流时上游已写下的响应体）。
        """
        result = self.apply_freeze_policy(username, exception=True, reason=reason or "exception", error_code=error_code, model_id=model_id, body=body)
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
                permanent = bool(client.is_frozen) and (
                    (client._freeze_state.get("account") or {}).get("until") is None)
                client.unfreeze(kind="account")
                if permanent:
                    self._persist_unfrozen_to_db(username)
                break
        asyncio.create_task(RedisLimitBackend.clear_account_cooldown(self.provider_name, username))

    def _persist_unfrozen_to_db(self, username: str) -> None:
        """永久冻结解除后回写 DB ``account.is_frozen=False``。

        建池会把 DB 的 ``is_frozen`` 当永久冻结种子（rate_limiter.py 建池段 /
        admin._apply_account_update_in_place）：运行时解冻不回写，下次重启/重建池
        僵尸冻结复活（docs/account-state-storage.md §6.1）。只在确实解除永久冻结时
        调度，成功路径每分钟大量调用也不会产生额外 DB 写。
        """
        if not username:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # 同步单测无 loop：纯内存解冻即可

        async def _run() -> None:
            try:
                import admin
                cfg = await admin._read_provider_config(self.provider_name)
                acc = next((a for a in cfg.get("accounts", [])
                            if isinstance(a, dict) and a.get("username") == username), None)
                if acc is None or acc.get("is_frozen") is not True:
                    return
                acc = dict(acc)
                acc["is_frozen"] = False
                await admin._persist_account(self.provider_name, acc)
                logger.info(f"[{self.provider_name}] 账号 {username} 解冻后已回写 DB is_frozen=False")
            except Exception:
                logger.exception(f"[{self.provider_name}] 账号 {username} 回写 is_frozen 失败")

        asyncio.create_task(_run())

    def clear_all_cooldowns(self) -> int:
        """批量清除本渠道下所有账号的冷却（内存 + Redis）。

        账号级 + 模型级冷却一并清除。返回 clearable 账号数（即使全部为 0 也会扫描 Redis）。
        Redis 端使用 SCAN+DEL，避免阻塞 Redis。
        """
        cleared = 0
        for client in self.clients:
            permanent = bool(client.is_frozen) and (
                (client._freeze_state.get("account") or {}).get("until") is None)
            client.unfreeze(kind="account")
            if permanent:
                self._persist_unfrozen_to_db(client.username)
            cleared += 1
        asyncio.create_task(RedisLimitBackend.clear_all_provider_cooldowns(self.provider_name))
        return cleared

    def clear_runtime_freeze_on_success(self, username: str, model_id: str | None = None) -> bool:
        """请求/测试/签到/同步成功后，自动解除该账号的冻结，让账号恢复正常。

        清理账号永久冻结状态 ``is_frozen``、账号级冷却、连续失败熔断，以及成功模型的
        模型级冷却；不触碰 ``disabled``（账号 switch 关闭），禁用不是冻结，也不会进入
        定时检测候选。

        成功即证明账号可达：账号级冷却或永久冻结存在时清整账号（含其所有模型级冷却）；
        仅模型级冷却时只清成功的这个模型，其余模型的冷却保留。

        **限额触线冻结不清**（category="limit"：rpm/rph/rpd/tpm/tph/tpd）：它是配额
        窗口而不是健康信号。触线那条请求本身「放行本次」，成功后又走到这里——若清掉就
        变成每条请求给自己解冻，限额失效（2026-11-23 RPD 183/100 实锤）。这类冻结只随
        窗口 TTL 自然到期，或由管理端手动解冻（clear_account_cooldown / clear_all_cooldowns
        不受此限制）。

        不带 ``model_id`` 的调用（签到 ok / 同步额度有余额 / 管理端动作）**顺带清模型级
        quota 冻结**：上游 1005/402 落的「账号×模型」永久额度冻结只存在于
        ``_freeze_state["models"]`` 桶，旧实现只查账号级桶与条件态桶——签到成功也解不动，
        额度恢复后模型永远冻死、请求又永远进不来（成功解冻触发不了）→ 死锁
        （2026-11-08 zcode 多套餐 / autoclaw 积分不足双实锤）。按 category=quota 精确匹配：
        普通规则冻结与临时冷却不由成功路径清（它们自己会到期，成功也不证明规则解除）。
        category 为空的存量条目按 reason 兜底识别（旧 Redis 值不存 category，重启回灌后
        只剩 reason 文本；「额度/quota」字样即额度语义，仅成功路径生效，影响面可控）。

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
        # 限额触线冻结（category="limit"：rpm/rph/rpd/tpm/tph/tpd）是**配额窗口**，
        # 不是账号健康信号：触线那条请求本来就「放行本次」，它的成功绝不说明窗口回退。
        # 若成功路径在此清它，等于每条触线请求都给自己解冻——限额形同虚设
        # （2026-11-23 实测 RPD 183/100 仍在放行）。limit 冻结只等窗口自然到期。
        account_entry = client._freeze_state.get("account") or {}
        account_is_limit = str(account_entry.get("category") or "") == "limit"
        account_frozen = bool(client.is_frozen) and not account_is_limit
        model_cooling = bool(model_id) and client.is_model_frozen(model_id)
        # 模型级 quota 冻结清点（仅不带 model_id 的成功路径）：逐个 unfreeze 并记录，
        # Redis 侧逐键清除 + 逐模型广播（其余实例按模型清镜像）。
        quota_model_cleared: list[str] = []
        if model_id is None:
            for mid, entry in list((client._freeze_state.get("models") or {}).items()):
                if entry.get("until") is not None and (entry.get("until") or 0) <= now:
                    continue  # 已到期（惰性等 frozen_model_ids 清，不在此动）
                category = str(entry.get("category") or "")
                reason = str(entry.get("reason") or "")
                # 免费额度（category="model_quota"）：订阅会员/换号才恢复，积分回正（签到/
                # 同步积分成功）**不解除**——否则积分同步一成功就把该模型冻结清掉、选路重新
                # 选中又 403（autoclaw GLM-5.3 实测 FREEZE↔CLEAR 抽搐）。只由手动解冻/模型
                # 删除清除。**排除在清冻循环之外**，显式守卫防 reason 关键词回归。
                if category == "model_quota":
                    continue
                if category != "quota" and (
                        category or ("额度" not in reason and "quota" not in reason.lower()
                                     and "积分" not in reason and "配额" not in reason)):
                    continue
                if client.unfreeze(kind="account_model", model_id=mid):
                    quota_model_cleared.append(mid)
        # 签到/请求成功只清 quota 条件态，不清 credential（refresh_token 可能仍死）
        quota_cond = getattr(client, "condition_kind", "") == "quota"
        if not (account_frozen or model_cooling or quota_cond or quota_model_cleared):
            return False
        # 清账号级冻结桶。连续失败/成功计数（评分信号）由 record_success 维护，不在此清。
        if account_frozen:
            client.unfreeze(kind="account")  # 含全部模型级（内存桶一并清）
            if account_entry.get("until") is None:
                # 永久冻结被成功路径解除：回写 DB is_frozen=False，防重启僵尸复活。
                self._persist_unfrozen_to_db(username)
        elif model_cooling:
            client.unfreeze(kind="account_model", model_id=model_id)
        # 条件态：quota 由「请求/签到成功」清（成功证明额度可用）；credential **不清**——
        # refresh_token 可能已死，只是 STS 窗口内聊天仍能成功，成功不代表凭证复活，
        # 只能由重新授权/探测成功另走 clear_credential_condition。
        if quota_cond:
            client.clear_condition("quota")
        # Redis 清除是 I/O，仅在有事件循环时调度（同步单测无 loop 时纯内存清除即可）。
        try:
            asyncio.get_running_loop()
            has_loop = True
        except RuntimeError:
            has_loop = False
        if account_frozen:
            # 整账号冻结过：账号已证明可达，Redis 侧账号级 + 全部模型级冻结键一并清除，并账号级广播。
            # 先删 Redis 再广播（_schedule_clear_and_broadcast）：顺序反了接收端回读会把状态装回来。
            if has_loop:
                # 请求成功只该清额度态：广播收窄到 quota，别把 credential 一起放掉。
                # （本地没 quota 条件时收到也是无操作，但能让其它实例的旧额度态收敛。）
                self._schedule_clear_and_broadcast(username, condition_kind="quota")
        else:
            if model_cooling:
                # 只有成功的这个模型被冻结：只清它，别的模型冻结保留。
                if has_loop:
                    self._schedule_clear_and_broadcast(username, model_id=model_id)
            for mid in quota_model_cleared:
                if has_loop:
                    self._schedule_clear_and_broadcast(username, model_id=mid)
            if quota_cond and not model_cooling and not quota_model_cleared and not account_is_limit:
                # 只清了额度条件态：Redis 兜底键一并清（category 不同，走账号级键）。
                # 账号仍被限额冻结时不清：两者共用同一个账号冷却 key，清掉会把
                # limit 冻结一起抹掉（本机内存 + 其它实例广播）。
                if has_loop:
                    self._schedule_clear_and_broadcast(username, condition_kind="quota")
        suffix = f" 模型 {model_id}" if (model_cooling and not account_frozen) else ""
        if quota_model_cleared:
            suffix += f" + 模型级额度冻结 {len(quota_model_cleared)} 个（{','.join(quota_model_cleared[:5])}）"
        what = "解冻/撤销额度条件态" if quota_cond else "自动解除冻结"
        logger.info(f"[{self.provider_name}] 账号 {username}{suffix} 请求成功，{what}")
        return True

    def clear_credential_condition(self, username: str) -> bool:
        """重新授权 / 探测成功后清除凭证失效条件态（唯一合法清点）。

        聊天/请求成功**不**走这里——refresh_token 死但 STS 窗口内聊天仍成功时，
        误清会导致账号在「凭证失效」与「可用」之间反复横跳。只有显式的凭证刷新/
        探测成功（重新网页授权、init_auth 自愈通过、check_auth 通过）才证明凭证真复活。
        """
        client = next((c for c in self.clients if c.username == username), None)
        if client is None:
            return False
        if not client.clear_condition("credential"):
            return False
        self._schedule_clear_and_broadcast(username, condition_kind="credential")
        logger.info(f"[{self.provider_name}] 账号 {username} 凭证失效条件态已清除（重新授权/探测成功）")
        return True

    def clear_quota_condition(self, username: str) -> bool:
        """刷新账号信息/同步额度发现**额度已恢复**时，清除额度耗尽条件态。

        与 clear_credential_condition 对称：额度耗尽同样是条件态（不会自己好），
        只能由「读到额度确实还有」的动作清除。请求成功走的是
        clear_runtime_freeze_on_success（含它），这里只服务于刷新/同步额度这两条
        显式读到额度读数的路径，且**不动** credential（刷新成功不代表凭证复活语义）。

        同时清该账号 category=quota 的模型级额度冻结：上游 402/1005 落的
        「账号×模型」永久额度冻结只在 _freeze_state['models'] 里，不清它的话
        账号条件态没了、模型仍然冻着，选路照样进不来（死锁，2026-11-08 实锤同类）。
        """
        client = next((c for c in self.clients if c.username == username), None)
        if client is None:
            return False
        changed = client.clear_condition("quota")
        now = time.time()
        cleared_models: list[str] = []
        for mid, entry in list((client._freeze_state.get("models") or {}).items()):
            if str(entry.get("category") or "") != "quota":
                continue
            until = entry.get("until")
            if until is not None and until <= now:
                continue
            if client.unfreeze(kind="account_model", model_id=mid):
                cleared_models.append(mid)
        if not changed and not cleared_models:
            return False
        # 先删 Redis 再广播：顺序反了，接收端回读会读到尚未删除的旧键，
        # 把刚清掉的「额度耗尽」又装回内存（签到成功后仍显示额度耗尽，2026-12-02 回归）。
        self._schedule_clear_and_broadcast(username, condition_kind="quota")
        for mid in cleared_models:
            self._schedule_clear_and_broadcast(username, model_id=mid)
        suffix = f" + 模型级额度冻结 {len(cleared_models)} 个" if cleared_models else ""
        logger.info(f"[{self.provider_name}] 账号 {username} 额度耗尽条件态已清除（刷新/同步额度读到仍有额度）{suffix}")
        return True

    def _broadcast_cooldown_cleared(self, username: str, model_id: str | None = None,
                                    condition_kind: str | None = None) -> None:
        """广播解冻事件，让其它实例同步清内存冷却（与 _freeze_account 的冻结广播对称）。

        ``condition_kind``：本次只清了哪一类条件态（quota/credential），接收端据此收窄，
        不让「签到清额度」顺带把别的实例上的凭证失效态一起放掉。
        """
        try:
            import runtime_sync
            extra = {"provider": self.provider_name, "username": username, "cleared": True}
            if model_id:
                extra["model_id"] = model_id
            # None = 未声明（旧事件，按整账号解冻处理）；"" = 明确声明「没动条件态」。
            if condition_kind is not None:
                extra["condition_kind"] = condition_kind
            asyncio.create_task(runtime_sync.publish(
                runtime_sync.EVENT_COOLDOWN,
                f"{self.provider_name}:{username}",
                extra=extra,
            ))
        except Exception:
            pass

    def _schedule_clear_and_broadcast(self, username: str, *, model_id: str | None = None,
                                      condition_kind: str | None = None) -> None:
        """先删 Redis 兜底键、再广播 cleared —— 顺序不能反。

        反了会留一个真实的复活窗口：DEL 与广播是两个独立任务，广播先到时另一端（含本
        进程自发自收）回读 Redis 会读到尚未删除的旧键，把刚清掉的「额度耗尽」重新装回
        内存；而 60s 对账（restore_runtime_state）口径是**只加不清**，一旦装回来就再也
        不会自己消失——「签到成功后账号仍显示额度耗尽」正是这条竞态（2026-12-02 回归）。
        """
        async def _run() -> None:
            try:
                if model_id is not None:
                    await RedisLimitBackend.clear_account_model_cooldown(
                        self.provider_name, username, model_id)
                else:
                    await RedisLimitBackend.clear_account_cooldown(self.provider_name, username)
            except Exception:
                pass  # Redis 清不掉也照常广播：内存侧已清，别让其它实例停在旧状态
            self._broadcast_cooldown_cleared(
                username, model_id=model_id, condition_kind=condition_kind)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.create_task(_run())

    def apply_channel_error(self, username: str, error, *, model_id: str | None = None) -> str:
        """语义异常统一收口（ChannelError 家族）：按异常类型改账号状态或声明不冻结。

        错误 → 账号状态的唯一入口。与 apply_freeze_policy 的区别：后者按状态码/响应头
        匹配渠道规则表（猜），本方法按异常**类型**决定动作（spec 明说）。

        返回:
        - "freeze"    : 已写账号状态（凭证失效/额度耗尽/临时冻结）
        - "no_freeze" : 异常声明不改状态（UpstreamTransient/RateLimited/InvalidRequest）
        - ""          : 非 ChannelError，未处理（调用方回落 apply_freeze_policy 老路径）

        冻结时长优先级（docs/channel-error-semantics-design.md §1）：
          ① 异常自带 freeze 参数 → 直接执行，**不经过渠道策略时长判断**（refresh_freeze_on_failure
             也不覆盖——供应商显式意图即终态）；
          ② 只给 kind → 查渠道 freeze_policy 的 error_kind 规则；
          ③ 都没有 → 用异常类默认（凭证失效/额度耗尽=无到期，临时冻结=60s）。
        """
        from providers.base import ChannelError, CredentialInvalid, QuotaExhausted, TemporaryFreeze
        if not isinstance(error, ChannelError) or not username:
            return ""
        freeze_hint = getattr(error, "freeze", None)
        reason = summarize_freeze_reason(str(error.detail or "")) or f"channel_error:{error.kind}"

        # 特殊处理类（UpstreamTransient/RateLimited/InvalidRequest）：freeze=False，不改状态。
        if freeze_hint is False:
            return "no_freeze"

        # ② 未显式给 freeze → 查渠道 error_kind 规则（管理端可覆盖默认时长/类别）
        if freeze_hint is None:
            matched = self._match_error_kind(error.kind)
            if matched is not None:
                action = freeze_rule_to_action(
                    matched.get("freeze_object", "account"),
                    matched.get("freeze_period", "seconds"),
                    matched.get("freeze_value", 60))
                # 规则配的是「账号状态」对象：命中后把账号置为规则指定的状态。
                if action.get("scope") == "account_state":
                    return self._apply_target_state(username, action.get("state") or "", reason)
                category = self._category_for_kind(error.kind)
                if action.get("disable"):
                    # 规则配的是「禁用」（停用账号/渠道）：不写冻结桶，走禁用路径。
                    scope = action.get("scope") or "account"
                    if scope not in ("account", "channel"):
                        return ""
                    self._apply_disable(scope, username, reason)
                    self._notify_freeze(scope, username, None, 0, reason, permanent=False, disabled=True)
                    return "freeze"
                seconds = None if action.get("permanent") else action.get("seconds", 60)
                if action.get("scope") == "account_model" and model_id:
                    # 规则要求只冻该账号的某个模型（账号级仍可用）。
                    return self._apply_model_state(username, model_id, seconds, reason, category)
                return self._apply_account_state(username, seconds, reason, category)
            # 规则表也没配 → ③ 用类默认
            category = self._category_for_kind(error.kind)
            default = {"credential": None, "quota": None, "temporary": 60}.get(category, 60)
            return self._apply_account_state(username, default, reason, category)

        # ① 显式 freeze：供应商指定即终态（不被渠道策略时长判断覆盖）
        seconds = freeze_hint.get("seconds")
        category = self._category_for_kind(error.kind)
        # 模型级冻结只在 **spec 显式声明** freeze.model_id 时启用（zcode 模型级额度等）。
        # 键一律用**系统模型 id**（调用方 main.py 传入的 routed_model）：选路过滤、
        # 预占过滤、prune 合法集、Redis 兜底键、管理端清理全是系统 id 口径。spec 的
        # freeze hint 带的是 stream_chat 收到的 upstream 名（渠道模型 id，另一套命名
        # 体系，非大小写差异），只认 hint 会让冻结在选路侧永远查不到、prune 当幽灵误删
        # （2026-11-04 ch-39/fgwsodok 两模型轮流 429 轮流被选中 18 次）。hint 仅在调用方
        # 没传 model_id 时兜底（如 admin 账号动作路径，无模型上下文）。
        # 账号级语义（CredentialInvalid/QuotaExhausted 未声明 model_id）绝不能因调用方
        # 带了 routed_model 就降级成「账号×模型」冻结——凭证失效会被写成无类别的模型级
        # 永久冻结，账号状态永远到不了「凭证失效」，其它模型还继续被选中撞墙
        # （atomcode 401 "Gitcode auth: token rejected" 2026-11-11 实测；同日回归测试
        # test_credential_error_is_collected_exactly_once 复现）。
        if freeze_hint.get("model_id"):
            # spec 可在 freeze hint 里显式指定 category（如 autoclaw 的 "model_quota"=
            # 免费额度：订阅才恢复、积分同步不清）；没指定就按异常类别兜底（zcode/atomcode
            # 等的 hint 只有 model_id+seconds，走 or 兜底不变，零波及）。
            hint_category = str(freeze_hint.get("category") or "").strip()
            return self._apply_model_state(username, model_id or freeze_hint.get("model_id"),
                                           seconds, reason,
                                           hint_category or category, respect_refresh=False)
        return self._apply_account_state(username, seconds, reason, category, respect_refresh=False)

    def _apply_model_state(self, username: str, model_id: str, seconds: int | None, reason: str,
                           category: str, *, respect_refresh: bool = True) -> str:
        """语义冻结落到「账号 × 模型」维度（账号级仍可选，具体模型被挡）。"""
        # category 必须随桶落库（quota 模型级冻结靠 category=quota 被成功路径清，
        # 见 clear_runtime_freeze_on_success）；漏传会把模型级语义冻结写成无类别普通冻结。
        changed = self._freeze_account_model(
            username, model_id, seconds, reason, category=category,
            refresh=True if not respect_refresh else None)
        if not changed:
            return "no_freeze"
        logger.warning(f"[{self.provider_name}] 账号 {username} 模型 {model_id} 语义冻结 "
                       f"category={category or 'normal'} seconds={seconds} 原因: {reason}")
        return "freeze"

    def _apply_account_state(self, username: str, seconds: int | None, reason: str,
                             category: str, *, respect_refresh: bool = True) -> str:
        """把语义异常的动作落到账号（内存 + Redis + 广播），类别决定落点。

        - ``credential`` / ``quota`` → **条件态**（``_condition`` 桶）：不会自己好，
          只有特定动作成功才清，绝不与时间冻结混桶。
        - 其它（``temporary`` / 规则表命中的时长）→ 时间冻结桶（``_freeze_account``）。

        respect_refresh=False（供应商显式指定时长）→ 强制 refresh=True 覆盖既有状态，
        即「终态，不被渠道失败刷新逻辑改」。
        """
        client = next((c for c in self.clients if c.username == username), None)
        if client is None:
            return ""
        if category in ("credential", "quota"):
            return self._apply_condition_state(client, category, reason)
        self._freeze_account(client, seconds, reason, category=category,
                             refresh=True if not respect_refresh else None)
        logger.warning(f"[{self.provider_name}] 账号 {username} 语义冻结 "
                       f"category={category or 'normal'} seconds={seconds} 原因: {reason}")
        return "freeze"

    def _apply_condition_state(self, client, kind: str, reason: str) -> str:
        """写条件态（credential/quota）：内存桶 + Redis 兜底 + 跨实例广播。

        Redis 沿用账号冷却 key（``category`` 字段承载条件类别），回灌端
        restore_cooldowns 按 category 分流回 ``_condition``——key 结构不变。
        """
        if not client.set_condition(kind, reason):
            return "freeze"   # 已同类同因：幂等，不重复广播
        try:
            asyncio.get_running_loop()
            asyncio.create_task(RedisLimitBackend.set_account_cooldown(
                self.provider_name, client.username, None, reason, kind))
        except RuntimeError:
            pass
        self._broadcast_cooldown(client.username, model_id=None, seconds=None,
                                 reason=reason, category=kind)
        # 条件态真变更（凭证失效/额度耗尽）→ 通知事件。幂等保证只在状态翻转那一次发，
        # 同类同因的反复请求不再重复通知。
        self._notify_condition_state(client.username, kind, reason)
        logger.warning(f"[{self.provider_name}] 账号 {client.username} 条件态 "
                       f"kind={kind} 原因: {reason}")
        return "freeze"

    def _notify_condition_state(self, username: str, kind: str, reason: str) -> None:
        """条件态（凭证失效/额度耗尽）→ 通知事件（best-effort，绝不影响主流程）。

        只在 ``set_condition`` 真变更时由 ``_apply_condition_state`` 调用，幂等保证下不刷屏。
        凭证失效=error（需人工重新授权）；额度耗尽=warning（等签到/刷新恢复）。
        标题/正文用渠道与账号的显示名（备注优先）；params 保持原值（身份键）。
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        provider_display = config.Config.provider_display_name(self.provider_name)
        account_display = config.Config.account_display_name(self.provider_name, username)
        if kind == "credential":
            event_type = "account.credential_invalid"
            severity = "error"
            title = f"供应商账号 {account_display} 凭证已失效"
            message = f"渠道 {provider_display} 供应商账号 {account_display} 凭证失效，需重新授权，原因: {reason}"
        elif kind == "quota":
            event_type = "account.quota_exhausted"
            severity = "warning"
            title = f"供应商账号 {account_display} 额度已用尽"
            message = f"渠道 {provider_display} 供应商账号 {account_display} 额度耗尽，等待签到/刷新恢复，原因: {reason}"
        else:
            return
        from user_platform.notify_core import emit_supplier_event_background
        emit_supplier_event_background(
            event_type,
            self.provider_name,
            params={
                "provider_name": self.provider_name,
                "account_username": username,
                "reason": reason,
            },
            severity=severity,
            kind="account",
            source="channel_error",
            title=title,
            message=message,
            dedupe_key=f"condition:{kind}:{self.provider_name}:{username}",
            # 24h 窗口：条件态（凭证失效/额度耗尽）不是「每次发生都值得看」的事件，
            # 是「该账号一直坏着」。体检/刷新每几小时把它清掉又置上，1h 窗口拦不住
            # 重发——用户删了通知又冒出来（2026-11-15 实测同账号攒 10 行）。
            # 同 key 24h 内合并为一行（occurrence_count 递增），恢复后下一轮失败才开新行。
            dedupe_window_seconds=86400,
        )

    @staticmethod
    def _category_for_kind(kind: str) -> str:
        """异常 kind → 状态类别（credential/quota 为条件态，temporary 为时间冻结）。"""
        return {
            "credential_invalid": "credential",
            "quota_exhausted": "quota",
            "temporary_freeze": "temporary",
        }.get(kind, "")

    def _match_error_kind(self, kind: str) -> dict | None:
        """查渠道 freeze_policy 里 condition="error_kind" 的规则。没有返回 None。"""
        return self._match_error_kind_from_policy(kind)

    def _match_error_kind_from_policy(self, kind: str) -> dict | None:
        try:
            policy = get_effective_provider_policy_sync(self.provider_name)
        except Exception:
            return None
        return match_freeze_rules(policy.get("freeze_policy"), error_kind=kind)

    def apply_freeze_policy(self, username: str, status_code: int | None = None, headers: dict | None = None, model_id: str | None = None, reason: str | None = None, exception: bool = False, error_code: str | None = None, body=None) -> str:
        """根据 freeze_policy 规则评估是否冻结该账号。

        body 是 condition="body"（响应体）规则的匹配上下文：上游响应体原文 / dict /
        候选 list。不传时响应体条件一律不命中——调用方在失败收口处必须把上游响应体带进来。

        返回值:
        - "freeze"    : 命中规则，已执行临时/永久冻结或禁用动作
        - "no_freeze" : 命中不冻结规则，跳过冻结
        - ""          : 未命中、规则未启用或动作非法
        """
        if not username:
            return ""
        # 冻结决策交给渠道领域对象（规则本就是渠道级）；池外/无渠道时兜底旧路径。
        channel = getattr(self, "channel", None)
        if channel is not None:
            matched = channel.match_freeze(status_code=status_code, headers=headers, exception=exception, error_code=error_code, body=body)
        else:
            try:
                policy = get_effective_provider_policy_sync(self.provider_name)
            except Exception:
                return ""
            matched = match_freeze_rules(policy.get("freeze_policy"), status_code=status_code, headers=headers, exception=exception, error_code=error_code, body=body)
        if not matched:
            return ""
        if matched["freeze_mode"] == "no_freeze":
            return "no_freeze"
        scope = matched["scope"]
        seconds = matched["seconds"]
        freeze_mode = matched["freeze_mode"]
        permanent = bool(matched.get("permanent"))
        disable = bool(matched.get("disable"))
        freeze_reason = summarize_freeze_reason(reason) or f"freeze_policy:{freeze_mode}"

        # 账号状态对象：命中后不冻结，而是把账号置为规则指定的目标状态（disabled/credential_invalid/…）。
        if scope == "account_state":
            return self._apply_target_state(username, matched.get("state") or "", freeze_reason)

        # 若是 model scope 但 model_id 缺失，降级到更宽的 scope（account_model→account，channel_model→channel）
        if scope == "channel_model" and not model_id:
            scope = "channel"
        if scope == "account_model" and not model_id:
            scope = "account"

        # 禁用（disabled）：账号 switch off / 渠道 enabled off。是禁用不是冻结，
        # 不写 TTL、不写 is_frozen，不被定时检测解冻（禁用账号永不进入检测候选）。
        if disable:
            if scope not in ("account", "channel"):
                logger.error(f"[{self.provider_name}] 禁用仅支持账号或渠道，收到 scope={scope}")
                return ""
            self._apply_disable(scope, username, freeze_reason)
            self._notify_freeze(scope, username, model_id, seconds, freeze_reason, permanent=False, disabled=True)
            return "freeze"

        # 永久冻结（permanent）：仅账号，置 is_frozen=True。是冻结，可被定时检测成功解冻
        # （clear_runtime_freeze_on_success 会清 is_frozen）。available_map 把 is_frozen 归入异常供探测。
        if permanent:
            if scope != "account":
                logger.error(f"[{self.provider_name}] 永久冻结仅支持账号，收到 scope={scope}")
                return ""
            self._apply_permanent_freeze(scope, username, freeze_reason)
            self._notify_freeze(scope, username, model_id, seconds, freeze_reason, permanent=True)
            return "freeze"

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

    def _apply_disable(self, scope: str, username: str | None, reason: str) -> None:
        """禁用账号或渠道并持久化；禁用不是冻结，不写 TTL / is_frozen。"""
        if scope == "channel":
            channel = getattr(self, "channel", None)
            if channel is not None:
                channel.enabled = False
            logger.warning(f"[{self.provider_name}] 渠道已禁用（enabled=False），原因: {reason}")
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return

            async def _persist_channel_disabled():
                try:
                    from admin import _read_provider_config, _write_provider_base
                    cfg = await _read_provider_config(self.provider_name)
                    cfg["enabled"] = False
                    await _write_provider_base(self.provider_name, cfg)
                except Exception:
                    logger.exception(f"[{self.provider_name}] 禁用渠道持久化失败")

            asyncio.create_task(_persist_channel_disabled())
            return

        if scope != "account":
            logger.error(f"[{self.provider_name}] 不支持对 {scope} 执行禁用")
            return
        client = next((c for c in self.clients if c.username == username), None)
        if client is None:
            return
        client.disabled = True
        client.disable_reason = "switch_off"
        logger.warning(f"[{self.provider_name}] 账号 {username} 已禁用（switch=False），原因: {reason}")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _persist_account_disabled():
            try:
                from admin import _persist_account, _read_provider_config
                cfg = await _read_provider_config(self.provider_name)
                acc = next((a for a in cfg.get("accounts", []) if a.get("username") == username), None)
                if acc is None:
                    logger.warning(f"[{self.provider_name}] 禁用账号 {username} 持久化失败：配置中找不到账号")
                    return
                acc["switch"] = False
                await _persist_account(self.provider_name, acc)
            except Exception:
                logger.exception(f"[{self.provider_name}] 禁用账号 {username} 持久化失败")

        asyncio.create_task(_persist_account_disabled())

    def _apply_permanent_freeze(self, scope: str, username: str | None, reason: str) -> None:
        """永久冻结账号：内存桶 until=None + Redis 无 TTL key 兜底 + 广播。不写 DB is_frozen。"""
        if scope != "account":
            logger.error(f"[{self.provider_name}] 永久冻结仅支持账号，收到 scope={scope}")
            return
        client = next((c for c in self.clients if c.username == username), None)
        if client is None:
            return
        # 永久冻结是冻结对象升级（临时→永久），不是周期刷新，不受「失败刷新冻结周期」限制。
        self._freeze_account(client, None, reason, refresh=True)
        logger.warning(f"[{self.provider_name}] 账号 {username} 已永久冻结，原因: {reason}")

    def _apply_target_state(self, username: str | None, target_state: str, reason: str) -> str:
        """冻结规则命中「账号状态」对象：把账号置为规则指定的目标状态。

        复用各状态既有的写入通道与恢复语义（状态机六态，AccountState 同源）：
        - disabled           → _apply_disable（switch=False 持久化，人工启用）
        - credential_invalid → 条件态 credential（重新授权/探测成功清）
        - quota_exhausted    → 条件态 quota（签到/请求成功清）
        - frozen             → 永久冻结（定时检测成功解冻）
        - available          → 强制可用：清冻结桶 + 清条件态（Redis 兜底一并清）
        checking 是体检瞬时态，不允许被规则强制写入。
        """
        target = str(target_state or "").strip().lower()
        if target not in ("disabled", "credential_invalid", "quota_exhausted", "frozen", "available"):
            logger.error(f"[{self.provider_name}] 账号状态规则目标非法: {target_state!r}")
            return ""
        client = next((c for c in self.clients if c.username == username), None)
        if client is None:
            return ""
        if target == "disabled":
            self._apply_disable("account", username, reason)
            self._notify_freeze("account", username, None, 0, reason, permanent=False, disabled=True)
            return "freeze"
        if target == "credential_invalid":
            return self._apply_condition_state(client, "credential", reason)
        if target == "quota_exhausted":
            return self._apply_condition_state(client, "quota", reason)
        if target == "frozen":
            self._apply_permanent_freeze("account", username, reason)
            self._notify_freeze("account", username, None, 0, reason, permanent=True)
            return "freeze"
        # available：强制恢复可用——清时间冻结（账号级含全部模型级）+ 清条件态 + Redis 兜底。
        # unfreeze 对未冻账号也返回 True（until=0 is not None），能不能清要先自查。
        had_models = bool(client.frozen_model_ids())
        if not (client.is_frozen or had_models or client.condition_kind):
            return "no_freeze"
        client.unfreeze(kind="account")
        client.clear_condition(None)
        self._schedule_clear_and_broadcast(username)
        logger.warning(f"[{self.provider_name}] 账号 {username} 已按规则强制置为可用，原因: {reason}")
        return "freeze"

    def _notify_freeze(self, scope: str, username: str, model_id: str | None,
                       seconds: int, reason: str, permanent: bool, disabled: bool = False) -> None:
        """冻结/禁用 → 通知中心 + 出站 outbox（best-effort，绝不影响主流程）。

        channel 级（整渠道/整渠道模型）= ``channel.frozen``；account 级 =
        ``account.frozen``。原先只通知渠道级以避刷屏，现改为统一通知，刷屏由
        订阅规则 + dedupe_key 控制（管理员只订阅关心的渠道/事件即可）。
        emit_notification_background 内部已 upsert_notification + 写 outbox，
        这里不再单独 upsert。

        标题/正文里的渠道与账号用显示名（备注优先，config.provider_display_name /
        account_display_name）；params 保留 provider_name / account_username 原值
        （身份键，订阅过滤与前端关联查询仍按 id 匹配）。
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        provider_display = config.Config.provider_display_name(self.provider_name)
        account_display = config.Config.account_display_name(self.provider_name, username)
        if scope.startswith("channel"):
            event_type = "channel.frozen"
            severity = "critical" if disabled else "error"
            if disabled:
                title = f"渠道 {provider_display} 已被禁用"
                message = f"渠道已停用，需人工启用，原因: {reason}"
            elif model_id:
                title = f"渠道 {provider_display} 模型 {model_id} 已被冻结"
                message = f"渠道所有账号模型 {model_id} 已冻结 {seconds} 秒，原因: {reason}"
            else:
                title = f"渠道 {provider_display} 已被冻结"
                message = f"渠道所有账号已冻结 {seconds} 秒，原因: {reason}"
        else:
            event_type = "account.frozen"
            severity = "warn"
            if model_id:
                title = f"供应商账号 {account_display} 模型 {model_id} 已被冻结"
                message = f"供应商账号 {account_display} 的模型 {model_id} 已冻结 {seconds} 秒，原因: {reason}"
            else:
                title = f"供应商账号 {account_display} 已被冻结"
                message = f"供应商账号 {account_display} 已冻结 {seconds} 秒，原因: {reason}"
        params = {
            "provider_name": self.provider_name,
            # 渠道级冻结影响本渠道全部账号，不能归因到恰好触发它的那一个账号，
            # 否则通知列表/订阅过滤会把整渠道停摆误读成单账号故障。
            "account_username": None if scope.startswith("channel") else username,
            "model_id": model_id or None,
            "scope": scope,
            "reason": reason,
            "seconds": seconds,
            "permanent": permanent,
            "disabled": disabled,
        }
        # dedupe 主体与归因保持同一口径：渠道级不含账号（否则同一次整渠道停摆会因
        # 触发它的账号不同而生成不同 key，去重失效、通知刷屏）；账号级才带账号名。
        subject = "" if scope.startswith("channel") else (username or "")
        dedupe_key = f"freeze:{self.provider_name}:{scope}:{subject}:{model_id or ''}"
        from user_platform.notify_core import emit_notification_background
        emit_notification_background(
            event_type,
            params=params,
            owner_type="platform",
            severity=severity,
            kind="account",
            source="freeze_policy",
            title=title,
            message=message,
            dedupe_key=dedupe_key,
            # 永久冻结/禁用是「持续态」：同账号 24h 内重复触发合并为一行（同条件态理由，
            # 见 _notify_condition_state）；临时冻结 300s 是瞬时事件，保持原窗口。
            dedupe_window_seconds=86400 if (permanent or disabled) else 300,
        )

    def _freeze_account(self, client, seconds: int | None, reason: str, *, refresh: bool | None = None,
                        category: str = "") -> bool:
        """冻结单账号：内存桶 + Redis 兜底 + pubsub 广播。seconds=None 永久冻结。

        refresh 缺省读取渠道「失败刷新冻结周期」；关时已冻结账号保留原 TTL，且不再写 Redis/广播。
        永久冻结等升级动作可显式传 refresh=True。
        category（credential/quota/temporary/""）随冻结落桶与 Redis，供 status 属性
        判账号状态（凭证失效/额度耗尽/临时冻结）；语义异常路径必带，规则表路径为空。
        """
        should_refresh = self.freeze_refresh_on_failure() if refresh is None else bool(refresh)
        changed = client.freeze(kind="account", seconds=seconds, reason=reason,
                                refresh=should_refresh, category=category)
        if not changed:
            return False
        # Redis 清除是 I/O，仅在有事件循环时调度（同步单测无 loop 时纯内存清除即可）。
        try:
            asyncio.get_running_loop()
            asyncio.create_task(RedisLimitBackend.set_account_cooldown(
                self.provider_name, client.username, seconds, reason, category))
        except RuntimeError:
            pass
        self._broadcast_cooldown(client.username, model_id=None, seconds=seconds, reason=reason,
                                 category=category)
        return True

    def _freeze_account_model(self, username: str, model_id: str, seconds: int | None, reason: str, *, refresh: bool | None = None, category: str = "") -> bool:
        """冻结账号+模型：内存桶 + Redis 兜底 + pubsub 广播。seconds=None 永久冻结。

        Redis SET 必须先于广播完成：接收端（含本实例自收自发）靠读 Redis 落桶，
        若广播先到、SET 未落地，会读到 None 而误清，导致月底冻结被重新选中。
        category（credential/quota/temporary/""）随冻结落桶与 Redis，语义异常路径必带。
        """
        client = next((c for c in self.clients if c.username == username), None)
        should_refresh = self.freeze_refresh_on_failure() if refresh is None else bool(refresh)
        if client is not None:
            changed = client.freeze(
                kind="account_model", model_id=model_id, seconds=seconds, reason=reason,
                refresh=should_refresh, category=category,
            )
            if not changed:
                return False
        # Redis 兜底是 I/O，仅在有事件循环时调度（同步单测无 loop 时纯内存清除即可）。
        try:
            asyncio.get_running_loop()
            asyncio.create_task(self._freeze_account_model_async(username, model_id, seconds, reason, category))
        except RuntimeError:
            pass
        return True

    async def _freeze_account_model_async(self, username: str, model_id: str, seconds: int | None, reason: str, category: str = "") -> None:
        """先写 Redis（权威），再广播；保证事件到达时 Redis 已有 key。"""
        try:
            # category 落 Redis value（JSON）：模型级 quota 冻结的恢复动作按类清，回灌后要能认出类别。
            await RedisLimitBackend.set_account_model_cooldown(
                self.provider_name, username, model_id, seconds, reason, category)
        except Exception:
            pass
        self._broadcast_cooldown(username, model_id=model_id, seconds=seconds, reason=reason,
                                 category=category)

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

    def _broadcast_cooldown(self, username: str, model_id: str | None, seconds: int | None, reason: str,
                            category: str = "") -> None:
        try:
            import runtime_sync
            # 接收端以 Redis 为权威、忽略此 until 字段；permanent(seconds=None) 时置 None，仅作信号。
            until = None if seconds is None else (time.time() + seconds)
            asyncio.get_running_loop()
        except Exception:
            return  # 无事件循环（同步单测）或 runtime_sync 不可用：跳过广播
        try:
            asyncio.create_task(runtime_sync.publish(
                runtime_sync.EVENT_COOLDOWN,
                f"{self.provider_name}:{username}",
                extra={"provider": self.provider_name, "username": username,
                       "model_id": model_id, "until": until, "reason": reason,
                       "category": category},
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
            # 凭证失效态跳过：init_auth 会拿死 refresh_token 换票，30s 超时才报错。
            # 直接置为 auth_ok=False、auth_error="认证已失效"即可。
            if getattr(c, "condition_kind", "") == "credential":
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "认证已失效，需人工更新凭据"
                logger.info(f"{self.provider_name} 账号 {c.username} 凭证失效，跳过初始化")
                await self._sync_auth_state(c)
                continue
            try:
                # 统一收口 recheck_auth：成功清 credential 条件态，ChannelError 收口写状态。
                # 异常在此接住（含 recheck_auth 内已收口后重抛的语义异常），
                # 只补通知与日志——账号状态改写在 recheck_auth 里已经做完。
                ok = await asyncio.wait_for(self.recheck_auth(c), timeout=30)
                if not ok and getattr(c.provider, "SUPPORTS_TOKEN_AUTO_REFRESH", False):
                    c.auth_error = "认证已过期，等待自动刷新"
                elif not ok:
                    c.auth_error = "认证已失效，需人工更新凭据"
            except asyncio.TimeoutError:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化超时"
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化超时")
                await self._sync_auth_state(c)
            except Exception as exc:  # noqa: BLE001 - 单账号失败不阻断整轮体检
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化失败"
                await self._sync_auth_state(c)
                # recheck_auth 内部已对 ChannelError 收口写状态，这里不再重复调；
                # 非 ChannelError（网络/超时）只写 auth_ok，不改账号状态（防误冻）。
                # 通知走统一事件域：是否进通知中心/webhook 由订阅配置决定，
                # 这里只负责产生事件，绝不直接写 notifications 表。
                from user_platform.notify_core import emit_notification_background
                emit_notification_background(
                    "account.init_failed",
                    params={
                        "provider_name": self.provider_name,
                        "account_username": c.username,
                        "upstream": c.provider.PROVIDER_NAME,
                    },
                    owner_type="platform",
                    severity="error",
                    kind="account",
                    source="account_init",
                    title=f"{c.provider.PROVIDER_NAME}渠道 {config.Config.provider_display_name(self.provider_name)} 供应商账号初始化失败",
                    message=f"供应商账号 {config.Config.account_display_name(self.provider_name, c.username)} 初始化失败",
                    detail=traceback.format_exc(),
                    dedupe_key=f"account_init:{self.provider_name}:{c.username}",
                    dedupe_window_seconds=300,
                )
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化失败: {traceback.format_exc()}")
            if use_invitation_interval:
                await asyncio.sleep(c.provider.invitation_interval)

    def _apply_channel_error_from_exception(self, client, exc: Exception) -> None:
        """把探测/初始化阶段抛出的 ChannelError 喂进统一收口（探测与请求同权）。
        非 ChannelError 一律忽略，保持现有「只写 auth_ok」行为。"""
        from providers.base import ChannelError
        if not isinstance(exc, ChannelError):
            return
        try:
            self.apply_channel_error(client.username, exc)
        except Exception:  # noqa: BLE001 - 收口失败不能阻断体检循环
            logger.warning(f"[{self.provider_name}] 探测异常收口失败: {exc}")

    async def _probe_account_auth(self, client) -> bool:
        """定时体检的**纯探针**：只回答「这个账号现在还活着吗」，绝不换票、绝不写状态。

        探针选择按 spec 的钩子表（``_spec_hooks``）判存在性，不看方法在不在——代码渠道
        适配器恒挂 ``check_auth``/``health_check``（always 型绑定，未声明时回落
        CustomProvider 实现），按 ``is not BaseProvider.xxx`` 比对会把「回落桩」误读成
        「spec 声明了探针」。次序：
        1. spec 声明 ``check_auth`` → 用它（各家约定为轻量登录态判定，多数只看本地凭据）；
        2. spec 声明 ``health_check`` → 用它；
        3. 两个都没声明（含内置/配置驱动渠道）→ ``is_init()`` 本地判定凭据是否齐备。

        旧语义走的是 ``recheck_auth → init_auth(is_check=True)``：spec 普遍把 init_auth 实现成
        「探测 + 临期自愈」，于是体检循环成了第二个换票入口，与 refresh_token 任务并发烧
        单次有效 refresh_token。自愈职责已整体迁到 refresh_token 任务（admin 按账号状态派发），
        这里只读。显式（重新）认证入口仍然走 recheck_auth —— 那是唯一允许换票的探测路径。
        """
        provider = client.provider
        hooks = getattr(type(provider), "_spec_hooks", None) or {}
        if "check_auth" in hooks:
            return bool(await provider.check_auth())
        if "health_check" in hooks:
            return bool(await provider.health_check())
        return bool(provider.is_init())

    async def recheck_auth(self, client, *, is_check: bool = True) -> bool:
        """账号认证重跑的**唯一收口**：手动「重新认证账号」按钮 / 定时体检 / 选路按需
        init / 保存后拉模型顺带 init，全部走这里，不再各自散调 ``init_auth``。

        三件事一次做完（漏一件就是事故）：
        1. **成功** → 写 auth_ok=True，并清 credential 条件态（「凭证失效」翻回正常）。
           重新授权保存后点此按钮、定时自愈换出新 token，状态必须当场翻回来——之前
           成功路径不清桶，账号卡在「凭证失效·需重新授权」翻不了身。
           只清 credential，**不碰冻结桶 / quota 条件态**（冻结是时间问题，签到/请求成功才解）。
        2. **ChannelError 语义异常**（CredentialInvalid 等）→ 写 auth_ok=False 并
           ``apply_channel_error`` 收口写账号状态，不再「只记 auth_ok、死号照样被选中白撞」。
        3. **非语义异常**（网络/5xx/超时）→ 只写 auth_ok=False，不改账号状态（防误冻）。
        """
        username = getattr(client, "username", "")
        # 跨进程互斥：init_auth 对部分 spec 是「探测 + 临期自愈」（会换票），与手动/定时
        # 刷新共用同一把账号锁，避免两个进程同时消耗单次 refresh_token（烧号）。
        from providers.dist_lock import acquire_account_lock, release_account_lock

        lock = await acquire_account_lock(self.provider_name, username, ttl=120.0, wait=5.0)
        if lock is None:
            # 另一进程正在换票：回读它写回的认证结论，不重复打上游。
            state = None
            try:
                from limits.backend import RedisLimitBackend

                state = await RedisLimitBackend.get_account_auth_state(self.provider_name, username)
            except Exception:  # noqa: BLE001 — 读不到就按当前内存态
                state = None
            if isinstance(state, dict):
                client.auth_ok = bool(state.get("ok"))
                client.auth_error = str(state.get("error") or "")
                client.auth_checked_at = float(state.get("checked_at") or time.time())
                return client.auth_ok
            logger.info(f"[{self.provider_name}] {username} 认证跳过：另一进程正在换票")
            # 结论未知时不谎报失败：沿用当前内存态（None = 尚未检查过，按通过处理，
            # 交给下一轮体检/请求失败兜底），避免把「别人正在刷」误标成「认证失效」。
            current = getattr(client, "auth_ok", None)
            return True if current is None else bool(current)
        try:
            return await self._recheck_auth_locked(client, is_check)
        finally:
            await release_account_lock(lock)

    async def _recheck_auth_locked(self, client, is_check: bool) -> bool:
        """``recheck_auth`` 持锁后的探测体（拆出来只为保证锁一定释放）。"""
        username = getattr(client, "username", "")
        try:
            ok = bool(await client.provider.init_auth(is_check))
        except Exception as exc:  # noqa: BLE001 - 语义异常收口，其余只写 auth_ok
            client.auth_ok = False
            client.auth_checked_at = time.time()
            client.auth_error = f"初始化失败: {type(exc).__name__}: {str(getattr(exc, 'detail', exc))[:200]}"
            self._apply_channel_error_from_exception(client, exc)
            await self._sync_auth_state(client)
            raise
        client.auth_ok = ok
        client.auth_checked_at = time.time()
        if ok:
            client.auth_error = ""
            # init_auth 成功 = 凭证真活了：清 credential 条件态（不清冻结/quota）。
            self.clear_credential_condition(username)
        else:
            client.auth_error = "初始化返回失败"
        await self._sync_auth_state(client)
        return ok

    async def _sync_auth_state(self, client) -> None:
        """把某账号的认证结果落 Redis 并广播，供其他进程（gateway/main）回灌。

        认证结果只在执行认证的进程内存里（scheduler 的 init/体检），不同步则
        gateway/main 永远看到「未检查」。**所有**改 auth_ok/auth_error 的路径都要调这里
        （init_all / recheck_auth / check_account 的每个分支）。
        """
        username = getattr(client, "username", "")
        if not username:
            return
        try:
            await RedisLimitBackend.set_account_auth_state(
                self.provider_name, username,
                ok=client.auth_ok, error=client.auth_error or "",
                checked_at=client.auth_checked_at,
            )
            self._broadcast_auth_state(username)
        except Exception:  # noqa: BLE001 — 同步失败不影响认证本身
            logger.debug(f"[{self.provider_name}] auth 状态同步失败 username={username}")

    def _broadcast_auth_state(self, username: str) -> None:
        """广播认证结果变化：其他进程收到 cooldown 事件后会从 Redis 回灌 auth 状态。"""
        try:
            import runtime_sync
            asyncio.create_task(runtime_sync.publish(
                runtime_sync.EVENT_COOLDOWN,
                f"{self.provider_name}:{username}",
                extra={"provider": self.provider_name, "username": username},
            ))
        except Exception:
            pass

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
            # 凭证失效态跳过：定时体检不会让死 refresh_token 复活，probe 反而拿死 token
            # 撞上游（CodeArts 单次 refresh_token / zcode 账号级风控下白烧）。状态机已
            # 锁死「凭证失效=等重新授权」，恢复只能走手动「重新认证」/重新授权保存，
            # 那两条路径不经过这里（走 recheck_auth 的 force 入口或 init 端点）。
            # force=True（管理员手动检查）不跳过——留给运维一个显式诊断出口。
            if not force and getattr(c, "condition_kind", "") == "credential":
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "认证已失效，需人工更新凭据"
                logger.info(f"{self.provider_name} 账号 {c.username} 凭证失效，定时体检跳过")
                await self._sync_auth_state(c)
                continue
            try:
                supports_auto_refresh = bool(getattr(c.provider, "SUPPORTS_TOKEN_AUTO_REFRESH", False))
                if supports_auto_refresh:
                    # 定时体检是**纯探测**：只判登录态，绝不换票。旧语义（可自愈渠道体检走
                    # recheck_auth → init_auth(is_check=True)，spec 把 init_auth 实现成
                    # 「探测+自愈」）已退役——单次有效 refresh_token 的实网教训：体检探一次
                    # 就烧一张票，多路并发还会重复消费未轮换完的票。token 换新统一收敛到
                    # refresh_token 任务（admin 调度器按账号状态派发），体检只读。
                    # 探测次序：spec 的 check_auth 钩子 → spec 的 health_check 钩子 →
                    # is_init() 本地判定。适配器恒挂 check_auth/health_check（always 型绑定），
                    # 所以「钩子存在」不等于「spec 声明了」——按 BaseProvider/CustomProvider
                    # 的原语比对会误判，这里直接按 spec 钩子表判定，没声明才落 is_init。
                    is_auth = await self._probe_account_auth(c)
                elif c.provider.is_init():
                    # jiekou/xiaomi/puter/cloudflare 等人工凭据渠道只验证，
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
                await self._sync_auth_state(c)
                if is_auth is False:
                    is_not_auth_list.setdefault(c.provider.PROVIDER_NAME, []).append(c.provider.username)
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = traceback.format_exc()
                logger.error(f"{self.provider_name} 账号 {c.username} 校验过期报错: {traceback.format_exc()}")
                # 探测与真请求同权：spec 抛语义异常（CredentialInvalid/QuotaExhausted/
                # TemporaryFreeze）同样改账号状态，不再「体检失败只写 auth_ok、账号照样
                # 被选中白撞」。init_all 早已收口，check_account 这条路径补齐。
                self._apply_channel_error_from_exception(c, sys.exc_info()[1])
                await self._sync_auth_state(c)
            await asyncio.sleep(random.uniform(2, 5))
        for provider_name, not_auth_user_list in is_not_auth_list.items():
            if len(not_auth_user_list) > 0:
                # 显示名：渠道/账号按备注优先（读内存快照）。这里的 key 是 spec 的
                # PROVIDER_NAME（历史口径，params/dedupe 沿用），显示统一按本池
                # 渠道（self.provider_name）取备注，避免按 spec 名查不到配置。
                display_accounts = [
                    config.Config.account_display_name(self.provider_name, u) for u in not_auth_user_list
                ]
                message = f"渠道： {config.Config.provider_display_name(self.provider_name)}, 这些供应商账号({','.join(display_accounts)})已经退登，请检查原因"
                from user_platform.notify_core import emit_notification
                await emit_notification(
                    "account.logged_out",
                    params={
                        "provider_name": provider_name,
                        "account_usernames": list(not_auth_user_list),
                        "usernames": list(not_auth_user_list),
                    },
                    owner_type="platform",
                    severity="warn",
                    kind="account",
                    source="account_check",
                    title="模型平台账号检查异常",
                    message=message,
                    dedupe_key=f"account_check:{provider_name}",
                    dedupe_window_seconds=300,
                )


# 上游模型条目里的「窗口数据」字段别名 → 平台字段名。各家命名不统一：OpenAI 兼容渠道
# 把窗口放在模型条目顶层（context_length / max_input_tokens），代码渠道多塞在自建的
# metadata 里（context_window / max_tokens）。别名清单与
# server/model_metadata_auto_import.py 的 _CHANNEL_FIELD_ALIASES、前端 ModelMetadata
# 的 normalizeUpstreamItem 同口径，改一处要同步改三处。
_WINDOW_CONTEXT_KEYS = (
    "max_context_tokens", "context_length", "context_window",
    "context_window_tokens", "input_token_limit", "max_input_tokens",
)
_WINDOW_OUTPUT_KEYS = (
    "max_tokens", "max_output_tokens", "output_limit",
    "output_token_limit", "max_completion_tokens",
)


class ModelClientPool:
    """模型客户端池 - 一个模型可有多个提供商"""

    _provider_pools: dict[str, ProviderPool] = {}
    # 请求面角色（LLM 网关独立进程）：initialize(start_loops=False,
    # online_auth_init=False) 时置 True。运行期禁止一切「主动打上游维护状态」
    # 的旁路（账号热加载后 recheck_auth + refresh_models、上游模型拉取）——
    # 状态归主服务/定时面维护，请求面只读库内快照 + 被动接受流量。
    _request_plane: bool = False
    _models: list[dict] = []
    _models_by_id: dict[str, dict] = {}
    # 模型路由已下沉为各渠道 Channel.models 属性（内存真相源，请求分发时扫描）；
    # 全局 _model_routes/_model_providers/_model_upstream_map 已删除。
    _models_dirty: bool = False  # /v1/models 缓存脏标记：模型/元数据/分组变更时置脏，GET 时惰性重建
    _models_requested_generation: int = 0
    _models_built_generation: int = -1
    _models_rebuild_lock = asyncio.Lock()
    # 模型 TPM 固定窗口触线镜像：(provider, model) -> 到期时间戳。选路只读内存，Redis 仅在 token 回写时累加。
    _model_tpm_cooldowns: dict[str, float] = {}
    _model_rr_index: dict[str, int] = {}  # model_id -> 轮询索引
    # 定时同步删行时的「手填配置墓碑」：provider -> {upstream_model_id: (删除时间戳, 用户非下划线 extra_config, 删除时的 model_id)}。
    # 一轮即删（见 refresh_models）意味着一次瞬时下线/规则改版就会删行，手填配置只能靠墓碑
    # 在模型回来走 to_add 时复活（防「账号轮询抖动 → 删行 → 回来重建」把管理员手填的
    # max_context_tokens 等永久抹掉，也分手改名冲回规则名）。
    # 带 TTL：真·永久下线的墓碑到期清掉，不无限堆积。
    _model_sync_deleted_extra: dict[str, dict[str, tuple[float, dict, str]]] = {}
    MODEL_SYNC_TOMBSTONE_TTL_SECONDS = 7 * 24 * 3600  # 墓碑保留 7 天：模型 7 天内回来就复活配置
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
    VOLUME_ERROR_FLOOR = 0.4                                      # volume_error_factor 封底，避免完全饿死
    # Channel-level frequency penalty (exponential): 3 分钟内该渠道命中越多, factor 越低
    PROVIDER_PICK_THRESHOLD = 5     # 达到此值开始降权（第 5 次 0.55、第 6 次 0.30、第 8 次触底）
    PROVIDER_PICK_DECAY_BASE = 0.55 # 指数降权底数：(0.55)^(n-5+1)
    PROVIDER_PICK_FLOOR = 0.10      # 渠道级因子封底，避免完全饿死
    # 渠道级错误率的时间衰减半衰期：渠道不再被选中时 error_rate 不会自己变好，
    # 按空闲时长指数衰减，避免「一次坏账永久背锅」。300s 半衰期 ≈ 5 分钟减半。
    CHANNEL_ERROR_DECAY_HALF_LIFE_SECONDS = 300.0
    # 单次 attempt 内选择-预占循环的总时限与退避：防高并发下对 Redis 的热循环打点。
    # deadline 是「整个挑选过程」的纯兜底刹车（不是单个账号的上限——单个账号的放弃由
    # limits.manager 的 ROUTING_RESERVE_REDIS_TIMEOUT_SECONDS 管，超时即跳过换下一个）。
    # 设得足够高，正常流量永远碰不到（每次预占几毫秒）；只有真出 bug/死循环才拦住。
    # 到点即停止本轮（返回 None，交由上层切下一 attempt/组）；backoff 只在 reserve
    # 失败后、下一次 select 前生效，指数增长带上限，测试模式（is_test）跳过以免拖慢。
    SELECTION_DEADLINE_MS = 10000   # 整轮选择-预占总兜底时限（毫秒）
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
    CONSECUTIVE_DECAY_INTELLIGENT = 0.9   # intelligent: error_score *= 0.9^n
    CONSECUTIVE_DECAY_FAST = 0.85         # fast_intelligent: 对失败更不宽容
    # Daily reliability factor（Redis 日级成功/失败计数，跨重启）
    RELIABILITY_MIN_SAMPLES = 5           # 当天样本不足此值返回中性 1.0，不压新账号
    RELIABILITY_FLOOR = 0.4               # 可靠性下限，避免单候选被完全饿死
    # 账号初始化并发护栏：启动窗口内主池 min_size 预连 + Tortoise 池已占住大量
    # PG 连接，全渠道 init_all 无界并发会在同一窗口叠加上游 HTTP 与失败通知的
    # outbox 写库，把共享 PG 的 max_connections 顶满（TooManyConnections）。
    # 渠道内部账号本就串行（init_all 逐账号 await），跨渠道限 6 只拉平启动波形。
    POOL_INIT_CONCURRENCY = 6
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
    # 会话→账号硬绑定（session_pin）：给「上游把一段对话钉死在一个账号」的渠道用。
    # 这类渠道（如 free-pi）同一段对话续写到别的账号会被上游判成「共享/轮换账号」并拒绝，
    # 且拒绝方式可能是 200 + 一句正文，错误映射层根本看不到。软亲和（×1.3、10 分钟）挡不住
    # 这种漂移，只能用硬过滤：钉住后该会话只允许走钉住的账号，账号不可用就明确报错，不换号。
    SESSION_PIN_TTL = 24 * 3600   # 钉住的有效期（会话级，长于单次对话的常见跨度）
    SESSION_PIN_SKIP_REASON = "session_pinned_account_unavailable"
    # 会话→线路记忆（渠道+账号+模型）：记住这段会话走过哪条线路，后续请求优先复用，
    # 拿上游 prompt cache 的命中收益。硬钉（100%）只由该渠道 spec 的
    # allow_session_sticky_route(p, body) 返回值决定；其余情况只做软升权
    # （SESSION_ROUTE_FACTOR）。线路不在候选里即视为不可用并解钉重选，
    # 与 session_pin（不可用就报错、不换号）相反。
    SESSION_ROUTE_TTL = 24 * 3600
    SESSION_ROUTE_FACTOR = 2.0
    SESSION_ROUTE_UNAVAILABLE_SWITCH = "session_route_unavailable_switched"
    # 记录会话线路的异步写任务引用（防 GC 提前回收；完成后自行丢弃）。
    _session_route_tasks: set = set()
    SESSION_FAILURE_TTL = 300    # 全局失败计数 5 分钟内有效
    # 全平台单一失败计数器：所有请求（不分渠道/账号/客户端 api key/session）共用一个计数。
    # 任一请求报错 +1，任一请求成功清零。达 GLOBAL_FAILURE_TRIGGER 即进入"避险"模式：
    # 评分改为按各渠道近期成功率加权，把流量导向成功率高的渠道。
    GLOBAL_FAILURE_TRIGGER = 2   # 全局连续报错达此值即避险
    GLOBAL_STRESS_FLOOR = 0.2    # 避险时低成功率渠道的降权地板，避免完全饿死
    GLOBAL_STRESS_NO_DATA_SUCCESS = 0.7  # 无渠道样本不当成 100% 成功，给中性基线
    _GLOBAL_FAILURE_BUCKET = "__global__"
    # 连续成功让权：成功 streak 超过 grace 后指数衰减让权，失败即清零。
    # 与连续失败衰减对称，避免流量长期粘在同一个持续成功的账号上。
    # 空闲回落：streak 每空闲 FailureWindow.SUCCESS_IDLE_DECAY_SECONDS 减 1，
    # 让被让权后不再被选中的健康账号能自行恢复（否则是单向棘轮）。
    CONSECUTIVE_SUCCESS_GRACE = 6    # 连续成功 ≤ 此值不让权
    CONSECUTIVE_SUCCESS_DECAY = 0.9  # 每超 1 次 ×0.9
    CONSECUTIVE_SUCCESS_FLOOR = 0.6  # 让权地板，避免完全饿死（与频率地板一致）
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
    # 输入窗口亲和（input_window_factor）：小输入请求优先选「输入窗口小」的模型+渠道，
    # 把 1M 这类超大窗口留给真正需要长上下文的大请求，提升小请求侧的渠道周转。
    # 仅当预估输入 < INPUT_WINDOW_SMALL_THRESHOLD 才生效；窗口越小加成越高，
    # 达到 INPUT_WINDOW_REFERENCE（1M，视为超大窗口）时回到中性 1.0；加成封顶 INPUT_WINDOW_BOOST_MAX。
    # 窗口未知（<=0，渠道行与模型元数据都没声明）→ 中性 1.0，绝不臆测。
    INPUT_WINDOW_SMALL_THRESHOLD = 512
    INPUT_WINDOW_REFERENCE = 1048576  # 1M：>= 此值视为超大窗口，不享受小窗口加成
    INPUT_WINDOW_BOOST_MAX = 0.25
    # session_id -> {account_key, last_success_ts, model}
    _session_affinity: dict[str, dict] = {}
    # session_id -> {provider_name, username, last_success_ts}
    # 与 _session_affinity 分开存：亲和是「倾向」，pin 是「只准」，语义不同，TTL 也不同。
    _session_pin: dict[str, dict] = {}
    # 最近一次智能评分「全部候选 0 分」的原因分布（cause -> 候选数）。
    # 只用于把 429 detail 从「选择策略未返回候选 x1」变成「评分为0：日额度已为 0 xN」，
    # 让「账号明明在却报无可用」可诊断——不参与任何判定。
    _last_zero_score_causes: dict[str, int] = {}
    # session_id -> {account_key -> {count, last_ts}}
    # 全平台单一失败计数器：key 永远是 _GLOBAL_FAILURE_BUCKET（不区分渠道/账号/客户端/session）
    _session_failures: dict[str, dict[str, dict]] = {}
    # upstream_model_id -> {account_key, last_success_ts}（全局同模型亲和，跨 session）
    _upstream_model_affinity: dict[str, dict] = {}
    # account_key -> list[{ts, success, duration_ms}]（短期窗口成功/失败/耗时）
    _short_term_outcomes: dict[str, list[dict]] = {}
    _lock = asyncio.Lock()
    _rr_lock = asyncio.Lock()
    _account_init_task: Optional[asyncio.Task] = None
    # 启动期账号加载完成信号：restore_cooldowns（冻结回灌）+ init_all（体检 auth_ok）
    # 跑完后置位。定时检测/认证体检两个 loop 首轮前等它，避免读到 auth_ok 仍为 None、
    # 冻结态尚未回灌的半成品状态（会把「尚未体检」误判成异常账号去探测）。
    # 无论初始化成功还是失败都会置位（见 _initialize_builtin_pools 的 finally），
    # 所以不会把 loop 永久挂死；启动流程本身不等它，不影响服务可用时间。
    # 默认置位：只有 initialize() 会 clear（那才是「初始化确实在进行中」的唯一时刻）。
    # 这样不经 initialize() 直接驱动 loop 的调用方（单测）不会被门禁挂住。
    _account_init_done: asyncio.Event = asyncio.Event()
    _account_init_done.set()
    _refresh_task: Optional[asyncio.Task] = None
    _check_task: Optional[asyncio.Task] = None
    _scheduled_test_task: Optional[asyncio.Task] = None
    # 各渠道「上一次健康检查（体检）到点触发」的时间戳（Unix 秒），与 check_account_loop
    # 的 last_check 同步更新；只读内存快照，供任务注册表显示 last_run_at，重启即清。
    _last_health_check_at: dict[str, float] = {}
    # 各渠道「上一次定时检测触发」的时间戳（Unix 秒），与 scheduled_test_loop 的 last_run 同步更新；
    # 只读内存快照，供管理端渠道详情展示，服务重启即清零（与 last_run 同生命周期，非持久化审计数据）。
    _last_scheduled_test_triggered_at: dict[str, float] = {}
    # scheduled_test_loop 的检测队列与在途集合：提升为类属性，供 trigger_scheduled_test_now
    # 手动入队复用同一消费者池；仅在 loop 启动时实例化，未就绪时手动触发返回 (-1, None)。
    _scheduled_test_queue: Optional[asyncio.Queue] = None
    _scheduled_test_pending: Optional[set] = None
    # 单账号单轮定时检测最多探测的被冻模型数（按最快到期升序取前 N）。
    PROBE_MAX_FROZEN_MODELS: int = 5
    _clean_response_task: Optional[asyncio.Task] = None
    # 上一次定时清理的时间戳（time.time()）。只在内存：进程重启归零，于是启动后
    # 首轮必然到点补做一次，停机期间攒下的过期行不会被漏掉。
    _last_response_clean_at: float = 0.0
    # 最后一次 ClickHouse payload 清理的时间戳：PG 行清理按 interval 走，但边界月
    # mutation 会重写 part，实际按 PAYLOAD_CLEANUP_MIN_INTERVAL_SECONDS 节流。
    _last_payload_clean_at: float = 0.0
    _hourly_stats_task: Optional[asyncio.Task] = None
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
    def _public_model_id(cls, provider_name: str, model_id: str) -> str:
        """上游模型 ID → 对外 model_id：切 "/" 前缀，再套渠道的 model_id 改写规则。

        纯函数式的「改写后应该叫什么」，不关心库里现状——落库与否由
        _resolve_target_model_id 判定。渠道对象拿不到时退化为只切前缀，
        保持无配置时的既有行为。
        """
        pool = cls.get_provider_pool(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        if channel is not None:
            return channel.public_model_id(model_id)
        return strip_model_owner_prefix(model_id)

    @classmethod
    def _channel_has_rewrite_rules(cls, provider_name: str) -> bool:
        """本渠道是否配了生效中的改写/过滤规则；拿不到渠道对象时按「没配」处理。

        倍率过滤规则也算「配了规则」——自动更新要按它过滤，不能视同没配置。
        """
        pool = cls.get_provider_pool(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        return bool(channel is not None and channel.has_model_id_rewrite_rules())

    @classmethod
    def _is_regex_hit(cls, provider_name: str, raw_model_id: str, cost_multiplier: float | None = None) -> bool:
        """规则是否命中了这个模型——命中即该模型保留（定时同步的过滤条件）。

        唯一判定入口是渠道的 matches_filter_rules（channel.model_matches_filter_rules）：
        过滤条目之间是**或**——改名规则匹配到、只搜索规则命中全量名、倍率规则满足
        比较，任一条命中即保留。倍率也是普通过滤条目，与名称规则平等参与「或」；
        「且」只存在于模版内部（引用模版 = 模版内全部规则都命中才算这条命中）。

        倍率值为 None（上游没声明）时不命中任何倍率条目（严格过滤，不臆造 1.0）。

        这是**内部判定**，不再作为字段发给前端——前端按「勾选过滤与否」二选一显示
        model_id / regex_model_id 即可。
        """
        pool = cls.get_provider_pool(provider_name)
        channel = getattr(pool, "channel", None) if pool else None
        if channel is None:
            # 拿不到渠道对象时无规则可判，按「没命中」处理（与旧口径一致）。
            return False
        return channel.matches_filter_rules(raw_model_id, cost_multiplier)

    @staticmethod
    def _display_info_from_row(row: dict) -> dict:
        """取上游模型行里 spec 声明的「其他信息」展示键（_ 前缀标量，如 _model_desc）。

        下划线前缀 = 展示专用快照：落进 extra_config 后不会进 apply_extra_config_overrides
        的出站注入（出站侧跳过 _ 前缀），只给管理端「其他信息」列渲染。

        **_cost_multiplier 不在这里返回**：倍率已提升为 provider_models.cost_multiplier
        独立列（见 _cost_multiplier_from_row），落库走列不走 extra_config，避免重拉上游
        时被 mergeUpstreamInfoIntoExtra 整组覆盖掉手填值。
        """
        return {
            k: v for k, v in row.items()
            if isinstance(k, str) and k.startswith("_")
            and k != "_cost_multiplier"
            and isinstance(v, (str, int, float, bool))
        }

    @staticmethod
    def _cost_multiplier_from_row(row: dict) -> float | None:
        """从上游模型行抽积分倍率（独立列 cost_multiplier 的取值口径）。

        spec 先不改：仍在模型条目顶层带 ``_cost_multiplier`` 下划线键（loomy/codebuddy/
        codearts 都是 spec 自己抠出来的数值）。这里把它提成为独立字段，落库进
        provider_models.cost_multiplier 列，不再塞 extra_config。OpenAI 兼容渠道若在
        raw 里带驼峰 costMultiplier 也兜底认一下。取值顺序：行顶层 _cost_multiplier →
        行顶层 cost_multiplier → raw.costMultiplier。只认有限数值；bool 不算（True==1）。
        """
        raw = row.get("raw") if isinstance(row.get("raw"), dict) else None
        for value in (
            row.get("_cost_multiplier"),
            row.get("cost_multiplier"),
            raw.get("costMultiplier") if raw else None,
        ):
            if value is None or isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                text = value.strip()
                if not text:
                    continue
                try:
                    return float(text)
                except ValueError:
                    continue
        return None

    @staticmethod
    def _window_number(value) -> int | None:
        """窗口字段取值：只认正整数。0/负数是上游的「未知」占位（codearts 没给就是 0），
        字符串容忍 "1,000,000" 这类带分隔符写法；bool 不算数（True==1 会误判成 1 token）。"""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            num = int(value)
            return num if num > 0 else None
        if isinstance(value, str):
            text = value.strip().replace(",", "").replace("_", "")
            try:
                num = int(float(text))
            except ValueError:
                return None
            return num if num > 0 else None
        return None

    @classmethod
    def _window_info_from_model(cls, model: dict) -> dict:
        """从上游模型条目抽窗口数据（max_context_tokens / max_tokens）。

        管理端「编辑模型 → 同步上游数据」的唯一取值口径。扫描顺序：条目顶层 → 条目
        metadata → raw.metadata → raw，第一个正数即停（代码渠道把窗口写在 metadata，
        custom/OpenAI 兼容渠道写在顶层或 raw 原文，两种形态都要捞得到）。
        捞不到返回空 dict——由前端提示「上游未提供」，这里不猜、不用目录值兜底。
        """
        candidates: list[dict] = [model]
        raw = model.get("raw") if isinstance(model.get("raw"), dict) else None
        for nested in (model.get("metadata"), raw.get("metadata") if raw else None):
            if isinstance(nested, dict):
                candidates.append(nested)
        if raw:
            candidates.append(raw)
        info: dict = {}
        for field, keys in (("max_context_tokens", _WINDOW_CONTEXT_KEYS), ("max_tokens", _WINDOW_OUTPUT_KEYS)):
            for source in candidates:
                for key in keys:
                    value = cls._window_number(source.get(key))
                    if value is not None:
                        info[field] = value
                        break
                if field in info:
                    break
        return info

    @classmethod
    def _build_upstream_model_rows(
        cls,
        provider_name: str,
        models: list[dict],
        tracked_map: dict,
    ) -> list[dict]:
        """把上游模型列表整形成带规则判定的行；管理端拉取与定时同步共用。

        每行三个字段，取值只有一条规则——**在不在库里决定一切**：

        - upstream_model_id：上游原始 id（行主键，永不变）。
        - model_id：已入库 = 库内现名；未入库 = 切 owner/ 前缀（不套规则）。
        - regex_model_id：已入库 = 库内现名；未入库且配了规则 = 套规则后的名字；
          未入库且没配规则 = model_id 的取值（退化回切前缀）。

        已入库行两字段恒等（都是库内名）——所以无论走哪个字段，定时同步都不会
        把管理端的手工改名冲掉。前端按「有没有勾选过滤」二选一显示/落库，配了规则
        时两字段才有区别，没配规则时完全同值。
        """
        rows: list[dict] = []
        has_rules = cls._channel_has_rewrite_rules(provider_name)
        for model in models:
            upstream_id, public_model_id = cls._provider_model_mapping(model)
            if not upstream_id:
                continue
            tracked = upstream_id in tracked_map
            # 倍率过滤需要上游本轮声明的倍率值；先取出来给命中判定用（后面落库也用它）。
            cost_multiplier = cls._cost_multiplier_from_row(model)
            is_regex = cls._is_regex_hit(provider_name, public_model_id, cost_multiplier)
            if tracked:
                # 库里有这行：两个名字都是库内现名，规则只作用于新进模型，不追溯改名。
                model_id = regex_model_id = tracked_map[upstream_id]
            else:
                # 新行：model_id 只切前缀；配了规则时 regex_model_id 再套一遍规则。
                model_id = strip_model_owner_prefix(public_model_id)
                regex_model_id = cls._public_model_id(provider_name, public_model_id) if has_rules else model_id
            # 下划线前缀的展示键：spec 在模型条目顶层塞的、给管理端模型列表「其他信息」
            # 列用的附加信息（如 codebuddy/codearts 的 _model_desc）。原样透传给前端，
            # 前端落库进 extra_config 快照；下划线前缀避开 apply_extra_config_overrides
            # 的出站注入（绝不污染发往上游的请求体）。
            # 取值口径与定时同步落库共用 _display_info_from_row（两处必须是同一份定义）。
            extra_info = cls._display_info_from_row(model)
            # 积分倍率是独立列：spec 顶层 _cost_multiplier → 行顶层 cost_multiplier
            # （非下划线键，不会被收进 extra_config 展示快照）。上游没声明就不带这个键，
            # 前端据此保留库内手填值，不臆造 1.0。已在上面算过（给 _is_regex_hit 用）。
            rows.append({
                "upstream_model_id": upstream_id,
                "model_id": model_id,
                "regex_model_id": regex_model_id,
                "is_regex": is_regex,
                "name": model.get("name") or public_model_id or upstream_id,
                # 窗口数据（max_context_tokens / max_tokens）：上游条目有声明才带，
                # 供管理端「编辑模型 → 同步上游数据」回填表单。非下划线键 = 不会被
                # _display_info_from_row 落进 extra_config，定时同步路径零影响。
                **cls._window_info_from_model(model),
                # 展示键（spec 声明、框架透传、前端落 extra_config 快照；取不到就不显示）。
                **extra_info,
                # 积分倍率（独立列，落 provider_models.cost_multiplier）。只有上游真声明
                # 了才带键——前端按「有键才覆盖」处理手填值。
                **({"cost_multiplier": cost_multiplier} if cost_multiplier is not None else {}),
                # Provider implementations may expose the original upstream
                # payload under raw; the base/custom provider path keeps it at
                # the model root, so preserve that metadata instead of
                # returning None and losing all importable fields.
                "raw": model.get("raw") if isinstance(model.get("raw"), dict) else model,
            })
        return rows

    @classmethod
    async def restore_runtime_state(cls) -> None:
        """从 Redis 回灌运行态：账号/模型级冻结、条件态、模型 TPM 冷却。

        **所有进程都必须回灌**，不只是启动期在线认证的那条路径：
        - 条件态（credential/quota）与冻结只活在进程内存 + Redis，不回灌的进程对
          历史冻结完全失明，选路会把额度耗尽/凭证失效账号当 CHECKING 反复选中
          （2026-11-24 CatPaw 额度耗尽账号实锤）；
        - 请求面（online_auth_init=False）跳过的是「启动期在线认证」（打上游），
          不是回灌——回灌是纯 Redis 读，不打上游；
        - 渠道级池重建（admin._load_provider_runtime / _init_pool_and_refresh_models）
          会清空内存桶，重建后同样要回灌。

        60s 对账（runtime_handlers._reconcile_cooldowns）复用本方法做丢事件兜底。
        Redis 不可用时各步自行吞错，不阻断启动。
        """
        # gate 在方法内新建：asyncio.Semaphore 绑首个使用它的 loop，模块级实例在
        # 测试的多次 asyncio.run() 间会串 loop 报 "attached to a different loop"。
        gate = asyncio.Semaphore(cls.POOL_INIT_CONCURRENCY)

        async def _gated(coro):
            async with gate:
                return await coro

        try:
            restore_results = await asyncio.gather(
                *(_gated(pool.restore_cooldowns()) for pool in cls._provider_pools.values()),
                return_exceptions=True,
            )
            for pool, result in zip(cls._provider_pools.values(), restore_results):
                if isinstance(result, Exception):
                    logger.error(f"恢复账号冷却失败 provider={getattr(pool, 'provider_name', '?')}: {result}")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(f"恢复账号冷却失败: {traceback.format_exc()}")
        try:
            await cls.restore_model_tpm_cooldowns(replace=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(f"恢复模型 TPM 冷却失败: {traceback.format_exc()}")

    @classmethod
    async def _initialize_builtin_pools(cls, pools: list[ProviderPool]):
        # 启动窗口的 PG 连接最紧张（两池 min_size 预连 + 迁移建表），全渠道并发
        # init_all / restore_cooldowns 叠上去就是 TooManyConnections 的主力之一。
        # gate 在方法内新建：asyncio.Semaphore 绑首个使用它的 loop，模块级实例在
        # 测试的多次 asyncio.run() 间会串 loop 报 "attached to a different loop"。
        gate = asyncio.Semaphore(cls.POOL_INIT_CONCURRENCY)

        async def _gated(coro):
            async with gate:
                return await coro

        try:
            await cls.restore_runtime_state()

            init_results = await asyncio.gather(
                *(_gated(pool.init_all()) for pool in pools),
                return_exceptions=True,
            )
            for pool, result in zip(pools, init_results):
                if isinstance(result, Exception):
                    logger.error(f"后台账号初始化失败 provider={getattr(pool, 'provider_name', '?')}: {result}")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(f"后台账号初始化失败: {traceback.format_exc()}")
        finally:
            # 无论成功/失败/被取消都置位：账号体检失败不该把定时检测永久挂死，
            # 后续 tick 按当时真实 state 决定探测谁。shutdown 取消时置位同样无害
            # ——那时两个 loop 自己也在被取消。
            cls._account_init_done.set()

    @classmethod
    async def initialize(cls, start_loops: bool = True, online_auth_init: bool = True):
        """初始化账号，并（start_loops=True 时）启动模型管理定时任务。

        start_loops=False 供「LLM 请求面」角色使用：只加载账号/模型快照供请求
        选路，不启动刷新/清理/体检/定时检测/小时聚合 5 个循环——它们必须单例，
        由主服务或 llm.scheduler 进程承担。

        online_auth_init=False：跳过启动期在线认证（init_all 的 recheck_auth 会
        拿凭据逐个打上游换票）。请求面副本与主服务同时启动时，两份 init 流量
        叠加会触发上游风控/WAF；账号健康态由主服务/定时面维护并写库，请求面
        按需 recheck（请求失败自然触发），不需要启动时全量在线验证。
        """
        custom_pools = [
            pool for pool in cls._provider_pools.values()
            if pool.client_class is CustomProvider
        ]
        builtin_pools = [
            pool for pool in cls._provider_pools.values()
            if pool.client_class is not CustomProvider
        ]

        if custom_pools:
            # custom 渠道 init_all 与 builtin 共用同一并发护栏理由（启动窗口 PG 紧张）；
            # 此 gather 在 builtin 后台任务 spawn 之前完成，两者不重叠，独立 gate 即可。
            gate = asyncio.Semaphore(cls.POOL_INIT_CONCURRENCY)

            async def _gated(coro):
                async with gate:
                    return await coro

            await asyncio.gather(*(
                _gated(pool.init_all(use_invitation_interval=False))
                for pool in custom_pools
            ))

        # Route rows are local persisted state and must exist before inference routing starts.
        await cls.refresh_models(sync_upstream=False)

        cls._account_init_done.clear()
        if online_auth_init:
            cls._account_init_task = asyncio.create_task(
                cls._initialize_builtin_pools(builtin_pools)
            )
        else:
            # 请求面角色：不做启动期在线认证（不打上游），但**必须**回灌 Redis 里的
            # 冻结/条件态/模型 TPM 冷却。它们只活在进程内存 + Redis，不回灌则本进程
            # 对所有历史冻结完全失明——额度耗尽/凭证失效账号在 state()=CHECKING 下
            # 被选路反复选中（2026-11-24 CatPaw 额度耗尽账号实锤）。回灌是纯 Redis
            # 读，不违反「请求面只读快照」原则。
            await cls.restore_runtime_state()
            cls._account_init_done.set()
            logger.info("[rate_limiter] 请求面角色：跳过启动期在线认证，已从 Redis 回灌冻结/条件态")

        if start_loops:
            cls._refresh_task = asyncio.create_task(cls.refresh_models_loop())
            cls._clean_response_task = asyncio.create_task(cls.clean_response_loop())
            cls._check_task = asyncio.create_task(cls.check_account_loop())
            cls._scheduled_test_task = asyncio.create_task(cls.scheduled_test_loop())
            cls._hourly_stats_task = asyncio.create_task(cls._hourly_stats_loop())

    @classmethod
    async def check_account_loop(cls):
        # 首轮前等启动期账号加载完成（冻结回灌 + 体检），避免和 init_all 并发对同一批
        # 账号打重复认证请求、以及把半成品状态当真。启动流程不等这个 event。
        await cls._account_init_done.wait()
        last_check: dict[str, float] = {}
        while True:
            await asyncio.sleep(60)
            try:
                now = time.time()
                # 渠道多时的两个约束（2026-12-04）：
                # 1) 首次见到某渠道用随机相位播种，避免重启后全部渠道在同一分钟集中体检；
                # 2) 每个 tick 最多处理 N 个到点渠道，把一轮全量体检的尖峰摊到多个 tick。
                #    每个渠道仍按自己的 interval 体检，语义不变。
                budget = max(1, int(os.environ.get("ACCOUNT_CHECK_PROVIDERS_PER_TICK", "4")))
                for provider_name in list(cls._provider_pools.keys()):
                    interval_minutes = await config.Config.get_provider_check_interval(provider_name)
                    interval_seconds = max(60, int(interval_minutes) * 60)
                    seen = last_check.get(provider_name)
                    if seen is None:
                        last_check[provider_name] = now - random.uniform(0, min(interval_seconds, 600))
                        continue
                    if now - seen < interval_seconds:
                        continue
                    if budget <= 0:
                        break
                    budget -= 1
                    last_check[provider_name] = now
                    cls._last_health_check_at[provider_name] = now
                    try:
                        from scheduler_ipc import record_last_run
                        await record_last_run("health_check", [provider_name], now)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"[health_check] last_run 双写 Redis 失败: {exc}")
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
    def last_health_check_triggered_at(cls, provider_name: str) -> float | None:
        """该渠道上一次「健康检查」（check_account_loop 体检）到点触发的时间戳（Unix 秒）；
        从未触发过返回 None。任务注册表读它显示 last_run_at（内存态，重启即清，不建表）。"""
        return cls._last_health_check_at.get(provider_name)

    @classmethod
    def last_scheduled_test_triggered_at(cls, provider_name: str) -> float | None:
        """该渠道上一次定时检测到点触发的时间戳（Unix 秒）；从未触发过返回 None。"""
        return cls._last_scheduled_test_triggered_at.get(provider_name)

    @classmethod
    async def trigger_scheduled_test_now(cls, provider_name: str, overrides: dict | None = None) -> tuple[int, float | None]:
        """手动触发一次定时检测：用 overrides（前端当前表单）覆盖已保存配置的对应字段，
        按 _scheduled_test_collect_tasks 算出候选并入队，由 scheduled_test_loop 的 worker 异步消费，
        不阻塞调用方，立即返回 (入队账号数, 触发时间戳)。队列未就绪（loop 尚未启动）返回 (-1, None)。
        """
        queue = cls._scheduled_test_queue
        pending = cls._scheduled_test_pending
        if queue is None or pending is None:
            return -1, None
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return 0, None
        saved: dict = {}
        try:
            saved = await config.Config.get_provider_scheduled_test(provider_name)
        except Exception:
            saved = {}
        cfg = {**(saved or {}), **(overrides or {})}
        try:
            tasks = cls._scheduled_test_collect_tasks(provider_name, pool, cfg)
        except Exception as e:
            logger.error(f"[scheduled_test] {provider_name} 手动触发收集任务失败: {e}")
            return 0, None
        now = time.time()
        enqueued = 0
        for task in tasks:
            key = (provider_name, task["username"])
            if key in pending:
                continue
            task["key"] = key
            pending.add(key)
            queue.put_nowait(task)
            enqueued += 1
        cls._last_scheduled_test_triggered_at[provider_name] = now
        try:
            from scheduler_ipc import record_last_run
            await record_last_run("scheduled_test", [provider_name], now)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[scheduled_test] last_run 双写 Redis 失败: {exc}")
        return enqueued, now

    @classmethod
    def _scheduled_test_channel_model_ids(cls, provider_name: str) -> list[str]:
        return [
            r.get("model_id") for r in cls.get_provider_routes(provider_name)
            if r.get("model_id")
        ]

    @classmethod
    def _scheduled_test_models_for_client(cls, cfg: dict, client, channel_model_ids: list[str]) -> list:
        """决定该账号本轮探测哪些模型。

        优先级：
          1) 用户显式配了 test_models/test_model → 尊重配置，原样用。
          2) 未配 + 有模型级冻结 → 测被冻模型（与渠道模型表求交集，封顶 N，
             最快到期的先测）；交集为空说明模型已删/改名，跳过该账号模型探测。
          3) 未配 + 其他状态 → 测该渠道自己的首个模型，绝不兜底全局目录第 0 个。
        """
        configured = cfg.get("test_models")
        if isinstance(configured, list) and configured:
            return list(configured)
        if cfg.get("test_model"):
            return [cfg.get("test_model")]
        # model_frozen 不再是账号状态：直接看模型级冻结条目（含惰性清过期）。
        if client.frozen_model_ids():
            valid = set(channel_model_ids)
            frozen = [m for m in client.frozen_model_ids() if m in valid]
            if not frozen:
                logger.info(
                    f"[scheduled_test] 账号 {client.username} 被冻模型已不在渠道模型表，"
                    f"跳过其模型探测（冻结关系应已被模型表变更清理）"
                )
                return []
            return frozen[:cls.PROBE_MAX_FROZEN_MODELS]
        return [channel_model_ids[0]] if channel_model_ids else [None]

    @classmethod
    def _scheduled_test_is_unavailable(cls, state: "AccountState | None", client=None) -> bool:
        """filter=unavailable 的「异常」判据；生产者与消费者共用，避免两处口径漂移。

        available 显然不算异常；checking 也不算——auth_ok=None 只表示「尚未体检出结果」，
        不是故障。把它算进异常会在启动后（体检未跑完）和新增账号后误发探测。

        模型级冻结已退出账号状态（state=available），但**有被冻模型仍是异常**：
        2026-10-25 收敛后靠 client.frozen_model_ids() 补判，否则 filter=unavailable
        会漏掉「只冻了部分模型」的账号——那批模型永远等不到探测。
        """
        if state is None:
            return False
        # 限额触线冻结（category=limit：rpm/rph/rpd/tpm/tph/tpd）不是「异常」：它是配额窗口，
        # 探测成功也解不了（成功路径不清 limit 冻结），只会白打上游、空耗额度。带被冻模型时
        # 仍按模型异常处理（模型级冻结才是探测能解的）。
        if client is not None and state is AccountState.FROZEN:
            acc = getattr(client, "_freeze_state", {}).get("account") or {}
            if str(acc.get("category") or "") == "limit" and not client.frozen_model_ids():
                return False
        if state in (AccountState.AVAILABLE, AccountState.CHECKING):
            if client is not None and client.frozen_model_ids():
                return True
            return False
        return True

    @classmethod
    def _scheduled_test_collect_tasks(cls, provider_name: str, pool, cfg: dict) -> list[dict]:
        """生产者纯逻辑：算出本轮该渠道要入队的**账号任务**列表。

        队列故意不固化 model：账号可能排队几十秒，期间账号级 TTL 会到期、部分模型冻结会
        变化、模型表会更新；消费者在真正发探测那一刻重新 state() + 重新选模型，才能满足
        「实时状态」语义，也避免探测排队期间已删除的账号/模型。

        候选筛选按规范 state()：available 算「可用」；异常见 _scheduled_test_is_unavailable
        （model_frozen 算异常，checking 不算——它只是还没体检出结果）。
        """
        account_filter = cfg.get("account_filter") or "unavailable"
        # 渠道无模型且未显式配置时，消费者也无从探测；生产时先挡一层，避免空任务入队。
        channel_model_ids = cls._scheduled_test_channel_model_ids(provider_name)
        if not channel_model_ids and not (cfg.get("test_models") or cfg.get("test_model")):
            logger.warning(
                f"[scheduled_test] {provider_name} 无任何模型且未配 test_models，跳过本轮"
            )
            return []
        clients_by_name: dict[str, "AccountClient"] = {}
        state_map: dict[str, AccountState] = {}
        for client in pool.clients:
            if client.disabled:
                continue
            clients_by_name[client.username] = client
            state_map[client.username] = client.state()
        configured = cfg.get("accounts")
        if isinstance(configured, list) and configured:
            pool_all = list(state_map.keys())
            candidate = [u for u in configured if u in pool_all]
        else:
            candidate = list(state_map.keys())
        if account_filter == "available":
            candidate = [u for u in candidate if state_map.get(u) is AccountState.AVAILABLE]
        elif account_filter == "unavailable":
            candidate = [u for u in candidate if cls._scheduled_test_is_unavailable(
                state_map.get(u), clients_by_name.get(u))]
        if not candidate:
            logger.info(
                f"[scheduled_test] {provider_name} 到点但无候选账号 "
                f"(filter={account_filter}, enabled账号数={len(state_map)})"
            )
            return []
        tasks = [
            {"provider_name": provider_name, "pool": pool, "username": username, "cfg": cfg}
            for username in candidate if username in clients_by_name
        ]
        logger.info(
            f"[scheduled_test] {provider_name} 入队检测: 账号={candidate}, "
            f"任务数={len(tasks)}, filter={account_filter}"
        )
        return tasks

    @classmethod
    async def _scheduled_test_probe_one(cls, task: dict) -> None:
        """消费者：真正发探测那一刻重找账号、重判状态、重选模型，再逐个探测。

        队列只保存 provider + username，不保存 AccountClient/model 快照：
        - 账号排队期间被删除 → 当前 pool.clients 找不到，直接跳过，绝不会检测已删账号；
        - TTL 到期 / 状态变化 → 重新 state() 并重套 account_filter；
        - cooling 到期后变 model_frozen → 此刻重新 frozen_model_ids()，测被冻模型；
        - 模型表变化 → 此刻重读渠道模型表，已删模型不会被探测。
        """
        from admin import _run_provider_test
        provider_name = task["provider_name"]
        pool = task["pool"]
        username = task["username"]
        cfg = task["cfg"]
        # 渠道在排队期间被禁用/移除：不再发探测。
        current_pool = cls._provider_pools.get(provider_name)
        if current_pool is not pool or not getattr(pool, "enabled", True):
            logger.info(f"[scheduled_test] {provider_name} 排队期间已禁用或移除，跳过 {username}")
            return
        client = next((c for c in pool.clients if c.username == username), None)
        if client is None:
            logger.info(f"[scheduled_test] {provider_name} 账号 {username} 排队期间已删除，跳过本轮")
            return
        # AccountClient.state() 也会判 disabled；这里显式再挡一次，既强调调度门禁，
        # 也让替身/兼容 client 不会因 state 实现不完整而误发探测。
        if getattr(client, "disabled", False):
            return
        state = client.state()
        if state is AccountState.DISABLED:
            return
        account_filter = cfg.get("account_filter") or "unavailable"
        if account_filter == "available" and state is not AccountState.AVAILABLE:
            logger.info(
                f"[scheduled_test] {provider_name} 账号 {username} 状态已变为 {state.value}，"
                f"不再匹配 available，跳过"
            )
            return
        if account_filter == "unavailable" and not cls._scheduled_test_is_unavailable(state, client):
            logger.info(
                f"[scheduled_test] {provider_name} 账号 {username} 排队期间状态变为 "
                f"{state.value}，不再匹配 unavailable，跳过本轮"
            )
            return
        skip_within = config.Config.scheduled_test_skip_if_requested_within()
        if skip_within > 0:
            elapsed = time.time() - client.last_request_at()
            if elapsed < skip_within:
                logger.info(
                    f"[scheduled_test] {provider_name} 账号 {client.username} "
                    f"{int(elapsed)}s 前刚请求过，跳过本轮"
                )
                return
        channel_model_ids = cls._scheduled_test_channel_model_ids(provider_name)
        models = cls._scheduled_test_models_for_client(cfg, client, channel_model_ids)
        if not models:
            return
        retain_logs = cfg.get("retain_failed_logs") is not False
        logger.info(
            f"[scheduled_test] {provider_name} 开始检测: 账号={client.username}, "
            f"状态={state.value}, 模型={models}, retain_logs={retain_logs}"
        )
        for model in models:
            try:
                await _run_provider_test(provider_name, pool, {
                    "username": [client.username],
                    "model": model,
                    "test_type": cfg.get("test_type") or "chat",
                    "client_type": cfg.get("client_type") or "none",
                    "protocol": cfg.get("protocol") or "",
                    "retain_failed_logs": retain_logs,
                }, is_probe=True)
            except asyncio.CancelledError:
                # 单次探测内部的 timeout/stream cleanup 可能抛出 CancelledError；
                # 只有 worker 自身被 cancel（shutdown）才向外传播。
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
                logger.warning(
                    f"[scheduled_test] {provider_name} 账号 {client.username} 模型 {model} "
                    f"探测被内部取消，保留冻结状态，等待下一周期重试"
                )
            except Exception as e:
                logger.error(
                    f"[scheduled_test] {provider_name} 账号 {client.username} 模型 {model} 测试失败: {e}"
                )

    @classmethod
    async def scheduled_test_loop(cls):
        """定时渠道检测：按各渠道 scheduled_test 配置到点跑一次 /accounts/test 同款流程。

        走 is_probe 模式：与手动测试一样照常占每账号并发槽位（只不写 RPM/TPM 账本、
        冻结键不拦探测），失败时按正常请求语义记健康度 + 冻结。是否按新周期刷新已冻结对象的
        TTL 由渠道级冻结策略
        freeze_policy.refresh_freeze_on_failure 在冻结写入点判定，与请求模式无关，本循环不再透传。
        成功会解除临时或永久冻结（clear_runtime_freeze_on_success），
        但绝不改账号 switch / 渠道 enabled；禁用对象不会进入定时检测。与 check_account_loop
        （认证探针）相互独立。

        架构：本 loop 是**生产者**——每 60s tick 扫所有到点渠道，调
        _scheduled_test_collect_tasks 算出「要检测哪些账号」塞进队列；一组 worker 是
        **消费者**，按全局 scheduled_test.concurrency 并发消费（_scheduled_test_probe_one），
        在发探测那一刻重找账号、重判 state()、重选模型，避免用陈旧快照白测。
        并发度支持热更新（管理端保存后下一个 tick 生效，不必重启）。
        pending 去重保证「上一轮还在途的账号」不会被下一轮重复入队，这才是真正会堆积的形态。
        """
        # 不阻塞服务启动；只阻塞本 loop 的首轮，确保账号列表/冻结态/认证态已经收敛。
        await cls._account_init_done.wait()
        last_run: dict[str, float] = {}
        # 队列与在途集合提升为类属性：trigger_scheduled_test_now 手动入队复用同一消费者池，
        # 避免手动触发另起一套 worker。未就绪（loop 尚未启动）时手动触发直接返回 -1。
        cls._scheduled_test_queue = asyncio.Queue()
        cls._scheduled_test_pending = set()
        queue = cls._scheduled_test_queue
        # 在途/排队中的账号键，防止上一轮还没消费完、下一轮又把同一个账号塞一遍。
        pending = cls._scheduled_test_pending
        workers: list[asyncio.Task] = []

        async def _worker():
            while True:
                task = await queue.get()
                try:
                    if task is None:
                        return
                    await cls._scheduled_test_probe_one(task)
                finally:
                    pending.discard(task.get("key") if isinstance(task, dict) else None)
                    queue.task_done()

        def _start_workers(count: int) -> None:
            workers.extend(asyncio.create_task(_worker()) for _ in range(count))

        try:
            concurrency = config.Config.scheduled_test_concurrency()
            _start_workers(concurrency)
            while True:
                await asyncio.sleep(60)
                try:
                    # 全局配置热更新：Config.reload_async() 在管理端保存后已刷新缓存。
                    # 增加并发立即补 worker；降低并发在已有排队任务消费完后投递退出哨兵，
                    # 不中断正在跑的探测，也不需要重启服务。
                    workers[:] = [worker for worker in workers if not worker.done()]
                    wanted_concurrency = config.Config.scheduled_test_concurrency()
                    if wanted_concurrency > len(workers):
                        _start_workers(wanted_concurrency - len(workers))
                    elif wanted_concurrency < len(workers):
                        for _ in range(len(workers) - wanted_concurrency):
                            queue.put_nowait(None)
                    concurrency = wanted_concurrency
                    now = time.time()
                    for provider_name in list(cls._provider_pools.keys()):
                        try:
                            cfg = await config.Config.get_provider_scheduled_test(provider_name)
                        except Exception:
                            cfg = {}
                        if not cfg.get("enabled"):
                            continue
                        interval = _scheduled_test_interval_seconds(cfg)
                        if interval <= 0:
                            continue
                        seen_test = last_run.get(provider_name)
                        if seen_test is None:
                            # 随机相位：渠道多时不要让所有渠道在同一个 tick 一起开测。
                            # 上限 5 分钟，避免重启后首个周期被推迟太久。
                            last_run[provider_name] = now - random.uniform(0, min(interval, 300))
                            continue
                        if now - seen_test < interval:
                            continue
                        last_run[provider_name] = now
                        cls._last_scheduled_test_triggered_at[provider_name] = now
                        try:
                            from scheduler_ipc import record_last_run
                            await record_last_run("scheduled_test", [provider_name], now)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(f"[scheduled_test] last_run 双写 Redis 失败: {exc}")
                        pool = cls._provider_pools.get(provider_name)
                        if not pool:
                            continue
                        # 渠道禁用时不运行定时测试；手动测试仍可 bypass 渠道门禁。
                        if not getattr(pool, "enabled", True):
                            continue
                        try:
                            for task in cls._scheduled_test_collect_tasks(provider_name, pool, cfg):
                                key = (provider_name, task["username"])
                                if key in pending:
                                    logger.info(
                                        f"[scheduled_test] {provider_name} {key[1]} 上一轮仍在途，跳过入队"
                                    )
                                    continue
                                task["key"] = key
                                pending.add(key)
                                queue.put_nowait(task)
                        except Exception as e:
                            logger.error(f"[scheduled_test] {provider_name} 入队失败: {e}")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"[scheduled_test] 循环异常: {e}")
        finally:
            for w in workers:
                w.cancel()

    @classmethod
    def _scaled_model_refresh_interval(cls, base_minutes: int) -> int:
        """按渠道数自适应拉长模型刷新间隔。

        单轮全量刷新的成本与渠道数成正比（每渠道一次上游拉取 + 一次模型表对账），
        渠道上百时 30 分钟一轮会变成「上一轮刚跑完下一轮又开始」，CPU 长期高位。
        >50 渠道翻倍、>120 渠道三倍，封顶 MODEL_REFRESH_MAX_MINUTES（默认 240）。
        """
        providers = len(cls._provider_pools)
        scale = 1
        if providers > 120:
            scale = 3
        elif providers > 50:
            scale = 2
        ceiling = max(1, int(os.environ.get("MODEL_REFRESH_MAX_MINUTES", "240")))
        return max(1, min(int(base_minutes) * scale, ceiling))

    @classmethod
    async def refresh_models_loop(cls):
        # 错峰：启动后先随机等待一小段，避免多实例/多循环同一秒一起打上游。
        await asyncio.sleep(random.uniform(0, 30))
        try:
            while True:
                try:
                    # 只在这条自动循环里放行模型增删通知：手动刷新/保存账号等其它
                    # refresh_models 调用都保持默认不通知。
                    await cls.refresh_models(notify_model_changes=True)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"模型列表刷新失败: {e}")
                interval = cls._scaled_model_refresh_interval(config.Config.model_refresh_interval())
                await asyncio.sleep(interval * 60)
        except asyncio.CancelledError:
            return

    @classmethod
    async def _cleanup_payload_store(cls, keep_days: int, max_entries: int = 0) -> str:
        """按同一保留口径（天数 + 条数）删 ClickHouse 里的请求/响应体。

        双写没开就直接跳过。这里用独立的短生命周期客户端而不是复用 payload_writer
        的那个：写入侧客户端带 session 且不允许并发查询，清理是分钟级的 mutation，
        借用会把写入阻塞住。

        与 Postgres 主表清理同口径：超过保留天数或超出条数上限（保留最新）任一命中
        即删，两个条件取更严格的边界。删除走分区删除 + 边界月 mutation：整月早于边界
        的分区 DROP 立即回收磁盘，只有跨边界的当月走 ALTER DELETE mutation。所以磁盘
        基本是立刻降的，不像全量 mutation 那样要等重写完。

        条数口径以 Postgres 主表为锚（request_log_entry_boundary = 第 max_entries 条
        现存日志的时间）：主删从随，主表删掉的行对应的 payload 必被带走，不会留下
        日志查不到、请求体却继续占盘的孤儿。读边界失败不阻断清理——降级传 None，
        由 ClickHouse 侧按本表事件数兜底（见 delete_payloads_older_than）。
        """
        try:
            from clickhouse_config import get_settings

            ch = get_settings()
            if not ch.enabled:
                return ""
        except Exception as e:
            logger.warning(f"读取 ClickHouse 配置失败，跳过 payload 清理: {e}")
            return ""
        entries_boundary = None
        if max_entries and max_entries > 0:
            try:
                from db import PostgresClient

                entries_boundary = await PostgresClient.request_log_entry_boundary(max_entries)
            except Exception as e:
                logger.warning(f"读取请求日志条数边界失败，payload 清理退回事件数兜底: {e}")
        client = None
        try:
            from integrations.clickhouse import ClickHousePayloadClient

            client = ClickHousePayloadClient(
                addr=ch.addr,
                database=ch.database,
                username=ch.username,
                password=ch.password,
            )
            await client.connect()
            result = await client.delete_payloads_older_than(
                keep_days, max_entries=max_entries, entries_boundary=entries_boundary
            )
            dropped = result.get("dropped_partitions") or []
            mut = bool(result.get("mutation_submitted"))
            inactive_n = int(result.get("inactive_parts") or 0)
            inactive_bytes = int(result.get("inactive_bytes") or 0)
            logger.info(
                f"ClickHouse payload 清理: keep_days={keep_days}, max_entries={max_entries}, "
                f"dropped={len(dropped)} {dropped}, mutation_submitted={mut}, "
                f"inactive_parts={inactive_n} ({inactive_bytes} bytes)"
            )
            if not (dropped or mut or inactive_n):
                return ""
            parts = f"删 {len(dropped)} 个过期分区" if dropped else "无整月过期分区"
            mut_note = "，边界月 mutation 已提交" if mut else ""
            if inactive_n:
                # 旧 part 的物理删除靠 ClickHouse 后台（cleanup_parts_interval 默认 10 分钟），
                # 客户端没法强制删。detached 目录的要手动 rm。这里只如实报告积压量。
                gb = inactive_bytes / 1024 / 1024 / 1024
                size_note = f"{gb:.1f}GB" if gb >= 1 else f"{inactive_bytes / 1024 / 1024:.0f}MB"
                gc_note = f"，另有 {inactive_n} 个旧 part（~{size_note}）等后台自动回收"
            else:
                gc_note = ""
            return f"；请求体已清理（{parts}{mut_note}{gc_note}，分区删除立即回收磁盘）"
        except Exception as e:
            # payload 清理失败不能拖垮 Postgres 侧的清理结果，只降级记录。
            logger.warning(f"ClickHouse payload 清理失败: {e}")
            return f"；请求体清理失败：{e}"
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass

    # 日志清理循环的检测粒度（秒）：循环每分钟看一次「到点没有」，间隔配置改动最多
    # 1 分钟生效，代价只是一次配置读 + 比较。
    CLEANUP_TICK_SECONDS = 60
    # ClickHouse payload 清理的最小间隔（秒）。PG 行清理按 interval 走（默认 1 小时），
    # 但 payload 是「整月分区 DROP / 边界月 mutation」，mutation 会重写 part、代价远高于
    # PG 删行，所以默认至少 6 小时一次（手动清理不受限）。
    PAYLOAD_CLEANUP_MIN_INTERVAL_SECONDS = 6 * 3600

    @classmethod
    def _cleanup_due(cls, interval_hours: int) -> bool:
        """距上一次定时清理是否已到间隔。interval_hours<=0 表示关闭定时清理。

        计时只在内存：进程重启后 _last_response_clean_at 归零 → 首轮即到点，把停机
        期间攒下的过期行补做掉（旧实现只在固定整点跑，那个时刻进程不在就整天不清理，
        日志会一路涨到保留天数量级）。
        """
        if interval_hours <= 0:
            return False
        return (
            time.time() - (cls._last_response_clean_at or 0.0)
            >= interval_hours * 3600
        )

    @classmethod
    def _payload_cleanup_due(cls) -> bool:
        return (
            time.time() - (cls._last_payload_clean_at or 0.0)
            >= cls.PAYLOAD_CLEANUP_MIN_INTERVAL_SECONDS
        )

    @classmethod
    async def clean_response_data(cls, trigger: str = "scheduled"):
        """执行日志清理：按「日志保留天数」直接删除主表 request_logs 旧行。

        归档表与归档逻辑已下线，日志统一按天数清理主表（可叠加条数上限）。
        删除行数写 loguru，并产生 ``log.cleanup_done`` / ``log.cleanup_failed``
        事件；是否落通知中心或推 webhook 由订阅配置决定，未配置则只留日志。

        trigger 区分触发来源（"scheduled" 定时 / "manual" 管理端手动）。手动触发用独立
        dedupe_key，否则连点两次会被定时任务的去重窗口吞掉，管理员看不到第二次的结果；
        且手动清理失败必须产生事件（点了按钮的人在等回执），定时失败只写日志。

        定时轮次绝大多数无事可做（没有过期行、没有超上限行）：空轮不发完成通知，否则
        改为按间隔检测后，通知中心每天会多出几十条噪音；手动触发无论删没删都回执。
        """
        from db import PostgresClient
        from user_platform.notify_core import emit_notification
        manual = trigger == "manual"
        keep_hours = config.Config.keep_response_hours()
        keep_days = config.Config.get_log_retention_days()
        max_entries = config.Config.get_log_retention_max_entries()
        interval_hours = config.Config.get_cleanup_interval_hours()
        logger.info(
            f"执行日志清理({trigger}): log_retention_days={keep_days}, keep_hours={keep_hours}, "
            f"max_entries={max_entries}, interval_hours={interval_hours}"
        )
        try:
            # 先聚合（aggregate-then-delete）：尽量让聚合水位追平当前时刻，减少
            # 清理被水位护栏扣留的行。聚合失败不阻塞清理——cleanup_request_logs
            # 的水位护栏是硬保证，扣留的行留到下一轮清理再删。
            try:
                await cls._aggregate_hourly_stats()
            except Exception as agg_exc:
                logger.error(f"清理前小时聚合失败（继续清理，水位护栏兜底）: {agg_exc}")
            archived = await PostgresClient.cleanup_request_logs(keep_hours, keep_days)
            # 请求体存在 ClickHouse，Postgres 删行不会带走它们。同口径（天数 + 条数）
            # 一起删，否则日志行没了但 payload 继续占盘，成为查不到的孤儿 payload。
            # 边界月 mutation 代价高，按 PAYLOAD_CLEANUP_MIN_INTERVAL_SECONDS 节流；
            # 手动清理总是执行。
            payload_note = ""
            if manual or cls._payload_cleanup_due():
                payload_note = await cls._cleanup_payload_store(keep_days, max_entries)
                cls._last_payload_clean_at = time.time()
            if not (manual or archived):
                return 0
            limit_note = f" / 最多 {max_entries} 条" if max_entries and max_entries > 0 else ""
            await emit_notification(
                "log.cleanup_done",
                params={
                    "keep_days": keep_days,
                    "max_entries": max_entries,
                    "interval_hours": interval_hours,
                    "deleted": archived or 0,
                    "trigger": trigger,
                },
                owner_type="platform",
                severity="info",
                kind="system",
                source="log_cleanup",
                title="手动日志清理完成" if manual else "定时日志清理完成",
                message=f"按 {keep_days} 天保留{limit_note}清理请求日志，本次删除 {archived or 0} 行{payload_note}",
                dedupe_key=f"log_cleanup:manual:{int(time.time())}" if manual else "log_cleanup:auto",
                dedupe_window_seconds=0 if manual else max(3600, interval_hours * 3600),
            )
            return archived or 0
        except Exception as e:
            logger.error(f"日志清理失败: {e}")
            if manual:
                await emit_notification(
                    "log.cleanup_failed",
                    params={"keep_days": keep_days, "trigger": trigger, "error": str(e)},
                    owner_type="platform",
                    severity="error",
                    kind="system",
                    source="log_cleanup",
                    title="手动日志清理失败",
                    message=f"清理请求日志失败：{e}",
                    dedupe_key=f"log_cleanup:manual:{int(time.time())}",
                    dedupe_window_seconds=0,
                )
            return 0

    @classmethod
    async def clean_response_loop(cls):
        """日志清理定时循环：每 CLEANUP_TICK_SECONDS 看一次「到点没有」，到点跑一轮。

        为什么是间隔检测而不是「每天在固定整点跑一次」（2026-12-04 改）：
        log_retention.max_entries 只在清理执行的那一刻成立，日更一次等于这个上限每天有
        23 小时不生效——设 5000 的实例白天能涨到一万多，看起来像「上限没生效」。改成
        间隔检测后，超出上限的存量 ≈ 一个间隔内新写入的日志量。

        间隔取 data_retention.cleanup_interval_hours（默认 1 小时，0 = 关闭定时清理）。
        单轮清理本身幂等、且与小时聚合共享 advisory lock（见 cleanup_request_logs），
        多实例并发进来最多互相等锁，不会重复删或删错行。
        """
        logger.info("日志清理循环启动：按间隔检测（data_retention.cleanup_interval_hours）")
        # 启动先等一拍再首轮：让 DB 池与首轮聚合先就绪，也避开多实例同一秒开清。
        await asyncio.sleep(cls.CLEANUP_TICK_SECONDS)
        while True:
            sleep_for = cls.CLEANUP_TICK_SECONDS
            try:
                interval_hours = config.Config.get_cleanup_interval_hours()
                if cls._cleanup_due(interval_hours):
                    # 先记账再执行：清理本身内部兜异常，执行期间不会重复进入下一轮
                    # （循环是串行的），这样报告出来的「上次清理」不会被异常卡住。
                    cls._last_response_clean_at = time.time()
                    await cls.clean_response_data()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"定时清理失败: {e}")
                # 配置读失败（如启动期 DB 未就绪）别每分钟刷 Same 错误：退到 5 分钟再试。
                sleep_for = max(cls.CLEANUP_TICK_SECONDS, 300)
            await asyncio.sleep(sleep_for)

    # 单轮聚合分批的小时数：每批一个区间（先删后插），批间失败即停——
    # 聚合表 max(hour) 不越过未聚合数据，清理的聚合水位才始终可信。
    HOURLY_AGGREGATE_BATCH_HOURS = 24

    @classmethod
    async def _aggregate_hourly_stats(cls):
        """把所有已完整结束、但还没进预聚合表的小时补齐（纯增量，绝不重建）。

        仪表盘以 current_hour 为界：current_hour 之后实时查 request_logs，之前只读
        hourly_dashboard_stats。所以凡是 < current_hour 又没聚合的小时，在仪表盘上
        就是缺数的，必须全部补上——只算“上一小时”会漏两种情况：

        1. 半截小时：聚合落笔时 status 尚为 requesting 的行，收尾后要重算该桶；
        2. 定时唤醒相对整点漂移时，某个小时会被整个跳过且永不回看。

        aggregate_hourly_logs 对区间先 DELETE 再 INSERT，重算任意小时都是幂等的，
        因此这里可以放心重算边界小时。区间按 HOURLY_AGGREGATE_BATCH_HOURS 分批
        推进、失败即停：某批异常时不再继续后续批次，聚合表 max(hour) 停在失败批
        之前——它同时是清理的聚合水位，必须永不越过未聚合数据；下一整点自动
        从失败批重试。启动不做全量重建（会连带抹掉超出 request_logs 保留期的
        历史），口径变更用 script/rebuild_hourly_stats.py 显式执行。

        聚合表为空时从 request_logs 最早小时起补，受日志保留期约束量级有限。
        """
        from datetime import datetime, timezone, timedelta
        try:
            now_utc = datetime.now(timezone.utc)
            current_hour = now_utc.replace(minute=0, second=0, microsecond=0)

            last_hour = await PostgresClient.last_aggregated_dashboard_hour()
            if last_hour is None:
                # 空表（新装/聚合表被清）：从原始日志最早小时起补齐。不设总量
                # 上限——超长停机后一次性补完，否则落下的空洞在聚合表里永久缺数。
                earliest = await PostgresClient.earliest_request_log_hour()
                if earliest is None:
                    return
                if earliest.tzinfo is None:
                    earliest = earliest.replace(tzinfo=timezone.utc)
                start_hour = earliest.replace(minute=0, second=0, microsecond=0)
            else:
                if last_hour.tzinfo is None:
                    last_hour = last_hour.replace(tzinfo=timezone.utc)
                # 从最后一个已聚合小时本身重算：它可能是被写成半截数据的桶。
                start_hour = last_hour.replace(minute=0, second=0, microsecond=0)

            if start_hour >= current_hour:
                return

            batch = timedelta(hours=max(1, cls.HOURLY_AGGREGATE_BATCH_HOURS))
            logger.info(f"聚合小时日志: {start_hour.isoformat()} -> {current_hour.isoformat()}")
            batch_start = start_hour
            while batch_start < current_hour:
                # 不吞批内异常：失败即停，水位不推进，下一整点从失败批重试。
                batch_end = min(batch_start + batch, current_hour)
                await PostgresClient.aggregate_hourly_logs(batch_start, batch_end)
                batch_start = batch_end
            logger.info("小时日志聚合完成")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"小时日志聚合失败: {e}")

    @classmethod
    async def _hourly_stats_loop(cls):
        """后台循环：整点后立刻把已结束小时聚合进 hourly_dashboard_stats。

        必须对齐整点唤醒，不能裸 sleep(3600)：后者把触发时刻锁在进程启动的分钟偏移
        上，于是每小时开头那段时间里，刚结束的小时已被仪表盘划进预聚合段却还没聚合，
        表现为“最近一个小时数据不及时”。裸 sleep 还会因聚合耗时累积右移而跳过整个小时。
        """
        from datetime import datetime, timezone, timedelta

        # 启动即跑一次：把停机/半截小时的空档补齐（分批推进，见方法 docstring）。
        try:
            await cls._aggregate_hourly_stats()
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"_hourly_stats_loop 首轮异常: {e}")

        logger.info("小时统计聚合定时任务启动，每整点后执行一次")
        while True:
            try:
                now = datetime.now(timezone.utc)
                next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                # 缓冲：等末尾请求落库（status 从 requesting 收尾）后再聚合。
                delay = (next_hour - now).total_seconds() + 30
                await asyncio.sleep(delay)
                await cls._aggregate_hourly_stats()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"_hourly_stats_loop 异常: {e}")
                await asyncio.sleep(60)

    @classmethod
    async def stop(cls):
        """停止定时刷新，并关闭各 provider 复用的长连接 aiohttp session。

        每个 BaseProvider 在流式转发时复用 self._session（仅当 closed 才重建，
        见 providers/base.py），进程退出若不主动关闭，解释器回收时会由 aiohttp
        打印 "Unclosed client session" 警告。这里在 shutdown 阶段统一收尾。
        """
        tasks = []
        for task_attr in (
            "_account_init_task", "_refresh_task",
            "_clean_response_task", "_check_task", "_scheduled_test_task", "_hourly_stats_task",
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
    def _metadata_for_model(cls, model_id: str, by_id: dict, groups_by_id: dict) -> tuple[dict, bool]:
        """返回 (metadata, is_explicit_missing)。

        只返回显式配置的元数据；未配置时返回 ``({}, True)``。
        """
        record = by_id.get(model_id) or groups_by_id.get(model_id)
        if not record:
            return {}, True
        return {k: v for k, v in record.items() if k != "model_id"}, False

    @classmethod
    def _apply_metadata_from_indices(cls, item: dict, by_id: dict, groups_by_id: dict) -> bool:
        metadata, is_default_only = cls._metadata_for_model(item.get("id"), by_id, groups_by_id)
        for key, value in metadata.items():
            if item.get(key) is None:
                item[key] = value
        if "multimodal" not in item and "input_modalities" in item:
            item["multimodal"] = item["input_modalities"]
        return not is_default_only

    @classmethod
    def _groups_index_from_loaded_data(cls, by_id: dict, default: dict, enabled_groups: dict) -> dict:
        groups_by_id: dict = {}
        for name, group in (enabled_groups or {}).items():
            computed = model_catalog.compute_group_metadata(
                group.get("models"),
                group.get("metadata_model"),
                group.get("metadata_mode"),
                by_id,
                default,
            )
            if computed is None:
                continue
            groups_by_id[name] = dict(computed)
            # 别名继承同组同一份元数据（重名先到先得）。
            for alias in group.get("aliases", []) or []:
                if isinstance(alias, str) and alias and alias != name and alias not in groups_by_id:
                    groups_by_id[alias] = dict(computed)
        return groups_by_id

    @classmethod
    def _apply_group_token_aggregate_from_indices(cls, item: dict, group: dict, members: list[str], by_id: dict, groups_by_id: dict) -> None:
        # 按取值模式（min/max/avg/model）对 max_tokens / max_context_tokens 聚合；
        # model 模式或 metadata_model 命中时直接用该真实模型原值，不聚合。
        computed = model_catalog.compute_group_metadata(
            members,
            group.get("metadata_model"),
            group.get("metadata_mode"),
            by_id,
        )
        if not computed:
            return
        for field in ("max_tokens", "max_context_tokens"):
            if computed.get(field) is not None:
                item[field] = computed[field]

    @classmethod
    async def _apply_group_token_aggregate(cls, item: dict, group: dict, members: list[str]) -> None:
        by_id = {model_id: _mutable(record) for model_id, record in model_catalog.current_snapshot().metadata.items()}
        cls._apply_group_token_aggregate_from_indices(item, group, members, by_id, {})

    @classmethod
    async def _build_models_from_routes(cls, snapshot=None) -> list[dict]:
        snapshot = snapshot or model_catalog.current_snapshot()
        model_list: list[dict] = []
        # snapshot 的嵌套结构被 model_catalog._freeze 冻成 MappingProxyType/tuple。
        # dict() 只做浅拷贝，嵌套字段（如 capabilities）仍是 mappingproxy，
        # 会随 item 一路带进 _models，最终 pydantic 序列化时抛
        # "Unable to serialize unknown type: <class 'mappingproxy'>"。
        # 用 _mutable 递归还原为可变 dict/list，从源头杜绝。
        by_id = {model_id: _mutable(item) for model_id, item in snapshot.metadata.items()}
        groups_by_id = {model_id: _mutable(item) for model_id, item in snapshot.group_metadata.items()}

        emitted_ids = set()
        for model_id in cls.all_model_ids():
            item = {
                "id": model_id,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "ai-lubricant",
            }
            # 有元数据则打上能力字段；没有就只留基础字段，不合成默认值。
            cls._apply_metadata_from_indices(item, by_id, groups_by_id)
            model_list.append(item)
            emitted_ids.add(model_id)

        # 自定义模型（组主名 + 别名）条目：解析索引按创建时间建，重名时先创建者胜。
        group_index = snapshot.group_index
        custom_emitted = set()
        for display_id, group in group_index.items():
            if display_id in custom_emitted:
                continue
            members = [m for m in group.get("models", []) if isinstance(m, str) and m and cls.has_model_route(m)]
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
            cls._apply_metadata_from_indices(item, by_id, groups_by_id)
            # 按取值模式（min/max/avg/model）聚合 max_tokens / max_context_tokens。
            # model 模式或 metadata_model 命中时直接用该真实模型原值。
            cls._apply_group_token_aggregate_from_indices(item, group, members, by_id, groups_by_id)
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
    async def get_models_response(cls, api_key: str | None = None) -> dict:
        """获取 OpenAI 格式公开模型列表；运行时方案降级节点不对客户端暴露。

        禁用过滤在此处按读取时状态现算，不烘进 _models —— 该缓存与管理端
        get_admin_models_response 共用，管理端要看全量（含禁用）。

        传 api_key 时额外套该 Key 的模型白/黑名单。名单过滤在此收口而非各调用点
        自行实现：被 Key 拉黑的成员从自定义模型的 members 数组里剔除；可供给性
        （内部 id + available_model_ids）同样对成员逐个过，避免被拉黑或落在已禁用
        渠道上的模型从成员数组漏给客户端。api_key=None 表示不做 Key 级过滤
        （内部/管理端调用）。

        白名单不在成员层重复套：组主名（含别名）过白名单后，组路由到哪个成员是
        选路决定、成员都随组一同可被请求，故成员只过「拉黑 + 可供给」两道门。
        若在成员层再套白名单，一个只把组主名写进白名单的 Key（用户口径最常见：
        「这个 Key 只许用 opus 组」）会让每个真实成员都被判不在白名单、整条组
        被丢弃，/chat/models 返回空——前端按 Key 拉模型下拉就一个都选不了
        （2026-11-05 自定义智能体第二步：whitelist=["opus"] 时模型空）。
        """
        await cls._ensure_models_fresh()
        available = cls.available_model_ids()
        key_filter = await config.Config.get_api_key_model_filter(api_key) if api_key else (set(), set())
        key_blacklist = key_filter[1]

        def _member_allowed(member: str) -> bool:
            """组成员可见性：非内部 + 可供给 + 不在 Key 黑名单。白名单由组主名把关，不在此处重复。"""
            if model_catalog.is_internal_model_id(member):
                return False
            if member not in available:
                return False
            if key_blacklist and member in key_blacklist:
                return False
            return True

        data = []
        for m in cls._models:
            model_id = m.get("id")
            if model_catalog.is_internal_model_id(model_id):
                continue
            if api_key is not None and not await config.Config.api_key_allows_model(api_key, model_id):
                continue
            if m.get("type") == "model_group":
                # 成员只过「拉黑 + 可供给」两道门（白名单由组主名在上一步把关）。
                # 仍要重写 models[]：原样透出会把落在禁用渠道上或被拉黑的成员漏给客户端。
                members = [member for member in (m.get("models") or []) if _member_allowed(member)]
                if not members:
                    continue
                item = dict(m)
                item["models"] = members
                data.append(item)
                continue
            if model_id not in available:
                continue
            data.append(dict(m))
        return {"object": "list", "data": data}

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
                "owned_by": "ai-lubricant",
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
    def get_model_routes(cls, model_id: str, include_disabled: bool = False) -> list[dict]:
        """扫各渠道 Channel.models，聚合出该模型的路由列表（等价旧 _model_routes[model_id]）。

        `include_disabled=True`：连停用行（enabled=False）也算——供管理端测试/探测用，
        与 `iter_model_candidates` 的同名参数、以及选路层 `include_disabled=is_test`
        对齐。正常对外请求不传（默认只认启用行）。
        """
        return [dict(row) for _prov, _pool, row in cls.iter_model_candidates(
            model_id, include_disabled=include_disabled)]

    @classmethod
    def get_runtime_routes_snapshot(cls) -> dict[str, list[dict]]:
        snapshot: dict[str, list[dict]] = defaultdict(list)
        for provider_name, pool in cls._provider_pools.items():
            channel = getattr(pool, "channel", None)
            if channel is None:
                continue
            for row in channel.models:
                if row.get("enabled") is False:
                    continue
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
        return [dict(row) for row in channel.models if row.get("enabled") is not False]

    @classmethod
    def all_model_ids(cls) -> set[str]:
        """所有渠道当前具备的公开模型名并集（替代旧 set(_model_routes)）。"""
        ids: set[str] = set()
        for pool in cls._provider_pools.values():
            channel = getattr(pool, "channel", None)
            if channel is not None:
                ids.update(
                    row.get("model_id") for row in channel.models
                    if row.get("model_id") and row.get("enabled") is not False
                )
        return ids

    @classmethod
    def _pool_can_serve(cls, pool) -> bool:
        """渠道是否有资格对外供给：渠道 enabled 且至少一个账号未禁用。

        与 _select_and_reserve_candidates 的 provider_disabled / account_disabled
        两道门同源（见该函数内注释），只是那里逐候选判定、这里整池判定。
        冻结/冷却不看：那是短时状态，模型本身仍然可用。
        """
        if pool is None:
            return False
        channel = getattr(pool, "channel", None)
        if channel is not None and not channel.enabled:
            return False
        clients = getattr(pool, "clients", None)
        if clients is None:
            return True
        return any(not client.disabled for client in clients)

    @classmethod
    def available_model_ids(cls) -> set[str]:
        """可对外供给的模型名并集：只取未禁用渠道 + 未禁用账号能跑的行。

        不进构建缓存、每次读取现算——渠道 enabled 开关与账号 switch off 都不会
        触发 _mark_models_dirty，烘进 _models 会一直返回旧结果。纯内存扫描。
        """
        ids: set[str] = set()
        for pool in cls._provider_pools.values():
            channel = getattr(pool, "channel", None)
            if channel is None or not cls._pool_can_serve(pool):
                continue
            ids.update(
                row.get("model_id") for row in channel.models
                if row.get("model_id") and row.get("enabled") is not False
            )
        return ids

    @classmethod
    def has_model_route(cls, model_id: str, available_only: bool = False) -> bool:
        """任一渠道是否具备该模型（替代旧 _model_routes.get(m) 真值门）。

        available_only=True 时只认未禁用渠道的未禁用账号，供对外模型列表使用。
        行级停用（enabled=False）的行不算具备——停用即不再对外供给。
        """
        for pool in cls._provider_pools.values():
            channel = getattr(pool, "channel", None)
            if channel is None:
                continue
            if available_only and not cls._pool_can_serve(pool):
                continue
            if any(
                row.get("model_id") == model_id and row.get("enabled") is not False
                for row in channel.models
            ):
                return True
        return False

    @staticmethod
    def _reset_models_fetch_proxy_decision() -> None:
        """拉模型前清掉上一次出站的代理决策——ContextVar 是 task 级的，
        不清就会把同一 task 里更早的认证/探测出站当成「本次拉模型的代理」。"""
        try:
            from providers.proxy_manager import reset_outbound_proxy
            reset_outbound_proxy()
        except Exception:
            pass

    @staticmethod
    def _models_fetch_proxy_decision() -> dict | None:
        """读取 ProxyManager 在真正出站前记下的代理决策（mode/proxy_config_id/前缀），
        供管理端排查「改了账号代理，拉模型到底走没走代理」。未出站（静态列表）返回 None。"""
        try:
            from providers.proxy_manager import take_outbound_proxy
            return take_outbound_proxy()
        except Exception:
            return None

    @classmethod
    async def fetch_provider_upstream_models(cls, provider_name: str, account_username: str = "") -> dict:
        """打上游拉全量模型列表，与 provider_models 表中该渠道已有行做 join，供管理端选择导入。

        每行同时返回：
          model_id = 库内现名（已入库时）；未入库时是去 owner/ 前缀的短名
          regex_model_id = 库内现名（已入库时）；未入库且配了规则时是套规则后的名字，
                        没配规则时与 model_id 同值
          is_regex = 规则是否命中这行（前端预览据此滤行，定时同步也用它筛）
        前端可通过开关在 model_id / regex_model_id 间切换显示，无需重新拉取上游。

        ``account_username`` 非空 = 只用这个账号（管理端「重新获取」按钮：上一步显示的
        就是它，重取必须还用它，否则换号后拉到的列表与用户看到的账号名对不上）。
        该账号取不到（禁用/初始化失败）时直接报错，不静默换号。
        """
        pool = cls.get_provider_pool(provider_name)
        if not pool:
            raise HTTPException(status_code=404, detail=f"渠道 '{provider_name}' 不存在")
        if not pool.clients:
            raise HTTPException(status_code=400, detail=f"渠道 '{provider_name}' 未配置任何账号")

        wanted = (account_username or "").strip()
        # 本次实际用来拉列表的账号：get_initialized_provider 是轮询挑号，调用方
        # 无从预知，只能在这里回读。账号多的渠道排查「拉到的模型不对/少了」时，
        # 前端要显示到底是哪个账号干的（备注优先，见 _account_display_name）。
        used_username = ""
        client = None
        if wanted:
            for c in pool.clients:
                if str(c.username or "").strip() != wanted:
                    continue
                if not c.provider.is_init():
                    try:
                        await asyncio.wait_for(c.provider.init_auth(False), timeout=30)
                    except asyncio.TimeoutError:
                        raise HTTPException(status_code=503, detail=f"账号 '{wanted}' 初始化超时，请稍后重试")
                    except Exception as e:
                        # 语义异常先收口写账号状态（凭证失效即落 _condition），
                        # 再把状态码归一成 404 抛给管理端——上游 401/403 不外泄，
                        # 否则前端拦截器见 401 就清 token 跳登录页，把管理员踢出控制台。
                        from providers.base import ChannelError
                        if isinstance(e, ChannelError):
                            pool.apply_channel_error(wanted, e)
                            raise normalize_upstream_http_error(
                                getattr(e, "status_code", 400) or 400,
                                str(getattr(e, "detail", e)) or "初始化失败",
                            ) from e
                        raise HTTPException(status_code=503, detail=f"账号 '{wanted}' 初始化失败: {e}")
                if not c.provider.is_init():
                    raise HTTPException(status_code=503, detail=f"账号 '{wanted}' 未完成初始化，请重新登录后再试")
                c.auth_ok = True
                c.auth_checked_at = time.time()
                c.auth_error = ""
                client = c.provider
                used_username = str(c.username or "")
                break
            if client is None:
                raise HTTPException(status_code=400, detail=f"渠道 '{provider_name}' 下找不到账号 '{wanted}'")
        else:
            client = await pool.get_initialized_provider()
            if client is not None:
                used_username = str(getattr(client, "username", "") or "")
        if client is None:
            # 定时 init 失败/被跳过（渠道禁用、账号 switch off、登录一次性失败）后池里可能没有
            # 已初始化账号；拉模型列表属 Path A（bypass 渠道/账号开关），先按需兜底初始化，
            # 避免"init 失败过一次就永远拉不到模型列表"的死锁。
            last_init_error = ""
            for c in pool.clients:
                if c.disabled:
                    continue
                # 凭证失效态跳过：init_auth 会拿死 refresh_token 换票，30s 超时才报错。
                if getattr(c, "condition_kind", "") == "credential":
                    continue
                try:
                    await asyncio.wait_for(c.provider.init_auth(False), timeout=30)
                    if c.provider.is_init():
                        c.auth_ok = True
                        c.auth_checked_at = time.time()
                        c.auth_error = ""
                        client = c.provider
                        used_username = str(c.username or "")
                        break
                except asyncio.TimeoutError:
                    last_init_error = "初始化超时"
                    logger.warning(f"[{provider_name}] 兜底初始化账号 {c.username} 超时")
                except Exception as e:
                    last_init_error = str(e)
                    logger.warning(f"[{provider_name}] 兜底初始化账号 {c.username} 失败: {e}")
        logger.debug(f"获取 {provider_name} 上游模型列表, {client}...")
        if client is None:
            # 全部账号被禁用时不能报"均未完成初始化"——真实原因是手动关了开关。
            if all(c.disabled for c in pool.clients):
                raise HTTPException(
                    status_code=400,
                    detail=f"渠道 '{provider_name}' 的账号已全部禁用，请先启用任一账号",
                )
            detail = f"渠道 '{provider_name}' 没有可用账号（均未完成初始化）"
            if last_init_error:
                detail += f"，最后错误: {last_init_error}"
            raise HTTPException(status_code=503, detail=detail)

        # 标记只代表本次调用的结果，调用前清掉上一轮残留。
        client._last_fetch_models_error = ""
        cls._reset_models_fetch_proxy_decision()
        try:
            models = await client.fetch_upstream_model_list()
        except Exception as e:
            # 与上面 init 路径同一道防线：代码渠道 spec 的 fetch_models 可能直接抛
            # ChannelError（如 OfficeAce 网关凭据被拒 → CredentialInvalid 401）。
            # 裸 401/403 穿到管理端会被前端拦截器当成管理员登录过期，清 token 踢出
            # 控制台。语义异常先收口写账号状态（凭证失效即落 _condition，与聊天/体检
            # 同权），再把状态码归一成 404 抛给管理端（detail 保留原始原因）。
            from providers.base import ChannelError
            if isinstance(e, ChannelError):
                if used_username:
                    pool.apply_channel_error(used_username, e)
                raise normalize_upstream_http_error(
                    getattr(e, "status_code", 400) or 400,
                    str(getattr(e, "detail", e)) or "上游模型列表获取失败",
                ) from e
            raise
        # 可信度只看渠道报的失败标记（与 refresh_models 同一口径），**不看列表空不空**：
        # 有标记 = 本次拉取不可信。有几个 spec（qoderwork / joycode / catpaw / agnes /
        # xiaoban）失败时会静默回落内置静态表，静态表没有倍率/窗口字段；这里若只在
        # 「列表为空」时才看标记，兜底表就会被当成上游真实目录返回给管理端预览——
        # 有模型、没倍率、也没有任何报错（2026-12-07 用户实报）。
        fetch_err = getattr(client, "_last_fetch_models_error", "") or ""
        if fetch_err:
            logger.warning(f"[{provider_name}] 上游模型列表获取失败: {fetch_err}")
            raise HTTPException(status_code=502, detail=f"上游模型列表获取失败: {fetch_err}")
        if not models:
            # 上游正常返回空列表（本次没有模型）：返回空列表给前端，不报错。
            logger.info(f"[{provider_name}] 上游返回空模型列表，返回空列表给前端")
            return {"provider": provider_name, "account": used_username, "upstream_models": []}

        existing_rows = await PostgresClient.list_provider_models(provider_name)
        # provider_models 行以 upstream_model_id 为键
        tracked_map = {r["upstream_model_id"]: r["model_id"] for r in existing_rows}

        return {
            "provider": provider_name,
            "account": used_username,
            "upstream_models": cls._build_upstream_model_rows(provider_name, models, tracked_map),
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
    async def refresh_models(cls, sync_upstream: bool = True, *, notify_model_changes: bool = False,
                             only_provider: str | None = None):
        """刷新模型列表。``only_provider`` 为空 = 全量；指定 = 只刷这一个渠道。

        语义：
        1. sync_upstream=True 时，每个 auto_update_models=True 的渠道：拉上游，信任渠道模型列表，将新 upstream 自动加入 provider_models。
        2. 从 provider_models 重建运行时 _model_routes。
        3. /v1/models 响应只从 routes 中返回有显式 model_metadata 的模型。

        ``notify_model_changes``：只在自动拉取（定时循环 refresh_models_loop）时为 True，
        拉到实际增删模型时落通知中心。手动「刷新模型」/保存账号/启动初始化都保持默认 False，
        不打扰用户（需求：自动拉取的增删才通知，手动拉取不通知）。

        ``only_provider``：**局部事件必须传它**（加/删账号、改单渠道配置、重建单个池、
        管理端单渠道刷新）。不传就是全量扫——一次全量 = 遍历所有渠道打上游 + 全渠道 DB 读写，
        把它挂在「动一个账号」这种局部事件上会造成 CPU/DB 全量风暴（2026-11-30 实锤：
        scheduler CPU 常驻 17~22%、PG 查询变慢）。全量只该由定时循环/手动「刷新全部」触发。
        """
        # 定向：只处理指定渠道；否则遍历全部。provider_scope 是「要扫哪些渠道」的唯一开关，
        # 循环体内部另有 targets=模型映射，二者不冲突（这里用独立名字避免遮蔽）。
        provider_scope = [only_provider] if only_provider is not None else cls.get_provider_names()
        # 本轮是否真有模型行增删改（按渠道记）：只有变化了才广播 EVENT_MODEL，
        # 100+ 渠道全量同步时不能每轮广播风暴；无变化的渠道等 60s/5min 对账即可。
        _changed: set[str] = set()
        if sync_upstream:
            for provider_name in provider_scope:
                pool = cls.get_provider_pool(provider_name)
                if not pool:
                    continue
                # 工具型渠道（SEARCH_CHANNEL=True，纯搜索/抓取 API）没有账号，没有账号池
                # 可挑：模型行由 spec 自己声明，这里直接用渠道级实例拉，不跳过同步。
                if not pool.clients and not cls._channel_is_tool_only(provider_name):
                    continue

                any_provider = pool.clients[0].provider if pool.clients else pool.tool_client()

                auto_update_models = getattr(any_provider, "auto_update_models", True)
                if not auto_update_models:
                    # logger.debug(f"{provider_name} auto_update_models=False，跳过上游拉取")
                    continue

                try:
                    client = await pool.get_initialized_provider()
                    if client is None:
                        continue
                    # 标记只代表本次调用的结果，调用前清掉上一轮残留（代码渠道的
                    # fetch_models 由作者实现，不一定成功时清空）。
                    client._last_fetch_models_error = ""
                    cls._reset_models_fetch_proxy_decision()
                    upstream = await client.fetch_upstream_model_list()
                except Exception as exc:
                    # 语义异常收口写账号状态（凭证失效即落 _condition），与聊天/体检同权；
                    # 非语义异常只记日志。fetch_models 本身普遍吞成静态表（设计如此），
                    # 但真抛出来的语义异常不能丢——否则凭证死号拉模型时反复撞墙不进态。
                    from providers.base import ChannelError
                    if isinstance(exc, ChannelError):
                        uname = getattr(client, "username", "") if client else ""
                        if uname:
                            pool.apply_channel_error(uname, exc)
                    logger.error(f"获取 {provider_name} 上游模型列表失败: {traceback.format_exc()}")
                    continue

                # 本次拉取可不可信，只看渠道报的失败标记：请求/取值任一步抛异常都会写它。
                # 有标记 = 本次不可信，整轮不增、不改、不删（一次网络抖动不该清空模型表）；
                # 没标记 = 正常返回，返回什么就按什么处理，空列表也照常对账（含全量下线）。
                fetch_err = getattr(client, "_last_fetch_models_error", "") or ""
                if fetch_err:
                    logger.warning(
                        f"[{provider_name}] 上游模型列表拉取失败，跳过本轮同步（不增/不改/不删）: {fetch_err}"
                    )
                    continue

                # 本轮拉取可信（上面已放过失败标记）：记下「最近一次从上游拉取」的时间。
                # 拉不到/报错的分支直接 continue，不写这里——时间戳代表的是成功的拉取。
                await PostgresClient.touch_provider_models_synced_at(provider_name)

                existing = await PostgresClient.list_provider_models(provider_name)
                existing_map = {r["upstream_model_id"]: r["model_id"] for r in existing}
                existing_ids = set(existing_map)
                # 行内 extra_config（max_tokens / thinking / client_preset / 行级 enabled 开关）
                # 改名时原样保留——upsert 的 ON CONFLICT 会用传入值整覆盖，不传就清空。
                existing_extra = {r["upstream_model_id"]: (r.get("extra_config") or {}) for r in existing}
                # 与管理端「获取上游模型」同一份整形结果（_build_upstream_model_rows）：
                # 每行带 upstream_model_id / model_id / regex_model_id / is_regex 四个字段。
                # 已入库行两个名字都=库内现名（规则不追溯改名）。
                rows = cls._build_upstream_model_rows(provider_name, upstream or [], existing_map)
                upstream_ids = {row["upstream_model_id"] for row in rows}
                # 定时任务不看任何「开关」（那是前端显示态），只看渠道配没配规则：
                # 配了 → 只保留 is_regex=true 的行，名字取 regex_model_id；
                # 没配 → 全量保留，名字取 model_id。
                # 已入库行两个字段都=库内名 → 走哪个都不改名。
                #
                # 删除口径（2026-10 改）：规则对已入库行同样生效——库里某行不再命中规则，
                # 本轮直接删；上游本轮没有的行也本轮直接删。不再「已入库永远保留 / 连续两轮
                # 确认」。手填配置靠墓碑在模型回来时复活，不靠「不删」来保护。
                if cls._channel_has_rewrite_rules(provider_name):
                    targets = {
                        row["upstream_model_id"]: (
                            row["regex_model_id"] if row["is_regex"] else row["model_id"]
                        )
                        for row in rows
                        if row["is_regex"]
                    }
                else:
                    targets = {row["upstream_model_id"]: row["model_id"] for row in rows}
                kept_ids = set(targets)
                to_add = kept_ids - existing_ids
                # to_remove = 库里有、本轮 targets 里没有的行。两种来源都算：
                # 其一，上游本轮没返回（瞬时下线 / 账号轮询可见集合不同）；
                # 其二，配了规则但已入库行不再命中（规则改版 / 倍率漂出阈值）。
                # 删行前手填配置进墓碑，模型回来走 to_add 时复活——这是手填值保护的唯一
                # 机制（不再靠「不删」保护）。拉取失败的那轮走上面的 continue，不碰库。
                to_remove = existing_ids - kept_ids

                # 每行上游展示键：to_add 落库时带进 extra_config，否则定时同步新增的行
                # 「其他信息」永远空（手动导入路径是前端带 extra_config）。
                # 只作用于新增行：已入库行的 extra_config 归管理端所有，同步整行不碰。
                # 倍率不在展示键里——它是独立列 cost_multiplier，单独写（见下）。
                info_by_uid = {row["upstream_model_id"]: cls._display_info_from_row(row) for row in rows}
                # 积分倍率独立列：上游本轮声明了的才带键（没声明 = 不覆盖、不臆造）。
                mult_by_uid = {
                    row["upstream_model_id"]: row["cost_multiplier"]
                    for row in rows if "cost_multiplier" in row
                }
                # 纯新增行没有用户值要保护，落上游声明的窗口口径（行顶层已由
                # _window_info_from_model 平铺）无害；真下线又回来的模型也借此补回上游窗口。
                add_window_by_uid = {
                    row["upstream_model_id"]: {
                        k: row[k] for k in ("max_context_tokens", "max_tokens") if k in row
                    }
                    for row in rows
                }

                for uid in to_add:
                    # 优先级：上游窗口 < 上游展示键 < 墓碑里的手填配置（手填值复活，绝不被
                    # 上游值静默覆盖——这是本次修「设置过段时间被清掉」的最后一道兜底）。
                    # 名字同理：墓碑存了删行前的 model_id 就按它复活——手改名（如
                    # custom-name）不能因为「规则改版 → 行被删 → 又回来重建」这条
                    # 链被冲回规则算出的名字。
                    tomb = (cls._model_sync_deleted_extra.get(provider_name) or {}).pop(uid, None)
                    tomb_cfg = tomb[1] if tomb else None
                    tomb_model_id = (tomb[2] if tomb and len(tomb) > 2 else None) or ""
                    restore_name = tomb_model_id.strip() or targets[uid]
                    extra = {
                        **(add_window_by_uid.get(uid) or {}),
                        **(info_by_uid.get(uid) or {}),
                        **(tomb_cfg or {}),
                    }
                    await PostgresClient.upsert_provider_model(
                        provider_name, uid, restore_name, extra_config=extra,
                        cost_multiplier=mult_by_uid.get(uid),
                        cost_multiplier_set=uid in mult_by_uid,
                    )
                for uid in to_remove:
                    # 删行前把手填配置（非下划线键）**和当前 model_id** 存进墓碑：模型若
                    # 再回来，to_add 时原值/原名复活。一轮即删意味着规则改版 / 瞬时下线都会
                    # 走这条路——不存名字，手改名就永久丢了。真·永久下线的墓碑由 TTL 清理。
                    user_cfg = {
                        k: v for k, v in (existing_extra.get(uid) or {}).items()
                        if not str(k).startswith("_")
                    }
                    tombstones = cls._model_sync_deleted_extra.setdefault(provider_name, {})
                    tombstones[uid] = (time.time(), user_cfg, existing_map.get(uid, ""))
                    await PostgresClient.delete_provider_model(provider_name, uid)

                # 已入库行的倍率刷新（to_add 已在上一段落了独立列）：上游本轮声明了倍率
                # 就覆盖库内值——倍率是会改动的（模型转限时免费再恢复、积分活动调档），
                # 用户要看到最新值；上游没声明就留空/不动。与手填框的「上游覆盖」口径一致。
                # 只刷本轮保留的已入库行（tracked + 本轮可见 + 命中规则），不碰 to_remove。
                for uid, mult in mult_by_uid.items():
                    if uid not in existing_ids or uid in to_add or uid in to_remove:
                        continue
                    await PostgresClient.update_provider_model_cost_multiplier(
                        provider_name, uid, mult,
                    )

                # 墓碑 TTL 清理：真·永久下线的模型删行后墓碑会一直留着，按 7 天到期清掉，
                # 不让 dict 无限长。to_add 复活时已 pop，这里只兜底清过期的。
                tombstones = cls._model_sync_deleted_extra.get(provider_name)
                if tombstones:
                    cutoff = time.time() - cls.MODEL_SYNC_TOMBSTONE_TTL_SECONDS
                    stale = [uid for uid, entry in tombstones.items() if entry[0] < cutoff]
                    for uid in stale:
                        tombstones.pop(uid, None)
                    if not tombstones:
                        cls._model_sync_deleted_extra.pop(provider_name, None)

                if to_add or to_remove:
                    logger.debug(
                        f"{provider_name} 同步：上游 {len(upstream_ids)} 个，"
                        f"新增 {len(to_add)} 个，"
                        f"删除 {len(to_remove)} 个（上游下线或不再命中规则），表中原有 {len(existing_ids)} 个"
                    )
                    # 实际增删改了模型行 → 记「最近一次修改模型」。定时/手动同步都算修改。
                    await PostgresClient.touch_provider_models_updated_at(provider_name)
                    _changed.add(provider_name)
                    # 模型增删通知只走自动拉取（notify_model_changes=True，仅定时循环传）：
                    # 手动刷新/保存账号/启动初始化都不发，避免手动操作打扰。拆成
                    # model.added / model.removed 两类，订阅时可只盯新增或只盯下线。
                    if notify_model_changes:
                        try:
                            added = sorted(targets[uid] for uid in to_add)
                            removed = sorted(existing_map[uid] for uid in to_remove)
                            from user_platform.notify_core import emit_supplier_event
                            if added:
                                await emit_supplier_event(
                                    "model.added",
                                    provider_name,
                                    params={"provider_name": provider_name, "models": added, "count": len(added)},
                                    severity="info",
                                    kind="model",
                                    source="model_catalog",
                                    title=f"{config.Config.provider_display_name(provider_name)} 新增 {len(added)} 个模型",
                                    message=f"渠道 {config.Config.provider_display_name(provider_name)} 自动拉取新增模型：{'、'.join(added)[:200]}",
                                    dedupe_key=f"model_added:{provider_name}",
                                    dedupe_window_seconds=3600,
                                )
                            if removed:
                                await emit_supplier_event(
                                    "model.removed",
                                    provider_name,
                                    params={"provider_name": provider_name, "models": removed, "count": len(removed)},
                                    severity="info",
                                    kind="model",
                                    source="model_catalog",
                                    title=f"{config.Config.provider_display_name(provider_name)} 下线 {len(removed)} 个模型",
                                    message=f"渠道 {config.Config.provider_display_name(provider_name)} 自动拉取下线模型：{'、'.join(removed)[:200]}",
                                    dedupe_key=f"model_removed:{provider_name}",
                                    dedupe_window_seconds=3600,
                                )
                        except Exception as e:
                            logger.warning(f"模型列表更新通知写入失败: {e}")

        if only_provider is not None:
            # 定向：复用 reload_channel_models（register + prune + 置脏）。/v1/models
            # 走惰性重建（get_models_response → _ensure_models_fresh 只看脏标记），
            # 这里不强制 rebuild_model_response_cache()——避免复用一套早已存在的机制。
            rows = await PostgresClient.list_provider_models(only_provider)
            cls.reload_channel_models(only_provider, rows)
            # 广播给其它实例（gateway / scheduler）：它们不拉上游，只靠事件/对账拿到模型行。
            # 不广播时「管理端点刷新模型」只改了 main 自己，请求面最长等 5 分钟对账——
            # 新模型在网关眼里 404、下线模型仍被选路。保存模型行的几个端点早就广播了
            # （admin._reload_provider_models_local），这里是漏网的一条。
            if only_provider in _changed:
                try:
                    import runtime_sync

                    await runtime_sync.publish(runtime_sync.EVENT_MODEL, only_provider)
                except Exception as exc:  # noqa: BLE001 — 广播失败由 60s 对账兜底
                    logger.warning(f"[{only_provider}] 模型变更广播失败: {exc}")
            return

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
                cls._prune_account_freezes_for_channel(provider_name, pool, channel)
        await cls.rebuild_model_response_cache()
        # 定时全量同步同样要广播：逐个本轮有增删改的渠道发 EVENT_MODEL，让请求面
        # 立刻重灌模型行（否则新模型要等 5 分钟对账才可见）。无变化的渠道不发。
        for provider_name in _changed:
            try:
                import runtime_sync

                await runtime_sync.publish(runtime_sync.EVENT_MODEL, provider_name)
            except Exception as exc:  # noqa: BLE001 — 广播失败由对账兜底
                logger.warning(f"[{provider_name}] 模型变更广播失败: {exc}")

    @staticmethod
    def _route_row_from_db(r: dict) -> dict:
        """把 provider_models 单行 DB 记录转成 Channel.models 的运行时 row。

        停用行（enabled=False）照常带 enabled 字段灌进表——Channel.models 是渠道
        模型全量真相源；各扫描方（iter_model_candidates 等）按 enabled 过滤。
        """
        extra = r.get("extra_config")
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except (TypeError, ValueError):
                extra = {}
        if not isinstance(extra, dict):
            extra = {}
        return {
            "provider": r["provider"],
            "model_id": r["model_id"],
            "upstream_model_id": r["upstream_model_id"],
            "extra_config": extra,
            "client_preset": extra.get("client_preset"),
            "enable_1m_context": bool(extra.get("enable_1m_context")),
            "enabled": r.get("enabled") is not False,
            # 积分倍率独立列（provider_models.cost_multiplier）原样带上：展示/统计用，
            # 运行时选路不读它。None = 上游没声明且没手填。
            "cost_multiplier": r.get("cost_multiplier"),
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
        cls._prune_account_freezes_for_channel(provider_name, pool, channel)
        cls._mark_models_dirty()

    @classmethod
    def _prune_account_freezes_for_channel(cls, provider_name: str, pool, channel) -> None:
        """模型表灌入后，清掉该渠道各账号里指向「已不在模型表」的模型冻结条目。

        模型被删/改名后其冻结条目会成为幽灵：账号一直显示 model_frozen，探测也无从下手
        （选路里没这个模型）。这里按最新模型表求差集清内存桶，并同步清 Redis 兜底键。
        用户明确要求：更新模型列表 / 删除模型都要清掉对应冻结关系。
        """
        if pool is None or channel is None:
            return
        valid = {row.get("model_id") for row in getattr(channel, "models", []) if row.get("model_id")}
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        for client in getattr(pool, "clients", []):
            # pool.clients 常规是 AccountClient；对不实现 prune 的测试替身/异类对象宽容跳过。
            prune = getattr(client, "prune_freeze_for_models", None)
            if not callable(prune):
                continue
            removed = prune(valid)
            if not removed:
                continue
            logger.info(
                f"[{provider_name}] 账号 {client.username} 因模型下线清除冻结: {removed}"
            )
            if loop is not None:
                for mid in removed:
                    asyncio.create_task(
                        RedisLimitBackend.clear_account_model_cooldown(provider_name, client.username, mid)
                    )

    @classmethod
    def iter_model_candidates(cls, model_id: str, include_disabled: bool = False):
        """遍历所有渠道，产出能跑该 model_id 的 (provider_name, pool, row)。纯内存扫描，零查库。

        行级停用（enabled=False）默认跳过——停用即「不再使用」：不路由、不进
        对外模型列表。include_disabled=True 供测试/探测路径（is_test/is_probe），
        与渠道级 enabled 开关的旁路先例对齐（见 _collect_candidates 内注释）。
        """
        for provider_name, pool in cls._provider_pools.items():
            channel = getattr(pool, "channel", None)
            if channel is None:
                continue
            for row in channel.models:
                if row.get("model_id") == model_id:
                    if row.get("enabled") is False and not include_disabled:
                        continue
                    yield provider_name, pool, row

    @classmethod
    def apply_auth_state_event(cls, provider: str, username: str, *, ok: bool,
                               error: str = "", checked_at: float = 0) -> None:
        """pubsub 事件：把 Redis 里的最新认证结果落到本实例内存。

        拆分部署下认证只由 scheduler 进程做（init_all → recheck_auth），结果写
        Redis 后广播；请求面进程收到即更新内存 auth_ok/auth_error，管理端状态与
        选路判据与其他进程一致。
        """
        client = cls._find_account_client(provider, username)
        if client is None:
            return
        client.auth_ok = bool(ok)
        client.auth_error = error or ""
        client.auth_checked_at = float(checked_at or 0)

    @classmethod
    def apply_cooldown_event(cls, provider: str, username: str, model_id: str | None, until: float | None, reason: str = "", category: str = "") -> None:
        """pubsub 冻结事件落到对应 AccountClient 的内存状态桶。

        until=None 表示永久冻结（Redis 无 TTL key）；float>0 表示临时到期点。
        category 决定落点：credential/quota → 条件态桶（_condition）；其余 → 时间冻结桶。
        """
        client = cls._find_account_client(provider, username)
        if client is None:
            return
        if category in ("credential", "quota"):
            # 条件态不随 TTL 到期清除，直接铺 _condition。
            client.set_condition_raw(kind=category, reason=reason)
            return
        if until is None:
            # 永久冻结
            client.freeze(kind="account_model" if model_id else "account",
                          model_id=model_id, seconds=None,
                          reason=reason or LEGACY_PERMANENT_FREEZE_REASON,
                          category=category)
            return
        if until <= time.time():
            return
        if model_id:
            client.set_freeze_state_raw(model_untils={model_id: until}, reason=reason, category=category)
        else:
            client.set_freeze_state_raw(account_until=until, reason=reason, category=category)

    @classmethod
    def clear_cooldown_event(cls, provider: str, username: str, model_id: str | None = None,
                             condition_kind: str | None = None) -> None:
        """pubsub 解冻事件：模型级只清该模型；账号级清整账号（含时间冻结 + 条件态）。

        ``condition_kind`` 三态，必须与发起方**实际清了什么**对齐：
        - ``None``（旧事件 / 整账号恢复）：清全部条件态（``clear_credential_condition``
          与「强制置为可用」都是这个语义）；
        - ``"quota"`` / ``"credential"``：只清这类，另一类原样保留；
        - ``""``：本次只解了时间冻结、没动条件态，条件态一个字都不碰。

        收窄的价值：签到 ok 只该清 quota。若顺带把 credential 也清了，「凭证已死、只是
        STS 窗口内聊天仍成功」的账号会在其它实例上被误放行，接着每轮各撞一次墙。
        """
        client = cls._find_account_client(provider, username)
        if client is None:
            return
        if model_id is not None:
            client.unfreeze(kind="account_model", model_id=model_id)
            return
        client.unfreeze(kind="account")
        if condition_kind is None:
            client.clear_condition()
        elif str(condition_kind).strip():
            client.clear_condition(str(condition_kind).strip())

    @classmethod
    def _model_tpm_mirror_key(cls, provider_name: str, model_id: str) -> str:
        """本机冷却镜像 key：模型 TPM 按 (渠道, 模型) 隔离，渠道之间互不影响。"""
        return f"{provider_name}:{model_id}"

    @classmethod
    def _is_model_tpm_cooling(cls, provider_name: str, model_id: str, now: float | None = None) -> bool:
        now = now or time.time()
        key = cls._model_tpm_mirror_key(provider_name, model_id)
        until = cls._model_tpm_cooldowns.get(key)
        if not until:
            return False
        if until <= now:
            cls._model_tpm_cooldowns.pop(key, None)
            return False
        return True

    @classmethod
    def apply_model_tpm_cooldown_event(cls, provider_name: str, model_id: str, until: float) -> None:
        if not provider_name or not model_id:
            return
        key = cls._model_tpm_mirror_key(provider_name, model_id)
        if until > time.time():
            cls._model_tpm_cooldowns[key] = until
        else:
            cls._model_tpm_cooldowns.pop(key, None)

    @classmethod
    def clear_model_tpm_cooldown_event(cls, provider_name: str, model_id: str) -> None:
        """pubsub model_tpm 回源发现 Redis 已无该冻结节时，清本实例内存冷却。"""
        if not provider_name or not model_id:
            return
        cls._model_tpm_cooldowns.pop(cls._model_tpm_mirror_key(provider_name, model_id), None)

    @classmethod
    async def restore_model_tpm_cooldowns(cls, replace: bool = False) -> None:
        """按仍存活的 Redis 冻结节恢复 (渠道, 模型) 冷却；不进入请求热路径。

        ``replace=True`` 时以 Redis 为权威整表重建（60s 对账用）。整表替换前的
        扫描失败必须上抛——扫描失败的 [] 一旦替换会把所有活冻结误清。``refresh_models``
        等路径写镜像前会把 Redis 键 await 落地（见 _freeze_account_model），所以整表
        替换不会误清刚写入的项；``replace=False``（逐池回灌/启动）只加不清。
        """
        freezes = await RedisLimitBackend.list_model_tpm_freezes(strict=replace)
        now = time.time()
        rebuilt: dict[str, float] = {}
        for provider_name, model_id, ttl in freezes:
            if provider_name and model_id and ttl > 0:
                rebuilt[cls._model_tpm_mirror_key(provider_name, model_id)] = now + ttl
        if replace:
            cls._model_tpm_cooldowns = rebuilt
        else:
            cls._model_tpm_cooldowns.update(rebuilt)

    @classmethod
    def _model_tpm_limit(cls, provider_name: str, model_id: str) -> int:
        """取该渠道自己对某模型的 TPM 限额（渠道「限流策略」·每模型 TPM）；零数据库、零 Redis。

        模型 TPM 是渠道自己的配额：只约束本渠道对模型的消耗，与其他渠道无关；
        渠道禁用时其限额自然不参与任何在途请求（它没有候选流量）。
        """
        if not provider_name or not model_id:
            return 0
        policy = get_effective_provider_policy_sync(provider_name)
        limit = int(policy.get("model_tpm") or 0)
        if limit <= 0:
            cfg = config.Config.get_providers_snapshot().get(provider_name, {})
            limit = int(cfg.get("rate_limit", {}).get("tpm_per_model", 0) or 0)
        return limit

    @classmethod
    async def _model_tpm_available(cls, provider_name: str, model_id: str) -> bool:
        """选路热路径仅看本进程冷却镜像，不查询 Redis。"""
        return not cls._is_model_tpm_cooling(provider_name, model_id)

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
        model_limit = cls._model_tpm_limit(provider_name, model_id)
        if account_client is not None:
            tpm_result = await LimitManager.record_tpm_and_maybe_freeze(
                account_client, model_id, tokens, model_limit
            )
        else:
            model_window = await LimitManager.record_model_tokens(provider_name, model_id, tokens)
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
                cls._model_tpm_cooldowns[cls._model_tpm_mirror_key(provider_name, model_id)] = until
                try:
                    import runtime_sync
                    asyncio.create_task(runtime_sync.publish(
                        runtime_sync.EVENT_COOLDOWN,
                        f"model-tpm:{provider_name}:{model_id}",
                        extra={
                            "scope": "model_tpm",
                            "provider": provider_name,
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
        # 正常请求的失败唯一在渠道入口进入一次：全平台单一计数 +1。
        # record_account_failure 随后只更新账号统计，不能在两层重复加。
        cls.record_session_failure(None, provider_name, username)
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
    def record_account_success(cls, provider_name: str | None, username: str | None, model_id: str | None = None, session_id: str | None = None, upstream_model_id: str | None = None, duration_ms: int = 0, session_route_model: str | None = None, routed_model: str | None = None) -> None:
        """记录一次账号级成功（流式/非流式均计），用于账号级错误率分母。
        与 record_channel_ttft 职责分离：TTFT 仍只在首 token 记，本方法记全量成功。
        成功清零连续失败计数，并记录 session 亲和与全局同上游模型亲和。"""
        if cls._score_enabled(provider_name):
            client = cls._find_account_client(provider_name, username)
            if client is not None:
                client._stats.record_success(time.time())
        # 成功即证明账号可达：自动解除临时/永久冻结及熔断状态；disabled（账号开关关闭）不受影响。
        pool = cls._provider_pools.get(provider_name)
        if pool is not None and hasattr(pool, "clear_runtime_freeze_on_success"):
            pool.clear_runtime_freeze_on_success(username, model_id)
        cls._incr_daily_outcome(provider_name, username, success=True)
        cls.record_session_success(
            session_id, provider_name, username, model_id, route_model_id=session_route_model,
            routed_model=routed_model or upstream_model_id or model_id,
        )
        cls.record_upstream_model_affinity(upstream_model_id, provider_name, username)
        cls.record_short_term_outcome(provider_name, username, success=True, duration_ms=duration_ms)

    @classmethod
    def record_account_failure(cls, provider_name: str | None, username: str | None, reason: str = "", session_id: str | None = None) -> None:
        """记录一次账号级失败，用于账号级错误率分子。渠道级冻结逻辑仍由 record_channel_failure 处理。
        账号级失败累加连续失败计数，**只用于评分降权**（选号时不选），不触发冻结；
        全平台单一失败计数由 record_channel_failure 唯一累加，避免同一错误在渠道/账号两层重复计数；
        短期窗口记失败。"""
        if cls._score_enabled(provider_name):
            client = cls._find_account_client(provider_name, username)
            if client is not None:
                client._stats.record_failure(
                    time.time(),
                    account_level=cls._is_account_level_failure(reason),
                )
        cls._incr_daily_outcome(provider_name, username, success=False)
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
    def record_session_success(cls, session_id: str | None, provider_name: str | None, username: str | None, model_id: str | None = None, route_model_id: str | None = None, routed_model: str | None = None) -> None:
        """记录 session → 账号亲和（成功后该 session 倾向复用同一账号），并清零全平台失败计数。

        亲和仍按 session 隔离（无 session 头不记亲和）；全平台失败计数是单一计数器，
        任一请求成功即清零（与账号级 _consecutive_failures「一次成功即清零」对称）。

        同时对开启 session_pin 的渠道**钉住**这次成功命中的账号（见 _pin_session_account）。"""
        cls._session_failures.pop(cls._GLOBAL_FAILURE_BUCKET, None)
        if not session_id:
            return
        now = time.time()
        cls._session_affinity[session_id] = {
            "account_key": cls._account_key(provider_name, username),
            "last_success_ts": now,
            "model": model_id or "",
        }
        cls._pin_session_account(session_id, provider_name, username, now)
        cls._remember_session_route(
            session_id, provider_name, username, route_model_id or model_id, now,
            routed_model=routed_model or model_id,
        )

    # ── 会话→账号硬绑定（session_pin）──────────────────────────────

    @classmethod
    def _provider_pins_session(cls, provider_name: str | None) -> bool:
        """该渠道是否要求「一段对话只走一个账号」。

        两个开关任一为真即生效：spec 类上的 ``PIN_SESSION_ACCOUNT``（代码渠道，跟着源码走）
        或渠道配置里的 ``session_pin``（不改源码就能开）。渠道不存在时按关闭处理——
        默认行为完全不变，只有显式开启的渠道才受硬绑定约束。
        """
        if not provider_name:
            return False

        def _truthy(value) -> bool:
            return value is True or str(value).strip().lower() in ("1", "true", "yes", "on")

        pool = cls._provider_pools.get(provider_name)
        if pool is None:
            return False
        # 首选 spec 类上声明的开关（代码渠道由作者在源码里写，跟着渠道代码版本走，
        # 不依赖管理端表单是否接受自定义字段）。
        client_class = getattr(pool, "client_class", None)
        spec_class = getattr(client_class, "spec", None)
        if spec_class is not None and _truthy(getattr(spec_class, "PIN_SESSION_ACCOUNT", False)):
            return True
        # 次选渠道配置 session_pin（非代码渠道 / 想不改源码就开的情况）。
        channel = getattr(pool, "channel", None)
        if channel is None:
            return False
        try:
            return _truthy(channel.get("session_pin", False))
        except Exception:  # noqa: BLE001 - 渠道配置读取失败按关闭处理
            return False

    # ── 会话→线路记忆（渠道+账号+模型）──────────────────────────────

    @classmethod
    async def _provider_allows_session_sticky_route(cls, provider_name: str | None, body: dict | None) -> bool:
        """该渠道是否允许「会话线路硬钉」。

        判定权在 spec：只有 spec 定义了 ``allow_session_sticky_route(p, body)`` 方法才可能
        硬钉（适配器只在声明时注入该方法），调用时把本次请求 body 原样传进去，spec 自己
        判断（例如只允许新会话、或按消息长度/客户端类型决定）。未定义该方法的渠道不硬钉。
        """
        if not provider_name:
            return False
        pool = cls._provider_pools.get(provider_name)
        if pool is None:
            return False
        client_class = getattr(pool, "client_class", None)
        if client_class is None:
            return False
        # 仅 spec 适配器会在声明钩子时注入该方法；未声明 → getattr 为 None → 不硬钉。
        method = getattr(client_class, "allow_session_sticky_route", None)
        if method is None:
            return False
        try:
            # 用渠道池里的第一个实例调（spec 钩子第一参是渠道实例 p）。
            client = pool.clients[0] if getattr(pool, "clients", None) else None
            provider = getattr(client, "provider", None) if client is not None else None
            if provider is None:
                provider = pool.tool_client()
            result = method(provider, body)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:  # noqa: BLE001 - 钩子抛错按不允许硬钉处理
            logger.warning("[会话线路] spec allow_session_sticky_route 判定失败，按不允许处理 provider={}", provider_name)
            return False


    @classmethod
    def _session_routes_cache_key(cls, session_id: str) -> str:
        return f"session_routes:{session_id}"

    @classmethod
    def clear_session_route_cache(cls, session_id: str | None) -> None:
        """会话结束/显式清理：清本请求作用域缓存，并删该会话全部线路记忆（Redis）。"""
        if not session_id:
            return
        scope = routing_redis_state()
        cache = scope.get("cache") if isinstance(scope, dict) else None
        if isinstance(cache, dict):
            cache.pop(cls._session_routes_cache_key(session_id), None)
        cls._schedule_session_route_clear(session_id)

    @classmethod
    def _schedule_session_route_clear(cls, session_id) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(RedisLimitBackend.clear_session_routes(session_id))
        cls._session_route_tasks.add(task)
        task.add_done_callback(cls._session_route_tasks.discard)

    @classmethod
    def _session_routes_cached(cls, session_id: str | None) -> dict[str, dict]:
        """本请求作用域内已加载的会话线路记忆（Redis 读一次后缓存，评分不再重复读）。

        没有请求作用域（如直接单测/同步调用）时回退空字典，行为退化为「不粘线路」。
        """
        if not session_id:
            return {}
        scope = routing_redis_state()
        cache = scope.get("cache") if isinstance(scope, dict) else None
        if not isinstance(cache, dict):
            return {}
        routes = cache.get(cls._session_routes_cache_key(session_id))
        return routes if isinstance(routes, dict) else {}

    @classmethod
    async def _load_session_routes_into_scope(cls, session_id: str | None) -> dict[str, dict]:
        """把该会话的线路记忆从 Redis 读进本请求作用域缓存，一次请求只读一次。"""
        if not session_id:
            return {}
        scope = routing_redis_state()
        cache = scope.get("cache") if isinstance(scope, dict) else None
        if not isinstance(cache, dict):
            return {}
        key = cls._session_routes_cache_key(session_id)
        if key in cache:
            return cache[key]
        routes = await aux_redis_call(
            RedisLimitBackend.get_session_routes(session_id),
            stage="session_route",
            default={},
        )
        routes = routes or {}
        cache[key] = routes
        return routes

    @classmethod
    def _remember_session_route(cls, session_id, provider_name, username, model_id, ts: float, routed_model: str | None = None) -> None:
        """请求成功：更新本请求作用域缓存 + 异步写 Redis。"""
        if not session_id or not provider_name or not username or not model_id:
            return
        scope = routing_redis_state()
        cache = scope.get("cache") if isinstance(scope, dict) else None
        if isinstance(cache, dict):
            routes = cache.get(cls._session_routes_cache_key(session_id))
            if isinstance(routes, dict):
                rec = {
                    "provider_name": provider_name,
                    "username": username,
                    "ts": ts,
                }
                if routed_model:
                    rec["routed_model"] = routed_model
                routes[str(model_id)] = rec
        cls._schedule_session_route_write(session_id, provider_name, username, model_id, routed_model)

    @classmethod
    def _schedule_session_route_write(cls, session_id, provider_name, username, model_id, routed_model: str | None = None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环（同步调用路径）不写，退化不阻塞
        task = loop.create_task(
            RedisLimitBackend.remember_session_route(
                session_id, provider_name, username, model_id, cls.SESSION_ROUTE_TTL,
                routed_model=routed_model,
            )
        )
        cls._session_route_tasks.add(task)
        task.add_done_callback(cls._session_route_tasks.discard)

    @classmethod
    def _session_route_record(cls, session_id, model_id):
        """该会话在该模型上记住的线路；未记 / 过期 → None（读本请求作用域缓存）。"""
        if not session_id or not model_id:
            return None
        routes = cls._session_routes_cached(session_id)
        rec = routes.get(str(model_id))
        if not rec:
            return None
        if time.time() - float(rec.get("ts") or 0) >= cls.SESSION_ROUTE_TTL:
            routes.pop(str(model_id), None)
            return None
        return rec

    @classmethod
    def _session_route_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient, model_id: str | None = None) -> float:
        """软升权：本会话近期成功走过这条路由（同渠道+账号+模型）时给评分乘数。

        路由 = 渠道+账号+模型。老缓存没有 routed_model 字段时退化为只比渠道+账号。
        """
        if not session_id:
            return 1.0
        routes = cls._session_routes_cached(session_id)
        if not routes:
            return 1.0
        username = getattr(account_client, "username", None)
        now = time.time()
        for rec in routes.values():
            if rec.get("provider_name") != provider_name or rec.get("username") != username:
                continue
            rec_model = rec.get("routed_model")
            if model_id and rec_model and rec_model != model_id:
                continue
            if now - float(rec.get("ts") or 0) >= cls.SESSION_ROUTE_TTL:
                continue
            return cls.SESSION_ROUTE_FACTOR
        return 1.0

    @classmethod
    def release_session_route(cls, session_id: str | None, provider_name: str | None = None, model_id: str | None = None, username: str | None = None) -> None:
        """解除会话线路记忆：清本请求作用域缓存 + 异步删 Redis。"""
        if not session_id:
            return
        scope = routing_redis_state()
        cache = scope.get("cache") if isinstance(scope, dict) else None
        routes = cache.get(cls._session_routes_cache_key(session_id)) if isinstance(cache, dict) else None
        if isinstance(routes, dict):
            if model_id:
                rec = routes.get(str(model_id))
                if rec and (not provider_name or rec.get("provider_name") == provider_name) and (not username or rec.get("username") == username):
                    routes.pop(str(model_id), None)
            elif provider_name:
                for m in [m for m, r in routes.items() if r.get("provider_name") == provider_name and (not username or r.get("username") == username)]:
                    routes.pop(m, None)
            else:
                routes.clear()
        cls._schedule_session_route_delete(session_id, provider_name, model_id, username)

    @classmethod
    def _schedule_session_route_delete(cls, session_id, provider_name=None, model_id=None, username=None) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            RedisLimitBackend.release_session_route(session_id, provider_name, username, model_id)
        )
        cls._session_route_tasks.add(task)
        task.add_done_callback(cls._session_route_tasks.discard)

    @classmethod
    def _session_route_sticky_route(cls, session_id: str | None, model_id: str | None) -> dict | None:
        """本会话在该请求模型上记住的那条路由（渠道+账号+模型）。

        路由的模型字段是缓存里保存的 routed_model（组请求是实际发给上游的成员模型）；
        老缓存没有 routed_model 时退化为用请求模型，保证行为可降级。
        """
        rec = cls._session_route_record(session_id, model_id)
        if not rec:
            return None
        routed_model = rec.get("routed_model") or model_id
        return {
            "provider_name": rec.get("provider_name"),
            "username": rec.get("username"),
            "routed_model": routed_model,
            "upstream_model_id": rec.get("upstream_model_id") or routed_model,
        }

    @classmethod
    async def _session_route_candidates_for(
        cls,
        route_record: dict | None,
        *,
        model_id: str,
        exclude_accounts: list,
        messages: list[dict] | None,
        operation: str | None,
        key_whitelist: set,
        key_blacklist: set,
        route: dict | None,
        request_protocol: str | None,
        account_whitelist: set[str] | None,
        is_test: bool,
        is_probe: bool,
        snapshot,
        input_token_estimate: int,
    ) -> tuple[list[dict], list[str], dict[str, int]]:
        """只收集记忆路由（渠道+账号+模型）这一个候选，走完整可用性门。

        按用户口径，会话线路不受模型策略的渠道标签白/黑名单约束；但仍接受 API Key
        的渠道白/黑名单、账号状态、冻结/额度/窗口等真实可用性门。
        """
        if not route_record:
            return [], [], {}
        provider_name = route_record.get("provider_name")
        username = route_record.get("username")
        routed_model = route_record.get("routed_model")
        if not provider_name or not username or not routed_model:
            return [], [], {}
        entry = {"provider": provider_name, "accounts": [username]}
        return await _timed_routing_call(
            "candidate_scan_ms",
            cls._collect_candidates(
                model_id, [routed_model], exclude_accounts, messages, operation,
                set(), set(), key_whitelist, key_blacklist,
                route=route, restrict_to_entries=[entry], request_protocol=request_protocol,
                account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe, snapshot=snapshot,
                input_token_estimate=input_token_estimate,
            ),
        )

    @classmethod
    async def _session_route_group_kind(cls, session_id: str | None, model_id: str | None, body: dict | None) -> str | None:
        """本请求的会话线路属于哪种处理：'sticky' 固定 / 'boost' 走过一次 / None。

        - sticky：记忆路由所在渠道的 spec 定义了 allow_session_sticky_route(p, body) 且返回 True，
          调用方会把这条路由作为独立的第一个策略分组插到最前；
        - boost：有记忆但 spec 不允许固定，记忆路由注入第 1 分组参与竞争并保留 ×2.0 软升权；
        - None：没有记忆（或 Redis 不可用/无作用域）。
        """
        if not session_id or not model_id:
            return None
        rec = cls._session_route_record(session_id, model_id)
        if not rec:
            return None
        if await cls._provider_allows_session_sticky_route(rec.get("provider_name"), body):
            return "sticky"
        return "boost"

    @staticmethod
    async def _select_first(candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """固定分组专用：候选集非空即取第一个，保证「固定=100% 走记忆路由」。"""
        return candidates[0] if candidates else None

    @staticmethod
    def _entry_admits_session_route(entry: dict, route_record: dict | None) -> bool:
        """专用线路 entry 是否放行记忆路由（provider 匹配且账号在白名单内或白名单为空）。"""
        if not route_record:
            return False
        provider = route_record.get("provider_name")
        username = route_record.get("username")
        if (entry.get("provider") or "").strip() != (provider or "").strip():
            return False
        accounts = entry.get("accounts")
        if isinstance(accounts, str):
            accounts = [accounts]
        if not isinstance(accounts, (list, tuple, set)):
            accounts = []
        account_set = {str(a).strip() for a in accounts if str(a).strip()}
        return not account_set or username in account_set

    @staticmethod
    def _inject_session_route_candidates(candidates: list[dict], route_candidates: list[dict]) -> list[dict]:
        """把走过一次的记忆路由并入第 1 分组的候选列表（去重，同路由不重复）。"""
        if not route_candidates:
            return candidates
        seen = {
            (c.get("provider_name"), getattr(c.get("account_client"), "username", None), c.get("routed_model"))
            for c in candidates
        }
        merged = list(candidates)
        for c in route_candidates:
            key = (
                c.get("provider_name"),
                getattr(c.get("account_client"), "username", None),
                c.get("routed_model"),
            )
            if key not in seen:
                merged.append(c)
                seen.add(key)
        return merged

    @classmethod
    def _pin_session_account(cls, session_id: str, provider_name: str | None, username: str | None, ts: float) -> None:
        if not session_id or not username or not cls._provider_pins_session(provider_name):
            return
        cls._session_pin[session_id] = {
            "provider_name": provider_name,
            "username": username,
            "last_success_ts": ts,
        }

    @classmethod
    def _pinned_account(cls, session_id: str | None, provider_name: str) -> str | None:
        """该 session 在该渠道里钉住的账号；未钉 / 过期 / 属于别的渠道 → None。"""
        if not session_id:
            return None
        rec = cls._session_pin.get(session_id)
        if not rec or rec.get("provider_name") != provider_name:
            return None
        if time.time() - float(rec.get("last_success_ts") or 0) >= cls.SESSION_PIN_TTL:
            return None
        return rec.get("username")

    @classmethod
    def release_session_pin(cls, session_id: str | None, provider_name: str | None = None) -> None:
        """解除钉住：账号凭据死（401）后必须调用，否则该会话在 TTL 内再也选不到别的账号。

        provider_name 为空时清除该 session 的全部 pin。"""
        if not session_id:
            return
        rec = cls._session_pin.get(session_id)
        if rec is None:
            return
        if provider_name and rec.get("provider_name") != provider_name:
            return
        cls._session_pin.pop(session_id, None)

    @classmethod
    def record_session_failure(cls, session_id: str | None, provider_name: str | None, username: str | None) -> None:
        """全平台失败计数 +1。单一计数器，不分渠道/账号/客户端 api key/session；
        达 GLOBAL_FAILURE_TRIGGER 后评分按各渠道成功率导向流量。"""
        bucket = cls._session_failures.setdefault(cls._GLOBAL_FAILURE_BUCKET, {})
        now = time.time()
        rec = bucket.get(cls._GLOBAL_FAILURE_BUCKET, {"count": 0, "last_ts": 0})
        if now - rec["last_ts"] >= cls.SESSION_FAILURE_TTL:
            rec = {"count": 0, "last_ts": 0}
        rec["count"] += 1
        rec["last_ts"] = now
        bucket[cls._GLOBAL_FAILURE_BUCKET] = rec

    @classmethod
    def _session_anti_affinity_factor(cls, session_id: str | None, provider_name: str, account_client: AccountClient) -> float:
        """全平台避险：全局失败计数 < GLOBAL_FAILURE_TRIGGER 时中性 1.0；
        达阈值后改为按该渠道近期成功率加权——成功率越高分数越高，把流量导向高成功率渠道。
        这是"导向高成功率渠道"的唯一抓手：一个对所有人一视同仁的计数器本身无法分流，
        必须借助现有每渠道成功率数据（_channel_error_rate）来区分候选。"""
        bucket = cls._session_failures.get(cls._GLOBAL_FAILURE_BUCKET, {})
        rec = bucket.get(cls._GLOBAL_FAILURE_BUCKET)
        now = time.time()
        if not rec or now - rec["last_ts"] >= cls.SESSION_FAILURE_TTL:
            return 1.0
        if rec["count"] < cls.GLOBAL_FAILURE_TRIGGER:
            return 1.0
        # 避险模式：按渠道成功率加权。error_rate 越低（成功率越高）→ 越接近 1.0；
        # error_rate 越高 → 指数级压低，直到地板。失败次数越多避险越狠。
        # 无样本的渠道不能当 100% 成功（_channel_error_rate 无数据返回 0.0），否则冷渠道
        # 会凭"零错误"碾压有真实成绩的渠道；给中性基线。
        stats = cls._channel_scores.get(provider_name) or {}
        if not stats.get("recent_requests"):
            channel_success = cls.GLOBAL_STRESS_NO_DATA_SUCCESS
        else:
            channel_success = max(0.0, 1.0 - cls._channel_error_rate(provider_name))
        power = 1.0 + (rec["count"] - cls.GLOBAL_FAILURE_TRIGGER + 1)
        return max(cls.GLOBAL_STRESS_FLOOR, channel_success ** power)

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
        """session 维度系数：亲和（成功复用升权，按 session）。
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
        n = account_client._stats.consecutive_successes()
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
        # 钉住记录：同样按 TTL 清理，避免 _session_pin 无界增长。
        expired_pin = [sid for sid, rec in cls._session_pin.items() if now - rec.get("last_success_ts", 0) > cls.SESSION_PIN_TTL]
        for sid in expired_pin:
            cls._session_pin.pop(sid, None)
        # 全局失败计数：最后一次失败超过 TTL 则清掉唯一计数器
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
    def _input_window_factor(cls, input_token_estimate: int, input_window_tokens: int) -> float:
        """输入窗口亲和因子：小输入请求升权「输入窗口小」的候选（线性到参考窗口归零）。

        - 输入 >= INPUT_WINDOW_SMALL_THRESHOLD（512）→ 1.0（本因子只服务小请求）。
        - 窗口未知（<=0）→ 1.0：渠道行 extra_config.max_context_tokens 与模型元数据都没
          声明时绝不臆测，保持中性，不能凭空惩罚「没报窗口」的渠道。
        - 曲线：factor = 1 + BOOST_MAX × (1 - input/512) × (1 - window/131072)，
          输入越小、窗口越小加成越高；窗口 >= 131072（128k）视为大窗口回到 1.0；
          两个极端（input→0, window→0）正好封顶 1 + BOOST_MAX。
        """
        if input_token_estimate <= 0 or input_token_estimate >= cls.INPUT_WINDOW_SMALL_THRESHOLD:
            return 1.0
        if input_window_tokens <= 0 or input_window_tokens >= cls.INPUT_WINDOW_REFERENCE:
            return 1.0
        small_input = 1.0 - input_token_estimate / cls.INPUT_WINDOW_SMALL_THRESHOLD
        small_window = 1.0 - input_window_tokens / cls.INPUT_WINDOW_REFERENCE
        return 1.0 + cls.INPUT_WINDOW_BOOST_MAX * small_input * small_window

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
    def _avoid_last_provider(cls, candidates: list[dict], session_id: str | None = None) -> list[dict]:
        """排除上一次命中的渠道；若排除后为空则回退原候选，避免单渠道被饿死。"""
        if not candidates:
            return candidates
        last_provider = cls._last_used_provider()
        if not last_provider:
            return candidates
        # 会话已记住这条线路：不避让，否则「相邻两轮交叉」会直接把会话粘性踢掉。
        if session_id:
            routes = cls._session_routes_cached(session_id)
            if any(rec.get("provider_name") == last_provider for rec in routes.values()):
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

        account_factor = account_client._stats.pick_factor(now, cls.PICK_SOFT_CAP, cls.PICK_WINDOW_SECONDS)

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
        return account_client._stats.error_rate(now, window)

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
        补全用户强调缺失的"渠道级"维度。无数据返回 0.0（不惩罚）。

        空闲衰减：error_rate 只在渠道被选中时更新，渠道被降权后拿不到流量就永远背着旧错误率。
        按 updated_at 起算，每 CHANNEL_ERROR_DECAY_HALF_LIFE_SECONDS 减半，让渠道能自行恢复。
        """
        if not provider_name:
            return 0.0
        stats = cls._channel_scores.get(provider_name) or {}
        try:
            rate = float(stats.get("error_rate", 0.0) or 0.0)
            updated = float(stats.get("updated_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if rate <= 0 or updated <= 0:
            return max(0.0, rate)
        idle = time.time() - updated
        if idle <= 0:
            return rate
        return rate * (0.5 ** (idle / cls.CHANNEL_ERROR_DECAY_HALF_LIFE_SECONDS))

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
    def _intelligent_score(cls, provider_name: str, account_client: AccountClient, model_id: str, session_id: str | None = None, reliability_factor: float = 1.0, ttft_min: float | None = None, upstream_model_id: str | None = None, volume_factor: float = 0.0, input_token_estimate: int = 0, input_window_tokens: int = 0) -> dict:
        """智能评分：多维度加权（速度、错误率、余额、优先级、权重）× 长期可靠性。

        reliability_factor / ttft_min 由异步选择器传入（读 Redis 日级成功率 + 候选集最快 ttft）；
        缺省 1.0 / None 时退化为旧行为，供同步单测直接调用。"""
        # Check blocked（时间冻结 + credential/quota 条件态 + 禁用/未初始化/模型级冻结，is_blocked 统一判——
        # 凭证失效/额度耗尽已不再表现为 is_frozen，散读会漏拦）
        if account_client.is_blocked(model_id):
            return {"score": 0, "frozen": True}
        # Check balance
        if account_client.balance is not None and account_client.balance_threshold > 0:
            if account_client.balance < account_client.balance_threshold:
                return {"score": 0, "frozen": True, "balance_low": True}
        # Speed score (0-1) — 相对排名（有 ttft_min 时）
        speed_score = cls._speed_score(provider_name, ttft_min, cls.SPEED_NO_DATA_BASELINE)
        # Error score (0-1) — 账号级即时错误率（动态窗口，瞬时波动信号）
        error_rate = cls._account_error_rate(account_client)
        # 连续失败指数降权：连续报错比间隔报错惩罚更重
        consecutive_factor = cls.CONSECUTIVE_DECAY_INTELLIGENT ** account_client._stats.consecutive_failures()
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
        # 全平台避险开关：唯一全局失败计数达 2 后，按各渠道成功率拉开候选分数
        global_stress_score = cls._session_anti_affinity_factor(session_id, provider_name, account_client)
        account_key = cls._account_key(provider_name, account_client.username)
        # 复用升权：session 亲和 × upstream 亲和 → 取最大值，不再连乘（避免 1.3×1.3 叠加粘性）
        reuse_score = min(cls._reuse_affinity_factor(session_id, provider_name, account_client, upstream_model_id), cls.INTELLIGENT_AFFINITY_CAP)
        # 会话线路记忆：同会话成功走过的渠道+账号，提升复用命中率（拿 prompt cache）。
        session_route_score = cls._session_route_factor(session_id, provider_name, account_client, model_id)
        upstream_model_score = cls._upstream_model_affinity_factor(upstream_model_id, provider_name, account_key)
        short_term_success_score = cls._short_term_success_factor(account_key)
        short_term_latency_score = cls._short_term_latency_factor(account_key)
        # 绝对慢兜底：渠道 TTFT / 账号近期成功中位超阈值即重罚，补相对速度排名缺的「绝对慢」维度
        absolute_slow_score = cls._absolute_slow_factor(provider_name, account_key)
        # 连续成功让权：成功 streak 超过 grace 后指数衰减，主动把流量让给其它健康渠道
        success_rotation_score = cls._success_rotation_factor(account_client)
        # 输入窗口亲和：小输入请求优先选「输入窗口小」的候选，大窗口渠道留给大请求。
        input_window_factor = cls._input_window_factor(input_token_estimate, input_window_tokens)
        # Total score — priority 提到 25%，用多了/接近限流的账号被乘性因子压低；
        # reliability_factor 把"当天长期失败率"作为乘性因子叠加（解冻 ≠ 回满血）
        total_score = (
            speed_score * 0.20 +
            error_score * 0.25 +
            balance_score * 0.15 +
            priority_score * 0.25 +
            weight_score * 0.15
        ) * quota_score * headroom_score * frequency_score * global_stress_score * reuse_score * reliability_factor * short_term_success_score * short_term_latency_score * success_rotation_score * volume_error_factor * absolute_slow_score * input_window_factor
        total_score *= session_route_score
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
            "consecutive_failures": account_client._stats.consecutive_failures(),
            "consecutive_factor": consecutive_factor,
            "session_score": cls._session_factor(session_id, provider_name, account_client),
            "session_anti_affinity_score": global_stress_score,
            "global_stress_score": global_stress_score,
            "reuse_score": reuse_score,
            "session_route_score": session_route_score,
            "reliability_factor": reliability_factor,
            "upstream_model_score": upstream_model_score,
            "short_term_success_score": short_term_success_score,
            "short_term_latency_score": short_term_latency_score,
            "absolute_slow_score": absolute_slow_score,
            "success_rotation_score": success_rotation_score,
            "input_window_factor": input_window_factor,
            "frozen": False,
        }

    @classmethod
    def _fast_intelligent_score(cls, provider_name: str, account_client: AccountClient, model_id: str, session_id: str | None = None, reliability_factor: float = 1.0, ttft_min: float | None = None, upstream_model_id: str | None = None, volume_factor: float = 0.0, input_token_estimate: int = 0, input_window_tokens: int = 0) -> dict:
        """快速智能评分：速度 × 可靠性 乘性主导（快但 flaky 会被可靠性直接压下去），辅以少量加性微调。

        reliability_factor / ttft_min 由异步选择器传入；缺省退化为旧行为供同步单测直接调用。"""
        # Check blocked（同 _intelligent_score：条件态/未初始化/模型级冻结一并短路）
        if account_client.is_blocked(model_id):
            return {"score": 0, "frozen": True}
        # Check balance
        if account_client.balance is not None and account_client.balance_threshold > 0:
            if account_client.balance < account_client.balance_threshold:
                return {"score": 0, "frozen": True, "balance_low": True}
        # Speed score (0-1) — 相对排名（有 ttft_min 时）
        speed_score = cls._speed_score(provider_name, ttft_min, cls.SPEED_NO_DATA_BASELINE)
        # Error score (0-1) — 账号级即时错误率（动态窗口）
        error_rate = cls._account_error_rate(account_client)
        # 连续失败指数降权：速度优先策略对失败更不宽容，衰减更激进
        consecutive_factor = cls.CONSECUTIVE_DECAY_FAST ** account_client._stats.consecutive_failures()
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
        # 全平台避险开关：唯一全局失败计数达 2 后，按各渠道成功率拉开候选分数
        global_stress_score = cls._session_anti_affinity_factor(session_id, provider_name, account_client)
        account_key = cls._account_key(provider_name, account_client.username)
        reuse_score = min(cls._reuse_affinity_factor(session_id, provider_name, account_client, upstream_model_id), cls.FAST_AFFINITY_CAP)
        session_route_score = cls._session_route_factor(session_id, provider_name, account_client, model_id)
        upstream_model_score = cls._upstream_model_affinity_factor(upstream_model_id, provider_name, account_key)
        short_term_success_score = cls._short_term_success_factor(account_key)
        short_term_latency_score = cls._short_term_latency_factor(account_key)
        # 绝对慢兜底：渠道 TTFT / 账号近期成功中位超阈值即重罚，补相对速度排名缺的「绝对慢」维度
        absolute_slow_score = cls._absolute_slow_factor(provider_name, account_key)
        # 连续成功让权：成功 streak 超过 grace 后指数衰减，主动把流量让给其它健康渠道
        success_rotation_score = cls._success_rotation_factor(account_client)
        # 输入窗口亲和：小输入请求优先选「输入窗口小」的候选，大窗口渠道留给大请求。
        input_window_factor = cls._input_window_factor(input_token_estimate, input_window_tokens)
        # Total score：速度 × 可靠性 乘性主导（快但 flaky 不再碾压稳定渠道）；
        # 其余维度降为小权重加性微调，避免完全忽略 priority/balance。
        base = (
            error_score * 0.10 +
            balance_score * 0.10 +
            priority_score * 0.08 +
            weight_score * 0.05
        )
        total_score = (speed_score * 0.67 + base) * reliability_factor * quota_score * headroom_score * frequency_score * global_stress_score * reuse_score * short_term_success_score * short_term_latency_score * success_rotation_score * volume_error_factor * absolute_slow_score * input_window_factor
        total_score *= session_route_score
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
            "consecutive_failures": account_client._stats.consecutive_failures(),
            "consecutive_factor": consecutive_factor,
            "session_score": cls._session_factor(session_id, provider_name, account_client),
            "session_anti_affinity_score": global_stress_score,
            "global_stress_score": global_stress_score,
            "reuse_score": reuse_score,
            "session_route_score": session_route_score,
            "reliability_factor": reliability_factor,
            "upstream_model_score": upstream_model_score,
            "short_term_success_score": short_term_success_score,
            "short_term_latency_score": short_term_latency_score,
            "absolute_slow_score": absolute_slow_score,
            "success_rotation_score": success_rotation_score,
            "input_window_factor": input_window_factor,
            "frozen": False,
        }

    # 评分矩阵列定义（key → 标签/分组/权重），供 admin 预览端点与前端表格共用。
    # additive 项加权求和成基分；multiplicative 因子连乘；最后 ×billing/reliability 得实际评分。
    SCORING_MATRIX_COLUMNS = [
        {"key": "weight_score", "label": "权重分", "group": "additive", "weight": 0.15,
         "description": "账号权重 / 100，封顶 1.0。"},
        {"key": "priority_score", "label": "优先级分", "group": "additive", "weight": 0.25,
         "description": "priority=0 满分，数字越大分数越低（1/(1+priority)）。"},
        {"key": "speed_score", "label": "速度分", "group": "additive", "weight": 0.20,
         "description": "首 token 相对池内最快渠道的速度排名（最快=1.0，慢的按比例衰减，下限 0.1）。"},
        {"key": "error_score", "label": "错误率分", "group": "additive", "weight": 0.25,
         "description": "账号近期错误率：1-错误率，再乘连续失败指数衰减（×0.8^n）。"},
        {"key": "balance_score", "label": "余额分", "group": "additive", "weight": 0.15,
         "description": "余额 / 余额阈值，达阈值满分；无余额数据给 1.0。"},
        {"key": "quota_score", "label": "配额因子", "group": "multiplicative", "weight": None,
         "description": "按剩余日额度/模型日额度给 0.5~2.0 因子；额度耗尽直接 0 分。"},
        {"key": "headroom_score", "label": "余量因子", "group": "multiplicative", "weight": None,
         "description": "RPM/TPM/并发任一触线直接 0 分；否则按剩余占比给 0.5~1.5 因子。"},
        {"key": "frequency_score", "label": "频率惩罚", "group": "multiplicative", "weight": None,
         "description": "3 分钟内账号/渠道被选中过多降权（账号线性、渠道指数），打破粘性。"},
        {"key": "success_rotation_score", "label": "连续成功让权", "group": "multiplicative", "weight": None,
         "description": "成功 streak 超过宽限后每次 ×0.9（封底 0.6），空闲 60s 回落 1 次，主动把流量让给其它健康渠道。"},
        {"key": "absolute_slow_score", "label": "绝对慢兜底", "group": "multiplicative", "weight": None,
         "description": "渠道 TTFT / 账号中位耗时超 30s 即重罚 ×0.5，兜底极端慢渠道。"},
        {"key": "short_term_success_score", "label": "短期成功率", "group": "multiplicative", "weight": None,
         "description": "4 分钟窗口有失败样本时，按成功率在 0.6~1.2 间导向高成功率账号。"},
        {"key": "short_term_latency_score", "label": "短期响应", "group": "multiplicative", "weight": None,
         "description": "最近一次成功耗时远超自身中位（×1.8）或超 30s 时短期降权 ×0.6。"},
        {"key": "reuse_score", "label": "亲和升权", "group": "multiplicative", "weight": None,
         "description": "同一 session 或同上游模型近期成功过 → ×1.3 升权（封顶 1.2），提升 prompt cache 命中。"},
        {"key": "upstream_model_score", "label": "上游模型亲和", "group": "multiplicative", "weight": None,
         "description": "同上游模型 10 分钟内被本账号成功命中 → ×1.3（同账号同模型才有 cache 收益）。"},
        {"key": "reliability_factor", "label": "日级可靠性", "group": "multiplicative", "weight": None,
         "description": "Redis 日级成功/失败计数按成功率降权（封底 0.2），样本不足给中性 1.0。"},
        {"key": "volume_error_factor", "label": "流量错误抑制", "group": "multiplicative", "weight": None,
         "description": "API Key 流量越高（30/120/300 RPM 阶梯），对近期报错的渠道/账号抑制越狠（封底 0.2）。"},
        {"key": "global_stress_score", "label": "全平台避险", "group": "multiplicative", "weight": None,
         "description": "全局连续报错达 2 次进入避险：按各渠道近期成功率拉开分数，导向成功率高的渠道。"},
        {"key": "input_window_factor", "label": "输入窗口亲和", "group": "multiplicative", "weight": None,
         "description": f"输入 < {INPUT_WINDOW_SMALL_THRESHOLD} tokens 时窗口越小的模型+渠道加成越高（封顶 +{int(INPUT_WINDOW_BOOST_MAX * 100)}%），≥1M 无加成，窗口未知中性。"},
    ]

    @classmethod
    async def preview_scoring_matrix(
        cls,
        *,
        provider: str | None = None,
        model: str | None = None,
        strategy: str = "intelligent",
        input_token_estimate: int = 200,
        max_rows: int = 2000,
    ) -> dict:
        """选路评分矩阵预览：行 = (渠道+账号+模型) 候选，列 = 各评分项 + 实际评分 + 选中概率。

        直接复用真实评分器（_intelligent_score / _fast_intelligent_score）与实时统计
        （_channel_scores / 账号 _stats / 日级可靠性），因此每行就是「此刻发这个请求时该
        候选的真实得分」。会话亲和 / 上游模型亲和按无 session 口径（中性 1.0）；
        计费偏好按无 messages 口径（中性 1.0）。input_token_estimate 决定输入窗口亲和与
        窗口过滤口径；provider / model 传值时只预览该渠道 / 该模型。
        """
        snapshot = model_catalog.current_snapshot()
        by_id = getattr(snapshot, "metadata", None) or {}
        groups_by_id = getattr(snapshot, "group_metadata", None) or {}

        # 1) 枚举候选（渠道 × 账号 × 模型）
        raw_rows: list[dict] = []
        truncated = False
        for provider_name, pool in cls._provider_pools.items():
            if provider and provider_name != provider:
                continue
            channel = getattr(pool, "channel", None)
            if channel is None:
                continue
            for row in channel.models:
                model_id = row.get("model_id")
                if not model_id or (model and model_id != model):
                    continue
                # 输入窗口：渠道行 extra_config.max_context_tokens 优先，模型元数据兜底（两处都无 → 0，未知）
                extra = row.get("extra_config") or {}
                try:
                    win = int(extra.get("max_context_tokens") or 0)
                except (TypeError, ValueError):
                    win = 0
                if win <= 0:
                    meta, _ = cls._metadata_for_model(model_id, by_id, groups_by_id)
                    try:
                        win = int(meta.get("max_context_tokens") or 0)
                    except (TypeError, ValueError):
                        win = 0
                for account_client in pool.clients:
                    if len(raw_rows) >= max_rows:
                        truncated = True
                        break
                    raw_rows.append({
                        "provider_name": provider_name,
                        "account_client": account_client,
                        "routed_model": model_id,
                        "input_window_tokens": win,
                    })
                if truncated:
                    break
            if truncated:
                break

        if not raw_rows:
            return {
                "columns": cls.SCORING_MATRIX_COLUMNS,
                "rows": [],
                "channels": [],
                "truncated": False,
                "strategy": strategy,
                "input_token_estimate": input_token_estimate,
            }

        # 2) 候选集级输入（相对速度基准 + 日级可靠性），与真实选路同口径
        ttft_min = cls._candidate_ttft_min(raw_rows)
        reliability = await cls._candidate_reliability(raw_rows)

        # 3) 逐候选真实评分
        score_fn = cls._fast_intelligent_score if strategy == "fast_intelligent" else cls._intelligent_score
        out_rows: list[dict] = []
        total = 0.0
        for r in raw_rows:
            provider_name = r["provider_name"]
            account_client = r["account_client"]
            model_id = r["routed_model"]
            win = r["input_window_tokens"]
            rel = reliability.get((provider_name, account_client.username), 1.0)
            info = score_fn(
                provider_name, account_client, model_id, None, rel, ttft_min,
                None, 0.0, input_token_estimate, win,
            )
            blocked = bool(info.get("frozen"))
            score = float(info.get("score", 0.0) or 0.0)
            if not blocked:
                total += max(0.0, score)
            try:
                state_val = account_client.state().value
            except Exception:
                state_val = ""
            out_rows.append({
                "provider": provider_name,
                "account": account_client.username,
                "model": model_id,
                "input_window_tokens": win,
                "state": state_val,
                "blocked": blocked,
                "factors": {c["key"]: info.get(c["key"]) for c in cls.SCORING_MATRIX_COLUMNS},
                "final_score": round(score, 4),
            })

        for row in out_rows:
            row["probability"] = (
                round(max(0.0, row["final_score"]) / total, 4) if total > 0 else 0.0
            )

        # 4) 渠道级聚合：最高分（与选路 provider 聚合口径一致）+ 各因子均值 + 渠道概率
        by_channel: dict[str, dict] = {}
        for row in out_rows:
            agg = by_channel.setdefault(row["provider"], {
                "provider": row["provider"],
                "accounts": set(),
                "models": set(),
                "candidates": 0,
                "max_score": 0.0,
                "factor_sum": {},
                "factor_n": {},
            })
            agg["accounts"].add(row["account"])
            agg["models"].add(row["model"])
            agg["candidates"] += 1
            if not row["blocked"]:
                agg["max_score"] = max(agg["max_score"], max(0.0, row["final_score"]))
                for key, val in row["factors"].items():
                    if val is None:
                        continue
                    agg["factor_sum"][key] = agg["factor_sum"].get(key, 0.0) + float(val)
                    agg["factor_n"][key] = agg["factor_n"].get(key, 0) + 1
        ch_total = sum(a["max_score"] for a in by_channel.values())
        channels = []
        for agg in by_channel.values():
            factors = {
                key: round(agg["factor_sum"][key] / agg["factor_n"][key], 4)
                for key in agg["factor_n"]
            }
            channels.append({
                "provider": agg["provider"],
                "accounts": len(agg["accounts"]),
                "models": len(agg["models"]),
                "candidates": agg["candidates"],
                "final_score": round(agg["max_score"], 4),
                "probability": round(agg["max_score"] / ch_total, 4) if ch_total > 0 else 0.0,
                "factors": factors,
            })
        channels.sort(key=lambda x: -x["final_score"])

        return {
            "columns": cls.SCORING_MATRIX_COLUMNS,
            "rows": out_rows,
            "channels": channels,
            "truncated": truncated,
            "strategy": strategy,
            "input_token_estimate": input_token_estimate,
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
                # 候选只看是否有渠道路由；元数据是可选的增强信息，不再是入选前提。
                if cls.has_model_route(member_model):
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

    @classmethod
    def _channel_is_search_source(cls, provider_name: str | None) -> bool:
        """渠道级搜索开关：spec 声明 SEARCH_CHANNEL = True 时，整个渠道都是搜索源。

        纯搜索源（Keenable / AnySearch 这类免 key 搜索 API）没有「模型」概念，
        但渠道必须挂上至少一个模型行才能在选路层被候选到。本方法让这些渠道的模型
        免逐个勾 auto_search 直接成为搜索候选；web_fetch 不筛模型元数据，天然不需要。
        """
        if not provider_name:
            return False
        pool = cls._provider_pools.get(provider_name)
        if pool is None:
            return False
        return getattr(pool.client_class, "SEARCH_CHANNEL", False) is True

    @classmethod
    def _channel_is_tool_only(cls, provider_name: str | None) -> bool:
        """工具型渠道：不需要账号（免 key 搜索 API / 通用抓取这类无登录态服务）。

        这类渠道的 clients 恒为空，框架按渠道级实例工作（ProviderPool.tool_client）。
        SEARCH_CHANNEL 隐含 TOOL_CHANNEL——搜索源必然免登录；反之不成立（抓取渠道是
        工具渠道但不是搜索源，不能被 auto_search 口径选成搜索后端）。
        """
        if not provider_name:
            return False
        pool = cls._provider_pools.get(provider_name)
        if pool is None:
            return False
        cls_ = pool.client_class
        return (getattr(cls_, "TOOL_CHANNEL", False) is True
                or getattr(cls_, "SEARCH_CHANNEL", False) is True)

    @staticmethod
    def _metadata_allows_operation(metadata: dict | None, operation: str | None) -> bool:
        if not operation or operation == "chat":
            return True
        spec = _MEDIA_OPERATION_CONFIG.get(operation)
        if not spec:
            return True
        metadata = metadata or {}
        modality = spec.get("modality")
        capability = spec.get("capability")
        if modality is None:
            # 非模态能力：按 capability 指定的元数据键筛。web_search 认 auto_search，
            # 没配元数据 = 没声明能搜 → 不选（搜索请求发到不会搜的模型只会得到编造的 URL）；
            # web_fetch 的 capability 为 None，不筛模型元数据，只看渠道是否实现该方法。
            if capability is None:
                return True
            return metadata.get(capability) is True
        output_modalities = metadata.get("output_modalities")
        if isinstance(output_modalities, list) and output_modalities:
            return modality in output_modalities
        return True

    @classmethod
    async def _route_supports_operation(cls, model_route: dict, routed_model: str, operation: str | None, snapshot=None, provider_name: str | None = None) -> bool:
        spec = cls._operation_spec(operation)
        if not spec:
            return True
        extra = model_route.get("extra_config") if isinstance(model_route.get("extra_config"), dict) else {}
        modality = spec.get("modality")
        modalities = extra.get("output_modalities") or extra.get("modalities")
        # modality=None（web_search）不走模态过滤，改由下面的 auto_search 元数据判定。
        if modality is not None and isinstance(modalities, list) and modalities and modality not in modalities:
            return False
        metadata, is_default_only = await _catalog_call(
            get_model_metadata, routed_model, snapshot=snapshot or model_catalog.current_snapshot()
        )
        if modality is None:
            # 非模态能力：web_search 要求模型元数据 auto_search=true，没配 = 不是搜索模型，
            # 不能按「无元数据不过滤」的常规口径放行（放过会让搜索请求落到不会搜的模型上）；
            # web_fetch 不筛模型元数据，只看渠道是否实现该方法（provider 层判定）。
            if (spec.get("capability") or "") == "":
                return True
            # 渠道级开关 SEARCH_CHANNEL：整个渠道都是搜索源，本渠道所有模型直接放行，
            # 不用逐个模型去管理端勾 auto_search（纯搜索源渠道没有「模型」这个概念）。
            if cls._channel_is_search_source(provider_name):
                return True
            return cls._metadata_allows_operation(metadata, operation)
        return True if is_default_only else cls._metadata_allows_operation(metadata, operation)

    @classmethod
    def _format_skip_reasons(cls, reasons: dict[str, int], limit: int = 6) -> str:
        labels = {
            "no_model_route": "模型未配置 provider_models 路由",
            "entry_provider_missing": "专用线路 provider 不在模型路由中",
            "model_tpm_limited": "模型达到 TPM 限制",
            "context_window_exceeded": "预估输入超过模型上下文窗口",
            "operation_mismatch": "output_modalities 不匹配当前媒体操作",
            "group_provider_filtered": "模型组 provider 白/黑名单过滤",
            "api_key_provider_filtered": "API Key provider 白/黑名单过滤",
            "provider_quota_limited": "provider 模型配额不足",
            "provider_disabled": "provider 已禁用（仅跳过发送消息）",
            "provider_method_missing": "provider 未实现媒体生成方法",
            "system_model_unsupported": "provider 不支持该模型",
            "entry_account_missing": "专用线路账号不匹配",
            "account_whitelist_missing": "账号不在白名单",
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
            "score_zero_blocked": "候选评分为0：账号被判冻结/额度条件态",
            "score_zero_quota": "候选评分为0：日额度或该模型日额度已为 0",
            "score_zero_headroom": "候选评分为0：RPM/TPM/并发余量已为 0",
            "score_zero_balance": "候选评分为0：余额低于阈值",
            "score_zero_window": "候选评分为0：输入窗口亲和归零",
            "score_zero_other": "候选评分为0：其它乘性因子归零",
            "selection_deadline": "选择超时",
            "selection_exhausted": "选择耗尽",
            "model_missing": "模型缺失",
            "session_pinned_account_unavailable": "会话已绑定的账号当前不可用（不换号）",
            "session_route_unavailable_switched": "会话记忆线路不在本次候选",
        }
        items = [(key, count) for key, count in reasons.items() if count > 0]
        if not items:
            return ""
        # 按语义强度分档排序，不按原始计数：计数最大 ≠ 本次真正卡住的地方。实测踩过：
        # 测试某账号时，同渠道白名单之外的 5 个账号被记「账号不在白名单」，真正卡住的
        # 1 个目标账号记「账号并发已满」，按计数排序会把真因压到后面，看起来像白名单配错。
        # 分档：0=账号/模型/配额级硬性原因（真因优先）；1=选择/评分类；2=与本次请求无关的
        # 旁路过滤（白名单/排除名单——对「定向测试」是常态噪音）。同档内仍按计数降序。
        _tier_hard = (
            "context_window_exceeded", "account_frozen", "account_disabled",
            "account_cooldown", "account_model_cooldown", "account_model_frozen",
            "model_frozen", "model_tpm_limited",
            "provider_quota_exhausted", "provider_daily_quota_exhausted",
            "provider_quota_cooldown", "provider_message_quota_exceeded",
            "concurrent_limit", "redis_uncertain", "reservation_denied",
        )
        _tier_side = (
            "account_whitelist_missing", "entry_account_missing", "excluded_account",
            "api_key_provider_filtered", "group_provider_filtered",
        )

        def _reason_tier(key: str) -> int:
            if key in _tier_hard:
                return 0
            if key in _tier_side:
                return 2
            return 1

        items.sort(key=lambda item: (_reason_tier(item[0]), -item[1]))
        return "；".join(f"{labels.get(key, key)} x{count}" for key, count in items[:limit])

    @classmethod
    def _media_unavailable_detail(cls, model_id: str, operation: str | None, reasons: dict[str, int], prefix: str | None = None) -> str:
        if not operation or operation == "chat":
            base = prefix or f"模型 '{model_id}' 所有账号不可用"
            reason_text = cls._format_skip_reasons(reasons)
            return f"{base}：{reason_text}" if reason_text else base
        spec = cls._operation_spec(operation) or {}
        reason_text = cls._format_skip_reasons(reasons)
        base = prefix or f"模型 '{model_id}' 没有可用于 {operation} 的账号"
        if spec.get("modality") is None:
            # 非模态能力（web_search）：筛选依据是模型元数据 auto_search，不是 output_modalities。
            detail = f"{base}：已按模型元数据 auto_search=true 筛选"
        else:
            detail = f"{base}：已按 output_modalities={spec.get('modality') or operation} 筛选"
        if reason_text:
            detail += f"；{reason_text}"
        return detail

    @classmethod
    def _raise_no_available(cls, model_id: str, operation: str | None, reasons: dict[str, int] | None, *, prefix: str | None = None, code_override: str | None = None, detail_override: str | None = None) -> None:
        """统一构造 NoAvailableAccountError：按主因映射业务 code（供终端 429 归一 + Retry-After）。

        - 统一 429（用户要求不做 503）；redis_uncertain / provider_not_initialized 经
          _dominant_reason_code 映射为 service_busy code 以区分。
        - TPM 全部受限的特殊场景用 code_override="rate_limit_exceeded" + detail_override 覆盖。
        """
        code, reasons_snapshot = _dominant_reason_code(reasons)
        if code_override:
            code = code_override
        detail = detail_override if detail_override is not None else cls._media_unavailable_detail(model_id, operation, reasons_snapshot, prefix)
        raise NoAvailableAccountError(status_code=429, detail=detail, code=code, reasons=reasons_snapshot)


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
                operation_routes = [r for r in matched_model_routes if await cls._route_supports_operation(r, model_id, operation, provider_name=provider)]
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
        is_probe: bool = False,
        snapshot=None,
        input_token_estimate: int = 0,
    ) -> tuple[list[dict], list[str], dict[str, int]]:
        """收集所有可用候选（provider, account）。

        Args:
            restrict_to_entries: 限制只收集这些 provider/account 的候选（用于专用线路和模型组+专用线路交互）
            account_whitelist: 账号白名单（测试/探测专用），非空时只收集这些账号的候选。
            is_test: 手动测试模式，为真时跳过渠道 enabled / 账号 disabled / 冻结 / 冷却 / RPM / TPM 状态过滤，
                     使冷却中 / 禁用的账号也能被选中做测试。
            is_probe: 定时检测模式，与 is_test 同样绕过冻结/冷却过滤（探测的目标正是异常账号），
                     但**尊重**账号 disabled / 渠道 enabled——禁用状态不进入检测周期。
                     二者在失败收口处区分：is_test 不冻结，is_probe 走正常冻结逻辑。
            input_token_estimate: 本次请求预估输入 token（不含输出）。>0 时按输入窗口上限过滤：
                    渠道行 ``extra_config.max_context_tokens`` 优先，未声明时回落到模型元数据的
                    ``max_context_tokens``。预估输入超过该上限则跳过该候选（该渠道装不下，
                    发过去必然 400）；两处都取不到（<=0）表示未知，不过滤。
        """
        now = time.time()
        route_type = "route" if route else "smart"
        snapshot = snapshot or model_catalog.current_snapshot()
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
            # 测试/探测可测停用行（行级 enabled 开关旁路，对齐渠道级 enabled 的先例）。
            model_candidates = list(cls.iter_model_candidates(routed_model, include_disabled=bool(is_test or is_probe)))
            if not model_candidates:
                skip_reasons["no_model_route"] += 1
                continue

            # 模型 TPM 按 (渠道, 模型) 隔离：同模型在 A 渠道触线不影响 B 渠道继续供给，
            # 所以检查下沉到候选循环内逐渠道判（见下方 candidate_tpm_check_ms）。
            # 仅当该模型的【全部】候选渠道都处于 TPM 冷却，才把这个模型整体记入
            # tpm_limited_models，供「全部候选模型都触线 → 抛出 TPM 限制」的收口判定。
            tpm_cooling_rows = 0

            # 输入窗口兜底上限：渠道行未声明 extra_config.max_context_tokens 时，回落到
            # 模型元数据的 max_context_tokens（同一模型在元数据侧声明的上下文窗口）。按
            # routed_model 取一次，候选行内复用；两处都取不到（0）表示未知，不过滤。
            metadata_ctx_limit = 0
            if input_token_estimate > 0:
                metadata, _ = cls._metadata_for_model(
                    routed_model,
                    getattr(snapshot, "metadata", None) or {},
                    getattr(snapshot, "group_metadata", None) or {},
                )
                try:
                    metadata_ctx_limit = int(metadata.get("max_context_tokens") or 0)
                except (TypeError, ValueError):
                    metadata_ctx_limit = 0

            for provider_name, pool, model_route in model_candidates:
                # 渠道级模型 TPM 冷却检查：只看本渠道自己对这个模型的窗口，冷却则跳过本渠道候选。
                if not await _timed_routing_call(
                    "candidate_tpm_check_ms", cls._model_tpm_available(provider_name, routed_model)
                ):
                    tpm_cooling_rows += 1
                    skip_reasons["model_tpm_limited"] += 1
                    continue
                if not await _timed_routing_call(
                    "candidate_operation_check_ms",
                    cls._route_supports_operation(model_route, routed_model, operation, snapshot=snapshot, provider_name=provider_name),
                ):
                    skip_reasons["operation_mismatch"] += 1
                    continue
                upstream_model_id = model_route.get("upstream_model_id") or routed_model

                # 输入窗口过滤 + 窗口亲和数据点：渠道行 extra_config.max_context_tokens 优先，
                # 未声明时按模型元数据 max_context_tokens 兜底。预估输入超过该上限跳过该候选
                # （发过去必然 context_too_large）；两处都取不到（<=0）表示未知，不过滤、不亲和。
                # input_window_tokens 把这里已解析出的窗口值透传到 route_info，
                # 供 _intelligent_score / _fast_intelligent_score 的 input_window_factor 读取，
                # 避免评分阶段再查一次元数据。
                input_window_tokens = 0
                if input_token_estimate > 0:
                    extra = model_route.get("extra_config") or {}
                    try:
                        ctx_limit = int(extra.get("max_context_tokens") or 0)
                    except (TypeError, ValueError):
                        ctx_limit = 0
                    if ctx_limit <= 0:
                        ctx_limit = metadata_ctx_limit
                    input_window_tokens = ctx_limit
                    if ctx_limit > 0 and input_token_estimate > ctx_limit:
                        skip_reasons["context_window_exceeded"] += 1
                        continue

                # 专用线路过滤：只取线路内的 provider
                if route_provider_set and provider_name not in route_provider_set:
                    skip_reasons["entry_provider_missing"] += 1
                    continue
                # 专用线路账号白名单：accounts 非空表示只允许这些账号；为空表示整 provider 全量账号（兼容旧配置）
                route_allowed_accounts = route_account_map.get(provider_name) if route_provider_set is not None else None
                channel = getattr(pool, "channel", None)
                provider_tags = getattr(channel, "tags", frozenset()) if channel is not None else frozenset()
                # 模型组渠道标签白名单/黑名单；渠道测试/探测跳过组筛选，只保留下面的精确渠道定向。
                if not (is_test or is_probe):
                    if group_whitelist and not provider_tags.intersection(group_whitelist):
                        skip_reasons["group_provider_filtered"] += 1
                        continue
                    if group_blacklist and provider_tags.intersection(group_blacklist):
                        skip_reasons["group_provider_filtered"] += 1
                        continue
                # 正常请求按 API Key 渠道标签过滤；测试/探测入口传入的是精确渠道名。
                if is_test or is_probe:
                    if key_whitelist and provider_name not in key_whitelist:
                        skip_reasons["api_key_provider_filtered"] += 1
                        continue
                    if key_blacklist and provider_name in key_blacklist:
                        skip_reasons["api_key_provider_filtered"] += 1
                        continue
                else:
                    if key_whitelist and not provider_tags.intersection(key_whitelist):
                        skip_reasons["api_key_provider_filtered"] += 1
                        continue
                    if key_blacklist and provider_tags.intersection(key_blacklist):
                        skip_reasons["api_key_provider_filtered"] += 1
                        continue
                if not cls._model_provider_quota_available(routed_model, provider_name):
                    skip_reasons["provider_quota_limited"] += 1
                    continue
                # pool 已由 iter_model_candidates 给出
                # 渠道启用开关软跳过：禁用渠道不参与发送消息，但账号仍可被测试/拉模型列表。
                # 探测（is_probe）不旁路：禁用渠道不进入检测周期（scheduled_test_loop 已前置过滤，此处双保险）。
                channel = getattr(pool, "channel", None)
                if not is_test and channel is not None and not channel.enabled:
                    skip_reasons["provider_disabled"] += 1
                    continue

                # 协议候选按渠道取一次，池内账号复用（媒体操作不走对话协议行）。
                operation_kind = {
                    "image_generation": "image",
                    "video_generation": "video",
                    "tts_generation": "speech",
                    "embedding": "embedding",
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
                    # 选号阶段统一读账号状态（status 属性，docs/channel-error-semantics-design.md）。
                    # status 现算：disabled / 凭证失效 / 额度耗尽 / 永久冻结 / 临时冷却 / 未初始化 → 拦；
                    # AUTH_FAILED / CHECKING / MODEL_FROZEN / AVAILABLE → 放行（诊断态与部分模型冻结
                    # 不饿死好号；模型级具体冻结由下方 is_model_frozen 二维判，账号级不一刀切）。
                    # 冻结时长刷新语义、refresh_freeze_on_failure 等底层机制未变（status 只读不改）。
                    # 测试（is_test）旁路 disabled；探测（is_probe）旁路 disabled/冻结——探测对象正是
                    # 异常账号，探测成功可经 clear_runtime_freeze_on_success 自动解冻。
                    if not is_test and not is_probe:
                        if account_client.state() not in ROUTABLE_STATES:
                            st = account_client.state()
                            if st is AccountState.DISABLED:
                                skip_reasons["account_disabled"] += 1
                            elif st is AccountState.CREDENTIAL_INVALID or st is AccountState.QUOTA_EXHAUSTED:
                                skip_reasons["account_frozen"] += 1   # 条件态：等重新授权/签到
                            elif st is AccountState.FROZEN:
                                skip_reasons["account_frozen"] += 1
                            continue
                        # 模型级冻结：该账号该模型是否被冻结（账号级未冻、只冻部分模型时不拦账号）
                        if account_client.is_model_frozen(routed_model):
                            skip_reasons["account_model_cooldown"] += 1
                            continue
                    elif not is_test:  # is_probe：尊重 disabled，但旁路冻结（探测对象即异常账号）
                        if account_client.disabled:
                            skip_reasons["account_disabled"] += 1
                            continue

                    for endpoint_config in channel_protocol_candidates:
                        endpoint_protocol = None
                        if isinstance(endpoint_config, dict):
                            endpoint_protocol = endpoint_config.get("protocol")
                        endpoint_protocol = endpoint_protocol or getattr(account_client.provider, "protocol", None) or getattr(account_client.provider, "channel_protocol", None) or "openai"
                        endpoint_models = endpoint_config.get("models") or [] if isinstance(endpoint_config, dict) else []
                        endpoint_model_bound = bool(endpoint_models and routed_model in endpoint_models)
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
                            "endpoint_model_bound": endpoint_model_bound,
                            "input_window_tokens": input_window_tokens,
                            "input_token_estimate": input_token_estimate,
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
                        if model_route.get("enable_1m_context"):
                            route_info["enable_1m_context"] = True
                        if model_route.get("extra_config"):
                            route_info["extra_config"] = model_route.get("extra_config")
                        candidates.append({
                            "provider_name": provider_name,
                            "account_client": account_client,
                            "routed_model": routed_model,
                            "upstream_model_id": upstream_model_id,
                            "route_info": route_info,
                        })
            # 该模型的全部候选渠道都在 TPM 冷却 → 模型整体不可得，记入 tpm_limited 供收口。
            if tpm_cooling_rows and tpm_cooling_rows == len(model_candidates):
                tpm_limited_models.append(routed_model)
        return candidates, tpm_limited_models, dict(skip_reasons)

    @staticmethod
    def _prefer_same_protocol_candidates(candidates: list[dict], request_protocol: str | None) -> list[dict]:
        """协议行偏好：显式勾选模型的行优先，其次同协议行。

        勾选模型代表该模型必须走这条链路（管理员显式绑定），优先级高于协议直通；
        协议只在"是否绑定模型"相同的档内做次级排序。任一档为空则回退到全集。
        """
        def rank(c: dict) -> int:
            info = c.get("route_info") or {}
            bound = bool(info.get("endpoint_model_bound"))
            same = bool(info.get("same_protocol"))
            if bound:
                return 0 if same else 1
            return 2 if same else 3

        if not request_protocol and not any((c.get("route_info") or {}).get("endpoint_model_bound") for c in candidates):
            return candidates
        best = min((rank(c) for c in candidates), default=3)
        preferred = [c for c in candidates if rank(c) == best]
        return preferred or candidates

    @classmethod
    def _apply_session_pin(cls, candidates: list[dict], session_id: str | None, reasons: dict[str, int]) -> list[dict]:
        """会话→账号硬绑定过滤：开启 session_pin 的渠道里，本会话只准走已钉住的账号。

        只影响「开了 session_pin」的渠道；同一请求里其它渠道的候选原样保留。
        钉住账号已不在候选（冻结/额度/禁用/401 后被排除）时，该渠道的候选全部剔除
        并记 skip reason —— 调用方据此报 no_available_account，而不是偷偷换号；
        换号的代价是上游把整段对话判成「共享/轮换账号」直接拒绝。
        """
        if not session_id or not candidates:
            return candidates
        pinned: dict[str, str] = {}
        kept: list[dict] = []
        for c in candidates:
            provider_name = c.get("provider_name")
            if not cls._provider_pins_session(provider_name):
                kept.append(c)
                continue
            if provider_name not in pinned:
                pinned[provider_name] = cls._pinned_account(session_id, provider_name) or ""
            target = pinned[provider_name]
            if not target:
                kept.append(c)
                continue
            account_client = c.get("account_client")
            if getattr(account_client, "username", None) == target:
                kept.append(c)
        if len(kept) != len(candidates):
            reasons[cls.SESSION_PIN_SKIP_REASON] = reasons.get(cls.SESSION_PIN_SKIP_REASON, 0) + (len(candidates) - len(kept))
        return kept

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
        candidates = cls._avoid_last_provider(candidates, session_id)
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
        candidates = cls._avoid_last_provider(candidates, session_id)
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
        candidates = cls._avoid_last_provider(candidates, session_id)
        return random.choice(candidates)

    @classmethod
    async def _select_largest_context(cls, candidates: list[dict], messages: list[dict] | None, session_id: str | None = None) -> dict | None:
        """压缩专用选路：按候选的对外输入窗口从大到小排序，取第一个。

        复用既有选路尾部管线（候选已在 _collect_candidates 过完冻结/冷却/TPM 等可用性），
        这里只决定「在所有可用的压缩模型里，优先用窗口最大的那个」——窗口越大越能装下整段
        历史。窗口取该候选 routed_model 的对外窗口上限（渠道行 extra_config.max_context_tokens
        优先，未声明回落模型元数据 max_context_tokens，与 _collect_candidates 的过滤口径一致）；
        未知窗口（0）排在已知窗口之后。同窗口按优先级/权重兜底，避免完全平局。
        """
        if not candidates:
            return None

        # 取一次共享快照供 window_of 复用（避免每个候选各取一次）。
        snap = model_catalog.current_snapshot()
        meta_snapshot = {
            "metadata": getattr(snap, "metadata", None) or {},
            "group_metadata": getattr(snap, "group_metadata", None) or {},
        }

        def window_of(c: dict) -> int:
            routed = c.get("routed_model") or ""
            info = c.get("route_info") or {}
            try:
                extra = info.get("extra_config") or {}
                cap = int(extra.get("max_context_tokens") or 0) if isinstance(extra, dict) else 0
            except (TypeError, ValueError):
                cap = 0
            if cap > 0:
                return cap
            try:
                metadata, _ = cls._metadata_for_model(
                    routed, meta_snapshot.get("metadata") or {}, meta_snapshot.get("group_metadata") or {},
                )
                return int(metadata.get("max_context_tokens") or 0)
            except Exception:  # noqa: BLE001
                return 0

        return sorted(
            candidates,
            key=lambda c: (-window_of(c), c["account_client"].priority, -c["account_client"].weight)
        )[0]

    @classmethod
    def _estimate_prompt_tokens(cls, messages: list[dict] | None, model_id: str = "") -> int:
        """估算 prompt token：复用主流程 tokenizer（按模型规则选 tiktoken），短请求退化为字符粗估避免开销。

        整段 messages **一次**序列化 + 一次分词，不要逐条消息各跑一遍。逐条会为每条消息各做
        一次规则正则解析、sha1 指纹和分词（Anthropic 内容块形态下还要每条一次 json.dumps），
        长会话下是选路热路径的纯 CPU 大头（实测 401 条消息逐条 68ms，整段一次 74ms，但走
        estimate_request_tokens 能让缓存键与请求级估算完全一致——请求级已算过就直接命中，
        实际接近 0）。口径只用于计费偏好（比值钳制 0.8~2.0）与窗口量级判断，整段与逐条之和
        的百分之几差异无影响。
        """
        if not messages:
            return 0
        total_chars = sum(len(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
        if total_chars < 500:
            # 短请求走快速路径，字符粗估即可
            return total_chars // 3
        return estimate_request_tokens(model_id, {"messages": messages}, "chat")["input_tokens"]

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
        的 routed_model（billing 偏好只需量级，规则差异可忽略）。

        优先复用候选自带的 route_info.input_token_estimate——那是请求级预占估算（main.py
        已用同一份 messages 全量编码过），评分再编一遍等于把最大热点翻倍（py-spy 实测
        _estimate_prompt_tokens 独占 28% 主线程）。候选缺该值或为 0（压缩选路会清零）才
        回退本地编码，且估算结果缓存到首个候选的 route_info，重选路时直接命中。"""
        if not messages:
            return 0
        first = candidates[0] if candidates else None
        if first is not None:
            route_info = first.get("route_info") or {}
            est = route_info.get("_billing_prompt_tokens")
            if est:
                return int(est)
            est = int(route_info.get("input_token_estimate") or 0)
            if est:
                route_info["_billing_prompt_tokens"] = est
                return est
        model_id = first.get("routed_model", "") if first else ""
        tokens = cls._estimate_prompt_tokens(messages, model_id)
        if first is not None and tokens:
            (first.setdefault("route_info", {}))["_billing_prompt_tokens"] = tokens
        return tokens

    @classmethod
    def _zero_score_cause(cls, info: dict | None) -> str:
        """把一个 0 分候选归到具体原因（纯诊断，不参与判定）。

        评分是乘性链，任一项为 0 总分即 0；但 429 只报「选择策略未返回候选」时，
        「有没有账号」「账号是否健康」「额度/余量是否被打成 0」三者混在一起，
        现场无法区分。这里按因子优先级反推主因，供 detail 直接点名。
        """
        info = info or {}
        if info.get("balance_low"):
            return "balance"
        if info.get("frozen"):
            return "blocked"
        if not info.get("quota_score", 1):
            return "quota"
        if not info.get("headroom_score", 1):
            return "headroom"
        if not info.get("input_window_factor", 1):
            return "window"
        return "other"

    @classmethod
    def _record_zero_score_causes(cls, candidates: list[dict]) -> dict[str, int]:
        """统计本次全 0 分的主因分布，并返回（同时挂到类属性供收口处取用）。"""
        causes: dict[str, int] = {}
        for c in candidates:
            cause = cls._zero_score_cause(c.get("_score_info"))
            causes[cause] = causes.get(cause, 0) + 1
        cls._last_zero_score_causes = causes
        return causes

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
                score_info = cls._intelligent_score(c["provider_name"], c["account_client"], c["routed_model"], session_id, rel, ttft_min, c.get("upstream_model_id"), c.get("volume_factor", 0.0), c["route_info"].get("input_token_estimate", 0), c["route_info"].get("input_window_tokens", 0))
                billing_factor = cls._billing_preference(c["provider_name"], messages, c["routed_model"], estimated_tokens=est_tokens)
                score_info["billing_factor"] = billing_factor
                c["route_info"]["score"] = score_info.get("score", 0) * billing_factor
                c["_score_info"] = score_info
                c["_scored"] = True
        # 评分全 0（全部冻结 / 熔断冷却 / 余额不足）时不再做"恢复性探测"：选路无时间成本，
        # LRU 探测没有意义，反而会反复重试已知在报错的渠道。直接返回 None，交由组回退 / 429。
        # 返回前把「谁把分打成 0」记下来，让 429 detail 能点名（见 _zero_score_cause）。
        valid = [c for c in candidates if c["route_info"]["score"] > 0]
        if not valid:
            cls._record_zero_score_causes(candidates)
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
                score_info = cls._fast_intelligent_score(c["provider_name"], c["account_client"], c["routed_model"], session_id, rel, ttft_min, c.get("upstream_model_id"), c.get("volume_factor", 0.0), c["route_info"].get("input_token_estimate", 0), c["route_info"].get("input_window_tokens", 0))
                billing_factor = cls._billing_preference(c["provider_name"], messages, c["routed_model"], estimated_tokens=est_tokens)
                score_info["billing_factor"] = billing_factor
                c["route_info"]["score"] = score_info.get("score", 0) * billing_factor
                c["_score_info"] = score_info
                c["_scored"] = True
        # 评分全 0（全部冻结 / 熔断冷却 / 余额不足）时不再做"恢复性探测"：选路无时间成本，
        # LRU 探测没有意义，反而会反复重试已知在报错的渠道。直接返回 None，交由组回退 / 429。
        valid = [c for c in candidates if c["route_info"]["score"] > 0]
        if not valid:
            cls._record_zero_score_causes(candidates)
            return None
        # 间歇性探索：小概率忽略速度权重，在池内所有健康渠道间均匀随机撒一次流量，
        # 防止流量锁死在 top1/top2 两个渠道上、其余已进池渠道永远拿不到机会更新自己的健康度数据。
        # （无 ttft 数据的渠道本就给中位 0.5 分、不会被饿死；这里只解决"进了池但权重太小抽不中"。）
        if random.random() < cls.FAST_EXPLORATION_RATE:
            # explore 轮不避让，保持池内均匀随机撒流量
            return cls._provider_first_weighted_pick(valid, explore=True)
        # 正常轮：避开上一轮命中的渠道，打破连续命中同一渠道的粘性。
        # _avoid_last_provider 在仅剩单渠道时回退原候选（filtered or candidates），不会饿死。
        avoided = cls._avoid_last_provider(valid, session_id)
        return cls._provider_first_weighted_pick(avoided)

    @classmethod
    async def _try_reserve(cls, candidate: dict, messages: list[dict] | None, *, is_test: bool = False, is_probe: bool = False, token_estimate: int = 0):
        """尝试占位，返回 ``(成功元组, LimitDecision)``。

        测试（is_test）/定时检测（is_probe）**同样走预占**：任何打到上游的请求都必须占
        每账号并发槽位——并发已满时测试/探测会被拒（reason=concurrent_limit，按预占失败
        换候选/收口），不再照发不误。预占内部按 ``_is_test`` 标记区分口径：只占并发，
        不写 RPM/RPD/RPH/token 账本、不查冻结键（被测目标正是冻结/冷却中的账号），
        「测试反而把被测账号冻结/耗额度」从结构上仍然不可能。失败后的冻结/健康度差异
        在执行阶段失败收口处区分（is_test 不冻结，is_probe 走正常冻结）。
        """
        account_client = candidate["account_client"]
        account_client._is_test = is_test or is_probe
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
                if not (is_test or is_probe):
                    # 健康度/轮换信号只由真实流量驱动（与执行层「测试不改健康度」同口径）。
                    account_client._stats.record_pick(now)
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
        is_probe: bool = False,
        token_estimate: int = 0,
        deadline=_DEFAULT_SELECTION_DEADLINE,
        suppress_exhausted_log: bool = False,
    ):
        remaining = list(candidates)
        # 清掉上一轮（可能是别的请求）留下的 0 分归因，避免把别人的原因挂到本次 429 上。
        cls._last_zero_score_causes = {}
        # 正常情况下每次 reserve 拒绝都会缩减 remaining；显式上限用于防御自定义策略
        # 返回集合外候选或未来改动漏删，避免高并发下形成无界 while/Redis 热循环。
        max_selection_attempts = len(remaining)
        selection_attempts = 0
        # 请求级选择时限：到点即停，避免单个 attempt 在 reserve 循环里久等拖垮整体 deadline。
        # 测试/探测模式不设时限（用例常构造大量候选、又要确定性遍历完）。
        bypass_selection = is_test or is_probe
        if deadline is _DEFAULT_SELECTION_DEADLINE:
            deadline = None if bypass_selection else time.monotonic() + cls.SELECTION_DEADLINE_MS / 1000.0
        reserve_failures = 0
        while remaining and selection_attempts < max_selection_attempts:
            if deadline is not None and time.monotonic() >= deadline:
                reasons["selection_deadline"] = reasons.get("selection_deadline", 0) + len(remaining)
                if not suppress_exhausted_log:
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
                # 测试/探测模式：只验证账号/模型连通性，不看评分门槛。策略因冻结/冷却/
                # 余额不足把候选全打 0 分而返回 None 时，直接取当前有效集第一个强制绑定，
                # 让请求真的打到目标账号（is_test 不冻结；is_probe 走正常冻结）。
                if bypass_selection:
                    selected = remaining[0]
                else:
                    reasons["selection_returned_none"] = reasons.get("selection_returned_none", 0) + 1
                    # 智能策略把候选全打 0 分时，这一条是唯一能让「明明有账号」自证的地方：
                    # 把主因分布一并记进 reasons，429 detail 会显示「评分为0：日额度已为 0 xN」。
                    for _cause, _count in (cls._last_zero_score_causes or {}).items():
                        _key = f"score_zero_{_cause}"
                        reasons[_key] = reasons.get(_key, 0) + _count
                    cls._last_zero_score_causes = {}
                    return None
            reserved, decision = await cls._try_reserve(selected, messages, is_test=is_test, is_probe=is_probe, token_estimate=token_estimate)
            if reserved:
                return reserved
            reason = (decision.reason if decision is not None else None) or "reservation_denied"
            reasons[reason] = reasons.get(reason, 0) + 1
            # reserve 失败后、下一次 select 前轻量退避，削减高并发下对 Redis 的热循环压力。
            # 指数增长带上限；测试/探测模式跳过以免拖慢用例。
            if not bypass_selection:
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
            if not suppress_exhausted_log:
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
        is_probe: bool = False,
    ):
        """候选公共尾部：协议偏好 → 上游模型偏好 → 打 volume_factor → 记阶段 → 选择预占。

        原 _get_available_client_with_provider 的 4 个分支（专用线路/model_random/
        模型组/普通模型）尾部逻辑完全一致，此处收敛成一处，杜绝复制粘贴漂移。
        命中返回成功元组，否则返回 None（各分支据此决定继续或抛无可用）。

        协议偏好 / 上游模型亲和只是「先试谁」的排序，不是「只试谁」的过滤：偏好子集
        （例如带绑定协议行的组1）全部预占失败时，必须回退到被偏好排除的其余候选
        （组2..N），否则会退化成「组1 没选上就跳过后面所有组」——候选明明还在池子里
        却直接报 no_available_account。两段式：先偏好子集，耗尽再回退全集差集。

        两段共用同一个总时限（一次预算摊两批，耗时不会翻倍），且优先批失败时的
        「选择耗尽」告警与计数不外露——它还没到最终收口，回退批可能成功；回退批的
        失败照常记入 reasons / 日志。回退批拿到的是同一个 deadline 对象。
        """
        if not candidates:
            return None
        # 会话→账号硬绑定必须排在一切偏好之前：偏好只调整「先试谁」，钉住是「只准谁」。
        candidates = cls._apply_session_pin(candidates, session_id, reasons)
        if not candidates:
            return None
        preferred = cls._prefer_same_protocol_candidates(candidates, request_protocol)
        preferred = cls._prefer_same_upstream_model_candidates(preferred, strategy)
        for c in preferred:
            c["volume_factor"] = volume_factor
        _record_routing_stage_once("candidate_collect_ms", candidate_started)
        candidate_ids = {id(c) for c in candidates}
        preferred_ids = {id(c) for c in preferred}
        narrowed = preferred_ids != candidate_ids
        bypass_selection = is_test or is_probe
        # 一个总时限，两批共享；测试/探测不设限（None）。
        shared_deadline = None if bypass_selection else time.monotonic() + cls.SELECTION_DEADLINE_MS / 1000.0
        # 优先批之后还有回退批时，压掉优先批的「耗尽/超时」告警：它还没到最终收口，
        # 回退批可能成功，提前打 warning 会把成功请求报成像失败。
        reserved = await cls._select_and_reserve_candidates(
            preferred, select_fn, messages, session_id, reasons, is_test=is_test, is_probe=is_probe,
            deadline=shared_deadline, suppress_exhausted_log=narrowed,
        )
        if reserved:
            return reserved
        if not narrowed:
            return None  # 偏好未收缩候选集，已全部试过，无需回退。
        # 优先批已把共享时限用尽则回退无意义，避免空跑一次选择。
        if shared_deadline is not None and time.monotonic() >= shared_deadline:
            return None
        fallback = [c for c in candidates if id(c) not in preferred_ids]
        if not fallback:
            return None
        for c in fallback:
            c["volume_factor"] = volume_factor
        return await cls._select_and_reserve_candidates(
            fallback, select_fn, messages, session_id, reasons, is_test=is_test, is_probe=is_probe,
            deadline=shared_deadline,
        )

    # ── 主选择方法（重构后）──────────────────────

    @classmethod
    async def _real_model_filter_nodes(
        cls, model_id: str, is_group: bool, is_test: bool, is_probe: bool, snapshot=None,
    ) -> list[tuple[set, set]] | None:
        """真实模型多方案过滤节点：[(渠道白, 渠道黑), ...] 按降级顺序。

        激活方案（顶层投影）打头，随后是标记 is_backup 的方案按数组顺序。返回 None 表示
        不走方案链（模型组请求 / 测试探测 / 非 real 行 / 无多套方案），调用方退回单节点
        ——与原单次过滤行为完全一致。方案身份是 id；models 不参与（真实模型的候选模型
        恒为自身，方案只提供渠道档位）。
        """
        if is_group or is_test or is_probe:
            return None
        snap = snapshot or model_catalog.current_snapshot()
        groups = getattr(snap, "groups", None)
        if not isinstance(groups, Mapping):
            return None
        row = groups.get(model_id)
        if not isinstance(row, Mapping) or str(row.get("kind") or "custom") != "real":
            return None
        schemes = row.get("schemes")
        if not isinstance(schemes, (list, tuple)) or len(schemes) <= 1:
            return None

        def _filters(scheme: Mapping) -> tuple[set, set]:
            whitelist = {p for p in (scheme.get("provider_whitelist") or []) if isinstance(p, str) and p}
            blacklist = {p for p in (scheme.get("provider_blacklist") or []) if isinstance(p, str) and p}
            return whitelist, blacklist

        active_id = str(row.get("active_scheme") or "").strip()
        active = next((s for s in schemes if isinstance(s, Mapping) and str(s.get("id") or "").strip() == active_id), None)
        if active is None:
            active = next((s for s in schemes if isinstance(s, Mapping)), None)
        if active is None:
            return None
        nodes = [_filters(active)]
        for scheme in schemes:
            if scheme is active or not isinstance(scheme, Mapping):
                continue
            if not scheme.get("is_backup"):
                continue
            nodes.append(_filters(scheme))
        return nodes if len(nodes) > 1 else None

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
        is_probe: bool = False,
        snapshot=None,
        input_token_estimate: int = 0,
        compression_candidates: list[str] | None = None,
        request_body: dict | None = None,
        session_route_model: str | None = None,
    ) -> tuple[BaseProvider, str, AccountClient]:
        """获取模型的可用客户端及提供商名称。

        渠道白/黑名单由调用方显式传入（``provider_whitelist`` / ``provider_blacklist``），
        选账号层不再从 api_key 内部推导。``account_whitelist`` / ``is_test`` / ``is_probe``
        为测试/探测专用。

        ``compression_candidates``：非空时走**压缩专用选路**——候选模型改用此列表（来自被压缩
        模型在 model_groups 上配置的 compress_models），跳过本地窗口过滤（让上游用其真实窗口
        裁决，避免"装不下被打成 no_available_account"），并改用 _select_largest_context 按窗口
        从大到小选。详见 dispatch_entry 的压缩识别与启用。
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

        # 3. 按请求模型的渠道标签白/黑名单。自定义模型读组配置；直连真实模型读
        # kind='real' 行自己的过滤。两者共享候选过滤管线，但目录索引彼此隔离。
        group_whitelist, group_blacklist = (set(), set())
        filter_getter = (
            config.Config.get_model_group_provider_filter
            if is_group
            else config.Config.get_real_model_provider_filter
        )
        group_whitelist, group_blacklist = await _timed_routing_call(
            "provider_filter_ms", _catalog_call(filter_getter, model_id, snapshot=snapshot)
        )
        # 真实模型多方案：激活方案打头，is_backup 方案按数组顺序降级（渠道档位兜底）。
        # 单方案/无方案/模型组/测试探测 → None，退回单节点，行为与原实现完全一致。
        filter_nodes = await cls._real_model_filter_nodes(model_id, is_group, is_test, is_probe, snapshot)
        if filter_nodes is None:
            filter_nodes = [(group_whitelist, group_blacklist)]
        # 渠道白/黑名单由调用方显式传入（无内部回退推导）。
        key_whitelist, key_blacklist = provider_whitelist, provider_blacklist

        # 会话线路记忆统一按原始请求模型取（备份组/方案降级时 model_id 会变成派生名）。
        route_model_key = session_route_model or model_id
        # 读该会话的线路记忆（一次请求一次 Redis 读，幂等），并判断它属于哪种处理：
        #   sticky（spec 要求固定）→ 记忆路由单独作为第一个策略分组，其余分组顺延；
        #   boost（走过一次）      → 记忆路由注入第 1 分组参与竞争，保留 ×2.0 软升权。
        await cls._load_session_routes_into_scope(session_id)
        _route_ctx = current_routing_request_ctx() or {}
        _pin_body = request_body if request_body is not None else _route_ctx.get("body")
        route_kind = await cls._session_route_group_kind(session_id, route_model_key, _pin_body)
        sticky_route = cls._session_route_sticky_route(session_id, route_model_key) if route_kind else None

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

        # ── 压缩专用选路 ──
        # 命中「上下文压缩」且该模型配了压缩模型列表时：候选模型改用压缩列表，跳过本地
        # 窗口过滤（让上游用真实窗口裁决），改用「按窗口从大到小」的选择策略。其余可用性
        # 过滤（冻结/冷却/TPM/账号白名单等）与普通路径完全一致，复用同一套 _collect_candidates。
        if compression_candidates:
            candidate_models = [
                m for m in compression_candidates
                if m and cls.has_model_route(m)
            ]
            if candidate_models:
                is_group = False            # 压缩列表是扁平的真实模型列表，按单模型逐候选收集
                group_whitelist, group_blacklist = (set(), set())
                filter_nodes = [(set(), set())]
                input_token_estimate = 0    # 关掉本地窗口过滤：让上游裁决
                select_fn = cls._select_largest_context
                strategy = "compression"
        # 仅智能策略读取当前 API Key 的 RPM 用量；其他策略不增加 Redis 查询。
        # （压缩策略非 intelligent，volume_factor 保持 0.0。）
        volume_factor = await _timed_routing_call(
            "candidate_volume_factor_ms", cls._api_key_volume_factor(api_key)
        ) if strategy in {"intelligent", "fast_intelligent"} else 0.0

        # 会话线路（策略分组层，唯一入口，四个分支共用）
        # 路由 = 渠道+账号+模型。cache 里存的是完整路由。
        #   sticky：spec 要求固定 → 记忆路由单独作为第 1 个分组，其余分组顺延；
        #           该分组不可用（无候选/预占失败）即达到退出条件，删缓存后继续原分组。
        #   boost：走过一次但 spec 不要求固定 → 把记忆路由注入第 1 分组参与竞争，
        #           保留 ×2.0 软升权；记忆路由不可用则删缓存。
        # 分组收集不受模型策略的渠道白/黑名单约束（用户口径），但仍走完整可用性门。
        boost_candidates: list[dict] = []
        # 显式专用线路是调用方给定的硬约束：记忆路由不在它放行的 entry 里就不参与本次选路
        # （不删缓存——别的没有专用线路的请求仍可能用它）。
        if route and sticky_route:
            if not any(
                cls._entry_admits_session_route(e, sticky_route)
                for e in cls._route_entries(route)
            ):
                route_kind = None
                sticky_route = None
        # 压缩请求走压缩模型列表，与记忆路由不是同一条线路；测试/探测也不改会话记忆。
        if route_kind and sticky_route and strategy != "compression" and not (is_test or is_probe):
            session_cands, _, _ = await cls._session_route_candidates_for(
                sticky_route, model_id=model_id, exclude_accounts=exclude_accounts,
                messages=messages, operation=operation,
                key_whitelist=key_whitelist, key_blacklist=key_blacklist,
                route=route, request_protocol=request_protocol,
                account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe,
                snapshot=snapshot, input_token_estimate=input_token_estimate,
            )
            for c in session_cands:
                try:
                    c.setdefault("route_info", {})["session_route"] = "sticky"
                except Exception:  # noqa: BLE001 - 观测字段失败不影响选路
                    pass
            # 本次重试被排除（并发满/429 等瞬态）：路由本身没坏，只当次不固定、不删缓存。
            transient_excluded = (
                (sticky_route.get("provider_name"), sticky_route.get("username")) in set(exclude_accounts or ())
            )
            if route_kind == "sticky":
                if session_cands:
                    sticky_reasons: dict[str, int] = defaultdict(int)
                    reserved = await cls._prepare_and_reserve(
                        session_cands, select_fn=cls._select_first, request_protocol=request_protocol,
                        strategy=strategy, volume_factor=volume_factor, messages=messages,
                        session_id=session_id, reasons=sticky_reasons,
                        candidate_started=candidate_started, is_test=is_test, is_probe=is_probe,
                    )
                    if reserved:
                        return reserved
                if not transient_excluded:
                    # 固定分组不可用：退出条件，删缓存，本次走原策略分组。
                    cls.release_session_route(
                        session_id, sticky_route.get("provider_name"),
                        model_id=route_model_key, username=sticky_route.get("username"),
                    )
                route_kind = None
                sticky_route = None
            elif session_cands:
                boost_candidates = session_cands
                for c in boost_candidates:
                    try:
                        c.setdefault("route_info", {})["session_route"] = "boost"
                    except Exception:  # noqa: BLE001 - 观测字段失败不影响选路
                        pass
            else:
                # 走过一次但路由不可用：删缓存，继续原分组。
                if not transient_excluded:
                    # 走过一次但路由不可用：删缓存，继续原分组。
                    cls.release_session_route(
                        session_id, sticky_route.get("provider_name"),
                        model_id=route_model_key, username=sticky_route.get("username"),
                    )
                route_kind = None
                sticky_route = None

        # 4. 根据模型类型收集候选并选择
        route_entries = cls._route_entries(route)

        if route:
            # ── 专用线路 ──
            merged_reasons: dict[str, int] = defaultdict(int)
            tpm_limited_all = []
            for entry_index, entry in enumerate(route_entries):
                candidates, tpm_limited, reasons = await _timed_routing_call(
                    "candidate_scan_ms",
                    cls._collect_candidates(
                        model_id, candidate_models, exclude_accounts, messages, operation,
                        group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                        route=route, restrict_to_entries=[entry], request_protocol=request_protocol,
                        account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe, snapshot=snapshot,
                        input_token_estimate=input_token_estimate,
                    ),
                )
                if entry_index == 0 and boost_candidates:
                    candidates = cls._inject_session_route_candidates(candidates, boost_candidates)
                for k, v in reasons.items():
                    merged_reasons[k] += v
                tpm_limited_all.extend(tpm_limited)
                if not candidates:
                    continue
                reserved = await cls._prepare_and_reserve(
                    candidates, select_fn=select_fn, request_protocol=request_protocol,
                    strategy=strategy, volume_factor=volume_factor, messages=messages,
                    session_id=session_id, reasons=merged_reasons,
                    candidate_started=candidate_started, is_test=is_test, is_probe=is_probe,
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
            cls._raise_no_available(model_id, operation, dict(merged_reasons), prefix=prefix)

        if is_group and strategy == "model_random":
            # ── 模型随机：先随机模型，再在该模型内走渠道随机 ──
            shuffled_models = list(candidate_models)
            random.shuffle(shuffled_models)
            merged_reasons: dict[str, int] = defaultdict(int)
            for member_index, member_model in enumerate(shuffled_models):
                candidates, _, reasons = await _timed_routing_call(
                    "candidate_scan_ms",
                    cls._collect_candidates(
                        model_id, [member_model], exclude_accounts, messages, operation,
                        group_whitelist, group_blacklist, key_whitelist, key_blacklist,
                        request_protocol=request_protocol,
                        account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe, snapshot=snapshot,
                        input_token_estimate=input_token_estimate,
                    ),
                )
                if member_index == 0 and boost_candidates:
                    candidates = cls._inject_session_route_candidates(candidates, boost_candidates)
                for k, v in reasons.items():
                    merged_reasons[k] += v
                if not candidates:
                    continue
                reserved = await cls._prepare_and_reserve(
                    candidates, select_fn=cls._select_channel_random, request_protocol=request_protocol,
                    strategy=strategy, volume_factor=volume_factor, messages=messages,
                    session_id=session_id, reasons=merged_reasons,
                    candidate_started=candidate_started, is_test=is_test, is_probe=is_probe,
                )
                if reserved:
                    return reserved
            cls._raise_no_available(model_id, operation, dict(merged_reasons))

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
                        account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe, snapshot=snapshot,
                        input_token_estimate=input_token_estimate,
                    ),
                )
                all_candidates.extend(candidates)
                tpm_limited_all.extend(tpm_limited)
                for k, v in reasons.items():
                    merged_reasons[k] += v

            if boost_candidates:
                all_candidates = cls._inject_session_route_candidates(all_candidates, boost_candidates)
            if not all_candidates:
                if tpm_limited_all and len(tpm_limited_all) == len(candidate_models):
                    cls._raise_no_available(
                        model_id, operation, dict(merged_reasons),
                        code_override="rate_limit_exceeded",
                        detail_override=f"模型 '{model_id}' 达到 TPM 限制",
                    )
                cls._raise_no_available(model_id, operation, dict(merged_reasons))

            reserved = await cls._prepare_and_reserve(
                all_candidates, select_fn=select_fn, request_protocol=request_protocol,
                strategy=strategy, volume_factor=volume_factor, messages=messages,
                session_id=session_id, reasons=merged_reasons,
                candidate_started=candidate_started, is_test=is_test, is_probe=is_probe,
            )
            if reserved:
                return reserved
            cls._raise_no_available(model_id, operation, dict(merged_reasons))

        # ── 普通模型 ──
        # 单节点时与原实现逐行等价（收集 → 预占 → 耗尽报错）；真实模型多方案时按
        # 方案链逐档降级：激活方案无候选/预占耗尽 → 下一套 is_backup 方案，全部耗尽
        # 才收口报错（原因按节点累加）。TPM 限制是模型级检查，与过滤节点无关。
        merged_reasons: dict[str, int] = defaultdict(int)
        last_tpm_limited: list[str] = []
        saw_candidates = False
        for node_index, (node_whitelist, node_blacklist) in enumerate(filter_nodes):
            candidates, tpm_limited, reasons = await _timed_routing_call(
                "candidate_scan_ms",
                cls._collect_candidates(
                    model_id, candidate_models, exclude_accounts, messages, operation,
                    node_whitelist, node_blacklist, key_whitelist, key_blacklist,
                    request_protocol=request_protocol,
                    account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe, snapshot=snapshot,
                    input_token_estimate=input_token_estimate,
                ),
            )
            if node_index == 0 and boost_candidates:
                candidates = cls._inject_session_route_candidates(candidates, boost_candidates)
            last_tpm_limited = tpm_limited
            for k, v in reasons.items():
                merged_reasons[k] = merged_reasons.get(k, 0) + v
            if not candidates:
                continue
            saw_candidates = True
            reserved = await cls._prepare_and_reserve(
                candidates, select_fn=select_fn, request_protocol=request_protocol,
                strategy=strategy, volume_factor=volume_factor, messages=messages,
                session_id=session_id, reasons=merged_reasons,
                candidate_started=candidate_started, is_test=is_test, is_probe=is_probe,
            )
            if reserved:
                return reserved
        reasons = dict(merged_reasons)
        # 全节点无候选：TPM 限制用专用码收口，否则普通 no_available_account（与原实现一致）。
        if not saw_candidates:
            if last_tpm_limited and len(last_tpm_limited) == len(candidate_models):
                cls._raise_no_available(
                    model_id, operation, reasons,
                    code_override="rate_limit_exceeded",
                    detail_override=f"模型 '{model_id}' 达到 TPM 限制",
                )
            cls._raise_no_available(model_id, operation, reasons)
        # 有候选但预占全部失败；按用户要求统一 429（不做 503）；
        # redis_uncertain / provider_not_initialized 用 service_busy code 区分。
        # context_window_exceeded 优先：请求体量超渠道能接受的输入上限（收集阶段的
        # token 窗口过滤 + 预占阶段渠道 check_message 带出的字节闸都记这个 reason），
        # 它是载荷问题、重试无意义——必须收口成 context_too_large/400（与入口预检同码，
        # 见 _REASON_TO_BUSINESS_CODE），不能被下面的 no_available_account/429 覆盖掉，
        # 否则客户端会按退避重试同一份必然超限的输入。
        if reasons.get("context_window_exceeded"):
            reason_code = "context_too_large"
        elif reasons.get("redis_uncertain") or reasons.get("provider_not_initialized"):
            reason_code = "service_busy"
        else:
            reason_code = "no_available_account"
        cls._raise_no_available(model_id, operation, reasons, code_override=reason_code)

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
        is_probe: bool = False,
        snapshot=None,
        input_token_estimate: int = 0,
        compression_candidates: list[str] | None = None,
        request_body: dict | None = None,
        session_route_model: str | None = None,
    ) -> tuple[BaseProvider, str, AccountClient]:
        """获取模型客户端并保留账号并发占用，调用方需 release。

        渠道白/黑名单由调用方显式传入；``account_whitelist`` / ``is_test`` / ``is_probe`` 为
        测试/探测专用。``is_probe``（定时检测）与 ``is_test`` 同样**照常占每账号并发槽位**
        （只是不写 RPM/TPM 账本、不查冻结键），并发已满时与正常请求一样被拒；失败时走与
        正常请求完全一致的冻结逻辑。

        ``input_token_estimate``：本次请求的预估输入 token（不含输出），用于按输入窗口上限过滤候选：
        渠道行 ``extra_config.max_context_tokens`` 优先，未声明时按模型元数据
        ``max_context_tokens`` 兜底。0 表示不做窗口过滤。

        ``compression_candidates``：非空时走压缩专用选路（见 _get_available_client_with_provider）。
        """
        return await cls._get_available_client_with_provider(
            model_id, exclude_accounts, messages, route, api_key, operation, session_id, request_protocol,
            provider_whitelist=provider_whitelist, provider_blacklist=provider_blacklist,
            account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe, snapshot=snapshot,
            input_token_estimate=input_token_estimate,
            compression_candidates=compression_candidates,
            request_body=request_body,
            session_route_model=session_route_model,
        )

    @classmethod
    async def get_model_group_available_members(cls, model_id: str, snapshot=None) -> list[str]:
        snapshot = snapshot or model_catalog.current_snapshot()
        if not await _catalog_call(config.Config.is_model_group, model_id, snapshot=snapshot):
            return []
        group_models = await _catalog_call(config.Config.get_model_group_models, model_id, snapshot=snapshot)
        # 可用成员只看是否有渠道路由；未配置元数据的成员同样可用。
        return [m for m in group_models if cls.has_model_route(m)]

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
        """Return current catalog-backed model metadata without DB or lazy cache I/O.

        只返回显式元数据；未配置时回落到运行时模型表（``_models_by_id``）的条目。
        默认元数据机制已废弃——这里不再合成 max_tokens/max_context_tokens/modalities
        等默认值，调用方据「字段缺失」跳过相应限制。
        """
        snapshot = model_catalog.current_snapshot()
        record = snapshot.metadata.get(model_id) or snapshot.group_metadata.get(model_id)
        if record is not None:
            # snapshot 被 _freeze 深度冻结（list→tuple、dict→MappingProxyType）。
            # 用 _mutable 还原成普通 list/dict，与 get_model_metadata / _build_models_from_routes
            # 同源；否则调用方拿到 tuple/MappingProxyType 后 isinstance(..., list) 误判，曾导致
            # _model_output_modalities 把 ('image',) 当非法值回退成 ['text']，图片/视频模型一律被
            # 误判为不支持生成。
            return _mutable({key: value for key, value in record.items() if key != "model_id"})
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
