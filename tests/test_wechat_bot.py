"""微信 iLink bot（用户资源域）单测：协议客户端 + 登录状态机 + 出参掩码。

不触网：协议客户端用 httpx MockTransport 打桩；DB 相关路径只测不落库的
纯函数与出参序列化（Tortoise 需要 PG 基线，见 tests-need-postgres-baseline）。
"""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from user_platform import wechat_ilink as w


# ==================== 协议客户端 ====================


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_get_bot_qrcode_shape():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"qrcode": "QR123", "qrcode_img_content": "https://x/qr?a=1"})

    async with _client(handler) as http:
        data = await w.get_bot_qrcode("https://ilinkai.weixin.qq.com", client=http)

    assert data == {"qrcode": "QR123", "qrcode_img_content": "https://x/qr?a=1"}
    assert "bot_type=3" in captured["url"]
    # 登录 POST 头：带 AuthorizationType/UIN，不带 Authorization
    assert captured["headers"]["authorizationtype"] == "ilink_bot_token"
    assert "authorization" not in captured["headers"]
    # UIN 可反解（base64(十进制串)）
    uin = base64.b64decode(captured["headers"]["x-wechat-uin"]).decode()
    assert uin.isdigit()
    assert captured["body"] == {"local_token_list": []}


@pytest.mark.asyncio
async def test_get_qrcode_status_confirmed():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "get_qrcode_status" in str(request.url)
        assert "qrcode=QR123" in str(request.url)
        # 状态轮询只带应用头，不带鉴权
        assert "authorization" not in dict(request.headers)
        return httpx.Response(
            200,
            json={
                "status": "confirmed",
                "bot_token": "T",
                "ilink_bot_id": "B1",
                "baseurl": "https://other.host",
                "ilink_user_id": "U1",
            },
        )

    async with _client(handler) as http:
        data = await w.get_qrcode_status("https://x", "QR123", client=http)

    assert data["status"] == "confirmed"
    assert data["ilink_bot_id"] == "B1"


@pytest.mark.asyncio
async def test_get_qrcode_status_network_error_is_wait():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async with _client(handler) as http:
        data = await w.get_qrcode_status("https://x", "QR123", client=http)
    assert data == {"status": "wait"}


@pytest.mark.asyncio
async def test_get_updates_headers_and_cursor():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"ret": 0, "msgs": [], "get_updates_buf": "CUR", "longpolling_timeout_ms": 35000},
        )

    async with _client(handler) as http:
        data = await w.get_updates("https://x", "TOKEN", "OLD", client=http)

    assert data["get_updates_buf"] == "CUR"
    assert captured["headers"]["authorizationtype"] == "ilink_bot_token"
    assert captured["headers"]["authorization"] == "Bearer TOKEN"
    assert captured["body"]["get_updates_buf"] == "OLD"
    assert captured["body"]["base_info"]["bot_agent"] == "OpenClaw"


@pytest.mark.asyncio
async def test_get_updates_timeout_is_empty():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("long poll timeout")

    async with _client(handler) as http:
        data = await w.get_updates("https://x", "T", "", client=http)
    assert data == {"ret": 0, "msgs": [], "get_updates_buf": ""}


@pytest.mark.asyncio
async def test_business_ret_minus14_raises_token_expired():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ret": -14, "errmsg": "expired"})

    async with _client(handler) as http:
        with pytest.raises(w.IlinkTokenExpired):
            await w.get_updates("https://x", "T", "", client=http)


@pytest.mark.asyncio
async def test_send_message_body():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ret": 0, "errmsg": ""})

    async with _client(handler) as http:
        await w.send_message(
            "https://x", "T", to_user_id="PEER", text="你好", context_token="CTX", client=http
        )

    msg = captured["body"]["msg"]
    assert msg["to_user_id"] == "PEER"
    assert msg["message_type"] == 2
    assert msg["context_token"] == "CTX"
    assert msg["item_list"] == [{"type": 1, "text_item": {"text": "你好"}}]
    assert msg["client_id"]


@pytest.mark.asyncio
async def test_send_message_business_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ret": 5, "errmsg": "no peer"})

    async with _client(handler) as http:
        with pytest.raises(w.IlinkError) as exc_info:
            await w.send_message("https://x", "T", to_user_id="P", text="x", client=http)
    assert exc_info.value.ret == 5


# ==================== 纯函数 ====================


def test_extract_text_mixed_items():
    items = [
        {"type": 1, "text_item": {"text": "第一段"}},
        {"type": 2, "image_item": {"aeskey": "k"}},  # 媒体忽略
        {"type": 3, "voice_item": {"text": "语音转写"}},
    ]
    assert w.extract_text(items) == "第一段\n语音转写"
    assert w.extract_text(None) == ""
    assert w.extract_text([{"type": 1, "text_item": {"text": ""}}]) == ""


def test_chunk_text_boundaries():
    assert w.chunk_text("") == []
    assert w.chunk_text("短文本") == ["短文本"]
    long = "\n".join(f"line{i}" for i in range(500))
    chunks = w.chunk_text(long, 500)
    assert all(len(c) <= 500 for c in chunks)
    assert "\n".join(chunks) == long  # 分片无损（换行边界切，strip 不吃正文）


# ==================== 服务层（不落库部分） ====================


def test_login_session_isolated_by_owner():
    from user_platform.wechat_bot_service import _LOGIN_SESSIONS, get_login

    _LOGIN_SESSIONS["s1"] = {
        "login_id": "s1",
        "owner_id": "user-a",
        "name": "n",
        "bot_id": None,
        "qrcode": "q",
        "qr_image": "data:",
        "api_base": "https://x",
        "status": "waiting",
        "error": "",
        "bot": None,
        "pending_verify_code": None,
        "expires_at": 9e12,
        "task": None,
    }

    import asyncio

    async def _run():
        snap = await get_login("user-a", "s1")
        assert snap["status"] == "waiting"
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await get_login("user-b", "s1")
        assert exc_info.value.status_code == 404

    asyncio.run(_run())
    _LOGIN_SESSIONS.pop("s1", None)


# ==================== 主动发送 / 通知投递 ====================


@pytest.mark.asyncio
async def test_send_to_bot_validates_empty_text(monkeypatch):
    """send_to_bot 空文本 400；token/peer 校验路径不打网。"""
    from fastapi import HTTPException
    from user_platform import wechat_bot_service as svc

    class FakeBot:
        id = "b1"
        owner_id = "u1"
        bot_token = "plain:tok"
        status = "active"
        base_url = "https://x"
        peer_id = "P1"
        context_token = "C1"

    async def fake_get_owned(owner_id, bot_id):
        if owner_id != "u1":
            raise HTTPException(status_code=404, detail="wechat bot not found")
        return FakeBot()

    monkeypatch.setattr(svc, "_get_owned_bot", fake_get_owned)

    with pytest.raises(HTTPException) as exc_info:
        await svc.send_to_bot("u1", "b1", text="   ")
    assert exc_info.value.status_code == 400

    # 空文本通过、无 peer：bot 无 peer_id 且未显式指定 → 400
    FakeBot.peer_id = ""
    with pytest.raises(HTTPException) as exc_info:
        await svc.send_to_bot("u1", "b1", text="hi")
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_send_to_bot_chunks_and_sends(monkeypatch):
    from user_platform import wechat_bot_service as svc

    class FakeBot:
        id = "b1"
        owner_id = "u1"
        bot_token = "plain:tok"
        status = "active"
        base_url = "https://x"
        peer_id = "P1"
        context_token = "C1"

    async def fake_get_owned(owner_id, bot_id):
        return FakeBot()

    sent = []

    async def fake_send_message(base_url, token, *, to_user_id, text, context_token="", run_id="", client=None):
        sent.append((to_user_id, text, context_token))

    monkeypatch.setattr(svc, "_get_owned_bot", fake_get_owned)
    monkeypatch.setattr(svc.ilink, "send_message", fake_send_message)

    result = await svc.send_to_bot("u1", "b1", text="x" * 4000)
    assert result["sent"] == 3  # 4000 字符按 1800 上限分片 = 3 片
    assert all(to == "P1" and ctx == "C1" for to, _, ctx in sent)


@pytest.mark.asyncio
async def test_deliver_notification_skips_without_peer(monkeypatch):
    from user_platform import wechat_bot_service as svc
    from user_platform import wechat_ilink as w

    class FakeBot:
        id = "b1"
        bot_token = "plain:tok"
        status = "active"
        base_url = "https://x"
        peer_id = ""
        context_token = ""

    status, error = await svc.deliver_notification(FakeBot(), title="t", message="m")
    assert status == "skipped"
    assert "聊过天" in error

    # -14 → failed + bot 标记 expired
    class FakeBot2(FakeBot):
        peer_id = "P1"

    async def fake_send(base_url, token, *, to_user_id, text, context_token="", run_id="", client=None):
        raise w.IlinkTokenExpired()

    saved = {}

    async def fake_save(self):
        saved["status"] = self.status

    FakeBot2.save = fake_save
    monkeypatch.setattr(svc.ilink, "send_message", fake_send)
    status, error = await svc.deliver_notification(FakeBot2(), title="t", message="m")
    assert status == "failed"
    assert "-14" in error
    assert saved["status"] == "expired"
