"""天翼云 EAI Chat 模型提供商"""
import asyncio
import hashlib
import json
import time
import traceback
import uuid
from typing import AsyncGenerator

import aiohttp
from loguru import logger

from providers.base import BaseProvider
from message_utils import generate_completion_id


class EaiChatProvider(BaseProvider):
    """天翼云 EAI Chat 模型提供商"""

    BASE_URL = "https://eaichat.ctyun.cn"
    PROVIDER_NAME = "eaichat"

    # 类级别共享：模型 keyModel 映射 & 清除对话锁
    _model_key_map: dict[str, str] = {}
    _clear_lock: asyncio.Lock = None

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
        'X-Timezone': 'Asia/Shanghai',
        # 'Referer': 'https://eaichat.ctyun.cn/',
        'Referer': 'https://eaichat.ctyun.cn/chat/',
        'Origin': 'https://eaichat.ctyun.cn/',
    }

    EAI_HEADERS = {
        'X-Eai-Env': 'pubWeb',
        'X-Eai-Env-Code': 'x-eai-gw-code',
        'X-Eai-Mode': 'eai',
        'X-Eai-Source': 'web-eai',
        'X-Eai-Tenant-id': '250432',
        'X-Eai-Version': '202050902',
        'X-User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
        'Yl-Main-Version': '202050902',
        'Yl-Product-Id': '5',
        "x-eai-env-code": "",
        "x-eai-gw-code": ""
    }

    def __init__(self, username: str, password: str, proxy: str = None, **extra):
        super().__init__(username, password, proxy)
        # cookie 参数直接从配置读取
        self.yl_token = extra.get('yl_token')
        self.yl_ssid = extra.get('yl_ssid')
        self.tenant_id = extra.get('tenant_id')
        self.ai_token = extra.get('ai_token')

    @classmethod
    def get_clear_lock(cls) -> asyncio.Lock:
        """获取清除对话的类级别锁"""
        if cls._clear_lock is None:
            cls._clear_lock = asyncio.Lock()
        return cls._clear_lock

    # ==================== 认证相关 ====================
    async def init_auth(self, is_check: bool = False) -> bool:
        """初始化认证 - 直接使用配置中的 cookie"""
        if not self.yl_token:
            logger.error(f"[EaiChat] {self.username} 缺少 yl_token 配置")
            raise Exception(f"EaiChat 账号 {self.username} 缺少 yl_token 配置")
        logger.debug(f"[EaiChat] {self.username} 使用配置 cookie: yl_token={self.yl_token[:30]}..., yl_ssid={self.yl_ssid[:30] if self.yl_ssid else 'None'}..., tenant_id={self.tenant_id}")
        return True

    async def check_auth(self) -> bool:
        """检查认证状态"""
        return self.yl_token is not None

    # ==================== 模型列表 ====================
    async def fetch_model_list(self) -> list[dict]:
        """获取模型列表"""
        await self.init_auth()

        params = {'type': 'all'}
        url = f"{self.BASE_URL}/ai/portal/wenc/v2/openai/chat/queryModels"
        headers = self._build_chat_headers(params)

        logger.debug(f"[EaiChat] {self.username} 获取模型列表")

        async with aiohttp.ClientSession() as session:
            logger.debug(f"{url}\nparams: {params},headers: {json.dumps(headers, ensure_ascii=False, indent=4) }")
            async with session.get(url, headers=headers, params=params, proxy=self.proxy) as response:
                resp_text = await response.text()
                logger.debug(f"[EaiChat] 模型列表响应: status={response.status}, body={resp_text[:500]}")

                resp = json.loads(resp_text)
                model_list = resp.get('data', [])

                models = []
                for m in model_list:
                    model_name = m.get('model', m.get('name', ''))
                    key_model = m.get('keyModel', '')
                    models.append({"id": model_name, "name": model_name})
                    # 更新类级别的 keyModel 映射
                    EaiChatProvider._model_key_map[model_name] = key_model

                logger.info(f"[EaiChat] 获取到 {len(models)} 个模型, keyModel映射: {EaiChatProvider._model_key_map}")
                return models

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
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        data = {
            "key_model": key_model,
            "messages": [
                {
                    "role": "user",
                    "content": combined_content,
                    "verify_id": "",
                    "ref": ""
                }
            ],
            "stream": True,
            "client_retry": False,
            "web_search": kwargs.get('auto_search', False),
            "tenantId": self.tenant_id,
            "enable_thinking": kwargs.get('thinking_enabled', False),
        }

        url = f"{self.BASE_URL}/ai/portal/wenc/v3/openai/chat/completions"
        headers = self._build_chat_headers(data=data)

        logger.debug(f"[EaiChat] stream request: key_model={key_model}, content_len={len(combined_content)}, enable_thinking={data['enable_thinking']}, tenantId={self.tenant_id}")
        logger.debug(f"[EaiChat] stream request body: {json.dumps(data, ensure_ascii=False)[:500]}")

        async for message in self.send_sse_request(
            "POST", url, headers, data=json.dumps(data)
        ):
            logger.debug(f"[EaiChat] SSE raw: {message[:300]}")

            if not message.strip():
                continue

            # 检测非 SSE 格式错误响应
            if message.strip().startswith("{"):
                try:
                    error_data = json.loads(message.strip())
                    logger.warning(f"[EaiChat] error response: code={error_data.get('code')}, msg={str(error_data.get('message', ''))[:100]}")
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
                    logger.debug(f"[EaiChat] SSE status event: status={status}, conversation_id={event_data.get('conversation_id', '')}")
                continue

            delta = choices[0].get("delta", {})
            content = delta.get("content", "")
            delta_type = delta.get("type", "text")

            # type="thinking" 表示思考内容
            if delta_type == "thinking":
                if content:
                    yield {"thinking": content, "content": "", "tool_calls": []}
            # reasoning_content (OpenAI 格式兼容)
            elif delta.get("reasoning_content"):
                yield {"thinking": delta["reasoning_content"], "content": "", "tool_calls": []}
            # type="text" 或无 type，常规内容
            elif content:
                yield {"content": content, "thinking": "", "tool_calls": []}

            # 日志记录状态
            status = event_data.get("status", "")
            if status in ("complete", "generating"):
                logger.debug(f"[EaiChat] SSE: status={status}, conversation_id={event_data.get('conversation_id', '')}")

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
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        data = {
            "key_model": key_model,
            "messages": [
                {
                    "role": "user",
                    "content": combined_content,
                    "verify_id": "",
                    "ref": ""
                }
            ],
            "stream": False,
            "client_retry": False,
            "web_search": kwargs.get('auto_search', False),
            "tenantId": self.tenant_id,
            "enable_thinking": kwargs.get('thinking_enabled', False),
        }

        url = f"{self.BASE_URL}/ai/portal/wenc/v3/openai/chat/completions"
        headers = self._build_chat_headers(data=data)

        logger.debug(f"[EaiChat] non-stream request body: {json.dumps(data, ensure_ascii=False)[:500]}")

        full_content = ""
        full_thinking = ""

        async for message in self.send_sse_request(
            "POST", url, headers, data=json.dumps(data)
        ):
            logger.debug(f"[EaiChat] non-stream SSE raw: {message[:300]}")

            if not message.strip():
                continue

            # 检测非 SSE 格式错误响应
            if message.strip().startswith("{"):
                try:
                    error_data = json.loads(message.strip())
                    logger.warning(f"[EaiChat] error response: code={error_data.get('code')}, msg={str(error_data.get('message', ''))[:100]}")
                    continue
                except json.JSONDecodeError:
                    pass

            event_type, event_data = self.parse_sse_type(message)
            if not event_data:
                continue

            choices = event_data.get("choices", [])
            if not choices:
                continue

            delta = choices[0].get("delta", {})
            content = delta.get("content", "")
            delta_type = delta.get("type", "text")

            if delta_type == "thinking":
                full_thinking += content
            elif delta.get("reasoning_content"):
                full_thinking += delta["reasoning_content"]
            elif content:
                full_content += content

        logger.debug(f"[EaiChat] non-stream result: content_len={len(full_content)}, thinking_len={len(full_thinking)}")

        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)

        completion_id = generate_completion_id()
        return self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=parsed_tool_calls if parsed_tool_calls else None
        )

    # ==================== 内部方法 ====================
    def _build_chat_headers(self, params=None, data=None) -> dict:
        """构建聊天请求 headers"""
        headers = dict(self.DEFAULT_HEADERS)
        headers.update(self.EAI_HEADERS)
        headers['Content-Type'] = 'application/json'

        # 动态 headers
        headers['Web-Random'] = random_str = uuid.uuid4().hex[:8]
        headers['Web-Timestamp'] = timestamp = str(int(time.time() * 1000) + 1)
        headers['X-Client-Trace-Id'] = str(uuid.uuid4())
        # headers['X-Eai-Xuid'] = f"pubweb_{uuid.uuid4()}"
        headers['X-Eai-Xuid'] = "pubweb_ce81d0b3-8c3b-4a02-8522-7988cb605ba5"

        # 使用配置的 tenant_id 替换默认值
        if self.tenant_id:
            headers['X-Eai-Tenant-Id'] = str(self.tenant_id)

        # Cookie
        cookie_parts = []
        if self.yl_token:
            cookie_parts.append(f"YL-Token={self.yl_token}")
        if self.yl_ssid:
            cookie_parts.append(f"YL-Ssid={self.yl_ssid}")
            cookie_parts.append(f"ai_token={self.ai_token}")
        if cookie_parts:
            headers['Cookie'] = '; '.join(cookie_parts)

        sk = 'xrBgolGYkoyGvW83sSb139v5r3mS7/ui050zI/V24r4rWAeyGG/CIFto6Ruk 34jf'
        sign_dict = {
            "timestamp": timestamp,
            "random": random_str,
            "sk": sk
        }

        # 混入 params
        if params:
            sign_dict.update(params)

        # 混入 data (如果是 JSON 格式，通常需要先序列化或平铺)
        if data:
            if isinstance(data, dict):
                sign_dict.update(data)
            else:
                # 某些实现中，非字典类型的 data 可能会有不同的处理逻辑
                pass

        # 3. 字典序排序并拼接字符串
        # 逻辑：将所有 key 按字母顺序排列，拼成 k1=v1&k2=v2...
        sorted_keys = sorted(sign_dict.keys())
        sign_str = "&".join([f"{k}={sign_dict[k]}" for k in sorted_keys if sign_dict[k] is not None])

        # 4. 计算 MD5 哈希
        signature = hashlib.md5(sign_str.encode('utf-8')).hexdigest()

        headers['Web-Signature'] = signature
        headers['Cookue'] = 'vid=4vqDKRhXvpQIyWKa5zW3nHueCxWFIDcxinYcgRUMn6aLq5mWceaPyeI5CKRnfUPO; ct_m_track=source_googleGDN-medium_cpm-content_se1557149; desktopUuid=a1b4499d-abb3-4436-8d61-fdcf13dedb9b; ct_tgc=bd30e2ea-7be4-46aa-a9de-0e4d336668e3; ct_m_dvc_id=71c866a325ec522d4a18d097b6226fec; Hm_lvt_4b4ce93f1c92033213556e55cb65769f=1775711657,1776649520; HMACCOUNT=26694EDD60124996; ct-r-site=prod; ct_m_cat2_time=1776649949902; ct_m_cat2_id=10001.0.32; ct_ss=YQC7cHnP3tXiNaNYdcX2yIwuFZe9LdZk; ct_current=dBUWKPXorQy6EpN8; AuthProxySessionId=3fe98d46-1595-44a5-b01d-5864f23e8fdd; AuthProxyTenantSessionId=3fe98d46-1595-44a5-b01d-5864f23e8fdd; ai_token=eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzUxMiJ9.eyJ1aWQiOiI1NzE2NyIsImFjY291bnRJZCI6IjM5OTg4ZmJjMDUzNjQ2YzE5OWY0NDUxZDBiMGNiZWYwIiwicm9sZSI6IiIsImV4cCI6MTc3NjkxMzgyMiwidXNlck5hbWUiOiLnhormtqYiLCJ1c2VySWQiOiI5YWZlYjE1MWE1MGY0ZDczOTNhMzhkN2IwYmZkZThlZCIsImVtYWlsIjoiOTc4NzA1MzcxM0BjbG91ZGNvbXB1dGVyLmNoaW5hdGVsZWNvbS5jbiJ9.-V7AsAOI3vxdM0yQ0a6sS8Bt04GVMgs-iZBum3jwuuL6ypyMFyzNZhqrO4J-9LqJ3J9zo-3Ln8pXHspTmvnQHQ; ct_user=57167; ct_m_sid2=1776654623993-qaJ9gVucmh; Hm_lpvt_4b4ce93f1c92033213556e55cb65769f=1776654768; ct_m_pvid=15; ct_m_label_id=41; ct_tt=1776654805310; YL-Ssid=49457e3454fae0f2083de43f24f76db8; YL-Token=eyJraWQiOiJIUzI1Ni0yMDIzLTA2LTEzLTAwIiwidHlwIjoiSldUIiwiYWxnIjoiSFMyNTYifQ.eyJjbGllbnRJZCI6ImVhaWFwcCIsInJvbGUiOiJsb2dpblVzZXIiLCJwcm9kdWN0SWQiOjUsInJlc291cmNlIjoid2ViIiwiaXNzIjoiY3RnLnlpbGlhbi5zc28iLCJpYW1FbnZJZCI6MCwiZXhwIjoxNzc3NDQyMTkxLCJ0b2tlbiI6IllMLVNTT0lBTS1lMGYxYmY5NTVjNzg0YzFmODFkODQ5Mjk2OWVmYTA1NyJ9.CZbRwzUs4P_rfTZfWRUOBTNt572MistJol2A5aK8wQc'

        cookie_parts += [
            "AuthProxySessionId=3fe98d46-1595-44a5-b01d-5864f23e8fdd",
            "AuthProxyTenantSessionId=3fe98d46-1595-44a5-b01d-5864f23e8fdd",
            "vid=4vqDKRhXvpQIyWKa5zW3nHueCxWFIDcxinYcgRUMn6aLq5mWceaPyeI5CKRnfUPO",
        ]

        logger.debug(f"[EaiChat] chat headers: Cookie={headers.get('Cookie', '')[:80]}, x-eai-tenant-id={headers.get('x-eai-tenant-id')}")
        return headers

    # ==================== 清除对话 ====================
    async def clear_conversations(self, max_age_hours: int = 2) -> int:
        """清除所有对话（需通过类级别锁调用，确保同一渠道不并发）

        Args:
            max_age_hours: EaiChat 不支持按时间清除，此参数忽略

        Returns:
            删除的对话数量（成功返回 1，失败返回 0）
        """
        await self.init_auth()

        url = f"{self.BASE_URL}/ai/portal/wenc/v2/openai/chat/removeConversation"
        params = {'isClearAll': 'true'}
        headers = self._build_chat_headers(params)

        logger.info(f"[EaiChat] {self.username} 清除所有对话")

        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, headers=headers, proxy=self.proxy) as response:
                resp_text = await response.text()
                logger.debug(f"[EaiChat] {self.username} 清除对话响应: status={response.status}, body={resp_text[:200]}")

                if response.status == 200:
                    logger.info(f"[EaiChat] {self.username} 对话清除成功")
                    return 1
                else:
                    logger.error(f"[EaiChat] {self.username} 对话清除失败: HTTP {response.status}")
                    return 0


async def main():
    # ===== 在这里填写你的 cookie 参数 =====
    YL_TOKEN = "eyJraWQiOiJIUzI1Ni0yMDIzLTA2LTEzLTAwIiwidHlwIjoiSldUIiwiYWxnIjoiSFMyNTYifQ.eyJjbGllbnRJZCI6ImVhaWFwcCIsInJvbGUiOiJsb2dpblVzZXIiLCJwcm9kdWN0SWQiOjUsInJlc291cmNlIjoid2ViIiwiaXNzIjoiY3RnLnlpbGlhbi5zc28iLCJpYW1FbnZJZCI6MCwiZXhwIjoxNzc3NDUyODcxLCJ0b2tlbiI6IllMLVNTT0lBTS1iZmNiYjgzOWIzNGE0ZmJkODg3MzVmNTJmYzg1MzMyMCJ9.yXJZH4bFSBFO5OgyF_wIWhZ04Oey3-WxTzJNJY1bs_0"
    YL_SSID = "2c126cadcf80a0cab82445a0476d3cff"
    ai_token = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzUxMiJ9.eyJ1aWQiOiI1NzE2NyIsImFjY291bnRJZCI6IjM5OTg4ZmJjMDUzNjQ2YzE5OWY0NDUxZDBiMGNiZWYwIiwicm9sZSI6IiIsImV4cCI6MTc3NjkxMzgyMiwidXNlck5hbWUiOiLnhormtqYiLCJ1c2VySWQiOiI5YWZlYjE1MWE1MGY0ZDczOTNhMzhkN2IwYmZkZThlZCIsImVtYWlsIjoiOTc4NzA1MzcxM0BjbG91ZGNvbXB1dGVyLmNoaW5hdGVsZWNvbS5jbiJ9.-V7AsAOI3vxdM0yQ0a6sS8Bt04GVMgs-iZBum3jwuuL6ypyMFyzNZhqrO4J-9LqJ3J9zo-3Ln8pXHspTmvnQHQ"
    TENANT_ID = ""
    USERNAME = "test"

    provider = EaiChatProvider(
        username=USERNAME,
        password="",
        yl_token=YL_TOKEN,
        yl_ssid=YL_SSID,
        ai_token=ai_token,
        tenant_id=TENANT_ID,
    )

    # 1. 验证 cookie
    print("=" * 60)
    print("Step 1: 验证 cookie")
    print("=" * 60)
    try:
        await provider.init_auth()
        print(f"✅ cookie 配置有效")
        print(f"  yl_token: {provider.yl_token[:30]}...")
        print(f"  yl_ssid: {provider.yl_ssid[:30] if provider.yl_ssid else 'None'}...")
        print(f"  tenant_id: {provider.tenant_id}")
    except Exception as e:
        print(f"❌ cookie 配置无效: {e}")
        return

    # 2. 获取模型列表
    print("=" * 60)
    print("Step 2: 获取模型列表")
    print("=" * 60)
    try:
        models = await provider.fetch_model_list()
        print(f"✅ 获取到 {len(models)} 个模型")
        for m in models:
            key_model = EaiChatProvider._model_key_map.get(m['id'], '???')
            print(f"  {m['id']} → keyModel={key_model}")
    except Exception as e:
        print(f"❌ 获取模型列表失败: {traceback.format_exc()}")
        return

    # 3. 获取 tenantId (单独调用查询接口)
    print("=" * 60)
    print("Step 3: 获取 tenantId")
    print("=" * 60)
    try:
        url = f"{EaiChatProvider.BASE_URL}/ai/portal/wenc/v2/openai/chat/queryTenantId"
        headers = provider._build_chat_headers()
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, proxy=provider.proxy) as response:
                resp_text = await response.text()
                print(f"  HTTP status: {response.status}")
                print(f"  Response: {resp_text[:300]}")
                try:
                    resp = json.loads(resp_text)
                    tenant_id_from_api = resp.get('data', {}).get('tenantId', resp.get('data', {}).get('tenant_id'))
                    print(f"  tenantId from API: {tenant_id_from_api}")
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        print(f"❌ 获取 tenantId 失败: {e}")

    # 4. 流式聊天测试
    print("=" * 60)
    print("Step 4: 流式聊天测试")
    print("=" * 60)

    # 选择第一个模型进行测试
    if not models:
        print("❌ 无可用模型，跳过聊天测试")
        return

    test_model = models[0]['id']
    test_messages = [{"role": "user", "content": "你好，请简单介绍一下你自己"}]

    print(f"  测试模型: {test_model}")
    print(f"  测试消息: {test_messages}")
    print(f"  开始流式输出:\n")

    try:
        full_content = ""
        full_thinking = ""
        async for chunk in provider._do_stream_chat(test_model, test_messages):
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
        print(f"❌ 流式聊天失败: {e}")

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
    asyncio.run(main())
