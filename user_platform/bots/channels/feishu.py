"""飞书通道适配器（``kind="feishu"``，mode=app | webhook）。

三件事的实现：

1. **接受消息**（仅 app 模式）：每 bot 一个 daemon 线程跑 lark-oapi
   ``ws.Client`` 长连接收 ``im.message.receive_v1`` 事件；回调线程只做
   去重/过滤，主循环工作全部 ``run_coroutine_threadsafe`` 投回主 asyncio loop
   → ``framework.on_message``。
   *SDK 坑*：``lark_oapi.ws.client`` 在 import 时把 event loop 存成模块全局，
   ``Client.start()`` 永久阻塞且无公开 stop——多 bot 并发靠「线程局部 loop 代理」
   替换该全局；硬停走私有 ``_disconnect()`` + ``loop.stop()``，软停（stopped
   标志丢事件）兜底。固定 ``lark-oapi>=1.7.5,<1.8``，升级必须复核这些语义。
2. **发送消息**：app → ``feishu_ilink.send_text``（chat_id）；webhook →
   ``feishu_ilink.send_webhook``（可选签名，忽略 peer）。
3. **接入**：表单（app=app_id/app_secret 同步校验；webhook=URL 形状校验）。

webhook 模式 bot ``capabilities`` 全 False：框架自动拒绝绑定/会话，通知中心
仍可把它当出站接收端。
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from loguru import logger

from ... import feishu_ilink
from ..base import BotChannel, BotNoPeer, BotNotReady, BotSendError, BotTokenInvalid
from ...models_bot import Bot
from ...studio_deploy import open_token

_PROMPT_HINT = (
    "\n\n[Feishu Channel] The user is chatting over Feishu (Lark). Reply in short "
    "plain text: no markdown tables/code fences (Feishu plain-text messages render "
    "them as raw characters), keep answers concise. Long work should be summarized; "
    "the full result lives in the web conversation."
)


# ==================== 线程局部 loop 代理（SDK 模块级共享 loop 的解法） ====================


class _ThreadLocalLoop:
    """替换 ``lark_oapi.ws.client.loop``：按线程解析各自的 event loop。

    SDK 在 import 时 ``loop = asyncio.get_event_loop()`` 存为模块全局，第二个
    ``Client.start()`` 必崩（loop already running）。把该全局换成代理后，每个
    bot 线程 ``install(自己的 loop)``，SDK 拿到的都是线程私有 loop。
    """

    def __init__(self) -> None:
        self._local = threading.local()

    def install(self, loop: asyncio.AbstractEventLoop) -> None:
        self._local.loop = loop

    def clear(self) -> None:
        self._local.loop = None

    def __getattr__(self, name: str) -> Any:
        loop = getattr(self._local, "loop", None)
        if loop is None:
            raise RuntimeError("lark ws loop used outside a bot thread")
        return getattr(loop, name)


_lark_ws_proxy: _ThreadLocalLoop | None = None
_proxy_lock = threading.Lock()


def _install_ws_loop_proxy() -> "_ThreadLocalLoop":
    global _lark_ws_proxy
    with _proxy_lock:
        if _lark_ws_proxy is None:
            import lark_oapi.ws.client as ws_mod

            _lark_ws_proxy = _ThreadLocalLoop()
            ws_mod.loop = _lark_ws_proxy
        return _lark_ws_proxy


# ==================== message_id 去重 ====================


class _RecentIds:
    """每 bot 一份：飞书事件可能重投（非 ack），按 message_id 去重（TTL+容量）。"""

    def __init__(self, maxlen: int = 512, ttl: float = 600.0) -> None:
        self._maxlen = maxlen
        self._ttl = ttl
        self._lock = threading.Lock()
        self._seen: dict[str, OrderedDict[str, float]] = {}

    def add(self, bot_id: str, key: str) -> bool:
        """True = 新消息；False = 重复（丢弃）。"""
        now = time.time()
        with self._lock:
            bucket = self._seen.setdefault(str(bot_id), OrderedDict())
            for k in [k for k, ts in bucket.items() if now - ts > self._ttl]:
                bucket.pop(k, None)
            if key in bucket:
                return False
            bucket[key] = now
            while len(bucket) > self._maxlen:
                bucket.popitem(last=False)
            return True


# ==================== 通道适配器 ====================


@dataclass
class _Handle:
    bot_id: str
    thread: threading.Thread | None = None
    loop: asyncio.AbstractEventLoop | None = None
    client: Any = None
    stopped: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


class FeishuChannel(BotChannel):
    kind = "feishu"
    label = "飞书"
    connect_mode = "form"
    prompt_hint = _PROMPT_HINT

    def __init__(self) -> None:
        self._handles: dict[str, _Handle] = {}
        self._app_ids: dict[str, str] = {}  # app_id → bot_id（同应用只允许一条 WS）
        self._dedupe = _RecentIds()
        self._main_loop: asyncio.AbstractEventLoop | None = None

    # ---- helpers ----

    def _creds(self, bot: Bot) -> dict[str, Any]:
        from ..framework import open_credentials

        return open_credentials(bot)

    def _mode(self, bot: Bot) -> str:
        return str(self._creds(bot).get("mode") or "app")

    # ---- 视图 / 能力 ----

    def capabilities(self, bot: Bot) -> dict[str, bool]:
        if self._mode(bot) == "webhook":
            return {"receive": False, "conversations": False}
        return {"receive": True, "conversations": True}

    def public_view(self, bot: Bot) -> dict[str, Any]:
        creds = self._creds(bot)
        return {
            "mode": str(creds.get("mode") or "app"),
            "app_id": str(creds.get("app_id") or ""),
            "bot_open_id": str(creds.get("bot_open_id") or ""),
            "has_app_secret": bool(creds.get("app_secret")),
            "webhook_url": str(creds.get("webhook_url") or ""),
            "has_webhook_secret": bool(creds.get("webhook_secret")),
        }

    # ---- ① 接受消息 ----

    def start(self, bot: Bot) -> None:
        if self._mode(bot) != "app":
            return  # webhook 模式无监听
        creds = self._creds(bot)
        app_id = str(creds.get("app_id") or "")
        app_secret = str(creds.get("app_secret") or "")
        if not app_id or not app_secret:
            bot.status = "invalid"
            bot.status_info = "飞书应用凭据缺失，请重新校验"
            logger.warning(f"[bots/feishu] start skipped (no creds) bot={bot.id}")
            return
        bot_id = str(bot.id)
        handle = self._handles.get(bot_id)
        if handle and handle.thread and handle.thread.is_alive():
            return
        # 同一 app_id 只允许一条 WS（飞书 EXCEED_CONN_LIMIT）
        owner_bot = self._app_ids.get(app_id)
        if owner_bot and owner_bot != bot_id:
            bot.status_info = f"该应用已由另一个 Bot 接入（{owner_bot[:8]}），请勿重复接入"
            logger.warning(f"[bots/feishu] app_id {app_id} already attached to bot={owner_bot}")
            return
        if self._main_loop is None:
            self._main_loop = asyncio.get_running_loop()
        handle = _Handle(bot_id=bot_id)
        thread = threading.Thread(
            target=self._run_ws, args=(handle, app_id, app_secret), name=f"feishu-ws-{bot_id[:8]}", daemon=True
        )
        handle.thread = thread
        self._handles[bot_id] = handle
        self._app_ids[app_id] = bot_id
        thread.start()

    def stop(self, bot_id: str) -> None:
        bot_id = str(bot_id)
        handle = self._handles.pop(bot_id, None)
        if handle is None:
            return
        handle.stopped = True  # 软停：ingress 直接丢事件
        for app_id, owner in list(self._app_ids.items()):
            if owner == bot_id:
                self._app_ids.pop(app_id, None)
        client, loop = handle.client, handle.loop
        if client is not None and loop is not None and loop.is_running():
            try:
                client._auto_reconnect = False  # 阻止 _receive_message_loop 自动重连
                fut = asyncio.run_coroutine_threadsafe(client._disconnect(), loop)
                fut.result(timeout=2.0)
            except Exception:  # noqa: BLE001 — 私有 API 兜底失败不炸主流程
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)  # 让 client.start() 的 _select() 返回
            except RuntimeError:
                pass
        if handle.thread is not None:
            handle.thread.join(timeout=5.0)

    def _run_ws(self, handle: _Handle, app_id: str, app_secret: str) -> None:
        try:
            import lark_oapi as lark
            from lark_oapi.ws.client import Client as WSClient
        except ImportError:
            logger.error("[bots/feishu] lark-oapi 未安装，无法启动飞书长连接")
            return
        try:
            proxy = _install_ws_loop_proxy()
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            proxy.install(loop)
            handle.loop = loop
        except Exception:  # noqa: BLE001
            logger.exception("[bots/feishu] ws loop proxy install failed")
            return

        def _handler(data: Any) -> None:
            self._on_event(handle.bot_id, data)

        try:
            event_handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(_handler)
                .build()
            )
            client = WSClient(
                app_id, app_secret, event_handler=event_handler, log_level=lark.LogLevel.INFO
            )
            handle.client = client
            client.start()  # 阻塞直到 loop.stop()
        except Exception as exc:  # noqa: BLE001 — 连接异常上报到主 loop
            if not handle.stopped:
                self._post_to_main(self._mark_invalid(handle.bot_id, f"飞书长连接失败：{exc}"))
        finally:
            try:
                proxy.clear()
            except Exception:  # noqa: BLE001
                pass
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    def _post_to_main(self, coro: Any) -> None:
        loop = self._main_loop
        if loop is None or loop.is_closed():
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            fut.result(timeout=10)
        except Exception:  # noqa: BLE001
            pass

    async def _mark_invalid(self, bot_id: str, info: str) -> None:
        bot = await Bot.get_or_none(id=bot_id)
        if bot is None:
            return
        bot.status = "invalid"
        bot.status_info = info
        await bot.save()
        logger.warning(f"[bots/feishu] bot={bot_id} invalid: {info}")

    def _on_event(self, bot_id: str, data: Any) -> None:
        """WS 回调线程：只做软停检查 + 去重 + 投递，不碰 ORM。"""
        handle = self._handles.get(bot_id)
        if handle is None or handle.stopped:
            return
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        sender = getattr(event, "sender", None)
        if message is None:
            return
        message_id = str(getattr(message, "message_id", "") or "")
        if not message_id or not self._dedupe.add(bot_id, message_id):
            return
        sender_type = str(getattr(sender, "sender_type", "") or "") if sender is not None else ""
        if self._main_loop is None:
            return
        coro = self._handle_event(bot_id, message, sender_type)
        try:
            asyncio.run_coroutine_threadsafe(coro, self._main_loop)
        except RuntimeError:
            pass

    async def _handle_event(self, bot_id: str, message: Any, sender_type: str) -> None:
        bot = await Bot.get_or_none(id=bot_id)
        if bot is None or not bot.enabled:
            return
        creds = self._creds(bot)
        chat_type = str(getattr(message, "chat_type", "") or "")
        mentions = list(getattr(message, "mentions", None) or [])
        if not feishu_ilink.should_handle_event(chat_type, sender_type, mentions, str(creds.get("bot_open_id") or "")):
            return
        text = feishu_ilink.strip_mention_placeholders(
            feishu_ilink.extract_text_from_event(message), mentions
        )
        chat_id = str(getattr(message, "chat_id", "") or "")
        if not chat_id:
            return
        from ..framework import load_state, save_state

        state = load_state(bot)
        state["last_chat_id"] = chat_id
        await save_state(bot, state)
        if not text:
            await self._safe_reply(bot, "暂时只支持文字消息，请发送文字内容～", chat_id)
            return
        from ..framework import on_message

        await on_message(bot_id, text=text, peer=chat_id)

    async def _safe_reply(self, bot: Bot, text: str, peer: str) -> None:
        try:
            await self.send_text(bot, text, peer=peer)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bots/feishu] hint reply failed bot={bot.id}: {exc}")

    # ---- ② 发送消息 ----

    async def send_text(self, bot: Bot, text: str, *, peer: str = "") -> int:
        creds = self._creds(bot)
        mode = str(creds.get("mode") or "app")
        if mode == "webhook":
            url = str(creds.get("webhook_url") or "")
            if not url:
                raise BotNotReady("Webhook 地址缺失，请编辑该 Bot")
            secret = open_token(str(creds.get("webhook_secret") or ""))
            try:
                await feishu_ilink.send_webhook(url, text=text, secret=secret)
                return len(feishu_ilink.chunk_text(text, feishu_ilink.TEXT_CHUNK_LIMIT))
            except feishu_ilink.FeishuError as exc:
                raise BotSendError(str(exc)) from exc
        app_id = str(creds.get("app_id") or "")
        app_secret = open_token(str(creds.get("app_secret") or ""))
        if not app_id or not app_secret:
            raise BotNotReady("飞书应用凭据缺失/解封失败，请重新校验")
        peer = (peer or "").strip() or bot.peer_id
        if not peer:
            raise BotNoPeer("该 Bot 还没有聊过天的对端")
        try:
            ids = await feishu_ilink.send_text(
                app_id, app_secret, receive_id=peer, receive_id_type="chat_id", text=text
            )
            return len(ids)
        except feishu_ilink.FeishuTokenInvalid as exc:
            raise BotTokenInvalid(str(exc) or "飞书应用凭据失效") from exc
        except feishu_ilink.FeishuError as exc:
            raise BotSendError(str(exc)) from exc

    # ---- ③ 接入：表单校验 ----

    async def validate_and_create(self, owner_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("mode") or "app").strip().lower()
        name = str(payload.get("name") or "").strip()
        if mode == "app":
            app_id = str(payload.get("app_id") or "").strip()
            app_secret = str(payload.get("app_secret") or "").strip()
            if not app_id or not app_secret:
                raise HTTPException(status_code=400, detail="请填写 app_id 与 app_secret")
            try:
                info = await feishu_ilink.get_bot_info(app_id, app_secret)
            except feishu_ilink.FeishuError as exc:
                raise HTTPException(status_code=400, detail=f"飞书应用凭据校验失败：{exc}") from exc
            return {
                "name": name or str(info.get("app_name") or "飞书 Bot")[:64],
                "external_id": app_id,
                "credentials": {
                    "mode": "app",
                    "app_id": app_id,
                    "app_secret": app_secret,
                    "bot_open_id": str(info.get("open_id") or ""),
                    "webhook_url": "",
                    "webhook_secret": "",
                },
                "status": "active",
                "status_info": "",
            }
        if mode == "webhook":
            url = str(payload.get("webhook_url") or "").strip()
            if not url.startswith("https://"):
                raise HTTPException(status_code=400, detail="Webhook 地址必须以 https:// 开头")
            return {
                "name": name or "飞书 Webhook",
                "external_id": url[:128],
                "credentials": {
                    "mode": "webhook",
                    "app_id": "",
                    "app_secret": "",
                    "bot_open_id": "",
                    "webhook_url": url,
                    "webhook_secret": str(payload.get("webhook_secret") or "").strip(),
                },
                "status": "active",
                "status_info": "",
            }
        raise HTTPException(status_code=400, detail=f"未知接入方式：{mode}")

    async def revalidate(self, bot: Bot) -> None:
        creds = self._creds(bot)
        mode = str(creds.get("mode") or "app")
        if mode == "webhook":
            if not str(creds.get("webhook_url") or "").startswith("https://"):
                bot.status = "invalid"
                bot.status_info = "Webhook 地址缺失/非法"
                raise HTTPException(status_code=400, detail="Webhook 地址缺失/非法")
            bot.status = "active"
            bot.status_info = "Webhook 模式无需凭据校验"
            return
        app_id = str(creds.get("app_id") or "")
        app_secret = open_token(str(creds.get("app_secret") or ""))
        if not app_id or not app_secret:
            bot.status = "invalid"
            bot.status_info = "应用凭据缺失，请删除后重新接入"
            raise HTTPException(status_code=400, detail="应用凭据缺失，请删除后重新接入")
        try:
            info = await feishu_ilink.get_bot_info(app_id, app_secret)
        except feishu_ilink.FeishuError as exc:
            bot.status = "invalid"
            bot.status_info = f"凭据校验失败：{exc}"
            raise HTTPException(status_code=400, detail=f"飞书应用凭据校验失败：{exc}") from exc
        creds["bot_open_id"] = str(info.get("open_id") or "")
        from ..framework import seal_credentials

        bot.credentials = seal_credentials(creds)
        bot.status = "active"
        bot.status_info = ""


CHANNEL = FeishuChannel()
