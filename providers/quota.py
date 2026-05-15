"""限额追踪抽象层"""
from abc import ABC, abstractmethod

class QuotaTracker(ABC):
    @abstractmethod
    async def check(self, model_id: str = None, tokens: int = 0) -> bool: ...
    @abstractmethod
    async def record(self, model_id: str = None, tokens: int = 0) -> None: ...

class CountQuota(QuotaTracker):
    """ModelScope 每日次数 + 每模型子限制。通过上游 X-RateLimit-* header 更新"""
    def __init__(self, daily_limit=2000, per_model_limit=500):
        self.daily_limit = daily_limit; self.daily_remaining = daily_limit
        self.per_model_limit = per_model_limit; self.model_remaining = {}
    async def check(self, model_id=None, tokens=0) -> bool:
        if self.daily_remaining <= 0: return False
        if model_id and self.model_remaining.get(model_id, self.per_model_limit) <= 0: return False
        return True
    async def record(self, model_id=None, tokens=0) -> None:
        self.daily_remaining = max(0, self.daily_remaining - 1)
        if model_id:
            if model_id not in self.model_remaining: self.model_remaining[model_id] = self.per_model_limit
            self.model_remaining[model_id] = max(0, self.model_remaining[model_id] - 1)
    def update_from_headers(self, headers: dict) -> None:
        r = headers.get("x-ratelimit-remaining") or headers.get("X-RateLimit-Remaining")
        l = headers.get("x-ratelimit-limit") or headers.get("X-RateLimit-Limit")
        if r is not None:
            try: self.daily_remaining = int(r)
            except: pass
        if l is not None:
            try: self.daily_limit = int(l)
            except: pass
