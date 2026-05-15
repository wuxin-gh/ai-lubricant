"""ModelScope 模型提供商"""
from providers.custom import CustomProvider
from providers.quota import CompositeQuota, CountQuota, TPMRPMQuota
from loguru import logger


class ModelScopeProvider(CustomProvider):
    """魔搭社区 ModelScope 模型提供商 — 自带每日额度追踪"""

    PROVIDER_NAME = "modelscope"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "modelscope"

        # ModelScope 专属限额：每日总次数 + 每模型子限制
        daily_limit = int(kwargs.get("tpm_limit", 2000))
        per_model_limit = int(kwargs.get("tpm_per_model", 500))

        rpm = int(kwargs.get("rpm_per_account", 120))

        self.quotas = CompositeQuota([
            CountQuota(daily_limit=daily_limit, per_model_limit=per_model_limit),
            TPMRPMQuota(rpm=rpm),
        ])
