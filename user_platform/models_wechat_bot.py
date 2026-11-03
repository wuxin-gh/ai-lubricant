"""微信 iLink bot 用户资源（``mc_*`` 表 only）。

一个 bot = 平台用户账号下挂的一个微信通讯入口：扫码（iLink ``get_bot_qrcode``）
接入，``bot_token`` 用平台级 AESGCM 封存（复用 ``studio_deploy.seal_token``），
绑定一个 agent 后由 ``wechat_bot_service`` 的 monitor 长轮询收消息并转发进该
agent 的会话。归属隔离由服务层的 ``owner_id`` 保证。

与「渠道/供应商账号」（provider_accounts，LLM 上游号池）无关：这里是用户资源，
对应 CDP 浏览器 / 邮箱 / 设备同级。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class WechatBot(Model):
    """一个已扫码接入的微信 bot。"""

    id = fields.UUIDField(pk=True)
    owner_id = fields.UUIDField(db_index=True)
    name = fields.CharField(max_length=64, default="微信 Bot")

    # 微信 iLink 侧身份
    ilink_bot_id = fields.CharField(max_length=128, default="", db_index=True)
    ilink_user_id = fields.CharField(max_length=128, default="")  # 扫码人（微信侧用户 ID）
    bot_token = fields.TextField(default="")  # AESGCM 封存，open_token 解出
    base_url = fields.CharField(max_length=255, default="https://ilinkai.weixin.qq.com")

    # 绑定与运行
    agent_id = fields.BigIntField(null=True)  # 当前生效的智能体（必须在绑定列表里）
    active_conversation_id = fields.CharField(max_length=64, default="")  # 当前接收消息的会话
    enabled = fields.BooleanField(default=True)
    status = fields.CharField(max_length=32, default="active")  # active|expired
    status_info = fields.TextField(default="")

    # 收流游标 + 回复所需的会话上下文
    cursor = fields.TextField(default="")  # get_updates_buf
    peer_id = fields.CharField(max_length=128, default="")  # 最近一个对端
    context_token = fields.TextField(default="")  # 该对端的 context_token

    last_active_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wechat_bots"


class WechatBotAgent(Model):
    """bot × 智能体 绑定（多对多）。一个 bot 可绑多个智能体，``WechatBot.agent_id``
    指向其中当前生效的一个。"""

    id = fields.UUIDField(pk=True)
    bot_id = fields.UUIDField(db_index=True)
    agent_id = fields.BigIntField(db_index=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_wechat_bot_agents"


class WechatBotConversation(Model):
    """bot 的会话（一个会话 = 绑定在某个智能体上的一个 agent 会话）。

    一个 bot 可建多个会话；``WechatBot.active_conversation_id`` 指向当前接收
    微信消息的那一个。``agent_id`` 记录该会话归属的智能体——切换当前智能体后
    旧会话保留，可随时切回。
    """

    id = fields.UUIDField(pk=True)
    bot_id = fields.UUIDField(db_index=True)
    agent_id = fields.BigIntField(null=True)
    peer_id = fields.CharField(max_length=128, default="")
    conversation_id = fields.CharField(max_length=64, db_index=True)
    title = fields.CharField(max_length=128, default="")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_wechat_bot_conversations"