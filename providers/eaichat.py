"""天翼云 EAI Chat 模型提供商"""
import asyncio
import random
import secrets
import string
import time
import traceback
import uuid
from typing import AsyncGenerator
import hashlib
import json
import base64
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
import aiohttp
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from loguru import logger
from urllib.parse import urlparse, parse_qs
from fastapi import HTTPException
from providers.base import BaseProvider, make_insecure_connector
from message_utils import generate_completion_id, MESSAGE_TAG_GUIDE
from usage_utils import estimate_usage, normalize_usage
from rd import JdbcClient

user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"


def _usage_has_tokens(usage: dict | None) -> bool:
    """usage 是否带任何有效 token（协议无关，走统一归一口径）。"""
    if not isinstance(usage, dict):
        return False
    normalized = normalize_usage(usage)
    return (
        normalized["prompt_tokens"]
        + normalized["completion_tokens"]
        + normalized["cached_tokens"]
        + normalized["cache_creation_tokens"]
        + normalized["reasoning_tokens"]
    ) > 0


class EaiChatProvider(BaseProvider):
    """天翼云 EAI Chat 模型提供商"""

    BASE_URL = "https://eaichat.ctyun.cn"
    LOGIN_URL = "https://desk.ctyun.cn"
    GWY_URL = 'https://gwyilian.ctyun.cn'
    PROVIDER_NAME = "eaichat"
    # ssid/token 缺失时自动 login()；过期可自愈。
    SUPPORTS_TOKEN_AUTO_REFRESH = True

    # 类级别共享：模型 keyModel 映射 & 清除对话锁
    _model_key_map: dict[str, str] = {}
    _clear_lock: asyncio.Lock = None

    DEFAULT_HEADERS = {
        'User-Agent': user_agent,
        'X-Timezone': 'Asia/Shanghai',
        'Referer': 'https://eaichat.ctyun.cn/chat/',
        # 'Origin': 'https://eaichat.ctyun.cn/',
    }

    EAI_HEADERS = {
        'X-Eai-Env': 'pubWeb',
        'X-Eai-Mode': 'eai',
        'X-Eai-Source': 'web-eai',
        'X-Eai-Version': '202060101',
        'X-User-Agent': user_agent,
        'Yl-Main-Version': '202060101',
        'Yl-Product-Id': '5',
        "X-Eai-Env-Code": "",
        "X-Eai-Gw-Code": ""
    }

    def __init__(self, username: str, password: str, proxy: str = None, **extra):
        super().__init__(username, password, proxy, **extra)
        # cookie 参数直接从配置读取
        self.tenant_id = ''
        self.xuid = uuid.uuid4()
        self.token = None
        self.ssid = None

    @classmethod
    def get_clear_lock(cls) -> asyncio.Lock:
        """获取清除对话的类级别锁"""
        if cls._clear_lock is None:
            cls._clear_lock = asyncio.Lock()
        return cls._clear_lock

    @property
    def invitation_interval(self):
        return random.uniform(10, 20)

    # ==================== 认证相关 ====================
    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证；失效时用现有登录凭据自动重新获取 cookie。"""
        if self.ssid is None or self.token is None:
            await self.login()
        if not self.tenant_id:
            self.tenant_id = await self.get_tenant_info()
        if not is_check or await self.check_auth():
            return True

        # 已加载的 cookie 失效时，清空内存态并重新走 login()。login() 会优先复用
        # Redis ticket，必要时用账号密码获取新的 ticket，供定时体检自动自愈。
        self.token = None
        self.ssid = None
        self.tenant_id = ""
        await self.login()
        self.tenant_id = await self.get_tenant_info()
        return await self.check_auth()

    def is_init(self):
        return self.token is not None and self.tenant_id is not None

    async def check_auth(self) -> bool:
        """检查认证状态"""
        if self.token is not None and self.tenant_id is not None:
            return await self.check_me()
        return False

    async def check_me(self):
        resp = await self.send_request('GET', '/ai/portal/v1/user/queryUserInfo', is_auth=False)
        return resp['resultCode'] == 0

    async def send_request(self, method, path, params=None, data=None, is_auth=True):
        if is_auth:
            await self.init_auth()
        url = f"{self.BASE_URL}{path}"
        headers = self._build_chat_headers(params, data)
        async with self._make_session() as session:
            async with session.request(method, url, headers=headers, params=params, proxy=self.proxy,
                                       json=data) as response:
                resp_text = await response.text()
                try:
                    return json.loads(resp_text)
                except Exception as e:
                    # headers_text = json.dumps(headers, ensure_ascii=False)[:200]
                    headers_text = json.dumps(headers, ensure_ascii=False)
                    params_text = json.dumps(params, ensure_ascii=False)[:200]
                    data_text = json.dumps(data, ensure_ascii=False)[:200]
                    logger.debug(f"{path}, {headers_text = }, \n{params_text = }, \n{data_text = }")
                    logger.error(f"{self.PROVIDER_NAME} 响应非 JSON 数据, 状态码: {response.status}, 返回: {resp_text}")
                    raise e

    # ==================== 模型列表 ====================
    async def fetch_upstream_model_list(self) -> list[dict]:
        """获取模型列表

        上游模型即渠道模型：直接使用 queryModels 返回的 data[].model 字段作为模型 ID，
        不再做别名映射 / 拆分处理（别名映射由管理端 provider_models 负责）。
        仅保留 model -> keyModel 映射，聊天时上游需要 keyModel。
        """
        params = {'type': 'all'}
        resp = await self.send_request("GET", "/ai/portal/v2/openai/chat/queryModels", params)
        model_list = resp.get('data', [])

        models = []
        seen = set()
        EaiChatProvider._model_key_map.clear()

        for m in model_list:
            raw_model = m.get('model', '')
            key_model = m.get('keyModel', '')
            model_name = m.get('modelName', m.get('name', ''))

            if not raw_model:
                continue

            # model -> keyModel 映射（聊天时使用 keyModel），重复的 model 以首个为准
            EaiChatProvider._model_key_map.setdefault(raw_model, key_model)

            if raw_model in seen:
                continue
            seen.add(raw_model)

            metadata = {}
            try:
                metadata = json.loads(m.get('metadata', '{}'))
            except (json.JSONDecodeError, TypeError):
                pass

            model = {
                "id": raw_model,
                "upstream_id": raw_model,
                "key_model": key_model,
                "name": model_name or raw_model,
                "owned_by": "eaichat",
                "created": int(time.time()),
                "object": "model",
                "auto_thinking": metadata.get('hasThinkMode', False),
                "capabilities": {},
                "raw": m,
            }
            models.append(model)

        logger.info(f"[EaiChat] 获取到 {len(models)} 个模型, keyModel映射: {EaiChatProvider._model_key_map}")
        return models

    async def get_tenant_info(self):
        resp = await self.send_request("GET", "/ai/portal/v2/user/queryUserTenantInfo", is_auth=False)
        return resp['data']['data'][0]['tenantId']

    async def upload_file(
            self,
            file_content: bytes,
            filename: str,
            desk_uuid: str | None = None,
            content_type: str | None = None,
    ) -> dict:
        """Upload a file to EAI Chat vector storage."""
        await self.init_auth()

        url = f"{self.BASE_URL}/ai/portal/v2/vector/upload"
        form = aiohttp.FormData()
        form.add_field("desk_uuid", desk_uuid or f"pubweb_{uuid.uuid4()}")
        form.add_field(
            "file",
            file_content,
            filename=filename,
            content_type=content_type or "application/octet-stream",
        )

        headers = self._build_chat_headers()
        headers.pop("Content-Type", None)
        headers["Origin"] = self.BASE_URL

        async with self._make_session() as session:
            async with session.post(url, headers=headers, data=form, proxy=self.proxy) as response:
                resp_text = await response.text()
                try:
                    return json.loads(resp_text)
                except Exception as e:
                    logger.error(
                        f"{self.PROVIDER_NAME} upload response is not JSON, "
                        f"status={response.status}, response={resp_text[:500]}"
                    )
                    raise e

    # ==================== 聊天接口 ====================

    def build_tools_prompt(self, tools: list[dict]) -> str:
        tools_prompt = super().build_tools_prompt(tools)
        if not tools_prompt:
            return ""
        return (
            tools_prompt
            + "\n\n"
            + "EaiChat provider note: the available tools above are local client tools. "
              "Do not call or emit EaiChat/server-side function_call messages for these tools. "
              "When a local tool is needed, output only the XML tool_call format described above, "
              "using exactly one listed tool name, then stop."
        )

    def _raise_error_json(self, err) -> None:
        """根据上游错误体抛出 HTTPException —— 供流式 JSON / SSE error 帧使用。

        复用 _chat_with_retry 的账号级重试链路，避免错误被 continue 吞掉后下游收到
        空响应/误判成功。语义对齐 providers/custom.py::_raise_upstream_error。
        """
        if isinstance(err, dict):
            code = err.get("code") or err.get("status") or err.get("status_code")
            code_text = str(code or "").lower()
            try:
                status = int(code) if code is not None else 0
            except (TypeError, ValueError):
                status = 0
            if not (400 <= status < 600):
                if "rate_limit" in code_text or "cooldown" in code_text:
                    status = 429
                else:
                    status = 502
            detail = err.get("message") or err.get("msg") or json.dumps(err, ensure_ascii=False)
        else:
            status = 502
            detail = str(err)
        raise HTTPException(status_code=status, detail=detail)

    async def _do_stream_chat(
            self,
            model_id: str,
            messages: list[dict],
            **kwargs
    ) -> AsyncGenerator[dict, None]:
        """EAI Chat 流式聊天"""
        await self.init_auth()

        if not self.tenant_id:
            raise HTTPException(status_code=500, detail="EaiChat tenant_id 未初始化，请检查认证")

        key_model = EaiChatProvider._model_key_map.get(model_id)
        if not key_model:
            logger.warning(f"[EaiChat] model_id={model_id} 未找到 keyModel 映射，尝试重新获取模型列表")
            await self.fetch_upstream_model_list()
            key_model = EaiChatProvider._model_key_map.get(model_id, model_id)

        logger.debug(f"[EaiChat] stream chat: model_id={model_id}, key_model={key_model}")

        tools = kwargs.get('tools')
        source_messages = self.prepare_provider_messages(
            messages,
            self.build_tools_prompt(tools) if tools else "",
        )

        data = {
            "key_model": key_model,
            "messages": [
                dict(i, verify_id=str(uuid.uuid4()), ref=dict(type="file", file=[]))
                for i in source_messages
            ],
            "stream": True,
            "client_retry": True,
            "web_search": kwargs.get('auto_search', False),
            "tenantId": self.tenant_id,
            "enable_thinking": kwargs.get('thinking_enabled', False),
        }
        self.apply_common_payload_params(data, kwargs)

        url = f"{self.BASE_URL}/ai/portal/v3/openai/chat/completions"
        send_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        headers = self._build_chat_headers(data=send_data)

        conversation_id = None
        try:
            chunk_count = 0
            async for message in self.send_sse_request("POST", url, headers, data=send_data, response_headers_callback=kwargs.get("response_headers_callback"), router_request_headers_callback=kwargs.get("router_request_headers_callback"), router_request_body_callback=kwargs.get("router_request_body_callback"), router_request_path_callback=kwargs.get("router_request_path_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
                if chunk_count == 0:
                    yield {}
                chunk_count += 1
                if not message.strip():
                    continue

                # 检测非 SSE 格式错误响应
                if message.strip().startswith("{"):
                    try:
                        error_text = message.strip()
                        # Some transports escape the SSE terminator before it
                        # reaches the parser (literal ``\\n\\n`` suffix).
                        if error_text.endswith(r"\n\n"):
                            error_text = error_text[:-4].rstrip()
                        error_data = json.loads(error_text)
                        logger.warning(
                            f"[EaiChat] error response: code={error_data.get('code')}, msg={str(error_data.get('message', ''))[:100]}")
                        # 非流式 JSON 错误帧应当作异常抛出，复用上层的账号级重试，
                        # 而不是 continue 吞掉导致下游空响应或误判成功。
                        self._raise_error_json(error_data)
                    except json.JSONDecodeError:
                        pass

                event_type, event_data = self.parse_sse_type(message)
                if not event_data:
                    continue

                # 任何事件只要带 conversation_id 就更新（state 事件 / 内容 chunk 顶层都可能出现）
                conv_id = event_data.get('conversation_id', '')
                if conv_id:
                    conversation_id = conv_id

                choices = event_data.get("choices", [])
                if not choices:
                    # state 事件（begin / generating / complete 等）——但若帧带 error，必须抛异常
                    if isinstance(event_data, dict) and event_data.get("error"):
                        self._raise_error_json(event_data.get("error"))
                    status = event_data.get("status", "")
                    if status:
                        logger.debug(
                            f"[EaiChat] SSE status event: status={status}, conversation_id={conv_id}")
                    continue

                delta = choices[0].get("delta", {})
                content = delta.get("content", "")
                delta_type = delta.get("type", "text")
                tool_calls = delta.get("tool_calls", [])

                # type="thinking" 表示思考内容
                if delta_type == "thinking":
                    if content:
                        yield {"thinking": content, "content": "", "tool_calls": []}
                # reasoning_content (OpenAI 格式兼容)
                elif delta.get("reasoning_content"):
                    yield {"thinking": delta["reasoning_content"], "content": "", "tool_calls": []}
                # tool_calls
                elif tool_calls:
                    # eaichat 返回的 arguments 是 dict，转成 JSON 字符串
                    for tc in tool_calls:
                        func = tc.get("function", {})
                        if isinstance(func.get("arguments"), dict):
                            func["arguments"] = json.dumps(func["arguments"], ensure_ascii=False)
                    yield {"content": "", "thinking": "", "tool_calls": tool_calls}
                # type="text" 或无 type，常规内容
                elif content:
                    yield {"content": content, "thinking": "", "tool_calls": []}

                # 日志记录状态
                status = event_data.get("status", "")
                if status in ("complete", "generating"):
                    logger.debug(
                        f"[EaiChat] SSE: status={status}, conversation_id={event_data.get('conversation_id', '')}")
        except HTTPException as e:
            if e.status_code == 500:
                try:
                    detail = json.loads(e.detail) if isinstance(e.detail, str) else e.detail
                    if detail.get("resultCode") == 1000 and "系统繁忙" in str(detail.get("resultMsg", "")):
                        raise HTTPException(status_code=429, detail=e.detail)
                except (json.JSONDecodeError, AttributeError):
                    pass
            raise e
        finally:
            if conversation_id:
                asyncio.create_task(self._delete_conversation(conversation_id))

    async def _do_non_stream_chat(
            self,
            model_id: str,
            messages: list[dict],
            **kwargs
    ) -> dict:
        """EAI Chat 非流式聊天"""
        await self.init_auth()

        if not self.tenant_id:
            raise HTTPException(status_code=500, detail="EaiChat tenant_id 未初始化，请检查认证")

        key_model = EaiChatProvider._model_key_map.get(model_id)
        if not key_model:
            logger.warning(f"[EaiChat] model_id={model_id} 未找到 keyModel 映射，尝试重新获取模型列表")
            await self.fetch_upstream_model_list()
            key_model = EaiChatProvider._model_key_map.get(model_id, model_id)

        logger.debug(f"[EaiChat] non-stream chat: model_id={model_id}, key_model={key_model}")

        tools = kwargs.get('tools')
        source_messages = self.prepare_provider_messages(
            messages,
            self.build_tools_prompt(tools) if tools else "",
        )

        data = {
            "key_model": key_model,
            "messages": [
                dict(i, verify_id=str(uuid.uuid4()), ref=dict(type="file", file=[]))
                for i in source_messages
            ],
            "stream": True,
            "client_retry": False,
            "web_search": kwargs.get('auto_search', False),
            "tenantId": self.tenant_id,
            "enable_thinking": kwargs.get('thinking_enabled', False),
        }
        self.apply_common_payload_params(data, kwargs)

        url = f"{self.BASE_URL}/ai/portal/v3/openai/chat/completions"
        send_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        headers = self._build_chat_headers(data=send_data)

        full_content = ""
        full_thinking = ""
        full_tool_calls = []
        conversation_id = None

        try:
            async for message in self.send_sse_request("POST", url, headers, data=send_data, response_headers_callback=kwargs.get("response_headers_callback"), router_request_headers_callback=kwargs.get("router_request_headers_callback"), router_request_body_callback=kwargs.get("router_request_body_callback"), router_request_path_callback=kwargs.get("router_request_path_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
                if not message.strip():
                    continue

                # 检测非 SSE 格式错误响应
                if message.strip().startswith("{"):
                    try:
                        error_data = json.loads(message.strip())
                        logger.warning(
                            f"[EaiChat] error response: code={error_data.get('code')}, msg={str(error_data.get('message', ''))[:100]}")
                        # 非流式 JSON 错误帧也应当作异常抛出，避免被 continue 吞掉
                        # 后拼出一个空响应返回给客户端（误判成功）。
                        self._raise_error_json(error_data)
                    except json.JSONDecodeError:
                        pass

                event_type, event_data = self.parse_sse_type(message)
                if not event_data:
                    continue

                # 任何事件只要带 conversation_id 就更新（state 事件 / 内容 chunk 顶层都可能出现）
                conv_id = event_data.get('conversation_id', '')
                if conv_id:
                    conversation_id = conv_id

                choices = event_data.get("choices", [])
                if not choices:
                    # state 事件——但若帧带 error，必须抛异常
                    if isinstance(event_data, dict) and event_data.get("error"):
                        self._raise_error_json(event_data.get("error"))
                    continue

                # 非流式响应用 message，流式用 delta，两者都尝试
                delta = choices[0].get("delta") or choices[0].get("message", {})
                content = delta.get("content", "")
                delta_type = delta.get("type", "text")
                tool_calls = delta.get("tool_calls", [])

                if delta_type == "thinking":
                    full_thinking += content
                elif delta.get("reasoning_content"):
                    full_thinking += delta["reasoning_content"]
                elif tool_calls:
                    full_tool_calls.extend(tool_calls)
                elif content:
                    full_content += content
        except HTTPException as e:
            if e.status_code == 500:
                try:
                    detail = json.loads(e.detail) if isinstance(e.detail, str) else e.detail
                    if detail.get("resultCode") == 1000 and "系统繁忙" in str(detail.get("resultMsg", "")):
                        raise HTTPException(status_code=429, detail=e.detail)
                except (json.JSONDecodeError, AttributeError):
                    pass
            raise e
        finally:
            if conversation_id:
                asyncio.create_task(self._delete_conversation(conversation_id))

        logger.debug(
            f"[EaiChat] non-stream result: content_len={len(full_content)}, thinking_len={len(full_thinking)}, tool_calls={len(full_tool_calls)}")

        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)
        if parsed_tool_calls:
            full_tool_calls.extend(parsed_tool_calls)

        all_tool_calls = full_tool_calls if full_tool_calls else (parsed_tool_calls or None)

        completion_id = generate_completion_id()
        response = self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=all_tool_calls
        )
        # 上游不返回 token 统计，build_openai_response 的 usage 恒为全 0。
        # 全 0 usage 会在主链路校验阶段被删除，导致渠道请求日志拿不到可估算的
        # 响应体、最终记 0。这里按本次真实输入/输出内容自行估算补齐。
        if not _usage_has_tokens(response.get("usage")):
            response["usage"] = estimate_usage(
                {"messages": messages, "tools": tools},
                response,
            )
        return response

    # ==================== 内部方法 ====================
    def _build_chat_headers(self, params=None, data=None, is_signature=True) -> dict:
        """构建聊天请求 headers"""
        headers = dict(self.DEFAULT_HEADERS)
        headers.update(self.EAI_HEADERS)
        headers['Content-Type'] = 'application/json'
        headers['X-Eai-Tenant-id'] = str(self.tenant_id)
        headers['X-Client-Trace-Id'] = str(uuid.uuid4())
        headers['X-Eai-Xuid'] = f"pubweb_{self.xuid}"
        # 4. 计算 MD5 哈希
        if is_signature:
            headers['Web-Random'] = random_str = uuid.uuid4().hex[:8]
            headers['Web-Timestamp'] = timestamp = str(int(time.time() * 1000) + 1)
            headers['Cookie'] = f'YL-Token={self.token};YL-Ssid={self.ssid}; '
            # signature = self.generate_signature(random_str, timestamp, params, data)
            # headers['Web-Signature'] = signature
        return headers

    def generate_signature(self, random_str, timestamp, params=None, data=None):
        # 1. 参数排序拼接
        param_str = ""
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            sorted_params = sorted(filtered.items(), key=lambda x: x[0])
            param_str = "&".join(f"{k}={v}" for k, v in sorted_params)

        # 2. data 的 MD5
        data_md5 = ""
        if data:
            data_md5 = hashlib.md5(data.encode('utf-8')).hexdigest()

        # 3. 拼接
        combined = param_str
        if data_md5:
            combined = f"{combined}&{data_md5}" if combined else data_md5

        # 4. 构建签名字符串
        if combined:
            sign_str = f"{combined}&{self.sk}&{timestamp}&{random_str}"
        else:
            sign_str = f"{self.sk}&{timestamp}&{random_str}"

        # 5. SHA256
        sign = hashlib.sha256(sign_str.encode('utf-8')).hexdigest()

        return sign

    async def _delete_conversation(self, conversation_id: str):
        """异步删除单个对话，不影响前端响应"""
        try:
            params = {'conversationId': conversation_id}
            resp = await self.send_request("GET", "/ai/portal/v2/openai/chat/removeConversation", params)
            if resp.get('resultCode') == 0:
                logger.debug(f"[EaiChat] 删除对话成功: {conversation_id}")
            else:
                logger.warning(f"[EaiChat] 删除对话失败: {conversation_id}, resp={resp}")
        except Exception as e:
            logger.warning(f"[EaiChat] 删除对话异常: {conversation_id}, error={e}")

    # ==================== 清除对话 ====================
    async def clear_conversations(self, max_age_hours: int = 2):
        """清除所有对话（需通过类级别锁调用，确保同一渠道不并发）

        Args:
            max_age_hours: EaiChat 不支持按时间清除，此参数忽略

        Returns:
            删除的对话数量（成功返回 1，失败返回 0）
        """
        params = {'isClearAll': 'true'}
        resp = await self.send_request("GET", "/ai/portal/v2/openai/chat/removeConversation", params)
        if resp.get('resultCode') != 0:
            logger.error(f"{self.username}清除历史对话失败")
        return 1 if resp.get('resultCode') == 0 else 0

    async def login(self):
        ticket = await JdbcClient.redis.get(f'{self.redis_prefix}:ticket')
        token = await JdbcClient.redis.get(f'{self.redis_prefix}:token')
        ssid = await JdbcClient.redis.get(f'{self.redis_prefix}:ssid')
        # if token is not None and sk is not None:
        if ssid is not None and token is not None:
            self.token = token
            self.ssid = ssid
            if await self.check_me():
                return
            self.token = None
            self.ssid = None
        if ticket is None:
            ticket = await self.get_ticket()
            token, ssid = await self.ticket_authorize(ticket)
        else:
            token, ssid = await self.ticket_authorize(ticket)
            if token is None:
                ticket = await self.get_ticket()
                token, ssid = await self.ticket_authorize(ticket)
        if token is None:
            raise TypeError(f'{self.username}登录失败，获取token失败')
        self.token = token
        self.ssid = ssid

    async def get_ticket(self):
        url = self.LOGIN_URL + "/cloudB/dy/iam/api/auth/iam/login"
        headers = {
            'User-Agent': user_agent,
            'X-Timezone': 'Asia/Shanghai',
            'Referer': 'https://desk.ctyun.cn/cloudB/dy/iam/',
            'cookie': 'ssoClient-returnUrl=https://eaichat.ctyun.cn:443/chat/#/aichat',
            'Origin': 'https://eaichat.ctyun.cn/',
        }
        code = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
        data = {
            'deviceCode': f"iam:{code}",
            'deviceName': "iam:web",
            'password': hashlib.sha256(self.password.encode('utf-8')).hexdigest(),
            'userAccount': self.username,
        }
        async with self._make_session() as session:
            async with session.post(url, headers=headers, json=data, proxy=self.proxy) as response:
                resp_text = await response.text()
                resp = json.loads(resp_text)
                if resp.get('code') != 0:
                    logger.debug(resp)
                    raise TypeError(f'登录错误：{resp.get("msg", "未知原因")}')
                return_url = resp['data']['returnUrl']
                ticket = self.extract_ticket(return_url)
                await JdbcClient.redis.set(f'{self.redis_prefix}:ticket', ticket, ex=30 * 24 * 3600)
                return ticket

    @staticmethod
    def extract_ticket(url):
        """
        从包含片段标识符的URL中提取ticket参数的值
        """
        # 解析URL
        parsed = urlparse(url)
        # 获取片段部分（#之后的内容）
        fragment = parsed.fragment
        # 片段格式为 "/aichat?ticket=ST-xxx"，分离路径和查询字符串
        if '?' in fragment:
            # 取?之后的部分作为查询字符串
            query_string = fragment.split('?', 1)[1]
            # 解析查询参数
            params = parse_qs(query_string)
            # 返回ticket的第一个值
            return params.get('ticket', [None])[0]
        return None

    async def ticket_authorize(self, ticket):
        # sys_info = await self.get_sys_info()
        # ssopk, ssopkid = sys_info['ssopk'], sys_info['ssopkid']
        # raw_client_key, client_key = self.generate_client_key(ssopk)

        data = {
            'loginType': 'iamTicket',
            'clientId': 'eaiapp',
            'iamTicket': ticket,
            'redirectUri': 'https://eaichat.ctyun.cn:443/chat/#/aichat',
            # 'clientKeyId': ssopkid,
            # 'clientKey': client_key
        }
        headers = self._build_chat_headers()
        headers['Content-Type'] = 'application/x-www-form-urlencoded;charset=UTF-8'
        url = self.BASE_URL + "/sso/login/v2/iam/ticketAuthorize"
        async with self._make_session() as session:
            async with session.post(url, headers=headers, proxy=self.proxy, data=data) as response:
                resp_text = await response.text()
                resp = json.loads(resp_text)
                if resp.get('resultCode') != 0:
                    return None, None
                # sessionKey = resp['data']['sessionKey']
                token = response.cookies.get('YL-Token').value
                ssid = response.cookies.get('YL-Ssid').value
        # sk = self.decrypt_skcache(sessionKey, raw_client_key)
        await JdbcClient.redis.set(f'{self.redis_prefix}:token', token, ex=7 * 24 * 3600)
        if ssid:
            await JdbcClient.redis.set(f'{self.redis_prefix}:ssid', ssid, ex=7 * 24 * 3600)
        logger.debug(f"{self.username} 账号登录成功")
        return token, ssid

    async def get_sys_info(self):
        headers = self._build_chat_headers()
        url = self.GWY_URL + "/server/eaiSysInfo"
        async with self._make_session() as session:
            async with session.get(url, headers=headers, proxy=self.proxy) as response:
                resp_text = await response.text()
                return json.loads(self.decrypt_sysinfo(json.loads(resp_text)['data']))['sso']

    @classmethod
    def decrypt_sysinfo(cls, encrypted_str):
        key = b'chinatelecom@cnn'   # 固定密钥（16字节）
        cipher = AES.new(key, AES.MODE_ECB)
        # 直接对 Base64 解码后的数据进行解密
        raw = base64.b64decode(encrypted_str)
        decrypted = cipher.decrypt(raw)
        # 去掉 PKCS7 填充
        plaintext = unpad(decrypted, AES.block_size)
        return plaintext.decode('utf-8')

    @staticmethod
    def generate_client_key(ssopk_pem: str) -> tuple[str, str]:
        """
        生成 clientKey 和对应的 raw_client_key。
        自动处理 PEM 格式问题。
        """
        # 1. 生成 16 位随机明文
        alphabet = string.ascii_letters + string.digits
        raw_client_key = ''.join(secrets.choice(alphabet) for _ in range(16))

        # 2. 自动修复 PEM 格式
        pem_header = "-----BEGIN PUBLIC KEY-----"
        pem_footer = "-----END PUBLIC KEY-----"
        if not ssopk_pem.startswith(pem_header):
            ssopk_pem = pem_header + "\n" + ssopk_pem
        if not ssopk_pem.endswith(pem_footer):
            ssopk_pem = ssopk_pem + "\n" + pem_footer

        # 3. 加载公钥并加密
        public_key = serialization.load_pem_public_key(ssopk_pem.encode())
        encrypted = public_key.encrypt(
            raw_client_key.encode('utf-8'),
            padding.PKCS1v15()
        )

        return raw_client_key, encrypted.hex()

    @classmethod
    def decrypt_skcache(cls, skcache_base64, client_key):
        key = client_key.encode('utf-8')
        ciphertext = base64.b64decode(skcache_base64)
        cipher = AES.new(key, AES.MODE_ECB)
        plaintext = unpad(cipher.decrypt(ciphertext), AES.block_size)
        return plaintext.decode('utf-8')



