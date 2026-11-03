"""`CustomProvider._channel_get` 读自定义渠道配置键的契约。

背景（2026-11-02 实测 bug）：spec 注册的渠道级变量（deploy_region / gateway_base_url 这类
国内站·国际站开关）只存在于渠道**原始配置**里，不在 ChannelState 的固定字段上。
Channel.__getattr__ 对未知键抛 AttributeError，旧实现直接 getattr → 恒返回 default，
自定义变量全线静默失效（duanyan / commandcode 已经踩了这个坑）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from channel import Channel
from providers.custom import CustomProvider


def _provider_with_channel(raw: dict) -> CustomProvider:
    p = CustomProvider.__new__(CustomProvider)
    p._channel = Channel("cfg-test", raw)
    return p


def test_channel_get_reads_fixed_state_field():
    """固定字段（base_url 等）照旧走属性路径。"""
    p = _provider_with_channel({"base_url": "https://gw.example/v2"})
    assert p._channel_get("base_url", "") == "https://gw.example/v2"


def test_channel_get_reads_arbitrary_custom_key_from_raw():
    """自定义键不在 ChannelState 上，必须回落原始配置读得到。"""
    p = _provider_with_channel({"base_url": "https://gw.example/v2", "deploy_region": "cn"})
    assert p._channel_get("deploy_region", "intl") == "cn", \
        "自定义渠道变量读不到 → 配置变量功能整体失效"


def test_channel_get_falls_back_to_default_for_absent_key():
    p = _provider_with_channel({"base_url": "https://gw.example/v2"})
    assert p._channel_get("nope", "fallback") == "fallback"


def test_channel_get_without_channel_returns_default():
    p = CustomProvider.__new__(CustomProvider)
    p._channel = None
    assert p._channel_get("deploy_region", "intl") == "intl"


def test_channel_get_tolerates_stub_object_without_get():
    """测试桩对象（只有属性、没有 Channel.get）不应炸。"""
    class Stub:
        base_url = "https://stub"

    p = CustomProvider.__new__(CustomProvider)
    p._channel = Stub()
    assert p._channel_get("base_url", "") == "https://stub"
    assert p._channel_get("deploy_region", "intl") == "intl"
