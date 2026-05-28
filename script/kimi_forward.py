#!/usr/bin/env python3
"""Kimi Web 发送核心代码：获取模型列表、抓 nonce、发送消息。"""

import argparse
import asyncio
import json
import re
import time
import uuid
from typing import Any

import aiohttp


UPSTREAM_URL = "https://kimi-ai.chat/wp-admin/admin-ajax.php"
CHAT_PAGE_URL = "https://kimi-ai.chat/chat/"
KNOWN_MODELS = ["kimi-k2-instruct-0905", "kimi-k2-instruct"]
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
    "Referer": "https://kimi-ai.chat/chat/",
    "Origin": "https://kimi-ai.chat",
}

_nonce_cache: dict[str, Any] = {"value": None, "created_at": 0.0, "failures": 0}


class KimiError(Exception):
    pass


def get_models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": model,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "kimi-ai.chat",
            }
            for model in KNOWN_MODELS
        ],
    }


def new_session_id() -> str:
    return f"session_{int(time.time() * 1000)}_{uuid.uuid4().hex[:9]}"


async def fetch_nonce(session: aiohttp.ClientSession, force: bool = False) -> str:
    now = time.time()
    cached = _nonce_cache.get("value")
    cache_valid = (
        cached
        and now - float(_nonce_cache.get("created_at") or 0) < 6 * 60 * 60
        and int(_nonce_cache.get("failures") or 0) < 3
    )
    if not force and cache_valid:
        return str(cached)

    async with session.get(CHAT_PAGE_URL, headers=BROWSER_HEADERS) as response:
        html = await response.text()
        if response.status >= 400:
            raise KimiError(f"抓取聊天页失败: HTTP {response.status} {html[:500]}")

    match = re.search(r"var\s+kimi_ajax\s*=\s*(\{.*?\});", html, re.S)
    if not match:
        raise KimiError("页面 HTML 中未发现 kimi_ajax")

    ajax = json.loads(match.group(1))
    nonce = str(ajax.get("nonce") or "")
    if not nonce:
        raise KimiError("kimi_ajax 中无 nonce")

    _nonce_cache.update({"value": nonce, "created_at": now, "failures": 0})
    return nonce


def build_payload(message: str, model: str, nonce: str, session_id: str | None = None) -> dict[str, str]:
    upstream_model = MODEL_MAP.get(model)
    if not upstream_model:
        raise KimiError(f"不支持的模型: {model}")

    return {
        "action": "kimi_send_message",
        "nonce": nonce,
        "message": message,
        # "model": upstream_model,
        'stream': True,
        "session_id": session_id or new_session_id(),
    }


async def send_message(
    message: str,
    model: str = "kimi-k2-instruct-0905",
    session_id: str | None = None,
    max_attempts: int = 2,
) -> str:
    headers = {
        **BROWSER_HEADERS,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }

    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        nonce = await fetch_nonce(session)

        for attempt in range(max_attempts):
            payload = build_payload(message, model, nonce, session_id)
            async with session.post(UPSTREAM_URL, headers=headers, data=payload) as response:
                text = await response.text()
                if response.status >= 500:
                    raise KimiError(f"上游 HTTP {response.status}: {text[:1000]}")
                if response.status >= 400:
                    raise KimiError(f"上游 HTTP {response.status}: {text[:1000]}")

            result = json.loads(text)
            if result.get("success"):
                _nonce_cache["failures"] = 0
                data = result.get("data")
                if isinstance(data, dict):
                    return str(data.get("message") or "")
                return str(data or "")

            _nonce_cache["failures"] = int(_nonce_cache.get("failures") or 0) + 1
            if attempt + 1 >= max_attempts:
                raise KimiError(f"上游请求失败: {result.get('data')}")
            nonce = await fetch_nonce(session, force=True)

    return ""


async def test_send(message: str, model: str) -> None:
    print("models:")
    print(json.dumps(get_models(), ensure_ascii=False, indent=2))
    print("\nrequest:")
    print(json.dumps({"model": model, "message": message}, ensure_ascii=False, indent=2))
    print("\nresponse:")
    print(await send_message(message, model=model))


async def main():
    print(get_models())
    print(await test_send('介绍下自己', 'kimi-k2-instruct-0905'))


if __name__ == "__main__":
    asyncio.run(main())
