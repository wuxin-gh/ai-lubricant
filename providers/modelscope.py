"""ModelScope 模型提供商"""

from providers.custom import CustomProvider
from providers.quota import CountQuota


class ModelScopeProvider(CustomProvider):
    """魔搭社区 ModelScope 模型提供商"""

    PROVIDER_NAME = "modelscope"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "modelscope"
        self.quotas = CountQuota(
            provider_name=self.PROVIDER_NAME,
            username=username,
            daily_limit=int(kwargs.get("tpm_limit", 2000)),
            per_model_limit=500,
            redis_getter=self._redis,
        )
        self.count_quota = self.quotas

    @staticmethod
    def _redis():
        from rd import JdbcClient
        return JdbcClient.redis

    async def check_message(self, model_id: str, messages: list[dict] | None = None) -> bool:
        return await self.quotas.check(model_id=model_id)

    async def record_message(self, model_id: str, messages: list[dict] | None = None) -> None:
        await self.quotas.record(model_id=model_id)

    async def update_quota_from_headers(self, headers: dict, model_id: str | None = None) -> None:
        await self.quotas.update_from_headers(headers, model_id)

    async def get_quota_snapshot(self) -> dict:
        return await self.quotas.snapshot()
