"""Jiekou AI 模型提供商"""
import asyncio
import json
import time
import uuid

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider, make_insecure_connector

user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36'


class JiekouProvider(BaseProvider):
    """Jiekou AI 模型提供商"""

    # jiekou.ai 需要走代理访问，这里用 proxy.comic.xin 作为前置反代，
    # 逻辑上与 https://jiekou.ai 等价：同一个上游、同样用 Cookie(token=<token>) 鉴权。
    BASE_URL = "https://proxy.comic.xin/https://jiekou.ai"
    API_URL = "https://api-server.highwayapi.ai"
    PROVIDER_NAME = "jiekou"

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        'Origin': 'https://jiekou.ai',
        'Referer': 'https://jiekou.ai/zh/models-console/llm-playground',
    }

    def __init__(self, username: str, password: str, proxy: str = None, token: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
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
                'Referer': self.DEFAULT_HEADERS['Referer'],
            }

            url = f"{self.API_URL}/v1/user/info"

            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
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
    async def fetch_upstream_model_list(self) -> list[dict]:
        """获取模型列表"""
        if not self.token:
            return []

        headers = {
            'Authorization': f'Bearer {self.token}',
            'Referer': self.DEFAULT_HEADERS['Referer'],
        }

        url = f"{self.API_URL}/v1/free-trial/models"

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                models = []
                # 返回上游全部模型，不用实时配额（hasQuota）过滤——配额是运行时可用性，
                # 会随 quotaResetAt 恢复，交给限流层判断；否则配额一用完模型就从列表消失。
                for m in resp.get("models", []):
                    model_id = m.get("modelId")
                    if not model_id:
                        continue
                    models.append({
                        "id": model_id,
                        "name": model_id,
                        "owned_by": "jiekou",
                        "created": int(time.time()),
                        "object": "model",
                        "has_quota": m.get("hasQuota"),
                        "rpm_limit": m.get("rpmLimit"),
                        "quota_reset_at": m.get("quotaResetAt"),
                    })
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
            "system_content": next((m.get("content", "") for m in messages if m.get("role") == "system"), "做一个乐于助人的助手"),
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

        url = f"{self.BASE_URL}/api/free-trial/chat"
        headers = self._build_headers()

        full_content = ""
        full_thinking = ""
        current_text_id = None
        is_thinking = False
        tool_input_buffers = {}  # toolCallId -> 累积的 arguments 字符串

        # 使用 aiohttp 直接发送请求，检查状态码
        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            await self.record_router_request_headers(headers, kwargs)
            await self.record_router_request_body(data, kwargs)
            await self.record_router_request_path(url, kwargs)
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
                    raise HTTPException(status_code=response.status, detail=error_text[:500])
                    return

                # 连接成功，发送空信号
                yield {}

                # 读取 SSE 流
                buffer = b''
                async for chunk in response.content.iter_any():
                    await self.record_router_response_body(chunk.decode('utf-8', errors='ignore'), kwargs)
                    buffer += chunk
                    # 上游/前置反代可能用 CRLF（\r\n\r\n）或裸 CR 分隔 SSE 事件，字节里
                    # 都不含 \n\n，先按 SSE 规范把 \r\n 和单独的 \r 归一化成 \n，否则
                    # b'\n\n' 永远切不开、事件全卡在 buffer 里被丢弃，整轮零输出 →
                    # 主链路判零 completion / 空流。归一化是幂等的。
                    buffer = buffer.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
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
                                        "arguments": "",
                                        "emitted": False,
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

                                    buffered = tool_input_buffers.get(tool_id)
                                    # 优先用累积的 delta；delta 为空则回退到本事件的完整 input，
                                    # 避免上游把参数只放在 tool-input-available 里时 yield 出空 arguments。
                                    arguments = (buffered or {}).get("arguments") or ""
                                    if not arguments:
                                        arguments = json.dumps(tool_input, ensure_ascii=False) if isinstance(tool_input, dict) else str(tool_input)
                                    tool_name = tool_name or (buffered or {}).get("name", "")

                                    if buffered is not None:
                                        buffered["emitted"] = True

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
                        logger.debug(f"[Jiekou._do_stream_chat] remaining buffer len={len(decoded)}")

        # 兜底 flush：上游若只发了 tool-input-start / tool-input-delta 就结束（缺失
        # tool-input-available，或被前置反代截断终止事件），累积的工具调用仍要发出，
        # 否则整轮无任何输出 → 主链路判零 completion / 空流并重试失败。
        for tool_id, buffered in tool_input_buffers.items():
            if buffered.get("emitted"):
                continue
            arguments = buffered.get("arguments") or ""
            openai_tool_call = {
                "id": tool_id,
                "type": "function",
                "function": {
                    "name": buffered.get("name", ""),
                    "arguments": arguments,
                }
            }
            logger.info(f"[Jiekou._do_stream_chat] flush 未完成工具调用 tool_id={tool_id}, name={buffered.get('name')}, args_len={len(arguments)}")
            yield {"content": "", "thinking": "", "tool_calls": [openai_tool_call]}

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
        """构建请求 headers。

        聊天接口走 jiekou.ai 域名，鉴权用 Cookie（token=<token>），
        与走 Authorization: Bearer 的 highwayapi.ai 接口（模型列表/认证）不同。
        """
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

            if role == "system":
                continue
            if role == "tool":
                role = "user"
                tool_name = msg.get("name") or "tool"
                content = f"工具 {tool_name} 返回：\n{self._message_content_to_text(content)}"
            elif role not in ("user", "assistant"):
                role = "user"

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
                        elif item.get("type") in ("tool_result", "function_result"):
                            text = self._message_content_to_text(item.get("content", ""))
                            if text:
                                parts.append({"type": "text", "text": text})
            else:
                text = self._message_content_to_text(content)
                if text:
                    parts.append({"type": "text", "text": text})

            if parts:
                jiekou_messages.append({
                    "id": uuid.uuid4().hex[:16],
                    "role": role,
                    "parts": parts
                })

        return jiekou_messages

    @staticmethod
    def _message_content_to_text(content) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        texts.append(str(item.get("text", "")))
                    elif "content" in item:
                        texts.append(JiekouProvider._message_content_to_text(item.get("content")))
                    else:
                        texts.append(json.dumps(item, ensure_ascii=False))
                else:
                    texts.append(str(item))
            return "\n".join(t for t in texts if t)
        if isinstance(content, dict):
            return json.dumps(content, ensure_ascii=False)
        return str(content)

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


