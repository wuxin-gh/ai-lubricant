"""ModelScope 模型提供商"""
import json

from providers.custom import CustomProvider
from providers.quota import CountQuota
from loguru import logger


class ModelScopeProvider(CustomProvider):
    """魔搭社区 ModelScope 模型提供商"""

    PROVIDER_NAME = "modelscope"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "modelscope"
        # ModelScope 专属：每日额度追踪（通过上游 X-RateLimit-* header 更新）
        self.count_quota = CountQuota(
            daily_limit=int(kwargs.get("tpm_limit", 2000)),
            per_model_limit=500,
        )
