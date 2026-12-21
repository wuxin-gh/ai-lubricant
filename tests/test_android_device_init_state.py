"""Android 设备统一状态字段回归（线上现象：手机连上后徽章一直是「初始化」）。

Android 没有 iOS 那套 runner 安装/初始化流程——手机 app 直连平台的
device-control WS。2026-11 统一状态模型（旧 init_state 5 态已删除）：

- online        = App WS 在线
- control_ready = App WS 在线 && 无障碍开启 && **自连 adb 通道就绪**
  （2026-11-19 起：tcpip 5555 / 无线调试是「初始化完成」的硬条件。App 0.3.23+
  在 register/device_status 的 device_info 里上报 ``adb_connected``；老版本不
  上报 → 视为未初始化）
- adb_ready     = 同上（供网页显示「adb 通道未连接」）
- phase         恒 idle（Android 没有部署/失败流程）
- failed_reason 恒 None
- renewal       恒 none（续签是 iOS 专属概念）

此前 ``/resources/devices`` 只发 ``online`` 布尔，Android 落进 iOS 五态链的
兜底分支 → 在线手机顶着「待初始化」徽章。现在服务端算好统一字段下发。
"""
from __future__ import annotations

import os
import sys

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

import pytest  # noqa: E402

from user_platform.routes_builtin_tools import _android_unified_state  # noqa: E402


def _live(adb_connected: bool | None) -> dict:
    """模拟 driver.snapshot_devices() 的一条设备快照。"""
    info: dict = {}
    if adb_connected is not None:
        info["adb_connected"] = adb_connected
    return {"device_id": "dev_x", "device_info": info}


@pytest.mark.parametrize("adb,online,a11y,want_control_ready", [
    (True, True, True, True),      # 在线 + 无障碍开 + adb 就绪 = 控制就绪
    (False, True, True, False),    # adb 没连（tcpip 未开）= 未初始化
    (None, True, True, False),     # 老 app 不上报 adb → 未初始化（硬条件）
    (True, True, False, False),    # adb 就绪但无障碍关 = 控制通道不可用
    (True, False, True, False),    # 离线
])
def test_android_unified_state_by_adb(adb, online, a11y, want_control_ready):
    live = _live(adb) if online else {}
    state = _android_unified_state(online, a11y, live=live or None)
    if not online:
        # 离线时 live 为空——old-signature 空 live 也走同一分支，control_ready 必 False。
        state = _android_unified_state(online, a11y)
    assert state["online"] is bool(online)
    assert state["control_ready"] is want_control_ready
    assert state["adb_ready"] is (adb is True and bool(online))
    assert state["phase"] == "idle"
    assert state["failed_reason"] is None
    assert state["renewal"] == "none"


def test_android_unified_state_a11y_non_bool_not_fatal():
    """非 bool 的无障碍值不当关处理（老逻辑保留）。"""
    state = _android_unified_state(True, "true", live=_live(True))
    assert state["control_ready"] is True


def test_list_route_assigns_android_unified_state():
    """/resources/devices 必须给 Android 发统一状态字段（服务端算好下发）。"""
    import inspect

    from user_platform import routes_builtin_tools

    src = inspect.getsource(routes_builtin_tools.list_devices_resource)
    proj_src = inspect.getsource(routes_builtin_tools._device_projection)
    state_src = inspect.getsource(routes_builtin_tools._android_unified_state)
    assert '_device_projection' in src, "列表必须走统一投影"
    assert '_android_unified_state' in proj_src, "投影必须用 _android_unified_state 归一 Android 状态"
    assert 'accessibility_enabled' in proj_src, "control_ready 必须吃无障碍开关"
    assert 'adb_connected' in state_src, "App 直连路径 control_ready 必须吃 adb 就绪态"
