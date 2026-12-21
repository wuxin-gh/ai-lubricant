"""Android 认领流程端到端（mock node client 与 dc_store，无 PG/Redis 真依赖）。

覆盖 claim_android_device_core 的发码 → 轮询 → 行找回主链路，与冲突检查。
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

from user_platform import device_claim_core as core  # noqa: E402


class _FakeRedis:
    def __init__(self, prefix: str = "p:"):
        self.data: dict[str, str] = {}
        self.prefix = prefix

    def get_key(self, key: str) -> str:
        return f"{self.prefix}{key}"

    async def set(self, key, value, nx=False, ex=None):
        full = self.get_key(key)
        if nx and full in self.data:
            return None
        self.data[full] = str(value)
        return True

    async def get(self, key):
        return self.data.get(self.get_key(key))

    async def delete(self, key):
        return self.data.pop(self.get_key(key), None)

    async def eval(self, script, keys=None, args=None):
        full = keys[0]
        if self.data.get(full) == args[0]:
            self.data.pop(full, None)
            return 1
        return 0


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(core.dc_store, "get_redis", lambda: redis)
    return redis


class FakeClient:
    """模拟 node_client：清单按脚本翻转。"""

    def __init__(self, inventories):
        # list of inventory dicts returned in order (last repeats)
        self.inventories = list(inventories)
        self.claims: list[tuple] = []

    async def get_android_devices(self, node_id):
        if len(self.inventories) > 1:
            return self.inventories.pop(0)
        return self.inventories[0]

    async def android_claim_device(self, node_id, serial, label, code):
        self.claims.append((node_id, serial, label, code))
        return {"node_id": node_id, "serial": serial}


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_android_claim_happy_path(monkeypatch, fake_redis):
    client = FakeClient([
        # 基线：未认领
        {"snapshot_revision": 1, "devices": [
            {"serial": "S1", "present": True, "claimed": False, "apk_installed": True}
        ]},
        # claim 后：已认领
        {"snapshot_revision": 2, "devices": [
            {"serial": "S1", "present": True, "claimed": True, "device_id": "dev_1", "apk_installed": True}
        ]},
    ])

    # list_resources 时序：冲突检查阶段无行（claim 前），兑换落地后找回阶段有行。
    lists = [
        [],  # 冲突检查
        [{"id": 42, "adb": {"node_id": "n1", "serial": "S1", "present": True}}],  # 找回
        [{"id": 42, "adb": {"node_id": "n1", "serial": "S1", "present": True}}],  # 补写
    ]

    import builtin_tool_store

    async def fake_list_resources(owner_user_id=None, resource_type=None):
        return lists.pop(0) if len(lists) > 1 else lists[0]

    async def fake_update_resource(row_id, patch):
        assert patch["platform"] == "android"
        return True

    monkeypatch.setattr(builtin_tool_store, "list_resources", fake_list_resources)
    monkeypatch.setattr(builtin_tool_store, "update_resource", fake_update_resource)

    async def fake_mint(owner, label, *, bind=None):
        assert bind == {"node_id": "n1", "serial": "S1"}
        return "CODE123", 600

    from mcp_builtin.device_control import store as dc_store
    monkeypatch.setattr(dc_store, "mint_pairing_code_for_owner", fake_mint)

    result = _run(core.claim_android_device_core(client, "n1", "S1", "u1", "Pixel"))
    assert result["device_id"] == "dev_1"
    assert result["resource_id"] == 42
    assert result["claim_pending"] is False
    # 发码经 claim 帧下发
    assert client.claims and client.claims[0][1] == "S1" and client.claims[0][3] == "CODE123"


def test_android_claim_conflict_on_existing_row(monkeypatch, fake_redis):
    import builtin_tool_store

    async def fake_list_resources(owner_user_id=None, resource_type=None):
        return [{"id": 7, "adb": {"node_id": "n1", "serial": "S1"}}]

    monkeypatch.setattr(builtin_tool_store, "list_resources", fake_list_resources)

    client = FakeClient([{"snapshot_revision": 1, "devices": []}])
    with pytest.raises(core.ClaimConflictError):
        _run(core.claim_android_device_core(client, "n1", "S1", "u1", "Pixel"))


def test_android_claim_timeout_is_pending(monkeypatch, fake_redis):
    client = FakeClient([
        # 永远停在未认领（无错误）——轮询超时 → claim_pending
        {"snapshot_revision": 1, "devices": [
            {"serial": "S1", "present": True, "claimed": False, "apk_installed": True}
        ]},
    ])

    import builtin_tool_store

    async def fake_list_resources(owner_user_id=None, resource_type=None):
        return []

    monkeypatch.setattr(builtin_tool_store, "list_resources", fake_list_resources)

    from mcp_builtin.device_control import store as dc_store

    async def fake_mint(owner, label, *, bind=None):
        return "CODE", 600

    monkeypatch.setattr(dc_store, "mint_pairing_code_for_owner", fake_mint)

    result = _run(core.claim_android_device_core(client, "n1", "S1", "u1", "Pixel"))
    assert result["claim_pending"] is True
    assert result["device_id"] == ""
