"""统一 Bot 资源（``mc_bots`` 三表）。

一个 bot = 平台用户账号下挂的一个 IM 通讯入口（微信 / 飞书 / 未来其它通道）。
通道差异全部收进 ``credentials`` / ``state`` 两个 JSON 列，由通道适配器
（``user_platform/bots/channels/*``）自己解释；框架层（``bots/framework.py``）
只认识这些通用列。

与「渠道/供应商账号」（provider_accounts，LLM 上游号池）无关：这里是用户资源，
对应 CDP 浏览器 / 邮箱 / 设备同级。归属隔离由框架的 ``owner_id`` 过滤保证。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class Bot(Model):
    """一个已接入的 Bot（任意通道）。"""

    id = fields.UUIDField(pk=True)
    owner_id = fields.UUIDField(db_index=True)
    kind = fields.CharField(max_length=32, default="wechat", db_index=True)
    name = fields.CharField(max_length=64, default="Bot")
    # 通道侧稳定身份（微信 ilink_user_id / 飞书 app_id），用于去重与同身份收口。
    external_id = fields.CharField(max_length=128, default="", db_index=True)

    # 通道私有，整段 ``seal_token(JSON)``；框架不解释内容。
    credentials = fields.TextField(default="")
    # 通道私有运行时状态（明文 JSON：微信 cursor/context_token 等）。
    state = fields.TextField(default="")

    # 框架级通用字段
    purpose_prompt = fields.TextField(default="")  # Bot 级专属用途提示词
    agent_id = fields.BigIntField(null=True)  # 当前生效智能体（须在绑定集合里）
    active_conversation_id = fields.CharField(max_length=64, default="")  # 网页侧当前会话
    enabled = fields.BooleanField(default=True)
    status = fields.CharField(max_length=32, default="active")  # active|invalid|expired
    status_info = fields.TextField(default="")
    peer_id = fields.CharField(max_length=128, default="")  # 最近一个对端（通知/主动发送）

    last_active_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_bots"


class BotAgent(Model):
    """bot × 智能体 绑定（多对多）。``Bot.agent_id`` 指向其中当前生效的一个。"""

    id = fields.UUIDField(pk=True)
    bot_id = fields.UUIDField(db_index=True)
    agent_id = fields.BigIntField(db_index=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_bot_agents"


class BotConversation(Model):
    """bot 的会话映射行（= 某个 agent 会话）。

    会话隔离键 = ``(bot_id, peer_id, agent_id)``：每个对端/群一条独立线程；
    ``Bot.active_conversation_id`` 只服务网页侧展示/发送，入站路由按 peer 定位。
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
        table = "mc_bot_conversations"
