"""Bot 通道包：注册全部通道适配器（新增通道在此 register 一行）。"""
from __future__ import annotations

from .registry import all_channels, find, get, register


def _register_builtin() -> None:
    from .channels.wechat import CHANNEL as wechat_channel
    from .channels.feishu import CHANNEL as feishu_channel
    from .channels.wechat_a11y import CHANNEL as wechat_a11y_channel

    register(wechat_channel)
    register(feishu_channel)
    register(wechat_a11y_channel)


_register_builtin()
