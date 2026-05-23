"""ModelScope 模型提供商"""

from providers.custom import CustomProvider
from providers.quota import WindowQuota, CountQuota
from limits import UpstreamQuotaSnapshot
from loguru import logger


class ModelScopeProvider(CustomProvider):
    """魔搭社区 ModelScope 模型提供商"""

    PROVIDER_NAME = "modelscope"
    SUPPORTS_MULTI_MESSAGES = True
    USES_ACCOUNT_RPM = False

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "modelscope"

        # 解析统一配额配置（兼容旧 tpm_limit 命名）
        daily_limit = int(kwargs.get("daily_request_limit") or kwargs.get("tpm_limit") or 2000)
        per_model_limit = int(kwargs.get("per_model_limit") or 500)
        tpm_limit = int(kwargs.get("tpm_per_account") or 0)
        # 支持任意时间窗口额度，如 5小时=18000秒
        # kwargs 中形如 requests_18000_limit / requests_18000_remaining 自动注册

        # 使用 WindowQuota 注册多维度
        self.quotas = WindowQuota(
            provider_name=self.PROVIDER_NAME,
            username=username,
            redis_getter=self._redis,
        )
        if daily_limit > 0:
            self.quotas.register_dimension("requests_daily", window_seconds=0, limit=daily_limit)
        if per_model_limit > 0:
            # 模型维度在响应头更新时动态注册
            pass
        if tpm_limit > 0:
            self.quotas.register_dimension("tpm", window_seconds=60, limit=tpm_limit)

        # 自动扫描任意 requests_<window>_limit 配置
        for k, v in kwargs.items():
            if k.startswith("requests_") and k.endswith("_limit"):
                try:
                    window = int(k.split("_")[1])
                    if window > 0:
                        self.quotas.register_dimension(f"requests_{window}s", window_seconds=window, limit=int(v))
                except (ValueError, IndexError):
                    pass

        # 兼容旧 CountQuota 接口（供旧代码读取）
        self.count_quota = CountQuota(
            daily_limit=daily_limit,
            per_model_limit=per_model_limit,
            provider_name=self.PROVIDER_NAME,
            username=username,
            redis_getter=self._redis,
        )

    async def fetch_upstream_model_list(self) -> list[dict]:
        """Fetch upstream data for admin inspection without changing public model scope."""
        models = await self._fetch_models_from_api()
        if models:
            return models
        if self.custom_models:
            return self._normalize_models(self.custom_models)
        return []

    def _build_openai_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        payload = super()._build_openai_payload(model_id, messages, stream, **kwargs)
        if stream:
            existing = payload.get("stream_options") or {}
            if "include_usage" not in existing:
                existing["include_usage"] = True
            payload["stream_options"] = existing
        return payload

    async def fetch_model_list(self) -> list[dict]:
        configured = self._normalize_models(self.custom_models)
        configured = self.apply_model_whitelist(configured)
        return [self._apply_metadata_without_default_warning(m) for m in configured]

    def _apply_metadata_without_default_warning(self, model: dict) -> dict:
        from model_metadata import get_model_metadata

        metadata, _ = get_model_metadata(model["id"])
        for key, value in metadata.items():
            if model.get(key) is None:
                model[key] = value
        if "multimodal" not in model and "input_modalities" in model:
            model["multimodal"] = model["input_modalities"]
        return model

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

    async def on_response_headers_failed(
        self,
        headers: dict,
        model_id: str | None = None,
        context: dict | None = None,
        error: Exception | None = None,
    ) -> None:
        self._decrement_quota_fallback(model_id)

    async def on_response_headers(self, headers: dict, model_id: str | None = None, context: dict | None = None) -> None:
        await self.update_quota_from_headers(headers, model_id)
        headers_lower = {str(k).lower(): v for k, v in (headers or {}).items()}
        account_limit = self._to_int(headers_lower.get("modelscope-ratelimit-requests-limit"))
        account_remaining = self._to_int(headers_lower.get("modelscope-ratelimit-requests-remaining"))
        if account_limit is not None or account_remaining is not None:
            used = max(0, account_limit - account_remaining) if account_limit is not None and account_remaining is not None else None
            await self.limits.update_snapshot(UpstreamQuotaSnapshot(
                rule="modelscope_account_daily_requests",
                provider=self.PROVIDER_NAME,
                metric="requests",
                scope="account",
                subject=f"{self.PROVIDER_NAME}:{self.username}",
                limit=account_limit,
                remaining=account_remaining,
                used=used,
                source="upstream_headers",
            ))
        model_remaining = headers_lower.get("modelscope-ratelimit-model-requests-remaining")
        model_limit = self._to_int(headers_lower.get("modelscope-ratelimit-model-requests-limit"))
        model_remaining_int = self._to_int(model_remaining)
        if model_id and (model_limit is not None or model_remaining_int is not None):
            used = max(0, model_limit - model_remaining_int) if model_limit is not None and model_remaining_int is not None else None
            await self.limits.update_snapshot(UpstreamQuotaSnapshot(
                rule="modelscope_account_model_daily_requests",
                provider=self.PROVIDER_NAME,
                metric="requests",
                scope="account_model",
                subject=f"{self.PROVIDER_NAME}:{self.username}:{model_id}",
                limit=model_limit,
                remaining=model_remaining_int,
                used=used,
                source="upstream_headers",
            ))
        if model_id and model_remaining is not None:
            try:
                from rate_limiter import ModelClientPool
                ModelClientPool.update_model_provider_quota(model_id, self.PROVIDER_NAME, int(model_remaining))
            except (TypeError, ValueError):
                pass
        logger.debug(
            f"[ModelScope] quota headers synced: "
            f"account_remaining={headers_lower.get('modelscope-ratelimit-requests-remaining')}, "
            f"model_remaining={model_remaining}"
        )

    def _decrement_quota_fallback(self, model_id: str | None = None) -> None:
        daily_dim = self.quotas.dimension("requests_daily")
        if daily_dim and daily_dim.remaining is not None:
            daily_dim.remaining = max(0, daily_dim.remaining - 1)
            daily_dim.used = daily_dim.limit - daily_dim.remaining if daily_dim.limit > 0 else daily_dim.used + 1
        if model_id:
            model_dim = self.quotas.dimension(f"requests_daily_model:{model_id}")
            if model_dim and model_dim.remaining is not None:
                model_dim.remaining = max(0, model_dim.remaining - 1)
                model_dim.used = model_dim.limit - model_dim.remaining if model_dim.limit > 0 else model_dim.used + 1
                try:
                    from rate_limiter import ModelClientPool
                    ModelClientPool.update_model_provider_quota(model_id, self.PROVIDER_NAME, model_dim.remaining)
                except (TypeError, ValueError):
                    pass

    async def get_quota_snapshot(self) -> dict:
        snapshot = self.quotas.snapshot()
        daily_dim = self.quotas.dimension("requests_daily")
        model_remaining = {}
        for dim in self.quotas.dimensions():
            if isinstance(dim.name, str) and dim.name.startswith("requests_daily_model:"):
                model_remaining[dim.name.split(":", 1)[1]] = dim.remaining or 0
        snapshot["daily_requests_limit"] = daily_dim.limit if daily_dim else None
        snapshot["daily_requests_remaining"] = daily_dim.remaining if daily_dim else None
        snapshot["model_daily_remaining"] = model_remaining
        return snapshot

    @staticmethod
    def _to_int(value, default: int | None = None) -> int | None:
        if value is None:
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
