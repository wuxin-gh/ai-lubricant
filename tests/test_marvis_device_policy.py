# -*- coding: utf-8 -*-
"""多账号 / 多设备策略的单测（纯函数，不依赖 app/DB/IO）。"""
from __future__ import annotations

from user_platform.marvis_device_policy import (
    DevicePolicy,
    DeviceState,
    acquire,
    can_add_account,
    is_cooled,
    on_risk,
    on_success,
    register_account,
    release,
)

NOW = 1_800_000_000


def _device(n=0):
    d = DeviceState(qimei36="a" * 36, egress_ip="1.2.3.4")
    for i in range(n):
        register_account(d, f"acct-{i}", NOW - 3600)
    d.last_add_at = NOW - 3600
    return d


def test_add_account_cap_and_interval():
    d = _device(3)
    ok, why = can_add_account(d, NOW)
    assert not ok and "上限 3" in why
    d2 = _device(0)
    register_account(d2, "a", NOW)
    ok, why = can_add_account(d2, NOW + 5)
    assert not ok and "加号太快" in why
    ok, _ = can_add_account(d2, NOW + 601)
    assert ok


def test_ip_device_cap():
    d = _device(0)
    ok, why = can_add_account(d, NOW, ip_device_count=3)
    assert not ok and "出口 IP" in why


def test_cooldown_doubles_and_caps():
    d = _device(1)
    p = DevicePolicy(cooldown_base_s=600, cooldown_max_s=3600)
    end1 = on_risk(d, NOW, p)
    assert end1 == NOW + 600 and is_cooled(d, NOW + 1)
    end2 = on_risk(d, NOW, p)
    assert end2 == NOW + 1200
    end3 = on_risk(d, NOW, p)
    assert end3 == NOW + 2400
    end4 = on_risk(d, NOW, p)
    assert end4 == NOW + 3600  # 封顶
    assert not is_cooled(d, end4)


def test_success_decays_risk_hits():
    d = _device(1)
    on_risk(d, NOW)
    assert d.risk_hits == 1
    on_success(d)
    assert d.risk_hits == 0


def test_concurrency_and_release():
    d = _device(2)
    p = DevicePolicy(account_concurrency=1, device_concurrency=2)
    assert acquire(d, "a", NOW, p)[0] is True
    ok, why = acquire(d, "a", NOW, p)
    assert not ok and "单号并发" in why
    assert acquire(d, "b", NOW, p)[0] is True
    ok, why = acquire(d, "c", NOW, p)
    assert not ok and "设备并发" in why
    release(d, "a")
    assert acquire(d, "c", NOW, p)[0] is True


def test_acquire_blocked_while_cooling():
    d = _device(1)
    on_risk(d, NOW)
    ok, why = acquire(d, "acct-0", NOW, DevicePolicy())
    assert not ok and "冷却" in why
