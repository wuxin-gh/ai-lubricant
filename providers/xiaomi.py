"""小米 AI Studio 模型提供商"""
import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta
from http.cookies import SimpleCookie

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider, make_insecure_connector
from auto_tool import AutoTool
from rd import JdbcClient


class XiaomiProvider(BaseProvider):
    """小米 AI Studio 模型提供商"""

    BASE_URL = "https://aistudio.xiaomimimo.com"
    PROVIDER_NAME = "xiaomi"
    NEEDS_STREAM_TOOL_FALLBACK = True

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
        model_id = self._upstream_model_id(model_id)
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

    @staticmethod
    def _upstream_model_id(model_id: str) -> str:
        return model_id[:-4] if model_id.endswith("-web") else model_id

    @staticmethod
    def _web_search_enabled(model_id: str, kwargs: dict) -> bool:
        return model_id.endswith("-web") or kwargs.get('auto_search') is True

    def _build_model_config(self, model_id: str, kwargs: dict) -> dict:
        upstream_model_id = self._upstream_model_id(model_id)
        config = {
            "enableThinking": kwargs.get('thinking_enabled', False),
            "webSearchStatus": "enabled" if self._web_search_enabled(model_id, kwargs) else "disabled",
            "model": upstream_model_id,
        }
        if kwargs.get('temperature') is not None:
            config["temperature"] = kwargs['temperature']
        if kwargs.get('top_p') is not None:
            config["topP"] = kwargs['top_p']
        return config

    @staticmethod
    def _raise_sse_error(event_data: dict, conversation_id: str):
        content = event_data.get("content") or event_data.get("message") or event_data.get("error") or json.dumps(event_data, ensure_ascii=False)
        logger.warning(f"[Xiaomi.error] conv_id={conversation_id}, content={content[:200]!r}")
        raise HTTPException(status_code=400, detail=content)

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        'X-Timezone': 'Asia/Shanghai',
        'Referer': 'https://aistudio.xiaomimimo.com/',
        'Origin': 'https://aistudio.xiaomimimo.com/',
    }

    def __init__(self, username: str, password: str, proxy: str = None, cookies=None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.cookies = cookies
        self.xiaomichatbot_ph = None
        if self.cookies is not None:
            cookie = SimpleCookie()
            cookie.load(self.cookies)
            cookie_value = cookie.get('xiaomichatbot_ph')
            if cookie_value is not None:
                self.xiaomichatbot_ph = cookie_value.value.replace('"', '')
        self._cookie_key = f"xiaomi:aistudio:{username}"

    def is_init(self):
        return bool(self.cookies and self.xiaomichatbot_ph)

    # ==================== 认证相关 ====================
    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证"""
        if self.cookies is None:
            self.cookies = await AutoTool.get_aistudio_cookies(self.username, self.password)
            if self.cookies:
                cookie = SimpleCookie()
                cookie.load(self.cookies)
                cookie_value = cookie.get('xiaomichatbot_ph')
                if cookie_value is not None:
                    self.xiaomichatbot_ph = cookie_value.value.replace('"', '')
                await self._save_cookies_to_db()

        return await self.check_auth()

    async def _save_cookies_to_db(self):
        try:
            from config import CONFIG_STORE
            provider_cfg = await CONFIG_STORE.read_provider_async("xiaomi")
            for acc in provider_cfg.get("accounts", []):
                if acc.get("username") == self.username:
                    acc["cookies"] = self.cookies
                    break
            await CONFIG_STORE.write_provider_async("xiaomi", provider_cfg)
            logger.info(f"[Xiaomi] cookies 已保存到数据库: {self.username}")
        except Exception as e:
            logger.warning(f"[Xiaomi] 保存 cookies 到数据库失败: {e}")

    async def check_auth(self) -> bool:
        """检查认证状态"""
        # 获取对话列表
        url = f"{self.BASE_URL}/open-apis/user/mi/get"
        headers = self._build_headers()

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                if resp.get('code') != 0:
                    logger.warning(f"[Xiaomi.clear] {self.username} check auth failed: {resp}")
                    return False
        return True

    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        """清除过期对话

        Args:
            max_age_hours: 超过多少小时的对话需要删除，默认 2 小时

        Returns:
            删除的对话数量
        """
        await self.init_auth()

        # 获取对话列表
        url = f"{self.BASE_URL}/open-apis/chat/conversation/list"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
        headers = self._build_headers()
        data = {
            "pageInfo": {
                "pageNum": 1,
                "pageSize": 100  # 一次获取 100 条
            }
        }

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.post(url, params=params, json=data,
                                    headers=headers, proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                if resp.get('code') != 0:
                    logger.warning(f"[Xiaomi.clear] {self.username} get list failed: {resp}")
                    return 0

                conversations = resp.get('data', {}).get('dataList', [])
                if not conversations:
                    logger.info(f"[Xiaomi.clear] {self.username} no conversations")
                    return 0

                # 找出过期的对话
                now = datetime.now()
                cutoff_time = now - timedelta(hours=max_age_hours)
                to_delete = []

                for conv in conversations:
                    update_time_str = conv.get('updateTime', '')
                    if not update_time_str:
                        continue
                    try:
                        update_time = datetime.strptime(update_time_str, "%Y-%m-%d %H:%M:%S")
                        if update_time < cutoff_time:
                            to_delete.append(conv.get('conversationId'))
                    except ValueError:
                        continue

                if not to_delete:
                    logger.info(f"[Xiaomi.clear] {self.username} no expired "
                                f"(total={len(conversations)}, cutoff={max_age_hours}h)")
                    return 0

                logger.info(f"[Xiaomi.clear] {self.username} found {len(to_delete)} "
                            f"expired to delete (total={len(conversations)})")

                # 批量删除
                delete_url = f"{self.BASE_URL}/open-apis/chat/conversation/delete"
                async with session.post(delete_url, params=params, json=to_delete,
                                        headers=headers, proxy=self.proxy) as del_response:
                    del_resp = json.loads(await del_response.text())
                    if del_resp.get('code') == 0:
                        deleted_count = del_resp.get('data', len(to_delete))
                        logger.info(f"[Xiaomi.clear] {self.username} deleted {deleted_count}")
                        return deleted_count
                    else:
                        logger.warning(f"[Xiaomi.clear] {self.username} delete failed: {del_resp}")
                        return 0

    # ==================== 模型列表 ====================
    async def fetch_upstream_model_list(self) -> list[dict]:
        """获取模型列表"""
        if not self.is_init():
            logger.warning(f"[Xiaomi.models] {self.username} missing xiaomichatbot_ph cookie")
            return []

        url = f"{self.BASE_URL}/open-apis/bot/config"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
        headers = self._build_headers()

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.get(url, params=params, headers=headers,
                                   proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                models = []
                for m in resp['data']['modelConfigListNg']:
                    model_id = m["model"]
                    models.append({
                        "id": model_id,
                        "name": m.get("name", model_id),
                        'owned_by': 'xiaomi',
                        "created": int(time.time()),
                        "object": "model",
                    })
                    web_model_id = f"{model_id}-web"
                    models.append({
                        "id": web_model_id,
                        "name": f"{m.get('name', model_id)}-web",
                        'owned_by': 'xiaomi',
                        "created": int(time.time()),
                        "object": "model",
                    })
                return models

    def format_openai_usage(self, usage: dict | None) -> dict | None:
        if not isinstance(usage, dict):
            return None
        native_usage = usage.get("nativeUsage") if isinstance(usage.get("nativeUsage"), dict) else {}
        merged = {**native_usage, **usage}
        return super().format_openai_usage(merged)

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
        model_config = self._build_model_config(model_id, kwargs)
        model_config["max_completion_tokens"] = max_tokens
        self.apply_common_payload_params(model_config, kwargs, {"stop": "stop_sequences", "top_p": "topP"})
        data = {
            "msgId": request_msg_id,
            "conversationId": conversation_id,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": model_config,
            "multiMedias": []
        }

        url = f"{self.BASE_URL}/open-apis/bot/chat"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
        headers = self._build_stream_headers()

        chunk_count = 0
        async for message in self.send_sse_request(
            "POST", url, headers, params=params, data=json.dumps(data, ensure_ascii=False),
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_request_body_callback=kwargs.get("router_request_body_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback")
        ):
            if chunk_count == 0:
                yield {}
            chunk_count += 1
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

            if event_type == "error":
                self._raise_sse_error(event_data, conversation_id)

            if event_type == "message":
                content = event_data.get("content", "")
                if not content:
                    continue

                if "<tool" in content or "<function=" in content or "</function>" in content or "</tool_call>" in content:
                    logger.info(f"[Xiaomi.DEBUG.TOOL_CHUNK] conv_id={conversation_id}, msg_id={request_msg_id}, chunk={chunk_count}, len={len(content)}")

                # 思考内容以 \u0000 分隔；\u0000 后可能紧跟正式内容/工具调用，不能整体当作 thinking
                if "\u0000" in content:
                    thinking_content, normal_content = content.split("\u0000", 1)
                    thinking_content = thinking_content.replace("</think>", "")
                    if thinking_content:
                        yield {
                            "thinking": thinking_content,
                            "content": "",
                            "tool_calls": []
                        }
                    if normal_content:
                        yield {
                            "content": normal_content,
                            "thinking": "",
                            "tool_calls": []
                        }
                else:
                    yield {
                        "content": content,
                        "thinking": "",
                        "tool_calls": []
                    }

            elif event_type == "usage":
                logger.debug(f"[Xiaomi.usage] conv_id={conversation_id}, usage={event_data}")
                yield {
                    "content": "",
                    "thinking": "",
                    "tool_calls": [],
                    "usage": event_data,
                }

        # 完成对话并异步删除
        await self._finish_conversation(conversation_id, combined_content)
        asyncio.create_task(self._delete_conversation(conversation_id))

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
        model_config = self._build_model_config(model_id, kwargs)
        model_config["max_completion_tokens"] = max_tokens
        self.apply_common_payload_params(model_config, kwargs, {"stop": "stop_sequences", "top_p": "topP"})
        data = {
            "msgId": uuid.uuid4().hex,
            "conversationId": conversation_id,
            "query": combined_content,
            "isEditedQuery": False,
            "modelConfig": model_config,
            "multiMedias": []
        }

        url = f"{self.BASE_URL}/open-apis/bot/chat"
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
        headers = self._build_stream_headers()

        full_content = ""
        full_thinking = ""
        full_usage = None

        async for message in self.send_sse_request(
            "POST", url, headers, params=params, data=json.dumps(data, ensure_ascii=False),
            response_headers_callback=kwargs.get("response_headers_callback"),
            router_request_body_callback=kwargs.get("router_request_body_callback"),
            router_response_body_callback=kwargs.get("router_response_body_callback")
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

            if event_type == "error":
                self._raise_sse_error(event_data, conversation_id)

            if event_type == "message":
                content = event_data.get("content", "")
                if content:
                    if "\u0000" in content:
                        thinking_part, normal_part = content.split("\u0000", 1)
                        thinking_part = thinking_part.replace("</think>", "")
                        if thinking_part:
                            full_thinking += thinking_part
                        if normal_part:
                            full_content += normal_part
                    else:
                        full_content += content
            elif event_type == "usage":
                full_usage = event_data

        await self._finish_conversation(conversation_id, combined_content)
        asyncio.create_task(self._delete_conversation(conversation_id))

        # 解析工具调用
        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)
        logger.info(f"[Xiaomi._do_non_stream_chat] conv_id={conversation_id}, "
                    f"content_len={len(cleaned_content)}, tool_calls_count={len(parsed_tool_calls)}, "
                    f"tool_names={[tc['function']['name'] for tc in parsed_tool_calls]}")

        completion_id = generate_completion_id()
        result = self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=parsed_tool_calls if parsed_tool_calls else None
        )
        if full_usage:
            result["usage"] = full_usage
        return result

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
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
        headers = self._build_headers()

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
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
        params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
        headers = self._build_headers()

        async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
            async with session.post(url, params=params, json=data, headers=headers,
                                    proxy=self.proxy) as response:
                resp = json.loads(await response.text())
                assert resp['code'] == 0, resp

    async def _delete_conversation(self, conversation_id: str):
        """异步删除单个对话"""
        try:
            url = f"{self.BASE_URL}/open-apis/chat/conversation/delete"
            params = {'xiaomichatbot_ph': self.xiaomichatbot_ph} if self.xiaomichatbot_ph else {}
            headers = self._build_headers()

            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.post(url, params=params, json=[conversation_id],
                                        headers=headers, proxy=self.proxy) as response:
                    resp = json.loads(await response.text())
                    if resp.get('code') == 0:
                        logger.debug(f"[Xiaomi] 删除对话成功: {conversation_id}")
                    else:
                        logger.warning(f"[Xiaomi] 删除对话失败: {conversation_id}, resp={resp}")
        except Exception as e:
            logger.warning(f"[Xiaomi] 删除对话异常: {conversation_id}, error={e}")


# 兼容旧导入
XiaoMiModel = XiaomiProvider


from message_utils import generate_completion_id
