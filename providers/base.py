"""模型提供商基类"""
import asyncio
import json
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
    _merge_tool_calls,
)
from tool_utils import generate_tools_prompt, parse_tool_calls_from_content, check_tool_call_start, check_tool_call_end


class BaseProvider(ABC):
    """模型提供商基类 - 所有渠道继承此类"""

    BASE_URL: str = ""
    DEFAULT_HEADERS: dict = {}
    PROVIDER_NAME: str = ""
    SUPPORTS_MULTI_MESSAGES: bool = False

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        self.username = username
        self.password = password
        self.proxy = proxy
        self._request_count = 0
        self._last_request_time = 0.0

    # ==================== 认证相关 ====================
    @abstractmethod
    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证，返回是否成功"""
        pass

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
    async def fetch_model_list(self) -> list[dict]:
        """获取模型列表，返回 [{"id": str, "name": str}] 格式"""
        pass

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
            # 发送角色 chunk
            role_chunk = make_openai_chunk(completion_id, model_id, {"role": "assistant"}, None)
            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=role, chunk={role_chunk[:200]!r}")
            yield role_chunk

            full_content = ""
            full_thinking = ""
            full_tool_calls = []
            stream_tool_calls = []
            full_usage = None  # 收集 usage 信息
            tool_buffering = False  # 是否正在缓冲工具调用文本
            tool_buffer = ""       # 缓冲的工具调用文本
            text_before_tool = ""  # 工具调用之前的说明文字
            chunk_count = 0  # 统计从渠道收到的 chunk 数

            logger.info(f"[Base.stream_start] completion_id={completion_id}, model={model_id}, provider={self.PROVIDER_NAME}, "
                        f"messages_count={len(messages)}, tools_count={len(kwargs.get('tools') or [])}")
            # 调用渠道的流式实现
            async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
                chunk_count += 1
                if isinstance(chunk, dict):
                    thinking = chunk.get("thinking", "")
                    content = chunk.get("content", "")
                    tool_calls = chunk.get("tool_calls", [])
                    usage = chunk.get("usage")  # 获取 usage 信息

                    full_thinking += thinking

                    # 收集 usage 信息
                    if usage:
                        full_usage = usage

                    if thinking:
                        tc = make_openai_chunk(completion_id, model_id,
                                                {"reasoning_content": thinking}, None)
                        logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=thinking, len={len(thinking)}, preview={thinking[:100]!r}")
                        yield tc
                    if tool_calls:
                        stream_tool_calls.extend(tool_calls)
                        merged_tool_calls = _merge_tool_calls(stream_tool_calls)
                        completed_tool_calls = []
                        for idx, merged_tool_call in enumerate(merged_tool_calls):
                            current_function = merged_tool_call.get("function", {})
                            current_name = current_function.get("name", "")
                            current_arguments = current_function.get("arguments", "")

                            previous = full_tool_calls[idx] if idx < len(full_tool_calls) else None
                            previous_function = previous.get("function", {}) if previous else {}
                            previous_name = previous_function.get("name", "")
                            previous_arguments = previous_function.get("arguments", "")

                            if current_name == previous_name and current_arguments == previous_arguments:
                                continue

                            if not current_name or not current_arguments:
                                continue

                            try:
                                json.loads(current_arguments)
                            except (TypeError, json.JSONDecodeError):
                                continue

                            completed_tool_calls.append(merged_tool_call)

                        full_tool_calls = merged_tool_calls
                        if completed_tool_calls:
                            tc = make_openai_chunk(completion_id, model_id,
                                                    {"tool_calls": completed_tool_calls}, None)
                            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls, count={len(completed_tool_calls)}, names={[tc['function']['name'] for tc in completed_tool_calls]}")
                            yield tc

                    if content:
                        if tool_buffering:
                            tool_buffer += content
                            if check_tool_call_end(tool_buffer):
                                tool_buffering = False
                                full_content += text_before_tool
                                _, parsed = parse_tool_calls_from_content(tool_buffer)
                                if parsed:
                                    full_tool_calls.extend(parsed)
                                    if text_before_tool:
                                        tc = make_openai_chunk(completion_id, model_id,
                                                                {"content": text_before_tool}, None)
                                        logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_before_tool_buf, len={len(text_before_tool)}")
                                        yield tc
                                    tc = make_openai_chunk(completion_id, model_id,
                                                            {"tool_calls": parsed}, None)
                                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_parsed_buf, count={len(parsed)}")
                                    yield tc
                                else:
                                    full_content += tool_buffer
                                    tc = make_openai_chunk(completion_id, model_id,
                                                            {"content": tool_buffer}, None)
                                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_buffer_fallback, len={len(tool_buffer)}")
                                    yield tc
                                tool_buffer = ""
                                text_before_tool = ""
                        elif check_tool_call_start(content):
                            tool_buffering = True
                            start_mark = '<tool_call>' if '<tool_call>' in content else '<function='
                            idx = content.index(start_mark)
                            text_before_tool = content[:idx]
                            tool_buffer = content[idx:]
                            logger.info(f"[Base.tool_buffer_start] completion_id={completion_id}, preview={content[:220]!r}")
                            if check_tool_call_end(tool_buffer):
                                tool_buffering = False
                                _, parsed = parse_tool_calls_from_content(tool_buffer)
                                full_content += text_before_tool
                                if parsed:
                                    full_tool_calls.extend(parsed)
                                    if text_before_tool:
                                        tc = make_openai_chunk(completion_id, model_id,
                                                                {"content": text_before_tool}, None)
                                        logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_before_tool_start, len={len(text_before_tool)}")
                                        yield tc
                                    tc = make_openai_chunk(completion_id, model_id,
                                                            {"tool_calls": parsed}, None)
                                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_parsed_start, count={len(parsed)}")
                                    yield tc
                                else:
                                    full_content += tool_buffer
                                    tc = make_openai_chunk(completion_id, model_id,
                                                            {"content": tool_buffer}, None)
                                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_buffer_fallback_start, len={len(tool_buffer)}")
                                    yield tc
                                logger.info(
                                    f"[Base.tool_buffer_end] completion_id={completion_id}, "
                                    f"buffer_preview={tool_buffer[:260]!r}"
                                )
                                tool_buffer = ""
                                text_before_tool = ""
                        else:
                            full_content += content
                            tc = make_openai_chunk(completion_id, model_id,
                                                    {"content": content}, None)
                            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content, len={len(content)}, preview={content[:100]!r}")
                            yield tc
                else:
                    yield chunk

            # 流结束后如果还在缓冲中（未收到 </function>），把缓冲内容也解析
            if tool_buffering and tool_buffer:
                _, parsed = parse_tool_calls_from_content(tool_buffer)
                full_content += text_before_tool
                if parsed:
                    full_tool_calls.extend(parsed)
                    if text_before_tool:
                        tc = make_openai_chunk(completion_id, model_id,
                                                {"content": text_before_tool}, None)
                        logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_before_tool_drain, len={len(text_before_tool)}")
                        yield tc
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"tool_calls": parsed}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=tool_calls_parsed_drain, count={len(parsed)}")
                    yield tc
                else:
                    full_content += tool_buffer
                    tc = make_openai_chunk(completion_id, model_id,
                                            {"content": tool_buffer}, None)
                    logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=content_buffer_drain, len={len(tool_buffer)}")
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

            # 小米流式工具调用不稳定时，使用非流式结果兜底解析 tool_calls
            if not full_tool_calls and kwargs.get("tools") and self.PROVIDER_NAME == "xiaomi":
                logger.warning(f"[BaseProvider.chat.tool_fallback_needed] completion_id={completion_id}, "
                               f"provider={self.PROVIDER_NAME}, tools_count={len(kwargs.get('tools') or [])}, "
                               f"content_len={len(full_content)}, content_tail={full_content[-200:]!r}")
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

            # 结束 chunk
            finish_reason = "tool_calls" if full_tool_calls else "stop"
            logger.info(f"[BaseProvider.chat] completion_id={completion_id}, "
                        f"finish_reason={finish_reason}, tool_calls_count={len(full_tool_calls)}, "
                        f"usage={full_usage}, chunk_count_from_provider={chunk_count}, "
                        f"full_content_len={len(full_content)}, full_thinking_len={len(full_thinking)}")

            # OpenAI SDK 期望结束 chunk 里仍然带有 choices[0]
            # usage 信息单独通过额外 chunk 返回，同时保持 choices 结构存在
            if full_usage:
                usage_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model_id,
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": None
                    }],
                    "usage": full_usage
                }
                usage_str = f"data: {json.dumps(usage_chunk, ensure_ascii=False)}\n\n"
                logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=usage, usage={full_usage}")
                yield usage_str

            finish_chunk = make_openai_chunk(completion_id, model_id, {}, finish_reason)
            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=finish, finish_reason={finish_reason}, chunk={finish_chunk[:200]!r}")
            yield finish_chunk
            logger.info(f"[Base.stream_yield] completion_id={completion_id}, type=done")
            yield "data: [DONE]\n\n"

        else:
            result = await self._do_non_stream_chat(model_id, messages, **kwargs)
            yield result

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

    # ==================== 公用工具方法 ====================
    async def send_sse_request(
        self,
        method: str,
        url: str,
        headers: dict,
        **kwargs
    ) -> AsyncGenerator[str, None]:
        """发送 SSE 流式请求"""
        kwargs.pop('chunked', None)
        buffer = b''

        async with aiohttp.ClientSession() as session:
            async with session.request(
                method, url,
                headers=headers,
                chunked=True,
                proxy=self.proxy,
                **kwargs
            ) as response:
                if response.status != 200:
                    message = await response.text()
                    logger.debug(f"send sse request error, method: {method}, url: {url}, \nheaders: {json.dumps(headers, ensure_ascii=False, indent=4)}, \nkwargs: {json.dumps(kwargs, ensure_ascii=False, indent=4)}")
                    raise HTTPException(status_code=response.status, detail=message)
                async for chunk in response.content.iter_any():
                    buffer += chunk
                    while b'\n\n' in buffer:
                        idx = buffer.find(b'\n\n')
                        yield buffer[:idx + 2].decode('utf-8')
                        buffer = buffer[idx + 2:]
                if buffer:
                    decoded = buffer.decode('utf-8', errors='ignore')
                    if decoded.strip():
                        yield decoded

    @staticmethod
    def parse_sse_data(event_str: str) -> tuple[str, str, list]:
        """解析 SSE 事件内容"""
        content = ""
        thinking = ""
        tool_calls = []

        try:
            for line in event_str.strip().split('\n'):
                if not line.startswith("data:"):
                    continue
                line_data = line[5:].strip()
                if line_data == "[DONE]" or not line_data:
                    continue

                event = json.loads(line_data)

                # Qwen 格式
                if "data" in event and isinstance(event["data"], dict):
                    d = event["data"]
                    thinking += d.get("thinking", "") or d.get("reasoning_content", "")
                    content += d.get("text", "")
                    if d.get("tool_calls"):
                        tool_calls.extend(d["tool_calls"])

                # OpenAI 格式
                if "choices" in event:
                    for choice in event["choices"]:
                        delta = choice.get("delta", {})
                        content += delta.get("content", "")
                        thinking += delta.get("reasoning_content", "")
                        if delta.get("tool_calls"):
                            tool_calls.extend(delta["tool_calls"])
        except json.JSONDecodeError:
            pass

        return content, thinking, tool_calls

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
                    return f"[系统]: {tools_prompt}\n\n[用户]: {content}"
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
        format_type = "xml" if self.PROVIDER_NAME == "xiaomi" else "json"
        return generate_tools_prompt(tools, format_type=format_type)

    @staticmethod
    def parse_tool_calls(content: str) -> tuple[str, list]:
        """解析工具调用"""
        return parse_tool_calls_from_content(content)