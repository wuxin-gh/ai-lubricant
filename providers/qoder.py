"""Qoder AI provider — Gemini-compatible OpenAPI over PAT auth.

Qoder CLI (``@qodercn-ai/qoderclicn``) is a Gemini-CLI fork; its backend at
``https://openapi.qoder.sh`` (CN: ``https://openapi.qoder.com.cn``) speaks the
Gemini ``generateContent`` / ``streamGenerateContent`` protocol and authenticates
with a Personal Access Token via ``Authorization: Bearer <PAT>``.

This provider talks to that HTTP API directly with aiohttp — no Node CLI or SDK
dependency. Protocol conversion is shared via :mod:`providers.gemini_proto`.
"""
import json
import time

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider, make_insecure_connector, format_aiohttp_error
from providers.gemini_proto import (
    gemini_stream_url,
    gemini_nonstream_url,
    gemini_models_url,
    build_gemini_payload,
    parse_gemini_chunk,
    gemini_response_to_openai,
    normalize_gemini_models,
)
from message_utils import generate_completion_id


# Base hosts per environment. International (.sh) vs CN (.com.cn) variants.
QODER_BASE_URLS = {
    "production": {
        "intl": "https://openapi.qoder.sh",
        "cn": "https://openapi.qoder.com.cn",
    },
    "test": {
        "intl": "https://test-openapi.qoder.sh",
        "cn": "https://test-openapi.qoder.com.cn",
    },
    "daily": {
        "intl": "https://daily-openapi.qoder.sh",
        "cn": "https://daily-openapi.qoder.com.cn",
    },
}

DEFAULT_BASE_URL = QODER_BASE_URLS["production"]["intl"]
USER_AGENT = "qoder-cli/1.0.24 (external, cli)"


class QoderProvider(BaseProvider):
    """Qoder AI model provider (Gemini protocol + PAT auth)."""

    PROVIDER_NAME = "qoder"
    SUPPORTS_MULTI_MESSAGES = True

    @classmethod
    def account_schema(cls) -> dict:
        return {
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "Qoder AI",
            "add_methods": ["manual_form"],
            "fields": [
                {"key": "api_key", "label": "PAT / API Key", "type": "password", "secret": True, "required": True, "help_text": "Qoder Personal Access Token，会以 Bearer token 访问 OpenAPI。", "section": "Qoder AI"},
                {"key": "environment", "label": "环境", "type": "select", "section": "Qoder AI", "options": [{"label": "production", "value": "production"}, {"label": "test", "value": "test"}, {"label": "daily", "value": "daily"}]},
                {"key": "region", "label": "区域", "type": "select", "section": "Qoder AI", "options": [{"label": "intl", "value": "intl"}, {"label": "cn", "value": "cn"}]},
            ],
            "auth_start": {"enabled": False},
            "add_guidance": "在 Qoder 控制台创建 Personal Access Token 后填写到 PAT / API Key。默认使用 production / intl。",
            "metadata_badges": ["environment", "region"],
        }

    def __init__(
        self,
        username: str,
        password: str,
        proxy: str = None,
        api_key: str = None,
        base_url: str = None,
        environment: str = None,
        region: str = None,
        models_path: str = None,
        **kwargs,
    ):
        super().__init__(username, password, proxy, **kwargs)
        # PAT 令牌：优先 api_key，兼容 password/token 字段。
        self.api_key = api_key or password or kwargs.get("token")
        self.environment = (environment or "production").lower()
        self.region = (region or "intl").lower()
        self.base_url = (base_url or self._resolve_base_url()).rstrip("/")
        self.models_path = models_path or "/v1beta/models"

    def _resolve_base_url(self) -> str:
        env_map = QODER_BASE_URLS.get(self.environment)
        if not env_map:
            return DEFAULT_BASE_URL
        return env_map.get(self.region) or env_map.get("intl") or DEFAULT_BASE_URL

    def is_init(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    # ==================== 认证相关 ====================
    async def init_auth(self, is_check: bool = False) -> bool:
        if not self.api_key:
            return False
        if is_check:
            return await self.check_auth()
        return True

    async def check_auth(self) -> bool:
        if not self.api_key:
            return False
        try:
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.get(
                    gemini_models_url(self.base_url, self.models_path),
                    headers=self._headers(),
                    proxy=self.proxy,
                ) as response:
                    if response.status in (401, 403):
                        return False
                    return response.status < 500
        except Exception as e:
            logger.warning(f"[Qoder.check_auth] error: {format_aiohttp_error(e)}")
            return False

    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        return 0

    # ==================== 模型列表 ====================
    async def fetch_upstream_model_list(self) -> list[dict]:
        if not self.api_key:
            return []
        try:
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.get(
                    gemini_models_url(self.base_url, self.models_path),
                    headers=self._headers(),
                    proxy=self.proxy,
                ) as response:
                    text = await response.text()
                    if response.status != 200:
                        logger.warning(f"[Qoder.fetch_models] status={response.status}, body={text[:300]}")
                        return []
                    data = json.loads(text)
                    models = normalize_gemini_models(data, owner="qoder")
                    logger.info(f"[Qoder.fetch_models] got {len(models)} models: {[m['id'] for m in models]}")
                    return models
        except Exception as e:
            logger.error(f"[Qoder.fetch_models] error: {format_aiohttp_error(e)}")
            return []

    # ==================== 聊天接口 ====================
    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        if not self.api_key:
            raise HTTPException(status_code=401, detail="Qoder PAT (api_key) 未配置")

        prepared = self.prepare_provider_messages(messages, "")
        payload = build_gemini_payload(model_id, prepared, **kwargs)
        url = gemini_stream_url(self.base_url, model_id)
        headers = self._headers()

        await self.record_router_request_body(payload, kwargs)
        await self.record_router_request_path(url, kwargs)

        full_content = ""
        try:
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.post(url, headers=headers, json=payload, proxy=self.proxy) as response:
                    await self.record_response_headers(response.headers, kwargs)
                    if response.status != 200:
                        body = await response.text()
                        await self.record_router_response_body(body, kwargs)
                        logger.error(f"[Qoder.stream] status={response.status}, url={url}, body={body[:500]}")
                        raise HTTPException(status_code=response.status, detail=body[:500])

                    # 连接成功，发送空信号（TTFT）。
                    yield {}

                    buffer = b""
                    async for chunk in response.content.iter_any():
                        await self.record_router_response_body(chunk.decode("utf-8", errors="ignore"), kwargs)
                        buffer += chunk
                        while b"\n\n" in buffer:
                            idx = buffer.find(b"\n\n")
                            event = buffer[:idx + 2].decode("utf-8", errors="ignore")
                            buffer = buffer[idx + 2:]
                            async for piece in self._parse_sse_event(event, kwargs):
                                if piece.get("content"):
                                    full_content += piece["content"]
                                yield piece
                    if buffer:
                        async for piece in self._parse_sse_event(buffer.decode("utf-8", errors="ignore"), kwargs):
                            if piece.get("content"):
                                full_content += piece["content"]
                            yield piece
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[Qoder.stream] upstream error: {format_aiohttp_error(e, url)}")
            raise HTTPException(status_code=502, detail=format_aiohttp_error(e, url)) from e

        logger.info(f"[Qoder.stream] completed, model={model_id}, content_len={len(full_content)}")

    async def _parse_sse_event(self, event_str: str, kwargs: dict):
        """Parse one SSE event block from Gemini streamGenerateContent."""
        for line in event_str.strip().split("\n"):
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data_text = line[5:].strip()
            if not data_text or data_text == "[DONE]":
                continue
            try:
                obj = json.loads(data_text)
            except json.JSONDecodeError:
                continue
            await self.record_router_response_body(data_text, kwargs)
            parsed = parse_gemini_chunk(obj)
            if parsed["content"] or parsed["thinking"] or parsed["tool_calls"] or parsed["usage"] or parsed["finish_reason"]:
                yield parsed

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        if not self.api_key:
            raise HTTPException(status_code=401, detail="Qoder PAT (api_key) 未配置")

        prepared = self.prepare_provider_messages(messages, "")
        payload = build_gemini_payload(model_id, prepared, **kwargs)
        url = gemini_nonstream_url(self.base_url, model_id)
        headers = self._headers()
        completion_id = generate_completion_id()

        await self.record_router_request_body(payload, kwargs)
        await self.record_router_request_path(url, kwargs)

        try:
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.post(url, headers=headers, json=payload, proxy=self.proxy) as response:
                    await self.record_response_headers(response.headers, kwargs)
                    text = await response.text()
                    await self.record_router_response_body(text, kwargs)
                    if response.status != 200:
                        logger.error(f"[Qoder.non_stream] status={response.status}, body={text[:500]}")
                        raise HTTPException(status_code=response.status, detail=text[:500])
                    data = json.loads(text)
                    return gemini_response_to_openai(data, model_id, completion_id)
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[Qoder.non_stream] upstream error: {format_aiohttp_error(e, url)}")
            raise HTTPException(status_code=502, detail=format_aiohttp_error(e, url)) from e
