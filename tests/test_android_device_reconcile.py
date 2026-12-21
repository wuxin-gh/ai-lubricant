"""Android 设备对账与状态归一（android_device_reconcile）单测。

覆盖：
- phase_from_adb_state 归一（preparing/tcpip_connecting→deploying、failed→failed、
  installed/ready/missing→idle）；
- 旧 init_state 词汇折算（tcpip_ready→INSTALLED，init_state 键删除）；
- apply_inventory_to_adb_block 合并语义（空值不覆盖、布尔落库、error_history）；
- decide_reconcile 三分支（与 iOS 同铁律）。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from user_platform.android_device_reconcile import (
    apply_inventory_to_adb_block,
    decide_reconcile,
    normalize_legacy_init_state,
    phase_from_adb_state,
)


def test_phase_from_adb_state_mapping():
    assert phase_from_adb_state("ANDROID_ADB_STATE_PREPARING") == "deploying"
    assert phase_from_adb_state("ANDROID_ADB_STATE_TCPIP_CONNECTING") == "deploying"
    assert phase_from_adb_state("ANDROID_ADB_STATE_FAILED") == "failed"
    assert phase_from_adb_state("ANDROID_ADB_STATE_INSTALLED") == "idle"
    assert phase_from_adb_state("ANDROID_ADB_STATE_READY") == "idle"
    assert phase_from_adb_state("ANDROID_ADB_STATE_MISSING") == "idle"
    assert phase_from_adb_state("ANDROID_ADB_STATE_UNSPECIFIED") == "idle"
    assert phase_from_adb_state("") == "idle"
    assert phase_from_adb_state(None) == "idle"


def test_normalize_legacy_init_state():
    block = {"init_state": "tcpip_ready"}
    normalize_legacy_init_state(block)
    assert block["adb_state"] == "ANDROID_ADB_STATE_INSTALLED"
    assert "init_state" not in block

    # adb_state 已有值时旧词汇不覆盖
    block = {"init_state": "tcpip_ready", "adb_state": "ANDROID_ADB_STATE_FAILED"}
    normalize_legacy_init_state(block)
    assert block["adb_state"] == "ANDROID_ADB_STATE_FAILED"

    # 无 init_state 时无操作
    block = {"adb_state": "ANDROID_ADB_STATE_MISSING"}
    normalize_legacy_init_state(block)
    assert block["adb_state"] == "ANDROID_ADB_STATE_MISSING"


def test_apply_inventory_merges_fields():
    block: dict = {"node_id": "n1", "serial": "S1"}
    entry = {
        "adb_state": "ANDROID_ADB_STATE_INSTALLED",
        "present": True,
        "tcpip_enabled": True,
        "apk_installed": True,
        "apk_version": "0.3.11",
        "wifi_ip": "192.168.1.8",
        "tcpip_port": 5555,
        "model": "M2012K11AC",
        "android_version": "14",
        "last_error": "",
    }
    apply_inventory_to_adb_block(block, entry)
    assert block["apk_version"] == "0.3.11"
    assert block["wifi_ip"] == "192.168.1.8"
    assert block["phase"] == "idle"
    assert block["failed_reason"] is None
    assert "init_state" not in block


def test_apply_inventory_preserves_booleans_false():
    # present=False 是有效值（拔线），必须落下去。
    block: dict = {"serial": "S1", "present": True}
    apply_inventory_to_adb_block(block, {"present": False, "tcpip_enabled": False})
    assert block["present"] is False
    assert block["tcpip_enabled"] is False


def test_apply_inventory_records_error_history():
    block: dict = {"serial": "S1"}
    apply_inventory_to_adb_block(
        block, {"adb_state": "ANDROID_ADB_STATE_FAILED", "last_error": "install_blocked_by_rom"}
    )
    assert block["phase"] == "failed"
    assert block["failed_reason"] == "install_blocked_by_rom"
    assert block["error_history"][0]["error"] == "install_blocked_by_rom"

    # 同一错误连报不重复记。
    apply_inventory_to_adb_block(
        block, {"adb_state": "ANDROID_ADB_STATE_FAILED", "last_error": "install_blocked_by_rom"}
    )
    assert len(block["error_history"]) == 1


def test_decide_reconcile_three_branches():
    assert decide_reconcile(None) == "offline"
    assert decide_reconcile({"claimed": False}) == "delete"
    assert decide_reconcile({"claimed": True}) == "update"
