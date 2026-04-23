"""小米 AI Studio 模型提供商"""
import json
import uuid
from http.cookies import SimpleCookie

import aiohttp
from loguru import logger

from providers.base import BaseProvider
from auto_tool import AutoTool
from rd import JdbcClient
from tool_utils import check_tool_call_start


class XiaomiProvider(BaseProvider):
    """小米 AI Studio 模型提供商"""

    BASE_URL = "https://aistudio.xiaomimimo.com"
    PROVIDER_NAME = "xiaomi"

    # 各模型默认 max_completion_tokens（当 API 未返回 generation.maxTokens 时使用）
    MODEL_MAX_TOKENS = {
        "mimo-v2-flash": 65536,
        "mimo-v2.5-pro": 131072,
        "mimo-v2-pro": 131072,
        "mimo-v2.5": 32768,
        "mimo-v2-omni": 32768,
    }
    DEFAULT_MAX_TOKENS = 32768  # 不在列表里的模型默认值
    TTS_MAX_TOKENS = 8192  # tts 类模型默认值

    def _get_max_tokens(self, model_id: str) -> int:
        """根据模型获取默认 max_completion_tokens"""
        # 精确匹配
        if model_id in self.MODEL_MAX_TOKENS:
            return self.MODEL_MAX_TOKENS[model_id]
        # 前缀匹配（处理 model_id 可能带后缀的情况）
        for prefix, tokens in self.MODEL_MAX_TOKENS.items():
            if model_id.startswith(prefix):
                return tokens
        # 包含 -tts 的模型使用 8K
        if "-tts" in model_id:
            return self.TTS_MAX_TOKENS
        return self.DEFAULT_MAX_TOKENS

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
                models = []
                for m in resp['data']['modelConfigListNg']:
                    model_id = m["model"]
                    # 从 generation.maxTokens 获取最大输出 token
                    generation = m.get("generation", {})
                    max_tokens = generation.get("maxTokens")
                    # 如果 API 没返回，使用默认值表
                    if not max_tokens:
                        max_tokens = self._get_max_tokens(model_id)
                    models.append({
                        "id": model_id,
                        "name": m.get("name", model_id),
                        "max_tokens": max_tokens
                    })
                return models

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
        tool_names = [tool.get("function", {}).get("name", "") for tool in (tools or []) if tool.get("type") == "function"]
        request_msg_id = uuid.uuid4().hex

        logger.info(f"[Xiaomi.req] conv_id={conversation_id}, msg_id={request_msg_id}, model={model_id}, "
                    f"tools_count={len(tool_names)}, tool_names={tool_names[:20]}")
        logger.info(f"[Xiaomi._do_stream_chat] conv_id={conversation_id}, model={model_id}, "
                    f"tools_count={len(tools) if tools else 0}, msgs_count={len(messages)}, "
                    f"query_len={len(combined_content)}")

        max_tokens = kwargs.get('max_tokens') or self._get_max_tokens(model_id)
        data = {
            "msgId": request_msg_id,
            "conversationId": conversation_id,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": {
                "enableThinking": kwargs.get('thinking_enabled', False),
                "webSearchStatus": "disabled",
                "model": model_id,
                "max_completion_tokens": max_tokens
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
                    logger.warning(f"[Xiaomi._do_stream_chat] conv_id={conversation_id}, "
                                    f"error_code={error_data.get('code')}, msg={error_data.get('message', '')[:80]}")
                    continue
                except json.JSONDecodeError:
                    pass

            event_type, event_data = self.parse_sse_type(message)

            if event_type == "message":
                content = event_data.get("content", "")
                if not content:
                    continue

                if "<tool" in content or "<function=" in content or "</function>" in content or "</tool_call>" in content:
                    logger.info(f"[Xiaomi.tool_chunk] conv_id={conversation_id}, msg_id={request_msg_id}, preview={content[:220]!r}")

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

            elif event_type == "usage":
                # 小米返回 token usage 信息
                prompt_tokens = event_data.get("promptTokens", 0)
                completion_tokens = event_data.get("completionTokens", 0)
                total_tokens = event_data.get("totalTokens", 0)
                logger.debug(f"[Xiaomi.usage] conv_id={conversation_id}, prompt={prompt_tokens}, "
                             f"completion={completion_tokens}, total={total_tokens}")
                yield {
                    "content": "",
                    "thinking": "",
                    "tool_calls": [],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens
                    }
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

        logger.info(f"[Xiaomi._do_non_stream_chat] conv_id={conversation_id}, model={model_id}, "
                    f"tools_count={len(tools) if tools else 0}, msgs_count={len(messages)}")

        max_tokens = kwargs.get('max_tokens') or self._get_max_tokens(model_id)
        data = {
            "msgId": uuid.uuid4().hex,
            "conversationId": conversation_id,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": {
                "enableThinking": kwargs.get('thinking_enabled', False),
                "webSearchStatus": "disabled",
                "model": model_id,
                "max_completion_tokens": max_tokens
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
        logger.info(f"[Xiaomi._do_non_stream_chat] conv_id={conversation_id}, "
                    f"content_len={len(cleaned_content)}, tool_calls_count={len(parsed_tool_calls)}, "
                    f"tool_names={[tc['function']['name'] for tc in parsed_tool_calls]}")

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