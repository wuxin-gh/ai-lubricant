"""微信 iLink bot 服务：扫码接入 + 用户资源 CRUD + 每 bot monitor 长轮询。

三块职责：

1. **登录会话**（进程内存态，对齐官方插件 activeLogins）：``start_login`` 拉二维码
   （segno 渲染成 data URL 给前端 <img>），后台任务长轮询 ``get_qrcode_status``
   直到 confirmed/expired/错误；confirmed 时创建（或 relogin 时更新）bot 行并
   attach monitor。TTL 10 分钟，过期即弃。
2. **CRUD**：owner 隔离（``owner_id`` 过滤），绑定 agent 时校验 agent 归属；
   换绑 agent 清空会话映射（下一条消息自然新建会话）。
3. **Monitor**（``wechat_bot_monitor`` 单例，DdnsScheduler 同款 start/stop 模式）：
   每 bot 一个 asyncio 任务长轮询 ``getupdates``；入站文本消息 → 找/建该
   (bot, peer) 的 agent 会话 → 走 CDP 同款同进程回合（``_run_cdp_conversation_turn``，
   mode=auto）→ 等任务结束读落库的 assistant 内容 → 分片回发微信。

bot_token 经 ``studio_deploy.seal_token`` 封存（AESGCM，密钥缺省时降级明文 +
API 掩码），任何出参都不携带明文 token。
"""
from __future__ import annotations

import asyncio
import time
import uuid as _uuid
from typing import Any

import httpx
from loguru import logger
from tortoise.exceptions import DoesNotExist

from . import wechat_ilink as ilink
from .models_wechat_bot import WechatBot, WechatBotAgent, WechatBotConversation
from .studio_deploy import open_token, seal_token

_LOGIN_TTL_SECONDS = 600
_TURN_TIMEOUT_SECONDS = 900  # agent 一轮的上限（含工具执行）
_WECHAT_HINT = (
    "\n\n[WeChat Channel] The user is chatting over WeChat. Reply in short plain "
    "text: no markdown tables/code fences (they render as raw characters), keep "
    "answers concise. Long work should be summarized; the full result lives in "
    "the web conversation."
)


# ==================== 出参序列化 ====================


def bot_to_dict(bot: WechatBot) -> dict[str, Any]:
    return {
        "id": str(bot.id),
        "name": bot.name,
        "ilink_bot_id": bot.ilink_bot_id,
        "agent_id": int(bot.agent_id) if bot.agent_id else None,
        "active_conversation_id": bot.active_conversation_id,
        "enabled": bot.enabled,
        "status": bot.status,
        "status_info": bot.status_info,
        "peer_id": bot.peer_id,
        "last_active_at": bot.last_active_at.isoformat() if bot.last_active_at else None,
        "created_at": bot.created_at.isoformat() if bot.created_at else None,
        "has_token": bool(bot.bot_token),
    }


async def _get_owned_bot(owner_id: str, bot_id: str) -> WechatBot:
    try:
        bot = await WechatBot.get(id=bot_id, owner_id=owner_id)
    except DoesNotExist as exc:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="wechat bot not found") from exc
    return bot


# ==================== 登录会话 ====================

# {login_id: {"login_id","owner_id","name","bot_id"(relogin 目标),"qrcode",
#             "qr_image","api_base","status","error","bot","pending_verify_code",
#             "expires_at","task"}}
_LOGIN_SESSIONS: dict[str, dict[str, Any]] = {}


def _qr_data_url(content: str) -> str:
    """把 iLink 返回的二维码内容串渲染成 PNG data URL（前端 <img> 直接用）。"""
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


async def start_login(owner_id: str, name: str = "", *, target_bot_id: str | None = None) -> dict[str, Any]:
    """发起一次扫码接入。target_bot_id 传入时 = 为既有 bot 换票（保留会话映射）。"""
    _purge_login_sessions()
    # 上报本用户已有的 bot token：服务端据此识别「这个微信是不是已经绑过本平台」，
    # 已绑则回 binded_redirect，避免对同一微信号重复建 bot（一个微信号=一个 bot）。
    existing = await WechatBot.filter(owner_id=owner_id).exclude(bot_token="")
    local_tokens = [open_token(b.bot_token) for b in existing if b.bot_token]
    local_tokens = [t for t in local_tokens if t][:10]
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
        logger.exception("[wechat-bot] login watch failed")
        session["status"] = "error"
        session["error"] = f"扫码流程异常：{exc}"


async def _confirm_login(session: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """confirmed → 落库（新建或换票）→ attach monitor。返回 bot 出参 dict。"""
    token = str(data.get("bot_token") or "")
    base_url = str(data.get("baseurl") or ilink.DEFAULT_API_BASE)
    if not token:
        raise IlinkLoginError("登录成功但服务端未返回 bot_token")
    if session.get("bot_id"):
        bot = await WechatBot.get_or_none(id=session["bot_id"], owner_id=session["owner_id"])
        if bot is None:
            raise IlinkLoginError("要换票的微信 Bot 不存在或已删除")
        bot.bot_token = seal_token(token)
        bot.base_url = base_url
        bot.ilink_user_id = str(data.get("ilink_user_id") or "")
        bot.status = "active"
        bot.status_info = ""
        bot.enabled = True
        await bot.save()
        logger.info(f"[wechat-bot] relogin ok bot={bot.id}")
    else:
        # 一个微信号在本平台只有一个 bot：同 ilink_user_id 再扫 = 给已有 bot 换票，
        # 不建新行（服务端 binded_redirect 同语义的平台侧收口）。
        scanned_user = str(data.get("ilink_user_id") or "")
        bot = None
        if scanned_user:
            bot = await WechatBot.get_or_none(owner_id=session["owner_id"], ilink_user_id=scanned_user)
            if bot is None:
                # 其他用户已用同一微信号接入过：也归到该 bot 行上换票（bot 归属
                # 跟随微信主人，而不是平台账号——避免同一微信号两行 monitor 抢流）。
                bot = await WechatBot.get_or_none(ilink_user_id=scanned_user)
        if bot is not None:
            bot.owner_id = session["owner_id"]
            bot.name = session["name"] or bot.name
            bot.bot_token = seal_token(token)
            bot.base_url = base_url
            bot.ilink_user_id = scanned_user
            bot.status = "active"
            bot.status_info = ""
            bot.enabled = True
            await bot.save()
            logger.info(f"[wechat-bot] login on existing bot={bot.id} (same wechat user)")
        else:
            bot = await WechatBot.create(
                owner_id=session["owner_id"],
                name=session["name"],
                ilink_bot_id=str(data.get("ilink_bot_id") or ""),
                ilink_user_id=scanned_user,
                bot_token=seal_token(token),
                base_url=base_url,
            )
            logger.info(f"[wechat-bot] login ok bot={bot.id} ilink_bot_id={bot.ilink_bot_id}")
    await wechat_bot_monitor.attach(bot)
    return bot_to_dict(bot)


class IlinkLoginError(Exception):
    pass


async def get_login(owner_id: str, login_id: str) -> dict[str, Any]:
    session = _LOGIN_SESSIONS.get(login_id)
    if not session or session["owner_id"] != owner_id:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="login session not found")
    return _session_snapshot(session)


async def submit_login_verify_code(owner_id: str, login_id: str, code: str) -> dict[str, Any]:
    session = _LOGIN_SESSIONS.get(login_id)
    if not session or session["owner_id"] != owner_id:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="login session not found")
    session["pending_verify_code"] = (code or "").strip()
    return _session_snapshot(session)


async def refresh_login(owner_id: str, login_id: str) -> dict[str, Any]:
    """二维码过期后重新拉一张（复用同一 login_id）。"""
    session = _LOGIN_SESSIONS.get(login_id)
    if not session or session["owner_id"] != owner_id:
        from fastapi import HTTPException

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


# ==================== CRUD ====================


async def list_bots(owner_id: str) -> list[dict[str, Any]]:
    rows = await WechatBot.filter(owner_id=owner_id).order_by("-created_at")
    return [bot_to_dict(b) for b in rows]


async def _validate_agent(owner_id: str, agent_id: int) -> dict:
    """校验 agent 存在、启用且归属该用户；返回 agent 行。失败抛 HTTPException。"""
    from db import PostgresClient

    agent = await PostgresClient.get_agent(int(agent_id))
    if not agent or not agent.get("enabled"):
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="agent not found")
    owner = str(agent.get("user_id") or "")
    if owner and owner != str(owner_id):
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail="agent is not owned by you")
    return agent


async def update_bot(
    owner_id: str,
    bot_id: str,
    *,
    name: str | None = None,
    agent_id: int | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """改 bot 基础信息。``agent_id`` = 切换「当前生效智能体」（须在已绑定集合里）。

    切换当前智能体时，把当前会话切到该智能体下最近的一个会话（没有则清空，
    下一条微信消息自然新建）。已绑定的其它智能体及其会话都保留。
    """
    bot = await _get_owned_bot(owner_id, bot_id)
    if name is not None:
        bot.name = (name or "").strip()[:64] or bot.name
    if agent_id is not None:
        agent_id = int(agent_id)
        await _validate_agent(owner_id, agent_id)
        bound = await WechatBotAgent.filter(bot_id=bot.id, agent_id=agent_id).exists()
        if not bound:
            # 选了一个没绑过的智能体：自动绑上（绑定与设为当前合一）。
            await WechatBotAgent.create(bot_id=bot.id, agent_id=agent_id)
        if bot.agent_id != agent_id:
            bot.agent_id = agent_id
            # 切到该 agent 最近的一个会话；没有则清空当前会话。
            latest = (
                await WechatBotConversation.filter(bot_id=bot.id, agent_id=agent_id)
                .order_by("-created_at")
                .first()
            )
            bot.active_conversation_id = latest.conversation_id if latest else ""
    if enabled is not None:
        bot.enabled = bool(enabled)
    await bot.save()
    if bot.enabled and bot.bot_token:
        await wechat_bot_monitor.attach(bot)
    else:
        wechat_bot_monitor.detach(str(bot.id))
    return bot_to_dict(bot)


async def bind_agent(owner_id: str, bot_id: str, agent_id: int) -> dict[str, Any]:
    """给 bot 新增一个绑定智能体（不影响当前生效智能体）。"""
    bot = await _get_owned_bot(owner_id, bot_id)
    await _validate_agent(owner_id, agent_id)
    agent_id = int(agent_id)
    if not await WechatBotAgent.filter(bot_id=bot.id, agent_id=agent_id).exists():
        await WechatBotAgent.create(bot_id=bot.id, agent_id=agent_id)
        # 首个绑定自动成为当前生效智能体。
        if not bot.agent_id:
            bot.agent_id = agent_id
            await bot.save()
    return bot_to_dict(bot)


async def unbind_agent(owner_id: str, bot_id: str, agent_id: int) -> dict[str, Any]:
    """解绑一个智能体：删除它名下的会话；若它是当前生效智能体，切到剩余的任一个。"""
    bot = await _get_owned_bot(owner_id, bot_id)
    agent_id = int(agent_id)
    await WechatBotAgent.filter(bot_id=bot.id, agent_id=agent_id).delete()
    # 该 agent 的会话行连同其 agent 会话一起清掉。
    convs = await WechatBotConversation.filter(bot_id=bot.id, agent_id=agent_id)
    for c in convs:
        try:
            from agent_service_v2 import conversation_store

            await conversation_store.delete_conversation(c.conversation_id)
        except Exception:  # noqa: BLE001 — agent 会话删除失败不阻断解绑
            pass
    await convs.delete()
    if bot.agent_id == agent_id:
        remaining = await WechatBotAgent.filter(bot_id=bot.id).order_by("created_at").first()
        bot.agent_id = int(remaining.agent_id) if remaining else None
        bot.active_conversation_id = ""
        await bot.save()
    return bot_to_dict(bot)


async def list_bound_agents(owner_id: str, bot_id: str) -> list[int]:
    bot = await _get_owned_bot(owner_id, bot_id)
    rows = await WechatBotAgent.filter(bot_id=bot.id)
    return [int(r.agent_id) for r in rows]


async def delete_bot(owner_id: str, bot_id: str) -> None:
    bot = await _get_owned_bot(owner_id, bot_id)
    wechat_bot_monitor.detach(str(bot.id), notify_stop=True)
    # 删除该 bot 的所有 agent 会话（best-effort）。
    try:
        from agent_service_v2 import conversation_store

        for c in await WechatBotConversation.filter(bot_id=bot.id):
            await conversation_store.delete_conversation(c.conversation_id)
    except Exception:  # noqa: BLE001
        pass
    await WechatBotConversation.filter(bot_id=bot.id).delete()
    await WechatBotAgent.filter(bot_id=bot.id).delete()
    await bot.delete()


# ==================== 会话管理 ====================


async def list_conversations(owner_id: str, bot_id: str) -> list[dict[str, Any]]:
    """bot 的会话列表（带智能体名 + 是否当前）。"""
    bot = await _get_owned_bot(owner_id, bot_id)
    rows = await WechatBotConversation.filter(bot_id=bot.id).order_by("-created_at")
    # 智能体名映射
    names: dict[int, str] = {}
    for aid in {int(r.agent_id) for r in rows if r.agent_id}:
        try:
            from db import PostgresClient

            agent = await PostgresClient.get_agent(aid)
            if agent:
                names[aid] = str(agent.get("display_name") or agent.get("name") or "")
        except Exception:  # noqa: BLE001
            pass
    return [
        {
            "id": str(r.id),
            "conversation_id": r.conversation_id,
            "agent_id": int(r.agent_id) if r.agent_id else None,
            "agent_name": names.get(int(r.agent_id)) if r.agent_id else None,
            "title": r.title,
            "is_current": r.conversation_id == bot.active_conversation_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def create_conversation(
    owner_id: str, bot_id: str, *, agent_id: int | None = None, title: str = ""
) -> dict[str, Any]:
    """在某个智能体下新建一个会话，并设为当前会话。缺省用 bot 当前生效智能体。"""
    bot = await _get_owned_bot(owner_id, bot_id)
    agent_id = int(agent_id) if agent_id else int(bot.agent_id or 0)
    if not agent_id:
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="请先绑定智能体")
    agent = await _validate_agent(owner_id, agent_id)
    # 确保该 agent 在绑定集合里（允许直接经此入口顺带绑定）。
    if not await WechatBotAgent.filter(bot_id=bot.id, agent_id=agent_id).exists():
        await WechatBotAgent.create(bot_id=bot.id, agent_id=agent_id)

    from agent_service_v2 import conversation_state, conversation_store

    sys_prompt = ((agent.get("instructions") or "") + _WECHAT_HINT).strip()
    conv = await conversation_store.create_conversation(
        title=(title or f"微信:{bot.name}")[:60],
        system_prompt=sys_prompt,
        model=str(agent.get("model") or ""),
        agent_id=agent_id,
        chat_settings={},
        user_id=str(agent.get("user_id") or bot.owner_id),
    )
    conversation_state.register(conv)
    row = await WechatBotConversation.create(
        bot_id=bot.id,
        agent_id=agent_id,
        peer_id=bot.peer_id,
        conversation_id=conv["id"],
        title=str(conv.get("title") or "")[:128],
    )
    # 新会话设为当前；若其 agent 不是当前生效智能体，一并切过去。
    bot.active_conversation_id = conv["id"]
    bot.agent_id = agent_id
    await bot.save()
    return {
        "id": str(row.id),
        "conversation_id": conv["id"],
        "agent_id": agent_id,
        "title": row.title,
        "is_current": True,
    }


async def activate_conversation(owner_id: str, bot_id: str, conv_row_id: str) -> dict[str, Any]:
    """切换当前会话（同时把当前生效智能体切到该会话所属 agent）。"""
    bot = await _get_owned_bot(owner_id, bot_id)
    row = await WechatBotConversation.get_or_none(id=conv_row_id, bot_id=bot.id)
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="conversation not found")
    bot.active_conversation_id = row.conversation_id
    if row.agent_id:
        bot.agent_id = int(row.agent_id)
    await bot.save()
    return {"active_conversation_id": bot.active_conversation_id, "agent_id": int(bot.agent_id or 0)}


async def delete_conversation(owner_id: str, bot_id: str, conv_row_id: str) -> dict[str, Any]:
    bot = await _get_owned_bot(owner_id, bot_id)
    row = await WechatBotConversation.get_or_none(id=conv_row_id, bot_id=bot.id)
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="conversation not found")
    try:
        from agent_service_v2 import conversation_store

        await conversation_store.delete_conversation(row.conversation_id)
    except Exception:  # noqa: BLE001
        pass
    was_current = row.conversation_id == bot.active_conversation_id
    await row.delete()
    if was_current:
        nxt = await WechatBotConversation.filter(bot_id=bot.id).order_by("-created_at").first()
        bot.active_conversation_id = nxt.conversation_id if nxt else ""
        await bot.save()
    return {"ok": True}


async def web_send(
    owner_id: str, bot_id: str, conv_row_id: str, text: str
) -> dict[str, Any]:
    """从网页往某个会话发一条消息（跑一轮 agent，回复进会话历史，不发微信）。"""
    bot = await _get_owned_bot(owner_id, bot_id)
    row = await WechatBotConversation.get_or_none(id=conv_row_id, bot_id=bot.id)
    if row is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="conversation not found")
    if not (text or "").strip():
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="消息内容为空")
    reply = await _run_turn_on_conversation(bot, row, text.strip())
    return {"reply": reply}


# ==================== 主动发送 / 通知渠道投递 ====================


async def send_to_bot(
    owner_id: str,
    bot_id: str,
    *,
    text: str,
    peer_id: str = "",
) -> dict[str, Any]:
    """主动给 bot 的微信对端发一条文本（不等用户先说话）。

    对端缺省用 bot 最近一个 peer；也可显式指定历史 peer。成功返回发送条数。
    """
    bot = await _get_owned_bot(owner_id, bot_id)
    if not bot.bot_token or bot.status == "expired":
        from fastapi import HTTPException

        raise HTTPException(status_code=409, detail="微信登录已失效，请重新扫码接入")
    peer = (peer_id or "").strip() or bot.peer_id
    if not peer:
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="该 Bot 还没有聊过天的对端，无法主动发送")
    token = open_token(bot.bot_token)
    if not token:
        from fastapi import HTTPException

        raise HTTPException(status_code=409, detail="bot_token 解封失败，请重新扫码接入")
    chunks = ilink.chunk_text(text)
    if not chunks:
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="消息内容为空")
    sent = 0
    for chunk in chunks:
        await ilink.send_message(
            bot.base_url, token, to_user_id=peer, text=chunk, context_token=bot.context_token
        )
        sent += 1
    logger.info(f"[wechat-bot] proactive send bot={bot.id} peer={peer} chunks={sent}")
    return {"sent": sent, "peer_id": peer}


async def deliver_notification(bot: WechatBot, *, title: str, message: str) -> tuple[str, str]:
    """通知渠道投递入口（notify_core 的 wechat_bot kind 分支调用）。

    返回 (status, error)，status ∈ success | skipped | failed（mobile_push 同口径：
    没聊过天 = skipped，不是失败——send-log 据实记录）。
    """
    try:
        if not bot.bot_token or bot.status == "expired":
            return "failed", "微信登录已失效，请重新扫码接入"
        if not bot.peer_id:
            return "skipped", "该 Bot 还没有聊过天的对端"
        token = open_token(bot.bot_token)
        if not token:
            return "failed", "bot_token 解封失败"
        text = f"{title}\n{message}" if title and message else (title or message)
        for chunk in ilink.chunk_text(text):
            await ilink.send_message(
                bot.base_url,
                token,
                to_user_id=bot.peer_id,
                text=chunk,
                context_token=bot.context_token,
            )
        return "success", ""
    except ilink.IlinkTokenExpired:
        try:
            bot.status = "expired"
            bot.status_info = "通知发送时发现登录失效(-14)，请重新扫码接入"
            await bot.save()
        except Exception:  # noqa: BLE001
            pass
        return "failed", "微信登录已失效(-14)"
    except Exception as exc:  # noqa: BLE001 — 投递失败只影响本渠道
        return "failed", str(exc) or exc.__class__.__name__


# ==================== Monitor ====================


class WechatBotMonitor:
    """每 bot 一个长轮询任务。start() 随 user_platform.init() 起，stop() 随 close() 停。"""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            rows = await WechatBot.filter(enabled=True).exclude(bot_token="")
        except Exception:  # noqa: BLE001 — 表未就绪等启动期问题不阻断主服务
            logger.exception("[wechat-bot] monitor start failed to load bots")
            return
        for bot in rows:
            self.attach(bot)
        if rows:
            logger.info(f"[wechat-bot] monitor resumed {len(rows)} bot(s)")

    async def stop(self) -> None:
        for bot_id in list(self._tasks):
            self.detach(bot_id, notify_stop=True)
        self._started = False

    def attach(self, bot: WechatBot) -> None:
        key = str(bot.id)
        existing = self._tasks.get(key)
        if existing and not existing.done():
            return
        if not bot.enabled or not bot.bot_token:
            return
        self._tasks[key] = asyncio.create_task(self._run_bot(key))
        asyncio.get_running_loop().create_task(self._safe_notify(bot, start=True))

    def detach(self, bot_id: str, *, notify_stop: bool = False) -> None:
        task = self._tasks.pop(str(bot_id), None)
        if task and not task.done():
            task.cancel()
        if notify_stop:
            bot_id_str = str(bot_id)

            async def _stop() -> None:
                try:
                    bot = await WechatBot.get_or_none(id=bot_id_str)
                    if bot:
                        await self._safe_notify(bot, start=False)
                except Exception:  # noqa: BLE001
                    pass

            try:
                asyncio.get_running_loop().create_task(_stop())
            except RuntimeError:
                pass

    async def _safe_notify(self, bot: WechatBot, *, start: bool) -> None:
        try:
            token = open_token(bot.bot_token)
            if token:
                await ilink.notify(bot.base_url, token, start=start)
        except Exception as exc:  # noqa: BLE001 — 生命周期上报是尽力而为
            logger.debug(f"[wechat-bot] notify failed: {exc}")

    async def _run_bot(self, bot_id: str) -> None:
        backoff = 5.0
        while True:
            try:
                bot = await WechatBot.get_or_none(id=bot_id)
            except Exception:  # noqa: BLE001
                bot = None
            if bot is None or not bot.enabled:
                return
            token = open_token(bot.bot_token)
            if not token:
                await self._mark_dead(bot, "bot_token 解封失败（加密密钥变更？），请重新扫码")
                return
            try:
                data = await ilink.get_updates(bot.base_url, token, bot.cursor)
            except ilink.IlinkTokenExpired:
                await self._mark_dead(bot, "微信登录已失效(-14)，请删除后重新扫码接入")
                return
            except ilink.IlinkError as exc:
                logger.warning(f"[wechat-bot] getupdates 业务错误 bot={bot_id}: {exc}")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 网络抖动退避重试
                logger.debug(f"[wechat-bot] getupdates 网络异常 bot={bot_id}: {exc}")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            backoff = 5.0
            # 游标先落库再派发：宁可崩溃后丢一条，也不给用户重复回两遍。
            cursor = str(data.get("get_updates_buf") or "")
            if cursor and cursor != bot.cursor:
                bot.cursor = cursor
                await bot.save()
            msgs = data.get("msgs") or []
            for msg in msgs:
                if not isinstance(msg, dict):
                    continue
                try:
                    await self._handle_message(bot, msg)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — 单条消息失败不影响收流
                    logger.exception(f"[wechat-bot] handle message failed bot={bot_id}")

    async def _mark_dead(self, bot: WechatBot, info: str) -> None:
        bot.status = "expired"
        bot.status_info = info
        await bot.save()
        logger.warning(f"[wechat-bot] bot={bot.id} dead: {info}")

    async def _handle_message(self, bot: WechatBot, msg: dict[str, Any]) -> None:
        if msg.get("message_type") != 1:
            return  # 只处理用户消息（2=bot 自身、其余忽略）
        peer = str(msg.get("from_user_id") or "")
        if not peer:
            return
        text = ilink.extract_text(msg.get("item_list"))
        context_token = str(msg.get("context_token") or "") or bot.context_token
        bot.peer_id = peer
        bot.context_token = context_token
        bot.last_active_at = None  # 占位：下面统一 save 时由 DB auto_now 处理 updated_at
        await bot.save()

        token = open_token(bot.bot_token)
        if not token:
            return
        if not text:
            await self._reply(bot, token, peer, context_token, "暂时只支持文字和语音转写消息，请发送文字内容～")
            return
        if not bot.agent_id:
            await self._reply(bot, token, peer, context_token, "该机器人还没有绑定智能体，请到「设备 → 微信 Bot」页绑定后再聊。")
            return
        # typing 提示（尽力而为）
        try:
            cfg = await ilink.get_config(bot.base_url, token, peer, context_token)
            ticket = str(cfg.get("typing_ticket") or "")
            if ticket:
                await ilink.send_typing(bot.base_url, token, ilink_user_id=peer, typing_ticket=ticket, status=1)
        except Exception:  # noqa: BLE001
            pass
        try:
            row = await _resolve_or_create_conversation(bot, peer)
            if row is None:
                await self._reply(
                    bot, token, peer, context_token,
                    "该机器人还没有绑定智能体，请到「设备 → 微信 Bot」页绑定后再聊。",
                )
                return
            reply = await _run_turn_on_conversation(bot, row, text)
        finally:
            try:
                cfg = await ilink.get_config(bot.base_url, token, peer, context_token)
                ticket = str(cfg.get("typing_ticket") or "")
                if ticket:
                    await ilink.send_typing(bot.base_url, token, ilink_user_id=peer, typing_ticket=ticket, status=2)
            except Exception:  # noqa: BLE001
                pass
        if reply:
            await self._reply(bot, token, peer, context_token, reply)

    async def _reply(self, bot: WechatBot, token: str, peer: str, context_token: str, text: str) -> None:
        for chunk in ilink.chunk_text(text):
            try:
                await ilink.send_message(
                    bot.base_url, token, to_user_id=peer, text=chunk, context_token=context_token
                )
            except ilink.IlinkTokenExpired:
                await self._mark_dead(bot, "微信登录已失效(-14)，请删除后重新扫码接入")
                raise
            except Exception as exc:  # noqa: BLE001 — 单片失败不中断后续分片
                logger.warning(f"[wechat-bot] send_message failed bot={bot.id}: {exc}")


async def _run_turn_on_conversation(bot: WechatBot, row: WechatBotConversation, text: str) -> str | None:
    """在既有会话行（row.conversation_id）上跑一轮 agent，返回最终 assistant 文本。

    走 CDP 网页对话同款同进程回合（``agent.cdp_chat_service._run_cdp_conversation_turn``，
    与用户端聊天页同一棵活树）：mode=auto（微信侧没有审批卡，无人值守必须 auto），
    scene=None 纯对话。等回合任务结束后从落库的 assistant 消息读最终内容。
    会话若已被外部删除则就地重建并回填 row。
    """
    from db import PostgresClient

    # 延迟导入：agent 栈很重，且必须在事件循环内（main 进程）使用。统一走活树 agent.*
    # （main.py 挂的就是 agent.api 的路由；用 agent_service_v2 会得到另一份 _CONV_TASKS
    # 注册表，与网页对话的忙态/中止协调不上）。
    from agent_service_v2 import conversation_state, conversation_store
    from agent_service_v2.api import _CONV_STOPS, _CONV_TASKS
    from agent_service_v2.cdp_chat_service import _run_cdp_conversation_turn

    agent_id = int(row.agent_id or 0)
    agent = await PostgresClient.get_agent(agent_id) if agent_id else None
    if not agent or not agent.get("enabled"):
        return "绑定的智能体不存在或已停用，请到「设备 → 微信 Bot」页重新绑定。"
    owner = str(agent.get("user_id") or "")
    if owner and owner != str(bot.owner_id):
        return "绑定的智能体不属于当前用户，请重新绑定。"

    conv_id = row.conversation_id
    conv = await conversation_store.get_conversation(conv_id) if conv_id else None
    if not conv or conv.get("agent_id") != agent_id:
        # 会话被外部删除/漂移：重建一个并回填映射行。
        sys_prompt = ((agent.get("instructions") or "") + _WECHAT_HINT).strip()
        conv = await conversation_store.create_conversation(
            title=(row.title or f"微信:{bot.name}")[:60],
            system_prompt=sys_prompt,
            model=str(agent.get("model") or ""),
            agent_id=agent_id,
            chat_settings={},
            user_id=owner or str(bot.owner_id),
        )
        conv_id = conv["id"]
        conversation_state.register(conv)
        row.conversation_id = conv_id
        await row.save()
        if bot.active_conversation_id and bot.active_conversation_id != conv_id:
            pass  # 其它会话才是当前，不动指针
        else:
            bot.active_conversation_id = conv_id
            await bot.save()

    await conversation_store.add_message(conv_id, "user", text)
    assistant_msg = await conversation_store.add_message(conv_id, "assistant", "", status="streaming")
    await conversation_store.touch_conversation(conv_id)

    await _run_cdp_conversation_turn(
        conv=conv,
        conv_id=conv_id,
        assistant_msg_id=assistant_msg["id"],
        agent=agent,
        scene=None,
        agent_id=agent_id,
        user_input=text,
        mode="auto",  # 微信侧无审批 UI，无人值守 auto
        goal_config=None,
        ralph_config=None,
        max_turns=None,
        effective_effort=None,
        conv_model=str(conv.get("model") or agent.get("model") or ""),
        client_id="",
    )

    task = _CONV_TASKS.get(conv_id)
    if task is not None:
        done, _ = await asyncio.wait({task}, timeout=_TURN_TIMEOUT_SECONDS)
        if not done:
            stop = _CONV_STOPS.get(conv_id)
            if stop:
                stop.set()
            task.cancel()
            return "本轮处理超时已中止，请稍后重试或把任务拆小一点。"

    msgs = await conversation_store.get_messages(conv_id)
    mrow = next((m for m in msgs if m.get("id") == assistant_msg["id"]), None)
    if not mrow:
        return "（智能体本轮没有返回内容）"
    if mrow.get("status") == "error":
        error = str(mrow.get("error") or "未知错误")
        return f"处理失败：{error[:500]}"
    content = str(mrow.get("content") or "").strip()
    return content or "（智能体本轮没有返回内容）"


async def _resolve_or_create_conversation(bot: WechatBot, peer: str) -> WechatBotConversation | None:
    """定位「当前生效会话」：优先 active 指针 → 当前 agent 下最近会话 → 新建。

    返回 None 表示 bot 未绑定智能体（调用方据此提示用户）。
    """
    agent_id = int(bot.agent_id or 0)
    if not agent_id:
        return None
    # 1. active 指针命中且归属当前 agent
    if bot.active_conversation_id:
        row = await WechatBotConversation.get_or_none(
            bot_id=bot.id, conversation_id=bot.active_conversation_id
        )
        if row and int(row.agent_id or 0) == agent_id:
            return row
    # 2. 当前 agent 下最近的一个会话
    row = (
        await WechatBotConversation.filter(bot_id=bot.id, agent_id=agent_id)
        .order_by("-created_at")
        .first()
    )
    if row:
        if bot.active_conversation_id != row.conversation_id:
            bot.active_conversation_id = row.conversation_id
            await bot.save()
        return row
    # 3. 当前 agent 下没有任何会话 → 新建一个（首条微信消息自动开会话）
    from db import PostgresClient
    from agent_service_v2 import conversation_state, conversation_store

    agent = await PostgresClient.get_agent(agent_id)
    if not agent or not agent.get("enabled"):
        return None
    sys_prompt = ((agent.get("instructions") or "") + _WECHAT_HINT).strip()
    conv = await conversation_store.create_conversation(
        title=f"微信:{bot.name}"[:60],
        system_prompt=sys_prompt,
        model=str(agent.get("model") or ""),
        agent_id=agent_id,
        chat_settings={},
        user_id=str(agent.get("user_id") or bot.owner_id),
    )
    conversation_state.register(conv)
    row = await WechatBotConversation.create(
        bot_id=bot.id,
        agent_id=agent_id,
        peer_id=peer,
        conversation_id=conv["id"],
        title=str(conv.get("title") or "")[:128],
    )
    bot.active_conversation_id = conv["id"]
    await bot.save()
    return row


wechat_bot_monitor = WechatBotMonitor()
