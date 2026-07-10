"""Unified limit manager used by account routing and provider quotas."""

from __future__ import annotations

import time
import uuid

from .backend import RedisLimitBackend
from .rules import LimitDecision, LimitLease, LimitSubject


class LimitManager:
    """Central runtime limit checks.

    This class intentionally accepts existing AccountClient objects so it can
    consolidate limits without forcing provider implementations to change.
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
    ) -> LimitDecision:
        now = now or time.time()
        provider = account_client.provider

        if account_client.disabled:
            return LimitDecision(False, account_client.disable_reason or "account disabled")
        # 渠道禁用兜底：候选收集后状态可能变化，正式发送 reserve 阶段再确认一次渠道 enabled。
        channel = getattr(account_client, "channel", None)
        if channel is not None and not getattr(channel, "enabled", True):
            return LimitDecision(False, "channel disabled")
        if not provider.is_init():
            return LimitDecision(False, "provider not initialized")
        if now < account_client._cooldown_until:
            return LimitDecision(False, "account cooling down", int(account_client._cooldown_until - now))
        if model_id:
            model_cooldown = await RedisLimitBackend.get_account_model_cooldown_info(
                getattr(provider, "PROVIDER_NAME", ""),
                getattr(provider, "username", ""),
                model_id,
            )
            if model_cooldown:
                return LimitDecision(False, "account model cooling down", int(model_cooldown.get("remaining") or 0))

        if hasattr(account_client, "sync_provider_quota"):
            account_client.sync_provider_quota()
        if getattr(account_client, "_provider_quota_disabled_until", 0) > now:
            return LimitDecision(False, "provider quota cooling down")
        daily_remaining = getattr(account_client, "_provider_daily_remaining", None)
        if daily_remaining is not None and daily_remaining <= 0:
            return LimitDecision(False, "provider daily quota exhausted")

        account_client._requests = [t for t in account_client._requests if now - t < cls.REQUEST_WINDOW_SECONDS]
        account_client._token_usages = [
            (t, n) for t, n in account_client._token_usages if now - t < cls.TOKEN_WINDOW_SECONDS
        ]

        subject = cls.account_subject(account_client, model_id or "")
        if account_client.rpm_limit > 0:
            redis_used = await RedisLimitBackend.count_events(
                f"{subject.account_key}:requests", cls.REQUEST_WINDOW_SECONDS
            )
            if redis_used is not None:
                if redis_used >= account_client.rpm_limit:
                    return LimitDecision(False, "account rpm exceeded")
            elif len(account_client._requests) >= account_client.rpm_limit:
                return LimitDecision(False, "account rpm exceeded")

        if account_client.tpm_limit > 0:
            redis_used = await RedisLimitBackend.sum_events(
                f"{subject.account_key}:tokens", cls.TOKEN_WINDOW_SECONDS
            )
            local_used = sum(n for _, n in account_client._token_usages)
            used = redis_used if redis_used is not None else local_used
            if used >= account_client.tpm_limit:
                return LimitDecision(False, "account tpm exceeded")

        if account_client.concurrent_limit > 0:
            redis_used = await RedisLimitBackend.concurrency_used(subject.account_key)
            used = redis_used if redis_used is not None else account_client._in_flight
            if used >= account_client.concurrent_limit:
                return LimitDecision(False, "account concurrency exceeded")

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
    ) -> LimitLease | None:
        now = now or time.time()
        decision = await cls.account_available_locked(account_client, model_id, messages, now)
        if not decision.allowed:
            return None

        subject = cls.account_subject(account_client, model_id)
        lease = LimitLease(subject=subject, lease_id=f"lease:{uuid.uuid4().hex}")

        if account_client.concurrent_limit > 0:
            redis_acquired = await RedisLimitBackend.acquire_concurrency(
                subject.account_key, account_client.concurrent_limit, lease.lease_id
            )
            if redis_acquired is False:
                return None
            lease.concurrency_acquired = redis_acquired is True

        request_recorded = False
        if account_client.rpm_limit > 0:
            redis_recorded = await RedisLimitBackend.try_record_event(
                f"{subject.account_key}:requests",
                cls.REQUEST_WINDOW_SECONDS,
                account_client.rpm_limit,
            )
            if redis_recorded is False:
                if lease.concurrency_acquired:
                    await RedisLimitBackend.release_concurrency(subject.account_key, lease.lease_id)
                return None
            request_recorded = redis_recorded is True

        await account_client.provider.record_message(model_id, messages)
        if not request_recorded:
            await RedisLimitBackend.record_event(f"{subject.account_key}:requests", cls.REQUEST_WINDOW_SECONDS)
        account_client._requests.append(now)
        account_client._in_flight += 1
        account_client._limit_leases.append(lease)
        return lease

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
        await RedisLimitBackend.record_event(f"{subject.account_key}:tokens", cls.TOKEN_WINDOW_SECONDS, tokens)
        now = time.time()
        account_client._token_usages = [
            (t, n) for t, n in account_client._token_usages if now - t < cls.TOKEN_WINDOW_SECONDS
        ]
        account_client._token_usages.append((now, tokens))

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
