"""uninstall_editor 的占用守卫与分流行为（节点编辑器卸载链数据侧）。

覆盖三件事：
* 节点上仍有绑定同 provider 的编辑器实例 → failed_precondition（CLI 没了会话
  全起不来，必须先删/迁编辑器）；
* lubricant 是内置运行时不是编辑器 provider → 守卫恒放行、走卸载编排；
* 节点离线 / 编辑器不在支持列表 → 早失败，不下发任何命令。
"""
from __future__ import annotations

import pytest

import user_platform.nodes_service as nsm
from user_platform.nodes_service import NodesService, NodesServiceError

_SVC = NodesService()


def _node(connected: bool = True) -> dict:
    return {
        "node_id": "node-1",
        "node_name": "live-node-1",
        "role": "execution",
        "connected": connected,
        "online": connected,
        "capabilities": {"os": "linux", "arch": "amd64", "work_root": "/data/work"},
    }


@pytest.mark.asyncio
async def test_uninstall_editor_blocked_by_bound_editors(monkeypatch: pytest.MonkeyPatch) -> None:
    """该节点上还有绑定 claude 的编辑器实例 → 拒绝卸载并点名。"""
    async def fake_get_node(node_id: str):
        return _node()

    async def fake_counts(node_ids):
        return {"node-1": 2}

    async def fake_list_on_node(node_id: str):
        return [
            {"id": "ed_1", "name": "写代码的", "provider": "claude", "status": "active"},
            {"id": "ed_2", "name": "另一个", "provider": "codex", "status": "active"},
        ]

    dispatched: list[tuple[str, str, str]] = []

    class _Client:
        async def manage_editor(self, node_id, editor, action, registry=""):
            dispatched.append((node_id, editor, action))
            return {}

    monkeypatch.setattr(_SVC, "get_node_if_exists", fake_get_node)
    monkeypatch.setattr(
        "db.PostgresClient.count_editors_by_node", staticmethod(fake_counts)
    )
    monkeypatch.setattr(
        "db.PostgresClient.list_editors_on_node", staticmethod(fake_list_on_node)
    )
    monkeypatch.setattr(nsm, "get_local_node_client", lambda: _Client())

    with pytest.raises(NodesServiceError) as excinfo:
        await _SVC.uninstall_editor("node-1", "claude")
    assert excinfo.value.reason == "failed_precondition"
    assert "写代码的" in str(excinfo.value)
    assert dispatched == []  # 守卫拒绝时不向节点下发任何命令


@pytest.mark.asyncio
async def test_uninstall_editor_dispatches_when_no_bound_editors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无绑定编辑器 → 走 ManageEditor uninstall 帧下发。"""
    async def fake_get_node(node_id: str):
        return _node()

    async def fake_counts(node_ids):
        return {}

    dispatched: list[tuple[str, str, str]] = []

    class _Client:
        async def manage_editor(self, node_id, editor, action, registry=""):
            dispatched.append((node_id, editor, action))
            return {"node_id": node_id, "editor": editor, "action": action, "version": ""}

    monkeypatch.setattr(_SVC, "get_node_if_exists", fake_get_node)
    monkeypatch.setattr(
        "db.PostgresClient.count_editors_by_node", staticmethod(fake_counts)
    )
    monkeypatch.setattr(nsm, "get_local_node_client", lambda: _Client())

    result = await _SVC.uninstall_editor("node-1", "claude")
    assert dispatched == [("node-1", "claude", "uninstall")]
    assert result["action"] == "uninstall"


@pytest.mark.asyncio
async def test_uninstall_lubricant_skips_binding_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """lubricant 不是编辑器 provider：守卫放行，直接走内置运行时卸载编排。"""
    async def fake_get_node(node_id: str):
        return _node()

    called: list[str] = []

    async def fake_uninstall(node_id):
        called.append(node_id)
        return {"node_id": node_id, "editor": "lubricant", "action": "uninstall"}

    monkeypatch.setattr(_SVC, "get_node_if_exists", fake_get_node)
    monkeypatch.setattr(
        "user_platform.lubricant_runtime_deploy.uninstall_lubricant_runtime",
        fake_uninstall,
    )
    monkeypatch.setattr(
        "user_platform.install_progress.install_progress.complete", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "user_platform.install_progress.install_progress.start", lambda *a, **k: None
    )

    result = await _SVC.uninstall_editor("node-1", "lubricant")
    assert result["action"] == "uninstall"
    assert called == ["node-1"]


@pytest.mark.asyncio
async def test_uninstall_editor_offline_node_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_node(node_id: str):
        return _node(connected=False)

    monkeypatch.setattr(_SVC, "get_node_if_exists", fake_get_node)

    with pytest.raises(NodesServiceError) as excinfo:
        await _SVC.uninstall_editor("node-1", "claude")
    assert excinfo.value.reason == "failed_precondition"
    assert "离线" in str(excinfo.value)


@pytest.mark.asyncio
async def test_uninstall_editor_unknown_editor_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_node(node_id: str):
        return _node()

    monkeypatch.setattr(_SVC, "get_node_if_exists", fake_get_node)

    with pytest.raises(NodesServiceError) as excinfo:
        await _SVC.uninstall_editor("node-1", "not-an-editor")
    assert excinfo.value.reason == "invalid_argument"
