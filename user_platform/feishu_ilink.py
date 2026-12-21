"""飞书开放平台协议客户端（httpx 手写，与 wechat_ilink.py 同风格、MockTransport 可测）。

只覆盖 Bot 通道需要的最小面：

* ``get_tenant_access_token`` —— app 凭据换租户 token（约 2h），内存缓存按
  ``app_id`` 键复用（同一应用多 bot / 多处调用只打一次）；到期前 5 分钟刷新。
* ``get_bot_info`` —— ``bot/v3/info``，接入时校验凭据 + 取 bot open_id/app_name。
* ``send_text`` —— ``im/v1/messages``（receive_id_type=chat_id，p2p/群通用），
  长文本按 ``chunk_text`` 分片逐条发；token 类错误码强制刷新重试一次。
* ``send_webhook`` —— 自定义机器人 webhook（可选签名密钥，签名复用
  ``notify_dispatch.sign_feishu``，避免两份 crypto）。
* 事件纯函数：``extract_text_from_event / strip_mention_placeholders /
  is_bot_mentioned / should_handle_event``（群聊只回 @机器人，防自环防误回）。

SDK（lark-oapi）只用于 WS 长连接收事件（见 bots/channels/feishu.py），REST 全走这里。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import httpx

from .notify_dispatch import sign_feishu

FEISHU_BASE = "https://open.feishu.cn/open-apis"
_HTTP_TIMEOUT = 10.0
_TOKEN_MARGIN = 300  # 提前 5 分钟刷新
TEXT_CHUNK_LIMIT = 3000  # 字符；远低于 im 文本与 webhook 请求体上限，保守取值

# token 失效类错误码（发消息时遇到 → 强制刷新 token 重试一次，再失败抛 FeishuTokenInvalid）
_TOKEN_ERROR_CODES = {99991661, 99991663, 99991664, 99991668}


class FeishuError(Exception):
    """飞书业务/传输错误。code=开放平台业务码，http_status=HTTP 状态。"""

    def __init__(self, message: str, *, code: int = 0, http_status: int = 0) -> None:
        super().__init__(message)
        self.code = int(code)
        self.http_status = int(http_status)


class FeishuTokenInvalid(FeishuError):
    """app 凭据失效（token 换取失败/发消息遇 token 错误码且重试仍失败）。"""


# ==================== tenant_access_token ====================

# {app_id: (token, expire_at_epoch)}
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
_TOKEN_LOCK = threading.Lock()


def _auth_error(message: str, code: int) -> FeishuError:
    return FeishuError(message, code=code)


async def get_tenant_access_token(
    app_id: str, app_secret: str, *, client: httpx.AsyncClient | None = None, force: bool = False
) -> str:
    """取租户 token；内存缓存（键=app_id），到期前 ``_TOKEN_MARGIN`` 秒强制刷新。"""
    app_id = (app_id or "").strip()
    now = time.time()
    if not force:
        with _TOKEN_LOCK:
            cached = _TOKEN_CACHE.get(app_id)
        if cached and cached[1] - _TOKEN_MARGIN > now:
            return cached[0]
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    try:
        resp = await client.post(
            f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        )
        data = resp.json() if resp.status_code < 400 else {}
        code = int(data.get("code", -1) if isinstance(data, dict) else -1)
        token = str(data.get("tenant_access_token") or "") if isinstance(data, dict) else ""
        if code != 0 or not token:
            msg = str(data.get("msg") or "tenant_access_token 获取失败") if isinstance(data, dict) else f"HTTP {resp.status_code}"
            raise _auth_error(msg, code)
        expire = int(data.get("expire") or 7200)
        with _TOKEN_LOCK:
            _TOKEN_CACHE[app_id] = (token, now + max(expire, _TOKEN_MARGIN + 60))
        return token
    finally:
        if own:
            await client.aclose()


def _clear_token_cache(app_id: str | None = None) -> None:
    with _TOKEN_LOCK:
        if app_id is None:
            _TOKEN_CACHE.clear()
        else:
            _TOKEN_CACHE.pop(app_id, None)


# ==================== 请求骨架 ====================


def _check_business(data: dict[str, Any], *, http_status: int, path: str) -> dict[str, Any]:
    code = int(data.get("code", -1) if isinstance(data, dict) else -1)
    if http_status >= 400:
        raise FeishuError(f"{path} HTTP {http_status}: {str(data)[:300]}", http_status=http_status)
    if code != 0:
        msg = str(data.get("msg") or data.get("message") or f"{path} 业务错误 code={code}")
        raise FeishuError(msg, code=code, http_status=http_status)
    return data


async def _post_json(
    client: httpx.AsyncClient, url: str, *, token: str, body: dict[str, Any], path: str
) -> dict[str, Any]:
    resp = await client.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
        json=body,
    )
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return _check_business(data, http_status=resp.status_code, path=path)


# ==================== bot info / 发消息 ====================


async def get_bot_info(
    app_id: str, app_secret: str, *, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    """校验凭据并取机器人信息：返回 ``{"open_id", "app_name", ...}``（无则空 dict）。"""
    token = await get_tenant_access_token(app_id, app_secret, client=client, force=True)
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    try:
        resp = await client.get(f"{FEISHU_BASE}/bot/v3/info", headers={"Authorization": f"Bearer {token}"})
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        _check_business(data, http_status=resp.status_code, path="bot/v3/info")
        bot = data.get("bot")
        return dict(bot) if isinstance(bot, dict) else {}
    finally:
        if own:
            await client.aclose()


async def send_text(
    app_id: str,
    app_secret: str,
    *,
    receive_id: str,
    receive_id_type: str = "chat_id",
    text: str,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """发一条文本（自动分片），返回各片 message_id。

    token 类错误码：强制刷新 token 重试一次；仍失败抛 ``FeishuTokenInvalid``。
    """
    chunks = chunk_text(text, TEXT_CHUNK_LIMIT)
    if not chunks:
        return []
    token = await get_tenant_access_token(app_id, app_secret, client=client)
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    message_ids: list[str] = []
    try:
        for chunk in chunks:
            body = {
                "receive_id": receive_id,
                "msg_type": "text",
                "content": json.dumps({"text": chunk}, ensure_ascii=False),
            }
            url = f"{FEISHU_BASE}/im/v1/messages?receive_id_type={receive_id_type}"
            retried = False
            while True:
                try:
                    data = await _post_json(client, url, token=token, body=body, path="im/v1/messages")
                    break
                except FeishuError as exc:
                    if retried or exc.code not in _TOKEN_ERROR_CODES:
                        if exc.code in _TOKEN_ERROR_CODES:
                            raise FeishuTokenInvalid(str(exc), code=exc.code) from exc
                        raise
                    # token 失效：强制刷新后重试一次；刷新本身失败 = 凭据真失效。
                    _clear_token_cache(app_id)
                    try:
                        token = await get_tenant_access_token(app_id, app_secret, client=client, force=True)
                    except FeishuError as auth_exc:
                        raise FeishuTokenInvalid(str(auth_exc), code=auth_exc.code) from auth_exc
                    retried = True
            data = data or {}
            mid = str((data.get("data") or {}).get("message_id") or "")
            message_ids.append(mid)
    finally:
        if own:
            await client.aclose()
    return message_ids


async def send_webhook(
    webhook_url: str, *, text: str, secret: str = "", client: httpx.AsyncClient | None = None
) -> None:
    """自定义机器人 webhook 出站（分片发送；配了签名密钥时每片重新计算 timestamp/sign）。"""
    url = (webhook_url or "").strip()
    if not url:
        raise FeishuError("webhook 地址为空")
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    try:
        for chunk in chunk_text(text, TEXT_CHUNK_LIMIT):
            body: dict[str, Any] = {"msg_type": "text", "content": {"text": chunk}}
            if secret:
                body.update(sign_feishu(secret))
            resp = await client.post(url, json=body)
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if not isinstance(data, dict):
                data = {}
            if resp.status_code >= 400:
                raise FeishuError(f"webhook HTTP {resp.status_code}: {str(data)[:300]}", http_status=resp.status_code)
            code = data.get("code", data.get("StatusCode", data.get("errcode", 0)))
            if code not in (0, None, "0"):
                msg = str(data.get("msg") or data.get("errmsg") or str(data)[:300])
                raise FeishuError(f"webhook 拒绝（code={code}）: {msg}", code=int(code) if code else 0)
    finally:
        if own:
            await client.aclose()


# ==================== 纯函数（可单测） ====================


def chunk_text(text: str, limit: int = TEXT_CHUNK_LIMIT) -> list[str]:
    """长文本分片：优先按换行边界切，避免把句子腰斩（与 wechat_ilink 同口径）。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", int(limit * 0.5), limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


def _mention_key(item: Any, attr: str) -> str:
    if isinstance(item, dict):
        return str(item.get(attr) or "")
    return str(getattr(item, attr, "") or "")


def extract_text_from_event(message: Any) -> str:
    """事件 message → 文本。仅 text 类型；content 是 JSON 字符串。"""
    message_type = _mention_key(message, "message_type")
    if message_type != "text":
        return ""
    content = _mention_key(message, "content")
    if not content:
        return ""
    try:
        data = json.loads(content)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("text") or "").strip()


def strip_mention_placeholders(text: str, mentions: list[Any]) -> str:
    """剥掉 ``@_user_1`` 这类 mention 占位符（key 在文本中原样出现）。"""
    out = str(text or "")
    for m in mentions or []:
        key = _mention_key(m, "key")
        if key:
            out = out.replace(key, "")
    # 合并多余空白
    import re

    return re.sub(r"[ \t]{2,}", " ", out).strip()


def is_bot_mentioned(mentions: list[Any], bot_open_id: str) -> bool:
    if not bot_open_id:
        return False
    for m in mentions or []:
        mid = _mention_key(m, "id")
        id_type = _mention_key(m, "id_type")
        if mid and mid == bot_open_id and id_type in ("", "open_id"):
            return True
    return False


def should_handle_event(
    chat_type: str, sender_type: str, mentions: list[Any], bot_open_id: str
) -> bool:
    """入站事件过滤：应用自身消息不回（防自环）；p2p 全回；群聊仅 @机器人 时回。"""
    if str(sender_type or "") == "app":
        return False
    if str(chat_type or "") != "group":
        return True
    return is_bot_mentioned(mentions, bot_open_id)
