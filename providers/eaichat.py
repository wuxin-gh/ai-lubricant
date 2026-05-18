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
from providers.base import BaseProvider
from message_utils import generate_completion_id
from model_metadata import apply_model_metadata
from rd import JdbcClient

user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"


class EaiChatProvider(BaseProvider):
    """天翼云 EAI Chat 模型提供商"""

    BASE_URL = "https://eaichat.ctyun.cn"
    LOGIN_URL = "https://desk.ctyun.cn"
    GWY_URL = 'https://gwyilian.ctyun.cn'
    PROVIDER_NAME = "eaichat"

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
        'X-Eai-Version': '202050902',
        'X-User-Agent': user_agent,
        'Yl-Main-Version': '202050902',
        'Yl-Product-Id': '5',
        "X-Eai-Env-Code": "",
        "X-Eai-Gw-Code": ""
    }

    def __init__(self, username: str, password: str, proxy: str = None, **extra):
        super().__init__(username, password, proxy)
        # cookie 参数直接从配置读取
        self.tenant_id = ''
        self.xuid = uuid.uuid4()
        self.token = None
        self.sk = None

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
        """初始化认证 - 直接使用配置中的 cookie"""
        if self.sk is None or self.token is None:
            await self.login()
        if self.tenant_id is None:
            self.tenant_id = await self.get_tenant_info()
        if is_check:
            return await self.check_auth()
        return True

    def is_init(self):
        return self.token is not None and self.tenant_id is not None

    async def check_auth(self) -> bool:
        """检查认证状态"""
        if self.token is not None and self.tenant_id is not None:
            return await self.check_me()
        return False

    async def check_me(self):
        resp = await self.send_request('GET', '/ai/portal/wenc/v1/user/queryUserInfo', is_auth=False)
        return resp['resultCode'] == 0

    async def send_request(self, method, path, params=None, data=None, is_auth=True):
        if is_auth:
            await self.init_auth()
        url = f"{self.BASE_URL}{path}"
        headers = self._build_chat_headers(params, data)
        async with aiohttp.ClientSession() as session:
            async with session.request(method, url, headers=headers, params=params, proxy=self.proxy,
                                       json=data) as response:
                resp_text = await response.text()
                try:
                    return json.loads(resp_text)
                except Exception as e:
                    headers_text = json.dumps(headers, ensure_ascii=False)[:200]
                    # headers_text = json.dumps(headers, ensure_ascii=False)
                    params_text = json.dumps(params, ensure_ascii=False)[:200]
                    data_text = json.dumps(data, ensure_ascii=False)[:200]
                    logger.debug(f"{path}, {headers_text = }, \n{params_text = }, \n{data_text = }")
                    logger.error(f"{self.PROVIDER_NAME} 响应非 JSON 数据, 状态码: {response.status}, 返回: {resp_text}")
                    raise e

    # ==================== 模型列表 ====================
    # 模型ID别名映射：将渠道返回的原始模型ID映射为友好的别名
    MODEL_ALIAS_MAP: dict[str, str] = {
        # DeepSeek 系列
        "deepseek-v4-hw-api": "deepseek-v4-pro",
        "deepseek-v4-api": "deepseek-v4-pro",
        "sglang-deepseek-v4-self-api": "deepseek-v4-pro",
        "deepseek-v4-ctyunmass-api": "deepseek-v4-pro",
        "baidu-deepseek": "deepseek-v3.2",
        "siliconflow-deepseek-reasoner": "deepseek-v3.2",
        "hs-deepseek-r1": "deepseek-v3.2",
        "ctyun-deepseek-v3.2": "deepseek-v3.2",
        # GLM 系列
        "glm-5": "glm-5",
        "ctyun-glm5": "glm-5",
        "ctyun-glm5-20260312-api": "glm-5",
        # Qwen 系列
        "qwen3.5-plus": "qwen3.5-plus",
        "ctyun-qwen3.5": "qwen3.5-plus",
        "ctyun-qwen3.5-plus": "qwen3.5-plus",
        "qwen3:30b": "qwen3-32b",
        "qwen3:32b": "qwen3-32b",
    }

    async def fetch_model_list(self) -> list[dict]:
        """获取模型列表"""
        params = {'type': 'all'}
        resp = await self.send_request("GET", "/ai/portal/wenc/v2/openai/chat/queryModels", params)
        model_list = resp.get('data', [])

        models = []
        seen_aliases = set()
        EaiChatProvider._model_key_map.clear()

        for m in model_list:
            raw_model = m.get('model', '')
            key_model = m.get('keyModel', '')
            model_name = m.get('modelName', m.get('name', ''))

            if not raw_model:
                continue

            # 解析 model 字段: "id1,id2;weight1,weight2" -> 提取模型ID列表
            model_ids = raw_model.split(';')[0].split(',') if ';' in raw_model else raw_model.split(',')

            for mid in model_ids:
                mid = mid.strip()
                if not mid:
                    continue

                # 获取别名
                alias = self.MODEL_ALIAS_MAP.get(mid, mid)

                if alias in seen_aliases:
                    # 已存在，追加 keyModel 映射
                    if mid not in EaiChatProvider._model_key_map:
                        EaiChatProvider._model_key_map[mid] = key_model
                    continue

                seen_aliases.add(alias)
                EaiChatProvider._model_key_map[mid] = key_model
                # 别名也映射到同一个 keyModel
                if alias != mid:
                    EaiChatProvider._model_key_map[alias] = key_model

                metadata = {}
                try:
                    metadata = json.loads(m.get('metadata', '{}'))
                except (json.JSONDecodeError, TypeError):
                    pass

                model = {
                    "id": alias,
                    "name": model_name or alias,
                    "owned_by": "eaichat",
                    "created": int(time.time()),
                    "object": "model",
                    "auto_thinking": metadata.get('hasThinkMode', False),
                    "capabilities": {},
                }
                models.append(apply_model_metadata(self.PROVIDER_NAME, model))

        logger.info(f"[EaiChat] 获取到 {len(models)} 个模型, keyModel映射: {EaiChatProvider._model_key_map}")
        return models

    async def get_tenant_info(self):
        resp = await self.send_request("GET", "/ai/portal/wenc/v2/user/queryUserTenantInfo")
        return resp['data']['data'][0]['tenantId']

    # ==================== 聊天接口 ====================
    async def _do_stream_chat(
            self,
            model_id: str,
            messages: list[dict],
            **kwargs
    ) -> AsyncGenerator[dict, None]:
        """EAI Chat 流式聊天"""
        await self.init_auth()

        key_model = EaiChatProvider._model_key_map.get(model_id)
        if not key_model:
            logger.warning(f"[EaiChat] model_id={model_id} 未找到 keyModel 映射，尝试重新获取模型列表")
            await self.fetch_model_list()
            key_model = EaiChatProvider._model_key_map.get(model_id, model_id)

        logger.debug(f"[EaiChat] stream chat: model_id={model_id}, key_model={key_model}")

        # 合并消息
        tools = kwargs.get('tools')

        data = {
            "key_model": key_model,
            "messages": [
                dict(i, verify_id=str(uuid.uuid4()), ref=dict(type="file", file=[]))
                for i in messages
            ],
            "stream": True,
            "client_retry": True,
            "web_search": kwargs.get('auto_search', False),
            "tenantId": self.tenant_id,
            "tools": tools,
            "enable_thinking": kwargs.get('thinking_enabled', False),
        }
        self.apply_common_payload_params(data, kwargs)

        url = f"{self.BASE_URL}/ai/portal/wenc/v3/openai/chat/completions"
        send_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        headers = self._build_chat_headers(data=send_data)

        conversation_id = None
        try:
            chunk_count = 0
            async for message in self.send_sse_request("POST", url, headers, data=send_data, response_headers_callback=kwargs.get("response_headers_callback"), router_request_body_callback=kwargs.get("router_request_body_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
                if chunk_count == 0:
                    yield {}
                chunk_count += 1
                logger.debug(f"[EaiChat] SSE raw: {message[:300]}")

                if not message.strip():
                    continue

                # 检测非 SSE 格式错误响应
                if message.strip().startswith("{"):
                    try:
                        error_data = json.loads(message.strip())
                        logger.warning(
                            f"[EaiChat] error response: code={error_data.get('code')}, msg={str(error_data.get('message', ''))[:100]}")
                        continue
                    except json.JSONDecodeError:
                        pass

                event_type, event_data = self.parse_sse_type(message)
                if not event_data:
                    continue

                choices = event_data.get("choices", [])
                if not choices:
                    # 可能是状态事件（如 conversation_id, status 等）
                    status = event_data.get("status", "")
                    if status:
                        conv_id = event_data.get('conversation_id', '')
                        if conv_id:
                            conversation_id = conv_id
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

        key_model = EaiChatProvider._model_key_map.get(model_id)
        if not key_model:
            logger.warning(f"[EaiChat] model_id={model_id} 未找到 keyModel 映射，尝试重新获取模型列表")
            await self.fetch_model_list()
            key_model = EaiChatProvider._model_key_map.get(model_id, model_id)

        logger.debug(f"[EaiChat] non-stream chat: model_id={model_id}, key_model={key_model}")

        tools = kwargs.get('tools')

        data = {
            "key_model": key_model,
            "messages": [
                dict(i, verify_id=str(uuid.uuid4()), ref=dict(type="file", file=[]))
                for i in messages
            ],
            "stream": False,
            "client_retry": False,
            "web_search": kwargs.get('auto_search', False),
            "tenantId": self.tenant_id,
            "tools": tools,
            "enable_thinking": kwargs.get('thinking_enabled', False),
        }
        self.apply_common_payload_params(data, kwargs)

        url = f"{self.BASE_URL}/ai/portal/wenc/v3/openai/chat/completions"
        send_data = json.dumps(data, separators=(',', ':'), ensure_ascii=False)
        headers = self._build_chat_headers(data=send_data)

        logger.debug(f"[EaiChat] non-stream request body: {send_data[:500]}")

        full_content = ""
        full_thinking = ""
        full_tool_calls = []
        conversation_id = None

        try:
            async for message in self.send_sse_request("POST", url, headers, data=send_data, response_headers_callback=kwargs.get("response_headers_callback"), router_request_body_callback=kwargs.get("router_request_body_callback"), router_response_body_callback=kwargs.get("router_response_body_callback")):
                logger.debug(f"[EaiChat] non-stream SSE raw: {message[:300]}")

                if not message.strip():
                    continue

                # 检测非 SSE 格式错误响应
                if message.strip().startswith("{"):
                    try:
                        error_data = json.loads(message.strip())
                        logger.warning(
                            f"[EaiChat] error response: code={error_data.get('code')}, msg={str(error_data.get('message', ''))[:100]}")
                        continue
                    except json.JSONDecodeError:
                        logger.debug(message)
                        pass

                event_type, event_data = self.parse_sse_type(message)
                if not event_data:
                    continue

                choices = event_data.get("choices", [])
                if not choices:
                    conv_id = event_data.get('conversation_id', '')
                    if conv_id:
                        conversation_id = conv_id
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
        return self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=all_tool_calls
        )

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
            headers['Cookie'] = f'YL-Token={self.token};'
            signature = self.generate_signature(random_str, timestamp, params, data)
            headers['Web-Signature'] = signature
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
            resp = await self.send_request("GET", "/ai/portal/wenc/v2/openai/chat/removeConversation", params)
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
        resp = await self.send_request("GET", "/ai/portal/wenc/v2/openai/chat/removeConversation", params)
        if resp.get('resultCode') != 0:
            logger.error(f"{self.username}清除历史对话失败")
        return 1 if resp.get('resultCode') == 0 else 0

    async def login(self):
        ticket = await JdbcClient.redis.get(f'{self.redis_prefix}:ticket')
        token = await JdbcClient.redis.get(f'{self.redis_prefix}:token')
        sk = await JdbcClient.redis.get(f'{self.redis_prefix}:sk')
        if token is not None and sk is not None:
            self.token = token
            self.sk = sk
            if await self.check_me():
                return
            self.token = None
            self.sk = None
        logger.debug(f"{ticket = }, {token = }, {sk = }")
        if ticket is None:
            ticket = await self.get_ticket()
            token, sk = await self.ticket_authorize(ticket)
        else:
            token, sk = await self.ticket_authorize(ticket)
            if token is None:
                ticket = await self.get_ticket()
                token, sk = await self.ticket_authorize(ticket)
        if token is None:
            raise TypeError(f'{self.username}登录失败，获取token失败')
        self.token = token
        self.sk = sk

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
        async with aiohttp.ClientSession() as session:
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
        sys_info = await self.get_sys_info()
        ssopk, ssopkid = sys_info['ssopk'], sys_info['ssopkid']
        raw_client_key, client_key = self.generate_client_key(ssopk)

        data = {
            'loginType': 'iamTicket',
            'clientId': 'eaiapp',
            'iamTicket': ticket,
            'redirectUri': 'https://eaichat.ctyun.cn:443/chat/#/aichat',
            'clientKeyId': ssopkid,
            'clientKey': client_key
        }
        headers = self._build_chat_headers()
        headers['Content-Type'] = 'application/x-www-form-urlencoded;charset=UTF-8'
        url = self.BASE_URL + "/sso/login/v2/iam/ticketAuthorize"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, proxy=self.proxy, data=data) as response:
                resp_text = await response.text()
                resp = json.loads(resp_text)
                if resp.get('resultCode') != 0:
                    return None, None
                sessionKey = resp['data']['sessionKey']
                token = response.cookies.get('YL-Token').value
        sk = self.decrypt_skcache(sessionKey, raw_client_key)
        await JdbcClient.redis.set(f'model-api:eaichat:{self.username}:token', token, ex=7 * 24 * 3600)
        await JdbcClient.redis.set(f'model-api:eaichat:{self.username}:sk', sk, ex=7 * 24 * 3600)
        logger.debug(f"{self.username} 账号登录成功")
        return token, sk

    async def get_sys_info(self):
        headers = self._build_chat_headers()
        url = self.GWY_URL + "/server/eaiSysInfo"
        async with aiohttp.ClientSession() as session:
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


async def main():
    token = "eyJraWQiOiJIUzI1Ni0yMDIzLTA2LTEzLTAwIiwidHlwIjoiSldUIiwiYWxnIjoiSFMyNTYifQ.eyJjbGllbnRJZCI6ImVhaWFwcCIsInJvbGUiOiJsb2dpblVzZXIiLCJwcm9kdWN0SWQiOjUsInJlc291cmNlIjoid2ViIiwiaXNzIjoiY3RnLnlpbGlhbi5zc28iLCJpYW1FbnZJZCI6MCwiZXhwIjoxNzc3OTkwOTY3LCJ0b2tlbiI6IllMLVNTT0lBTS1hMDIzOTY0YTU1MjQ0MGY1ODRhZmU1M2ZjNmQxZDNmZiJ9.KJR617glGGIvRix7-X_zx-ZQV8j9oxjcL8P4RvdG0hQ"
    sk = "b95852060ab241f8aa4b99af55aaeadf"
    USERNAME = "18668172265"
    password = 'A@1866817'

    await JdbcClient.ping()

    provider = EaiChatProvider(
        username=USERNAME,
        password=password,
    )
    print(await provider.init_auth())
    print(await provider.check_auth())

    await provider.clear_conversations()

    # 2. 获取模型列表
    print("=" * 60)
    print("Step 2: 获取模型列表")
    print("=" * 60)
    models = await provider.fetch_model_list()
    print(f"✅ 获取到 {len(models)} 个模型({[i['name'] for i in models]})")
    logger.debug(models)

    print("=" * 60)
    print("Step 4: 流式聊天测试")
    print("=" * 60)

    test_model = models[0]['id']
    # test_messages = [{"role": "user", "content": "你好，请简单介绍一下你自己"}]
    test_messages = [
        {"role": "system", "content": "你是一个专业的Python编程助手"},
        {"role": "user", "content": "什么是装饰器？"},
        {"role": "assistant", "content": "装饰器是Python中一种用于修改函数行为的语法糖..."},
        {"role": "user", "content": "请给我一个简单的装饰器示例"}
    ]

    test_messages = [{"role": "user", "content": "今天北京天气怎么样？"}]

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气信息",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称，如：北京、上海"
                        },
                        "unit": {
                            "type": "string",
                            "enum": ["celsius", "fahrenheit"],
                            "description": "温度单位"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]

    print(f"  测试模型: {test_model}")
    print(f"  测试消息: {test_messages}")
    print(f"  开始流式输出:\n")

    try:
        full_content = ""
        full_thinking = ""
        async for chunk in provider.chat(test_model, test_messages, tools=tools):
            logger.debug(chunk)
            if chunk.get("thinking"):
                full_thinking += chunk["thinking"]
                print(f"[思考] {chunk['thinking']}")
            if chunk.get("content"):
                full_content += chunk["content"]
                print(f"[内容] {chunk['content']}")
        print(f"\n✅ 流式聊天完成")
        print(f"  总内容长度: {len(full_content)}")
        print(f"  总思考长度: {len(full_thinking)}")
    except Exception as e:
        print(f"❌ 流式聊天失败: {traceback.format_exc()}")

    # 5. 清除对话
    print("=" * 60)
    print("Step 5: 清除所有对话")
    print("=" * 60)
    try:
        result = await provider.clear_conversations()
        print(f"✅ 清除对话结果: {result}")
    except Exception as e:
        print(f"❌ 清除对话失败: {e}")


# ==================== 调试脚本 ====================
if __name__ == "__main__":
    # print(decrypt_skcache('HqvXq1qdIFoStTw0r0v39B6/Lz7HaQhKDjADU0Ou4nn2pwMaeU5xCWjHO9Si z5nw', "8St~O?{;,sc}~+4v"))
    # print(decrypt_sysinfo("39BvvmrbP7UzKvS7u4zsITtar4Oh4F77EZ7X3ED05oEwQOoKFR62UhOq+vAHVYfEvNOjg8NCRPYl\r\nyLrsAdH0VGmJpnoMlevBPBgCF7KdXX6SPQZveecfnLWCwaAufErkXTx2FA5sEpCfQdSlbDOScg3j\r\nxqHUY6BymMuYpqvHUAjTgkI+3TsksbcZu/1gvUE32DJominenAoesMNJxzusNVg8yADPWaGIqc/F\r\ndrXvW6/Q1NxBvISt6qNeyE5oGGe1FNrrz0Orh4R8HwsqSF73iKK+naShI2jg99jouaQD0H4ed7FY\r\naaD9+rBnJvndMqaxGCnIF5fPV9hUnX+YNVEzKJsEqbJDCp014BC/XUhKF/IkvaGIWlxrIC+wxjrL\r\nkekoDoVrdAhbTEvzrOppGxJ3xEaBRVHWwZMQmW7Hnuh8URMKgFvVM1vGAoMnRL+T59xNT72NqvMC\r\niHGyF4ouWv8DEztar4Oh4F77EZ7X3ED05oEwQOoKFR62UhOq+vAHVYfEvNOjg8NCRPYlyLrsAdH0\r\nVGmJpnoMlevBPBgCF7KdXX6XCeK05gtV/a76tFLnIgHfmbLC3Bqx+LY7b4Y+mO5+I3IWvsX9M8px\r\nZN9eLLctZqn1fqUtMXMuypHaeH5xI+M8NiORaH/zUOUyOGZjzl4+pxKtQHrPZoC4xRSVqD1ilclo\r\n78kpIS0nDFMhA/76svHN0HU9jUVjFqR+9b0Cudr6449DBayJS4R5T5TAAZwTdGCpCBBQjxvSbqQ3\r\n1cTgBKKqBB+myxNkv1eXNFo0OTmoF0vsN8TmoIcCuUQ0bfcv6xcGcJlOZI2+rK5b28ORP94Q3thN\r\njQpMUsmMaWoWrRLlxK5nKIYjEYf3tW1JEs18Gof9lR6bsoEcA6UKtmB2fXws2+dsDbkKY2Wsh26D\r\nJUfOvZULbu2OZ1GXWDVr6fFm5KQhUJ/adYKo4MOO8FGQZEDB3UU7gjc21bi6nKRe5dviYD2PehQg\r\nJ8On5se59TzDSCdAAInLXILJ1TaOz1ZLRLaPLmqEbt+E0lzsX+BCHUjM24m+bCRlbFP0bULPm5vN\r\naBOGkz5GaXrsFrC4FRgEEpn/vpUePRtCQVfwimCjKLOUFg=="))
    asyncio.run(main())
