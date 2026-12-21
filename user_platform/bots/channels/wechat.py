"""微信 iLink 通道适配器（``kind="wechat"``）。

三件事的实现：

1. **接受消息**：每 bot 一个 asyncio 任务长轮询 ``get_updates``（原
   ``WechatBotMonitor._run_bot`` 逻辑迁移至此）；入站文本 → ``framework.on_message``。
2. **发送消息**：``send_text`` = 分片 ``ilink.chunk_text`` + ``send_message``
   （context_token 存 bot.state）。
3. **接入**：扫码登录流（原 ``wechat_bot_service`` L74-292 平移；落库改走统一
   ``mc_bots`` 表 + ``framework.attach``）。

微信专属字段全部收进 credentials（bot_token/base_url/ilink_bot_id/ilink_user_id）
与 state（cursor/context_token），框架不解释内容。
"""
from __future__ import annotations

import asyncio
import time
import uuid as _uuid
from typing import Any

from fastapi import HTTPException
from loguru import logger

from ... import wechat_ilink as ilink
from ..base import BotChannel, BotNoPeer, BotNotReady, BotTokenInvalid
from ..framework import (
    attach,
    bot_to_dict,
    load_state,
    on_message,
    open_credentials,
    save_state,
    seal_credentials,
)
from ...models_bot import Bot
from ...studio_deploy import open_token

_LOGIN_TTL_SECONDS = 600
_PROMPT_HINT = (
    "\n\n[WeChat Channel] The user is chatting over WeChat. Reply in short plain "
    "text: no markdown tables/code fences (they render as raw characters), keep "
    "answers concise. Long work should be summarized; the full result lives in "
    "the web conversation."
)


# ==================== 出参视图 ====================


def _public_view(bot: Bot) -> dict[str, Any]:
    creds = open_credentials(bot)
    return {
        "external_id": bot.external_id,
        "has_token": bool(creds.get("bot_token")),
    }


# ==================== 通道适配器 ====================


class WechatChannel(BotChannel):
    kind = "wechat"
    label = "微信"
    connect_mode = "scan"
    prompt_hint = _PROMPT_HINT

    def public_view(self, bot: Bot) -> dict[str, Any]:
        return _public_view(bot)

    def capabilities(self, bot: Bot) -> dict[str, bool]:
        return {"receive": True, "conversations": True}

    # ---- ① 接受消息：每 bot 一个长轮询任务 ----

    def start(self, bot: Bot) -> None:
        key = str(bot.id)
        task = _TASKS.get(key)
        if task and not task.done():
            return
        _TASKS[key] = asyncio.create_task(self._run_bot(key))

    def stop(self, bot_id: str) -> None:
        task = _TASKS.pop(str(bot_id), None)
        if task and not task.done():
            task.cancel()

    async def _run_bot(self, bot_id: str) -> None:
        backoff = 5.0
        while True:
            bot = await Bot.get_or_none(id=bot_id)
            if bot is None or not bot.enabled:
                return
            creds = open_credentials(bot)
            token = str(creds.get("bot_token") or "")
            base_url = str(creds.get("base_url") or ilink.DEFAULT_API_BASE)
            if not token:
                await self._mark_dead(bot, "bot_token 解封失败（加密密钥变更？），请重新扫码")
                return
            state = load_state(bot)
            try:
                data = await ilink.get_updates(base_url, token, str(state.get("cursor") or ""))
            except ilink.IlinkTokenExpired:
                await self._mark_dead(bot, "微信登录已失效(-14)，请删除后重新扫码接入")
                return
            except ilink.IlinkError as exc:
                logger.warning(f"[bots/wechat] getupdates 业务错误 bot={bot_id}: {exc}")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 网络抖动退避重试
                logger.debug(f"[bots/wechat] getupdates 网络异常 bot={bot_id}: {exc}")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            backoff = 5.0
            # 游标先落库再派发：宁可崩溃后丢一条，也不给用户重复回两遍。
            cursor = str(data.get("get_updates_buf") or "")
            if cursor and cursor != state.get("cursor"):
                state["cursor"] = cursor
                await save_state(bot, state)
            msgs = data.get("msgs") or []
            for msg in msgs:
                if not isinstance(msg, dict):
                    continue
                try:
                    await self._handle_message(bot, msg, token, base_url, state)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — 单条消息失败不影响收流
                    logger.exception(f"[bots/wechat] handle message failed bot={bot_id}")

    async def _handle_message(
        self, bot: Bot, msg: dict[str, Any], token: str, base_url: str, state: dict[str, Any]
    ) -> None:
        if msg.get("message_type") != 1:
            return  # 只处理用户消息（2=bot 自身、其余忽略）
        peer = str(msg.get("from_user_id") or "")
        if not peer:
            return
        text = ilink.extract_text(msg.get("item_list"))
        context_token = str(msg.get("context_token") or "") or str(state.get("context_token") or "")
        state["context_token"] = context_token
        await save_state(bot, state)
        if not text:
            await self._try_reply(bot, token, base_url, state, peer, "暂时只支持文字和语音转写消息，请发送文字内容～")
            return
        # typing 提示（尽力而为）
        try:
            cfg = await ilink.get_config(base_url, token, peer, context_token)
            ticket = str(cfg.get("typing_ticket") or "")
            if ticket:
                await ilink.send_typing(base_url, token, ilink_user_id=peer, typing_ticket=ticket, status=1)
        except Exception:  # noqa: BLE001
            pass
        # 主体交给框架管线（绑定校验/会话隔离/跑回合/回复）
        try:
            await on_message(str(bot.id), text=text, peer=peer)
        finally:
            try:
                cfg = await ilink.get_config(base_url, token, peer, context_token)
                ticket = str(cfg.get("typing_ticket") or "")
                if ticket:
                    await ilink.send_typing(base_url, token, ilink_user_id=peer, typing_ticket=ticket, status=2)
            except Exception:  # noqa: BLE001
                pass

    async def _try_reply(
        self, bot: Bot, token: str, base_url: str, state: dict[str, Any], peer: str, text: str
    ) -> None:
        context_token = str(state.get("context_token") or "")
        for chunk in ilink.chunk_text(text):
            try:
                await ilink.send_message(
                    base_url, token, to_user_id=peer, text=chunk, context_token=context_token
                )
            except ilink.IlinkTokenExpired:
                await self._mark_dead(bot, "微信登录已失效(-14)，请删除后重新扫码接入")
                raise
            except Exception as exc:  # noqa: BLE001 — 单片失败不中断后续分片
                logger.warning(f"[bots/wechat] send_message failed bot={bot.id}: {exc}")

    async def _mark_dead(self, bot: Bot, info: str) -> None:
        bot.status = "expired"
        bot.status_info = info
        await bot.save()
        logger.warning(f"[bots/wechat] bot={bot.id} dead: {info}")

    # ---- ② 发送消息 ----

    async def send_text(self, bot: Bot, text: str, *, peer: str = "") -> int:
        creds = open_credentials(bot)
        token = str(creds.get("bot_token") or "")
        base_url = str(creds.get("base_url") or ilink.DEFAULT_API_BASE)
        if not token or bot.status == "expired":
            raise BotNotReady("微信登录已失效，请重新扫码接入")
        state = load_state(bot)
        context_token = str(state.get("context_token") or "")
        peer = (peer or "").strip() or bot.peer_id
        if not peer:
            raise BotNoPeer("该 Bot 还没有聊过天的对端")
        chunks = ilink.chunk_text(text)
        if not chunks:
            raise BotNotReady("消息内容为空")
        sent = 0
        for chunk in chunks:
            try:
                await ilink.send_message(
                    base_url, token, to_user_id=peer, text=chunk, context_token=context_token
                )
            except ilink.IlinkTokenExpired as exc:
                raise BotTokenInvalid("微信登录已失效(-14)") from exc
            except ilink.IlinkError as exc:
                raise BotSendError(str(exc)) from exc
            sent += 1
        return sent

    # ---- ③ 接入：扫码登录流（进程内存会话）----

    async def revalidate(self, bot: Bot) -> None:
        # 微信没有"重新校验凭据"，重接 = 扫码换票（前端走 /bots/wechat/{id}/relogin）。
        raise HTTPException(status_code=400, detail="微信 Bot 请使用「重新扫码」换票")


# 登录会话：{login_id: {...}}，与原 wechat_bot_service 同款。
# {login_id, owner_id, name, bot_id(relogin 目标), qrcode, qr_image, api_base,
#  status, error, bot, pending_verify_code, expires_at, task}
_LOGIN_SESSIONS: dict[str, dict[str, Any]] = {}

# 每 bot 长轮询任务账本
_TASKS: dict[str, asyncio.Task] = {}


def _qr_data_url(content: str) -> str:
    import segno

    return segno.make(content).png_data_uri(scale=8, border=2)


def _session_snapshot(session: dict[str, Any]) -> dict[str, Any]:
    return {
        "login_id": session["login_id"],
        "status": session["status"],
        "qr_image": session.get("qr_image"),
        "bot": session.get("bot"),
        "error": session.get("error"),
    }


def _purge_login_sessions() -> None:
    now = time.time()
    stale = [k for k, s in _LOGIN_SESSIONS.items() if s["expires_at"] < now - 120]
    for key in stale:
        session = _LOGIN_SESSIONS.pop(key, None)
        task = (session or {}).get("task")
        if task and not task.done():
            task.cancel()


# ==================== 扫码登录流 ====================


async def start_login(owner_id: str, name: str = "", *, target_bot_id: str | None = None) -> dict[str, Any]:
    """发起一次扫码接入。target_bot_id 传入时 = 为既有 bot 换票（保留绑定/会话）。"""
    _purge_login_sessions()
    # 上报本用户已有的 bot token：服务端据此识别「这个微信是不是已经绑过本平台」，
    # 已绑则回 binded_redirect，避免对同一微信号重复建 bot（一个微信号=一个 bot）。
    existing = await Bot.filter(kind="wechat", owner_id=owner_id)
    local_tokens = []
    for b in existing:
        tok = open_token(open_credentials(b).get("bot_token") or "")
        if tok:
            local_tokens.append(tok)
    local_tokens = local_tokens[:10]
    qr = await ilink.get_bot_qrcode(local_token_list=local_tokens)
    login_id = _uuid.uuid4().hex
    session: dict[str, Any] = {
        "login_id": login_id,
        "owner_id": owner_id,
        "name": (name or "").strip() or "微信 Bot",
        "bot_id": target_bot_id,
        "qrcode": qr["qrcode"],
        "qr_image": _qr_data_url(qr["qrcode_img_content"]),
        "api_base": ilink.DEFAULT_API_BASE,
        "status": "waiting",
        "error": "",
        "bot": None,
        "pending_verify_code": None,
        "expires_at": time.time() + _LOGIN_TTL_SECONDS,
        "task": None,
    }
    session["task"] = asyncio.create_task(_watch_login(session))
    _LOGIN_SESSIONS[login_id] = session
    return _session_snapshot(session)


async def _watch_login(session: dict[str, Any]) -> None:
    """后台长轮询扫码状态，直到终态或 TTL 到期。"""
    try:
        while time.time() < session["expires_at"]:
            data = await ilink.get_qrcode_status(
                session["api_base"], session["qrcode"], session.get("pending_verify_code")
            )
            session["pending_verify_code"] = None
            status = data.get("status")
            if status == "confirmed":
                bot = await _confirm_login(session, data)
                session["status"] = "confirmed"
                session["bot"] = bot
                return
            if status == "scaned":
                session["status"] = "scaned"
            elif status == "need_verifycode":
                session["status"] = "need_verifycode"
            elif status == "verify_code_blocked":
                session["status"] = "error"
                session["error"] = "验证码错误次数过多，请关闭后重新扫码"
                return
            elif status == "expired":
                session["status"] = "expired"
                return
            elif status == "scaned_but_redirect":
                host = data.get("redirect_host")
                if host:
                    session["api_base"] = f"https://{host}"
            elif status == "binded_redirect":
                session["status"] = "error"
                session["error"] = (
                    "这个微信号已经接入过本平台了——请直接使用已有的微信 Bot，"
                    "或换另一个微信号扫码来新增一个 Bot（一个微信号对应一个 Bot）。"
                )
                return
            # wait → 继续下一轮长轮询
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — 登录轮询失败不应炸进程
        logger.exception("[bots/wechat] login watch failed")
        session["status"] = "error"
        session["error"] = f"扫码流程异常：{exc}"


class _LoginError(Exception):
    pass


async def _confirm_login(session: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """confirmed → 落库（新建或换票，同微信号收口既有 bot 行）→ attach。"""
    token = str(data.get("bot_token") or "")
    base_url = str(data.get("baseurl") or ilink.DEFAULT_API_BASE)
    if not token:
        raise _LoginError("登录成功但服务端未返回 bot_token")
    creds = {
        "bot_token": seal_token(token),
        "base_url": base_url,
        "ilink_bot_id": str(data.get("ilink_bot_id") or ""),
        "ilink_user_id": str(data.get("ilink_user_id") or ""),
    }
    if session.get("bot_id"):
        bot = await Bot.get_or_none(id=session["bot_id"], owner_id=session["owner_id"])
        if bot is None:
            raise _LoginError("要换票的微信 Bot 不存在或已删除")
        bot.credentials = seal_credentials(creds)
        bot.external_id = creds["ilink_user_id"]
        bot.status = "active"
        bot.status_info = ""
        bot.enabled = True
        await bot.save()
        logger.info(f"[bots/wechat] relogin ok bot={bot.id}")
    else:
        # 一个微信号在本平台只有一个 bot：同 ilink_user_id 再扫 = 给已有 bot 换票，
        # 不建新行（bot 归属跟随微信主人，避免同一微信号两行 monitor 抢流）。
        scanned_user = creds["ilink_user_id"]
        bot = None
        if scanned_user:
            bot = await Bot.get_or_none(kind="wechat", owner_id=session["owner_id"], external_id=scanned_user)
            if bot is None:
                bot = await Bot.get_or_none(kind="wechat", external_id=scanned_user)
        if bot is not None:
            bot.owner_id = session["owner_id"]
            bot.name = session["name"] or bot.name
            bot.credentials = seal_credentials(creds)
            bot.external_id = scanned_user
            bot.status = "active"
            bot.status_info = ""
            bot.enabled = True
            await bot.save()
            logger.info(f"[bots/wechat] login on existing bot={bot.id} (same wechat user)")
        else:
            bot = await Bot.create(
                owner_id=session["owner_id"],
                kind="wechat",
                name=session["name"],
                external_id=scanned_user,
                credentials=seal_credentials(creds),
                state="{}",
            )
            logger.info(f"[bots/wechat] login ok bot={bot.id} external_id={scanned_user}")
    attach(bot)
    return bot_to_dict(bot)


async def get_login(owner_id: str, login_id: str) -> dict[str, Any]:
    session = _LOGIN_SESSIONS.get(login_id)
    if not session or session["owner_id"] != owner_id:
        raise HTTPException(status_code=404, detail="login session not found")
    return _session_snapshot(session)


async def submit_login_verify_code(owner_id: str, login_id: str, code: str) -> dict[str, Any]:
    session = _LOGIN_SESSIONS.get(login_id)
    if not session or session["owner_id"] != owner_id:
        raise HTTPException(status_code=404, detail="login session not found")
    session["pending_verify_code"] = (code or "").strip()
    return _session_snapshot(session)


async def refresh_login(owner_id: str, login_id: str) -> dict[str, Any]:
    """二维码过期后重新拉一张（复用同一 login_id）。"""
    session = _LOGIN_SESSIONS.get(login_id)
    if not session or session["owner_id"] != owner_id:
        raise HTTPException(status_code=404, detail="login session not found")
    old_task = session.get("task")
    if old_task and not old_task.done():
        old_task.cancel()
    qr = await ilink.get_bot_qrcode()
    session.update(
        qrcode=qr["qrcode"],
        qr_image=_qr_data_url(qr["qrcode_img_content"]),
        api_base=ilink.DEFAULT_API_BASE,
        status="waiting",
        error="",
        pending_verify_code=None,
        expires_at=time.time() + _LOGIN_TTL_SECONDS,
    )
    session["task"] = asyncio.create_task(_watch_login(session))
    return _session_snapshot(session)


async def cancel_login(owner_id: str, login_id: str) -> None:
    session = _LOGIN_SESSIONS.pop(login_id, None)
    if not session or session["owner_id"] != owner_id:
        return
    task = session.get("task")
    if task and not task.done():
        task.cancel()


CHANNEL = WechatChannel()
