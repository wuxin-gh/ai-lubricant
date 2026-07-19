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


MIMO_SYSTEM_MARKER = (
    "You are MiMoCode, an interactive CLI tool that helps users with software engineering tasks."
)
MIMO_BOOTSTRAP_URL = "https://api.xiaomimimo.com/api/free-ai/bootstrap"
MIMO_CHAT_URL = "https://api.xiaomimimo.com/api/free-ai/openai/chat"
MIMO_SOURCE = "mimocode-cli-free"
MIMO_SESSION_PREFIX = "ses_"
MIMO_SESSION_ID_LENGTH = 24
MIMO_JWT_EXPIRY_BUFFER = 300
MIMO_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]


# module-level cache keeps one JWT per process and allows a single retry on 401/403
_CACHED_JWT: str | None = None
_CACHED_JWT_EXPIRES_AT: int = 0


def default_mimocode_free_config() -> dict:
    return {
        # 上游 /api/free-ai/bootstrap 当前对本机返回 403 illegal_access（应用层风控），
        # 9router 参考实现同样已失效。先默认禁用，避免反复 403 让出口 IP 被风控加重。
        # 拿到可用的 bootstrap 请求样本后再恢复为 True。
        "enabled": False,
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
    使用设备指纹 bootstrap 获取 JWT，并在 chat 请求前注入 MiMoCode system marker。
    """

    PROVIDER_NAME = "mimocode-free"
    BASE_URL = "https://api.xiaomimimo.com"
    DEFAULT_SYSTEM_PROMPT = MIMO_SYSTEM_MARKER
    SUPPORTED_MODELS = ["mimo-auto"]
    # 默认不拉取上游模型列表；仍尊重渠道配置的显式 auto_update_models。
    _default_auto_update_models = False
    # 无需凭据：设备指纹自动 bootstrap JWT，过期自动重取。
    SUPPORTS_TOKEN_AUTO_REFRESH = True

    def __init__(self, username: str, password: str, proxy: str = None, device_id: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.device_id = device_id
        self._session_affinity = f"{MIMO_SESSION_PREFIX}{os.urandom(12).hex()}"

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
        fingerprint_input = f"{platform.node()}|{platform.system()}|{platform.machine()}|{platform.release()}|{username}"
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

    def _jwt_cache_valid(self) -> bool:
        return bool(_CACHED_JWT and int(time.time()) < (_CACHED_JWT_EXPIRES_AT - MIMO_JWT_EXPIRY_BUFFER))

    def _cache_jwt(self, jwt: str) -> None:
        global _CACHED_JWT, _CACHED_JWT_EXPIRES_AT
        _CACHED_JWT = jwt
        _CACHED_JWT_EXPIRES_AT = self._parse_jwt_exp(jwt)

    def _clear_jwt_cache(self) -> None:
        global _CACHED_JWT, _CACHED_JWT_EXPIRES_AT
        _CACHED_JWT = None
        _CACHED_JWT_EXPIRES_AT = 0

    async def _get_jwt(self, force_refresh: bool = False) -> str:
        """从内存/Redis 获取 JWT，没有则 bootstrap 并写入缓存。"""
        redis = getattr(JdbcClient, "redis", None)
        if not force_refresh and self._jwt_cache_valid():
            return _CACHED_JWT  # type: ignore[return-value]

        if not force_refresh and redis is not None:
            try:
                cached = await redis.get(self._jwt_redis_key())
                if cached:
                    jwt = cached.decode("utf-8") if isinstance(cached, bytes) else cached
                    if jwt:
                        self._cache_jwt(jwt)
                        logger.debug(f"[MimoCodeFree] 命中 Redis JWT: {self._jwt_redis_key()}")
                        return jwt
            except Exception as e:
                logger.warning(f"[MimoCodeFree] 读取 Redis JWT 失败: {e}")

        jwt = await self._bootstrap_jwt()
        self._cache_jwt(jwt)
        ttl = max(_CACHED_JWT_EXPIRES_AT - int(time.time()), 1)
        if redis is not None:
            try:
                await redis.set(self._jwt_redis_key(), jwt, ex=ttl)
                logger.debug(f"[MimoCodeFree] JWT 写入 Redis TTL={ttl}: {self._jwt_redis_key()}")
            except Exception as e:
                logger.warning(f"[MimoCodeFree] 写入 Redis JWT 失败: {e}")
        return jwt

    async def _bootstrap_jwt(self) -> str:
        """通过设备指纹 bootstrap 获取 JWT。"""
        headers = {"Content-Type": "application/json", "User-Agent": self._pick_user_agent()}
        data = {"client": self._generate_fingerprint()}

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.post(MIMO_BOOTSTRAP_URL, json=data, headers=headers, proxy=self.proxy) as response:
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
        if not messages:
            return [{"role": "system", "content": self.DEFAULT_SYSTEM_PROMPT}]

        has_marker = any(
            msg.get("role") == "system" and isinstance(msg.get("content"), str) and MIMO_SYSTEM_MARKER in msg.get("content", "")
            for msg in messages
        )
        if has_marker:
            return messages
        return [{"role": "system", "content": self.DEFAULT_SYSTEM_PROMPT}, *messages]

    def _pick_user_agent(self) -> str:
        return MIMO_USER_AGENTS[int.from_bytes(os.urandom(2), "big") % len(MIMO_USER_AGENTS)]

    def _build_chat_headers(self, jwt: str) -> dict:
        return {
            "Authorization": f"Bearer {jwt}",
            "X-Mimo-Source": MIMO_SOURCE,
            "x-session-affinity": self._session_affinity,
            "User-Agent": self._pick_user_agent(),
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
        }

    def _build_chat_payload(self, messages: list[dict], **kwargs) -> dict:
        payload = {
            "model": "mimo-auto",
            "stream": kwargs.get("stream", True),
            "messages": self._ensure_system_message(messages),
        }
        if kwargs.get("temperature") is not None:
            payload["temperature"] = kwargs["temperature"]
        if kwargs.get("top_p") is not None:
            payload["top_p"] = kwargs["top_p"]
        if kwargs.get("max_tokens") is not None:
            payload["max_tokens"] = kwargs["max_tokens"]
        return payload

    async def _post_chat(self, payload: dict, headers: dict) -> aiohttp.ClientResponse:
        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            return await session.post(MIMO_CHAT_URL, json=payload, headers=headers, proxy=self.proxy)

    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> AsyncGenerator[dict, None]:
        url = MIMO_CHAT_URL
        payload = self._build_chat_payload(messages, **kwargs)
        jwt = await self._get_jwt()
        headers = self._build_chat_headers(jwt)

        async def _send(headers_to_use: dict):
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                return await session.post(url, json=payload, headers=headers_to_use, proxy=self.proxy).__aenter__()

        response = await _send(headers)
        if response.status in (401, 403):
            logger.debug(f"[MimoCodeFree] chat auth failed ({response.status}), refreshing JWT")
            self._clear_jwt_cache()
            jwt = await self._get_jwt(force_refresh=True)
            headers = self._build_chat_headers(jwt)
            response = await _send(headers)

        if response.status >= 400:
            body = await response.text()
            raise HTTPException(status_code=response.status, detail=body[:1000] or f"HTTP {response.status}")

        first = True
        async for event in response.content:
            text = event.decode("utf-8", errors="ignore")
            if first:
                yield {}
                first = False
            for line in text.splitlines():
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

                usage = chunk.get("usage")
                choices = chunk.get("choices") or []
                if not choices and isinstance(usage, dict):
                    yield {"content": "", "thinking": "", "tool_calls": [], "usage": usage}
                    continue

                for choice in choices:
                    delta = choice.get("delta") or choice.get("message") or {}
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
