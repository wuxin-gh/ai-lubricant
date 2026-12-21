"""模拟器管理 RPC 面（service.py 三组方法 + unary 分发 + registry 缓存）。

纯内存测试：NodeService 方法按 mock Connection 走（同 unary parity 套路），
覆盖下行帧构造、ack 等待、缓存读形状。
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from node_server import agentcompose_v2_pb2 as pb  # noqa: E402
from node_server import service as svc_mod  # noqa: E402


class FakeAck:
    def __init__(self, ok=True, error=""):
        self.ok = ok
        self.error = error


class FakeConn:
    """模拟 registry Connection：send 记帧、await_ack 立即回。"""

    def __init__(self, *, ack_ok=True, ack_error=""):
        self.sent: list = []
        self._ack = FakeAck(ack_ok, ack_error)
        self._emulator_report = None
        self._android_inventory = None

    def send(self, frame):
        self.sent.append(frame)

    async def await_ack(self, frame_id):
        return self._ack

    def cancel_ack(self, frame_id):
        pass

    def note_emulator_report(self, report):
        self._emulator_report = report

    def emulator_report(self):
        return self._emulator_report

    def note_android_inventory(self, report):
        self._android_inventory = report

    def android_inventory(self):
        return self._android_inventory

    def ios_inventory(self):
        return None


class FakeRegistry:
    def __init__(self, conn):
        self._conn = conn

    def lookup(self, node_id):
        return self._conn if node_id == "node-1" else None


class FakeStore:
    async def get_node_if_exists(self, node_id):
        if node_id == "node-1":
            return SimpleNamespace(role="execution")
        return None


def _make_service(conn) -> "svc_mod.NodeService":
    svc = svc_mod.NodeService.__new__(svc_mod.NodeService)
    svc.registry = FakeRegistry(conn)
    svc.store = FakeStore()
    svc.gateway_origin = "http://gw"
    return svc


def test_emulator_engines_dispatches_frame_and_caches(monkeypatch):
    conn = FakeConn()
    svc = _make_service(conn)
    result = asyncio.run(svc.emulator_engines("node-1"))
    assert result["request_id"]
    assert len(conn.sent) == 1
    frame = conn.sent[0]
    assert frame.WhichOneof("frame") == "emulator_engines"
    assert frame.emulator_engines.request_id == result["request_id"]


def test_emulator_create_validates_platform_and_count():
    conn = FakeConn()
    svc = _make_service(conn)
    with pytest.raises(svc_mod.RPCError) as e1:
        asyncio.run(svc.emulator_create("node-1", "windows", "img", "p", 1))
    assert e1.value.code == "invalid_argument"
    with pytest.raises(svc_mod.RPCError) as e2:
        asyncio.run(svc.emulator_create("node-1", "android", "img", "p", 99))
    assert e2.value.code == "invalid_argument"


def test_emulator_create_dispatches_frame():
    conn = FakeConn()
    svc = _make_service(conn)
    result = asyncio.run(svc.emulator_create(
        "node-1", "android", "system-images;android-34;google_apis;x86_64", "batch", 3,
        auto_boot=True, headless=True,
    ))
    assert result["status"] == "accepted"
    frame = conn.sent[0]
    assert frame.WhichOneof("frame") == "emulator_create"
    req = frame.emulator_create
    assert req.platform == "android"
    assert req.image_id == "system-images;android-34;google_apis;x86_64"
    assert req.count == 3
    assert req.auto_boot is True
    assert req.headless is True


def test_emulator_control_validates_action():
    conn = FakeConn()
    svc = _make_service(conn)
    with pytest.raises(svc_mod.RPCError) as e:
        asyncio.run(svc.emulator_control("node-1", "android", "emu_01", "format"))
    assert e.value.code == "invalid_argument"


def test_emulator_control_dispatches_and_acks():
    conn = FakeConn()
    svc = _make_service(conn)
    result = asyncio.run(svc.emulator_control("node-1", "ios", "UDID-1", "boot"))
    assert result["action"] == "boot"
    frame = conn.sent[0]
    assert frame.WhichOneof("frame") == "emulator_control"
    assert frame.emulator_control.action == "boot"


def test_emulator_control_ack_error_maps_internal():
    conn = FakeConn(ack_ok=False, ack_error="实例 emu_01 正在运行，先关机再删除")
    svc = _make_service(conn)
    with pytest.raises(svc_mod.RPCError) as e:
        asyncio.run(svc.emulator_control("node-1", "android", "emu_01", "delete"))
    assert e.value.code == "internal"
    assert "正在运行" in e.value.message


def test_get_emulator_engines_empty_and_filled():
    conn = FakeConn()
    svc = _make_service(conn)
    # 未上报过：空清单而非报错（前端首开直接渲染）。
    empty = svc.get_emulator_engines("node-1")
    assert empty["engines"] == []

    # 回一份快照再读：形状齐全。
    report = pb.NodeEmulatorEnginesReport(request_id="r1", reported_at="2026-11-21T00:00:00Z")
    eng = report.engines.add(platform="android", available=True, version="emulator 34.1.20")
    eng.images.add(id="system-images;android-34", platform="android",
                   device_type="Pixel 8", runtime="Android API 34", installed=True)
    inst = eng.instances.add(platform="android", instance_id="emu_01", state="running",
                             headless=True, adb_port=5554, device_serial="emulator-5554")
    assert inst.instance_id == "emu_01"
    conn.note_emulator_report(report)
    data = svc.get_emulator_engines("node-1")
    assert data["engines"][0]["platform"] == "android"
    assert data["engines"][0]["images"][0]["installed"] is True
    assert data["engines"][0]["instances"][0]["device_serial"] == "emulator-5554"
    assert data["reported_at"] == "2026-11-21T00:00:00Z"


def test_offline_node_and_management_node_guards():
    # 不存在的节点
    conn = FakeConn()
    svc = _make_service(conn)
    with pytest.raises(svc_mod.RPCError) as e1:
        asyncio.run(svc.emulator_engines("node-x"))
    assert e1.value.code == "not_found"
    # 管理节点拒发
    class MgmtStore:
        async def get_node_if_exists(self, node_id):
            return SimpleNamespace(role="management")

    svc.store = MgmtStore()
    with pytest.raises(svc_mod.RPCError) as e2:
        asyncio.run(svc.emulator_engines("node-1"))
    assert e2.value.code == "failed_precondition"


def test_android_devices_report_passthrough_emulator_fields():
    """get_android_devices 透传 emulator/avd_name（模拟器设备行标注）。"""
    conn = FakeConn()
    svc = _make_service(conn)
    report = pb.NodeAndroidDevicesReport(snapshot_revision=1)
    report.devices.add(serial="emulator-5554", emulator=True, avd_name="emu_01", claimed=True)
    report.devices.add(serial="R58MTEST", claimed=False)
    conn.note_android_inventory(report)
    data = asyncio.run(svc.get_android_devices("node-1"))
    assert data["devices"][0]["emulator"] is True
    assert data["devices"][0]["avd_name"] == "emu_01"
    assert data["devices"][1]["emulator"] is False
    assert data["devices"][1]["avd_name"] == ""
