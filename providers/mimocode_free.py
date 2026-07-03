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


def default_mimocode_free_config() -> dict:
    return {
        "enabled": True,
        "type": "builtin",
        "remark": "MiMoCode Free",
        "protocol": "openai",
        "base_url": "https://api.xiaomimimo.com",
        "chat_path": "/api/free-ai/openai/chat",
        "models_path": "",
        "supports_stream": True,
        "auto_update_models": False,
        "timeout": 600,
        "client_preset": "none",
        "rate_limit": {
            "rpm_per_account": 0,
            "tpm_per_account": 0,
            "tpm_per_model": 0,
            "concurrent_per_account": 0,
        },
        "accounts": [],
    }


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

    @classmethod
    def account_schema(cls) -> dict:
        return {
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "MiMoCode Free",
            "add_methods": ["manual_form"],
            "fields": [
                {
                    "key": "device_id",
                    "label": "设备 ID（可选）",
                    "type": "text",
                    "required": False,
                    "placeholder": "留空则按用户名 + 机器特征自动生成指纹",
                    "help_text": "覆盖自动生成的设备指纹，便于固定设备身份。",
                    "section": "渠道字段",
                },
                {
                    "key": "password",
                    "label": "密码 / API Key（可空）",
                    "type": "password",
                    "secret": True,
                    "required": False,
                    "section": "基础信息",
                },
            ],
            "auth_start": {"enabled": False},
            "add_guidance": "该渠道通过设备指纹自动 bootstrap 获取 JWT，无需任何凭据。填写用户名标识（及可选设备 ID）保存即可，系统会在首次请求时自动完成认证。",
            "metadata_badges": ["device_id"],
        }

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

    def _build_chat_headers(self, jwt: str) -> dict:
        return {
            "Authorization": f"Bearer {jwt}",
            "X-Mimo-Source": "mimocode-cli-free",
            "x-session-affinity": f"ses_{os.urandom(12).hex()}",
            "Content-Type": "application/json",
        }

    def _build_chat_payload(self, messages: list[dict], **kwargs) -> dict:
        payload = {
            "model": "mimo-auto",
            "stream": True,
            "messages": self._ensure_system_message(messages),
        }
        if kwargs.get("temperature") is not None:
            payload["temperature"] = kwargs["temperature"]
        if kwargs.get("top_p") is not None:
            payload["top_p"] = kwargs["top_p"]
        if kwargs.get("max_tokens") is not None:
            payload["max_tokens"] = kwargs["max_tokens"]
        return payload

    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> AsyncGenerator[dict, None]:
        jwt = await self._get_jwt()
        url = f"{self.BASE_URL}/api/free-ai/openai/chat"
        headers = self._build_chat_headers(jwt)
        payload = self._build_chat_payload(messages, **kwargs)

        first = True
        async for event in self.send_sse_request(
            "POST",
            url,
            headers,
            json=payload,
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_request_headers_callback=kwargs.get("router_request_headers_callback"),
            router_request_body_callback=kwargs.get("router_request_body_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback"),
        ):
            if first:
                yield {}
                first = False
            for line in event.splitlines():
                line = line.strip()
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue

                if not isinstance(chunk, dict):
                    continue

                # 处理空 choices + usage 的结束块
                usage = chunk.get("usage")
                choices = chunk.get("choices") or []
                if not choices and isinstance(usage, dict):
                    yield {"content": "", "thinking": "", "tool_calls": [], "usage": usage}
                    continue

                for choice in choices:
                    delta = choice.get("delta") or {}
                    finish_reason = choice.get("finish_reason")
                    reasoning = delta.get("reasoning_content")
                    content = delta.get("content")

                    if reasoning:
                        yield {"content": "", "thinking": reasoning, "tool_calls": []}
                    if content:
                        yield {"content": content, "thinking": "", "tool_calls": []}
                    if finish_reason:
                        yield {"content": "", "thinking": "", "tool_calls": [], "finish_reason": finish_reason}

    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        full_content = ""
        full_thinking = ""
        full_usage = None

        async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
            if isinstance(chunk, dict):
                content = chunk.get("content") or ""
                thinking = chunk.get("thinking") or ""
                usage = chunk.get("usage")
                if content:
                    full_content += content
                if thinking:
                    full_thinking += thinking
                if usage:
                    full_usage = usage

        from message_utils import generate_completion_id
        completion_id = generate_completion_id()
        result = self.build_openai_response(
            completion_id,
            model_id,
            full_content,
            thinking=full_thinking,
        )
        if full_usage:
            result["usage"] = full_usage
        return result
