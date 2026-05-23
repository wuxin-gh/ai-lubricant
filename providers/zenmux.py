"""Zenmux AI 模型提供商"""
import asyncio
import json
import random
import string
import time
import uuid

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider
from message_utils import generate_completion_id
from model_metadata import apply_model_metadata

user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36'

# JSON Schema 中必须是数组的字段名
_ARRAY_FIELDS = {"required", "enum", "allOf", "anyOf", "oneOf", "items"}


def _sanitize_tool_schemas(tools: list[dict]) -> list[dict]:
    """递归清理 tool schema 中的 null 值，避免 API 400 错误。

    上游可能传入 required=null、enum=null、items=null 等非法值，
    但部分 API（如 zenmux）要求这些字段必须是合法的 JSON Schema 类型。
    """
    for tool in tools:
        func = tool.get("function", {})
        params = func.get("parameters")
        if params is not None and (not isinstance(params, dict) or not params):
            func["parameters"] = {"type": "object", "properties": {}}
        if isinstance(params, dict):
            _sanitize_schema_node(params)
    return tools


def _sanitize_schema_node(node: dict):
    """递归清理单个 schema 节点中的 null 字段"""
    if not isinstance(node, dict):
        return
    # 删除值为 null 的数组类型字段
    for field in list(node.keys()):
        if field in _ARRAY_FIELDS and node[field] is None:
            del node[field]
    # 递归处理 properties
    props = node.get("properties")
    if isinstance(props, dict):
        for prop_val in props.values():
            if isinstance(prop_val, dict):
                _sanitize_schema_node(prop_val)
    # 递归处理 items
    items = node.get("items")
    if isinstance(items, dict):
        _sanitize_schema_node(items)
    # 递归处理 allOf / anyOf / oneOf 中的元素
    for field in ("allOf", "anyOf", "oneOf"):
        arr = node.get(field)
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, dict):
                    _sanitize_schema_node(item)


class ZenmuxProvider(BaseProvider):
    """Zenmux AI 模型提供商"""

    BASE_URL = "https://zenmux.ai"
    API_URL = "https://zenmux.ai/api"
    PROVIDER_NAME = "zenmux"
    SUPPORTS_MULTI_MESSAGES = True

    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        'Origin': 'https://zenmux.ai',
        'Referer': 'https://zenmux.ai/platform/chat',
        'X-Zenmux-Accept-Processing': 'true',
        'X-Zenmux-ApiKey-Source': 'subscription',
    }

    def __init__(self, username: str, password: str, proxy: str = None, token: str = None,
                 cookie: str = None, headers: dict = None, providers: list[str] = None,
                 model_aliases: dict = None, model_whitelist: list[str] = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        chars = string.ascii_lowercase + string.digits
        suffix = ''.join(random.choices(chars, k=10))
        self.ctoken = f"bigfish_ctoken_{suffix}"
        if 'ctoken' not in cookie:
            cookie = f"{cookie};ctoken={self.ctoken}"
        self.token = token
        self.cookie = cookie
        self.extra_headers = headers or {}
        self.routing_providers = providers or []
        self.config_aliases = model_aliases or {}
        self.model_whitelist = model_whitelist or []
        self._real_to_alias = {}
        self._alias_to_real = {}
        self._model_raw_data = {}      # alias -> 原始模型数据 (用于 chat/add 的 modelInfo)
        self._model_providers = {}     # alias -> provider slug 列表 (如 ["deepseek"])
        self._chat_id_cache = {}       # alias -> chatId (每次请求重新创建，但缓存以防万一)

    def is_init(self) -> bool:
        return bool(self.token or self.cookie)

    async def init_auth(self, is_check: bool = False):
        if is_check:
            return await self.check_auth()
        if await self.check_auth():
            raise TypeError('初始化失败')

    async def check_auth(self) -> bool:
        headers = self._build_headers()
        url = f"{self.API_URL}/frontend/provider/listAndModel"

        params = {'ctoken': self.ctoken}

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, params=params, proxy=self.proxy) as response:
                if response.status != 200:
                    logger.error(
                        f"zenmux check {self.username} auth error, status code: {response.status}, detail: {await response.text()}")
                    return False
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

    async def fetch_upstream_model_list(self) -> list[dict]:
        headers = self._build_headers()
        url = f"{self.API_URL}/frontend/model/available/list"
        params = {
            'sort': 'newest',
            'ctoken': self.ctoken
        }

        self._real_to_alias = {}
        self._alias_to_real = {}
        self._model_raw_data = {}
        self._model_providers = {}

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

                    if alias in seen_aliases:
                        continue
                    seen_aliases.add(alias)

                    self._real_to_alias[real_id] = alias
                    self._alias_to_real[alias] = real_id
                    self._model_raw_data[alias] = item
                    # 提取 provider slug (如 "deepseek")
                    provider_slug = item.get("provider_slug")
                    if not provider_slug:
                        provider_slug = real_id.split('/')[0] if '/' in real_id else ''
                    self._model_providers[alias] = [provider_slug] if provider_slug else []
                    _model = {
                        "id": alias,
                        "alias": alias,
                        "upstream_id": real_id,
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
                        'icon_url': item.get('icon_url'),
                        'input_modalities': item.get('input_modalities', ['text']),
                        'output_modalities': item.get('output_modalities', ['text']),
                        "raw": item,
                    }
                    models.append(_model)
                return models

    async def fetch_model_list(self) -> list[dict]:
        models = await self.fetch_upstream_model_list()
        models = self.apply_model_whitelist(models)
        return [apply_model_metadata(self.PROVIDER_NAME, model) for model in models]

    def _resolve_model_id(self, model_id: str) -> str:
        """将别名解析为真实模型ID"""
        return self._alias_to_real.get(model_id, model_id)

    def _get_system_prompt(self, messages: list[dict]) -> str:
        """从消息列表中提取 system prompt"""
        for msg in messages:
            if msg.get("role") == "system":
                content = msg.get("content", "")
                if isinstance(content, list):
                    texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                    return " ".join(texts)
                return content
        return ""

    def _get_first_user_message(self, messages: list[dict]) -> str:
        """获取第一条用户消息内容作为 chat name"""
        for msg in messages:
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, list):
                    texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                    return " ".join(texts)[:50]
                return str(content)[:50]
        return "new chat"

    def _build_chat_add_payload(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        """构建 /frontend/chat/add 请求体
        model_id: 别名 (如 deepseek-v4-pro)
        """
        real_id = self._resolve_model_id(model_id)  # slug (如 deepseek/deepseek-v4-pro)
        ts = int(time.time() * 1000)
        rand_suffix = random.randint(100, 999)
        sub_chat_id = f"sub_chat_{ts}_{rand_suffix}"
        chat_model_id = f"{real_id}_{ts}"

        provider_slugs = self._model_providers.get(model_id, [])
        raw_data = self._model_raw_data.get(model_id, {})
        system_prompt = self._get_system_prompt(messages)
        chat_name = self._get_first_user_message(messages)

        chat_model = {
            "id": chat_model_id,
            "provider": {"order": provider_slugs},
            "modelInfo": raw_data,
            "suitableApi": "messages",
            "isllmRouter": False,
            "isSync": True,
            "userChanged": True,
            "isSubscription": True,
        }
        if system_prompt:
            chat_model["systemPrompt"] = system_prompt

        # reasoning 参数
        reasoning = {}
        thinking_budget = kwargs.get('thinking_budget') or kwargs.get('max_tokens')
        if thinking_budget:
            reasoning["max_tokens"] = thinking_budget
        if reasoning:
            chat_model["reasoning"] = reasoning

        # 采样参数
        sampling = {}
        for key in ('frequency_penalty', 'presence_penalty', 'repetition_penalty', 'min_p', 'top_a', 'top_k', 'top_p'):
            val = kwargs.get(key)
            if val is not None:
                sampling[key] = val
        if sampling:
            chat_model["samplingParameters"] = sampling

        extra = json.dumps({"subChats": [{"subChatId": sub_chat_id, "chatModel": chat_model}]}, ensure_ascii=False)

        return {
            "name": chat_name,
            "extra": extra,
        }

    async def _create_chat(self, model_id: str, messages: list[dict], **kwargs) -> str:
        """调用 /frontend/chat/add 创建会话，返回 chatId"""
        headers = self._build_headers()
        url = f"{self.API_URL}/frontend/chat/add"
        payload = self._build_chat_add_payload(model_id, messages, **kwargs)
        params = {'ctoken': self.ctoken}

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy, params=params) as response:
                if response.status != 200:
                    resp_text = await response.text() or ''
                    logger.warning(f"[Zenmux._create_chat] 创建会话失败 username={self.username}, "
                                   f"status={response.status}, resp={resp_text[:300]}")
                    return None
                resp = json.loads(await response.text())
                chat_id = resp.get('chatId')
                logger.info(f"[Zenmux._create_chat] 创建会话成功 username={self.username}, "
                            f"model={model_id}, chatId={chat_id}")
                return chat_id

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        # 先创建会话获取 chatId
        chat_id = await self._create_chat(model_id, messages, **kwargs)
        headers = self._build_headers(chat_id)
        url = f"{self.API_URL}/v1/chat/completions"
        real_model_id = self._resolve_model_id(model_id)
        payload = self._build_chat_payload(model_id, messages, True, **kwargs)
        params = {'ctoken': self.ctoken}

        payload_len = len(json.dumps(payload, ensure_ascii=False))
        messages_json_len = len(json.dumps(payload.get('messages', []), ensure_ascii=False))
        tools_json_len = len(json.dumps(payload.get('tools', []), ensure_ascii=False))
        estimated_input_tokens = payload_len // 3  # 粗略估算：~3字节/token（混合中英文+JSON结构）
        logger.info(f"[Zenmux._do_stream_chat] ======== zenmux发起HTTP请求 ======== username={self.username}, model={real_model_id}, "
                    f"payload_len={payload_len}, estimated_input_tokens≈{estimated_input_tokens}, "
                    f"messages_json_len={messages_json_len}, tools_json_len={tools_json_len}, "
                    f"messages_count={len(messages)}, tools_count={len(kwargs.get('tools') or [])}, "
                    f"max_tokens={kwargs.get('max_tokens')}, reasoning={payload.get('reasoning')}")

        async with aiohttp.ClientSession() as session:
            await self.record_router_request_body(payload, kwargs)
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy, params=params) as response:
                await self.record_response_headers(response.headers, kwargs)
                if response.status != 200:
                    resp_text = await response.text() or ''
                    await self.record_router_response_body(resp_text, kwargs)
                    logger.error(f"[Zenmux._do_stream_chat] HTTP请求失败 username={self.username}, url={url}, status={response.status}, "
                                 f"resp_text={resp_text[:500]}")
                    raise HTTPException(status_code=response.status, detail=resp_text[:200])

                buffer = b''
                raw_response_chunks = []  # 收集原始响应用于空响应诊断
                # 连接成功，发送空信号
                yield {}
                zenmux_chunk_count = 0
                zenmux_content_len = 0
                zenmux_thinking_len = 0
                zenmux_tool_call_count = 0
                zenmux_usage = None
                html_check_done = False
                async for chunk in response.content.iter_any():
                    chunk_text = chunk.decode('utf-8', errors='ignore')
                    await self.record_router_response_body(chunk_text, kwargs)
                    raw_response_chunks.append(chunk)
                    buffer += chunk

                    # 首个 chunk 检测：如果返回的是 HTML 而非 SSE，直接报错
                    if not html_check_done:
                        html_check_done = True
                        preview = buffer.lstrip()[:200].decode('utf-8', errors='ignore')
                        if preview.startswith('<!DOCTYPE') or preview.startswith('<html'):
                            raw_text = buffer[:500].decode('utf-8', errors='replace')
                            logger.error(f"[Zenmux._do_stream_chat] zenmux返回HTML而非SSE！username={self.username}, "
                                         f"model={real_model_id}, raw_preview={raw_text[:300]}")
                            raise HTTPException(status_code=429, detail="请稍后再试")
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
                            zenmux_chunk_count += 1
                            if not choices:
                                if usage:
                                    zenmux_usage = usage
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

                            zenmux_content_len += len(content)
                            zenmux_thinking_len += len(thinking)
                            if tool_calls:
                                zenmux_tool_call_count += len(tool_calls)
                            if usage:
                                zenmux_usage = usage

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
                                zenmux_usage = usage
                                yield {
                                    "content": "",
                                    "thinking": "",
                                    "tool_calls": [],
                                    "usage": usage,
                                }
                        except json.JSONDecodeError:
                            logger.debug(f"[Zenmux._do_stream_chat] remaining buffer: {decoded[:200]}")

                # 空响应时打印原始数据，便于诊断
                raw_total_len = sum(len(c) for c in raw_response_chunks)
                if zenmux_chunk_count == 0 and raw_total_len > 0:
                    raw_preview = b''.join(raw_response_chunks[:5])[:500].decode('utf-8', errors='replace')
                    logger.warning(f"[Zenmux._do_stream_chat] ⚠️ 空响应诊断: raw_total_len={raw_total_len}, raw_preview={raw_preview!r}")

                log_level = "warning" if zenmux_chunk_count == 0 else "info"
                getattr(logger, log_level)(
                    f"[Zenmux._do_stream_chat] ======== zenmux请求完成 ======== username={self.username}, model={real_model_id}, "
                    f"chunk_count={zenmux_chunk_count}, content_len={zenmux_content_len}, "
                    f"thinking_len={zenmux_thinking_len}, tool_calls={zenmux_tool_call_count}, "
                    f"usage={zenmux_usage}, raw_response_bytes={raw_total_len}")

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        chat_id = await self._create_chat(model_id, messages, **kwargs)
        headers = self._build_headers(chat_id)
        url = f"{self.API_URL}/v1/chat/completions"
        real_model_id = self._resolve_model_id(model_id)
        payload = self._build_chat_payload(model_id, messages, False, **kwargs)
        params = {'ctoken': self.ctoken}

        async with aiohttp.ClientSession() as session:
            await self.record_router_request_body(payload, kwargs)
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy, params=params) as response:
                await self.record_response_headers(response.headers, kwargs)
                text = await response.text()
                await self.record_router_response_body(text, kwargs)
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

    def _build_headers(self, chat_id: str = None) -> dict:
        headers = dict(self.DEFAULT_HEADERS)
        if chat_id:
            headers['Referer'] = f'https://zenmux.ai/platform/chat?chatId={chat_id}'
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        if self.cookie:
            headers['Cookie'] = self.cookie
        headers['Content-Type'] = 'application/json'
        headers.update(self.extra_headers)
        return headers

    async def generate_image(self, model_id: str, prompt: str, **kwargs) -> dict:
        """OpenAI 图片生成接口适配

        OpenAI 入参: prompt, size, quality, n, response_format
        Zenmux 接口: /api/v1/publishers/openai/models/{model}/predict
        """
        headers = self._build_headers()
        real_model_id = self._resolve_model_id(model_id)
        url = f"{self.API_URL}/v1/publishers/openai/models/{real_model_id}:predict"

        # OpenAI size -> zenmux aspectRatio + sampleImageSize
        size = kwargs.get("size", "1024x1024")
        aspect_ratio = "1:1"
        sample_image_size = "1K"
        if size:
            parts = size.split("x")
            if len(parts) == 2:
                w, h = int(parts[0]), int(parts[1])
                if w == h:
                    aspect_ratio = "1:1"
                    if w >= 1792:
                        sample_image_size = "2K"
                    else:
                        sample_image_size = "1K"
                elif w > h:
                    aspect_ratio = "16:9" if w / h >= 1.7 else "4:3"
                    sample_image_size = "2K" if w >= 1792 else "1K"
                else:
                    aspect_ratio = "9:16" if h / w >= 1.7 else "3:4"
                    sample_image_size = "2K" if h >= 1792 else "1K"

        # OpenAI quality -> zenmux compressionQuality
        quality = kwargs.get("quality", "standard")
        compression_quality = 75 if quality == "standard" else 90

        # OpenAI n -> zenmux sampleCount
        sample_count = kwargs.get("n", 1)

        # OpenAI response_format -> zenmux mimeType
        response_format = kwargs.get("response_format", "url")
        if response_format == "b64_json":
            mime_type = "image/jpeg"
        else:
            mime_type = "image/jpeg"

        payload = {
            "instances": [
                {"prompt": prompt}
            ],
            "parameters": {
                "sampleCount": sample_count,
                "aspectRatio": aspect_ratio,
                "outputOptions": {
                    "mimeType": mime_type,
                    "compressionQuality": compression_quality,
                },
                "sampleImageSize": sample_image_size,
            }
        }

        logger.info(f"[Zenmux.generate_image] url={url}, model={real_model_id}, "
                    f"size={size}, aspect_ratio={aspect_ratio}, "
                    f"sample_count={sample_count}, response_format={response_format}")

        params = {'ctoken': self.ctoken}

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy, params=params) as response:
                text = await response.text()
                if response.status != 200:
                    logger.error(f"[Zenmux.generate_image] {url =}, {payload = }\n{headers = }")
                    logger.debug(f"[Zenmux.generate_image] {text}")
                    raise HTTPException(status_code=response.status, detail=text)
                logger.debug(f"[Zenmux.generate_image] {text}")

                resp = json.loads(text)
                predictions = resp.get("predictions", [])

                # 构建 OpenAI 兼容的图片生成响应
                data = []
                for pred in predictions:
                    b64_data = pred.get("bytesBase64Encoded", "")
                    mime = pred.get("mimeType", "image/jpeg")
                    if response_format == "b64_json":
                        data.append({"b64_json": b64_data})
                    else:
                        data.append({"url": f"data:{mime};base64,{b64_data}"})

                return {
                    "created": int(time.time()),
                    "data": data,
                }

    async def generate_image(self, model_id: str, prompt: str, **kwargs) -> dict:
        """OpenAI 图片生成接口适配

        OpenAI 入参: prompt, size, quality, n, response_format
        Zenmux 接口: /api/v1/publishers/openai/models/{model}/predict
        """
        headers = self._build_headers()
        real_model_id = self._resolve_model_id(model_id)
        url = f"{self.API_URL}/v1/publishers/openai/models/{real_model_id}:predict"

        # OpenAI size -> zenmux aspectRatio + sampleImageSize
        size = kwargs.get("size", "1024x1024")
        aspect_ratio = "1:1"
        sample_image_size = "1K"
        if size:
            parts = size.split("x")
            if len(parts) == 2:
                try:
                    w, h = int(parts[0]), int(parts[1])
                except ValueError:
                    w, h = 1024, 1024
                if w == h:
                    aspect_ratio = "1:1"
                    sample_image_size = "2K" if w >= 1792 else "1K"
                elif w > h:
                    aspect_ratio = "16:9" if w / h >= 1.7 else "4:3"
                    sample_image_size = "2K" if w >= 1792 else "1K"
                else:
                    aspect_ratio = "9:16" if h / w >= 1.7 else "3:4"
                    sample_image_size = "2K" if h >= 1792 else "1K"

        # OpenAI quality -> zenmux compressionQuality
        quality = kwargs.get("quality", "standard")
        compression_quality = 90 if quality == "hd" else 75

        # OpenAI n -> zenmux sampleCount
        sample_count = kwargs.get("n", 1)

        # OpenAI response_format -> 输出格式
        response_format = kwargs.get("response_format", "url")
        mime_type = "image/jpeg"

        payload = {
            "instances": [
                {"prompt": prompt}
            ],
            "parameters": {
                "sampleCount": sample_count,
                "aspectRatio": aspect_ratio,
                "outputOptions": {
                    "mimeType": mime_type,
                    "compressionQuality": compression_quality,
                },
                "sampleImageSize": sample_image_size,
            }
        }

        logger.info(f"[Zenmux.generate_image] url={url}, model={real_model_id}, "
                    f"prompt_len={len(prompt)}, size={size}, aspect_ratio={aspect_ratio}, "
                    f"sample_count={sample_count}, response_format={response_format}")
        params = {'ctoken': self.ctoken}

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, proxy=self.proxy, params=params) as response:
                text = await response.text()
                if response.status != 200:
                    logger.error(f"[Zenmux.generate_image] {url =}, {payload = }\n{headers = }")
                    raise HTTPException(status_code=response.status, detail=text)

                resp = json.loads(text)
                predictions = resp.get("predictions", [])

                data = []
                for pred in predictions:
                    b64_data = pred.get("bytesBase64Encoded", "")
                    mime = pred.get("mimeType", "image/jpeg")
                    if response_format == "b64_json":
                        data.append({"b64_json": b64_data})
                    else:
                        data.append({"url": f"data:{mime};base64,{b64_data}"})

                return {
                    "created": int(time.time()),
                    "data": data,
                }

    def _build_chat_payload(self, model_id: str, messages: list[dict], stream: bool, **kwargs) -> dict:
        """
        model_id: 别名 (如 deepseek-v4-pro)
        """
        real_model_id = self._resolve_model_id(model_id)
        payload = {
            "model": real_model_id,
            "messages": messages,
            "stream": stream,
            "temperature": kwargs.get('temperature', 0.7),
        }

        if kwargs.get('tools') is not None:
            tools = kwargs.get('tools')
            tools = _sanitize_tool_schemas(tools)
            payload['tools'] = tools
        if kwargs.get('tool_choice') is not None:
            payload['tool_choice'] = kwargs.get('tool_choice')
        for key in ('stop', 'metadata', 'service_tier'):
            val = kwargs.get(key)
            if val is not None:
                payload[key] = val

        if stream:
            payload["stream_options"] = {
                "include_usage": True,
            }

        max_tokens = kwargs.get('max_tokens')
        if max_tokens:
            payload['max_tokens'] = max_tokens

        # provider 路由：优先从模型列表获取，其次从配置
        provider_names = self._model_providers.get(model_id, []) or self.routing_providers
        if provider_names:
            payload['provider'] = {
                "routing": {
                    "type": "order",
                    "providers": provider_names,
                }
            }

        # 采样参数
        for key in ('frequency_penalty', 'presence_penalty', 'repetition_penalty', 'min_p', 'top_a', 'top_k', 'top_p'):
            val = kwargs.get(key)
            if val is not None:
                payload[key] = val

        # reasoning
        if 'thinking_enabled' not in kwargs or kwargs.get('thinking_enabled') is False:
            reasoning = {
                "enabled": False,
            }
            thinking_budget = kwargs.get('thinking_budget') or kwargs.get('max_tokens')
            if thinking_budget:
                reasoning['max_tokens'] = thinking_budget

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

        reasoning.setdefault("max_tokens", 1024)
        payload['reasoning'] = reasoning

        return payload


ZenmuxModel = ZenmuxProvider


