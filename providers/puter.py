"""Puter AI 模型提供商"""
import asyncio
import json
import time
import uuid

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider, make_insecure_connector
from message_utils import generate_completion_id


class PuterProvider(BaseProvider):
    """Puter AI 模型提供商"""

    BASE_URL = "https://api.puter.com"
    PROVIDER_NAME = "puter"
    SUPPORTS_MULTI_MESSAGES = True

    DEFAULT_HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36',
        'Referer': 'https://puter.chat/',
        'Content-Type': 'text/plain;actually=json',
        'origin': 'https://puter.chat',
        'pragma': 'no-cache',
        'priority': 'u=1, i',
    }

    @classmethod
    def account_schema(cls) -> dict:
        # 运行时凭据是 token，__init__ 读同名 kwargs，无 password 兜底。
        # base 默认只声明 password，前端填不进 token → is_init 恒为 False。
        # 覆盖为真正消费的字段，字段名与 __init__ 逐字对齐。
        schema = super().account_schema()
        schema.update({
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "Puter AI",
            "add_guidance": "登录 puter.chat 后，从其请求的鉴权信息中复制 token 填入下方。",
        })
        schema["fields"] = [
            {
                "key": "token",
                "label": "Token",
                "type": "password",
                "secret": True,
                "required": True,
                "placeholder": "Puter auth token",
                "section": "基础信息",
            },
        ]
        return schema

    def __init__(self, username: str, password: str, proxy: str = None, token: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.token = token

    def is_init(self) -> bool:
        return self.token is not None

    async def init_auth(self, is_check: bool = False) -> bool:
        if is_check:
            return await self.check_auth()
        return self.token is not None

    async def check_auth(self) -> bool:
        return self.token is not None

    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        return 0

    async def fetch_upstream_model_list(self) -> list[dict]:
        if not self.token:
            return []

        url = f"{self.BASE_URL}/puterai/chat/models/details"
        async with self._make_session() as session:
            async with session.get(url, headers=self.DEFAULT_HEADERS, proxy=self.proxy) as response:
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=await response.text())

                resp = json.loads(await response.text())
                models = []
                for item in resp.get("models", []):
                    model_id = item.get("id")
                    if not model_id:
                        continue
                    models.append({
                        "id": model_id,
                        "name": model_id,
                        "owned_by": "puter",
                        "created": int(time.time()),
                        "object": "model",
                    })
                return models

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        data = self._build_chat_request(model_id, messages, True, **kwargs)
        url = f"{self.BASE_URL}/drivers/call"

        async with self._make_session() as session:
            await self.record_router_request_body(data, kwargs)
            async with session.post(url, headers=self.DEFAULT_HEADERS, data=json.dumps(data, ensure_ascii=False), proxy=self.proxy) as response:
                await self.record_response_headers(response.headers, kwargs)
                if response.status != 200:
                    text = await response.text()
                    await self.record_router_response_body(text, kwargs)
                    raise HTTPException(status_code=response.status, detail=text)

                # 连接成功，发送空信号
                yield {}

                buffer = ""
                async for chunk in response.content.iter_any():
                    text = chunk.decode('utf-8', errors='ignore')
                    await self.record_router_response_body(text, kwargs)
                    buffer += text
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        async for parsed in self._parse_stream_line(line):
                            yield parsed

                if buffer.strip():
                    async for parsed in self._parse_stream_line(buffer):
                        yield parsed

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        data = self._build_chat_request(model_id, messages, False, **kwargs)
        url = f"{self.BASE_URL}/drivers/call"

        async with self._make_session() as session:
            await self.record_router_request_body(data, kwargs)
            async with session.post(url, headers=self.DEFAULT_HEADERS, data=json.dumps(data, ensure_ascii=False), proxy=self.proxy) as response:
                await self.record_response_headers(response.headers, kwargs)
                if response.status != 200:
                    text = await response.text()
                    await self.record_router_response_body(text, kwargs)
                    raise HTTPException(status_code=response.status, detail=text)

                text = await response.text()
                await self.record_router_response_body(text, kwargs)
                resp = json.loads(text)

        result = resp.get("result", {})
        message = result.get("message", {})
        usage = result.get("usage") or message.get("usage") or resp.get("usage")
        content = message.get("content", "") or ""
        thinking = message.get("reasoning", "") or ""
        tool_calls = self._convert_tool_calls(message.get("tool_calls", []))

        cleaned_content, parsed_tool_calls = self.parse_tool_calls(content)
        if parsed_tool_calls:
            tool_calls.extend(parsed_tool_calls)

        response = self.build_openai_response(
            generate_completion_id(),
            model_id,
            cleaned_content,
            thinking=thinking,
            tool_calls=tool_calls or None,
        )
        if usage:
            response["usage"] = usage
        return response

    def _build_chat_request(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        args = {
            "messages": messages,
            "model": model_id,
            "stream": stream,
        }

        tools = kwargs.get("tools")
        if tools:
            args["tools"] = self._convert_tools(tools)

        if kwargs.get("auto_search"):
            args.setdefault("tools", []).append({"type": "web_search"})
        self.apply_common_payload_params(args, kwargs)

        return {
            "interface": "puter-chat-completion",
            "driver": "ai-chat",
            "test_mode": False,
            "method": "complete",
            "args": args,
            "auth_token": self.token,
        }

    async def _parse_stream_line(self, line: str):
        line = line.strip()
        if not line:
            return

        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            logger.debug(f"[Puter.stream] invalid line len={len(line)}")
            return

        event_type = event.get("type")
        if event.get("usage"):
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": event["usage"]}
        elif event_type == "usage":
            yield {"content": "", "thinking": "", "tool_calls": [], "usage": event.get("usage") or event}
        elif event_type == "reasoning":
            reasoning = event.get("reasoning", "")
            if reasoning:
                yield {"content": "", "thinking": reasoning, "tool_calls": []}
        elif event_type == "text":
            text = event.get("text", "")
            if text:
                yield {"content": text, "thinking": "", "tool_calls": []}
        elif event_type == "tool_use":
            yield {
                "content": "",
                "thinking": "",
                "tool_calls": [self._convert_tool_call(event)],
            }

    @staticmethod
    def _convert_tools(tools: list[dict]) -> list[dict]:
        puter_tools = []
        for tool in tools:
            if tool.get("type") == "function":
                puter_tools.append(tool)
            elif tool.get("type") == "web_search":
                puter_tools.append({"type": "web_search"})
        return puter_tools

    def _convert_tool_calls(self, tool_calls: list[dict]) -> list[dict]:
        return [self._convert_tool_call(tc) for tc in tool_calls]

    @staticmethod
    def _convert_tool_call(tool_call: dict) -> dict:
        arguments = tool_call.get("input", tool_call.get("arguments", {}))
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)

        return {
            "id": tool_call.get("id", f"call_{uuid.uuid4().hex[:8]}"),
            "type": "function",
            "function": {
                "name": tool_call.get("name", ""),
                "arguments": arguments or "{}",
            },
        }

    @staticmethod
    def _supports_web_search(model_detail: dict) -> bool:
        return any(alias in (model_detail.get("aliases") or []) for alias in ("web_search", "search"))

    async def generate_image(self, model_id: str, prompt: str, **kwargs) -> dict:
        data = {
            "interface": "puter-image-generation",
            "driver": "ai-image",
            "test_mode": False,
            "method": "generate",
            "args": {
                "model": model_id,
                "prompt": prompt,
            },
            "auth_token": self.token,
        }
        input_image = kwargs.get("input_image")
        if input_image:
            data["args"]["input_image"] = input_image
            data["args"]["input_image_mime_type"] = kwargs.get("input_image_mime_type", "image/png")

        result = await self._call_driver(data)
        return result if isinstance(result, dict) else {"data": [{"url": result}]}

    async def generate_video(self, model_id: str, prompt: str, **kwargs) -> dict:
        data = {
            "interface": "puter-video-generation",
            "driver": "ai-video",
            "test_mode": False,
            "method": "generate",
            "args": {
                "model": model_id,
                "prompt": prompt,
                "seconds": kwargs.get("seconds", 8),
                "size": kwargs.get("size", "1280x720"),
            },
            "auth_token": self.token,
        }
        return await self._call_driver(data)

    async def synthesize_speech(self, model_id: str, text: str, **kwargs):
        data = {
            "interface": "puter-tts",
            "driver": "openai-tts",
            "test_mode": False,
            "method": "synthesize",
            "args": {
                "text": text,
                "provider": kwargs.get("provider", "openai"),
                "model": model_id,
                "voice": kwargs.get("voice", "alloy"),
                "response_format": kwargs.get("response_format", "mp3"),
            },
            "auth_token": self.token,
        }
        if kwargs.get("instructions"):
            data["args"]["instructions"] = kwargs["instructions"]
        return await self._call_driver(data)

    async def generate_speech(self, model_id: str, text: str, **kwargs) -> dict:
        result = await self.synthesize_speech(
            model_id,
            text,
            voice=kwargs.get("voice", "alloy"),
            response_format=kwargs.get("response_format", "mp3"),
            provider=kwargs.get("provider", "openai"),
            instructions=kwargs.get("instructions"),
        )
        if isinstance(result, dict):
            return result
        if isinstance(result, (bytes, bytearray)):
            import base64
            return {
                "audio": base64.b64encode(result).decode("ascii"),
                "content_type": f"audio/{kwargs.get('response_format', 'mp3')}",
            }
        return {"data": [{"url": result}]}

    async def _call_driver(self, data: dict, **kwargs):
        url = f"{self.BASE_URL}/drivers/call"
        async with self._make_session() as session:
            await self.record_router_request_body(data, kwargs)
            await self.record_router_request_path(url, kwargs)
            async with session.post(url, headers=self.DEFAULT_HEADERS, data=json.dumps(data, ensure_ascii=False), proxy=self.proxy) as response:
                await self.record_response_headers(response.headers, kwargs)
                if response.status != 200:
                    text = await response.text()
                    await self.record_router_response_body(text, kwargs)
                    raise HTTPException(status_code=response.status, detail=text)
                content_type = response.headers.get("Content-Type", "")
                if "application/json" in content_type or "json" in content_type:
                    return json.loads(await response.text())
                return await response.read()


PuterModel = PuterProvider


