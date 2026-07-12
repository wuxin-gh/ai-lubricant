"""Unified limit manager used by account routing and provider quotas."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta

from loguru import logger

from .backend import RedisLimitBackend
from .rules import LimitDecision, LimitLease, LimitSubject


def _seconds_until_day_end(now: float | None = None) -> int:
    """到本地自然日结束的秒数（rpd 固定窗口的 TTL）。"""
    dt = datetime.fromtimestamp(now or time.time())
    tomorrow = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - dt).total_seconds()))


def _freeze_account(account_client, seconds: int, reason: str) -> None:
    """触线冻结：写内存 cooldown + 异步写 Redis + pubsub 广播。选账号只看内存布尔。"""
    if seconds <= 0:
        return
    provider = account_client.provider
    provider_name = getattr(provider, "PROVIDER_NAME", "")
    username = getattr(provider, "username", "")
    account_client.set_cooldown(seconds, reason)
    try:
        asyncio.create_task(RedisLimitBackend.set_account_cooldown(provider_name, username, seconds, reason))
    except RuntimeError:
        pass
    try:
        import runtime_sync
        asyncio.create_task(runtime_sync.publish(
            runtime_sync.EVENT_COOLDOWN,
            f"{provider_name}:{username}",
            extra={"provider": provider_name, "username": username,
                   "until": time.time() + seconds, "reason": reason},
        ))
    except Exception:
        pass
    logger.warning(f"[{provider_name}] 账号 {username} 触线冻结 {seconds}s: {reason}")


class LimitManager:
    """Central runtime limit checks.

    触线即冻结语义：选账号/预占阶段不读 rpm/rpd/tpm 计数——计数在请求发生时（rpm/rpd）
    与 token 回写时（tpm）累加进 Redis 固定窗口，越线即给账号打 cooldown（时长=窗口剩余 TTL）。
    并发是唯一的预占期硬校验（Redis 原子占用）。
    """

    REQUEST_WINDOW_SECONDS = 60
    TOKEN_WINDOW_SECONDS = 60

    @classmethod
    def account_subject(cls, account_client, model_id: str) -> LimitSubject:
        provider = account_client.provider
        return LimitSubject(
            provider=getattr(provider, "PROVIDER_NAME", ""),
            account=getattr(provider, "username", ""),
            model=model_id,
            routed_model=model_id,
        )

    @classmethod
    async def account_available_locked(
        cls,
        account_client,
        model_id: str | None = None,
        messages: list[dict] | None = None,
        now: float | None = None,
        *,
        is_test: bool = False,
    ) -> LimitDecision:
        now = now or time.time()
        provider = account_client.provider

        # 测试（is_test）请求：跳过账号/渠道的硬禁用与冷却，令其可探测可达性。
        if not is_test:
            if account_client.disabled:
                return LimitDecision(False, account_client.disable_reason or "account disabled")
            # 渠道禁用兜底：候选收集后状态可能变化，正式发送 reserve 阶段再确认一次渠道 enabled。
            channel = getattr(account_client, "channel", None)
            if channel is not None and not getattr(channel, "enabled", True):
                return LimitDecision(False, "channel disabled")
        if not provider.is_init():
            return LimitDecision(False, "provider not initialized")
        if not is_test:
            if now < account_client._cooldown_until:
                return LimitDecision(False, "account cooling down", int(account_client._cooldown_until - now))
            if model_id:
                # 模型级冷却读内存镜像（Redis 为跨重启真相源，启动回灌 + pubsub 同步），零 Redis 往返。
                try:
                    from rate_limiter import ModelClientPool
                    if ModelClientPool._is_account_model_cooling(
                        getattr(provider, "PROVIDER_NAME", ""),
                        getattr(provider, "username", ""),
                        model_id,
                        now,
                    ):
                        return LimitDecision(False, "account model cooling down")
                except ImportError:
                    pass

            if hasattr(account_client, "sync_provider_quota"):
                account_client.sync_provider_quota()
            if getattr(account_client, "_provider_quota_disabled_until", 0) > now:
                return LimitDecision(False, "provider quota cooling down")
            daily_remaining = getattr(account_client, "_provider_daily_remaining", None)
            if daily_remaining is not None and daily_remaining <= 0:
                return LimitDecision(False, "provider daily quota exhausted")

        # 本地窗口只作评分信号维护（不参与限流判定）
        account_client._requests = [t for t in account_client._requests if now - t < cls.REQUEST_WINDOW_SECONDS]
        account_client._token_usages = [
            (t, n) for t, n in account_client._token_usages if now - t < cls.TOKEN_WINDOW_SECONDS
        ]

        quota = getattr(provider, "quotas", None)
        if quota is not None and hasattr(quota, "dimensions"):
            for dim in quota.dimensions():
                if dim.is_exhausted():
                    return LimitDecision(False, f"quota exhausted: {dim.name}")

        if model_id and not await provider.check_message(model_id, messages):
            return LimitDecision(False, "provider message quota exceeded")

        return LimitDecision(True)

    @classmethod
    async def acquire_account_locked(
        cls,
        account_client,
        model_id: str,
        messages: list[dict] | None = None,
        now: float | None = None,
        *,
        is_test: bool = False,
    ) -> LimitLease | None:
        now = now or time.time()
        decision = await cls.account_available_locked(account_client, model_id, messages, now, is_test=is_test)
        if not decision.allowed:
            return None

        subject = cls.account_subject(account_client, model_id)
        lease = LimitLease(subject=subject, lease_id=f"lease:{uuid.uuid4().hex}")

        # 并发：唯一的预占期硬校验（Redis 原子占用，多实例正确）
        if account_client.concurrent_limit > 0:
            redis_acquired = await RedisLimitBackend.acquire_concurrency(
                subject.account_key, account_client.concurrent_limit, lease.lease_id
            )
            if redis_acquired is False:
                return None
            lease.concurrency_acquired = redis_acquired is True

        # rpm/rpd：固定窗口计数（发送即计），触线→冻结账号到窗口末；本次请求仍放行（接受瞬时超发）
        await cls._record_request_and_maybe_freeze(account_client, subject, now)

        await account_client.provider.record_message(model_id, messages)
        account_client._requests.append(now)  # 本地评分信号
        account_client._in_flight += 1
        account_client._limit_leases.append(lease)
        return lease

    @classmethod
    async def _record_request_and_maybe_freeze(cls, account_client, subject: LimitSubject, now: float) -> None:
        rpm_limit = int(getattr(account_client, "rpm_limit", 0) or 0)
        rpd_limit = int(getattr(account_client, "rpd_limit", 0) or 0)
        if rpm_limit > 0:
            result = await RedisLimitBackend.incr_window(f"{subject.account_key}:rpm", cls.REQUEST_WINDOW_SECONDS)
            if result is not None:
                count, ttl = result
                if count >= rpm_limit:
                    _freeze_account(account_client, ttl, f"rpm 触线 {count}/{rpm_limit}")
        if rpd_limit > 0:
            result = await RedisLimitBackend.incr_window(f"{subject.account_key}:rpd", _seconds_until_day_end(now))
            if result is not None:
                count, ttl = result
                if count >= rpd_limit:
                    _freeze_account(account_client, ttl, f"rpd 触线 {count}/{rpd_limit}")

    @classmethod
    async def release_account_locked(cls, account_client) -> None:
        lease = account_client._limit_leases.pop() if account_client._limit_leases else None
        if lease and lease.concurrency_acquired:
            await RedisLimitBackend.release_concurrency(lease.subject.account_key, lease.lease_id)
        if account_client._in_flight > 0:
            account_client._in_flight -= 1

    @classmethod
    async def record_account_tokens(cls, account_client, tokens: int) -> None:
        if tokens <= 0:
            return
        subject = cls.account_subject(account_client, "")
        # tpm：响应后累加（token 数事后才知），触线→冻结到窗口末（接受瞬时超发）
        tpm_limit = int(getattr(account_client, "tpm_limit", 0) or 0)
        result = await RedisLimitBackend.incrby_window(
            f"{subject.account_key}:tpm", tokens, cls.TOKEN_WINDOW_SECONDS
        )
        if result is not None and tpm_limit > 0:
            used, ttl = result
            if used >= tpm_limit:
                _freeze_account(account_client, ttl, f"tpm 触线 {used}/{tpm_limit}")
        now = time.time()
        account_client._token_usages = [
            (t, n) for t, n in account_client._token_usages if now - t < cls.TOKEN_WINDOW_SECONDS
        ]
        account_client._token_usages.append((now, tokens))  # 本地评分信号

    @classmethod
    async def model_tpm_available(cls, model_id: str, limit: int, local_usages: list[tuple[float, int]]) -> bool:
        if limit <= 0:
            return True
        redis_used = await RedisLimitBackend.sum_events(f"model:{model_id}:tokens", cls.TOKEN_WINDOW_SECONDS)
        if redis_used is not None:
            return redis_used < limit
        now = time.time()
        return sum(n for t, n in local_usages if now - t < cls.TOKEN_WINDOW_SECONDS) < limit

    @classmethod
    async def record_model_tokens(cls, model_id: str, tokens: int) -> None:
        if tokens > 0:
            await RedisLimitBackend.record_event(f"model:{model_id}:tokens", cls.TOKEN_WINDOW_SECONDS, tokens)
