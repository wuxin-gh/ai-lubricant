"""模型提供商基类"""
import asyncio
import inspect
import json
import random
import ssl
import time
import uuid
from abc import ABC, abstractmethod
from fastapi import HTTPException
from typing import AsyncGenerator, Union

import aiohttp
from loguru import logger

from message_utils import (
    parse_sse_event,
    make_openai_chunk,
    make_openai_response,
    generate_completion_id,
    combine_messages,
    MESSAGE_TAG_GUIDE,
    convert_stream_to_responses,
    openai_to_responses_response,
    iter_sse_payloads,
)
from usage_utils import normalize_usage
from tool_utils import generate_tools_prompt, parse_tool_calls_from_content, find_tool_call_start, extract_complete_tool_calls
from limits import ProviderLimitState


def validate_upstream_context_budget(model: str, payload: dict, model_info: dict | None = None) -> None:
    try:
        from main import validate_upstream_context_budget as _validate
    except Exception:
        return
    _validate(model, payload, model_info)


def make_insecure_connector() -> aiohttp.TCPConnector:
    ssl_context = ssl.create_default_context()
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ssl_context.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    return aiohttp.TCPConnector(ssl=ssl_context)


def format_aiohttp_error(e: Exception, url: str = "") -> str:
    prefix = f"{url} " if url else ""
    if isinstance(e, (aiohttp.ClientConnectorSSLError, aiohttp.ClientSSLError, aiohttp.ClientConnectorCertificateError)):
        return f"{prefix}SSL handshake failed: {type(e).__name__}: {e}"
    if isinstance(e, aiohttp.ClientConnectorError):
        return f"{prefix}connect failed: {type(e).__name__}: {e}"
    if isinstance(e, asyncio.TimeoutError):
        return f"{prefix}timeout: {type(e).__name__}: {e}"
    if isinstance(e, aiohttp.ClientError):
        return f"{prefix}HTTP client error: {type(e).__name__}: {e}"
    return f"{prefix}{type(e).__name__}: {e}"


class IncompleteStreamError(Exception):
    def __init__(self, message: str = "upstream stream ended before completion", code: str = "upstream_incomplete_stream", upstream_error=None):
        super().__init__(message)
        self.code = code
        self.upstream_error = upstream_error


class EmptyNonStreamResponseError(Exception):
    def __init__(self, message: str = "upstream returned empty non-stream response"):
        super().__init__(message)
        self.code = "upstream_empty_non_stream_response"


class BaseProvider(ABC):
    """模型提供商基类 - 所有渠道继承此类"""

    BASE_URL: str = ""
    DEFAULT_HEADERS: dict = {}
    PROVIDER_NAME: str = ""
    SUPPORTS_MULTI_MESSAGES: bool = False
    NEEDS_STREAM_TOOL_FALLBACK: bool = False
    # 周期任务是否拉取该渠道的上游模型列表。非自定义渠道默认 True，
    # 自定义渠道由 CustomProvider.__init__ 从配置读取（默认 False）。
    auto_update_models: bool = True
    is_custom_providers: bool = False
    channel_protocol: str = "openai"

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        self.username = username
        self.password = password
        self.proxy = proxy
        self.redis_prefix = f'model-api:{self.PROVIDER_NAME}:{self.username}'
        self._session: aiohttp.ClientSession | None = None
        self.limits = ProviderLimitState(
            self,
            config=kwargs.get("rate_limit") or {},
            account_config=kwargs,
        )

    async def check_message(self, model_id: str, messages: list[dict] | None = None) -> bool:
        return True

    async def record_message(self, model_id: str, messages: list[dict] | None = None) -> None:
        pass

    async def update_quota_from_headers(self, headers: dict, model_id: str | None = None) -> None:
        pass

    async def check_limits(self, model_id: str | None = None, messages: list[dict] | None = None, context: dict | None = None):
        return await self.limits.check(model_id, messages, context)

    async def reserve_limits(self, model_id: str | None = None, messages: list[dict] | None = None, context: dict | None = None):
        return await self.limits.reserve(model_id, messages, context)

    async def release_limits(self, lease=None, context: dict | None = None) -> None:
        await self.limits.release(lease, context)

    async def record_limit_usage(self, model_id: str, usage: dict | None = None, context: dict | None = None) -> None:
        await self.limits.record_usage(model_id, usage, context)

    async def on_response_headers(self, headers: dict, model_id: str | None = None, context: dict | None = None) -> None:
        await self.limits.update_from_headers(headers, model_id, context)

    async def on_response_headers_failed(
        self,
        headers: dict,
        model_id: str | None = None,
        context: dict | None = None,
        error: Exception | None = None,
    ) -> None:
        pass

    async def get_limit_snapshot(self) -> dict:
        return await self.limits.snapshot()

    async def record_response_headers(self, headers, kwargs: dict | None = None) -> None:
        callback = (kwargs or {}).get("response_headers_callback")
        if not callback:
            return
        result = callback(dict(headers or {}))
        if inspect.isawaitable(result):
            await result

    async def record_router_request_headers(self, headers, kwargs: dict | None = None) -> None:
        callback = (kwargs or {}).get("router_request_headers_callback")
        if not callback:
            return
        result = callback(dict(headers or {}))
        if inspect.isawaitable(result):
            await result

    async def record_router_request_body(self, body, kwargs: dict | None = None) -> None:
        callback = (kwargs or {}).get("router_request_body_callback")
        if not callback:
            return
        if isinstance(body, dict) and set(body.keys()) == {"data"} and isinstance(body.get("data"), str):
            try:
                body = json.loads(body["data"])
            except json.JSONDecodeError:
                body = body["data"]
        result = callback(body)
        if inspect.isawaitable(result):
            await result

    async def record_router_response_body(self, body, kwargs: dict | None = None) -> None:
        callback = (kwargs or {}).get("router_response_body_callback")
        if not callback:
            return
        result = callback(body)
        if inspect.isawaitable(result):
            await result

    def apply_common_payload_params(self, payload: dict, kwargs: dict, key_map: dict | None = None) -> None:
        key_map = key_map or {}
        for key in (
            "top_p", "top_k", "stop", "tool_choice", "metadata", "service_tier", "container",
            "context_management", "mcp_servers", "frequency_penalty", "presence_penalty",
            "repetition_penalty", "min_p", "top_a"
        ):
            val = kwargs.get(key)
            if val is not None:
                payload[key_map.get(key, key)] = val

    def get_channel_protocol(self) -> str:
        if self.is_custom_providers:
            return str(getattr(self, "protocol", None) or self.channel_protocol or "openai").lower()
        return str(self.channel_protocol or "openai").lower()

    def same_channel_protocol(self, protocol: str, raw_body: dict | None, marker: str) -> bool:
        return self.get_channel_protocol() == protocol and isinstance(raw_body, dict) and raw_body.get(marker) is not None

    def format_channel_usage(self, usage: dict | None) -> dict | None:
        if self.get_channel_protocol() == "openai":
            return self.format_openai_usage(usage)
        return usage if isinstance(usage, dict) else None

    def format_channel_response(self, response: dict | None) -> dict | None:
        if self.is_custom_providers or self.get_channel_protocol() != "openai":
            return response
        return self.format_openai_response(response)

    def format_channel_stream_chunk(self, chunk):
        if self.is_custom_providers or self.get_channel_protocol() != "openai":
            return chunk
        return self.format_openai_stream_chunk(chunk)

    def format_openai_usage(self, usage: dict | None) -> dict | None:
        if not isinstance(usage, dict):
            return None
        normalized = normalize_usage(usage)
        if normalized["prompt_tokens"] + normalized["completion_tokens"] + normalized["cached_tokens"] + normalized["cache_creation_tokens"] + normalized["reasoning_tokens"] <= 0:
            return dict(usage) if self.is_custom_providers else None
        result = {
            "prompt_tokens": normalized["prompt_tokens"],
            "completion_tokens": normalized["completion_tokens"],
            "total_tokens": normalized["total_tokens"],
        }
        if normalized["cached_tokens"] or normalized["cache_creation_tokens"]:
            result["prompt_tokens_details"] = {
                "cached_tokens": normalized["cached_tokens"],
                "cache_creation_input_tokens": normalized["cache_creation_tokens"],
            }
        if normalized["reasoning_tokens"]:
            result["completion_tokens_details"] = {"reasoning_tokens": normalized["reasoning_tokens"]}
        result["cached_tokens"] = normalized["cached_tokens"]
        result["cache_creation_tokens"] = normalized["cache_creation_tokens"]
        result["reasoning_tokens"] = normalized["reasoning_tokens"]
        return result

    def format_openai_response(self, response: dict | None) -> dict | None:
        if not isinstance(response, dict) or self.is_custom_providers:
            return response
        result = dict(response)
        usage = self.format_openai_usage(result.get("usage"))
        if usage is not None:
            result["usage"] = usage
        return result

    def format_openai_stream_chunk(self, chunk):
        if self.is_custom_providers or not isinstance(chunk, dict):
            return chunk
        result = dict(chunk)
        usage = self.format_openai_usage(result.get("usage"))
        if usage is not None:
            result["usage"] = usage
        elif "usage" in result:
            result.pop("usage", None)
        return result

    # ==================== 认证相关 ====================
    @abstractmethod
    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证，返回是否成功"""
        pass

    @property
    def invitation_interval(self):
        return random.uniform(2, 5)

    def is_init(self) -> bool:
        return False

    async def clear_conversations(self, max_age_hours: int = 2):
        """清除过期对话，子类可覆盖实现

        Returns:
            删除的对话数量
        """
        return 0

    @abstractmethod
    async def check_auth(self) -> bool:
        """检查认证状态是否有效"""
        pass

    # ==================== 模型列表 ====================
    @abstractmethod
    async def fetch_upstream_model_list(self) -> list[dict]:
        """拉上游 /models，返回 [{"id": upstream_id, "name": ..., "raw": ...}]，
        不应用任何白名单或重命名 —— 那是上层 ModelClientPool / provider_models 表的职责。
        """
        pass

    def _model_with_upstream_defaults(self, model: dict, raw: dict | None = None) -> dict:
        item = dict(model)
        item.setdefault("name", item.get("display_name") or item.get("id"))
        if raw is not None:
            item["raw"] = raw
        return item

    async def generate_image(self, model_id: str, prompt: str, **kwargs) -> dict:
        raise HTTPException(status_code=400, detail=f"渠道 {self.PROVIDER_NAME or self.__class__.__name__} 不支持图片生成")

    async def generate_video(self, model_id: str, prompt: str, **kwargs) -> dict:
        raise HTTPException(status_code=400, detail=f"渠道 {self.PROVIDER_NAME or self.__class__.__name__} 不支持视频生成")

    # ==================== 聊天接口 ====================
    async def chat(
        self,
        model_id: str,
        messages: list[dict],
        stream: bool = True,
        **kwargs
    ) -> AsyncGenerator[Union[str, dict], None]:
        """
        聊天接口 - 统一入参，渠道内部处理差异化逻辑。

        Args:
            model_id: 模型 ID
            messages: OpenAI 格式消息列表
            stream: 是否流式输出
            **kwargs: 通用参数
                - temperature: float
                - tools: list[dict]
                - thinking_enabled: bool
                - 等...

        Returns:
            流式: yield SSE chunk 字符串
            非流式: yield OpenAI response dict
        """
        completion_id = generate_completion_id()

        if stream:
            role_chunk = make_openai_chunk(completion_id, model_id, {"role": "assistant"}, None)
            full_content = ""
            full_thinking = ""
            full_tool_calls = []
            full_usage = None  # 收集 usage 信息
            upstream_finish_reason = None  # 保留上游明确返回的结束原因
            seen_finish_output = False
            seen_usage_output = False
            seen_done_output = False
            pending_content = ""   # 内容缓冲，用于处理跨 chunk 的工具调用起始标签
            chunk_count = 0  # 统计从渠道收到的 chunk 数
            role_sent = False

            # 统计输入消息详情
            user_msg_count = sum(1 for m in messages if m.get("role") == "user")
            assistant_msg_count = sum(1 for m in messages if m.get("role") == "assistant")
            system_msg_count = sum(1 for m in messages if m.get("role") == "system")
            tool_msg_count = sum(1 for m in messages if m.get("role") == "tool")
            user_content_len = sum(len(json.dumps(m.get("content", ""), ensure_ascii=False)) for m in messages if m.get("role") == "user")
            assistant_content_len = sum(len(json.dumps(m.get("content", ""), ensure_ascii=False)) for m in messages if m.get("role") == "assistant")
            system_content_len = sum(len(json.dumps(m.get("content", ""), ensure_ascii=False)) for m in messages if m.get("role") == "system")
            total_msg_len = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
            tool_defs_len = sum(len(json.dumps(t, ensure_ascii=False)) for t in (kwargs.get('tools') or []))

            logger.info(f"[Base.stream_start] ======== 渠道开始流式请求 ======== completion_id={completion_id}, model={model_id}, provider={self.PROVIDER_NAME}, "
                        f"messages_count={len(messages)} (system={system_msg_count}, user={user_msg_count}, assistant={assistant_msg_count}, tool={tool_msg_count}), "
                        f"tools_count={len(kwargs.get('tools') or [])}, "
                        f"system_content_len={system_content_len}, user_content_len={user_content_len}, assistant_content_len={assistant_content_len}, "
                        f"total_msg_len={total_msg_len}, tool_defs_len={tool_defs_len}, "
                        f"max_tokens={kwargs.get('max_tokens')}, thinking_enabled={kwargs.get('thinking_enabled')}")
            # 调用渠道的流式实现
            try:
                async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
                    # 渠道 yield 空字典表示连接成功，此时才发送启动消息
                    if isinstance(chunk, dict) and not chunk:
                        if not role_sent:
                            role_sent = True
                            yield role_chunk
                        continue

                    # 首个非空 chunk 时如果还没发过 role chunk（兜底），发送之
                    if not role_sent:
                        role_sent = True
                        yield role_chunk

                    chunk_count += 1
                    if isinstance(chunk, str):
                        for payload in iter_sse_payloads(chunk):
                            if payload == "[DONE]":
                                seen_done_output = True
                            elif isinstance(payload, dict):
                                if isinstance(payload.get("usage"), dict):
                                    full_usage = payload["usage"]
                                    seen_usage_output = True
                                for choice in payload.get("choices", []) or []:
                                    reason = choice.get("finish_reason")
                                    if reason:
                                        upstream_finish_reason = str(reason)
                                        seen_finish_output = True
                        yield chunk
                        continue

                    chunk = self.format_channel_stream_chunk(chunk)
                    if isinstance(chunk, dict):
                        thinking = chunk.get("thinking", "")
                        content = chunk.get("content", "")
                        tool_calls = chunk.get("tool_calls", [])
                        usage = chunk.get("usage")  # 获取 usage 信息
                        chunk_finish_reason = chunk.get("finish_reason")
                        if chunk_finish_reason:
                            upstream_finish_reason = str(chunk_finish_reason)

                        chunk_done = bool(chunk.get("done") or chunk.get("_done"))

                        full_thinking += thinking

                        # 收集并立即输出 usage 信息；收集用于日志/兜底，输出不等到流结束。
                        if usage:
                            full_usage = usage

                        if thinking:
                            if "<tool_call>" in thinking or "<function" in thinking or "function=" in thinking:
                                content = thinking + content
                            else:
                                tc = make_openai_chunk(completion_id, model_id,
                                                        {"reasoning_content": thinking}, None)
                                yield tc
                        if tool_calls:
                            full_tool_calls.extend(tool_calls)
                            tc = make_openai_chunk(completion_id, model_id,
                                                    {"tool_calls": tool_calls}, None)
                            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_delta, count={len(tool_calls)}")
                            yield tc

                        if content:
                            if kwargs.get("tools"):
                                pending_content += content
                                prefix, complete_blocks, remaining = extract_complete_tool_calls(pending_content)
                                if complete_blocks:
                                    pending_content = remaining
                                    if prefix and not full_tool_calls:
                                        full_content += prefix
                                        tc = make_openai_chunk(completion_id, model_id,
                                                                {"content": prefix}, None)
                                        logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_before_tool, len={len(prefix)}")
                                        yield tc
                                    for block in complete_blocks:
                                        _, parsed = parse_tool_calls_from_content(block)
                                        if parsed:
                                            full_tool_calls.extend(parsed)
                                            tc = make_openai_chunk(completion_id, model_id,
                                                                    {"tool_calls": parsed}, None)
                                            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_parsed_stream, count={len(parsed)}")
                                            yield tc
                                        else:
                                            full_content += block
                                            logger.info(f"[Base.stream_tool_parse_miss] completion_id={completion_id}, len={len(block)}")
                                elif find_tool_call_start(pending_content) < 0 and len(pending_content) > 4096:
                                    if full_tool_calls:
                                        full_content += pending_content
                                        pending_content = ""
                                        continue
                                    full_content += pending_content
                                    tc = make_openai_chunk(completion_id, model_id,
                                                            {"content": pending_content}, None)
                                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_pending_flush, len={len(pending_content)}")
                                    yield tc
                                    pending_content = ""
                            else:
                                full_content += content
                                tc = make_openai_chunk(completion_id, model_id,
                                                        {"content": content}, None)
                                yield tc

                        if chunk_finish_reason and not seen_finish_output:
                            finish_str = str(chunk_finish_reason)
                            if usage and not seen_usage_output:
                                finish_payload = {
                                    "id": completion_id,
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": model_id,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {},
                                        "finish_reason": finish_str,
                                    }],
                                    "usage": usage,
                                }
                                finish_chunk = f"data: {json.dumps(finish_payload, ensure_ascii=False)}\n\n"
                                seen_usage_output = True
                            else:
                                finish_chunk = make_openai_chunk(completion_id, model_id, {}, finish_str)
                            seen_finish_output = True
                            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=finish, finish_reason={finish_str}")
                            yield finish_chunk

                        if usage and not seen_usage_output:
                            usage_chunk = {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": model_id,
                                "choices": [],
                                "usage": usage
                            }
                            usage_str = f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
                            seen_usage_output = True
                            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=usage, usage={usage}")
                            yield usage_str

                        if chunk_done and not seen_done_output:
                            seen_done_output = True
                            yield "data: [DONE]\n\n"
                    else:
                        yield chunk
            except Exception as e:
                logger.error(f"[Base.stream_error] completion_id={completion_id}, error={type(e).__name__}: {e}")
                raise

            # 流结束后处理剩余内容缓冲
            if pending_content:
                _, parsed = parse_tool_calls_from_content(pending_content)
                if parsed:
                    full_tool_calls.extend(parsed)
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"tool_calls": parsed}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_parsed_drain, count={len(parsed)}")
                    yield tc
                else:
                    full_content += pending_content
                    if not full_tool_calls:
                        tc = make_openai_chunk(completion_id, model_id,
                                                {"content": pending_content}, None)
                        logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_pending_drain, len={len(pending_content)}")
                        yield tc

            # 对未使用文本式工具的渠道，从累积内容做兜底解析
            if not full_tool_calls and full_content:
                _, parsed_tool_calls = self.parse_tool_calls(full_content)
                if parsed_tool_calls:
                    full_tool_calls.extend(parsed_tool_calls)
                    logger.info(f"[BaseProvider.chat] completion_id={completion_id}, "
                                f"parsed_tool_calls_count={len(parsed_tool_calls)}, "
                                f"tool_names={[tc['function']['name'] for tc in parsed_tool_calls]}")
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"tool_calls": parsed_tool_calls}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_fallback_parse, count={len(parsed_tool_calls)}")
                    yield tc

            # 对声明需要流式工具调用兜底的渠道，使用非流式结果兜底解析 tool_calls
            if not full_tool_calls and kwargs.get("tools") and getattr(self, "NEEDS_STREAM_TOOL_FALLBACK", False):
                logger.warning(f"[BaseProvider.chat.tool_fallback_needed] completion_id={completion_id}, "
                               f"provider={self.PROVIDER_NAME}, tools_count={len(kwargs.get('tools') or [])}, "
                               f"content_len={len(full_content)}")
                fallback_result = await self._do_non_stream_chat(model_id, messages, **kwargs)
                fallback_message = (fallback_result or {}).get("choices", [{}])[0].get("message", {})
                fallback_content = fallback_message.get("content", "")
                fallback_thinking = fallback_message.get("reasoning_content", "")
                fallback_tool_calls = fallback_message.get("tool_calls", []) or []

                if fallback_thinking and not full_thinking:
                    full_thinking = fallback_thinking
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"reasoning_content": fallback_thinking}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=thinking_fallback, len={len(fallback_thinking)}")
                    yield tc

                if fallback_content and not full_content:
                    full_content = fallback_content
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"content": fallback_content}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_fallback, len={len(fallback_content)}")
                    yield tc

                if fallback_tool_calls:
                    full_tool_calls.extend(fallback_tool_calls)
                    logger.info(f"[BaseProvider.chat.tool_fallback_success] completion_id={completion_id}, "
                                f"tool_calls_count={len(fallback_tool_calls)}, "
                                f"tool_names={[tc['function']['name'] for tc in fallback_tool_calls]}")
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"tool_calls": fallback_tool_calls}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_fallback, count={len(fallback_tool_calls)}")
                    yield tc

            # 结束兜底：正常上游事件已即时输出，这里只补缺失的终止信号。
            finish_reason = upstream_finish_reason or ("tool_calls" if full_tool_calls else "stop")
            logger.info(f"[BaseProvider.chat] ======== 渠道流式请求完成 ======== completion_id={completion_id}, "
                        f"finish_reason={finish_reason}, tool_calls_count={len(full_tool_calls)}, "
                        f"usage={full_usage}, chunk_count_from_provider={chunk_count}, "
                        f"full_content_len={len(full_content)}, full_thinking_len={len(full_thinking)}")

            if not seen_finish_output:
                finish_chunk = make_openai_chunk(completion_id, model_id, {}, finish_reason)
                yield finish_chunk
                seen_finish_output = True

            if full_usage and not seen_usage_output:
                usage_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model_id,
                    "choices": [],
                    "usage": full_usage
                }
                usage_str = f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
                logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=usage_fallback, usage={full_usage}")
                yield usage_str
                seen_usage_output = True

            if not seen_done_output:
                yield "data: [DONE]\n\n"

        else:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            yield self.format_channel_response(result)

    @abstractmethod
    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> AsyncGenerator[dict, None]:
        """
        流式聊天 - 渠道实现自己的逻辑。

        返回: {"content": str, "thinking": str, "tool_calls": list}
        """
        pass

    @abstractmethod
    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        """
        非流式聊天 - 渠道实现自己的逻辑。

        返回: OpenAI 格式完整响应 dict
        """
        pass

    async def chat_anthropic(
        self,
        model_id: str,
        messages: list[dict],
        stream: bool = False,
        **kwargs
    ):
        """统一 anthropic 出口。

        - 同协议（provider 自身是 anthropic 协议且 kwargs 带有 _raw_anthropic_body）：
          调用 ``_anthropic_passthrough_stream`` / ``_anthropic_passthrough_nonstream``，
          上游 SSE/JSON 原样转发，保留全部字段（signature、cache_control、block 顺序、citations 等）。
        - 跨协议（openai 上游）：复用 ``self.chat`` 后用 ``convert_stream_to_anthropic`` /
          ``openai_to_anthropic_response`` 转换为 anthropic 格式。

        Yield（stream=True）：
            - ``{}`` 首个标记（用于 _chat_with_retry 记录 TTFT）
            - anthropic SSE event 字符串
            - 末尾 ``{"_passthrough_done": True, "usage": {...}, "message_id": "..."}``
        Yield（stream=False）：
            - 单个 ``{"_passthrough_anthropic": True, "body": {...}, "usage": {...}, "message_id": "..."}``
        """
        raw_body = kwargs.get("_raw_anthropic_body")
        same_protocol = self.same_channel_protocol("anthropic", raw_body, "messages")

        if same_protocol:
            passthrough_stream = getattr(self, "_anthropic_passthrough_stream", None)
            passthrough_nonstream = getattr(self, "_anthropic_passthrough_nonstream", None)
            if stream and passthrough_stream is not None:
                async for chunk in passthrough_stream(model_id, raw_body, **kwargs):
                    yield chunk
                return
            if not stream and passthrough_nonstream is not None:
                result = await passthrough_nonstream(model_id, raw_body, **kwargs)
                yield result
                return

        # 跨协议：openai 链路 + 转换
        from message_utils import convert_stream_to_anthropic, openai_to_anthropic_response

        if stream:
            usage_capture: dict = {"value": None}
            message_id_capture: dict = {"value": None}

            async def _intercept_openai():
                async for chunk in self.chat(model_id, messages, stream=True, **kwargs):
                    if isinstance(chunk, dict):
                        # 首个空 dict 标记会被 convert_stream_to_anthropic 当作 falsy 跳过，安全
                        yield chunk
                        continue
                    if isinstance(chunk, str):
                        try:
                            for line in chunk.split("\n"):
                                if not line.startswith("data:"):
                                    continue
                                line_data = line[5:].strip()
                                if not line_data or line_data == "[DONE]":
                                    continue
                                obj = json.loads(line_data)
                                if isinstance(obj, dict):
                                    if obj.get("usage"):
                                        usage_capture["value"] = obj["usage"]
                                    if obj.get("id") and not message_id_capture["value"]:
                                        message_id_capture["value"] = obj["id"]
                        except Exception:
                            pass
                    yield chunk

            first_emitted = False
            async for anthropic_event in convert_stream_to_anthropic(_intercept_openai(), model_id):
                if not first_emitted:
                    first_emitted = True
                    yield {}
                yield anthropic_event

            yield {
                "_passthrough_done": True,
                "usage": usage_capture["value"],
                "message_id": message_id_capture["value"],
            }
        else:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            anthropic_body = openai_to_anthropic_response(result, model_id) if isinstance(result, dict) else result
            usage = result.get("usage") if isinstance(result, dict) else None
            yield {
                "_passthrough_anthropic": True,
                "body": anthropic_body,
                "usage": usage,
                "message_id": anthropic_body.get("id") if isinstance(anthropic_body, dict) else None,
            }

    async def chat_responses(
        self,
        model_id: str,
        messages: list[dict],
        stream: bool = False,
        **kwargs
    ):
        raw_body = kwargs.get("_raw_responses_body")
        same_protocol = self.same_channel_protocol("responses", raw_body, "input")

        if same_protocol:
            passthrough_stream = getattr(self, "_responses_passthrough_stream", None)
            passthrough_nonstream = getattr(self, "_responses_passthrough_nonstream", None)
            if stream and passthrough_stream is not None:
                async for chunk in passthrough_stream(model_id, raw_body, **kwargs):
                    yield chunk
                return
            if not stream and passthrough_nonstream is not None:
                result = await passthrough_nonstream(model_id, raw_body, **kwargs)
                yield result
                return

        if stream:
            usage_capture: dict = {"value": None}
            response_id_capture: dict = {"value": None}

            async def _intercept_openai():
                async for chunk in self.chat(model_id, messages, stream=True, **kwargs):
                    if isinstance(chunk, str):
                        try:
                            for line in chunk.split("\n"):
                                if not line.startswith("data:"):
                                    continue
                                line_data = line[5:].strip()
                                if not line_data or line_data == "[DONE]":
                                    continue
                                obj = json.loads(line_data)
                                if isinstance(obj, dict):
                                    if obj.get("usage"):
                                        usage_capture["value"] = obj["usage"]
                                    if obj.get("id") and not response_id_capture["value"]:
                                        response_id_capture["value"] = obj["id"]
                        except Exception:
                            pass
                    yield chunk

            first_emitted = False
            async for responses_event in convert_stream_to_responses(_intercept_openai(), model_id):
                if not first_emitted:
                    first_emitted = True
                    yield {}
                yield responses_event
            yield {
                "_passthrough_done": True,
                "usage": usage_capture["value"],
                "response_id": response_id_capture["value"],
            }
        else:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            responses_body = openai_to_responses_response(result, model_id) if isinstance(result, dict) else result
            usage = result.get("usage") if isinstance(result, dict) else None
            yield {
                "_passthrough_responses": True,
                "body": responses_body,
                "usage": usage,
                "response_id": responses_body.get("id") if isinstance(responses_body, dict) else None,
            }

    async def send_sse_request(
        self,
        method: str,
        url: str,
        headers: dict,
        on_headers=None,
        **kwargs
    ) -> AsyncGenerator[str, None]:
        """发送 SSE 流式请求"""
        kwargs.pop('chunked', None)
        response_headers_callback = kwargs.pop('response_headers_callback', None)
        router_request_headers_callback = kwargs.pop('router_request_headers_callback', None)
        router_request_body_callback = kwargs.pop('router_request_body_callback', None)
        router_response_body_callback = kwargs.pop('router_response_body_callback', None)
        if router_request_headers_callback:
            await self.record_router_request_headers(headers, {"router_request_headers_callback": router_request_headers_callback})
        if router_request_body_callback:
            request_body = {k: v for k, v in kwargs.items() if k in ("json", "data", "params")}
            await self.record_router_request_body(request_body, {"router_request_body_callback": router_request_body_callback})
        original_on_headers = on_headers
        if response_headers_callback:
            async def _record_headers(headers):
                try:
                    await self.record_response_headers(headers, {"response_headers_callback": response_headers_callback})
                except Exception as e:
                    logger.warning(f"[BaseProvider.response_headers_callback] failed provider={self.PROVIDER_NAME}: {e}")
                if original_on_headers:
                    result = original_on_headers(headers)
                    if inspect.isawaitable(result):
                        await result
            on_headers = _record_headers
        buffer = b''

        session = self._session
        if session is None or session.closed:
            session = aiohttp.ClientSession(connector=make_insecure_connector())
            self._session = session
        try:
            request_context = session.request(
                method, url,
                headers=headers,
                chunked=True,
                proxy=self.proxy,
                ssl=False,
                **kwargs
            )
            async with request_context as response:
                headers_with_status = dict(response.headers)
                headers_with_status[":status"] = str(response.status)
                if on_headers:
                    result = on_headers(headers_with_status)
                    if inspect.isawaitable(result):
                        await result
                if response.status != 200:
                    body = await response.read()
                    message = body.decode(response.charset or 'utf-8', errors='replace')
                    await self.record_router_response_body(message, {"router_response_body_callback": router_response_body_callback})
                    logger.debug(f"send sse request error, method={method}, url={url}, status={response.status}, body_len={len(body)}")
                    raise HTTPException(status_code=response.status, detail=message)
                async for chunk in response.content.iter_any():
                    buffer += chunk
                    while b'\n\n' in buffer:
                        idx = buffer.find(b'\n\n')
                        event = buffer[:idx + 2].decode('utf-8')
                        await self.record_router_response_body(event, {"router_response_body_callback": router_response_body_callback})
                        yield event
                        buffer = buffer[idx + 2:]
                if buffer:
                    decoded = buffer.decode('utf-8', errors='ignore')
                    if decoded.strip():
                        await self.record_router_response_body(decoded, {"router_response_body_callback": router_response_body_callback})
                        yield decoded
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=502, detail=format_aiohttp_error(e, url)) from e

    @staticmethod
    def is_sse_comment_only(event_str: str) -> bool:
        has_line = False
        for line in event_str.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            has_line = True
            if not stripped.startswith(":"):
                return False
        return has_line

    @staticmethod
    def openai_sse_completed(event_str: str) -> bool:
        for event in iter_sse_payloads(event_str):
            if event == "[DONE]":
                return True
            if not isinstance(event, dict):
                continue
            for choice in event.get("choices", []) or []:
                if choice.get("finish_reason"):
                    return True
        return False

    @staticmethod
    def openai_error_sse(message: str, code: str = "upstream_incomplete_stream") -> str:
        payload = {"error": {"message": message, "type": code, "code": code}}
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    @staticmethod
    def anthropic_error_sse(message: str, code: str = "upstream_incomplete_stream") -> str:
        payload = {"type": "error", "error": {"type": "api_error", "message": message, "code": code}}
        return f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    @staticmethod
    def parse_sse_data(event_str: str) -> tuple[str, str, list]:
        """解析 SSE 事件内容"""
        content = ""
        thinking = ""
        tool_calls = []

        try:
            for event in iter_sse_payloads(event_str):
                if event == "[DONE]" or not isinstance(event, dict):
                    continue

                # Qwen 格式
                if "data" in event and isinstance(event["data"], dict):
                    d = event["data"]
                    thinking += d.get("thinking", "") or d.get("reasoning", "") or d.get("reasoning_content", "")
                    content += d.get("text", "") or d.get("content", "")
                    if d.get("tool_calls"):
                        tool_calls.extend(d["tool_calls"])

                thinking += event.get("reasoning_content", "") or event.get("reasoning", "") or event.get("thinking", "")

                # OpenAI 格式
                if "choices" in event:
                    for choice in event["choices"]:
                        delta = choice.get("delta", {})
                        message = choice.get("message", {})
                        content += delta.get("content") or ""
                        thinking += (
                            delta.get("reasoning_content", "")
                            or delta.get("reasoning", "")
                            or delta.get("thinking", "")
                            or message.get("reasoning_content", "")
                            or message.get("thinking", "")
                        )
                        if delta.get("tool_calls"):
                            tool_calls.extend(delta["tool_calls"])
        except json.JSONDecodeError as e:
            logger.warning(f"[BaseProvider.parse_sse_data] JSON decode failed: {e}, raw_len={len(event_str)}")

        return content, thinking, tool_calls

    @staticmethod
    def parse_sse_usage(event_str: str) -> dict | None:
        """从 SSE 事件中提取 usage（OpenAI 顶层或 Responses/Anthropic 嵌套）。"""
        try:
            _, payload = parse_sse_event(event_str)
            if isinstance(payload, dict):
                usage = payload.get("usage")
                if isinstance(usage, dict):
                    return usage
                for key in ("response", "message"):
                    value = payload.get(key)
                    if isinstance(value, dict) and isinstance(value.get("usage"), dict):
                        return value["usage"]
        except (AttributeError, json.JSONDecodeError, ValueError):
            pass
        return None

    @staticmethod
    def parse_sse_type(event_str: str) -> tuple[str, dict]:
        """解析 SSE 事件类型"""
        return parse_sse_event(event_str)

    @staticmethod
    def build_openai_response(
        completion_id: str,
        model: str,
        content: str,
        thinking: str = "",
        tool_calls: list = None
    ) -> dict:
        """构建 OpenAI 格式响应"""
        return make_openai_response(completion_id, model, content, thinking, tool_calls)

    @staticmethod
    def prepare_messages(messages: list[dict], tools_prompt: str = "") -> str:
        """准备消息内容"""
        return combine_messages(messages, tools_prompt)

    def get_latest_user_message(self, messages: list[dict], tools_prompt: str = "") -> str:
        """获取最后一条用户消息，拼接 tools_prompt 前缀。

        适用于使用服务端对话管理的渠道（Qwen/Xiaomi/EaiChat），
        每次请求只需发送当前用户消息，历史由服务端维护。
        """
        # 找到最后一条 role=user 的消息
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if tools_prompt:
                    return (
                        f"{MESSAGE_TAG_GUIDE}\n\n"
                        f"<system_instruction>\n{tools_prompt}\n</system_instruction>\n\n"
                        f"<user_message>\n{content}\n</user_message>"
                    )
                return content
        # 兜底：没有 user 消息时使用原有拼接
        return self.prepare_messages(messages, tools_prompt)

    def prepare_provider_messages(self, messages: list[dict], tools_prompt: str = "") -> list[dict]:
        """为支持多 messages 的渠道准备消息，避免丢失 reasoning_content/tool_calls 等字段。"""
        if tools_prompt:
            return [{"role": "system", "content": tools_prompt}, *messages]
        return messages

    def build_tools_prompt(self, tools: list[dict]) -> str:
        """构建工具 prompt"""
        return generate_tools_prompt(tools)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    @staticmethod
    def parse_tool_calls(content: str) -> tuple[str, list]:
        """解析工具调用"""
        return parse_tool_calls_from_content(content)
