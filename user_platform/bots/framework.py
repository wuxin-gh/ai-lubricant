"""Bot 框架（抽象层）：使用方唯一依赖的模块。

负责「通道三件事」之外的一切：

* 统一 ``mc_bots`` 数据 CRUD + owner 隔离；
* 绑定 agent / Bot 用途提示词（purpose_prompt）；
* 会话定位（按 ``(bot, peer, agent)`` 隔离）/ 切换 / 列表 / 网页发送；
* **统一收消息管线** ``on_message``：查绑定 → 定位会话 → 组合提示词 → 跑
  agent 回合 → 调通道 ``send_text`` 回复；
* 通知投递 ``deliver_notification``：一条分支覆盖所有通道（投递 = 向注册表
  要 ``send_text``）；
* 监听生命周期 ``start_all/stop_all``。

通道适配器只实现 ``bots/base.BotChannel`` 三件事（接受/发送/接入），不写业务。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from loguru import logger
from tortoise.exceptions import DoesNotExist

from .base import BotNoPeer, BotNotReady, BotSendError, BotTokenInvalid
from ..models_bot import Bot, BotAgent, BotConversation
from .registry import all_channels, find, get

_TURN_TIMEOUT_SECONDS = 900  # agent 一轮的上限（含工具执行），与微信版一致

# ==================== 凭据 / 状态 helpers ====================


def seal_credentials(creds: dict[str, Any]) -> str:
    """通道凭据 JSON 整段封存（AESGCM，缺密钥降级 plain: 前缀明文）。"""
    from ..studio_deploy import seal_token

    return seal_token(json.dumps(creds, ensure_ascii=False))


def open_credentials(bot: Any) -> dict[str, Any]:
    """解出通道凭据 dict；解不开返回 {}（通道据此抛 BotNotReady）。"""
    from ..studio_deploy import open_token

    try:
        raw = open_token(bot.credentials or "")
    except Exception:  # noqa: BLE001
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def load_state(bot: Any) -> dict[str, Any]:
    try:
        data = json.loads(bot.state or "")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


async def save_state(bot: Any, state: dict[str, Any]) -> None:
    bot.state = json.dumps(state, ensure_ascii=False)
    await bot.save()


def update_credentials(bot: Any, patch: dict[str, Any]) -> None:
    """就地合并通道凭据（封存写回 bot.credentials，调用方随后 save）。"""
    creds = open_credentials(bot)
    creds.update(patch)
    bot.credentials = seal_credentials(creds)


# ==================== 出参序列化 ====================


def bot_to_dict(bot: Bot) -> dict[str, Any]:
    channel = find(bot.kind)
    try:
        caps = channel.capabilities(bot) if channel else {"receive": False, "conversations": False}
        view = dict(channel.public_view(bot)) if channel else {}
    except Exception:  # noqa: BLE001 — 出参绝不让凭据异常炸掉
        caps, view = {"receive": False, "conversations": False}, {}
    return {
        "id": str(bot.id),
        "kind": bot.kind,
        "label": channel.label if channel else bot.kind,
        "name": bot.name,
        "agent_id": int(bot.agent_id) if bot.agent_id else None,
        "active_conversation_id": bot.active_conversation_id,
        "enabled": bool(bot.enabled),
        "status": bot.status,
        "status_info": bot.status_info,
        "purpose_prompt": bot.purpose_prompt,
        "peer_id": bot.peer_id,
        "last_active_at": bot.last_active_at.isoformat() if bot.last_active_at else None,
        "created_at": bot.created_at.isoformat() if bot.created_at else None,
        "capabilities": caps,
        **view,
    }


def kinds() -> list[dict[str, Any]]:
    """注册表快照（前端「添加 Bot」选择器 / 通知中心动态选项）。"""
    return [
        {
            "kind": ch.kind,
            "label": ch.label,
            "connect_mode": ch.connect_mode,
        }
        for ch in all_channels()
    ]


# ==================== owner 隔离 / agent 校验 ====================


async def get_owned_bot(owner_id: str, bot_id: str) -> Bot:
    try:
        return await Bot.get(id=bot_id, owner_id=owner_id)
    except DoesNotExist as exc:
        raise HTTPException(status_code=404, detail="bot not found") from exc


async def _validate_agent(owner_id: str, agent_id: int) -> dict:
    """校验 agent 存在、启用且归属该用户；返回 agent 行。失败抛 HTTPException。"""
    from db import PostgresClient

    agent = await PostgresClient.get_agent(int(agent_id))
    if not agent or not agent.get("enabled"):
        raise HTTPException(status_code=404, detail="agent not found")
    owner = str(agent.get("user_id") or "")
    if owner and owner != str(owner_id):
        raise HTTPException(status_code=403, detail="agent is not owned by you")
    return agent


def _require_capability(bot: Bot, cap: str) -> None:
    channel = get(bot.kind)
    if not channel.capabilities(bot).get(cap):
        if cap == "receive":
            raise HTTPException(status_code=400, detail="该 Bot 类型不支持收发对话")
        raise HTTPException(status_code=400, detail="该 Bot 类型（如 Webhook 出站）不支持绑定智能体或会话")


# ==================== 提示词组合 ====================


def compose_system_prompt(agent_instructions: str, purpose_prompt: str, hint: str) -> str:
    """会话 system_prompt = agent instructions + Bot 用途提示词 + 通道 hint。

    hint 自带前导空行（与旧微信 ``_WECHAT_HINT`` 拼法一致）；purpose 缺省时
    与旧实现逐字节等价。
    """
    prompt = agent_instructions or ""
    purpose = (purpose_prompt or "").strip()
    if purpose:
        prompt += "\n\n[Bot Purpose]\n" + purpose
    return (prompt + (hint or "")).strip()


# ==================== CRUD ====================


async def list_bots(owner_id: str) -> list[dict[str, Any]]:
    rows = await Bot.filter(owner_id=owner_id).order_by("-created_at")
    return [bot_to_dict(b) for b in rows]


async def create_bot(owner_id: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """表单型接入统一入口：校验（通道）→ 落库 → 起监听。扫码型走各自登录流。"""
    channel = get(kind)
    if channel.connect_mode != "form":
        raise HTTPException(status_code=400, detail="该类型请使用扫码/引导接入流程")
    fields = await channel.validate_and_create(owner_id, payload)
    bot = await Bot.create(
        owner_id=owner_id,
        kind=kind,
        name=str(fields.get("name") or "Bot")[:64],
        external_id=str(fields.get("external_id") or ""),
        credentials=seal_credentials(fields.get("credentials") or {}),
        state=json.dumps({}, ensure_ascii=False),
        purpose_prompt=(payload.get("purpose_prompt") or "").strip(),
        status=str(fields.get("status") or "active"),
        status_info=str(fields.get("status_info") or ""),
        enabled=True,
    )
    logger.info(f"[bots] create ok bot={bot.id} kind={kind}")
    attach(bot)
    return bot_to_dict(bot)


async def update_bot(
    owner_id: str,
    bot_id: str,
    *,
    name: str | None = None,
    agent_id: int | None = None,
    enabled: bool | None = None,
    purpose_prompt: str | None = None,
    params: dict[str, Any] | None = None,
    device_resource_id: int | None = None,
    wants_params_edit: bool = False,
) -> dict[str, Any]:
    """改 bot。``agent_id`` = 切换当前生效智能体（未绑定则自动绑上）；
    ``purpose_prompt`` 变更后刷新该 bot 当前 agent 名下所有会话的 system_prompt；
    ``params``/``device_resource_id``（wants_params_edit=True）走通道 apply_edit
    （a11y 的群/触发方式/绑定设备），通道不支持时 400。
    """
    bot = await get_owned_bot(owner_id, bot_id)
    if wants_params_edit:
        channel = get(bot.kind)
        patch: dict[str, Any] = {}
        if params is not None:
            patch["params"] = params
        if device_resource_id is not None:
            patch["device_resource_id"] = device_resource_id
        await channel.apply_edit(bot, patch)
        await bot.save()
    if name is not None:
        bot.name = (name or "").strip()[:64] or bot.name
    if purpose_prompt is not None:
        bot.purpose_prompt = purpose_prompt.strip()
    if agent_id is not None:
        agent_id = int(agent_id)
        await _validate_agent(owner_id, agent_id)
        if not await BotAgent.filter(bot_id=bot.id, agent_id=agent_id).exists():
            await BotAgent.create(bot_id=bot.id, agent_id=agent_id)
        if bot.agent_id != agent_id:
            bot.agent_id = agent_id
            # 切到该 agent 最近的一个会话（网页侧当前会话跟随）；没有则清空。
            latest = (
                await BotConversation.filter(bot_id=bot.id, agent_id=agent_id)
                .order_by("-created_at")
                .first()
            )
            bot.active_conversation_id = latest.conversation_id if latest else ""
    if enabled is not None:
        bot.enabled = bool(enabled)
    await bot.save()
    if purpose_prompt is not None or agent_id is not None:
        await refresh_bot_prompts(bot)
    if bot.enabled:
        attach(bot)
    else:
        detach(str(bot.id))
    return bot_to_dict(bot)


async def revalidate_bot(owner_id: str, bot_id: str) -> dict[str, Any]:
    """重新校验通道凭据并刷新状态（飞书 app 改密后 / webhook 改 URL 后）。"""
    bot = await get_owned_bot(owner_id, bot_id)
    channel = get(bot.kind)
    await channel.revalidate(bot)
    await bot.save()
    return bot_to_dict(bot)


async def delete_bot(owner_id: str, bot_id: str) -> None:
    bot = await get_owned_bot(owner_id, bot_id)
    detach(str(bot.id))
    # 删除该 bot 的所有 agent 会话（best-effort）。
    try:
        from agent_service_v2 import conversation_store

        for c in await BotConversation.filter(bot_id=bot.id):
            await conversation_store.delete_conversation(c.conversation_id)
    except Exception:  # noqa: BLE001
        pass
    await BotConversation.filter(bot_id=bot.id).delete()
    await BotAgent.filter(bot_id=bot.id).delete()
    await bot.delete()


# ==================== 智能体绑定 ====================


async def bind_agent(owner_id: str, bot_id: str, agent_id: int) -> dict[str, Any]:
    bot = await get_owned_bot(owner_id, bot_id)
    _require_capability(bot, "conversations")
    await _validate_agent(owner_id, agent_id)
    agent_id = int(agent_id)
    if not await BotAgent.filter(bot_id=bot.id, agent_id=agent_id).exists():
        await BotAgent.create(bot_id=bot.id, agent_id=agent_id)
        # 首个绑定自动成为当前生效智能体。
        if not bot.agent_id:
            bot.agent_id = agent_id
            await bot.save()
    return bot_to_dict(bot)


async def unbind_agent(owner_id: str, bot_id: str, agent_id: int) -> dict[str, Any]:
    """解绑：删其会话行与 agent 会话；若是当前生效智能体则切到剩余的任一个。"""
    bot = await get_owned_bot(owner_id, bot_id)
    agent_id = int(agent_id)
    await BotAgent.filter(bot_id=bot.id, agent_id=agent_id).delete()
    convs = await BotConversation.filter(bot_id=bot.id, agent_id=agent_id)
    for c in convs:
        try:
            from agent_service_v2 import conversation_store

            await conversation_store.delete_conversation(c.conversation_id)
        except Exception:  # noqa: BLE001 — agent 会话删除失败不阻断解绑
            pass
    await convs.delete()
    if bot.agent_id == agent_id:
        remaining = await BotAgent.filter(bot_id=bot.id).order_by("created_at").first()
        bot.agent_id = int(remaining.agent_id) if remaining else None
        bot.active_conversation_id = ""
        await bot.save()
    return bot_to_dict(bot)


async def list_bound_agents(owner_id: str, bot_id: str) -> list[int]:
    bot = await get_owned_bot(owner_id, bot_id)
    rows = await BotAgent.filter(bot_id=bot.id)
    return [int(r.agent_id) for r in rows]


# ==================== 会话管理 ====================


async def list_conversations(owner_id: str, bot_id: str) -> list[dict[str, Any]]:
    """bot 的会话列表（带智能体名 / 对端标签 / 是否网页当前）。"""
    bot = await get_owned_bot(owner_id, bot_id)
    _require_capability(bot, "conversations")
    rows = await BotConversation.filter(bot_id=bot.id).order_by("-created_at")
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
            "peer_id": r.peer_id,
            "title": r.title,
            "is_current": r.conversation_id == bot.active_conversation_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def create_conversation(
    owner_id: str, bot_id: str, *, agent_id: int | None = None, title: str = ""
) -> dict[str, Any]:
    """在某个智能体下新建一个会话，并设为当前会话（网页侧线程，不接收入站）。"""
    bot = await get_owned_bot(owner_id, bot_id)
    _require_capability(bot, "conversations")
    agent_id = int(agent_id) if agent_id else int(bot.agent_id or 0)
    if not agent_id:
        raise HTTPException(status_code=400, detail="请先绑定智能体")
    agent = await _validate_agent(owner_id, agent_id)
    if not await BotAgent.filter(bot_id=bot.id, agent_id=agent_id).exists():
        await BotAgent.create(bot_id=bot.id, agent_id=agent_id)

    conv = await _create_agent_conversation(bot, agent, agent_id, title=title)
    row = await BotConversation.create(
        bot_id=bot.id,
        agent_id=agent_id,
        peer_id="",  # 手动会话不绑定对端（入站路由按 peer，永不命中此行）
        conversation_id=conv["id"],
        title=str(conv.get("title") or "")[:128],
    )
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
    """切换网页侧当前会话（同时把当前生效智能体切到该会话所属 agent）。"""
    bot = await get_owned_bot(owner_id, bot_id)
    _require_capability(bot, "conversations")
    row = await BotConversation.get_or_none(id=conv_row_id, bot_id=bot.id)
    if row is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    bot.active_conversation_id = row.conversation_id
    if row.agent_id:
        bot.agent_id = int(row.agent_id)
    await bot.save()
    return {"active_conversation_id": bot.active_conversation_id, "agent_id": int(bot.agent_id or 0)}


async def delete_conversation(owner_id: str, bot_id: str, conv_row_id: str) -> dict[str, Any]:
    bot = await get_owned_bot(owner_id, bot_id)
    _require_capability(bot, "conversations")
    row = await BotConversation.get_or_none(id=conv_row_id, bot_id=bot.id)
    if row is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    try:
        from agent_service_v2 import conversation_store

        await conversation_store.delete_conversation(row.conversation_id)
    except Exception:  # noqa: BLE001
        pass
    was_current = row.conversation_id == bot.active_conversation_id
    await row.delete()
    if was_current:
        nxt = await BotConversation.filter(bot_id=bot.id).order_by("-created_at").first()
        bot.active_conversation_id = nxt.conversation_id if nxt else ""
        await bot.save()
    return {"ok": True}


async def web_send(owner_id: str, bot_id: str, conv_row_id: str, text: str) -> dict[str, Any]:
    """从网页往某个会话发一条消息（跑一轮 agent，回复进会话历史，不出站）。"""
    bot = await get_owned_bot(owner_id, bot_id)
    _require_capability(bot, "conversations")
    row = await BotConversation.get_or_none(id=conv_row_id, bot_id=bot.id)
    if row is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    if not (text or "").strip():
        raise HTTPException(status_code=400, detail="消息内容为空")
    reply = await run_turn_on_conversation(bot, row, text.strip())
    return {"reply": reply}


# ==================== 主动发送 / 通知投递 ====================


async def send_to_bot(
    owner_id: str, bot_id: str, *, text: str, peer_id: str = ""
) -> dict[str, Any]:
    """主动给 bot 的对端发一条文本（不等用户先说话）。对端缺省用 bot 最近 peer。"""
    bot = await get_owned_bot(owner_id, bot_id)
    if not (text or "").strip():
        raise HTTPException(status_code=400, detail="消息内容为空")
    peer = (peer_id or "").strip()
    sent = await _channel_send(bot, text.strip(), peer=peer)
    return {"sent": sent, "peer_id": peer or bot.peer_id}


async def _channel_send(bot: Bot, text: str, *, peer: str = "") -> int:
    """让通道发一条文本；BotTokenInvalid → 置状态 + 停监听后原样上抛。"""
    channel = find(bot.kind)
    if channel is None:
        raise BotNotReady(f"未知的 Bot 类型：{bot.kind}")
    try:
        return await channel.send_text(bot, text, peer=peer)
    except BotTokenInvalid as exc:
        bot.status = "invalid"
        bot.status_info = str(exc)
        await bot.save()
        detach(str(bot.id))
        raise


async def deliver_notification(bot: Bot, *, title: str, message: str) -> tuple[str, str]:
    """通知渠道投递入口（notify_core 的 ``bot`` kind 分支调用）。

    返回 (status, error)，status ∈ success | skipped | failed（没聊过天 =
    skipped，不是失败——send-log 据实记录）。一条分支覆盖所有通道。
    """
    try:
        if not bot.enabled:
            return "skipped", "Bot 已停用"
        text = f"{title}\n{message}" if title and message else (title or message)
        if not (text or "").strip():
            return "failed", "消息内容为空"
        await _channel_send(bot, text, peer=bot.peer_id)
        return "success", ""
    except BotNoPeer as exc:
        return "skipped", str(exc) or "该 Bot 还没有聊过天的对端"
    except BotTokenInvalid as exc:
        return "failed", str(exc) or "凭据已失效"
    except BotNotReady as exc:
        return "failed", str(exc) or "凭据未就绪"
    except BotSendError as exc:
        return "failed", str(exc) or "发送失败"
    except Exception as exc:  # noqa: BLE001 — 投递失败只影响本渠道
        return "failed", str(exc) or exc.__class__.__name__


# ==================== 统一收消息管线 ====================


async def on_message(bot_id: str, *, text: str, peer: str) -> None:
    """通道收到一条入站文本后的唯一入口（管线）。

    1) 绑定校验（未绑/agent 失效 → 回提示，不建会话）；
    2) 按 ``(bot, peer, agent)`` 定位会话（隔离；无则新建）；
    3) 跑一轮 agent 回合 → 通道 ``send_text`` 回复。
    """
    bot = await Bot.get_or_none(id=str(bot_id))
    if bot is None or not bot.enabled:
        return
    channel = find(bot.kind)
    if channel is None:
        logger.warning(f"[bots] on_message: unknown kind={bot.kind} bot={bot_id}")
        return
    text = (text or "").strip()
    peer = (peer or "").strip()
    if not text:
        await _safe_send(channel, bot, "暂时只支持文字消息，请发送文字内容～", peer)
        return
    agent_id = int(bot.agent_id or 0)
    agent = None
    if agent_id:
        try:
            from db import PostgresClient

            agent = await PostgresClient.get_agent(agent_id)
        except Exception:  # noqa: BLE001
            agent = None
    if not agent or not agent.get("enabled"):
        await _safe_send(channel, bot, "该机器人还没有绑定智能体，请到「设备 → Bot」页绑定后再聊。", peer)
        return
    row = await resolve_or_create_conversation(bot, peer, agent=agent)
    if row is None:
        await _safe_send(channel, bot, "该机器人还没有绑定智能体，请到「设备 → Bot」页绑定后再聊。", peer)
        return
    try:
        reply = await run_turn_on_conversation(bot, row, text, agent=agent)
    except Exception:  # noqa: BLE001 — 单条消息失败不影响收流
        logger.exception(f"[bots] on_message turn failed bot={bot_id}")
        return
    if reply:
        await _safe_send(channel, bot, reply, peer)


async def _safe_send(channel: Any, bot: Bot, text: str, peer: str) -> None:
    """回复发送兜底：任何失败只记日志，不炸收流。"""
    try:
        await _channel_send(bot, text, peer=peer)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[bots] reply send failed bot={bot.id}: {exc}")


async def resolve_or_create_conversation(bot: Bot, peer: str, *, agent: dict) -> BotConversation | None:
    """按 ``(bot_id, peer_id, agent_id)`` 定位会话行；无则新建。

    每个对端/群一条独立线程；命中后把 ``active_conversation_id`` 指过去
    （网页侧"当前会话"跟随最近入站，但入站路由永不按它路由）。
    返回 None = 未绑定或 agent 不可用。
    """
    agent_id = int(bot.agent_id or 0)
    if not agent_id or not agent or not agent.get("enabled"):
        return None
    row = (
        await BotConversation.filter(bot_id=bot.id, peer_id=peer, agent_id=agent_id)
        .order_by("-created_at")
        .first()
    )
    if row:
        if bot.active_conversation_id != row.conversation_id:
            bot.active_conversation_id = row.conversation_id
            bot.last_active_at = datetime.utcnow()
            await bot.save()
        return row
    conv = await _create_agent_conversation(bot, agent, agent_id, peer=peer)
    row = await BotConversation.create(
        bot_id=bot.id,
        agent_id=agent_id,
        peer_id=peer,
        conversation_id=conv["id"],
        title=str(conv.get("title") or "")[:128],
    )
    bot.active_conversation_id = conv["id"]
    bot.last_active_at = datetime.utcnow()
    await bot.save()
    logger.info(f"[bots] inbound new conversation bot={bot.id} peer={peer[:24]} conv={conv['id'][:8]}")
    return row


async def _create_agent_conversation(
    bot: Bot, agent: dict, agent_id: int, *, peer: str = "", title: str = ""
) -> dict[str, Any]:
    """在 agent 会话库建真会话（system_prompt = instructions + purpose + hint）并注册。"""
    from agent_service_v2 import conversation_state, conversation_store

    channel = find(bot.kind)
    hint = channel.prompt_hint if channel else ""
    sys_prompt = compose_system_prompt(
        str(agent.get("instructions") or ""), bot.purpose_prompt, hint
    )
    channel_label = channel.label if channel else "Bot"
    conv = await conversation_store.create_conversation(
        title=(title or f"{channel_label}:{bot.name}")[:60],
        system_prompt=sys_prompt,
        model=str(agent.get("model") or ""),
        agent_id=agent_id,
        chat_settings={},
        user_id=str(agent.get("user_id") or bot.owner_id),
    )
    conversation_state.register(conv)
    return conv


async def refresh_bot_prompts(bot: Bot) -> None:
    """用途提示词 / 当前 agent 变更后，重算该 bot 当前 agent 名下所有会话的
    system_prompt（``cdp_chat_service`` 每轮读 conv.system_prompt，刷一次即生效）。"""
    agent_id = int(bot.agent_id or 0)
    if not agent_id:
        return
    try:
        from db import PostgresClient
        from agent_service_v2 import conversation_store

        agent = await PostgresClient.get_agent(agent_id)
        if not agent:
            return
        channel = find(bot.kind)
        sys_prompt = compose_system_prompt(
            str(agent.get("instructions") or ""), bot.purpose_prompt, channel.prompt_hint if channel else ""
        )
        for row in await BotConversation.filter(bot_id=bot.id, agent_id=agent_id):
            try:
                await conversation_store.update_conversation(row.conversation_id, system_prompt=sys_prompt)
            except Exception:  # noqa: BLE001 — 会话已被删等，跳过
                pass
    except Exception:  # noqa: BLE001
        logger.exception(f"[bots] refresh_bot_prompts failed bot={bot.id}")


async def run_turn_on_conversation(
    bot: Bot, row: BotConversation, text: str, *, agent: dict | None = None
) -> str | None:
    """在既有会话行（row.conversation_id）上跑一轮 agent，返回最终 assistant 文本。

    走 CDP 网页对话同款同进程回合（``agent.cdp_chat_service._run_cdp_conversation_turn``，
    与用户端聊天页同一棵活树）：mode=auto（IM 侧没有审批卡，无人值守必须 auto），
    scene=None 纯对话。会话若已被外部删除则就地重建并回填 row。
    """
    from db import PostgresClient

    # 延迟导入：agent 栈很重，且必须在事件循环内（main 进程）使用。统一走活树
    # agent_service_v2.api 的 _CONV_TASKS/_CONV_STOPS 注册表（与网页对话的忙态/
    # 中止协调不上就会各说各话）。
    from agent_service_v2 import conversation_store
    from agent_service_v2.api import _CONV_STOPS, _CONV_TASKS
    from agent_service_v2.cdp_chat_service import _run_cdp_conversation_turn

    agent_id = int(row.agent_id or 0)
    if agent is None and agent_id:
        agent = await PostgresClient.get_agent(agent_id)
    if not agent or not agent.get("enabled"):
        return "绑定的智能体不存在或已停用，请到「设备 → Bot」页重新绑定。"
    owner = str(agent.get("user_id") or "")
    if owner and owner != str(bot.owner_id):
        return "绑定的智能体不属于当前用户，请重新绑定。"

    conv_id = row.conversation_id
    conv = await conversation_store.get_conversation(conv_id) if conv_id else None
    if not conv or conv.get("agent_id") != agent_id:
        # 会话被外部删除/漂移：重建一个并回填映射行。
        conv = await _create_agent_conversation(bot, agent, agent_id, title=row.title or "")
        conv_id = conv["id"]
        row.conversation_id = conv_id
        await row.save()
        if bot.active_conversation_id and bot.active_conversation_id != conv_id:
            pass  # 其它会话才是网页当前，不动指针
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
        mode="auto",  # IM 侧无审批 UI，无人值守 auto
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


# ==================== 监听生命周期 ====================


class _Runtime:
    """进程级监听账本：bot_id → kind。通道自己保证 start/stop 幂等。"""

    def __init__(self) -> None:
        self.active: dict[str, str] = {}


RUNTIME = _Runtime()


def attach(bot: Bot) -> None:
    """让一个 bot 开始接受消息（enabled 且通道支持收消息才起）。"""
    bot_id = str(bot.id)
    if RUNTIME.active.get(bot_id):
        return
    channel = find(bot.kind)
    if channel is None or not bot.enabled:
        return
    if not channel.capabilities(bot).get("receive"):
        return
    try:
        channel.start(bot)
        RUNTIME.active[bot_id] = bot.kind
        logger.info(f"[bots] listening bot={bot_id} kind={bot.kind}")
    except Exception:  # noqa: BLE001 — 单个 bot 起不来不拖垮启动
        logger.exception(f"[bots] channel.start failed bot={bot_id} kind={bot.kind}")


def detach(bot_id: str) -> None:
    kind = RUNTIME.active.pop(str(bot_id), None)
    channel = find(kind) if kind else None
    if channel is None:
        return
    try:
        channel.stop(str(bot_id))
    except Exception:  # noqa: BLE001
        logger.exception(f"[bots] channel.stop failed bot={bot_id}")


async def start_all() -> None:
    """随 user_platform.init() 起：resume 所有 enabled 且可收消息的 bot。"""
    try:
        rows = await Bot.filter(enabled=True)
    except Exception:  # noqa: BLE001 — 表未就绪等启动期问题不阻断主服务
        logger.exception("[bots] start_all failed to load bots")
        return
    for bot in rows:
        attach(bot)
    if rows:
        logger.info(f"[bots] resumed {len(rows)} bot(s)")


async def stop_all() -> None:
    for bot_id in list(RUNTIME.active):
        detach(bot_id)
