"""通义千问模型提供商"""
import asyncio
import hashlib
import json
import random
import time
import traceback
import uuid

import aiohttp
from loguru import logger

from providers.base import BaseProvider, make_insecure_connector
from rd import JdbcClient


class QwenProvider(BaseProvider):
    """通义千问模型提供商"""

    BASE_URL = "https://chat.qwen.ai"
    PROVIDER_NAME = "qwen"
    # 账号/密码可自动重新登录换 token；过期可自愈。
    SUPPORTS_TOKEN_AUTO_REFRESH = True

    DEFAULT_HEADERS = {
        'User-Agent': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        'Accept': "application/json, text/plain, */*",
        'Accept-Language': "zh-CN,zh;q=0.9,en;q=0.8",
        'Referer': f"{BASE_URL}/",
        'Origin': BASE_URL,
        'Connection': "keep-alive",
        'sec-ch-ua': '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        'sec-ch-ua-mobile': "?0",
        'sec-ch-ua-platform': '"Windows"',
        'sec-fetch-dest': "empty",
        'sec-fetch-mode': "cors",
        'sec-fetch-site': "same-origin",
    }

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        super().__init__(username, password, proxy, **kwargs)
        self.token = None
        self._cookie_key = f"model-api:qwen:{username}"
        self._full_cookie_key = f"model-api:qwen:cookies:{username}"
        self._full_cookies = None
        self._hashed_password = hashlib.sha256(password.encode('utf-8')).hexdigest()
        self._last_thinking_summary = ""

    async def _clear_auth_token(self) -> None:
        """Clear the in-memory and cached Qwen token."""
        self.token = None
        self._full_cookies = None
        try:
            await JdbcClient.redis.delete(self._cookie_key)
            await JdbcClient.redis.delete(self._full_cookie_key)
        except Exception:
            logger.warning(f"Qwen {self.username} clear token cache failed: {traceback.format_exc()}")

    # ==================== 内部方法 ====================
    def _build_auth_headers(self) -> dict:
        """构建认证 headers"""
        resp = dict(self.DEFAULT_HEADERS)
        resp["Content-Type"] = "application/json"
        resp['x-request-id'] = str(uuid.uuid4())
        if self.token is not None:
            # qwen.ai 仅通过 Cookie 鉴权，不带 Authorization
            resp['Cookie'] = self._full_cookies or f"token={self.token}"
        return resp

    # ==================== 认证相关 ====================
    async def init_auth(self, is_check: bool = False, is_force: bool = False) -> bool:
        """登录获取 token"""
        if is_force is False:
            if self.token is not None and is_check and await self.check_auth():
                return True
            elif self.token is not None and is_check is False:
                return True

            # await JdbcClient.ping()
            token = await JdbcClient.redis.get(self._cookie_key)
            if token is not None:
                logger.debug(f"Qwen {self.username} login success")
                self.token = token
                cached_cookies = await JdbcClient.redis.get(self._full_cookie_key)
                if cached_cookies is not None:
                    self._full_cookies = cached_cookies.decode("utf-8") if isinstance(cached_cookies, bytes) else cached_cookies
                if is_check and not await self.check_auth():
                    await self._clear_auth_token()
                else:
                    return True

        url = f"{self.BASE_URL}/api/v2/auths/signin"
        data = {
            "email": self.username,
            "password": self._hashed_password
        }
        resp_text = ""
        headers = self._build_auth_headers()
        try:
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.post(url, json=data, headers=headers,
                                        proxy=self.proxy) as response:
                    resp_text = await response.text()
                    resp = json.loads(resp_text)
                    token_cookie = response.cookies.get('token')
                    if token_cookie is None:
                        logger.debug(self.username)
                        logger.debug(resp)
                    self.token = token_cookie.value
                    # 保存登录后服务端 set 的完整 cookie 集合，后续请求整体回带
                    cookie_pairs = []
                    for key, morsel in response.cookies.items():
                        cookie_pairs.append(f"{key}={morsel.value}")
                    full_cookie = "; ".join(cookie_pairs) or f"token={self.token}"
                    self._full_cookies = full_cookie
                    ttl = (30 * 24 - random.randint(1, 10)) * 60 * 60
                    await JdbcClient.redis.set(self._cookie_key, self.token, ex=ttl)
                    await JdbcClient.redis.set(self._full_cookie_key, full_cookie, ex=ttl)
                    if resp.get('success'):
                        logger.debug(f"Qwen {self.username} login response: {resp['data']['name']} - {resp['data']['id']}")
                    else:
                        raise Exception(f"Qwen {self.username} 登录失败: {resp}")
                    return True
        except Exception as e:
            logger.error(f"Qwen {self.username}登录失败: {traceback.format_exc()}")
            logger.debug(resp_text)
            return False

    @staticmethod
    def _is_auth_expired_response(resp: dict | None) -> bool:
        if not isinstance(resp, dict):
            return False
        data = resp.get("data")
        if not isinstance(data, dict):
            return False
        code = str(data.get("code") or "").lower()
        details = str(data.get("details") or "").lower()
        return code == "unauthorized" or "token has expired" in details

    async def send_request(self, method, path, **kwargs):
        retry_auth = kwargs.pop("retry_auth", True)
        headers = self._build_auth_headers()

        resp_text = ""
        try:
            async with aiohttp.ClientSession(connector=make_insecure_connector()) as session:
                async with session.request(method, f"{self.BASE_URL}{path}", headers=headers, proxy=self.proxy,
                                           **kwargs) as response:
                    resp = json.loads(await response.text())
                    if resp.get('success') is False:
                        logger.warning(f"{self.username} 发送请求失败，返回结果: {resp}")
                        if retry_auth and self._is_auth_expired_response(resp):
                            logger.info(f"Qwen {self.username} token expired, refreshing auth and retrying {method} {path}")
                            await self._clear_auth_token()
                            if await self.init_auth(is_force=True):
                                return await self.send_request(method, path, retry_auth=False, **kwargs)
                    return resp
        except Exception:
            logger.error(f"Qwen {self.username} send {method} request {path}, {kwargs},发送请求失败: {traceback.format_exc()}")
            logger.debug(resp_text)

    async def check_auth(self) -> bool:
        """检查认证状态"""
        if self.token is not None:
            resp = await self.send_request("GET", "/api/v1/auths/")
            return resp.get('id') is not None
        return False

    def is_init(self):
        return self.token is not None

    # ==================== 模型列表 ====================
    async def fetch_upstream_model_list(self, retry=0) -> list[dict]:
        """获取模型列表"""
        await self.init_auth()
        resp = await self.send_request("GET", "/api/models", )
        raw_models = resp.get("data") if isinstance(resp, dict) else []
        return [
            self._normalize_qwen_model(m)
            for m in raw_models
            if isinstance(m, dict)
        ]

    def _normalize_qwen_model(self, m: dict) -> dict:
        return {
            "id": m["id"],
            "name": m.get("name", m["id"]),
            "owned_by": "qwen",
            "object": "model",
            "created": int(time.time()),
        }

    def _build_feature_config(self, kwargs: dict) -> dict:
        thinking_mode = kwargs.get('thinking_mode', "Fast")
        if thinking_mode not in ("Fast", "Thinking", "Auto"):
            logger.warning(f"Unknown thinking_mode '{thinking_mode}', defaulting to 'Fast'")
            thinking_mode = "Fast"

        feature_config = {
            "thinking_enabled": kwargs.get('thinking_enabled', thinking_mode != "Fast"),
            "output_schema": "phase",
            "research_mode": kwargs.get('research_mode', "normal"),
            "auto_thinking": kwargs.get('auto_thinking', thinking_mode == "Auto"),
            "thinking_mode": thinking_mode,
            "auto_search": kwargs.get('auto_search', False)
        }

        if feature_config["thinking_enabled"]:
            feature_config["thinking_format"] = kwargs.get('thinking_format', "summary")
            if kwargs.get('thinking_budget') is not None:
                feature_config["thinking_budget"] = kwargs['thinking_budget']

        return feature_config

    # ==================== 聊天接口 ====================

    def build_tools_prompt(self, tools: list[dict]) -> str:
        tools_prompt = super().build_tools_prompt(tools)
        if not tools_prompt:
            return ""
        return (
            tools_prompt
            + "\n\n"
            + "Qwen provider note: the available tools above are local client tools. "
              "Do not call or emit Qwen/server-side function_call messages for these tools. "
              "When a local tool is needed, output only the XML tool_call format described above, "
              "using exactly one listed tool name, then stop."
        )

    async def _do_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ):
        """Qwen 流式聊天"""

        tools = kwargs.get('tools')

        feature_config = self._build_feature_config(kwargs)

        logger.info(f"[QwenProvider] feature_config sent: {json.dumps(feature_config, ensure_ascii=False)}")

        # 创建对话
        chat_id = await self._create_chat(model_id)

        # 准备消息
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        request_messages = [{
            "fid": str(uuid.uuid4()),
            "parentId": None,
            "childrenIds": [str(uuid.uuid4())],
            "role": "user",
            "content": combined_content,
            "user_action": "chat",
            "files": [],
            "timestamp": int(time.time()),
            "models": [model_id],
            "chat_type": "t2t",
            "feature_config": feature_config,
            "extra": {"meta": {"subChatType": "t2t"}},
            "sub_chat_type": "t2t",
            "parent_id": None
        }]

        data = {
            "stream": True,
            "version": "2.1",
            "incremental_output": True,
            "chat_id": chat_id,
            "chat_mode": "normal",
            "model": model_id,
            "parent_id": None,
            "messages": request_messages,
            "timestamp": int(time.time()),
        }

        if tools:
            data["response_format"] = {"type": "json_object"}

        url = f"{self.BASE_URL}/api/v2/chat/completions"
        headers = self._build_auth_headers()
        params = {'chat_id': chat_id}

        chunk_count = 0
        final_usage = None
        self._last_thinking_summary = ""
        try:
            async for message in self.send_sse_request(
                "POST", url, headers,
                params=params, data=json.dumps(data, ensure_ascii=False),
                response_headers_callback=kwargs.get("response_headers_callback"),
                router_request_headers_callback=kwargs.get("router_request_headers_callback"),
                router_request_body_callback=kwargs.get("router_request_body_callback"),
                router_request_path_callback=kwargs.get("router_request_path_callback"),
                router_response_body_callback=kwargs.get("router_response_body_callback")
            ):
                if chunk_count == 0:
                    yield {}
                chunk_count += 1
                content, thinking, tool_calls, usage = self._parse_qwen_sse_data(message)
                if usage:
                    final_usage = usage
                if content or thinking or tool_calls:
                    yield {
                        "content": content,
                        "thinking": thinking,
                        "tool_calls": tool_calls,
                    }
            if final_usage:
                yield {"usage": final_usage}
        finally:
            asyncio.create_task(self._delete_chat(chat_id))

    async def _do_non_stream_chat(
        self,
        model_id: str,
        messages: list[dict],
        **kwargs
    ) -> dict:
        """Qwen 非流式聊天"""
        await self.init_auth()

        tools = kwargs.get('tools')

        feature_config = self._build_feature_config(kwargs)

        logger.info(f"[QwenProvider] feature_config sent: {json.dumps(feature_config, ensure_ascii=False)}")

        chat_id = await self._create_chat(model_id)
        tools_prompt = self.build_tools_prompt(tools) if tools else ""
        combined_content = self.prepare_messages(messages, tools_prompt)

        request_messages = [{
            "fid": str(uuid.uuid4()),
            "parentId": None,
            "childrenIds": [str(uuid.uuid4())],
            "role": "user",
            "content": combined_content,
            "user_action": "chat",
            "files": [],
            "timestamp": int(time.time()),
            "models": [model_id],
            "chat_type": "t2t",
            "feature_config": feature_config,
            "extra": {"meta": {"subChatType": "t2t"}},
            "sub_chat_type": "t2t",
            "parent_id": None
        }]

        data = {
            "stream": True,
            "version": "2.1",
            "incremental_output": True,
            "chat_id": chat_id,
            "chat_mode": "normal",
            "model": model_id,
            "parent_id": None,
            "messages": request_messages,
            "timestamp": int(time.time()),
        }

        if tools:
            data["response_format"] = {"type": "json_object"}

        url = f"{self.BASE_URL}/api/v2/chat/completions"
        headers = self._build_auth_headers()
        params = {'chat_id': chat_id}

        full_content = ""
        full_thinking = ""
        full_tool_calls = []
        full_usage = None

        self._last_thinking_summary = ""
        try:
            async for message in self.send_sse_request(
                "POST", url, headers,
                params=params, data=json.dumps(data, ensure_ascii=False),
                response_headers_callback=kwargs.get("response_headers_callback"),
                router_request_headers_callback=kwargs.get("router_request_headers_callback"),
                router_request_body_callback=kwargs.get("router_request_body_callback"),
                router_request_path_callback=kwargs.get("router_request_path_callback"),
                router_response_body_callback=kwargs.get("router_response_body_callback")
            ):
                content, thinking, tool_calls, usage = self._parse_qwen_sse_data(message)
                full_content += content
                full_thinking += thinking
                full_tool_calls.extend(tool_calls)
                if usage:
                    full_usage = usage
        finally:
            asyncio.create_task(self._delete_chat(chat_id))

        # 解析工具调用
        cleaned_content, parsed_tool_calls = self.parse_tool_calls(full_content)
        all_tool_calls = full_tool_calls + parsed_tool_calls

        completion_id = generate_completion_id()
        result = self.build_openai_response(
            completion_id, model_id, cleaned_content,
            thinking=full_thinking,
            tool_calls=all_tool_calls if all_tool_calls else None
        )
        if full_usage:
            result["usage"] = full_usage
        return result

    def _thinking_summary_delta(self, event: dict) -> str:
        choices = event.get("choices") or []
        if not choices:
            return ""
        delta = (choices[0] or {}).get("delta") or {}
        if delta.get("phase") != "thinking_summary":
            return ""
        contents = (((delta.get("extra") or {}).get("summary_thought") or {}).get("content") or [])
        if not isinstance(contents, list):
            return ""
        summary = "\n\n".join(str(item) for item in contents if item)
        if not summary or summary == self._last_thinking_summary:
            return ""
        if self._last_thinking_summary and summary.startswith(self._last_thinking_summary):
            result = summary[len(self._last_thinking_summary):].lstrip("\n")
        else:
            result = summary
        self._last_thinking_summary = summary
        return result

    @staticmethod
    def _normalize_usage(usage: dict | None) -> dict | None:
        if not usage:
            return None
        prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or prompt_tokens + completion_tokens)
        normalized = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "reasoning_tokens": int((usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}).get("reasoning_tokens") or usage.get("reasoning_tokens") or 0),
        }
        if usage.get("prompt_tokens_details"):
            normalized["prompt_tokens_details"] = usage["prompt_tokens_details"]
        if usage.get("input_tokens_details"):
            normalized["prompt_tokens_details"] = usage["input_tokens_details"]
        if usage.get("completion_tokens_details"):
            normalized["completion_tokens_details"] = usage["completion_tokens_details"]
        if usage.get("output_tokens_details"):
            normalized["completion_tokens_details"] = usage["output_tokens_details"]
        normalized["input_tokens"] = prompt_tokens
        normalized["output_tokens"] = completion_tokens
        return normalized

    def _parse_qwen_sse_data(self, message: str) -> tuple[str, str, list, dict | None]:
        content, thinking, tool_calls = self.parse_sse_data(message)
        latest_usage = None
        for line in message.strip().split('\n'):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if not line_data or line_data == "[DONE]":
                continue
            try:
                event = json.loads(line_data)
            except json.JSONDecodeError:
                continue
            usage = self._normalize_usage(event.get("usage"))
            if usage:
                latest_usage = usage
            thinking_delta = self._thinking_summary_delta(event)
            if thinking_delta:
                thinking += thinking_delta
        return content, thinking, tool_calls, latest_usage

    async def clear_conversations(self, max_age_hours: int = 2):
        resp = await self.send_request("GET", "/api/v2/chats/", params={'page': 1, 'exclude_project': 'true'})
        conversations = resp['data']
        if not isinstance(conversations, list):
            logger.error(resp)
            return 0
        if len(conversations) == 0:
            logger.info(f"[qwen.clear] {self.username} no conversations")
            return 0

        # 找出过期的对话
        cutoff_time = time.time() - max_age_hours * 3600

        delete_count = 0
        for conv in conversations:
            update_time = conv.get('updateTime', '')
            if not update_time:
                continue
            try:
                # 解析 ISO 格式时间字符串为时间戳
                from datetime import datetime
                ts = datetime.fromisoformat(update_time.replace('Z', '+00:00')).timestamp()
            except (ValueError, TypeError):
                continue
            if ts < cutoff_time:
                resp = await self.send_request("DELETE", f"/api/v2/chats/{conv['id']}")
                if not resp.get('success'):
                    logger.warning(f"[qwen.clear] {self.username} delete failure")
                delete_count += 1
                await asyncio.sleep(1)
        if delete_count > 0:
            logger.info(f"[qwen.clear] {self.username} found {len(conversations)} "
                        f"expired to delete (total={delete_count})")

    async def _create_chat(self, model_id: str) -> str:
        """创建新对话"""

        data = {
            "title": "新建对话",
            "models": [model_id],
            "chat_mode": "normal",
            "chat_type": "t2t",
        }
        resp = await self.send_request("POST", "/api/v2/chats/new", data=json.dumps(data))
        if resp['data'] is None or resp['data'].get('id') is None:
            logger.error(resp)
        return resp['data']['id']

    async def _delete_chat(self, chat_id: str):
        """异步删除单个对话"""
        try:
            resp = await self.send_request("DELETE", f"/api/v2/chats/{chat_id}")
            if resp and resp.get('success'):
                logger.debug(f"[Qwen] 删除对话成功: {chat_id}")
            else:
                logger.warning(f"[Qwen] 删除对话失败: {chat_id}, resp={resp}")
        except Exception as e:
            logger.warning(f"[Qwen] 删除对话异常: {chat_id}, error={e}")


# 兼容旧导入
Qwen = QwenProvider


from message_utils import generate_completion_id


