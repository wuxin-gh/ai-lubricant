"""Google Gemini 模型提供商 - 基于 gemini_webapi 逆向工程封装"""
import asyncio
import json
import random
import time
import traceback

from typing import AsyncGenerator
from loguru import logger
from fastapi import HTTPException
from gemini_webapi import GeminiClient
from providers.base import BaseProvider
from message_utils import generate_completion_id


class GeminiProvider(BaseProvider):
    """Google Gemini 模型提供商 - 使用 gemini_webapi 逆向工程 API"""

    PROVIDER_NAME = "gemini"
    SUPPORTS_MULTI_MESSAGES = True
    # GeminiClient.init(auto_refresh=True) 会自动续期；根 secure_1psid 失效仍需人工更新。
    SUPPORTS_TOKEN_AUTO_REFRESH = True

    @classmethod
    def account_schema(cls) -> dict:
        # 运行时凭据是 secure_1psid(+secure_1psidts)，__init__ 读同名 kwargs，无 password 兜底。
        # base 默认只声明 password，前端填不进这两个字段 → is_init 恒为 False。
        # 覆盖为真正消费的字段，字段名与 __init__ 逐字对齐。
        schema = super().account_schema()
        schema.update({
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "Google Gemini",
            "add_guidance": "登录 gemini.google.com 后，从浏览器 Cookie 中复制 __Secure-1PSID 与 __Secure-1PSIDTS 填入下方。",
        })
        schema["fields"] = [
            {
                "key": "secure_1psid",
                "label": "__Secure-1PSID",
                "type": "password",
                "secret": True,
                "required": True,
                "placeholder": "__Secure-1PSID Cookie 值",
                "section": "基础信息",
            },
            {
                "key": "secure_1psidts",
                "label": "__Secure-1PSIDTS",
                "type": "password",
                "secret": True,
                "required": False,
                "placeholder": "__Secure-1PSIDTS Cookie 值（可选，用于自动续期）",
                "section": "基础信息",
            },
        ]
        return schema

    def __init__(self, username: str, password: str, proxy: str = None,
                 secure_1psid: str = None, secure_1psidts: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.secure_1psid = secure_1psid
        self.secure_1psidts = secure_1psidts
        self._client: GeminiClient | None = None
        self._model_list_cache: list[dict] = []
        self._model_name_map: dict[str, str] = {}  # alias -> internal model name

    @property
    def invitation_interval(self):
        return random.uniform(2, 5)

    def is_init(self) -> bool:
        return self._client is not None

    # ==================== 认证相关 ====================
    async def _get_client(self) -> GeminiClient | None:
        """获取或创建 GeminiClient 实例"""
        if self._client is not None:
            return self._client
        if not self.secure_1psid:
            return None
        try:
            self._client = GeminiClient(
                self.secure_1psid,
                self.secure_1psidts,
                proxy=self.proxy
            )
            await self._client.init(
                timeout=30,
                auto_close=False,
                close_delay=300,
                auto_refresh=True
            )
            return self._client
        except Exception:
            logger.error(f"[Gemini] client init failed: {traceback.format_exc()}")
            self._client = None
            return None

    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证 - 创建 GeminiClient 实例"""
        if self.is_init():
            if is_check and not await self.check_auth():
                return False
            return True
        client = await self._get_client()
        return client is not None

    async def check_auth(self) -> bool:
        """检查认证状态 - 尝试获取模型列表"""
        if not self.secure_1psid:
            return False
        try:
            client = await self._get_client()
            if client is None:
                return False
            models = client.list_models()
            return len(models) > 0
        except Exception:
            logger.debug(f"[Gemini] check_auth exception: {traceback.format_exc()}")
            return False

    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        """Gemini 对话清除 - 暂时返回 0，由 Gemini 自行管理"""
        return 0

    # ==================== 模型列表 ====================
    async def fetch_upstream_model_list(self) -> list[dict]:
        """获取 Gemini 可用模型列表"""
        if not self.secure_1psid:
            return []

        try:
            client = await self._get_client()
            if client is None:
                return []

            raw_models = client.list_models()
            self._model_name_map.clear()

            models = []
            for m in raw_models:
                model_name = getattr(m, 'model_name', '') or getattr(m, 'name', '')
                display_name = getattr(m, 'display_name', '') or model_name

                if not model_name:
                    continue

                self._model_name_map[model_name] = model_name
                self._model_name_map[display_name] = model_name

                model = {
                    "id": model_name,
                    "name": display_name,
                    "owned_by": "google",
                    "created": int(time.time()),
                    "object": "model",
                }
                models.append(model)

            logger.info(f"[Gemini] 获取到 {len(models)} 个模型: {[m['id'] for m in models]}")
            return models

        except Exception:
            logger.error(f"[Gemini] fetch_model_list error: {traceback.format_exc()}")
            return []

    # ==================== 聊天接口 ====================
    async def _do_stream_chat(
            self,
            model_id: str,
            messages: list[dict],
            **kwargs
    ) -> AsyncGenerator[dict, None]:
        """Gemini 流式聊天"""
        client = await self._get_client()
        if client is None:
            raise HTTPException(status_code=500, detail="Gemini client not initialized")

        tools = kwargs.get('tools')
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        prepared_messages = self.prepare_provider_messages(messages, tools_prompt)

        system_instruction = ""
        chat_messages = []
        for msg in prepared_messages:
            if msg.get("role") == "system":
                system_instruction = msg.get("content", "")
            else:
                chat_messages.append(msg)

        # 构建 prompt：多轮对话用 JSON 编码历史
        generation_notes = self._build_generation_notes(kwargs)
        if generation_notes:
            system_instruction = f"{system_instruction}\n\n{generation_notes}" if system_instruction else generation_notes
        prompt = self._build_prompt(chat_messages, system_instruction)

        logger.info(f"[Gemini.stream] model={model_id}, messages_count={len(chat_messages)}, "
                    f"tools_count={len(tools) if tools else 0}, "
                    f"prompt_len={len(prompt)}")

        try:
            yield {}

            chunk_count = 0
            async for response in client.generate_content_stream(
                prompt,
                model=model_id,
            ):
                chunk_count += 1
                result = {
                    "content": getattr(response, 'text_delta', '') or '',
                    "thinking": '',
                    "tool_calls": [],
                }

                # 思考内容
                thoughts = getattr(response, 'thoughts', None)
                if thoughts:
                    if isinstance(thoughts, str):
                        result["thinking"] = thoughts
                    elif isinstance(thoughts, list):
                        result["thinking"] = ''.join(
                            t if isinstance(t, str) else getattr(t, 'text', '') or str(t)
                            for t in thoughts
                        )

                if result["content"] or result["thinking"]:
                    yield result

            logger.info(f"[Gemini.stream] completed, chunk_count={chunk_count}")

        except Exception as e:
            error_str = str(e)
            if "429" in error_str or "rate" in error_str.lower():
                raise HTTPException(status_code=429, detail="Gemini rate limit exceeded")
            logger.error(f"[Gemini.stream] error: {traceback.format_exc()}")
            raise HTTPException(status_code=500, detail=error_str[:200])

    async def _do_non_stream_chat(
            self,
            model_id: str,
            messages: list[dict],
            **kwargs
    ) -> dict:
        """Gemini 非流式聊天"""
        client = await self._get_client()
        if client is None:
            raise HTTPException(status_code=500, detail="Gemini client not initialized")

        tools = kwargs.get('tools')
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        prepared_messages = self.prepare_provider_messages(messages, tools_prompt)

        system_instruction = ""
        chat_messages = []
        for msg in prepared_messages:
            if msg.get("role") == "system":
                system_instruction = msg.get("content", "")
            else:
                chat_messages.append(msg)

        generation_notes = self._build_generation_notes(kwargs)
        if generation_notes:
            system_instruction = f"{system_instruction}\n\n{generation_notes}" if system_instruction else generation_notes
        prompt = self._build_prompt(chat_messages, system_instruction)

        logger.info(f"[Gemini.non_stream] model={model_id}, messages_count={len(chat_messages)}, "
                    f"tools_count={len(tools) if tools else 0}")

        try:
            response = await client.generate_content(
                prompt,
                model=model_id,
            )

            content = getattr(response, 'text', '') or ''
            thoughts = getattr(response, 'thoughts', None)
            thinking = ''
            if thoughts:
                if isinstance(thoughts, str):
                    thinking = thoughts
                elif isinstance(thoughts, list):
                    thinking = ''.join(
                        t if isinstance(t, str) else getattr(t, 'text', '') or str(t)
                        for t in thoughts
                    )

            cleaned_content, parsed_tool_calls = self.parse_tool_calls(content)

            completion_id = generate_completion_id()
            return self.build_openai_response(
                completion_id, model_id, cleaned_content,
                thinking=thinking,
                tool_calls=parsed_tool_calls if parsed_tool_calls else None
            )

        except Exception as e:
            error_str = str(e)
            if "429" in error_str or "rate" in error_str.lower():
                raise HTTPException(status_code=429, detail="Gemini rate limit exceeded")
            logger.error(f"[Gemini.non_stream] error: {traceback.format_exc()}")
            raise HTTPException(status_code=500, detail=error_str[:200])

    # ==================== 内部方法 ====================
    def _build_generation_notes(self, kwargs: dict) -> str:
        notes = []
        if kwargs.get("stop"):
            notes.append(f"Stop sequences: {json.dumps(kwargs.get('stop'), ensure_ascii=False)}")
        if kwargs.get("tool_choice"):
            notes.append(f"Tool choice: {json.dumps(kwargs.get('tool_choice'), ensure_ascii=False)}")
        if kwargs.get("metadata"):
            notes.append(f"Request metadata: {json.dumps(kwargs.get('metadata'), ensure_ascii=False)}")
        if kwargs.get("top_p") is not None:
            notes.append(f"top_p={kwargs.get('top_p')}")
        if kwargs.get("top_k") is not None:
            notes.append(f"top_k={kwargs.get('top_k')}")
        return "\n".join(notes)

    def _build_prompt(self, messages: list[dict], system_instruction: str = "") -> str:
        """将消息列表构建为 Gemini prompt

        单轮: 直接返回最后一条 user 消息
        多轮: JSON 编码历史对话
        """
        if not messages:
            return ""

        if len(messages) == 1 and messages[0].get("role") == "user":
            content = messages[0].get("content", "")
            if system_instruction:
                return f"[System: {system_instruction}]\n\n{content}"
            return content

        # 多轮对话：构建历史上下文
        parts = []
        if system_instruction:
            parts.append(f"[System: {system_instruction}]")

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role == "user":
                parts.append(f"User: {content}")
            elif role == "assistant":
                parts.append(f"Assistant: {content}")

        return "\n\n".join(parts)

    def format_openai_usage(self, usage: dict | None) -> dict | None:
        if not isinstance(usage, dict):
            return None
        converted = dict(usage)
        if "promptTokenCount" in converted:
            converted["prompt_tokens"] = converted.get("promptTokenCount")
        if "candidatesTokenCount" in converted:
            converted["completion_tokens"] = converted.get("candidatesTokenCount")
        if "totalTokenCount" in converted:
            converted["total_tokens"] = converted.get("totalTokenCount")
        return super().format_openai_usage(converted)


# 兼容旧导入
GeminiModel = GeminiProvider


