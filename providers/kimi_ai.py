"""kimi-ai.chat provider."""
import json
import re
import time
import uuid
from typing import Any, AsyncGenerator

import aiohttp
from fastapi import HTTPException

from message_utils import combine_messages, generate_completion_id, make_openai_response
from providers.custom import CustomProvider
from tool_utils import generate_tools_prompt


UPSTREAM_URL = "https://kimi-ai.chat/wp-admin/admin-ajax.php"
CHAT_PAGE_URL = "https://kimi-ai.chat/chat/"
KNOWN_MODELS = ["kimi-k2-instruct-0905", "kimi-k2-instruct", "kimi-k2.5", "kimi-k2.6"]
MODEL_MAP = {
    "kimi-k2.5": "accounts/fireworks/models/kimi-k2p5",
    "kimi-k2.6": "accounts/fireworks/models/kimi-k2p6",
    "kimi-k2-instruct-0905": "moonshotai/Kimi-K2-Instruct-0905",
    "kimi-k2-instruct": "moonshotai/Kimi-K2-Instruct",
}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": CHAT_PAGE_URL,
    "Origin": "https://kimi-ai.chat",
}


class KimiAiProvider(CustomProvider):
    PROVIDER_NAME = "kimi-ai"
    SUPPORTS_MULTI_MESSAGES = True

    _nonce_cache: dict[str, Any] = {"value": None, "created_at": 0.0, "failures": 0}

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        kwargs.setdefault("base_url", "https://kimi-ai.chat")
        kwargs.setdefault("auto_update_models", False)
        kwargs.setdefault("supports_stream", True)
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "kimi-ai"
        self.upstream_url = kwargs.get("upstream_url") or UPSTREAM_URL
        self.chat_page_url = kwargs.get("chat_page_url") or CHAT_PAGE_URL

    def is_init(self) -> bool:
        return True

    async def check_auth(self) -> bool:
        try:
            async with self._make_session() as session:
                await self._fetch_nonce(session)
            return True
        except Exception:
            return False

    async def fetch_upstream_model_list(self) -> list[dict]:
        now = int(time.time())
        return [{"id": model, "object": "model", "created": now, "owned_by": "kimi-ai.chat"} for model in KNOWN_MODELS]

    async def _do_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
        yield {}
        text = await self._send_message(model_id, messages, **kwargs)
        if text:
            yield {"content": text, "thinking": "", "tool_calls": []}

    async def _do_non_stream_chat(self, model_id: str, messages: list[dict], **kwargs) -> dict:
        text = await self._send_message(model_id, messages, **kwargs)
        return make_openai_response(generate_completion_id(), model_id, text)

    async def _send_message(self, model_id: str, messages: list[dict], **kwargs) -> str:
        model = self._upstream_model_id(model_id)
        if model not in MODEL_MAP:
            raise HTTPException(status_code=400, detail=f"不支持的模型: {model_id}")
        tools_prompt = generate_tools_prompt(kwargs.get("tools") or []) if kwargs.get("tools") else ""
        message = combine_messages(messages, tools_prompt)
        session_id = kwargs.get("session_id") or f"session_{int(time.time() * 1000)}_{uuid.uuid4().hex[:9]}"
        headers = {
            **BROWSER_HEADERS,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        async with self._make_session() as session:
            nonce = await self._fetch_nonce(session)
            for attempt in range(2):
                payload = {
                    "action": "kimi_send_message",
                    "nonce": nonce,
                    "message": message,
                    "stream": "true",
                    "session_id": session_id,
                }
                await self.record_router_request_body({"model": model, **payload}, kwargs)
                async with session.post(self.upstream_url, headers=headers, data=payload, proxy=self.proxy) as response:
                    text = await response.text()
                    await self.record_response_headers({**dict(response.headers), ":status": str(response.status)}, kwargs)
                    await self.record_router_response_body(text, kwargs)
                    if response.status >= 400:
                        raise HTTPException(status_code=response.status, detail=text[:1000])
                try:
                    result = json.loads(text)
                except json.JSONDecodeError as e:
                    raise HTTPException(status_code=502, detail=f"kimi-ai 返回非 JSON: {text[:500]}") from e
                if result.get("success"):
                    self._nonce_cache["failures"] = 0
                    data = result.get("data")
                    if isinstance(data, dict):
                        return str(data.get("message") or "")
                    return str(data or "")
                self._nonce_cache["failures"] = int(self._nonce_cache.get("failures") or 0) + 1
                if attempt == 1:
                    raise HTTPException(status_code=502, detail=f"kimi-ai 请求失败: {result.get('data')}")
                nonce = await self._fetch_nonce(session, force=True)
        return ""

    async def _fetch_nonce(self, session: aiohttp.ClientSession, force: bool = False) -> str:
        now = time.time()
        cached = self._nonce_cache.get("value")
        cache_valid = cached and now - float(self._nonce_cache.get("created_at") or 0) < 6 * 60 * 60 and int(self._nonce_cache.get("failures") or 0) < 3
        if not force and cache_valid:
            return str(cached)
        async with session.get(self.chat_page_url, headers=BROWSER_HEADERS, proxy=self.proxy) as response:
            html = await response.text()
            if response.status >= 400:
                raise HTTPException(status_code=response.status, detail=f"抓取 kimi-ai 聊天页失败: {html[:500]}")
        match = re.search(r"var\s+kimi_ajax\s*=\s*(\{.*?\});", html, re.S)
        if not match:
            raise HTTPException(status_code=502, detail="页面 HTML 中未发现 kimi_ajax")
        ajax = json.loads(match.group(1))
        nonce = str(ajax.get("nonce") or "")
        if not nonce:
            raise HTTPException(status_code=502, detail="kimi_ajax 中无 nonce")
        self._nonce_cache.update({"value": nonce, "created_at": now, "failures": 0})
        return nonce

    def _upstream_model_id(self, model_id: str) -> str:
        return model_id if model_id in MODEL_MAP else super()._upstream_model_id(model_id)
