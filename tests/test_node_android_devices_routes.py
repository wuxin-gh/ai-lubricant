"""机器详情「Android 设备」Tab 的服务端路由回归。

覆盖 `/api/v1/teams/nodes/{id}/android-devices`（节点 adb devices 可视）与
`.../android-devices/{serial}/reconnect`（重跑节点 PREPARE）。全部用替身：
不落 DB、不打真实控制面。
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from user_platform import routes_nodes
from user_platform.deps import get_current_user
from user_platform.models import User
from user_platform.node_client import RPCError

EXEC_NODE = {
    "node_id": "n-1",
    "role": "execution",
    "is_passive": False,
    "status": "approved",
    "capabilities": {"android_mgmt": "true", "adb_version": "37.0.1"},
}
NO_ADB_NODE = {
    "node_id": "n-2",
    "role": "execution",
    "is_passive": False,
    "status": "approved",
    "capabilities": {},
}


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(routes_nodes.team_router)
    app.dependency_overrides[get_current_user] = lambda: User(
        id=uuid.uuid4(), email="t@example.com", password_hash="x", role="user"
    )
    return TestClient(app)


@contextmanager
def _node(node_row):
    async def fake_can_use(user_id, node_id):
        return node_row

    async def fake_get(node_id):
        return node_row

    with patch.object(
        routes_nodes.nodes_service, "user_can_use_node", new=AsyncMock(side_effect=fake_can_use)
    ), patch.object(
        routes_nodes.nodes_service, "get_node_if_exists", new=AsyncMock(side_effect=fake_get)
    ):
        yield


def test_android_devices_route_mounted(client):
    with _node(EXEC_NODE):
        r = client.get("/api/v1/teams/nodes/n-1/android-devices")
    assert r.status_code != 404, r.text[:200]


def test_android_devices_without_adb_reports_reason(client):
    """节点没装 adb：200 + adb_available=false + 可读原因（Tab 的排障主路径）。"""
    with _node(NO_ADB_NODE):
        with patch(
            "user_platform.node_client.get_node_client",
            side_effect=AssertionError("no-adb 节点不应调用控制面"),
        ):
            r = client.get("/api/v1/teams/nodes/n-2/android-devices")
    assert r.status_code == 200
    body = r.json()
    assert body["adb_available"] is False
    assert body["devices"] == []
    assert "adb" in body["error"]


def test_android_devices_returns_inventory(client):
    class _FakeClient:
        async def get_android_devices(self, node_id):
            return {
                "node_id": node_id,
                "snapshot_revision": 7,
                "reported_at": "2026-11-23T12:00:00Z",
                "enumerate_error": "",
                "devices": [
                    {
                        "serial": "63ef34842b9b5fc1",
                        "model": "V2270A",
                        "present": True,
                        "tcpip_enabled": True,
                        "adb_connected": False,
                        "adb_state": "TCPIP_CONNECTING",
                        "init_progress": 75,
                        "init_stage": "tcpip",
                        "last_error": "",
                    }
                ],
            }

    with _node(EXEC_NODE):
        with patch("user_platform.node_client.get_node_client", return_value=_FakeClient()):
            r = client.get("/api/v1/teams/nodes/n-1/android-devices")
    assert r.status_code == 200
    body = r.json()
    assert body["adb_available"] is True
    assert body["adb_version"] == "37.0.1"
    assert body["snapshot_revision"] == 7
    assert body["devices"][0]["serial"] == "63ef34842b9b5fc1"
    assert body["devices"][0]["init_stage"] == "tcpip"


def test_android_devices_rpc_error_is_soft(client):
    class _FakeClient:
        async def get_android_devices(self, node_id):
            raise RPCError("FAILED_PRECONDITION", "node is offline")

    with _node(EXEC_NODE):
        with patch("user_platform.node_client.get_node_client", return_value=_FakeClient()):
            r = client.get("/api/v1/teams/nodes/n-1/android-devices")
    assert r.status_code == 200
    assert r.json()["error"]


def test_reconnect_dispatches_prepare_with_apk(client):
    seen: dict = {}

    class _FakeClient:
        async def android_start_job(self, node_id, serial, action="prepare", **kwargs):
            seen.update({"node_id": node_id, "serial": serial, "action": action, **kwargs})
            return {"job_id": "job-1"}

    async def fake_latest():
        return {"version": "0.3.27"}

    with _node(EXEC_NODE):
        with patch("user_platform.node_client.get_node_client", return_value=_FakeClient()):
            with patch("device_control_release_catalog.get_latest_release", new=fake_latest):
                with patch(
                    "device_control_release_catalog.select_android_asset",
                    return_value={
                        "download_url": "https://x/device-control-0.3.27-android.apk",
                        "digest": "sha256:abc123",
                        "size_bytes": 19096335,
                    },
                ):
                    r = client.post("/api/v1/teams/nodes/n-1/android-devices/63ef/reconnect")
    assert r.status_code == 200, r.text[:200]
    assert r.json()["job_id"] == "job-1"
    assert seen["action"] == "prepare"
    assert seen["apk_url"] == "https://x/device-control-0.3.27-android.apk"
    # 落库的 digest 带 "sha256:" 前缀，下发必须是裸 hex（节点侧比对裸 hex）。
    assert seen["apk_sha256"] == "abc123"
    assert seen["apk_size_bytes"] == 19096335
    assert seen["apk_version"] == "0.3.27"


def test_reconnect_without_published_apk_is_409(client):
    async def fake_latest():
        return {"version": ""}

    with _node(EXEC_NODE):
        with patch("device_control_release_catalog.get_latest_release", new=fake_latest):
            with patch("device_control_release_catalog.select_android_asset", return_value=None):
                r = client.post("/api/v1/teams/nodes/n-1/android-devices/63ef/reconnect")
    assert r.status_code == 409


def test_reconnect_requires_execution_node(client):
    with _node({**EXEC_NODE, "role": "management"}):
        r = client.post("/api/v1/teams/nodes/n-1/android-devices/63ef/reconnect")
    assert r.status_code == 422
