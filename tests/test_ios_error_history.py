"""iOS 初始化错误历史（error_history）单测（无 PG 无节点）。

背景：last_error 是节点 inventory 的当前值，状态一变就被覆盖/清空，错误没有
历史——用户报「初始化失败提示闪一下就没了」。对账合并时把每次**变化**的错误
落进 ios.error_history（带时间戳、最新在前、最多 20 条），持久化在 data JSONB。

覆盖：
- 非空 last_error 记入 history（时间戳 + wda_state），最新在前；
- 相同错误连续上报不重复记（对账 30s 一轮会连报）；
- 上限 20 条，旧的自然挤掉；
- last_error 为空（成功/清掉）不记，但不清历史（历史是审计记录）；
- phase 归一化后记历史（失败时 failed_reason 同步可见）。
"""
from __future__ import annotations

import pytest

from user_platform.ios_device_reconcile import (
    IOS_ERROR_HISTORY_MAX,
    _merge_ios_device_info,
    apply_inventory_to_ios_block,
    is_trust_required_error,
)


def _entry(**overrides) -> dict:
    base = {
        "udid": "U1",
        "claimed": True,
        "present": True,
        "wda_state": "IOS_WDA_STATE_INSTALLED",
        "last_error": "download failed: boom",
    }
    base.update(overrides)
    return base


def test_error_recorded_newest_first_with_state():
    ios = apply_inventory_to_ios_block({}, _entry())
    history = ios["error_history"]
    assert len(history) == 1
    first = history[0]
    assert first["error"] == "download failed: boom"
    assert first["wda_state"] == "IOS_WDA_STATE_INSTALLED"
    assert isinstance(first["time"], str) and first["time"]

    # 第二个不同错误：插到最前
    ios = apply_inventory_to_ios_block(ios, _entry(last_error="wda_unreachable"))
    assert len(ios["error_history"]) == 2
    assert ios["error_history"][0]["error"] == "wda_unreachable"
    assert ios["error_history"][1]["error"] == "download failed: boom"


def test_same_error_not_duplicated():
    ios = apply_inventory_to_ios_block({}, _entry())
    ios = apply_inventory_to_ios_block(ios, _entry())  # 同一错误再报一轮
    assert len(ios["error_history"]) == 1


def test_capped_at_max_entries():
    ios: dict = {}
    for i in range(IOS_ERROR_HISTORY_MAX + 5):
        ios = apply_inventory_to_ios_block(ios, _entry(last_error=f"err-{i}"))
    assert len(ios["error_history"]) == IOS_ERROR_HISTORY_MAX
    # 最新在前：最后写入的在 [0]，最老被挤掉
    assert ios["error_history"][0]["error"] == f"err-{IOS_ERROR_HISTORY_MAX + 4}"
    assert ios["error_history"][-1]["error"] == "err-5"


def test_empty_error_not_recorded_history_preserved():
    ios = apply_inventory_to_ios_block({}, _entry())
    assert len(ios["error_history"]) == 1
    # 成功/清掉（last_error=""）：不记，但历史保留
    ios = apply_inventory_to_ios_block(ios, _entry(last_error=""))
    assert len(ios["error_history"]) == 1


def test_failed_phase_derives_failed_reason_from_last_error():
    ios = apply_inventory_to_ios_block({}, _entry(wda_state="IOS_WDA_STATE_FAILED"))
    assert ios["phase"] == "failed"
    assert ios["failed_reason"] == "download failed: boom"
    assert len(ios["error_history"]) == 1


def test_history_survives_apply_without_last_error_field():
    """清单条目没带 last_error 键（节点重连未填全）：不覆盖历史也不丢。"""
    ios = apply_inventory_to_ios_block({}, _entry())
    entry = _entry()
    del entry["last_error"]
    ios = apply_inventory_to_ios_block(ios, entry)
    assert len(ios["error_history"]) == 1


@pytest.mark.parametrize("bad_history", [None, "oops", 42])
def test_corrupt_history_field_replaced(bad_history):
    ios = {"error_history": bad_history}
    ios = apply_inventory_to_ios_block(ios, _entry())
    assert isinstance(ios["error_history"], list)
    assert len(ios["error_history"]) == 1


# ── 等待信任开发者证书（trust_cert） ──────────────────────────────────────────


def test_trust_required_error_detected():
    assert is_trust_required_error("LaunchAppWithStdIo: could not get pid from response") is True
    assert is_trust_required_error("failed to get pid") is True
    assert is_trust_required_error("failed to launch app") is True
    assert is_trust_required_error("wda_unreachable: dial tcp refused") is False
    assert is_trust_required_error("") is False
    assert is_trust_required_error(None) is False


def test_installed_with_trust_error_enters_trust_wait():
    ios = apply_inventory_to_ios_block(
        {}, _entry(
            wda_state="IOS_WDA_STATE_INSTALLED",
            last_error="runXUITest: could not get pid from response",
        )
    )
    assert ios["wda_waiting"] == "trust_cert"


def test_trust_wait_cleared_when_error_changes():
    ios = apply_inventory_to_ios_block(
        {}, _entry(
            wda_state="IOS_WDA_STATE_INSTALLED",
            last_error="could not get pid from response",
        )
    )
    assert ios["wda_waiting"] == "trust_cert"
    # 信任后节点重试成功：错误被清 → 等待标记自动清
    ios = apply_inventory_to_ios_block(
        ios, _entry(wda_state="IOS_WDA_STATE_READY", last_error="")
    )
    assert "wda_waiting" not in ios


def test_trust_wait_cleared_when_error_changes():
    ios = apply_inventory_to_ios_block(
        {}, _entry(
            wda_state="IOS_WDA_STATE_INSTALLED",
            last_error="could not get pid from response",
        )
    )
    assert ios["wda_waiting"] == "trust_cert"
    # 错误变成非信任类：等待信任卡失去意义（问题变了），自动清。
    ios = apply_inventory_to_ios_block(
        ios, _entry(wda_state="IOS_WDA_STATE_INSTALLED", last_error="wda_unreachable")
    )
    assert "wda_waiting" not in ios
    # 两条错误都在历史里
    assert len(ios["error_history"]) == 2


def test_trust_wait_survives_wiped_error():
    """现网节点 ok=true 会把 last_error 抹成空：「错误消失」不是问题解决的证据，
    信任等待必须保留（否则 30s 后等待卡消失，用户又看到错误卡——线上复现）。"""
    ios = apply_inventory_to_ios_block(
        {}, _entry(
            wda_state="IOS_WDA_STATE_INSTALLED",
            last_error="could not get pid from response",
        )
    )
    # 节点抹掉错误：entry 里 last_error=""（空串有效值，非缺失）
    ios = apply_inventory_to_ios_block(
        ios, _entry(wda_state="IOS_WDA_STATE_INSTALLED", last_error="")
    )
    assert ios["wda_waiting"] == "trust_cert"
    # entry 干脆不带 last_error 键（清单未填全）同样保留
    entry = _entry(wda_state="IOS_WDA_STATE_INSTALLED")
    del entry["last_error"]
    ios = apply_inventory_to_ios_block(ios, entry)
    assert ios["wda_waiting"] == "trust_cert"


def test_trust_wait_cleared_on_ready():
    ios = apply_inventory_to_ios_block(
        {}, _entry(
            wda_state="IOS_WDA_STATE_INSTALLED",
            last_error="could not get pid from response",
        )
    )
    assert ios["wda_waiting"] == "trust_cert"
    # 信任后启动成功：错误清掉 + READY
    ios = apply_inventory_to_ios_block(
        ios, _entry(wda_state="IOS_WDA_STATE_READY", last_error="")
    )
    assert "wda_waiting" not in ios


def test_failed_state_with_trust_error_does_not_enter_wait():
    """FAILED（没装上）即使文案像信任类，也不进等待信任态——等待态语义是
    「装上了，只差信任」。"""
    ios = apply_inventory_to_ios_block(
        {}, _entry(wda_state="IOS_WDA_STATE_FAILED", last_error="failed to launch app")
    )
    assert "wda_waiting" not in ios


# ── 机型/系统/序列号 device_info 合并 ─────────────────────────────────────────


def test_merge_ios_device_info():
    info = _merge_ios_device_info(
        {}, {"model": "iPhone15,3", "product_version": "18.3.1", "udid": "U1"}, {}
    )
    assert info["model"] == "iPhone15,3"
    assert info["os_version"] == "18.3.1"
    assert info["serial_number"] == "U1"
    assert info["platform"] == "ios"


def test_merge_ios_device_info_no_change_returns_none():
    existing = {"model": "iPhone15,3", "os_version": "18.3.1", "serial_number": "U1", "platform": "ios"}
    assert _merge_ios_device_info(
        existing, {"model": "iPhone15,3", "product_version": "18.3.1", "udid": "U1"}, {}
    ) is None


def test_merge_ios_device_info_keeps_driver_fields():
    """驱动 register 上报的其它字段（app_version/screen 等）不能被覆盖。"""
    existing = {"app_version": "0.1.0", "screen": {"w": 1179}}
    info = _merge_ios_device_info(existing, {"model": "iPhone15,3", "udid": "U1"}, {})
    assert info["app_version"] == "0.1.0"
    assert info["screen"] == {"w": 1179}
