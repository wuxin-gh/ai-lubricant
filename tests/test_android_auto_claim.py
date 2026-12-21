"""Android 自动认领循环的候选选择纯函数（无 PG / 无 Redis）。"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from user_platform import device_auto_claim as dac  # noqa: E402


def _node(node_id, **over):
    base = {
        "node_id": node_id,
        "online": True,
        "role": "execution",
        "manager_node_id": "",
        "capabilities": {},
    }
    base.update(over)
    return base


def _inv(*devs):
    return {"devices": list(devs)}


# ── Android 设备候选 ─────────────────────────────────────────────────────────


def test_android_candidates_present_unclaimed_installed_only():
    inv = _inv(
        {"serial": "S-new", "present": True, "claimed": False, "apk_installed": True},
        {"serial": "S-claimed", "present": True, "claimed": True, "apk_installed": True},
        {"serial": "S-unplugged", "present": False, "claimed": False, "apk_installed": True},
        # 还在装 APK 的设备不进候选（等它装完自然进下一轮候选）。
        {"serial": "S-installing", "present": True, "claimed": False, "apk_installed": False},
    )
    got = [d["serial"] for d in dac.android_candidates(inv, set(), set())]
    assert got == ["S-new"]


def test_android_candidates_skip_known_rows_and_cooldowns():
    inv = _inv({"serial": "S-new", "present": True, "claimed": False, "apk_installed": True})
    assert dac.android_candidates(inv, {"S-new"}, set()) == []
    assert dac.android_candidates(inv, set(), {"S-new"}) == []


def test_android_candidates_skip_claimed_orphans():
    """claimed 但服务端无行 = 孤儿：跳过（走手动修复）。"""
    inv = _inv({"serial": "S-orphan", "present": True, "claimed": True, "apk_installed": True})
    assert dac.android_candidates(inv, set(), set()) == []


# ── 配置闸 ───────────────────────────────────────────────────────────────────


def test_auto_claim_enabled_reads_settings(monkeypatch):
    import user_platform.config as cfg

    monkeypatch.setattr(cfg, "settings", SimpleNamespace(device_auto_claim_enabled=False))
    assert dac.auto_claim_enabled() is False
    monkeypatch.setattr(cfg, "settings", SimpleNamespace(device_auto_claim_enabled=True))
    assert dac.auto_claim_enabled() is True
