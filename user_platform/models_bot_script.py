"""Bot 无障碍脚本部署表（``mc_bot_script_deployments``）。

一行 = 一个脚本在**一台设备**上的部署记录。脚本实体（代码/manifest）随行
存放：系统脚本走 ``user_platform/bot_scripts/`` 文件（code_b64 留空、部署时
现读），自定义脚本把代码 base64 存在 ``code_b64``。

desired/actual 两轴与设备侧脚本运行时（device-control App P0）对齐：
- ``desired_state``：服务端权威意图（running/stopped），由对账循环落地；
- ``actual_state``：最近一次 ``script_status`` 观测（running/crashed/…），
  设备离线时保留上次观测值。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class BotScriptDeployment(Model):
    """脚本 × 设备的部署记录（main = Bot 主脚本；addon = 设备附加脚本）。"""

    id = fields.UUIDField(pk=True)
    owner_id = fields.UUIDField(db_index=True)
    # Bot 主脚本才有 bot_id；设备卡片里手工加的附加脚本为 None（纯本地）。
    bot_id = fields.UUIDField(null=True, db_index=True)
    device_resource_id = fields.IntField(db_index=True)
    script_id = fields.CharField(max_length=64, db_index=True)
    name = fields.CharField(max_length=128, default="")
    role = fields.CharField(max_length=16, default="addon")  # main | addon
    source = fields.CharField(max_length=16, default="system")  # system | custom
    version = fields.IntField(default=1)
    # 系统脚本为空（部署时读文件）；自定义脚本必填。manifest 为明文 JSON 文本
    # （不含凭据，凭据走 args_json）。
    code_b64 = fields.TextField(default="")
    manifest_json = fields.TextField(default="{}")
    # 启动参数（含 bot token 等敏感值），整段 seal_token 封存。
    args_json = fields.TextField(default="")
    desired_state = fields.CharField(max_length=16, default="stopped")
    actual_state = fields.CharField(max_length=32, default="")
    last_error = fields.TextField(default="")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_bot_script_deployments"
        unique_together = (("device_resource_id", "script_id"),)
