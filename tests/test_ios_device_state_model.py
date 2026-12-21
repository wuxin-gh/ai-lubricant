"""iOS 统一状态字段（phase/renewal/failed_reason）单测。

覆盖 2026-11 统一状态模型改造（旧 5 态 init_state 已删除）：
- wda_state → phase（deploying / failed / 其余 idle）
- wda_state → renewal（due / expired / 其余 none）
- EXPIRED 不再归成任何初始化态：online 保持真实值、renewal=expired、
  control_ready 由 device-control WS 实时快照决定（不在落库字段里）。
"""
from __future__ import annotations

from user_platform.ios_device_reconcile import (
    apply_inventory_to_ios_block,
    phase_from_wda_state,
    renewal_from_wda_state,
)


def test_phase_mapping():
    """proto 全名与短名都要吃：只有 PREPARING→deploying、FAILED→failed。"""
    cases = {
        "PREPARING": "deploying",
        "IOS_WDA_STATE_PREPARING": "deploying",
        # 到期不是部署中也不是失败：phase 保持 idle，续签走 renewal 字段
        "INSTALLED": "idle",
        "READY": "idle",
        "RENEWAL_DUE": "idle",
        "IOS_WDA_STATE_EXPIRED": "idle",
        "IOS_WDA_STATE_FAILED": "failed",
        "FAILED": "failed",
        # 未知/空 → idle（宁可显示正常态，也不要显示一个假异常）
        "UNSPECIFIED": "idle",
        "IOS_WDA_STATE_MISSING": "idle",
        "": "idle",
        None: "idle",
        "something_new": "idle",
    }
    for raw, want in cases.items():
        got = phase_from_wda_state(raw)
        assert got == want, f"{raw}: phase={got}, want {want}"


def test_renewal_mapping():
    """renewal_due → due、expired → expired，其余恒 none。"""
    cases = {
        "RENEWAL_DUE": "due",
        "IOS_WDA_STATE_RENEWAL_DUE": "due",
        "EXPIRED": "expired",
        "IOS_WDA_STATE_EXPIRED": "expired",
        "INSTALLED": "none",
        "READY": "none",
        "PREPARING": "none",
        "": "none",
        None: "none",
    }
    for raw, want in cases.items():
        got = renewal_from_wda_state(raw)
        assert got == want, f"{raw}: renewal={got}, want {want}"


def test_expired_keeps_online_and_renewal_not_failed():
    """EXPIRED 核心不变式：不归成部署/失败，只落 renewal=expired 角标。"""
    assert phase_from_wda_state("EXPIRED") == "idle"
    assert renewal_from_wda_state("EXPIRED") == "expired"
    # 对照：真的部署失败才是 failed
    assert phase_from_wda_state("FAILED") == "failed"
    assert renewal_from_wda_state("FAILED") == "none"


def test_apply_inventory_writes_phase_renewal_and_strips_legacy():
    """apply_inventory 一次算好 phase/failed_reason/renewal，且清掉旧 5 态字段。"""
    entry = {
        "wda_state": "IOS_WDA_STATE_INSTALLED",
        "present": True,
        "profile_expires_at": "2026-11-01T00:00:00Z",
        "last_error": "runner control check: timeout",
    }
    block = apply_inventory_to_ios_block(
        {"init_state": "installed", "control_ready": False, "renewal_due": False}, entry,
    )
    assert block["phase"] == "idle"
    assert block["failed_reason"] is None
    assert block["renewal"] == "none"
    # 旧字段不再对外：存量行的落库值也被剥掉
    assert "init_state" not in block
    assert "control_ready" not in block
    assert "renewal_due" not in block
    # INSTALLED 保留 last_error（控制未验活的原因），但不代表设备坏
    assert block["last_error"] == "runner control check: timeout"


def test_apply_inventory_failed_phase_carries_reason():
    entry = {"wda_state": "IOS_WDA_STATE_FAILED", "present": True, "last_error": "sign: profile revoked"}
    block = apply_inventory_to_ios_block({}, entry)
    assert block["phase"] == "failed"
    assert block["failed_reason"] == "sign: profile revoked"
    assert block["renewal"] == "none"


def test_apply_inventory_deploying_phase():
    entry = {"wda_state": "IOS_WDA_STATE_PREPARING", "present": True, "wda_progress": 42}
    block = apply_inventory_to_ios_block({}, entry)
    assert block["phase"] == "deploying"
    assert block["failed_reason"] is None
    assert block["renewal"] == "none"
    assert block["wda_progress"] == 42


def test_apply_inventory_expired_sets_renewal_expired():
    entry = {"wda_state": "expired", "present": True}
    block = apply_inventory_to_ios_block({}, entry)
    assert block["phase"] == "idle"
    assert block["renewal"] == "expired"


def test_apply_inventory_renewal_due_sets_renewal_due():
    entry = {"wda_state": "RENEWAL_DUE", "present": True}
    block = apply_inventory_to_ios_block({}, entry)
    assert block["phase"] == "idle"
    assert block["renewal"] == "due"


def test_apply_inventory_ignores_developer_mode_flag():
    """现网节点从不填 developer_mode_enabled（恒为默认值 false）——把它并进
    data.ios 会把「已开开发者模式」的手机误标成未开。合并必须忽略该字段，
    判定走 routes_ios.ios_developer_mode_enabled（带节点能力标签门）。
    """
    block = apply_inventory_to_ios_block(
        {}, {"wda_state": "READY", "present": True, "developer_mode_enabled": False},
    )
    assert "developer_mode_enabled" not in block

    # 服务端已有的值也不被节点默认值覆盖（保持现状，等真值源就位）。
    block_kept = apply_inventory_to_ios_block(
        {"developer_mode_enabled": True}, {"wda_state": "READY", "present": True, "developer_mode_enabled": False},
    )
    assert block_kept["developer_mode_enabled"] is True
