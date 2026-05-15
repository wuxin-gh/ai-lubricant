"""ModelScope 模型提供商"""
import json

from providers.custom import CustomProvider
from loguru import logger


class ModelScopeProvider(CustomProvider):
    """魔搭社区 ModelScope 模型提供商"""

    PROVIDER_NAME = "modelscope"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "modelscope"
