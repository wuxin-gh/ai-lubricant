# -*- coding: utf-8 -*-
"""版本闸的纯函数测试（不依赖 app/DB）。"""
from __future__ import annotations

from user_platform.marvis_agent_version import (
    DEFAULT_MIN_VERSION,
    min_agent_version,
    too_old,
    version_tuple,
)


def test_version_tuple_forms():
    assert version_tuple("1.1.0") == (1, 1, 0)
    assert version_tuple("v1.2") == (1, 2)
    assert version_tuple("1.10.3") == (1, 10, 3)
    assert version_tuple("1.1.0-beta.2") == (1, 1, 0)
    assert version_tuple("") == ()
    assert version_tuple("abc") == ()


def test_too_old_default_floor():
    assert DEFAULT_MIN_VERSION == "1.1.0"
    assert too_old("") is True
    assert too_old("1.0.0") is True
    assert too_old("1.0.9") is True
    assert too_old("1.1.0") is False
    assert too_old("1.1.1") is False
    assert too_old("2.0.0") is False
    # 段数少的按 0 补齐：1.1 与 1.1.0 等价
    assert too_old("1.1") is False


def test_too_old_numeric_not_lexical():
    # 字符串比较会判错：1.10.0 < 1.9.0；数字比较应判新
    assert too_old("1.10.0", "1.9.0") is False
    assert too_old("1.9.0", "1.10.0") is True


def test_min_version_env_override(monkeypatch):
    monkeypatch.setenv("MARVIS_AGENT_MIN_VERSION", "1.2.0")
    assert min_agent_version() == "1.2.0"
    assert too_old("1.1.9") is True
    assert too_old("1.2.0") is False
