"""通义千问模型提供商"""
import asyncio
import datetime
import hashlib
import json
import random
import traceback
import uuid

import aiohttp
from loguru import logger

from providers.base import BaseProvider
from rd import JdbcClient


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
        self._cookie_key = f"model-api:qwen:{username}"
        self._hashed_password = hashlib.sha256(password.encode('utf-8')).hexdigest()

    # ==================== 认证相关 ====================
    async def init_auth(self, is_force: bool = False) -> bool:
        """登录获取 token"""
        if is_force is False:
            if self.token is not None:
                return True

            # await JdbcClient.ping()
            token = await JdbcClient.redis.get(self._cookie_key)
            if token is not None:
                logger.debug(f"Qwen {self.username} login success")
                self.token = token
                return True

        url = f"{self.BASE_URL}/api/v2/auths/signin"
        data = {
            "email": self.username,
            "password": self._hashed_password
        }
        headers = {
            'Origin': self.BASE_URL,
            'Referer': self.BASE_URL,
            "Content-Type": "application/json",
            'User-Agent': self.DEFAULT_HEADERS['User-Agent'],
            'Source': 'web',
            'Version': '0.2.27',
            'Cookie': 'acw_tc=0a06abd617767826355853471e0577cae4471880d0c88f2eb9a044df035bc4; x-ap=na-vancouver-pop; cnaui=3af80c87-a6e4-4f14-8bfc-a08b90704d6b; aui=3af80c87-a6e4-4f14-8bfc-a08b90704d6b; sca=e6b86a72; _bl_uid=mymwboC888mqCnivC9bk4tXd4h27; qwen-theme=light; qwen-locale=zh-CN; cna=LXtuIlvs02gCAdBX8jmWmSLf; xlly_s=1; atpsida=4d7f314acdd0d4a5627b0a27_1776782752_3; ssxmod_itna=1-iqGxgQ0QGQi=ohD4qewxiKiQ4BKGOC=WdDzxC5iOODu1xjKiddDUmQT21r_ux7q5DCFe_DmxmSc75D/AAeGzDiqKGhDBeo7qDb7yN4_ecCAx3MQjGiT4Ck_FZGPZFfF6pnLksyz2PnEXTHDCPDExGkQib8mDiiFx0rD0eDPxDYDG_aD7PDoxDrCRYDjWgIsK8pN_4DKx0kDY5DwhbfDiPD7aoPZnqxa40WDWPDi=oDbhoxDGHerjDPW=DDEWEve/3324D1oBoPWWoD964DscDg/4DCpstxmSOysdZbN98LDCKDjrdvKKMQ7RWG_rbweQ7oofddDYmAx=oxWDYYAYZBYFAxK0DZ7xq0DCGeYGx1ixo75mAdIEdqqmpj5M0Qq7HmAzBksafsVweQn4VEtD3xCitGE5DhqKirMGq/YYqExxEw=QwaQA=Ae3lA4D; ssxmod_itna2=1-iqGxgQ0QGQi=ohD4qewxiKiQ4BKGOC=WdDzxC5iOODu1xjKiddDUmQT21r_ux7q5DCFe_DmxmScGeDAY6AHNbKKx7P5D64PDs0AG6daKC5jG3jehH0ZhOjiBRhGOXhM=UxathxIGkan=QGspaF49caNFPFsYf74D2c4Ra9D5bx8PbGsBov71E5PdKOA18Gs7PSk00rAprhHkbavQb2DRIIsAcEI1aK7oixH7cO00QC7C0pUWEimy9w8RxFG/1diod1OkPSX=ApXWfE6v6vFAx9DzXj79tLFw58xIsLlKQ5aDEovQLF_RZ0MUv7FvIFvGFv83Tvb9SWy6KYZneE4wIWYae2yz7PXaqmAC8pEjGKcbq0Tfne5YAFBGX0q0FEXfa749DjHHjcdO0C0O0FDl9cybWXAAFADzS4iN8_bisWSQc_iEib=wZQWDHPr5vkSuBCOstHhlIn_HslPtaug0Ox=wzzwFu8k4wGQduILO3m1KdaKh14afK2EfMPTbjiwfm877KXIYdc_Cmq4Clz64qSLLf8NZkapAsakK1T4ERbyAdPduIooQW4W4_=ioP1aM2fd8AC=zShZzaYhCaK25oDPSk6M6mRT081qR6xjyTbGGzPaC6R6HC92DYwyzpuqErqohsapA6udS4Ga0df4WT6BCWzPoY0M1RtBGN4Ri8iifOlhs4mNxeD; tfstk=gEEnIOXViyuBGFANmQoCWTWpzIQ9ADiS-7K-w0hP7fl_v7QIwPmz3S0-zwaLs02Y37FuF9Mra7PowyQODJwIV05vqiIYdOv86TPH8vSNUYHHLO3EzrB4i05AMGHXw1RI4JFTIO2aQfMkYvkUafSZ1xTr4Xuy_Fkq_boza3ywQvMma3-EaO2Z1YDE40PrbOD-_bor47yZQdtriur_bs5hilLosVriK2c4IZtBvHMMMjwFb3tzjP0ngnhM43riK8-Wn0-cyjzj9q33_GKnqRku9fFV0hmZorw-EWjHYDUa5kiLXsA--7cEyl3GPn3gQkiaYrvy4RmnOqDI-BfigkwaccuO0t2afWeQj8pP4AFx_JZEqiWjxDlEjAZR1Hlu7zrKR0OFM2wzS5Dn0glX7Eldi3MNel8WP2ksIjIcIiOdrJw4AOXMlwgECvCAIOYWP2ksIjBGIEOI8AMdM; isg=BPz8DtGwuWhfLI2UXbth35TKzZqu9aAfGqGA6tZ_EOfKoZ8r9QbPr7UXgcnZ6dh3',
            'X-Request-Id': str(uuid.uuid4()),
            'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
        }

        resp_text = ""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=data, headers=headers,
                                        proxy=self.proxy) as response:
                    resp_text = await response.text()
                    resp = json.loads(resp_text)
                    self.token = response.cookies.get('token').value
                    await JdbcClient.redis.set(self._cookie_key, self.token, ex=(30 * 24 - random.randint(1, 10)) * 60 * 60)
                    if resp.get('success'):
                        logger.debug(f"Qwen {self.username} login response: {resp['data']['name']} - {resp['data']['id']}")
                    else:
                        raise Exception(f"Qwen {self.username} 登录失败: {resp}")
                    return True
        except Exception as e:
            logger.error(f"Qwen {self.username}登录失败: {traceback.format_exc()}")
            logger.debug(resp_text)
            return False

    async def check_auth(self) -> bool:
        """检查认证状态"""
        return self.token is not None

    # ==================== 模型列表 ====================
    async def fetch_model_list(self, retry=0) -> list[dict]:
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


async def main():
    qwen = QwenProvider("wx29@comic.xin", "wuxin@123")
    await qwen.init_auth()
    print(qwen.token)


if __name__ == "__main__":
    asyncio.run(main())

