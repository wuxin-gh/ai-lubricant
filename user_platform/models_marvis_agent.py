"""Marvis 执行器（``mc_marvis_agents``）——agent 与平台 WS 连接的账户账本。

一个 agent = 一台装有 Marvis 客户端的机器上的常驻小程序（``marvis-agent``），
它主动连平台的 llm WS，接受「起停客户端 / 截图二维码 / 提取凭据 / 聊天出站」任务。

**一 agent 一账号**（设备指纹硬约束，见 docs/marvis-agent-ws-contract.md §7）：
上游按 ``guid ↔ uskey ↔ 会话`` 三元配对校验，同一账号换设备登录会踢掉旧票。
所以一个 agent 机器同一时刻只绑定一个 Marvis 账号，``bound_account_id`` 唯一。

与节点（``mc_ac_nodes``）的关系：节点只负责安装/升级/守护本 agent 进程，
不参与任何 Marvis 业务（见 docs/marvis-node-install-contract.md）。两者解耦：
节点离线不影响已运行的 agent，agent 离线不影响节点其它能力。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class MarvisAgent(Model):
    """一台 Marvis 执行器机器的注册记录。"""

    id = fields.UUIDField(pk=True)
    # 平台展示名（默认取机器 hostname）
    name = fields.CharField(max_length=128, default="")
    # 长期连接 token 的哈希（明文只在注册下发那一刻存在于 WS 帧里，绝不落库）
    token_hash = fields.CharField(max_length=128, default="", db_index=True)
    # 首次注册用的注册码哈希 + 过期时间（单次有效，用后清空）
    register_code_hash = fields.CharField(max_length=128, default="")
    register_expires_at = fields.BigIntField(default=0)
    # 关联节点（用于安装/升级；可为空——可装在任何机器）
    node_id = fields.CharField(max_length=64, default="", db_index=True)
    # windows | macos
    platform = fields.CharField(max_length=16, default="windows")
    # agent 自报版本
    version = fields.CharField(max_length=32, default="")
    # 机器摘要（hostname/os/client_version/client_installed...）
    machine = fields.TextField(default="{}")
    # 在线状态：online | offline | upgrade_required | revoked
    status = fields.CharField(max_length=24, default="offline", db_index=True)
    # 绑定账号（一 agent 一账号；空串=未绑定）
    bound_account_id = fields.BigIntField(null=True)
    last_heartbeat = fields.BigIntField(default=0)
    created_at = fields.BigIntField(default=0)
    updated_at = fields.BigIntField(default=0)

    class Meta:
        table = "mc_marvis_agents"
        indexes = [("status",), ("bound_account_id",)]
