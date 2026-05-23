"""Custom OpenAI / Anthropic-compatible provider."""
import json
import time
import uuid
from typing import AsyncGenerator
from urllib.parse import urljoin

import aiohttp
from fastapi import HTTPException
from loguru import logger

from message_utils import generate_completion_id
from model_metadata import apply_model_metadata
from providers.base import BaseProvider


class CustomProvider(BaseProvider):
    """User-defined compatible provider."""

    PROVIDER_NAME = "custom"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.protocol = kwargs.get("protocol", "openai").lower()
        self.PROVIDER_NAME = kwargs.get("provider_name") or kwargs.get("channel_name") or self.PROVIDER_NAME
        self.base_url = (kwargs.get("base_url") or "").rstrip("/")
        self.chat_path = kwargs.get("chat_path")
        self.models_path = kwargs.get("models_path") or "/v1/models"
        self.model_source = kwargs.get("model_source", "api")
        self.custom_models = kwargs.get("custom_models") or []
        self.model_redirects = kwargs.get("model_redirects") or kwargs.get("model_aliases") or {}
        self.supports_stream = kwargs.get("supports_stream", True)
        self.auto_update_models = kwargs.get("auto_update_models", True)
        self.model_whitelist = kwargs.get("model_whitelist") or []
        self.channel_remark = kwargs.get("remark", "")
        self.price_remark = kwargs.get("price_remark", "")
        self.test_model = kwargs.get("test_model")
        self.advanced_headers = kwargs.get("advanced_headers") or {}
        self.balance_config = kwargs.get("balance") or {}
        self.api_key = kwargs.get("api_key") or kwargs.get("key") or password
        self._last_balance = None
        self._balance_checked_at = 0

    def is_init(self) -> bool:
        return bool(self.api_key and self.base_url)

    async def init_auth(self, is_check: bool = False) -> bool:
        if not self.is_init():
            return False
        if is_check:
            return await self.check_auth()
        return True

    async def check_auth(self) -> bool:
        if not self.is_init():
            return False
        try:
            return await self.health_check()
        except Exception:
            logger.debug(f"[Custom] check_auth failed provider={self.username}")
            return False

    async def health_check(self) -> bool:
        model_id = self.test_model
        if not model_id and self.custom_models:
            normalized = self._normalize_models(self.custom_models)
            model_id = normalized[0]["id"] if normalized else None
        if not model_id:
            return await self._probe_models_endpoint()

        payload = {
            "model": model_id,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "stream": False,
        }
        if self.protocol == "anthropic":
            payload = self._openai_request_to_anthropic(payload)

        async with aiohttp.ClientSession() as session:
            async with session.post(self._chat_url(), headers=self._headers(), json=payload, proxy=self.proxy) as response:
                if response.status == 402:
                    return False
                if response.status in (401, 403):
                    return False
                return response.status < 500

    async def fetch_model_list(self) -> list[dict]:
        models = await self.fetch_upstream_model_list()
        models = self.apply_model_whitelist(models)
        return [apply_model_metadata(self.PROVIDER_NAME, m) for m in models]

    async def fetch_upstream_model_list(self) -> list[dict]:
        if self.model_source == "custom":
            return self._normalize_models(self.custom_models)

        models = await self._fetch_models_from_api()
        if not models and self.custom_models:
            return self._normalize_models(self.custom_models)
        return models

    async def check_balance(self) -> tuple[bool, float | None, str]:
        if not self.balance_config.get("enabled"):
            return True, None, ""

        url = self.balance_config.get("url")
        if not url:
            return True, None, ""

        method = self.balance_config.get("method", "GET").upper()
        min_balance = float(self.balance_config.get("min_balance", 0))
        path = self.balance_config.get("response_path", "balance")

        try:
            async with aiohttp.ClientSession() as session:
                async with session.request(method, url, headers=self._headers(), proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status >= 400:
                        return False, None, f"Balance check failed: HTTP {response.status} {text[:120]}"
                    data = json.loads(text)
                    balance = self._get_path_value(data, path)
                    balance = float(balance)
                    self._last_balance = balance
                    self._balance_checked_at = time.time()
                    if balance < min_balance:
                        return False, balance, f"Insufficient balance: {balance} < {min_balance}"
                    return True, balance, ""
        except Exception as e:
            return False, None, f"Balance check error: {e}"

    async def _fetch_models_from_api(self) -> list[dict]:
        if not self.base_url:
            return []

        try:
            async with aiohttp.ClientSession() as session:
                models_url = self._url(self.models_path)
                async with session.get(models_url, headers=self._headers(), proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status != 200:
                        logger.warning(f"[Custom] fetch models failed: provider={self.PROVIDER_NAME} username={self.username} status={response.status}")
                        return []
                    data = json.loads(text)
        except Exception as e:
            logger.warning(f"[Custom] fetch models exception: {e}")
            return []

        raw_models = data.get("data") if isinstance(data, dict) else data
        return self._normalize_models(raw_models or [])

    async def _probe_models_endpoint(self) -> bool:
        if not self.base_url:
            return False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(self._url(self.models_path), headers=self._headers(), proxy=self.proxy) as response:
                    if response.status in (401, 403):
                        return False
                    if response.status >= 500:
                        return False
                    return response.status < 500
        except Exception as e:
            logger.debug(f"[Custom] probe models endpoint failed provider={self.PROVIDER_NAME} username={self.username}: {e}")
            return False

    def _normalize_models(self, raw_models: list) -> list[dict]:
        models = []
        for item in raw_models:
            if isinstance(item, str):
                model_id = item
                model = {"id": model_id, "name": model_id}
            elif isinstance(item, dict):
                model_id = item.get("id") or item.get("name") or item.get("model")
                if not model_id:
                    continue
                model = dict(item)
                model["id"] = model_id
                model.setdefault("name", item.get("display_name") or model_id)
            else:
                continue

            public_id = self._public_model_id(model["id"])
            upstream_id = model["id"]
            model["id"] = public_id
            model["alias"] = public_id
            model["upstream_id"] = upstream_id
            model.setdefault("owned_by", "custom")
            model.setdefault("created", int(time.time()))
            model.setdefault("object", "model")
            context_tokens = self._extract_context_tokens(model)
            if context_tokens is not None:
                model.setdefault("max_context_tokens", context_tokens)
                model.setdefault("max_tokens", context_tokens)
            model.setdefault("function_calling", True)
            model.setdefault("auto_search", False)
            model.setdefault("auto_thinking", False)
            model.setdefault("capabilities", {})
            if self.channel_remark:
                model["channel_remark"] = self.channel_remark
            models.append(model)
        return models

    @staticmethod
    def _extract_context_tokens(model: dict) -> int | None:
        info = model.get("info") if isinstance(model.get("info"), dict) else {}
        meta = model.get("meta") if isinstance(model.get("meta"), dict) else {}
        info_meta = info.get("meta") if isinstance(info.get("meta"), dict) else {}
        for key in (
            "max_context_tokens",
            "max_context_length",
            "context_length",
            "context_window",
            "max_model_len",
            "model_max_length",
            "max_sequence_length",
            "max_input_tokens",
            "max_tokens",
        ):
            value = model.get(key)
            if value is None:
                value = meta.get(key)
            if value is None:
                value = info_meta.get(key)
            try:
                if value is not None:
                    return int(value)
            except (TypeError, ValueError):
                continue
        return None

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        if not self.supports_stream:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            message = (result.get("choices") or [{}])[0].get("message", {})
            yield {"content": message.get("content", ""), "thinking": message.get("reasoning_content", ""), "tool_calls": message.get("tool_calls", [])}
            return

        if self.protocol == "anthropic":
            async for chunk in self._anthropic_stream_chat(model_id, messages, **kwargs):
                yield chunk
            return

        data = self._build_openai_payload(model_id, messages, True, **kwargs)
        await self.record_router_request_body(data, kwargs)
        started = False

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                failed_hook = getattr(self, "on_response_headers_failed", None)
                if failed_hook:
                    await failed_hook(dict(headers or {}), model_id, kwargs, e)
                else:
                    raise

        async for event in self.send_sse_request("POST", self._chat_url(), self._headers(), json=data, on_headers=_on_headers, response_headers_callback=kwargs.get("response_headers_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
            if not started:
                started = True
                yield {}
            content, thinking, tool_calls = self.parse_sse_data(event)
            if content or thinking or tool_calls:
                yield {"content": content, "thinking": thinking, "tool_calls": tool_calls}
            usage = self.parse_sse_usage(event)
            if usage:
                yield {"content": "", "thinking": "", "tool_calls": [], "usage": usage}

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        if self.protocol == "anthropic":
            return await self._anthropic_non_stream_chat(model_id, messages, **kwargs)

        data = self._build_openai_payload(model_id, messages, False, **kwargs)
        await self.record_router_request_body(data, kwargs)
        async with aiohttp.ClientSession() as session:
            async with session.post(self._chat_url(), headers=self._headers(), json=data, proxy=self.proxy) as response:
                await self.record_response_headers(response.headers, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                return json.loads(text)

    async def _anthropic_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        data = self._openai_request_to_anthropic(self._build_openai_payload(model_id, messages, True, **kwargs))
        await self.record_router_request_body(data, kwargs)
        started = False

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                failed_hook = getattr(self, "on_response_headers_failed", None)
                if failed_hook:
                    await failed_hook(dict(headers or {}), model_id, kwargs, e)
                else:
                    raise

        async for event in self.send_sse_request("POST", self._chat_url(), self._headers(), json=data, on_headers=_on_headers, response_headers_callback=kwargs.get("response_headers_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            if event_type == "content_block_delta":
                delta = payload.get("delta", {})
                text = delta.get("text", "")
                thinking = delta.get("thinking", "") or delta.get("thinking_delta", "")
                if text or thinking:
                    yield {"content": text, "thinking": thinking, "tool_calls": []}

    async def _anthropic_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        data = self._openai_request_to_anthropic(self._build_openai_payload(model_id, messages, False, **kwargs))
        await self.record_router_request_body(data, kwargs)
        async with aiohttp.ClientSession() as session:
            async with session.post(self._chat_url(), headers=self._headers(), json=data, proxy=self.proxy) as response:
                await self.record_response_headers(response.headers, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                resp = json.loads(text)

        content_parts = []
        thinking_parts = []
        tool_calls = []
        for block in resp.get("content", []):
            if block.get("type") == "text":
                content_parts.append(block.get("text", ""))
            elif block.get("type") == "thinking":
                thinking_parts.append(block.get("thinking", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append({
                    "id": block.get("id", f"call_{uuid.uuid4().hex[:24]}"),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    },
                })

        return self.build_openai_response(
            generate_completion_id(),
            model_id,
            "".join(content_parts),
            thinking="".join(thinking_parts),
            tool_calls=tool_calls or None,
        )

    def _build_openai_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        payload = {
            "model": self._upstream_model_id(model_id),
            "messages": messages,
            "stream": stream,
        }
        for key in (
            "temperature", "max_tokens", "tools", "tool_choice", "top_p", "top_k", "stop",
            "metadata", "service_tier", "container", "context_management", "mcp_servers",
            "frequency_penalty", "presence_penalty", "stream", "reasoning_effort", "thinking_enabled", "thinking_mode",
            "auto_thinking", "thinking_format", "thinking_budget", "auto_search", "research_mode"
        ):
            val = kwargs.get(key)
            if val is not None:
                payload[key] = val
        return payload

    def _openai_request_to_anthropic(self, payload: dict) -> dict:
        system_parts = []
        messages = []
        for msg in payload.get("messages", []):
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "system":
                system_parts.append(content)
            elif role in ("user", "assistant"):
                if role == "assistant" and msg.get("reasoning_content"):
                    blocks = [{"type": "thinking", "thinking": msg.get("reasoning_content", ""), "signature": ""}]
                    if content:
                        blocks.append({"type": "text", "text": content})
                    messages.append({"role": role, "content": blocks})
                else:
                    messages.append({"role": role, "content": content})
            elif role == "tool":
                messages.append({"role": "user", "content": str(content)})

        data = {
            "model": payload.get("model"),
            "messages": messages,
            "max_tokens": payload.get("max_tokens") or 4096,
            "stream": payload.get("stream", False),
        }
        if system_parts:
            data["system"] = "\n\n".join(system_parts)
        for key in ("temperature", "top_p", "top_k", "metadata", "service_tier", "container", "context_management", "mcp_servers"):
            if payload.get(key) is not None:
                data[key] = payload[key]
        if payload.get("stop") is not None:
            data["stop_sequences"] = payload["stop"] if isinstance(payload["stop"], list) else [payload["stop"]]
        if payload.get("tools"):
            data["tools"] = [self._openai_tool_to_anthropic(t) for t in payload["tools"] if t.get("type") == "function"]
        if payload.get("tool_choice") is not None:
            data["tool_choice"] = self._openai_tool_choice_to_anthropic(payload["tool_choice"])
        if payload.get("thinking_enabled"):
            thinking = {"type": "enabled", "budget_tokens": payload.get("thinking_budget") or 1024}
            data["thinking"] = thinking
        return data

    @staticmethod
    def _openai_tool_to_anthropic(tool: dict) -> dict:
        fn = tool.get("function", {})
        return {
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        }

    @staticmethod
    def _openai_tool_choice_to_anthropic(tool_choice):
        if isinstance(tool_choice, dict):
            if tool_choice.get("type") == "function":
                return {"type": "tool", "name": (tool_choice.get("function") or {}).get("name", "")}
            return tool_choice
        if tool_choice == "required":
            return {"type": "any"}
        if tool_choice in ("auto", "none"):
            return {"type": tool_choice}
        return tool_choice

    def _headers(self) -> dict:
        headers = {
            "Content-Type": "application/json",
        }
        if self.protocol == "anthropic":
            headers["x-api-key"] = self.api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.advanced_headers)
        return headers

    def _chat_url(self) -> str:
        if self.chat_path:
            return self._url(self.chat_path)
        return self._url("/v1/messages" if self.protocol == "anthropic" else "/v1/chat/completions")

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return urljoin(f"{self.base_url}/", path.lstrip("/"))

    def _upstream_model_id(self, model_id: str) -> str:
        return self.model_redirects.get(model_id, model_id)

    def _public_model_id(self, upstream_model_id: str) -> str:
        for public_id, real_id in self.model_redirects.items():
            if real_id == upstream_model_id:
                return public_id
        return upstream_model_id

    @staticmethod
    def _get_path_value(data: dict, path: str):
        value = data
        for part in path.split("."):
            if isinstance(value, dict):
                value = value.get(part)
            else:
                return None
        return value
