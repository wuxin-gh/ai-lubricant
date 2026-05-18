"""Jiekou AI 模型提供商"""
import asyncio
import json
import time
import uuid

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider
from model_metadata import apply_model_metadata

user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36'


class JiekouProvider(BaseProvider):
    """Jiekou AI 模型提供商"""

    BASE_URL = "https://jiekou.ai"
    API_URL = "https://api-server.jiekou.ai"
    PROVIDER_NAME = "jiekou"

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        'Origin': 'https://jiekou.ai',
        'Referer': 'https://jiekou.ai/',
    }

    def __init__(self, username: str, password: str, proxy: str = None, token: str = None, **kwargs):
        super().__init__(username, password, proxy)
        self.token = token  # 从配置中获取 token

    def is_init(self) -> bool:
        """检查是否已初始化"""
        return self.token is not None

    # ==================== 认证相关 ====================
    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证"""
        if not self.token:
            return False
        if is_check:
            return await self.check_auth()
        return True

    async def check_auth(self) -> bool:
        """检查认证状态"""
        if self.token is None:
            return False
        try:
            headers = {
                'user-agent': user_agent,
                'Authorization': f'Bearer {self.token}',
                'Referer': 'https://jiekou.ai/',
            }

            url = f"{self.API_URL}/v1/user/info"

            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as response:
                    resp = json.loads(await response.text())
                    if resp.get('code') is not None:
                        logger.warning(f"Jiekou auth check failed: {resp}")
                        return False
                    return True
        except Exception as e:
            logger.error(f"Jiekou auth check error: {e}")
            return False

    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        """清除过期对话 - jiekou 不支持"""
        return 0

    # ==================== 模型列表 ====================
    async def fetch_model_list(self) -> list[dict]:
        """获取模型列表"""
        if not self.token:
            return []

        headers = {
            'Authorization': f'Bearer {self.token}',
            'Referer': 'https://jiekou.ai/',
        }

        url = f"{self.API_URL}/v1/free-trial/models"

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                models = []
                for m in resp.get("models", []):
                    model_id = m.get("modelId")
                    if model_id and m.get("hasQuota"):
                        model = {
                            "id": model_id,
                            "name": model_id,
                            "owned_by": "jiekou",
                            "created": int(time.time()),
                            "object": "model",
                            "rpm_limit": m.get("rpmLimit", 3),
                            "has_quota": m.get("hasQuota", True)
                        }
                        models.append(apply_model_metadata(self.PROVIDER_NAME, model))
                return models

    # ==================== 聊天接口 ====================
    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ):
        """Jiekou 流式聊天"""
        if not self.token:
            raise TypeError('请配置token')

        # 转换消息格式
        jiekou_messages = self._convert_messages(messages)

        # 构建请求体
        tools = kwargs.get('tools')
        jiekou_tools = self._convert_tools(tools) if tools else []

        data = {
            "system_content": "做一个乐于助人的助手",
            "response_format": {"type": "json_object"},
            "max_tokens": kwargs.get('max_tokens', 4096),
            "temperature": kwargs.get('temperature', 1),
            "presence_penalty": kwargs.get('presence_penalty', 0),
            "frequency_penalty": kwargs.get('frequency_penalty', 0),
            "min_p": kwargs.get('min_p', 0),
            "top_k": kwargs.get('top_k', 50),
            "model": model_id,
            "tools": jiekou_tools,
            "enable_thinking": kwargs.get('thinking_enabled', False),
            "isReasoningModel": kwargs.get('thinking_enabled', False),
            "id": f"playground-none",
            "messages": jiekou_messages,
            "trigger": "submit-message"
        }
        self.apply_common_payload_params(data, kwargs, {"stop": "stop_sequences"})

        url = f"{self.BASE_URL}/api/free-trial/chat"
        headers = self._build_headers()

        full_content = ""
        full_thinking = ""
        current_text_id = None
        is_thinking = False
        tool_input_buffers = {}  # toolCallId -> 累积的 arguments 字符串

        # 使用 aiohttp 直接发送请求，检查状态码
        async with aiohttp.ClientSession() as session:
            await self.record_router_request_body(data, kwargs)
            async with session.post(
                url, headers=headers, data=json.dumps(data, ensure_ascii=False),
                proxy=self.proxy
            ) as response:
                await self.record_response_headers(response.headers, kwargs)
                # 检查状态码
                if response.status != 200:
                    error_text = await response.text()
                    await self.record_router_response_body(error_text, kwargs)
                    logger.error(f"[Jiekou._do_stream_chat] status={response.status}, error={error_text[:500]}")
                    yield {"content": f"Error: {response.status}", "thinking": "", "tool_calls": []}
                    return

                # 连接成功，发送空信号
                yield {}

                # 读取 SSE 流
                buffer = b''
                async for chunk in response.content.iter_any():
                    await self.record_router_response_body(chunk.decode('utf-8', errors='ignore'), kwargs)
                    buffer += chunk
                    while b'\n\n' in buffer:
                        idx = buffer.find(b'\n\n')
                        message = buffer[:idx + 2].decode('utf-8')
                        buffer = buffer[idx + 2:]

                        # 解析 SSE 事件
                        for line in message.strip().split('\n'):
                            if not line.startswith("data:"):
                                continue
                            line_data = line[5:].strip()
                            if line_data == "[DONE]" or not line_data:
                                continue

                            try:
                                event = json.loads(line_data)
                                event_type = event.get("type", "")

                                logger.debug(f"[Jiekou.sse] type={event_type}, data={event}")

                                if event_type == "error":
                                    # 处理错误事件，抛出 HTTPException
                                    error_text = event.get("errorText", "")
                                    logger.error(f"[Jiekou.error] {error_text}")
                                    try:
                                        error_detail = json.loads(error_text)
                                        code = error_detail.get("code", 500)
                                        message = error_detail.get("message", error_text)
                                        raise HTTPException(status_code=code, detail=message)
                                    except json.JSONDecodeError:
                                        raise HTTPException(status_code=500, detail=error_text)

                                elif event_type == "text-start":
                                    current_text_id = event.get("id")
                                    # 判断是否是 thinking 内容
                                    is_thinking = event.get("subtype", "") == "thinking"

                                elif event_type == "text-delta":
                                    delta = event.get("delta", "")
                                    if delta:
                                        if is_thinking:
                                            full_thinking += delta
                                            yield {"content": "", "thinking": delta, "tool_calls": []}
                                        else:
                                            full_content += delta
                                            yield {"content": delta, "thinking": "", "tool_calls": []}

                                elif event_type == "text-end":
                                    current_text_id = None
                                    is_thinking = False

                                elif event_type == "tool-input-start":
                                    # 工具调用开始，初始化缓冲区
                                    tool_id = event.get("toolCallId", "")
                                    tool_name = event.get("toolName", "")
                                    tool_input_buffers[tool_id] = {
                                        "name": tool_name,
                                        "arguments": ""
                                    }

                                elif event_type == "tool-input-delta":
                                    # 工具调用参数增量
                                    tool_id = event.get("toolCallId", "")
                                    delta = event.get("inputTextDelta", "")
                                    if tool_id in tool_input_buffers:
                                        tool_input_buffers[tool_id]["arguments"] += delta

                                elif event_type == "tool-input-available":
                                    # 工具调用参数完整可用
                                    tool_id = event.get("toolCallId", "")
                                    tool_name = event.get("toolName", "")
                                    tool_input = event.get("input", {})

                                    if tool_id in tool_input_buffers:
                                        arguments = tool_input_buffers[tool_id]["arguments"]
                                    else:
                                        arguments = json.dumps(tool_input, ensure_ascii=False) if isinstance(tool_input, dict) else str(tool_input)

                                    openai_tool_call = {
                                        "id": tool_id,
                                        "type": "function",
                                        "function": {
                                            "name": tool_name,
                                            "arguments": arguments
                                        }
                                    }
                                    yield {"content": "", "thinking": "", "tool_calls": [openai_tool_call]}

                                elif event_type == "tool-call":
                                    # 兼容旧格式工具调用
                                    tool_call = event.get("tool_call", {})
                                    if tool_call:
                                        openai_tool_call = self._convert_tool_call_to_openai(tool_call)
                                        yield {"content": "", "thinking": "", "tool_calls": [openai_tool_call]}

                                elif event_type == "tool-call-delta":
                                    # 兼容旧格式工具调用的增量更新
                                    tool_call_delta = event.get("tool_call", {})
                                    if tool_call_delta:
                                        openai_tool_call = self._convert_tool_call_to_openai(tool_call_delta)
                                        yield {"content": "", "thinking": "", "tool_calls": [openai_tool_call]}

                            except json.JSONDecodeError:
                                continue

                # 处理剩余 buffer
                if buffer:
                    decoded = buffer.decode('utf-8', errors='ignore')
                    if decoded.strip():
                        logger.debug(f"[Jiekou._do_stream_chat] remaining buffer: {decoded[:200]}")

        logger.info(f"[Jiekou._do_stream_chat] model={model_id}, content_len={len(full_content)}, thinking_len={len(full_thinking)}")

    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        """Jiekou 非流式聊天"""
        if not self.token:
            return self.build_openai_response("", model_id, "")

        full_content = ""
        full_thinking = ""
        full_tool_calls = []

        async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
            content = chunk.get("content", "")
            thinking = chunk.get("thinking", "")
            tool_calls = chunk.get("tool_calls", [])
            full_content += content
            full_thinking += thinking
            full_tool_calls.extend(tool_calls)

        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        return self.build_openai_response(
            completion_id, model_id, full_content,
            thinking=full_thinking,
            tool_calls=full_tool_calls if full_tool_calls else None
        )

    # ==================== 内部方法 ====================
    def _build_headers(self) -> dict:
        """构建请求 headers"""
        headers = dict(self.DEFAULT_HEADERS)
        headers['Cookie'] = f'token={self.token}'
        headers['Content-Type'] = 'application/json'
        return headers

    def _convert_messages(self, messages: list[dict]) -> list[dict]:
        """转换 OpenAI 消息格式为 Jiekou 格式"""
        jiekou_messages = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            # 处理多部分内容
            parts = []
            if isinstance(content, str):
                if content:
                    parts.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            text = item.get("text", "")
                            if text:
                                parts.append({"type": "text", "text": text})
                        elif item.get("type") == "image_url":
                            parts.append({"type": "image", "url": item.get("image_url", {}).get("url", "")})

            if parts:
                jiekou_messages.append({
                    "id": uuid.uuid4().hex[:16],
                    "role": role,
                    "parts": parts
                })

        return jiekou_messages

    def _convert_tools(self, tools: list[dict]) -> list[dict]:
        """转换 OpenAI tools 格式为 Jiekou 格式"""
        jiekou_tools = []
        for tool in tools:
            if tool.get("type") == "function":
                func = tool.get("function", {})
                jiekou_tools.append({
                    "name": func.get("name", ""),
                    "description": func.get("description", ""),
                    "parameters": func.get("parameters", {})
                })
        return jiekou_tools

    def _convert_tool_call_to_openai(self, tool_call: dict) -> dict:
        """转换 Jiekou tool_call 为 OpenAI 格式"""
        # OpenAI tool_calls 格式:
        # {
        #   "id": "call_xxx",
        #   "type": "function",
        #   "function": {
        #     "name": "xxx",
        #     "arguments": "{...}"
        #   }
        # }
        tool_id = tool_call.get("id", f"call_{uuid.uuid4().hex[:8]}")
        name = tool_call.get("name", "")
        arguments = tool_call.get("arguments", {})

        # arguments 可能是 dict 或 string
        if isinstance(arguments, dict):
            arguments_str = json.dumps(arguments, ensure_ascii=False)
        else:
            arguments_str = str(arguments)

        return {
            "id": tool_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": arguments_str
            }
        }


# 兼容旧导入
JiekouModel = JiekouProvider


async def main():
    model = JiekouModel(**{
          "username": "wj@yeah.net",
          "password": "wuxin@123",
          "proxy": None,
          "token": "G_JpoO8LLudhIklIpZMOp5eheXyosdgXeIiDMd8nW9iQg34dm2nYsXgFWSt4hh-CfaSqY3QvijsY934_ZbjFYQ=="
        })
    await model.check_auth()
    messages = [{"role": "user", "content": "你好，请用一句话介绍你自己"}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "calculate",
                "description": "执行数学计算",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": "数学表达式，如：2+3*4"
                        }
                    },
                    "required": ["expression"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气信息",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称"
                        },
                        "unit": {
                            "type": "string",
                            "enum": ["celsius", "fahrenheit"],
                            "description": "温度单位"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]
    print(json.dumps(model._convert_tools(tools), ensure_ascii=False, indent=4))
    # async for message in model.chat('gpt-5.4-pro', messages):
    #     logger.debug(message)

if __name__ == '__main__':
    asyncio.run(main())
