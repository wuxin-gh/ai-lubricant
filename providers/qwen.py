"""通义千问模型提供商"""
import datetime
import hashlib
import json
import uuid

import aiohttp
from loguru import logger

from providers.base import BaseProvider


class QwenProvider(BaseProvider):
    """通义千问模型提供商"""

    BASE_URL = "https://chat.qwen.ai"
    PROVIDER_NAME = "qwen"

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        'Source': 'web',
        'Version': '0.2.27'
    }

    def __init__(self, username: str, password: str, proxy: str = None):
        super().__init__(username, password, proxy)
        self.token = None
        self._hashed_password = hashlib.sha256(password.encode('utf-8')).hexdigest()

    # ==================== 认证相关 ====================
    async def init_auth(self) -> bool:
        """登录获取 token"""
        if self.token is not None:
            return True

        url = f"{self.BASE_URL}/api/v2/auths/signin"
        data = {
            "email": self.username,
            "password": self._hashed_password
        }
        headers = {
            'Origin': self.BASE_URL,
            "Content-Type": "application/json",
            'User-Agent': self.DEFAULT_HEADERS['User-Agent'],
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=data, headers=headers,
                                        proxy=self.proxy) as response:
                    resp_text = await response.text()
                    logger.debug(f"Qwen login response: {resp_text}")
                    self.token = response.cookies.get('token').value
                    return True
        except Exception as e:
            logger.error(f"Qwen 登录失败: {e}")
            return False

    async def check_auth(self) -> bool:
        """检查认证状态"""
        return self.token is not None

    # ==================== 模型列表 ====================
    async def fetch_model_list(self) -> list[dict]:
        """获取模型列表"""
        await self.init_auth()

        url = f"{self.BASE_URL}/api/models"
        headers = self._build_auth_headers()

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                return [{"id": m["id"], "name": m.get("name", m["id"])} for m in resp['data']]

    # ==================== 聊天接口 ====================
    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ):
        """Qwen 流式聊天"""
        await self.init_auth()

        tools = kwargs.get('tools')
        temperature = kwargs.get('temperature', 0.7)

        # Qwen 特有参数
        feature_config = {
            "thinking_enabled": kwargs.get('thinking_enabled', False),
            "output_schema": "phase",
            "research_mode": kwargs.get('research_mode', "normal"),
            "auto_thinking": kwargs.get('auto_thinking', False),
            "thinking_mode": kwargs.get('thinking_mode', "Disabled"),
            "thinking_format": kwargs.get('thinking_format', "summary"),
            "auto_search": kwargs.get('auto_search', False)
        }

        # 创建对话
        chat_id = await self._create_chat(model_id)

        # 准备消息
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        request_messages = [{
            "role": "user",
            "content": combined_content,
            "chat_type": "t2t",
            "feature_config": feature_config
        }]

        data = {
            "chat_id": chat_id,
            "model": model_id,
            "messages": request_messages,
            "stream": True,
            "temperature": temperature,
            "incremental_output": True,
        }

        url = f"{self.BASE_URL}/api/v2/chat/completions"
        headers = self._build_auth_headers()
        params = {'chat_id': chat_id}

        async for message in self.send_sse_request(
            "POST", url, headers,
            params=params, data=json.dumps(data)
        ):
            content, thinking, tool_calls = self.parse_sse_data(message)
            if content or thinking or tool_calls:
                yield {
                    "content": content,
                    "thinking": thinking,
                    "tool_calls": tool_calls
                }

    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        """Qwen 非流式聊天"""
        await self.init_auth()

        tools = kwargs.get('tools')
        temperature = kwargs.get('temperature', 0.7)

        feature_config = {
            "thinking_enabled": kwargs.get('thinking_enabled', False),
            "output_schema": "phase",
            "research_mode": kwargs.get('research_mode', "normal"),
            "auto_thinking": kwargs.get('auto_thinking', False),
            "thinking_mode": kwargs.get('thinking_mode', "Disabled"),
            "thinking_format": kwargs.get('thinking_format', "summary"),
            "auto_search": kwargs.get('auto_search', False)
        }

        chat_id = await self._create_chat(model_id)
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        request_messages = [{
            "role": "user",
            "content": combined_content,
            "chat_type": "t2t",
            "feature_config": feature_config
        }]

        data = {
            "chat_id": chat_id,
            "model": model_id,
            "messages": request_messages,
            "stream": True,
            "temperature": temperature,
            "incremental_output": True,
        }

        url = f"{self.BASE_URL}/api/v2/chat/completions"
        headers = self._build_auth_headers()
        params = {'chat_id': chat_id}

        full_content = ""
        full_thinking = ""
        full_tool_calls = []

        async for message in self.send_sse_request(
            "POST", url, headers,
            params=params, data=json.dumps(data)
        ):
            content, thinking, tool_calls = self.parse_sse_data(message)
            full_content += content
            full_thinking += thinking
            full_tool_calls.extend(tool_calls)

        # 解析工具调用
        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)
        all_tool_calls = full_tool_calls + parsed_tool_calls

        completion_id = generate_completion_id()
        return self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=all_tool_calls if all_tool_calls else None
        )

    # ==================== 内部方法 ====================
    def _build_auth_headers(self) -> dict:
        """构建认证 headers"""
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
            'Cookie': f"token={self.token}",
            'User-Agent': self.DEFAULT_HEADERS['User-Agent'],
            'Source': 'web',
            'Version': '0.2.27',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }

    async def _create_chat(self, model_id: str) -> str:
        """创建新对话"""
        url = f"{self.BASE_URL}/api/v2/chats/new"
        headers = self._build_auth_headers()

        data = {
            "title": "新建对话",
            "models": [model_id],
            "chat_mode": "normal",
            "chat_type": "t2t",
        }

        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=json.dumps(data), headers=headers,
                                    proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                return resp['data']['id']


# 兼容旧导入
Qwen = QwenProvider


from message_utils import generate_completion_id