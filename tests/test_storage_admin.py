"""storage_admin.py（统一源模型管理 API）的行为回归。

覆盖：config 读（官方源合成 + 模块矩阵）、模块→源绑定（写入换算 zones、
未知模块/未知源拒绝）、自定义源 CRUD（official 保护、凭据脱敏、留空保留）、
连通性探针（official 走 GitHubContentsStorage / local 真目录 ok 且清理探针 /
坏后端 ok:false / 超时）、鉴权、路由注册。路由函数直测（asyncio 调用，管理员
用 SimpleNamespace 代替 User——`_require_admin` 只读 `.role`）。
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException

sys.path.insert(0, "server")

from user_platform.marketplace import storage, storage_admin, storage_config  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402

_ADMIN = SimpleNamespace(role="admin")
_LOCAL_USER = SimpleNamespace(role="user")


class _FakeConfigStore:
    """CONFIG_STORE 替身：进程内 blob（与 test_marketplace_storage_backends 同款）。"""

    blob: dict = {}

    def read_main(self):
        return dict(self.blob)

    async def read_main_async(self):
        return dict(self.blob)

    async def write_main_async(self, blob):
        _FakeConfigStore.blob = dict(blob)

    def write_main(self, blob):
        _FakeConfigStore.blob = dict(blob)


@pytest.fixture()
def config_store(monkeypatch):
    _FakeConfigStore.blob = {}
    import config as root_config

    monkeypatch.setattr(root_config, "CONFIG_STORE", _FakeConfigStore(), raising=False)
    if "config" in sys.modules:
        monkeypatch.setattr(sys.modules["config"], "CONFIG_STORE", _FakeConfigStore(), raising=False)
    return _FakeConfigStore


def _s3_entry(**over):
    entry = {
        "id": "s3-main", "type": "s3", "endpoint_url": "https://s3.example.com",
        "bucket": "bkt", "access_key_id": "AKIA", "secret_access_key": "supersecret",
    }
    entry.update(over)
    return entry


# ── config 读 / 模块矩阵 ──────────────────────────────────────────────────────


def test_config_view_has_official_and_module_matrix(config_store):
    view = asyncio.run(storage_admin.get_config(_ADMIN))
    # 官方源恒在且 builtin。
    official = [s for s in view["sources"] if s["id"] == "official"]
    assert official and official[0]["builtin"] is True
    # 模块矩阵九行，缺省全 official。
    assert set(view["modules_all"]) == {
        "mcp", "plugins", "skills", "channels", "prompts",
        "node-versions", "mobile-versions", "device-control-versions", "server-versions",
    }
    assert all(v == "official" for v in view["modules"].values())


def test_set_module_source_roundtrip_and_zones_sync(config_store):
    asyncio.run(storage_config.upsert_source(_s3_entry()))
    result = asyncio.run(
        storage_admin.set_module_source("node-versions", {"source_id": "s3-main"}, _ADMIN)
    )
    assert result["config"]["modules"]["node-versions"] == "s3-main"
    # 同 zone 的运行真相（zones）同步换算。
    cfg = asyncio.run(storage_config.get_config_async())
    assert cfg["zones"]["control"] == "s3-main"
    # 未知模块 / 未知源 → 400。
    with pytest.raises(HTTPException) as exc:
        asyncio.run(storage_admin.set_module_source("nope", {"source_id": "s3-main"}, _ADMIN))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):
        asyncio.run(storage_admin.set_module_source("mcp", {"source_id": "ghost"}, _ADMIN))


# ── 源 CRUD ──────────────────────────────────────────────────────────────────


def test_source_crud_and_official_protection(config_store):
    asyncio.run(storage_admin.upsert_source(_s3_entry(), _ADMIN))
    view = asyncio.run(storage_admin.get_config(_ADMIN))
    custom = [s for s in view["sources"] if not s["builtin"]]
    assert [s["id"] for s in custom] == ["s3-main"]
    assert custom[0]["secret_access_key"] == "__set__"
    import json
    assert "supersecret" not in json.dumps(view)

    # 同 id 覆盖 + 凭据留空保留旧值。
    asyncio.run(storage_admin.upsert_source({**_s3_entry(), "bucket": "bkt2", "secret_access_key": ""}, _ADMIN))
    pub = asyncio.run(storage_config.get_source_config_public("s3-main"))
    assert pub["bucket"] == "bkt2" and pub["secret_access_key"] == "__set__"

    # official 不可写 / 不可删。
    with pytest.raises(HTTPException) as exc:
        asyncio.run(storage_admin.upsert_source({"id": "official", "type": "github", "repo_url": "x"}, _ADMIN))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):
        asyncio.run(storage_admin.remove_source("official", _ADMIN))

    # 被模块绑定 → 拒删；解绑后可删。
    asyncio.run(storage_admin.set_module_source("mcp", {"source_id": "s3-main"}, _ADMIN))
    with pytest.raises(HTTPException) as exc2:
        asyncio.run(storage_admin.remove_source("s3-main", _ADMIN))
    assert exc2.value.status_code == 400 and "仍被 zone 绑定" in str(exc2.value.detail)
    asyncio.run(storage_admin.set_module_source("mcp", {"source_id": ""}, _ADMIN))
    result = asyncio.run(storage_admin.remove_source("s3-main", _ADMIN))
    assert result["ok"] is True
    assert not [s for s in result["config"]["sources"] if not s["builtin"]]


def test_upsert_rejects_invalid_entry(config_store):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(storage_admin.upsert_source({"id": "bad", "type": "nope"}, _ADMIN))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):
        asyncio.run(storage_admin.upsert_source({"type": "s3"}, _ADMIN))  # 缺 id


# ── 连通性测试 ───────────────────────────────────────────────────────────────


def test_source_test_unconfigured_and_transient(config_store):
    # 未配置：_resolve_backend 抛 StorageError → 404。
    with pytest.raises(HTTPException) as exc:
        asyncio.run(storage_admin.test_source("ghost", _ADMIN))
    assert exc.value.status_code == 404


def test_source_test_official_uses_github_storage(config_store, monkeypatch):
    calls: list[str] = []

    class _FakeGithub:
        async def write_json(self, path, data, message):
            calls.append("write")
        async def read_json_or_none(self, path, *, use_cache=True):
            return ({"ts": None}, "sha")  # 与 probe 载荷不一致 → ok:false
        async def delete_file(self, path, message):
            calls.append("delete")
            return True

    monkeypatch.setattr(storage, "GitHubContentsStorage", lambda: _FakeGithub())
    result = asyncio.run(storage_admin.test_source("official", _ADMIN))
    # 走的是 GitHubContentsStorage 探针（write 被调用），读回不一致 → ok:false。
    assert calls == ["write"]
    assert result["ok"] is False


def test_source_test_ok_and_cleans_probe(config_store, tmp_path, monkeypatch):
    from user_platform.marketplace.storage_local import LocalDirStorage

    asyncio.run(storage_config.upsert_source({"id": "local-main", "type": "local", "root_dir": str(tmp_path)}))
    monkeypatch.setattr(storage, "_new_storage_for", lambda entry: LocalDirStorage(entry))
    result = asyncio.run(storage_admin.test_source("local-main", _ADMIN))
    assert result["ok"] is True, result
    assert result["latency_ms"] >= 0
    probe_dir = tmp_path / storage_admin._PROBE_DIR
    assert probe_dir.is_dir() and not any(probe_dir.iterdir())


def test_source_test_failure_returns_ok_false(config_store, monkeypatch):
    class _Boom:
        async def write_json(self, path, data, message):
            raise StorageError("boom 写失败")

    monkeypatch.setattr(
        storage, "_resolve_backend", lambda source_id: _async_return({"id": "bad", "type": "local"})
    )
    monkeypatch.setattr(storage, "_new_storage_for", lambda entry: _Boom())
    result = asyncio.run(storage_admin.test_source("bad", _ADMIN))
    assert result["ok"] is False
    assert "boom" in result["error"]
    assert "latency_ms" in result


def _async_return(value):
    fut = asyncio.Future()
    fut.set_result(value)
    return fut


def test_source_test_timeout(config_store, monkeypatch):
    class _Slow:
        async def write_json(self, path, data, message):
            await asyncio.sleep(1)

    monkeypatch.setattr(
        storage, "_resolve_backend", lambda source_id: _async_return({"id": "slow", "type": "local"})
    )
    monkeypatch.setattr(storage, "_new_storage_for", lambda entry: _Slow())
    monkeypatch.setattr(storage_admin, "_PROBE_TIMEOUT_SECONDS", 0.05)
    result = asyncio.run(storage_admin.test_source("slow", _ADMIN))
    assert result["ok"] is False and result["error"] == "timeout"


# ── 鉴权与路由注册 ────────────────────────────────────────────────────────────


def test_require_admin_rejects_non_admin():
    asyncio.run(_require_admin_ok(_ADMIN))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_require_admin_ok(_LOCAL_USER))
    assert exc.value.status_code == 403


async def _require_admin_ok(user):
    from user_platform.marketplace.routes import _require_admin

    return await _require_admin(user)


def test_router_registered_paths():
    app = FastAPI()
    app.include_router(storage_admin.router)
    paths = {r.path for r in app.routes}
    for expected in (
        "/api/v1/marketplace/storage/config",
        "/api/v1/marketplace/storage/config/modules/{module}",
        "/api/v1/marketplace/storage/sources",
        "/api/v1/marketplace/storage/sources/{source_id}",
        "/api/v1/marketplace/storage/sources/{source_id}/test",
    ):
        assert expected in paths, expected