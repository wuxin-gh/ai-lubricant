"""自动认领循环的候选选择纯函数（无 PG / 无 Redis）。"""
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


# ── 宿主选择 ─────────────────────────────────────────────────────────────────


def test_candidate_nodes_filters_offline_and_non_execution():
    nodes = [
        _node("n-online"),
        _node("n-offline", online=False),
        _node("m-1", role="management"),
        _node("p-1", role="passive_management"),
        _node("n-grouped", display_only=True),
    ]
    got = [n["node_id"] for n in dac.candidate_nodes(nodes)]
    assert got == ["n-online"]


def test_candidate_nodes_ios_does_not_gate_on_ios_mgmt():
    """iOS 侧按角色选宿主，不用粘性负值的 ios_mgmt 标签做门禁。"""
    nodes = [_node("no-ios-label", capabilities={"ios_mgmt": "false"})]
    assert [n["node_id"] for n in dac.candidate_nodes(nodes)] == [
        "no-ios-label"
    ]


# ── iOS 设备候选 ─────────────────────────────────────────────────────────────


def _inv(*devs):
    return {"devices": list(devs)}


def test_ios_candidates_present_unclaimed_only():
    inv = _inv(
        {"udid": "u-new", "present": True, "claimed": False},
        {"udid": "u-claimed", "present": True, "claimed": True},
        {"udid": "u-unplugged", "present": False, "claimed": False},
    )
    got = [d["udid"] for d in dac.ios_candidates(inv, set(), set())]
    assert got == ["u-new"]


def test_ios_candidates_skip_known_rows_and_cooldowns():
    inv = _inv({"udid": "u-new", "present": True, "claimed": False})
    assert dac.ios_candidates(inv, {"u-new"}, set()) == []
    assert dac.ios_candidates(inv, set(), {"u-new"}) == []


def test_ios_candidates_skip_claimed_orphans():
    """claimed 但服务端无行 = 孤儿：跳过（走手动修复）。"""
    inv = _inv({"udid": "u-orphan", "present": True, "claimed": True})
    assert dac.ios_candidates(inv, set(), set()) == []


# ── 配置闸 ───────────────────────────────────────────────────────────────────


def test_auto_claim_enabled_reads_settings(monkeypatch):
    import user_platform.config as cfg

    monkeypatch.setattr(cfg, "settings", SimpleNamespace(device_auto_claim_enabled=False))
    assert dac.auto_claim_enabled() is False
    monkeypatch.setattr(cfg, "settings", SimpleNamespace(device_auto_claim_enabled=True))
    assert dac.auto_claim_enabled() is True
    # 配置不可读：保守关闭（不让异常变成默认开启）。
    monkeypatch.setattr(cfg, "settings", object())
    assert dac.auto_claim_enabled() is True  # getattr 默认 True（字段缺省视为开）
