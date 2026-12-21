"""市场存储统一源模型（storage_config.py）的行为回归。

覆盖定稿模型：
1. 官方源合成（env 解析、脱敏）与 builtin 保护（不可写/不可删）；
2. 自定义 GitHub 仓库源（repo_url → owner/repo 解析，type=github 注册）；
3. 模块→源矩阵：按模块独立绑定（同 zone 兄弟模块不跟随）、缺省 official、
   未知模块/未知源拒绝；
4. mirror 字段：存在性校验、自引拒绝、被镜像引用拒删；
5. 迁移：旧 blob（marketplace_storage 的 backends+zones）读时合成源模型；
6. 旧 shim：get_config_async 投影、set_zone 写矩阵、get_zone_binding 反推；
7. 同步读出口（get_module_source / get_source_config）——storage.py 探测用。
"""
from __future__ import annotations

import asyncio
import sys

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import storage_config  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402

_CFG_KEY = storage_config._CONFIG_KEY


class _FakeConfigStore:
    """CONFIG_STORE 替身：进程内 blob。"""

    blob: dict = {}

    def read_main(self):
        return dict(self.blob)

    async def read_main_async(self):
        return dict(self.blob)

    def write_main(self, blob):
        _FakeConfigStore.blob = dict(blob)

    async def write_main_async(self, blob):
        _FakeConfigStore.blob = dict(blob)


@pytest.fixture()
def config_store(monkeypatch):
    _FakeConfigStore.blob = {}
    import config as root_config

    monkeypatch.setattr(root_config, "CONFIG_STORE", _FakeConfigStore(), raising=False)
    if "config" in sys.modules:
        monkeypatch.setattr(sys.modules["config"], "CONFIG_STORE", _FakeConfigStore(), raising=False)
    return _FakeConfigStore


def _s3(**over):
    entry = {
        "id": "s3-main", "type": "s3", "endpoint_url": "https://s3.example.com",
        "bucket": "bkt", "access_key_id": "AKIA", "secret_access_key": "supersecret",
    }
    entry.update(over)
    return entry


def _local(sid: str, root: str, **over):
    entry = {"id": sid, "type": "local", "root_dir": root}
    entry.update(over)
    return entry


# ── 官方源合成 / builtin 保护 ────────────────────────────────────────────────


def test_official_source_is_synthesized(config_store):
    off = storage_config.official_source()
    assert off["id"] == "official" and off["builtin"] is True
    assert off["type"] == "github"
    # token 只报状态，不明文。
    assert off["github_token"] in ("__set__", "")


def test_official_is_immutable_and_undeletable(config_store):
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_source({"id": "official", "type": "github", "repo_url": "x"}))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.remove_source("official"))
    # github 保留名同样拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_source({"id": "github", "type": "local", "root_dir": "/x"}))


# ── 自定义 GitHub 仓库源 ─────────────────────────────────────────────────────


def test_custom_github_source_parses_repo_url(config_store):
    entry = asyncio.run(storage_config.upsert_source({
        "id": "my-gh", "type": "github",
        "repo_url": "https://github.com/acme/my-market", "github_token": "tok",
    }))
    assert entry["builtin"] is False
    assert entry["github_token"] == "__set__"  # 对外脱敏
    plain = asyncio.run(storage_config.get_source_config_async("my-gh"))
    assert plain["github_owner"] == "acme"
    assert plain["github_repo"] == "my-market"
    assert plain["github_branch"] == "main"  # 缺省分支
    assert plain["github_token"] == "tok"  # 内部明文


def test_custom_github_source_requires_repo_url(config_store):
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_source({"id": "g", "type": "github"}))


# ── 模块→源矩阵 ─────────────────────────────────────────────────────────────


def test_module_binding_is_independent_per_module(config_store):
    """定稿语义：MCP→A、Skill→B 各自独立，同 zone 兄弟模块不跟随。"""
    asyncio.run(storage_config.upsert_source(_local("src-a", "/tmp/a")))
    asyncio.run(storage_config.upsert_source(_local("src-b", "/tmp/b")))
    asyncio.run(storage_config.set_module_source("mcp", "src-a"))
    asyncio.run(storage_config.set_module_source("skills", "src-b"))
    cfg = asyncio.run(storage_config.get_sources_config_async())
    assert cfg["modules"]["mcp"] == "src-a"
    assert cfg["modules"]["skills"] == "src-b"
    # 未绑定的同 zone 模块仍 official。
    assert cfg["modules"]["prompts"] == "official"
    assert cfg["modules"]["node-versions"] == "official"


def test_module_binding_default_and_validation(config_store):
    cfg = asyncio.run(storage_config.get_sources_config_async())
    assert set(cfg["modules"].keys()) == set(storage_config.MODULES)
    assert all(v == "official" for v in cfg["modules"].values())
    # 空串回落 official。
    asyncio.run(storage_config.set_module_source("mcp", ""))
    assert asyncio.run(storage_config.get_module_source_async("mcp")) == "official"
    # 未知模块 / 未知源拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.set_module_source("nope", "official"))
    asyncio.run(storage_config.upsert_source(_local("real", "/tmp/r")))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.set_module_source("mcp", "ghost"))


# ── mirror 字段 ─────────────────────────────────────────────────────────────


def test_mirror_must_exist_and_not_self(config_store):
    asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a")))
    asyncio.run(storage_config.upsert_source(_local("b", "/tmp/b")))
    # 有效镜像。
    entry = asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a", mirror="b")))
    assert entry["mirror"] == "b"
    # 自引拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a", mirror="a")))
    # 不存在拒绝。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a", mirror="ghost")))
    # official 可作为镜像目标。
    asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a", mirror="official")))


def test_remove_rejected_when_mirror_referenced(config_store):
    asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a")))
    asyncio.run(storage_config.upsert_source(_local("b", "/tmp/b")))
    asyncio.run(storage_config.upsert_source(_local("a", "/tmp/a", mirror="b")))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.remove_source("b"))


# ── 旧 blob 迁移 ────────────────────────────────────────────────────────────


def test_legacy_blob_migrates_to_source_model(config_store):
    config_store.blob = {
        "marketplace_storage": {
            "backends": [_s3(), _local("loc", "/tmp/loc")],
            "zones": {"meta": "s3-main", "mcp-skill": "loc", "control": "s3-main"},
        }
    }
    cfg = asyncio.run(storage_config.get_sources_config_async())
    ids = {s["id"] for s in cfg["sources"]}
    assert "s3-main" in ids and "loc" in ids
    assert cfg["modules"]["mcp"] == "s3-main"  # meta zone → 内容模块
    assert cfg["modules"]["node-versions"] == "s3-main"  # control zone → 发行模块
    # 迁移是读时的，不写回旧 key。
    assert "marketplace_sources" not in config_store.blob


# ── 旧 shim ────────────────────────────────────────────────────────────────


def test_legacy_shims_project_module_matrix(config_store):
    asyncio.run(storage_config.upsert_backend(_local("prim", "/tmp/p")))
    asyncio.run(storage_config.upsert_backend(_local("mirr", "/tmp/m")))
    asyncio.run(storage_config.set_zone("control", "prim,mirr"))
    cfg = asyncio.run(storage_config.get_config_async())
    # zones 投影（control 组的主源 + 镜像）。
    assert cfg["zones"]["control"] == "prim,mirr"
    # 模块矩阵被写入。
    assert cfg["modules"]["node-versions"] == "prim"
    # get_zone_binding 反推。
    primary, mirrors = storage_config.get_zone_binding("control")
    assert primary == "prim" and mirrors == ("mirr",)
    # 空串回落 github。
    asyncio.run(storage_config.set_zone("control", ""))
    assert asyncio.run(storage_config.get_config_async())["zones"]["control"] == "github"


def test_legacy_remove_backend_still_guards_binding(config_store):
    asyncio.run(storage_config.upsert_backend(_local("x", "/tmp/x")))
    asyncio.run(storage_config.set_module_source("mcp", "x"))
    with pytest.raises(StorageError):
        asyncio.run(storage_config.remove_backend("x"))
    asyncio.run(storage_config.set_module_source("mcp", ""))
    result = asyncio.run(storage_config.remove_backend("x"))
    assert not [s for s in result["sources"] if not s["builtin"]]


# ── 同步读出口（storage.py 探测）────────────────────────────────────────────


def test_sync_readers_for_registry(config_store):
    asyncio.run(storage_config.upsert_source(_local("sync-src", "/tmp/s")))
    asyncio.run(storage_config.set_module_source("channels", "sync-src"))
    # 同步读：默认 official / 已绑定源。
    assert storage_config.get_module_source("mcp") == "official"
    assert storage_config.get_module_source("channels") == "sync-src"
    # 同步明文条目。
    entry = storage_config.get_source_config("sync-src")
    assert entry is not None and entry["root_dir"] == "/tmp/s"
    # 内置源同步读返回 None（调用方按内置实现实例化）。
    assert storage_config.get_source_config("official") is None
    assert storage_config.get_source_config("github") is None
    # 未知模块拒绝。
    with pytest.raises(StorageError):
        storage_config.get_module_source("nope")
