"""限额追踪抽象层"""
import time, json
from abc import ABC, abstractmethod
from loguru import logger

class QuotaTracker(ABC):
    async def check(self, model_id=None, tokens=0) -> bool: ...
    async def record(self, model_id=None, tokens=0) -> None: ...
    def remaining(self, model_id=None) -> int: ...
    def total(self, model_id=None) -> int: ...
    def update_from_headers(self, headers: dict) -> None: pass
    async def update_from_api(self) -> None: pass

class CompositeQuota(QuotaTracker):
    def __init__(self, trackers=None):
        self.trackers = trackers or []
    async def check(self, model_id=None, tokens=0) -> bool:
        for t in self.trackers:
            if not await t.check(model_id, tokens): return False
        return True
    async def record(self, model_id=None, tokens=0) -> None:
        for t in self.trackers: await t.record(model_id, tokens)
    def remaining(self, model_id=None) -> int:
        return min((t.remaining(model_id) for t in self.trackers), default=999999)
    def total(self, model_id=None) -> int:
        return max((t.total(model_id) for t in self.trackers), default=0)
    def update_from_headers(self, headers):
        for t in self.trackers: t.update_from_headers(headers)
    async def update_from_api(self):
        for t in self.trackers: await t.update_from_api()

class CountQuota(QuotaTracker):
    def __init__(self, daily_limit=2000, per_model_limit=500):
        self.daily_limit = daily_limit
        self.daily_remaining = daily_limit
        self.per_model_limit = per_model_limit
        self.model_remaining = {}
    async def check(self, model_id=None, tokens=0) -> bool:
        if self.daily_remaining <= 0: return False
        if model_id and self.model_remaining.get(model_id, self.per_model_limit) <= 0: return False
        return True
    async def record(self, model_id=None, tokens=0) -> None:
        self.daily_remaining -= 1
        if model_id:
            if model_id not in self.model_remaining: self.model_remaining[model_id] = self.per_model_limit
            self.model_remaining[model_id] -= 1
    def remaining(self, model_id=None) -> int:
        return self.model_remaining.get(model_id, self.per_model_limit) if model_id else self.daily_remaining
    def total(self, model_id=None) -> int:
        return self.per_model_limit if model_id else self.daily_limit
    def update_from_headers(self, headers):
        remaining = headers.get("x-ratelimit-remaining") or headers.get("X-RateLimit-Remaining")
        limit = headers.get("x-ratelimit-limit") or headers.get("X-RateLimit-Limit")
        if remaining is not None:
            try: self.daily_remaining = int(remaining)
            except: pass
        if limit is not None:
            try: self.daily_limit = int(limit)
            except: pass

class BalanceQuota(QuotaTracker):
    def __init__(self, balance_config=None):
        self.config = balance_config or {}
        self._last_balance = None
    @property
    def enabled(self):
        return bool(self.config.get("enabled"))
    async def check(self, model_id=None, tokens=0) -> bool:
        if not self.enabled: return True
        if self._last_balance is None: return True
        return self._last_balance >= float(self.config.get("min_balance", 0))
    async def record(self, model_id=None, tokens=0) -> None: pass
    def remaining(self, model_id=None) -> int: return int(self._last_balance or 0)
    def total(self, model_id=None) -> int: return int(self._last_balance or 0)

class TPMRPMQuota(QuotaTracker):
    def __init__(self, rpm=0, tpm=0):
        self.rpm_limit = rpm; self.tpm_limit = tpm
        self._requests = []; self._tokens = []
    def configure(self, rpm=0, tpm=0):
        self.rpm_limit = rpm or self.rpm_limit
        self.tpm_limit = tpm or self.tpm_limit
    async def check(self, model_id=None, tokens=0) -> bool:
        now = time.time()
        self._requests = [t for t in self._requests if now-t < 60]
        self._tokens = [(t,n) for t,n in self._tokens if now-t < 60]
        if self.rpm_limit > 0 and len(self._requests) >= self.rpm_limit: return False
        if self.tpm_limit > 0 and tokens > 0 and sum(n for _,n in self._tokens)+tokens > self.tpm_limit: return False
        return True
    async def record(self, model_id=None, tokens=0) -> None:
        now = time.time()
        self._requests.append(now)
        if tokens > 0: self._tokens.append((now, tokens))
    def remaining(self, model_id=None) -> int:
        return max(0, self.rpm_limit - len(self._requests)) if self.rpm_limit > 0 else 999999
    def total(self, model_id=None) -> int: return self.rpm_limit
