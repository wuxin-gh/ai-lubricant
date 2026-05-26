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
from providers.base import BaseProvider


class CustomProvider(BaseProvider):
    """User-defined compatible provider."""

    PROVIDER_NAME = "custom"
    SUPPORTS_MULTI_MESSAGES = True

    CLIENT_PRESETS: dict[str, dict[str, str]] = {
        "none": {},
        "claude-code": {
            "User-Agent": "claude-cli/1.0.60 (external, cli)",
            "x-app": "cli",
            "anthropic-beta": "claude-code-20250219,fine-grained-tool-streaming-2025-05-14,prompt-caching-2024-07-31",
            "anthropic-dangerous-direct-browser-access": "true",
        },
        "codex-cli": {
            "User-Agent": "codex_cli_rs/0.20.0",
            "originator": "codex_cli_rs",
            "OpenAI-Beta": "responses=experimental",
        },
        "cursor": {
            "User-Agent": "Cursor/0.42.3 (darwin arm64)",
            "x-cursor-client-name": "cursor",
            "x-cursor-client-version": "0.42.3",
        },
        "cline": {
            "User-Agent": "Cline/3.1.0 (vscode 1.95.0)",
            "x-client-name": "cline",
            "x-client-version": "3.1.0",
        },
        "roo-code": {
            "User-Agent": "Roo-Code/3.5.0 (vscode 1.95.0)",
            "x-client-name": "roo-code",
            "x-client-version": "3.5.0",
        },
        "gemini-cli": {
            "User-Agent": "GeminiCLI/0.1.5 (linux x64) node/v22.9.0",
            "x-goog-api-client": "gl-node/22.9.0",
        },
    }

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.protocol = kwargs.get("protocol", "openai").lower()
        self.PROVIDER_NAME = kwargs.get("provider_name") or kwargs.get("channel_name") or self.PROVIDER_NAME
        self.base_url = (kwargs.get("base_url") or "").rstrip("/")
        self.chat_path = kwargs.get("chat_path")
        self.models_path = kwargs.get("models_path") or "/v1/models"
        self.supports_stream = kwargs.get("supports_stream", True)
        self.auto_update_models = kwargs.get("auto_update_models", True)
        self.channel_remark = kwargs.get("remark", "")
        self.price_remark = kwargs.get("price_remark", "")
        self.test_model = kwargs.get("test_model")
        self.client_preset = (kwargs.get("client_preset") or "none").lower()
        self.balance_config = kwargs.get("balance") or {}
        self.api_key = kwargs.get("api_key") or kwargs.get("key") or password
        try:
            self.timeout_seconds = int(kwargs.get("timeout") or 600)
        except (TypeError, ValueError):
            self.timeout_seconds = 600
        if self.timeout_seconds <= 0:
            self.timeout_seconds = 600
        self._last_balance = None
        self._balance_checked_at = 0
        self._last_fetch_models_error: str = ""

    def is_init(self) -> bool:
        return bool(self.api_key and self.base_url)

    async def init_auth(self, is_check: bool = False) -> bool:
        return self.is_init()

    async def check_auth(self) -> bool:
        return self.is_init()

    async def health_check(self) -> bool:
        model_id = self.test_model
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

        async with self._make_session() as session:
            async with session.post(self._chat_url(), headers=self._headers(), json=payload, proxy=self.proxy) as response:
                if response.status != 200:
                    return False
                text = await response.text()
                try:
                    body = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    return True
                if isinstance(body, dict) and body.get("error"):
                    return False
                return True

    async def fetch_upstream_model_list(self) -> list[dict]:
        return await self._fetch_models_from_api()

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
            async with self._make_session() as session:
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
            self._last_fetch_models_error = "base_url 未配置"
            return []

        models_url = self._url(self.models_path)
        try:
            async with self._make_session() as session:
                async with session.get(models_url, headers=self._headers(), proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status != 200:
                        body_excerpt = text.strip().replace("\n", " ")[:300]
                        err = f"GET {models_url} → HTTP {response.status}: {body_excerpt}"
                        self._last_fetch_models_error = err
                        logger.warning(
                            f"[Custom] fetch models failed: provider={self.PROVIDER_NAME} "
                            f"username={self.username} {err}"
                        )
                        return []
                    try:
                        data = json.loads(text)
                    except (json.JSONDecodeError, ValueError) as e:
                        body_excerpt = text.strip().replace("\n", " ")[:300]
                        err = f"GET {models_url} 返回非 JSON: {e}; body: {body_excerpt}"
                        self._last_fetch_models_error = err
                        logger.warning(
                            f"[Custom] fetch models invalid JSON: provider={self.PROVIDER_NAME} "
                            f"username={self.username} {err}"
                        )
                        return []
        except Exception as e:
            err = f"GET {models_url} 异常: {type(e).__name__}: {e}"
            self._last_fetch_models_error = err
            logger.warning(
                f"[Custom] fetch models exception: provider={self.PROVIDER_NAME} "
                f"username={self.username} {err}"
            )
            return []

        self._last_fetch_models_error = ""
        raw_models = data.get("data") if isinstance(data, dict) else data
        return self._normalize_models(raw_models or [])

    async def _probe_models_endpoint(self) -> bool:
        if not self.base_url:
            return False
        try:
            async with self._make_session() as session:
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

            model.setdefault("owned_by", "custom")
            model.setdefault("created", int(time.time()))
            model.setdefault("object", "model")
            if self.channel_remark:
                model["channel_remark"] = self.channel_remark
            models.append(model)
        return models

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
            self._check_openai_sse_error(event)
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
        async with self._make_session() as session:
            async with session.post(self._chat_url(), headers=self._headers(), json=data, proxy=self.proxy) as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                await self.record_response_headers(headers_with_status, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                body = json.loads(text)
                if isinstance(body, dict) and body.get("error"):
                    self._raise_upstream_error(body["error"])
                return body

    def _build_anthropic_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        """构造发往 anthropic 上游的请求体。

        同协议透传：若 kwargs 中带有客户端原始 anthropic body (_raw_anthropic_body)，
        则原样使用（只覆写 model / stream），避免 anthropic→openai→anthropic 转换造成
        thinking / context_management / cache_control 等字段丢失或被注入默认值。
        否则按 openai 内部格式构造再转换为 anthropic（跨协议路径）。
        """
        raw_body = kwargs.get("_raw_anthropic_body")
        if isinstance(raw_body, dict) and raw_body.get("messages") is not None:
            data = {k: v for k, v in raw_body.items() if k not in ("stream", "model")}
            data["model"] = self._upstream_model_id(model_id)
            data["stream"] = stream
            return data
        return self._openai_request_to_anthropic(self._build_openai_payload(model_id, messages, stream, **kwargs))

    async def _anthropic_passthrough_stream(self, model_id: str, body: dict, **kwargs):
        """同协议原始 SSE 直通（流式）。

        上游 anthropic SSE 字节流原样转发给上层，避免任何中间格式转换造成字段丢失。
        同时拦截 message_start / message_delta 提取 usage 与 message_id，用于计费与日志。

        Yield 内容：
            - 首个 event 前先 yield ``{}``（用于 _chat_with_retry 记录 TTFT）
            - 每个上游 SSE event 字符串原样 yield
            - 结束时 yield ``{"_passthrough_done": True, "usage": {...}, "message_id": "..."}``
        """
        data = dict(body) if isinstance(body, dict) else {}
        data["model"] = self._upstream_model_id(model_id)
        data["stream"] = True
        await self.record_router_request_body(data, kwargs)

        cumulative_usage: dict = {}
        message_id: str | None = None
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

        async for event in self.send_sse_request(
            "POST", self._chat_url(), self._anthropic_headers(data), json=data,
            on_headers=_on_headers,
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback"),
        ):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            if event_type == "error":
                err = payload.get("error") if isinstance(payload, dict) else None
                self._raise_upstream_error(err or payload)
            if event_type == "message_start":
                msg = payload.get("message", {}) if isinstance(payload, dict) else {}
                if isinstance(msg, dict):
                    if not message_id and msg.get("id"):
                        message_id = msg.get("id")
                    upstream_usage = msg.get("usage")
                    if isinstance(upstream_usage, dict):
                        cumulative_usage.update({k: v for k, v in upstream_usage.items() if v is not None})
            elif event_type == "message_delta":
                upstream_usage = payload.get("usage") if isinstance(payload, dict) else None
                if isinstance(upstream_usage, dict):
                    for k, v in upstream_usage.items():
                        if v is not None:
                            cumulative_usage[k] = v
            yield event

        yield {
            "_passthrough_done": True,
            "usage": self._anthropic_usage_to_openai(cumulative_usage),
            "message_id": message_id,
        }

    async def _anthropic_passthrough_nonstream(self, model_id: str, body: dict, **kwargs) -> dict:
        """同协议原始 JSON 直通（非流式）。返回上游响应 dict 与转换后的 usage。"""
        data = dict(body) if isinstance(body, dict) else {}
        data["model"] = self._upstream_model_id(model_id)
        data["stream"] = False
        await self.record_router_request_body(data, kwargs)
        async with self._make_session() as session:
            async with session.post(self._chat_url(), headers=self._anthropic_headers(data), json=data, proxy=self.proxy) as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                await self.record_response_headers(headers_with_status, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                resp = json.loads(text)
                if isinstance(resp, dict) and (resp.get("type") == "error" or resp.get("error")):
                    self._raise_upstream_error(resp.get("error") or resp)
        upstream_usage = resp.get("usage") if isinstance(resp, dict) else {}
        return {
            "_passthrough_anthropic": True,
            "body": resp,
            "usage": self._anthropic_usage_to_openai(upstream_usage) if isinstance(upstream_usage, dict) else {},
            "message_id": resp.get("id") if isinstance(resp, dict) else None,
        }

    @staticmethod
    def _anthropic_usage_to_openai(usage: dict) -> dict:
        """把 anthropic usage 转换成统一计费字段。

        本仓库管理后台/统计将以下 token 视为不相交集合：
            total = prompt + completion + cached + cache_creation

        anthropic → 内部字段：
        - input_tokens               → prompt_tokens       （未命中缓存的新输入）
        - cache_creation_input_tokens → cache_creation_tokens（写入缓存的新输入，单独计费档）
        - cache_read_input_tokens     → cached_tokens       （命中缓存读取）
        - output_tokens              → completion_tokens
        """
        if not isinstance(usage, dict):
            return {}
        input_tokens = int(usage.get("input_tokens") or 0)
        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        return {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens + cache_read + cache_creation,
            "cached_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
            "prompt_tokens_details": {"cached_tokens": cache_read, "cache_creation_input_tokens": cache_creation},
        }

    async def _anthropic_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        data = self._build_anthropic_payload(model_id, messages, True, **kwargs)
        await self.record_router_request_body(data, kwargs)
        started = False
        cumulative_usage: dict = {}
        # 上游 content_block index → OpenAI tool_calls index 的映射
        # 上游块索引在 thinking/text/tool_use 之间共享，但 OpenAI tool_calls.index 只对工具计数
        tool_index_map: dict = {}

        async def _on_headers(headers):
            try:
                await self.on_response_headers(dict(headers), model_id, kwargs)
            except Exception as e:
                failed_hook = getattr(self, "on_response_headers_failed", None)
                if failed_hook:
                    await failed_hook(dict(headers or {}), model_id, kwargs, e)
                else:
                    raise

        async for event in self.send_sse_request("POST", self._chat_url(), self._anthropic_headers(data), json=data, on_headers=_on_headers, response_headers_callback=kwargs.get("response_headers_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
            if not started:
                started = True
                yield {}
            event_type, payload = self.parse_sse_type(event)
            if event_type == "error":
                err = payload.get("error") if isinstance(payload, dict) else None
                self._raise_upstream_error(err or payload)
            if event_type == "message_start":
                msg = payload.get("message", {}) if isinstance(payload, dict) else {}
                upstream_usage = msg.get("usage") if isinstance(msg, dict) else None
                if isinstance(upstream_usage, dict):
                    cumulative_usage.update({k: v for k, v in upstream_usage.items() if v is not None})
            if event_type == "content_block_start":
                block = payload.get("content_block", {}) if isinstance(payload, dict) else {}
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    upstream_idx = payload.get("index", len(tool_index_map))
                    tool_idx = len(tool_index_map)
                    tool_index_map[upstream_idx] = tool_idx
                    yield {"content": "", "thinking": "", "tool_calls": [{
                        "index": tool_idx,
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {"name": block.get("name", ""), "arguments": ""},
                    }]}
            if event_type == "content_block_delta":
                delta = payload.get("delta", {}) if isinstance(payload, dict) else {}
                delta_type = delta.get("type")
                if delta_type == "input_json_delta":
                    upstream_idx = payload.get("index")
                    tool_idx = tool_index_map.get(upstream_idx)
                    if tool_idx is None:
                        tool_idx = len(tool_index_map)
                        tool_index_map[upstream_idx] = tool_idx
                    partial = delta.get("partial_json", "")
                    if partial:
                        yield {"content": "", "thinking": "", "tool_calls": [{
                            "index": tool_idx,
                            "function": {"arguments": partial},
                        }]}
                else:
                    text = delta.get("text", "")
                    thinking = delta.get("thinking", "") or delta.get("thinking_delta", "")
                    if text or thinking:
                        yield {"content": text, "thinking": thinking, "tool_calls": []}
            if event_type == "message_delta":
                upstream_usage = payload.get("usage") if isinstance(payload, dict) else None
                if isinstance(upstream_usage, dict):
                    for k, v in upstream_usage.items():
                        if v is not None:
                            cumulative_usage[k] = v
        if cumulative_usage:
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": self._anthropic_usage_to_openai(cumulative_usage)}

    async def _anthropic_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        data = self._build_anthropic_payload(model_id, messages, False, **kwargs)
        await self.record_router_request_body(data, kwargs)
        async with self._make_session() as session:
            async with session.post(self._chat_url(), headers=self._anthropic_headers(data), json=data, proxy=self.proxy) as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                await self.record_response_headers(headers_with_status, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=text)
                try:
                    await self.on_response_headers(dict(response.headers), model_id, kwargs)
                except Exception as e:
                    await self.on_response_headers_failed(dict(response.headers), model_id, kwargs, e)
                resp = json.loads(text)
                if isinstance(resp, dict) and (resp.get("type") == "error" or resp.get("error")):
                    self._raise_upstream_error(resp.get("error") or resp)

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

        response = self.build_openai_response(
            generate_completion_id(),
            model_id,
            "".join(content_parts),
            thinking="".join(thinking_parts),
            tool_calls=tool_calls or None,
        )
        upstream_usage = resp.get("usage") if isinstance(resp, dict) else None
        if isinstance(upstream_usage, dict):
            response["usage"] = self._anthropic_usage_to_openai(upstream_usage)
        return response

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
        preset = self.CLIENT_PRESETS.get(self.client_preset) or {}
        for k, v in preset.items():
            if k.lower() == "anthropic-beta" and headers.get("anthropic-beta"):
                merged = headers["anthropic-beta"] + "," + v
                seen, parts = set(), []
                for token in merged.split(","):
                    token = token.strip()
                    if token and token not in seen:
                        seen.add(token)
                        parts.append(token)
                headers["anthropic-beta"] = ",".join(parts)
            else:
                headers[k] = v
        return headers

    @staticmethod
    def _anthropic_beta_for_payload(data: dict) -> str:
        if not isinstance(data, dict):
            return ""
        flags = []
        if data.get("context_management") is not None:
            flags.append("context-management-2025-06-27")
        if data.get("mcp_servers") is not None:
            flags.append("mcp-client-2025-04-04")
        if data.get("container") is not None:
            flags.append("code-execution-2025-05-22")
        return ",".join(flags)

    def _anthropic_headers(self, data: dict) -> dict:
        headers = self._headers()
        if self.protocol != "anthropic":
            return headers
        beta = self._anthropic_beta_for_payload(data)
        if beta:
            existing = headers.get("anthropic-beta") or headers.get("Anthropic-Beta") or ""
            merged = ",".join([s for s in [existing, beta] if s])
            seen, parts = set(), []
            for token in merged.split(","):
                token = token.strip()
                if token and token not in seen:
                    seen.add(token)
                    parts.append(token)
            headers["anthropic-beta"] = ",".join(parts)
        return headers

    def _make_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.timeout_seconds),
            connector=aiohttp.TCPConnector(ssl=False),
        )

    def _chat_url(self) -> str:
        if self.chat_path:
            return self._url(self.chat_path)
        return self._url("/v1/messages" if self.protocol == "anthropic" else "/v1/chat/completions")

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return urljoin(f"{self.base_url}/", path.lstrip("/"))

    def _upstream_model_id(self, model_id: str) -> str:
        # 重命名上移到 ModelClientPool.resolve_upstream_id；这里保持身份映射以兼容其它调用点。
        return model_id

    def _public_model_id(self, upstream_model_id: str) -> str:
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

    @staticmethod
    def _raise_upstream_error(err, default_status: int = 502):
        """根据上游 error 体抛出 HTTPException。"""
        if isinstance(err, dict):
            code = err.get("code") or err.get("status") or err.get("status_code")
            try:
                status = int(code) if code is not None else 0
            except (TypeError, ValueError):
                status = 0
            if not (400 <= status < 600):
                status = default_status
            detail = err.get("message") or json.dumps(err, ensure_ascii=False)
        else:
            status = default_status
            detail = str(err)
        raise HTTPException(status_code=status, detail=detail)

    @classmethod
    def _check_openai_sse_error(cls, event_str: str) -> None:
        """检测 OpenAI 兼容 SSE 事件中的 `data: {"error": ...}`，命中即抛。"""
        for line in event_str.strip().split("\n"):
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict) and obj.get("error"):
                cls._raise_upstream_error(obj["error"])

    @property
    def invitation_interval(self):
        return 0
