"""Provider-owned limit lifecycle wrapper."""

from __future__ import annotations

import inspect

from .manager import LimitManager
from .backend import RedisLimitBackend
from .rules import LimitDecision, UpstreamQuotaSnapshot


class ProviderLimitState:
    """Limit facade attached to each BaseProvider instance.

    The provider owns this object, while the low-level storage and counters stay
    in the shared limit layer. AccountClient passes itself through context so
    legacy runtime fields remain compatible during the migration.
    """

    def __init__(self, provider, config: dict | None = None, account_config: dict | None = None):
        self.provider = provider
        self.config = config or {}
        self.account_config = account_config or {}

    def _account_client(self, context: dict | None):
        return (context or {}).get("account_client")

    async def check(self, model_id: str | None = None, messages: list[dict] | None = None, context: dict | None = None):
        account_client = self._account_client(context)
        if account_client is None:
            if not model_id:
                return LimitDecision(True)
            return LimitDecision(await self.provider.check_message(model_id, messages))
        return await LimitManager.account_available_locked(account_client, model_id, messages)

    async def reserve(self, model_id: str | None = None, messages: list[dict] | None = None, context: dict | None = None):
        if not model_id:
            return None
        account_client = self._account_client(context)
        if account_client is None:
            if not await self.provider.check_message(model_id, messages):
                return None
            await self.provider.record_message(model_id, messages)
            return None
        return await LimitManager.acquire_account_locked(account_client, model_id, messages)

    async def release(self, lease=None, context: dict | None = None) -> None:
        account_client = self._account_client(context)
        if account_client is not None:
            await LimitManager.release_account_locked(account_client)

    async def record_usage(self, model_id: str, usage: dict | None = None, context: dict | None = None) -> None:
        account_client = self._account_client(context)
        if account_client is None:
            return
        usage = usage or {}
        tokens = int(usage.get("total_tokens") or usage.get("tokens") or 0)
        await LimitManager.record_account_tokens(account_client, tokens)

    async def update_from_headers(self, headers: dict, model_id: str | None = None, context: dict | None = None) -> None:
        await self.provider.update_quota_from_headers(headers, model_id)

    async def update_snapshot(self, snapshot: UpstreamQuotaSnapshot, ttl_seconds: int = 86400) -> None:
        payload = {
            "rule": snapshot.rule,
            "provider": snapshot.provider,
            "metric": snapshot.metric,
            "scope": snapshot.scope,
            "subject": snapshot.subject,
            "limit": snapshot.limit,
            "remaining": snapshot.remaining,
            "used": snapshot.used,
            "reset_at": snapshot.reset_at,
            "source": snapshot.source,
            "updated_at": snapshot.updated_at,
        }
        key = f"{snapshot.metric}:{snapshot.scope}:{snapshot.subject}"
        await RedisLimitBackend.set_snapshot(key, payload, ttl_seconds)

    async def snapshot(self) -> dict:
        get_quota_snapshot = getattr(self.provider, "get_quota_snapshot", None)
        if not get_quota_snapshot:
            return {}
        result = get_quota_snapshot()
        return await result if inspect.isawaitable(result) else result
