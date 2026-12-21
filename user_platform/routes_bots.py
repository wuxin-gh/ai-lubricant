"""统一 Bot 路由（``/api/v1/users/bots``）。

使用方（前端 Bot 页 / 通知中心 / 其它调用方）只和这一组接口说话：

* 通用面：列表 / 表单接入 / 改名启停 / 用途提示词 / 绑定智能体 / 会话 / 主动发送
  / 重新校验 —— 按 kind 分发到统一框架（``user_platform/bots/framework.py``）；
* 通道专属接入流程（微信扫码登录流）挂同一前缀下，因为"怎么接入"是通道自己的
  方式，只有添加 Bot 那一步用户才选类型。

owner 隔离由框架按 ``owner_id`` 保证，鉴权走标准 ``get_current_user``。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from pydantic import BaseModel

from .bots import framework
from .bots.base import BotNoPeer, BotNotReady, BotSendError, BotTokenInvalid
from .deps import get_current_user
from .models import User

router = APIRouter(prefix="/api/v1/users/bots", tags=["user-platform-bots"])


class CreateBotReq(BaseModel):
    kind: str
    mode: str = "app"  # 飞书：app | webhook
    name: str = ""
    app_id: str = ""
    app_secret: str = ""
    webhook_url: str = ""
    webhook_secret: str = ""
    purpose_prompt: str = ""
    # 微信 · 无障碍（wechat_a11y）：接入设备 + 参数（群列表等，通道自定义）
    device_resource_id: int | None = None
    params: dict = {}


class UpdateBotReq(BaseModel):
    name: str | None = None
    agent_id: int | None = None
    enabled: bool | None = None
    purpose_prompt: str | None = None
    # 通道私有编辑（a11y：监听群/触发方式/群内显示名/换绑定设备）；框架按 kind
    # 路由到 channel.apply_edit，不支持的通道返回 400。
    params: dict | None = None
    device_resource_id: int | None = None


class SendToBotReq(BaseModel):
    text: str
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


class StartWechatLoginReq(BaseModel):
    name: str = ""


class VerifyCodeReq(BaseModel):
    code: str


# ==================== 元数据 ====================


@router.get("/kinds")
async def list_bot_kinds(user: User = Depends(get_current_user)) -> dict:
    """注册表快照：前端「添加 Bot」选择器 / 通知中心的动态类型列表。"""
    return {"kinds": framework.kinds()}


# ==================== 微信扫码接入（通道专属流程，先于 /{bot_id} 注册） ====================


@router.post("/wechat/login")
async def start_wechat_login(body: StartWechatLoginReq, user: User = Depends(get_current_user)) -> dict:
    from .bots.channels import wechat as wechat_channel

    return await wechat_channel.start_login(str(user.id), body.name)


@router.get("/wechat/login/{login_id}")
async def get_wechat_login(login_id: str, user: User = Depends(get_current_user)) -> dict:
    from .bots.channels import wechat as wechat_channel

    return await wechat_channel.get_login(str(user.id), login_id)


@router.post("/wechat/login/{login_id}/verify")
async def verify_wechat_login(
    login_id: str, body: VerifyCodeReq, user: User = Depends(get_current_user)
) -> dict:
    from .bots.channels import wechat as wechat_channel

    return await wechat_channel.submit_login_verify_code(str(user.id), login_id, body.code)


@router.post("/wechat/login/{login_id}/refresh")
async def refresh_wechat_login(login_id: str, user: User = Depends(get_current_user)) -> dict:
    from .bots.channels import wechat as wechat_channel

    return await wechat_channel.refresh_login(str(user.id), login_id)


@router.delete("/wechat/login/{login_id}")
async def cancel_wechat_login(login_id: str, user: User = Depends(get_current_user)) -> dict:
    from .bots.channels import wechat as wechat_channel

    await wechat_channel.cancel_login(str(user.id), login_id)
    return {"ok": True}


@router.post("/wechat/{bot_id}/relogin")
async def relogin_wechat_bot(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    """为既有微信 Bot 换票（token 失效后重新扫码，保留名称/绑定与会话）。"""
    from .bots.channels import wechat as wechat_channel

    bot = await framework.get_owned_bot(str(user.id), bot_id)
    if bot.kind != "wechat":
        raise HTTPException(status_code=400, detail="该 Bot 不是微信类型")
    return await wechat_channel.start_login(str(user.id), bot.name, target_bot_id=str(bot.id))


@router.websocket("/wechat_a11y/link")
async def wechat_a11y_link(websocket: WebSocket, token: str = ""):
    """无障碍脚本长连端点（query 带 bot token；通道专属，须先于 /{bot_id} 注册）。

    帧协议见 ``bots/channels/wechat_a11y.handle_link_ws`` docstring。
    """
    from .bots.channels import wechat_a11y as a11y_channel

    await a11y_channel.handle_link_ws(websocket, token)


# ==================== 通用面 ====================


@router.get("")
async def list_bots(user: User = Depends(get_current_user)) -> dict:
    return {"bots": await framework.list_bots(str(user.id))}


@router.post("")
async def create_bot(body: CreateBotReq, user: User = Depends(get_current_user)) -> dict:
    payload = body.model_dump()
    return await framework.create_bot(str(user.id), body.kind, payload)


@router.patch("/{bot_id}")
async def update_bot(bot_id: str, body: UpdateBotReq, user: User = Depends(get_current_user)) -> dict:
    wants_params_edit = body.params is not None or body.device_resource_id is not None
    return await framework.update_bot(
        str(user.id),
        bot_id,
        name=body.name,
        agent_id=body.agent_id,
        enabled=body.enabled,
        purpose_prompt=body.purpose_prompt,
        params=body.params,
        device_resource_id=body.device_resource_id,
        wants_params_edit=wants_params_edit,
    )


@router.post("/{bot_id}/revalidate")
async def revalidate_bot(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    return await framework.revalidate_bot(str(user.id), bot_id)


@router.delete("/{bot_id}")
async def delete_bot(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    await framework.delete_bot(str(user.id), bot_id)
    return {"ok": True}


@router.post("/{bot_id}/send")
async def send_to_bot(bot_id: str, body: SendToBotReq, user: User = Depends(get_current_user)) -> dict:
    """主动给该 Bot 的对端发一条文本（通知/推送场景；不等用户先说话）。"""
    try:
        return await framework.send_to_bot(str(user.id), bot_id, text=body.text, peer_id=body.peer_id)
    except BotNoPeer as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "该 Bot 还没有聊过天的对端") from exc
    except BotTokenInvalid as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "凭据已失效，请重新接入") from exc
    except BotNotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "Bot 未就绪，请重新接入") from exc
    except BotSendError as exc:
        raise HTTPException(status_code=502, detail=str(exc) or "发送失败") from exc


# ==================== 智能体绑定 ====================


@router.get("/{bot_id}/agents")
async def list_bot_agents(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    return {"agent_ids": await framework.list_bound_agents(str(user.id), bot_id)}


@router.post("/{bot_id}/agents")
async def bind_bot_agent(bot_id: str, body: BindAgentReq, user: User = Depends(get_current_user)) -> dict:
    return await framework.bind_agent(str(user.id), bot_id, body.agent_id)


@router.delete("/{bot_id}/agents/{agent_id}")
async def unbind_bot_agent(bot_id: str, agent_id: int, user: User = Depends(get_current_user)) -> dict:
    return await framework.unbind_agent(str(user.id), bot_id, agent_id)


# ==================== 会话管理 ====================


@router.get("/{bot_id}/conversations")
async def list_bot_conversations(bot_id: str, user: User = Depends(get_current_user)) -> dict:
    return {"conversations": await framework.list_conversations(str(user.id), bot_id)}


@router.post("/{bot_id}/conversations")
async def create_bot_conversation(
    bot_id: str, body: CreateConversationReq, user: User = Depends(get_current_user)
) -> dict:
    return await framework.create_conversation(
        str(user.id), bot_id, agent_id=body.agent_id, title=body.title
    )


@router.post("/{bot_id}/conversations/activate")
async def activate_bot_conversation(
    bot_id: str, body: ActivateConversationReq, user: User = Depends(get_current_user)
) -> dict:
    return await framework.activate_conversation(str(user.id), bot_id, body.conv_row_id)


@router.delete("/{bot_id}/conversations/{conv_row_id}")
async def delete_bot_conversation(
    bot_id: str, conv_row_id: str, user: User = Depends(get_current_user)
) -> dict:
    return await framework.delete_conversation(str(user.id), bot_id, conv_row_id)


@router.post("/{bot_id}/conversations/{conv_row_id}/send")
async def web_send_to_conversation(
    bot_id: str, conv_row_id: str, body: WebSendReq, user: User = Depends(get_current_user)
) -> dict:
    """从网页往指定会话发一条消息（跑一轮 agent，回复进会话历史，不出站）。"""
    return await framework.web_send(str(user.id), bot_id, conv_row_id, body.text)
