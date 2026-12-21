"""marvis-exec（新执行器）的注册记录。

与旧的 MarvisAgent 表完全独立。

身份模型（2026-12-08 加密钥）：
  * 「添加执行器」生成 exec_id + secret 两串，节点 config 时两个都写；
  * 连接时校验 id+secret（secret 只以哈希落库），只有 id 连不上；
  * 吊销后 id 与 secret 同时失效。
"""
from __future__ import annotations

import secrets

from tortoise import fields
from tortoise.models import Model


def new_exec_id() -> str:
    return secrets.token_hex(16)


def new_secret() -> str:
    return "mxs_" + secrets.token_urlsafe(24)


def hash_secret(secret: str) -> str:
    import hashlib
    return hashlib.sha256(secret.encode()).hexdigest()


class MarvisExec(Model):
    # 主键；连接时必须同时给出 secret
    id = fields.CharField(max_length=64, pk=True)
    # 密钥哈希（sha256）；空 = 未设置（老记录），连接会被拒
    secret_hash = fields.CharField(max_length=128, default="")
    name = fields.CharField(max_length=128, default="")
    platform = fields.CharField(max_length=16, default="")
    version = fields.CharField(max_length=32, default="")
    machine = fields.TextField(default="{}")
    # online | offline | revoked
    status = fields.CharField(max_length=24, default="offline", db_index=True)
    bound_account_id = fields.BigIntField(null=True)
    last_heartbeat = fields.BigIntField(default=0)
    created_at = fields.BigIntField(default=0)
    updated_at = fields.BigIntField(default=0)
