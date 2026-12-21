"""飞书 Bot 单测：协议客户端（httpx MockTransport）+ 事件纯函数 + 通道能力/视图。

不触网、不落库（Tortoise 需要 PG 基线，见 tests-need-postgres-baseline）。
"""
from __future__ import annotations

import json

import httpx
import pytest

from user_platform import feishu_ilink as f


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _reset_token_cache():
    f._clear_token_cache()


# ==================== tenant_access_token ====================


@pytest.mark.asyncio
async def test_tenant_token_cached():
    _reset_token_cache()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-x", "expire": 7200})

    async with _client(handler) as http:
        t1 = await f.get_tenant_access_token("app1", "sec", client=http)
        t2 = await f.get_tenant_access_token("app1", "sec", client=http)
    assert t1 == t2 == "t-x"
    assert calls["n"] == 1  # 第二次走内存缓存
    _reset_token_cache()


@pytest.mark.asyncio
async def test_tenant_token_force_refresh():
    _reset_token_cache()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"code": 0, "tenant_access_token": f"t-{calls['n']}", "expire": 7200})

    async with _client(handler) as http:
        await f.get_tenant_access_token("app1", "sec", client=http)
        t2 = await f.get_tenant_access_token("app1", "sec", client=http, force=True)
    assert t2 == "t-2"
    assert calls["n"] == 2
    _reset_token_cache()


@pytest.mark.asyncio
async def test_tenant_token_bad_credentials_raises():
    _reset_token_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})

    async with _client(handler) as http:
        with pytest.raises(f.FeishuError) as exc_info:
            await f.get_tenant_access_token("app1", "bad", client=http, force=True)
    assert "app secret invalid" in str(exc_info.value)
    _reset_token_cache()


# ==================== bot info / 发消息 ====================


@pytest.mark.asyncio
async def test_get_bot_info():
    _reset_token_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        if "auth/v3" in str(request.url):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-x", "expire": 7200})
        assert "bot/v3/info" in str(request.url)
        assert request.headers["authorization"] == "Bearer t-x"
        return httpx.Response(200, json={"code": 0, "bot": {"open_id": "ou_1", "app_name": "测试应用"}})

    async with _client(handler) as http:
        info = await f.get_bot_info("app1", "sec", client=http)
    assert info == {"open_id": "ou_1", "app_name": "测试应用"}
    _reset_token_cache()


@pytest.mark.asyncio
async def test_send_text_body_and_chunks():
    _reset_token_cache()
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "auth/v3" in str(request.url):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-x", "expire": 7200})
        assert "receive_id_type=chat_id" in str(request.url)
        assert request.headers["authorization"] == "Bearer t-x"
        body = json.loads(request.content)
        assert body["receive_id"] == "oc_1"
        assert body["msg_type"] == "text"
        assert json.loads(body["content"])["text"]
        captured.append(json.loads(body["content"])["text"])
        return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_{len(captured)}"}})

    async with _client(handler) as http:
        ids = await f.send_text("app1", "sec", receive_id="oc_1", text="你好\n世界", client=http)
    assert ids == ["om_1"]
    assert captured == ["你好\n世界"]
    _reset_token_cache()


@pytest.mark.asyncio
async def test_send_text_token_invalid_retries_once():
    """token 失效：强制刷新 token 重试一次；刷新成功则继续发。"""
    _reset_token_cache()
    auth_calls = {"n": 0}
    send_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "auth/v3" in str(request.url):
            auth_calls["n"] += 1
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-fresh", "expire": 7200})
        send_calls.append(request.headers["authorization"])
        if len(send_calls) == 1:
            return httpx.Response(200, json={"code": 99991663, "msg": "token expired"})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})

    async with _client(handler) as http:
        ids = await f.send_text("app1", "sec", receive_id="oc_1", text="hi", client=http)
    assert ids == ["om_1"]
    assert len(send_calls) == 2  # 首次失败 + 刷新后重试成功
    assert auth_calls["n"] == 2  # 初次取 token + 失效后强刷
    _reset_token_cache()


@pytest.mark.asyncio
async def test_send_text_token_invalid_exhausted():
    _reset_token_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        if "auth/v3" in str(request.url):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-x", "expire": 7200})
        return httpx.Response(200, json={"code": 99991663, "msg": "token expired"})

    async with _client(handler) as http:
        with pytest.raises(f.FeishuTokenInvalid):
            await f.send_text("app1", "sec", receive_id="oc_1", text="hi", client=http)
    _reset_token_cache()


@pytest.mark.asyncio
async def test_send_webhook_signed():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["msg_type"] == "text"
        assert body["content"]["text"] == "hi"
        assert body["timestamp"] and body["sign"]  # 签名密钥生效
        from user_platform.notify_dispatch import sign_feishu
        import time as _t

        # 同一秒内可复算校验（算法与 notify_dispatch 一致）
        expected = sign_feishu("sec")
        if expected["timestamp"] == body["timestamp"]:
            assert body["sign"] == expected["sign"]
        return httpx.Response(200, json={"code": 0})

    async with _client(handler) as http:
        await f.send_webhook("https://open.feishu.cn/open-apis/bot/v2/hook/x", text="hi", secret="sec", client=http)


@pytest.mark.asyncio
async def test_send_webhook_provider_reject():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 19001, "msg": "sign match fail"})

    async with _client(handler) as http:
        with pytest.raises(f.FeishuError) as exc_info:
            await f.send_webhook("https://x", text="hi", secret="sec", client=http)
    assert "19001" in str(exc_info.value)


# ==================== 纯函数 ====================


def test_chunk_text_boundaries():
    assert f.chunk_text("") == []
    assert f.chunk_text("短") == ["短"]
    long = "\n".join(f"line{i}" for i in range(500))
    chunks = f.chunk_text(long, 500)
    assert all(len(c) <= 500 for c in chunks)
    assert "\n".join(chunks) == long


def test_extract_text_from_event():
    msg = {"message_type": "text", "content": json.dumps({"text": "你好"}, ensure_ascii=False)}
    assert f.extract_text_from_event(msg) == "你好"
    assert f.extract_text_from_event({"message_type": "post", "content": "{}"}) == ""
    assert f.extract_text_from_event({"message_type": "text", "content": "not-json"}) == ""


def test_strip_mention_placeholders():
    text = "@_user_1 你好 @_user_2"
    mentions = [{"key": "@_user_1", "id": "ou_a"}, {"key": "@_user_2", "id": "ou_b"}]
    assert f.strip_mention_placeholders(text, mentions) == "你好"


def test_is_bot_mentioned():
    assert f.is_bot_mentioned([{"id": "ou_bot", "id_type": "open_id"}], "ou_bot")
    assert not f.is_bot_mentioned([{"id": "ou_x", "id_type": "open_id"}], "ou_bot")
    assert not f.is_bot_mentioned([], "ou_bot")
    assert not f.is_bot_mentioned([{"id": "ou_bot", "id_type": "open_id"}], "")  # 未拿到 open_id 保守不处理


def test_should_handle_event():
    mentions = [{"id": "ou_bot", "id_type": "open_id"}]
    assert f.should_handle_event("p2p", "user", [], "ou_bot")  # 私聊全回
    assert not f.should_handle_event("group", "user", [], "ou_bot")  # 群聊未 @ 不回
    assert f.should_handle_event("group", "user", mentions, "ou_bot")
    assert not f.should_handle_event("p2p", "app", mentions, "ou_bot")  # 应用自身消息防自环


# ==================== 通道能力 / 视图 ====================


class _FakeBot:
    def __init__(self, credentials: str) -> None:
        self.credentials = credentials


def test_feishu_capabilities_webhook():
    from user_platform.bots.channels.feishu import CHANNEL

    bot = _FakeBot("plain:" + json.dumps({"mode": "webhook", "webhook_url": "https://x"}))
    assert CHANNEL.capabilities(bot) == {"receive": False, "conversations": False}
    view = CHANNEL.public_view(bot)
    assert view["mode"] == "webhook" and view["webhook_url"] == "https://x"
    assert view["has_app_secret"] is False


def test_feishu_capabilities_app():
    from user_platform.bots.channels.feishu import CHANNEL

    bot = _FakeBot("plain:" + json.dumps({"mode": "app", "app_id": "cli_1", "app_secret": "s"}))
    assert CHANNEL.capabilities(bot) == {"receive": True, "conversations": True}
    view = CHANNEL.public_view(bot)
    assert view["app_id"] == "cli_1" and view["has_app_secret"] is True


@pytest.mark.asyncio
async def test_feishu_send_webhook_missing_url():
    from user_platform.bots.base import BotNotReady
    from user_platform.bots.channels.feishu import CHANNEL

    bot = _FakeBot("plain:" + json.dumps({"mode": "webhook", "webhook_url": ""}))
    with pytest.raises(BotNotReady):
        await CHANNEL.send_text(bot, "hi")
