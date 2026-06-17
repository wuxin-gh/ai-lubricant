"""MiMoCode Free 模型提供商"""
import os
import time
import json
import base64
import hashlib
import platform
from typing import AsyncGenerator

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider, make_insecure_connector
from rd import JdbcClient


class MimoCodeFreeProvider(BaseProvider):
    """MiMoCode Free 渠道

    对接 https://api.xiaomimimo.com/api/free-ai/...
    使用设备指纹 bootstrap 获取 JWT，JWT 写入 Redis 并设置 TTL = exp - now。
    """

    PROVIDER_NAME = "mimocode-free"
    BASE_URL = "https://api.xiaomimimo.com"
    DEFAULT_SYSTEM_PROMPT = (
        "You are MiMoCode, an interactive CLI tool that helps users with software engineering tasks."
    )
    SUPPORTED_MODELS = ["mimo-auto"]
    auto_update_models = False

    def __init__(self, username: str, password: str, proxy: str = None, device_id: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.device_id = device_id

    def _generate_fingerprint(self) -> str:
        if self.device_id:
            return self.device_id
        username = os.getenv("USERNAME", self.username or "unknown")
        fingerprint_input = (
            f"{platform.node()}|{platform.system()}|{platform.machine()}|unknown|{username}"
        )
        return hashlib.sha256(fingerprint_input.encode()).hexdigest()

    async def init_auth(self, is_check: bool = False) -> bool:
        return False

    async def check_auth(self) -> bool:
        return False

    async def fetch_upstream_model_list(self) -> list[dict]:
        return []

    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> AsyncGenerator[dict, None]:
        raise NotImplementedError

    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        raise NotImplementedError
