"""Bot 通道注册表：kind → 通道单例。

使用方（框架 / 路由 / 通知中心）只通过这里拿通道，不 import 具体通道模块，
保证「新增通道 = 实现三件事 + register 一行」。
"""
from __future__ import annotations

from fastapi import HTTPException

from .base import BotChannel

_REGISTRY: dict[str, BotChannel] = {}


def register(channel: BotChannel) -> None:
    if not channel.kind:
        raise ValueError("bot channel must declare kind")
    _REGISTRY[channel.kind] = channel


def get(kind: str) -> BotChannel:
    channel = _REGISTRY.get(str(kind or ""))
    if channel is None:
        raise HTTPException(status_code=400, detail=f"未知的 Bot 类型：{kind}")
    return channel


def find(kind: str) -> BotChannel | None:
    return _REGISTRY.get(str(kind or ""))


def all_channels() -> list[BotChannel]:
    return list(_REGISTRY.values())
