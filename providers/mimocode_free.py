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

    def _parse_jwt_exp(self, jwt: str) -> int:
        """解析 JWT payload 中的 exp 字段。"""
        try:
            parts = jwt.split(".")
            if len(parts) < 2:
                raise ValueError("JWT 格式错误")
            payload_b64 = parts[1]
            padding = 4 - len(payload_b64) % 4
            if padding != 4:
                payload_b64 += "=" * padding
            payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
            exp = payload.get("exp")
            if exp is None:
                raise ValueError("JWT 无 exp 字段")
            return int(exp)
        except Exception as e:
            logger.error(f"[MimoCodeFree] 解析 JWT exp 失败: {e}")
            raise HTTPException(status_code=502, detail=f"JWT 解析失败: {e}")

    def _jwt_redis_key(self) -> str:
        return f"mimocode-free:jwt:{self._generate_fingerprint()}"

    async def _get_jwt(self) -> str:
        """从 Redis 获取 JWT，没有则 bootstrap 并写入 Redis。"""
        redis = getattr(JdbcClient, "redis", None)
        if redis is not None:
            try:
                cached = await redis.get(self._jwt_redis_key())
                if cached:
                    jwt = cached.decode("utf-8") if isinstance(cached, bytes) else cached
                    logger.debug(f"[MimoCodeFree] 命中 Redis JWT: {self._jwt_redis_key()}")
                    return jwt
            except Exception as e:
                logger.warning(f"[MimoCodeFree] 读取 Redis JWT 失败: {e}")

        jwt = await self._bootstrap_jwt()
        ttl = max(self._parse_jwt_exp(jwt) - int(time.time()), 1)
        if redis is not None:
            try:
                await redis.set(self._jwt_redis_key(), jwt, ex=ttl)
                logger.debug(f"[MimoCodeFree] JWT 写入 Redis TTL={ttl}: {self._jwt_redis_key()}")
            except Exception as e:
                logger.warning(f"[MimoCodeFree] 写入 Redis JWT 失败: {e}")
        return jwt

    async def _bootstrap_jwt(self) -> str:
        """通过设备指纹 bootstrap 获取 JWT。"""
        url = f"{self.BASE_URL}/api/free-ai/bootstrap"
        fingerprint = self._generate_fingerprint()
        headers = {"Content-Type": "application/json"}
        data = {"client": fingerprint}

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.post(url, json=data, headers=headers, proxy=self.proxy) as response:
                body = await response.text()
                if response.status >= 400:
                    logger.warning(f"[MimoCodeFree] bootstrap 失败 status={response.status}: {body[:500]}")
                    raise HTTPException(status_code=response.status, detail=body[:1000])
                try:
                    resp_json = json.loads(body)
                except json.JSONDecodeError as e:
                    raise HTTPException(status_code=502, detail=f"bootstrap 返回非 JSON: {body[:500]}") from e

                jwt = resp_json.get("jwt")
                if not jwt:
                    raise HTTPException(status_code=502, detail="bootstrap 未返回 jwt")
                return jwt

    def is_init(self) -> bool:
        return True

    async def init_auth(self, is_check: bool = False) -> bool:
        try:
            await self._get_jwt()
            return True
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[MimoCodeFree] init_auth 失败: {e}")
            raise HTTPException(status_code=502, detail=f"init_auth 失败: {e}")

    async def check_auth(self) -> bool:
        return True

    async def fetch_upstream_model_list(self) -> list[dict]:
        now = int(time.time())
        return [
            {
                "id": "mimo-auto",
                "name": "mimo-auto",
                "owned_by": "mimocode-free",
                "object": "model",
                "created": now,
            }
        ]

    def _ensure_system_message(self, messages: list[dict]) -> list[dict]:
        if messages and messages[0].get("role") == "system":
            return messages
        return [{"role": "system", "content": self.DEFAULT_SYSTEM_PROMPT}, *messages]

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
