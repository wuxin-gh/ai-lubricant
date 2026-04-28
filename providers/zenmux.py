"""Zenmux AI 模型提供商"""
import json
import time
import uuid

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider
from message_utils import generate_completion_id

user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36'


class ZenmuxProvider(BaseProvider):
    """Zenmux AI 模型提供商"""

    BASE_URL = "https://zenmux.ai"
    API_URL = "https://zenmux.ai/api"
    PROVIDER_NAME = "zenmux"
    SUPPORTS_MULTI_MESSAGES = True

    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        'Origin': 'https://zenmux.ai',
        'Referer': 'https://zenmux.ai/',
        'x-zenmux-accept-processing': 'true',
        'x-zenmux-apikey-source': 'subscription',
    }

    def __init__(self, username: str, password: str, proxy: str = None, token: str = None,
                 cookie: str = None, headers: dict = None, providers: list[str] = None,
                 model_aliases: dict = None, model_whitelist: list[str] = None, **kwargs):
        super().__init__(username, password, proxy)
        self.token = token
        self.cookie = cookie
        self.extra_headers = headers or {}
        self.routing_providers = providers or []
        self.config_aliases = model_aliases or {}
        self.model_whitelist = model_whitelist or []
        self._real_to_alias = {}
        self._alias_to_real = {}

    def is_init(self) -> bool:
        return bool(self.token or self.cookie)

    async def init_auth(self, is_check: bool = False) -> bool:
        return self.is_init()

    async def check_auth(self) -> bool:
        headers = self._build_headers()
        url = f"{self.API_URL}/frontend/provider/listAndModel"

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as response:
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=await response.text())
                return True

    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        return 0

    def _get_alias(self, real_id: str) -> str:
        """将真实模型ID映射为别名，优先级：配置文件 > 自动规则（去除 provider/ 前缀）"""
        if real_id in self.config_aliases:
            return self.config_aliases[real_id]
        if '/' in real_id:
            return real_id.split('/', 1)[1]
        return real_id

    def is_chargeable(self, data):
        # 1. 检查有没有“藏起来”的费用 (Kimi K2.6 的 web_search 在这里)
        if data.get("isFree") is True:
            return False
        v_raw = data.get("variable_pricings", "[]")
        v_list = json.loads(v_raw) if isinstance(v_raw, str) else v_raw

        for item in v_list:
            for record in item.get("feeRecords", []):
                if float(record.get("feeRate", 0)) > 0:
                    return True  # 只要有任何附加费率，就是收费

        # 2. 检查基础标价 (GPT-5.5 的标价在这里)
        # 如果标价大于 0，说明它有计费点
        if float(data.get("pricing_prompt", 0)) > 0:
            # 如果连 isFree 都是 False，那它绝对是收费模型
            if data.get("isFree") is False:
                return True

        return False

    async def fetch_model_list(self) -> list[dict]:
        headers = self._build_headers()
        url = f"{self.API_URL}/frontend/model/available/list"
        params = {
            'sort': 'newest'
        }

        self._real_to_alias = {}
        self._alias_to_real = {}

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, proxy=self.proxy, params=params) as response:
                if response.status != 200:
                    raise HTTPException(status_code=response.status, detail=await response.text())

                resp = json.loads(await response.text())
                models = []
                seen_aliases = set()

                for item in resp['data']:
                    real_id = item.get("slug") or item.get("provider_model_name")
                    if not real_id:
                        continue

                    alias = self._get_alias(real_id)

                    # 白名单过滤：白名单为空时不过滤，非空时只保留白名单内的模型

                    if self.model_whitelist is not None and alias not in self.model_whitelist and \
                            real_id not in self.model_whitelist:
                        continue
                    if alias in seen_aliases:
                        continue
                    seen_aliases.add(alias)

                    self._real_to_alias[real_id] = alias
                    self._alias_to_real[alias] = real_id

                    models.append({
                        "id": alias,
                        "name": item.get("name", alias),
                        "owned_by": "zenmux",
                        "created": int(time.time()),
                        "object": "model",
                        "max_tokens": item.get("context_length"),
                        "max_context_tokens": item.get("context_length"),
                        "function_calling": 'tools' in item.get('supported_parameters', ''),
                        'auto_search': False,
                        'auto_thinking': True,
                        'capabilities': {},
                        'multimodal': item['input_modalities'],
                    })
                return models

    def _resolve_model_id(self, model_id: str) -> str:
        """将别名解析为真实模型ID"""
        return self._alias_to_real.get(model_id, model_id)

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        headers = self._build_headers()
        url = f"{self.API_URL}/v1/chat/completions"
        real_model_id = self._resolve_model_id(model_id)
        payload = self._build_chat_payload(real_model_id, messages, True, **kwargs)

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy) as response:
                if response.status != 200:
                    logger.error(f"{url =}, {payload = }\n{headers = }")
                    raise HTTPException(status_code=response.status, detail=await response.text())

                buffer = b''
                async for chunk in response.content.iter_any():
                    buffer += chunk
                    while b'\n\n' in buffer:
                        idx = buffer.find(b'\n\n')
                        message = buffer[:idx + 2].decode('utf-8', errors='ignore')
                        buffer = buffer[idx + 2:]

                        for line in message.strip().split('\n'):
                            if not line.startswith('data:'):
                                continue
                            line_data = line[5:].strip()
                            if not line_data or line_data == '[DONE]':
                                continue

                            try:
                                event = json.loads(line_data)
                            except json.JSONDecodeError:
                                continue

                            error = event.get('error')
                            if error:
                                status_code = error.get('code') if isinstance(error, dict) else 500
                                detail = error.get('message') if isinstance(error, dict) else str(error)
                                raise HTTPException(status_code=status_code or 500, detail=detail)

                            usage = event.get('usage')
                            choices = event.get('choices', [])
                            if not choices:
                                if usage:
                                    yield {
                                        "content": "",
                                        "thinking": "",
                                        "tool_calls": [],
                                        "usage": usage,
                                    }
                                continue

                            delta = choices[0].get('delta', {})
                            content = delta.get('content', '')
                            thinking = delta.get('reasoning_content', '')
                            tool_calls = delta.get('tool_calls', [])

                            chunk_data = {
                                "content": content,
                                "thinking": thinking,
                                "tool_calls": tool_calls,
                            }
                            if usage:
                                chunk_data["usage"] = usage
                            yield chunk_data

                if buffer:
                    decoded = buffer.decode('utf-8', errors='ignore').strip()
                    if decoded and decoded.startswith('data:'):
                        try:
                            event = json.loads(decoded[5:].strip())
                            usage = event.get('usage')
                            if usage:
                                yield {
                                    "content": "",
                                    "thinking": "",
                                    "tool_calls": [],
                                    "usage": usage,
                                }
                        except json.JSONDecodeError:
                            logger.debug(f"[Zenmux._do_stream_chat] remaining buffer: {decoded[:200]}")

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        headers = self._build_headers()
        url = f"{self.API_URL}/v1/chat/completions"
        real_model_id = self._resolve_model_id(model_id)
        payload = self._build_chat_payload(real_model_id, messages, False, **kwargs)

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy) as response:
                text = await response.text()
                if response.status != 200:
                    logger.error(f"{url =}, {payload = }\n{headers = }")
                    raise HTTPException(status_code=response.status, detail=text)

                resp = json.loads(text)
                error = resp.get('error')
                if error:
                    status_code = error.get('code') if isinstance(error, dict) else 500
                    detail = error.get('message') if isinstance(error, dict) else str(error)
                    logger.error(f"{url =}, {payload = }\n{headers = }")
                    raise HTTPException(status_code=status_code or 500, detail=detail)

                if resp.get('choices'):
                    return resp

                completion_id = f"chatcmpl-{uuid.uuid4().hex}"
                content = resp.get('content', '')
                thinking = resp.get('reasoning_content', '')
                tool_calls = resp.get('tool_calls')
                result = self.build_openai_response(
                    completion_id or generate_completion_id(),
                    model_id,
                    content,
                    thinking=thinking,
                    tool_calls=tool_calls,
                )
                if resp.get('usage'):
                    result['usage'] = resp['usage']
                return result

    def _build_headers(self) -> dict:
        headers = dict(self.DEFAULT_HEADERS)
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        if self.cookie:
            headers['Cookie'] = self.cookie
        headers['Content-Type'] = 'application/json'
        headers.update(self.extra_headers)
        return headers

    def _build_chat_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        payload = {
            "model": model_id,
            "messages": self.prepare_provider_messages(messages),
            "stream": stream,
            "temperature": kwargs.get('temperature', 0.7),
        }

        if kwargs.get('tools') is not None:
            payload['tools'] = kwargs.get('tools')

        if stream:
            payload["stream_options"] = {
                "include_usage": True,
            }

        max_tokens = kwargs.get('max_tokens')
        if max_tokens:
            payload['max_tokens'] = max_tokens

        provider_names = kwargs.get('providers') or self.routing_providers
        if provider_names:
            payload['provider'] = {
                "routing": {
                    "type": "order",
                    "providers": provider_names,
                }
            }

        if 'thinking_enabled' not in kwargs or kwargs.get('thinking_enabled') is False:
            reasoning = {
                "enabled": False,
            }
            thinking_budget = kwargs.get('thinking_budget') or kwargs.get('max_tokens')
            if thinking_budget:
                reasoning['max_tokens'] = thinking_budget
            payload['reasoning'] = reasoning
        else:
            missing_reasoning_count = sum(
                1 for msg in messages
                if msg.get('role') == 'assistant' and not msg.get('reasoning_content')
            )
            if missing_reasoning_count:
                logger.warning(
                    f"[Zenmux.reasoning_disabled] assistant history missing reasoning_content, "
                    f"count={missing_reasoning_count}, messages_count={len(messages)}"
                )
                reasoning = {
                    "enabled": False,
                }
            else:
                reasoning = {
                    "enabled": True,
                }
            thinking_budget = kwargs.get('thinking_budget') or kwargs.get('max_tokens')
            if thinking_budget:
                reasoning['max_tokens'] = thinking_budget
            payload['reasoning'] = reasoning

        return payload


ZenmuxModel = ZenmuxProvider
