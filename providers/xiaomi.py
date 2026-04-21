"""小米 AI Studio 模型提供商"""
import json
import uuid
from http.cookies import SimpleCookie

import aiohttp
from loguru import logger

from providers.base import BaseProvider
from auto_tool import AutoTool
from rd import JdbcClient


class XiaomiProvider(BaseProvider):
    """小米 AI Studio 模型提供商"""

    BASE_URL = "https://aistudio.xiaomimimo.com"
    PROVIDER_NAME = "xiaomi"

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        'X-Timezone': 'Asia/Shanghai',
        'Referer': 'https://aistudio.xiaomimimo.com/',
        'Origin': 'https://aistudio.xiaomimimo.com/',
    }

    def __init__(self, username: str, password: str, proxy: str = None):
        super().__init__(username, password, proxy)
        self.cookies = None
        self.xiaomichatbot_ph = None
        self._cookie_key = f"xiaomi:aistudio:{username}"

    # ==================== 认证相关 ====================
    async def init_auth(self) -> bool:
        """初始化 cookies"""
        if self.cookies is not None:
            return True

        # await JdbcClient.ping()
        cached_cookies = await JdbcClient.redis.get(self._cookie_key)

        if cached_cookies is None:
            # 通过自动化工具获取 cookies
            self.cookies = await AutoTool.get_aistudio_cookies(self.username, self.password)
        else:
            self.cookies = cached_cookies

        await JdbcClient.redis.set(self._cookie_key, self.cookies)

        # 解析 cookie 获取 token
        cookie = SimpleCookie()
        cookie.load(self.cookies)
        cookie_dict = {k: v.value for k, v in cookie.items()}
        self.xiaomichatbot_ph = cookie_dict['xiaomichatbot_ph'].replace('"', '')

        return True

    async def check_auth(self) -> bool:
        """检查认证状态"""
        return self.cookies is not None

    # ==================== 模型列表 ====================
    async def fetch_model_list(self) -> list[dict]:
        """获取模型列表"""
        await self.init_auth()

        url = f"{self.BASE_URL}/open-apis/bot/config"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph}
        headers = self._build_headers()

        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, headers=headers,
                                   proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                return [
                    {"id": m["model"], "name": m.get("name", m["model"])}
                    for m in resp['data']['modelConfigListNg']
                ]

    # ==================== 聊天接口 ====================
    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ):
        """小米流式聊天"""
        await self.init_auth()

        tools = kwargs.get('tools')

        # 创建对话
        conversation_id = await self._create_conversation()

        # 准备消息
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        data = {
            "msgId": uuid.uuid4().hex,
            "conversationId": conversation_id,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": {
                "enableThinking": kwargs.get('thinking_enabled', False),
                "webSearchStatus": "disabled",
                "model": model_id
            },
            "multiMedias": []
        }

        url = f"{self.BASE_URL}/open-apis/bot/chat"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph}
        headers = self._build_stream_headers()

        async for message in self.send_sse_request(
            "POST", url, headers, params=params, data=json.dumps(data)
        ):
            # 检测非 SSE 格式错误响应
            if message.strip().startswith("{"):
                try:
                    error_data = json.loads(message.strip())
                    logger.warning(f"Xiaomi error response: code={error_data.get('code')}, msg={error_data.get('message', '')[:100]}")
                    continue
                except json.JSONDecodeError:
                    pass

            event_type, event_data = self.parse_sse_type(message)

            if event_type == "message":
                content = event_data.get("content", "")
                if not content:
                    continue

                # 思考内容以 \u0000 开头
                if "\u0000" in content:
                    thinking_content = content.replace("\u0000", "")
                    if thinking_content:
                        yield {
                            "thinking": thinking_content,
                            "content": "",
                            "tool_calls": []
                        }
                else:
                    yield {
                        "content": content,
                        "thinking": "",
                        "tool_calls": []
                    }

        # 完成对话
        await self._finish_conversation(conversation_id, combined_content)

    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        """小米非流式聊天"""
        await self.init_auth()

        tools = kwargs.get('tools')

        conversation_id = await self._create_conversation()
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        data = {
            "msgId": uuid.uuid4().hex,
            "conversationId": conversation_id,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": {
                "enableThinking": kwargs.get('thinking_enabled', False),
                "webSearchStatus": "disabled",
                "model": model_id
            },
            "multiMedias": []
        }

        url = f"{self.BASE_URL}/open-apis/bot/chat"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph}
        headers = self._build_stream_headers()

        full_content = ""
        full_thinking = ""

        async for message in self.send_sse_request(
            "POST", url, headers, params=params, data=json.dumps(data)
        ):
            # 检测非 SSE 格式错误响应
            if message.strip().startswith("{"):
                try:
                    error_data = json.loads(message.strip())
                    logger.warning(f"Xiaomi error response: code={error_data.get('code')}, msg={error_data.get('message', '')[:100]}")
                    continue
                except json.JSONDecodeError:
                    pass

            event_type, event_data = self.parse_sse_type(message)

            if event_type == "message":
                content = event_data.get("content", "")
                if content:
                    if "\u0000" in content:
                        full_thinking += content.replace("\u0000", "")
                    else:
                        full_content += content

        await self._finish_conversation(conversation_id, combined_content)

        # 解析工具调用
        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)

        completion_id = generate_completion_id()
        return self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=parsed_tool_calls if parsed_tool_calls else None
        )

    # ==================== 内部方法 ====================
    def _build_headers(self) -> dict:
        """构建普通请求 headers"""
        headers = dict(self.DEFAULT_HEADERS)
        headers['Cookie'] = self.cookies
        return headers

    def _build_stream_headers(self) -> dict:
        """构建流式请求 headers"""
        headers = dict(self.DEFAULT_HEADERS)
        headers['Cookie'] = self.cookies
        headers['Content-Type'] = 'application/json'
        return headers

    async def _create_conversation(self) -> str:
        """创建新对话"""
        conversation_id = uuid.uuid4().hex
        data = {
            "conversationId": conversation_id,
            "title": "新对话",
            "type": "chat"
        }

        url = f"{self.BASE_URL}/open-apis/chat/conversation/save"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph}
        headers = self._build_headers()

        async with aiohttp.ClientSession() as session:
            async with session.post(url, params=params, json=data, headers=headers,
                                    proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                assert resp['code'] == 0, resp

        return conversation_id

    async def _finish_conversation(self, conversation_id: str, content: str):
        """完成对话"""
        data = {
            "conversationId": conversation_id,
            "content": content
        }

        url = f"{self.BASE_URL}/open-apis/chat/conversation/genTitle"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph}
        headers = self._build_headers()

        async with aiohttp.ClientSession() as session:
            async with session.post(url, params=params, json=data, headers=headers,
                                    proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                assert resp['code'] == 0, resp


# 兼容旧导入
XiaoMiModel = XiaomiProvider


from message_utils import generate_completion_id