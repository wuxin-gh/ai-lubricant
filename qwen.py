import asyncio
import hashlib
import json

import aiohttp
import re
import uuid
import datetime

from loguru import logger


user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


class Qwen:

    BASE_URL = "https://chat.qwen.ai"
    API_SIGNUP = f"{BASE_URL}/api/v1/auths/signup"
    API_SIGNIN = f"{BASE_URL}/api/v2/auths/signin"
    API_AUTHORIZE = f"{BASE_URL}/api/v2/oauth2/authorize"

    # --- 默认配置 ---
    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        'Source': 'web',
        'Version': '0.2.27'
    }

    def __init__(self, username, password, proxy=None):
        self.proxy = proxy
        self.username = username
        self.token = None
        self.password = hashlib.sha256(password.encode('utf-8')).hexdigest()

    def _get_dynamic_headers(self, referer_mode=None):
        """生成包含动态字段的 Header"""
        headers = {
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        if referer_mode:
            headers['Referer'] = f"{self.BASE_URL}/auth?mode={referer_mode}"
        return headers

    async def sign_in(self):
        data = {
            "email": self.username,
            "password": self.password
        }
        headers = {
            'Origin': self.BASE_URL,
            "Content-Type": "application/json",
            'User-Agent': user_agent,
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(self.API_SIGNIN, json=data, headers=headers, proxy=self.proxy) as r:
                logger.debug(await r.text())
                resp = json.loads(await r.text())
                self.token = r.cookies.get('token').value

    async def send_request(self, method, path, is_json=True, **kwargs) -> dict:
        if self.token is None:
            await self.sign_in()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            'Cookie': f"token={self.token}",
            'User-Agent': user_agent,
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        headers.update(kwargs.pop('headers', {}))
        kwargs.pop('chunked', False)
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.BASE_URL + path, headers=headers, **kwargs, proxy=self.proxy) as r:
                return json.loads(await r.text())

    async def send_chunk_request(self, method, path, **kwargs):
        if self.token is None:
            await self.sign_in()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            'Cookie': f"token={self.token}",
            'User-Agent': user_agent,
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }
        headers.update(kwargs.pop('headers', {}))
        kwargs.pop('chunked', True)
        buffer = b''
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.BASE_URL + path, headers=headers, **kwargs, chunked=True,
                                       proxy=self.proxy) as r:
                async for chunk in r.content.iter_any():
                    buffer += chunk
                    # 按 SSE 事件边界 (\n\n) 分割，确保完整事件
                    while b'\n\n' in buffer:
                        idx = buffer.find(b'\n\n')
                        event_bytes = buffer[:idx + 2]
                        buffer = buffer[idx + 2:]
                        yield event_bytes.decode('utf-8')
                # 处理剩余数据（流结束时）
                if buffer:
                    decoded = buffer.decode('utf-8', errors='ignore')
                    if decoded.strip():
                        yield decoded

    async def get_model_list(self):
        """
        查询模型列表
        :return:
        [
            {
              "id": "qwen3.6-plus",
              "name": "Qwen3.6-Plus",
              "object": "model",
              "owned_by": "qwen",
              "info": {
                "id": "qwen3.6-plus",
                "user_id": "4a8cd1c0-a7f6-4cfa-b5dd-d6bdab408271",
                "base_model_id": null,
                "name": "Qwen3.6-Plus",
                "meta": {
                  "profile_image_url": "/static/favicon.png",
                  "description": "Qwen3.6-Plus is the latest large model in the Qwen3.6 series, integrating state-of-the-art text and multimodal processing capabilities. It can autonomously invoke tools during everyday conversations and excels in webdev, artifacts, complex reasoning, role-playing, creative writing, visual reasoning, OCR, and spatial understanding.",
                  "capabilities": {
                    "vision": true,
                    "document": true,
                    "video": true,
                    "audio": true,
                    "thinking": true,
                    "search": true
                  },
                  "short_description": "The latest large language model in the Qwen3.6 series, supporting text and multimodal tasks.",
                  "max_context_length": 1000000,
                  "max_summary_generation_length": 65536,
                  "abilities": {
                    "vision": 1,
                    "document": 1,
                    "video": 1,
                    "audio": 1,
                    "mcp": 1,
                    "thinking": 3,
                    "parse_url": 2
                  },
                  "auto_thinking": true,
                  "auto_search": true,
                  "thinking_format": "summary",
                  "chat_type": [
                    "t2t",
                    "t2v",
                    "t2i",
                    "image_edit",
                    "search",
                    "artifacts",
                    "web_dev",
                    "deep_research",
                    "travel",
                    "learn",
                    "slides"
                  ],
                  "mcp": [
                    "image-generation",
                    "code-interpreter",
                    "amap",
                    "fire-crawl"
                  ],
                  "modality": [
                    "text",
                    "image",
                    "video"
                  ],
                  "think_skip": {
                    "enable": true
                  }
                },
                "access_control": null,
                "is_active": true,
                "is_visitor_active": true,
                "updated_at": 1732711466,
                "created_at": 1732711466
              },
              "preset": true,
              "action_ids": []
            }
        ]
        """
        resp = await self.send_request("GET", "/api/models")
        return resp['data']

    async def get_new_chat(self, model_id):
        data = {
            "title": "新建对话",
            "models": [
                model_id
            ],
            "chat_mode": "normal",
            "chat_type": "t2t",
        }
        resp = await self.send_request("POST", "/api/v2/chats/new", data=json.dumps(data))
        return resp['data']['id']

    def _convert_tools_to_qwen_format(self, tools: list[dict]) -> list[dict]:
        """
        将 OpenAI 格式的 tools 转换为 Qwen 格式。
        OpenAI 格式:
        [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather info",
                    "parameters": {...}
                }
            }
        ]
        Qwen 格式 (推测):
        [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather info",
                    "parameters": {...}
                }
            }
        ]
        """
        if not tools:
            return None

        qwen_tools = []
        for tool in tools:
            if tool.get("type") == "function":
                func = tool.get("function", {})
                qwen_tools.append({
                    "type": "function",
                    "function": {
                        "name": func.get("name"),
                        "description": func.get("description", ""),
                        "parameters": func.get("parameters", {})
                    }
                })
        return qwen_tools if qwen_tools else None

    def _combine_messages(self, messages: list[dict]) -> str:
        """
        将多轮对话消息拼接成一条完整的对话上下文。
        格式：
        [用户]: xxx
        [助手]: xxx
        [用户]: xxx
        ...
        """
        if not messages:
            return ""

        # 如果只有一条用户消息，直接返回
        if len(messages) == 1 and messages[0].get("role") == "user":
            return messages[0].get("content", "")

        # 拼接多轮对话
        parts = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")

            # 跳过空内容
            if not content:
                continue

            # 处理工具调用消息
            if role == "assistant" and msg.get("tool_calls"):
                tool_calls_str = []
                for tc in msg["tool_calls"]:
                    func = tc.get("function", {})
                    tool_calls_str.append(f"{func.get('name', '')}({func.get('arguments', '')})")
                content = f"[工具调用: {', '.join(tool_calls_str)}]"

            if role == "tool":
                tool_name = msg.get("name", "unknown")
                content = f"[工具结果({tool_name}): {content}]"

            role_name = {"user": "用户", "assistant": "助手", "system": "系统", "tool": "工具"}.get(role, role)
            parts.append(f"[{role_name}]: {content}")

        return "\n\n".join(parts)

    async def send_message(self, model_id, messages: list[dict], stream=True, **kwargs):
        """
        发送消息。

        参数:
            model_id: 模型ID
            messages: 消息列表（客户端传入完整的对话历史）
            stream: 是否流式输出
            tools: OpenAI 格式的工具列表（可选）

        feature_config 参数（可选）:
            thinking_enabled, auto_thinking, thinking_mode, thinking_format, auto_search, research_mode

        多轮对话处理:
            将所有历史消息拼接成一条完整的对话上下文发送给 Qwen
        """
        tools = kwargs.pop('tools', None)

        # 每次请求创建新的 chat_id（无状态设计）
        chat_id = await self.get_new_chat(model_id)

        # 从 kwargs 获取 feature_config，如果没有则使用默认值
        feature_config = kwargs.pop('feature_config', {
            "thinking_enabled": False,
            "output_schema": "phase",
            "research_mode": "normal",
            "auto_thinking": False,
            "thinking_mode": "Disabled",
            "thinking_format": "summary",
            "auto_search": False
        })

        # 拼接多轮对话为一条消息
        combined_content = self._combine_messages(messages)

        # 构建单条用户消息
        processed_messages = [{
            "role": "user",
            "content": combined_content,
            "chat_type": "t2t",
            "feature_config": feature_config
        }]

        data = {
            "chat_id": chat_id,
            "model": model_id,
            "messages": processed_messages,
            "stream": True,
        }

        # 添加 tools 支持
        if tools:
            qwen_tools = self._convert_tools_to_qwen_format(tools)
            if qwen_tools:
                data["tools"] = qwen_tools

        kwargs.setdefault('temperature', 0.7)
        kwargs.setdefault('incremental_output', True)
        data.update(kwargs)
        params = {'chat_id': chat_id}

        if stream:
            async for message in self.send_chunk_request("POST", "/api/v2/chat/completions", params=params, data=json.dumps(data)):
                yield message
        else:
            full_content = ""
            full_thinking = ""
            full_tool_calls = []
            async for message in self.send_chunk_request("POST", "/api/v2/chat/completions", params=params, data=json.dumps(data)):
                # 处理多行 SSE 数据
                for line in message.strip().split('\n'):
                    if not line.startswith("data:"):
                        continue
                    line_data = line[5:].strip()
                    if line_data == "[DONE]" or not line_data:
                        continue
                    try:
                        event = json.loads(line_data)
                        logger.debug(event)

                        # 提取思考内容
                        if "data" in event and isinstance(event["data"], dict):
                            d = event["data"]
                            if "thinking" in d and d["thinking"]:
                                full_thinking += d["thinking"]
                            if "reasoning_content" in d and d["reasoning_content"]:
                                full_thinking += d["reasoning_content"]
                            if "text" in d and d["text"]:
                                full_content += d["text"]
                            if "tool_calls" in d and d["tool_calls"]:
                                full_tool_calls.extend(d["tool_calls"])

                        # 提取普通内容
                        if "choices" in event:
                            for choice in event["choices"]:
                                delta = choice.get("delta", {})
                                if "content" in delta and delta["content"]:
                                    full_content += delta["content"]
                                if "tool_calls" in delta and delta["tool_calls"]:
                                    full_tool_calls.extend(delta["tool_calls"])
                    except json.JSONDecodeError:
                        continue

            result = {"content": full_content, "thinking": full_thinking}
            if full_tool_calls:
                result["tool_calls"] = full_tool_calls
            yield result


async def main():
    qwen = Qwen('wuxin@comic.xin', 'wuxin@123')
    async for i in qwen.send_message("qwen3.6-plus", [{'role': 'user', 'content': '你是谁'}]):
        print(i)


if __name__ == "__main__":
    asyncio.run(main())
