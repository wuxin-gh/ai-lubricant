"""微信 iLink Bot 协议客户端（纯 HTTP，独立于渠道/供应商框架）。

协议来源：``Tencent/openclaw-weixin`` 官方公开文档（docs/protocol_zh_CN.md）。
所有接口都是 HTTPS + JSON：

- 登录：``POST /ilink/bot/get_bot_qrcode?bot_type=3``（免鉴权）→
  ``GET /ilink/bot/get_qrcode_status?qrcode=...`` 长轮询（应用头 only）。
- Bot API：``getupdates``（长轮询，游标 ``get_updates_buf``）/ ``sendmessage`` /
  ``getconfig`` / ``sendtyping`` / ``msg/notifystart`` / ``msg/notifystop``，
  鉴权 ``AuthorizationType: ilink_bot_token`` + ``Bearer <bot_token>``。

业务返回码：``ret``/``errcode`` 为 0 表示成功；``-14`` 表示登录态失效（账号级，
触发一小时暂停语义），调用方应停轮询并引导重新扫码。
"""
from __future__ import annotations

import base64
import random
import uuid
from typing import Any

import httpx
from loguru import logger

DEFAULT_API_BASE = "https://ilinkai.weixin.qq.com"

# 与官方插件保持同形（bot_agent 仅观测用，不参与鉴权；混同官方流量最稳）。
_CHANNEL_VERSION = "2.4.8"
_BOT_AGENT = "OpenClaw"
# 插件版本按 0x00MMNNPP 编码后转十进制字符串：2.4.8 -> 0x00020408 -> 132104。
_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 8)
_BOT_TYPE = "3"

# 长轮询读超时：服务端 35s 建议值 + 余量。
_LONG_POLL_TIMEOUT = httpx.Timeout(15.0, read=50.0)
_SHORT_TIMEOUT = httpx.Timeout(15.0)

_TEXT_CHUNK_LIMIT = 1800  # 出站长文本分片上限（微信单条消息安全长度）


class IlinkError(Exception):
    """iLink 业务错误（HTTP 成功但 ret/errcode 非零，或 HTTP 失败）。"""

    def __init__(self, message: str, *, ret: int = 0, errcode: int = 0) -> None:
        super().__init__(message)
        self.ret = ret
        self.errcode = errcode


class IlinkTokenExpired(IlinkError):
    """ret/errcode == -14：bot_token 登录态失效。"""

    def __init__(self, message: str = "ilink token expired (-14)") -> None:
        super().__init__(message, ret=-14, errcode=-14)


def _base_info() -> dict[str, str]:
    return {"channel_version": _CHANNEL_VERSION, "bot_agent": _BOT_AGENT}


def _uin_header() -> str:
    """X-WECHAT-UIN：随机 uint32 的十进制字符串再 base64。"""
    return base64.b64encode(str(random.getrandbits(32)).encode()).decode()


def _app_headers() -> dict[str, str]:
    return {
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": _CLIENT_VERSION,
    }


def _qr_post_headers() -> dict[str, str]:
    """get_bot_qrcode 的 POST 头：Content-Type + AuthorizationType + UIN，无 Authorization。"""
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _uin_header(),
        **_app_headers(),
    }


def _auth_headers(token: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {token}",
        "X-WECHAT-UIN": _uin_header(),
        **_app_headers(),
    }


def _check_business(data: dict[str, Any], *, strict: bool = True) -> dict[str, Any]:
    ret = data.get("ret")
    errcode = data.get("errcode")
    if ret == -14 or errcode == -14:
        raise IlinkTokenExpired()
    if strict and isinstance(ret, int) and ret != 0:
        raise IlinkError(str(data.get("errmsg") or f"ret={ret}"), ret=ret, errcode=int(errcode or 0))
    return data


async def get_bot_qrcode(
    base_url: str = DEFAULT_API_BASE,
    *,
    local_token_list: list[str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """拿登录二维码。返回 {qrcode, qrcode_img_content}（后者是要编码进二维码的 URL 串）。

    ``local_token_list``：把调用方**已有的 bot token（最多 10 个）**上报，服务端据此
    识别「扫码的这个微信是否已绑过本实例」——已绑则回 ``binded_redirect`` 而不是重复
    发新 bot（官方客户端同口径）。一个微信号在同一实例下只有一个 bot，靠它防重复。
    """
    own = client is None
    http = client or httpx.AsyncClient(timeout=_SHORT_TIMEOUT)
    try:
        resp = await http.post(
            f"{base_url}/ilink/bot/get_bot_qrcode",
            params={"bot_type": _BOT_TYPE},
            json={"local_token_list": list(local_token_list or [])[:10]},
            headers=_qr_post_headers(),
        )
        resp.raise_for_status()
        data = resp.json()
    finally:
        if own:
            await http.aclose()
    if not data.get("qrcode"):
        raise IlinkError("get_bot_qrcode 返回缺少 qrcode 字段")
    return {"qrcode": data["qrcode"], "qrcode_img_content": data.get("qrcode_img_content", "")}


async def get_qrcode_status(
    base_url: str,
    qrcode: str,
    verify_code: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """长轮询二维码扫码状态（应用头 only，无鉴权）。

    status ∈ wait | scaned | need_verifycode | verify_code_blocked | expired |
    scaned_but_redirect（带 redirect_host）| binded_redirect | confirmed。
    confirmed 附带 bot_token / ilink_bot_id / baseurl / ilink_user_id。
    """
    params: dict[str, str] = {"qrcode": qrcode}
    if verify_code:
        params["verify_code"] = verify_code
    own = client is None
    http = client or httpx.AsyncClient(timeout=_LONG_POLL_TIMEOUT)
    try:
        resp = await http.get(
            f"{base_url}/ilink/bot/get_qrcode_status", params=params, headers=_app_headers()
        )
        resp.raise_for_status()
        return resp.json()
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        # 长轮询超时/网络抖动按 wait 处理（官方客户端同口径）。
        logger.debug(f"[wechat-ilink] qrcode poll transient: {exc}")
        return {"status": "wait"}
    finally:
        if own:
            await http.aclose()


async def get_updates(
    base_url: str, token: str, cursor: str = "", *, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    """长轮询收消息。返回 {ret, msgs, get_updates_buf, longpolling_timeout_ms}。"""
    own = client is None
    http = client or httpx.AsyncClient(timeout=_LONG_POLL_TIMEOUT)
    try:
        resp = await http.post(
            f"{base_url}/ilink/bot/getupdates",
            json={"get_updates_buf": cursor, "base_info": _base_info()},
            headers=_auth_headers(token),
        )
        resp.raise_for_status()
        return _check_business(resp.json())
    except (httpx.TimeoutException, httpx.TransportError):
        # 长轮询超时 = 本轮无消息，空结果继续下一轮。
        return {"ret": 0, "msgs": [], "get_updates_buf": ""}
    finally:
        if own:
            await http.aclose()


async def send_message(
    base_url: str,
    token: str,
    *,
    to_user_id: str,
    text: str,
    context_token: str = "",
    run_id: str = "",
    client: httpx.AsyncClient | None = None,
) -> None:
    """发文本消息。context_token 缺失时照发（官方客户端告警后继续，服务端是否接受未承诺）。"""
    msg: dict[str, Any] = {
        "from_user_id": "",
        "to_user_id": to_user_id,
        "client_id": uuid.uuid4().hex,
        "message_type": 2,
        "message_state": 2,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }
    if context_token:
        msg["context_token"] = context_token
    if run_id:
        msg["run_id"] = run_id
    own = client is None
    http = client or httpx.AsyncClient(timeout=_SHORT_TIMEOUT)
    try:
        resp = await http.post(
            f"{base_url}/ilink/bot/sendmessage",
            json={"msg": msg, "base_info": _base_info()},
            headers=_auth_headers(token),
        )
        resp.raise_for_status()
        _check_business(resp.json())
    finally:
        if own:
            await http.aclose()


async def get_config(
    base_url: str,
    token: str,
    ilink_user_id: str,
    context_token: str = "",
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """取账号配置（含 typing ticket）。"""
    body: dict[str, Any] = {"ilink_user_id": ilink_user_id, "base_info": _base_info()}
    if context_token:
        body["context_token"] = context_token
    own = client is None
    http = client or httpx.AsyncClient(timeout=_SHORT_TIMEOUT)
    try:
        resp = await http.post(
            f"{base_url}/ilink/bot/getconfig", json=body, headers=_auth_headers(token)
        )
        resp.raise_for_status()
        return _check_business(resp.json(), strict=False)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise IlinkError(f"getconfig 网络失败: {exc}") from exc
    finally:
        if own:
            await http.aclose()


async def send_typing(
    base_url: str,
    token: str,
    *,
    ilink_user_id: str,
    typing_ticket: str,
    status: int,
    client: httpx.AsyncClient | None = None,
) -> None:
    """设置/取消输入状态：status 1 = 正在输入，2 = 取消。不解析业务返回码。"""
    own = client is None
    http = client or httpx.AsyncClient(timeout=_SHORT_TIMEOUT)
    try:
        await http.post(
            f"{base_url}/ilink/bot/sendtyping",
            json={
                "ilink_user_id": ilink_user_id,
                "typing_ticket": typing_ticket,
                "status": status,
                "base_info": _base_info(),
            },
            headers=_auth_headers(token),
        )
    except (httpx.TimeoutException, httpx.TransportError):
        pass  # typing 是纯提示，失败静默
    finally:
        if own:
            await http.aclose()


async def notify(base_url: str, token: str, *, start: bool, client: httpx.AsyncClient | None = None) -> None:
    """notifystart / notifystop：渠道生命周期上报，非零 ret 只记日志。"""
    path = "/ilink/bot/msg/notifystart" if start else "/ilink/bot/msg/notifystop"
    own = client is None
    http = client or httpx.AsyncClient(timeout=_SHORT_TIMEOUT)
    try:
        resp = await http.post(
            f"{base_url}{path}", json={"base_info": _base_info()}, headers=_auth_headers(token)
        )
        resp.raise_for_status()
        data = _check_business(resp.json(), strict=False)
        if isinstance(data.get("ret"), int) and data["ret"] != 0:
            logger.warning(f"[wechat-ilink] notify({'start' if start else 'stop'}) ret={data['ret']}")
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        logger.warning(f"[wechat-ilink] notify 网络失败: {exc}")
    finally:
        if own:
            await http.aclose()


def extract_text(item_list: list[dict[str, Any]] | None) -> str:
    """从入站消息的 item_list 提取文本：type=1 的 text_item.text + type=3 语音的转写 text。"""
    parts: list[str] = []
    for item in item_list or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == 1:
            text = (item.get("text_item") or {}).get("text") or ""
            if text:
                parts.append(text)
        elif item.get("type") == 3:
            text = (item.get("voice_item") or {}).get("text") or ""
            if text:
                parts.append(text)
    return "\n".join(part.strip() for part in parts if part.strip())


def chunk_text(text: str, limit: int = _TEXT_CHUNK_LIMIT) -> list[str]:
    """长文本分片：优先按换行边界切，避免把句子腰斩。"""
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
