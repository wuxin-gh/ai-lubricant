"""微信 iLink Bot 用户端路由（``/api/v1/users/wechat-bots``）。

用户资源域（与 CDP 浏览器 / 邮箱 / 设备同级）：owner 隔离由 service 层按
``owner_id`` 保证，鉴权走标准 ``get_current_user``。不涉及渠道/供应商框架。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .deps import get_current_user
from .models import User
from .wechat_bot_service import (
    activate_conversation,
    bind_agent,
    bot_to_dict,
    cancel_login,
    create_conversation,
    delete_bot,
    delete_conversation,
    get_login,
    list_bound_agents,
    list_bots,
    list_conversations,
    refresh_login,
    start_login,
    submit_login_verify_code,
    unbind_agent,
    update_bot,
    web_send,
)

router = APIRouter(prefix="/api/v1/users/wechat-bots", tags=["user-platform-wechat-bots"])


class StartLoginReq(BaseModel):
    name: str = ""


class VerifyCodeReq(BaseModel):
    code: str


class UpdateBotReq(BaseModel):
    name: str | None = None
    agent_id: int | None = None
    enabled: bool | None = None


class SendToBotReq(BaseModel):
    text: str
    """可选：指定历史对端；缺省发给该 Bot 最近聊过的对端。"""
    peer_id: str = ""


class BindAgentReq(BaseModel):
    agent_id: int


class CreateConversationReq(BaseModel):
    agent_id: int | None = None
    title: str = ""


class ActivateConversationReq(BaseModel):
    conv_row_id: str


class WebSendReq(BaseModel):
    text: str


@router.get("")
async def list_wechat_bots(user: User = Depends(get_current_user)) -> dict:
    return {"bots": await list_bots(str(user.id))}


@router.post("/login")
async def start_wechat_bot_login(body: StartLoginReq, user: User = Depends(get_current_user)) -> dict:
    return await start_login(str(user.id), body.name)


@router.get("/login/{login_id}")
async def get_wechat_bot_login(login_id: str, user: User = Depends(get_current_user)) -> dict:
    return await get_login(str(user.id), login_id)


@router.post("/login/{login_id}/verify")
async def verify_wechat_bot_login(
    login_id: str, body: VerifyCodeReq, user: User = Depends(get_current_user)
) -> dict:
    return await submit_login_verify_code(str(user.id), login_id, body.code)


@router.post("/login/{login_id}/refresh")
async def refresh_wechat_bot_login(login_id: str, user: User = Depends(get_current_user)) -> dict:
    return await refresh_login(str(user.id), login_id)


@router.delete("/login/{login_id}")
async def cancel_wechat_bot_login(login_id: str, user: User = Depends(get_current_user)) -> dict:
    await cancel_login(str(user.id), login_id)
    return {"ok": True}


@router.patch("/{bot_id}")
async def update_wechat_bot(bot_id: str, body: UpdateBotReq, user: User = Depends(get_current_user)) -> dict:
    return await update_bot(
        str(user.id), bot_id, name=body.name, agent_id=body.agent_id, enabled=body.enabled
    )


@router.post("/{bot_id}/relogin")
async def relogin_wechat_bot(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    """为既有 bot 换票（token 失效后重新扫码，保留名称/绑定与会话映射）。"""
    from .wechat_bot_service import _get_owned_bot

    bot = await _get_owned_bot(str(user.id), bot_id)
    snapshot = await start_login(str(user.id), bot.name, target_bot_id=str(bot.id))
    return snapshot


@router.delete("/{bot_id}")
async def delete_wechat_bot(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    await delete_bot(str(user.id), bot_id)
    return {"ok": True}


@router.post("/{bot_id}/send")
async def send_to_wechat_bot(
    bot_id: str, body: SendToBotReq, user: User = Depends(get_current_user)
) -> dict:
    """主动给该 Bot 的微信对端发一条文本（通知/推送场景；不等用户先说话）。"""
    from .wechat_bot_service import send_to_bot

    return await send_to_bot(str(user.id), bot_id, text=body.text, peer_id=body.peer_id)


# ==================== 智能体绑定 ====================


@router.get("/{bot_id}/agents")
async def list_wechat_bot_agents(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    """该 bot 绑定的全部智能体。"""
    agent_ids = await list_bound_agents(str(user.id), bot_id)
    return {"agent_ids": agent_ids}


@router.post("/{bot_id}/agents")
async def bind_wechat_bot_agent(
    bot_id: str, body: BindAgentReq, user: User = Depends(get_current_user)
) -> dict:
    """绑定一个智能体（首个自动成为当前生效）。"""
    return bot_to_dict(await bind_agent(str(user.id), bot_id, body.agent_id))


@router.delete("/{bot_id}/agents/{agent_id}")
async def unbind_wechat_bot_agent(
    bot_id: str, agent_id: int, user: User = Depends(get_current_user)
) -> dict:
    """解绑智能体（其会话一并删除；若它是当前生效则切到剩余的任一个）。"""
    return bot_to_dict(await unbind_agent(str(user.id), bot_id, agent_id))


# ==================== 会话管理 ====================


@router.get("/{bot_id}/conversations")
async def list_wechat_bot_conversations(
    bot_id: str, user: User = Depends(get_current_user)
) -> dict:
    """bot 的会话列表（含智能体名 + 是否当前）。"""
    return {"conversations": await list_conversations(str(user.id), bot_id)}


@router.post("/{bot_id}/conversations")
async def create_wechat_bot_conversation(
    bot_id: str, body: CreateConversationReq, user: User = Depends(get_current_user)
) -> dict:
    """新建会话并设为当前。缺省挂在当前生效智能体下。"""
    return await create_conversation(str(user.id), bot_id, agent_id=body.agent_id, title=body.title)


@router.post("/{bot_id}/conversations/activate")
async def activate_wechat_bot_conversation(
    bot_id: str, body: ActivateConversationReq, user: User = Depends(get_current_user)
) -> dict:
    """切换当前会话（同时把当前生效智能体切到该会话所属）。"""
    return await activate_conversation(str(user.id), bot_id, body.conv_row_id)


@router.delete("/{bot_id}/conversations/{conv_row_id}")
async def delete_wechat_bot_conversation(
    bot_id: str, conv_row_id: str, user: User = Depends(get_current_user)
) -> dict:
    return await delete_conversation(str(user.id), bot_id, conv_row_id)


@router.post("/{bot_id}/conversations/{conv_row_id}/send")
async def web_send_to_conversation(
    bot_id: str, conv_row_id: str, body: WebSendReq, user: User = Depends(get_current_user)
) -> dict:
    """从网页往指定会话发一条消息（跑一轮 agent，回复进会话历史，不发微信）。"""
    return await web_send(str(user.id), bot_id, conv_row_id, body.text)
