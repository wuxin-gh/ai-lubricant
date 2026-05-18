"""Tabbit AI 模型提供商"""
import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse
import uuid

import aiohttp
from fastapi import HTTPException
from loguru import logger

from providers.base import BaseProvider
from message_utils import generate_completion_id
from model_metadata import apply_model_metadata
from tool_utils import generate_tools_prompt


class TabbitProvider(BaseProvider):
    """Tabbit AI 模型提供商"""

    BASE_URL = "https://web.tabbit-ai.com"
    PROVIDER_NAME = "tabbit"

    def __init__(self, username: str = "", password: str = "", proxy: str = None,
                 client_id: str = "", client_secret: str = "", refresh_token: str = "",
                 model_aliases: dict = None, model_whitelist: list[str] = None, **kwargs):
        super().__init__(username, password, proxy)
        self.client_id = client_id or "2dd8eb4c1ed9c344d173"
        self.client_secret = client_secret or "fa03b81f164397addeea1551265f2e1e21183ecc"
        self.refresh_token = refresh_token
        self.access_token: str | None = None
        self._access_token_expires_at = 0
        self._session_id = str(uuid.uuid4())
        self._device_id = str(uuid.uuid4())
        self._user_id = ""
        self.model_aliases = model_aliases or {}
        self.model_whitelist = model_whitelist or []
        self._alias_to_real: dict[str, str] = {}

    @property
    def invitation_interval(self):
        return 0.5

    def is_init(self) -> bool:
        return self.access_token is not None and time.time() < self._access_token_expires_at

    async def init_auth(self, is_check: bool = False) -> bool:
        if self.access_token and time.time() < self._access_token_expires_at:
            if not is_check or await self.check_auth():
                return True
        if await self._load_auth_from_db():
            if await self.check_auth():
                return True
        return await self._login()

    async def _load_auth_from_db(self) -> bool:
        try:
            from config import CONFIG_STORE
            provider_cfg = await CONFIG_STORE.read_provider_async("tabbit")
        except Exception as e:
            logger.warning(f"[Tabbit] 读取数据库 provider 配置失败: {e}")
            return False
        for acc in provider_cfg.get("accounts", []):
            if acc.get("username") == self.username:
                access_token = acc.get("access_token")
                expires_at = float(acc.get("expires_at") or 0)
                if not access_token or time.time() >= expires_at:
                    if acc.get("refresh_token"):
                        self.refresh_token = acc["refresh_token"]
                    return False
                self.access_token = access_token
                self._access_token_expires_at = expires_at
                self._user_id = acc.get("user_id") or ""
                if acc.get("refresh_token"):
                    self.refresh_token = acc["refresh_token"]
                logger.debug(f"[Tabbit] 数据库 auth 缓存命中: {self.username}")
                return True
        return False

    async def _save_auth_to_db(self):
        if not self.access_token:
            return
        try:
            from config import CONFIG_STORE
            provider_cfg = await CONFIG_STORE.read_provider_async("tabbit")
            for acc in provider_cfg.get("accounts", []):
                if acc.get("username") == self.username:
                    acc["access_token"] = self.access_token
                    acc["expires_at"] = self._access_token_expires_at
                    acc["user_id"] = self._user_id
                    acc["refresh_token"] = self.refresh_token
                    break
            await CONFIG_STORE.write_provider_async("tabbit", provider_cfg)
            logger.debug(f"[Tabbit] auth 已保存到数据库: {self.username}")
        except Exception as e:
            logger.warning(f"[Tabbit] 保存 auth 到数据库失败: {e}")

    async def check_auth(self) -> bool:
        if not self.access_token:
            return False
        url = f"{self.BASE_URL}/api/v0/user/base-info"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Cookie': f'NEXT_LOCALE=zh; user_id=unknown; managed=tab_browser; token={self.access_token}',
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    return resp.status == 200
        except Exception:
            return False

    async def _login(self) -> bool:
        url = f"{self.BASE_URL}/proxy/v0/oauth/token"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36',
            'Accept-Encoding': 'gzip, deflate, br, zstd',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }
        data = {
            'client_id': self.client_id,
            'client_secret': self.client_secret,
            'grant_type': 'refresh_token',
            'refresh_token': self.refresh_token,
            'scope': 'tab',
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, data=data, proxy=self.proxy) as resp:
                if resp.status != 200:
                    raise HTTPException(status_code=resp.status, detail=f"Tabbit 登录失败: {await resp.text()}")
                result = await resp.json()
                self.access_token = result.get("access_token")
                self._access_token_expires_at = self._get_token_expires_at(self.access_token)
                new_refresh = result.get("refresh_token")
                if new_refresh:
                    self.refresh_token = new_refresh

        if self.access_token:
            await self._fetch_user_info()
            await self._save_auth_to_db()
        return self.access_token is not None

    def _get_token_expires_at(self, token: str | None) -> float:
        if not token:
            return 0
        try:
            payload = token.split('.')[1]
            payload += '=' * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
            exp = int(data.get('exp', 0))
            return max(0, exp - 300)
        except Exception:
            return time.time() + 10 * 60

    async def _fetch_user_info(self):
        url = f"{self.BASE_URL}/api/v0/user/base-info"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Cookie': f'NEXT_LOCALE=zh; user_id=unknown; managed=tab_browser; token={self.access_token}',
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, proxy=self.proxy) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        user_info = data.get("user_info", {})
                        self._user_id = str(user_info.get("id", ""))
                        logger.info(f"[Tabbit] 获取用户信息成功, user_id={self._user_id}")
        except Exception as e:
            logger.warning(f"[Tabbit] 获取用户信息失败: {e}")

    # ==================== 模型列表 ====================

    def _resolve_model_id(self, model_id: str) -> str:
        """将别名解析为真实模型ID（display_name）。

        优先用 fetch_model_list 构建的 _alias_to_real，兜底反向查 model_aliases。
        这样即使当前实例未调用过 fetch_model_list（model list 刷新只在一个实例上执行），
        也能正确解析别名。
        """
        if model_id in self._alias_to_real:
            return self._alias_to_real[model_id]
        for display_name, alias in self.model_aliases.items():
            if alias == model_id:
                return display_name
        return model_id

    async def fetch_model_list(self) -> list[dict]:
        await self.init_auth(True)
        if not self.access_token:
            return []

        url = f"{self.BASE_URL}/proxy/v1/model_config/models?a=0"
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=self._build_headers(), proxy=self.proxy) as resp:
                if resp.status != 200:
                    raise HTTPException(status_code=resp.status, detail=await resp.text())
                data = await resp.json()

        self._alias_to_real = {}
        models = []
        seen_aliases = set()

        for item in data.get("models", []):
            display_name = item.get("display_name", "")
            if not display_name:
                continue

            # 别名映射：model_aliases[display_name] = alias，否则用 display_name 自身
            alias = self.model_aliases.get(display_name, display_name)

            # 白名单过滤
            if self.model_whitelist and alias not in self.model_whitelist and display_name not in self.model_whitelist:
                continue
            if alias in seen_aliases:
                continue
            seen_aliases.add(alias)

            self._alias_to_real[alias] = display_name

            model = {
                "id": alias,
                "name": display_name,
                "owned_by": "tabbit",
                "created": int(time.time()),
                "object": "model",
                "auto_thinking": item.get("support_thinking", False),
                "capabilities": {},
            }
            models.append(apply_model_metadata(self.PROVIDER_NAME, model))
        logger.info(f"[Tabbit] 获取到 {len(models)} 个模型")
        return models

    # ==================== 聊天接口 ====================

    async def _create_chat_session(self) -> str:
        """通过 Next.js RSC 请求创建真实的聊天会话，获取 session_id"""
        router_state = [
            "",
            {
                "children": [
                    "chat",
                    {
                        "children": [
                            ["id", "new", "d"],
                            {"children": ["__PAGE__", {}, None, "refetch"]},
                            None,
                            None,
                        ]
                    },
                    None,
                    None,
                ]
            },
            None,
            None,
        ]

        headers = self._build_headers(referer_path="/chat/new")
        headers["rsc"] = "1"
        headers["next-router-state-tree"] = urllib.parse.quote(json.dumps(router_state))
        headers["Accept"] = "text/x-component"

        cookies = self._build_cookies()

        for attempt in range(3):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{self.BASE_URL}/chat/new",
                        params={"_rsc": "auto"},
                        headers=headers,
                        cookies=cookies,
                        proxy=self.proxy,
                    ) as resp:
                        text = await resp.text()
                        match = re.search(
                            r"/chat/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
                            text,
                        )
                        if match:
                            sid = match.group(1)
                            logger.info(f"[Tabbit] 创建聊天会话成功, session_id={sid}")
                            return sid
                        raise Exception("Failed to extract chat session_id from RSC response")
            except Exception as e:
                logger.warning(f"[Tabbit] 创建会话失败 (attempt {attempt + 1}/3): {e}")
                if attempt < 2:
                    await __import__('asyncio').sleep(1 + attempt * 0.5)
                    continue
                raise

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs):
        if not self.access_token or time.time() >= self._access_token_expires_at:
            await self.init_auth(True)

        real_model_id = self._resolve_model_id(model_id)

        try:
            session_id = await self._create_chat_session()
        except Exception as e:
            logger.error(f"[Tabbit] 创建会话失败，使用备用 session_id: {e}")
            session_id = str(uuid.uuid4())

        tools = kwargs.get('tools')
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        url = f"{self.BASE_URL}/api/v1/chat/completion"
        headers = self._build_chat_headers(session_id)
        cookies = self._build_cookies()

        data = {
            "chat_session_id": session_id,
            "message_id": None,
            "content": combined_content,
            "selected_model": real_model_id,
            "parallel_group_id": None,
            "task_name": "chat",
            "agent_mode": bool(tools),
            "metadatas": {"html_content": f"<p>{combined_content[:200]}</p>", **(kwargs.get('metadata') if isinstance(kwargs.get('metadata'), dict) else {})},
            "references": [],
            "entity": {
                "key": hashlib.md5(b"").hexdigest(),
                "extras": {"type": "tab", "url": ""},
            },
        }

        self.apply_common_payload_params(data, kwargs, {"stop": "stop_sequences"})
        logger.debug(f"[Tabbit] chat request session_id={session_id}, model={real_model_id}, agent_mode={bool(tools)}, content_len={len(combined_content)}")

        async with aiohttp.ClientSession() as session:
            await self.record_router_request_body(data, kwargs)
            async with session.post(url, headers=headers, json=data, cookies=cookies, proxy=self.proxy) as resp:
                await self.record_response_headers(resp.headers, kwargs)
                if resp.status != 200:
                    text = await resp.text()
                    await self.record_router_response_body(text, kwargs)
                    raise HTTPException(status_code=resp.status, detail=text)

                yield {}

                current_event = None
                async for line in resp.content:
                    text = line.decode('utf-8', errors='ignore').rstrip('\n').rstrip('\r')
                    await self.record_router_response_body(text, kwargs)
                    if text.startswith("event:"):
                        current_event = text[len("event:"):].strip()
                    elif text.startswith("data:") and current_event:
                        data_str = text[len("data:"):].strip()
                        try:
                            data = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if current_event == "thinking":
                            yield {"thinking": data.get("reasoning_content", "")}
                        elif current_event == "message_chunk":
                            yield {"content": data.get("content", "")}
                logger.debug(f"[Tabbit] stream done for session_id={session_id}")

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        full_content = ""
        full_thinking = ""
        async for chunk in self._do_stream_chat(model_id, messages, **kwargs):
            if isinstance(chunk, dict) and chunk:
                full_thinking += chunk.get("thinking", "")
                full_content += chunk.get("content", "")
        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)
        return self.build_openai_response(
            generate_completion_id(), model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=parsed_tool_calls if parsed_tool_calls else None,
        )

    # ==================== 工具方法 ====================

    def build_tools_prompt(self, tools: list[dict]) -> str:
        """构建工具 prompt — Tabbit 底层多为 DeepSeek 模型，使用 XML 格式 """
        if not tools:
            return ""
        return generate_tools_prompt(tools, format_type="xml")

    @staticmethod
    def _generate_nonce(length: int = 64) -> str:
        return secrets.token_hex(length // 2)

    def _build_cookies(self) -> dict:
        """构建 cookies 字典"""
        cookies = {
            "token": self.access_token or "",
            "user_id": self._user_id,
            "managed": "tab_browser",
            "NEXT_LOCALE": "zh",
        }
        return cookies

    def _build_headers(self, referer_path: str = "/newtab") -> dict:
        """构建基础请求头（不含聊天专用头）"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
            "sec-ch-ua": '"Tabbit Browser";v="147", "Not/A/Brand";v="8", "Chromium";v="147"',
            "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua-mobile": "?0",
            "x-chrome-id-consistency-request": (
                f"version=1,client_id={self.client_id},"
                f"device_id={self._device_id},sync_account_id={self._user_id},"
                "signin_mode=all_accounts,signout_mode=show_confirmation"
            ),
            "Referer": f"{self.BASE_URL}{referer_path}",
            "Origin": self.BASE_URL,
            "Cache-Control": "no-cache",
        }
        return headers

    def _build_chat_headers(self, session_id: str) -> dict:
        """构建聊天请求专用头"""
        trace_id = str(uuid.uuid4()).replace('-', '')
        sentry_tail = str(uuid.uuid4()).replace('-', '')[:16]

        headers = {
            **self._build_headers(f"/chat/{session_id}"),
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "X-Nonce": self._generate_nonce(),
            "Trace-Id": str(uuid.uuid4()),
            "X-Timestamp": str(int(round(time.time() * 1000))),
            "Unique-Uuid": str(uuid.uuid4()),
            "X-Signature": str(uuid.uuid4()),
            "X-Req-Ctx": "MC4zMC4xOSgxMDAzMDAxOSk=",
            "Baggage": (
                "sentry-environment=production,sentry-release=ccacda6,"
                "sentry-public_key=db07c4686405ecd716b9bbca5bb95dd8,"
                f"sentry-trace_id={trace_id},"
                "sentry-transaction=%2Fchat%2F%3Aid,"
                "sentry-sampled=false,sentry-sample_rand=0.5,sentry-sample_rate=0"
            ),
            "Sentry-Trace": f"{trace_id}-{sentry_tail}-0",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        return headers


async def main():
    """测试脚本"""
    import sys, traceback
    from rd import JdbcClient

    await JdbcClient.ping()

    cfg = {
        "username": "user_a1b1bc1c1139",
        "client_id": "2dd8eb4c1ed9c344d173",
        "client_secret": "fa03b81f164397addeea1551265f2e1e21183ecc",
        "refresh_token": "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJuYW1lIjoidXNlcl9hMWIxYmMxYzExMzkiLCJpZCI6IjUyNDI3OTgxLTE3MDYtNGI3Mi1hZTJiLWM4ZGM2ZWJiMmIxOSIsInRva2VuVHlwZSI6InJlZnJlc2gtdG9rZW4iLCJ0YWciOiIiLCJzY29wZSI6InRhYiIsImF6cCI6IjJkZDhlYjRjMWVkOWMzNDRkMTczIiwiaXNzIjoiaHR0cHM6Ly93ZWIudGFiLWJyb3dzZXIuY29tIiwic3ViIjoiNTI0Mjc5ODEtMTcwNi00YjcyLWFlMmItYzhkYzZlYmIyYjE5IiwiYXVkIjpbIjJkZDhlYjRjMWVkOWMzNDRkMTczIl0sImV4cCI6MTc4MDg5NjA0NCwibmJmIjoxNzc4MzA0MDQ0LCJpYXQiOjE3NzgzMDQwNDQsImp0aSI6ImFkbWluLzc2ODVjYmMzLTc1ZjktNDNhZS04YzdjLTdiZGFkNjMwNzNkNyJ9.S-EId3QR6ETBvBlAuUHP31pMT5DmRL9H9ZCIzwOW5wnlF58quo5MIE0dkvMIbCypRJAOr-yb8ewBpVgIydSBjfiaDH2MWazpVAEofsCF5p7S2nyPru87i5Qf7R40vHhlD4jr-ZQGy4_nCxGIjqaghUh6IphHsq_ilB-abc3Kl3SEwo8gOoA6RYI6y45c2YvZrxbIauzy0W5cO_56NhdkAWfNlmGEVgmyKXj56c1hnMS1J08pvBtKQdcbAUlc23YpBkfklRg2VW9udsuYRBg28a8eZWHgLFoXmqfC6CBw6zwkGIWnRmJBAn0Ph8KRqeO5hlPQv3IHVlxx3aY4Uj6vDll6juLraU6MJMp_XLVmcBh9vYIbArPfNJrDctv8-Wn6vmMBaCLqYrgyIVlcTuVdfIIkVil6HDvUe1YTz5CEFJRs25o-EjbGSgE-PoBvRGu8JqsrfRN9czTgHZ0DCsxlMjXvaz_mL9zOcBCJ-ecOw-xoQhVMDpfCIO-MNzMmIi4lEtZrlLAjOVWJsgALfjvQe9aJdwZNjmgLMI_qocBjWUlnS_j9-PsIKVyObBKROtHq5cWZxAstKqcSspSlwPlXMNtUub7wEs49bSNj0iilDJlyLnsjYsbabEYNFJsycZSVxcl1ntUOsJfKKgerl9BXaW6PMDzQwRJViIPS_fIheVk",
    }

    provider = TabbitProvider(**cfg)

    print("=" * 60)
    print("Step 1: 初始化认证")
    print("=" * 60)
    ok = await provider.init_auth()
    print(f"初始化: {ok}")
    print(f"access_token: {provider.access_token[:80] if provider.access_token else 'None'}...")

    print("=" * 60)
    print("Step 2: 检查认证状态")
    print("=" * 60)
    print(f"认证状态: {await provider.check_auth()}")

    print("=" * 60)
    print("Step 3: 获取模型列表")
    print("=" * 60)
    models = await provider.fetch_model_list()
    print(f"获取到 {len(models)} 个模型: {[m['id'] for m in models]}")

    print("=" * 60)
    print("Step 4: 流式聊天测试")
    print("=" * 60)
    test_model = "DeepSeek-V4-Pro"
    test_messages = [{"role": "user", "content": "你好，用一句话介绍你自己"}]
    print(f"模型: {test_model}")
    print(f"流式输出:\n")

    try:
        full_content = ""
        full_thinking = ""
        async for chunk in provider.chat(test_model, test_messages, thinking_enabled=True):
            if isinstance(chunk, str):
                # BaseProvider.chat() 流式模式 yield SSE 字符串
                content, thinking, _ = BaseProvider.parse_sse_data(chunk)
                if thinking:
                    full_thinking += thinking
                    print(f"[思考] {thinking}", end='', flush=True)
                if content:
                    full_content += content
                    print(f"{content}", end='', flush=True)
            elif isinstance(chunk, dict):
                if chunk.get("thinking"):
                    full_thinking += chunk["thinking"]
                    print(f"[思考] {chunk['thinking']}", end='', flush=True)
                if chunk.get("content"):
                    full_content += chunk["content"]
                    print(f"{chunk['content']}", end='', flush=True)
        print(f"\n\n✅ 完成, 内容: {len(full_content)}字, 思考: {len(full_thinking)}字")
    except Exception as e:
        print(f"\n❌ 失败: {traceback.format_exc()}")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
