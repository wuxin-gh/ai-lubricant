"""模型提供商基类"""
import asyncio
import json
import time
import uuid
from abc import ABC, abstractmethod
from typing import AsyncGenerator, Union

import aiohttp

from message_utils import (
    parse_sse_event,
    make_openai_chunk,
    make_openai_response,
    generate_completion_id,
    combine_messages
)
from tool_utils import generate_tools_prompt, parse_tool_calls_from_content


class BaseProvider(ABC):
    """模型提供商基类 - 所有渠道继承此类"""

    BASE_URL: str = ""
    DEFAULT_HEADERS: dict = {}
    PROVIDER_NAME: str = ""

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        self.username = username
        self.password = password
        self.proxy = proxy
        self._request_count = 0
        self._last_request_time = 0.0

    # ==================== 认证相关 ====================
    @abstractmethod
    async def init_auth(self) -> bool:
        """初始化认证，返回是否成功"""
        pass

    async def clear_conversations(self):
        ...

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
            yield make_openai_chunk(completion_id, model_id, {"role": "assistant"}, None)

            full_content = ""
            full_thinking = ""
            full_tool_calls = []

            # 调用渠道的流式实现
            async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
                if isinstance(chunk, dict):
                    content = chunk.get("content", "")
                    thinking = chunk.get("thinking", "")
                    tool_calls = chunk.get("tool_calls", [])

                    full_content += content
                    full_thinking += thinking
                    full_tool_calls.extend(tool_calls)

                    if thinking:
                        yield make_openai_chunk(completion_id, model_id,
                                                {"reasoning_content": thinking}, None)
                    if content:
                        yield make_openai_chunk(completion_id, model_id,
                                                {"content": content}, None)
                    if tool_calls:
                        yield make_openai_chunk(completion_id, model_id,
                                                {"tool_calls": tool_calls}, None)
                else:
                    yield chunk

            # 结束 chunk
            finish_reason = "tool_calls" if full_tool_calls else "stop"
            yield make_openai_chunk(completion_id, model_id, {}, finish_reason)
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

    @staticmethod
    def build_tools_prompt(tools: list[dict]) -> str:
        """构建工具 prompt"""
        return generate_tools_prompt(tools)

    @staticmethod
    def parse_tool_calls(content: str) -> tuple[str, list]:
        """解析工具调用"""
        return parse_tool_calls_from_content(content)