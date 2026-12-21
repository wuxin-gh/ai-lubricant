"""统一源模型（Track R2）：按模块路由 + marker 按源 + 镜像按源条目。

三块：
1. ``module_storage`` / ``module_release_backend`` 路由（official→内置；自定义→条目实例化）；
2. publisher marker 按源视角（每个源一份 marketplace.json，modules = 绑定∩已填充）；
3. ``schedule_mirror_for_source`` 按源条目 ``mirror`` 字段复制。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import storage  # noqa: E402
from user_platform.marketplace import storage_config  # noqa: E402
from user_platform.marketplace import storage_mirror  # noqa: E402
from user_platform.marketplace import publisher  # noqa: E402
from user_platform.marketplace.validator import index_summary  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402
from user_platform.marketplace.storage_s3 import S3ReleaseBackend, S3Storage  # noqa: E402


def _patch_sources(monkeypatch, module_map: dict[str, str], entries: dict[str, dict]):
    """按钉死契约 monkeypatch storage_config 的三个读口（raising=False 兼容 R1 未落地）。"""
    monkeypatch.setattr(
        storage_config, "get_module_source",
        lambda module: module_map.get(module, "official"), raising=False,
    )
    monkeypatch.setattr(
        storage_config, "get_source_config",
        lambda source_id: entries.get(source_id), raising=False,
    )

    async def fake_sources_config():
        return {"sources": list(entries.values()), "modules": dict(module_map)}

    monkeypatch.setattr(
        storage_config, "get_sources_config_async", fake_sources_config, raising=False,
    )


# ── module_storage / module_release_backend 路由 ─────────────────────────────


def test_module_storage_defaults_to_builtin_github(monkeypatch):
    _patch_sources(monkeypatch, {}, {})
    assert isinstance(storage.module_storage("mcp"), storage.GitHubContentsStorage)
    assert storage.module_source_id("skills") == "official"


def test_module_storage_routes_to_configured_source(monkeypatch, tmp_path):
    entry = {"id": "s3-a", "type": "s3", "endpoint_url": "https://s3.example.com",
             "bucket": "bkt", "access_key_id": "AK", "secret_access_key": "SK"}
    _patch_sources(monkeypatch, {"mcp": "s3-a"}, {"s3-a": entry})
    st = storage.module_storage("mcp")
    assert isinstance(st, S3Storage)
    assert storage.module_source_id("mcp") == "s3-a"
    # 未绑定的模块仍走内置。
    assert isinstance(storage.module_storage("prompts"), storage.GitHubContentsStorage)


def test_module_release_backend_maps_kind_and_rejects_non_release(monkeypatch, tmp_path):
    entry = {"id": "s3-c", "type": "s3", "endpoint_url": "https://s3.example.com",
             "bucket": "bkt", "access_key_id": "AK", "secret_access_key": "SK"}
    _patch_sources(monkeypatch, {"node-versions": "s3-c"}, {"s3-c": entry})
    backend = storage.module_release_backend("node-versions")
    assert isinstance(backend, S3ReleaseBackend)
    assert backend.backend_id == "s3-c"
    assert backend.release_tag("20260101-0000") == "node-v20260101-0000"
    with pytest.raises(StorageError):
        storage.module_release_backend("mcp")


def test_custom_github_source_instantiation(monkeypatch):
    entry = {"id": "gh2", "type": "github", "github_owner": "o", "github_repo": "r",
             "github_token": "t", "github_branch": "dev"}
    _patch_sources(monkeypatch, {"channels": "gh2", "node-versions": "gh2"}, {"gh2": entry})

    st = storage.module_storage("channels")
    assert isinstance(st, storage.GitHubRepoStorage)
    assert st._settings.github_owner == "o"  # noqa: SLF001 - 测试读私有坐标
    assert st._settings.github_branch == "dev"  # noqa: SLF001

    backend = storage.module_release_backend("node-versions")
    assert isinstance(backend, storage.GitHubRepoReleaseBackend)
    assert backend.release_tag("1.0.0") == "node-v1.0.0"
    assert backend.release_name("1.0.0") == "节点程序套件 v1.0.0"
    assert backend.settings.github_owner == "o"
    assert backend.settings.github_repo == "r"
    assert backend.enabled is True


def test_read_strict_no_fallback(monkeypatch):
    """读严格：绑定的源条目不存在 → 显式 StorageError，绝不回落 official。"""
    _patch_sources(monkeypatch, {"mcp": "ghost"}, {})
    with pytest.raises(StorageError):
        storage.module_storage("mcp")


# ── publisher marker 按源 ────────────────────────────────────────────────────


class _FakeGitClient:
    def __init__(self):
        self.json_files: dict[str, dict] = {}
        self.deletes: list[str] = []

    async def read_json_or_none(self, path, use_cache: bool = True):
        if path in self.json_files:
            return (self.json_files[path], "sha")
        return None

    async def write_json(self, path, payload, message):
        self.json_files[path] = payload

    async def write_bytes(self, path, data, message):
        pass

    async def delete_file(self, path, message):
        self.deletes.append(path)
        self.json_files.pop(path, None)
        return True


class _FakeStore:
    def __init__(self, modules: list[str]):
        self._modules = modules

    async def list_item_ids(self, module):
        return set()

    async def get_item(self, module, item_id):
        return None

    async def list_summaries(self, module):
        if module not in self._modules:
            return []
        manifest = _manifest(module)
        return [index_summary(module, manifest)]

    async def list_manifests(self, module, *, include_hidden=True):
        return []

    async def populated_modules(self):
        return list(self._modules)


def _manifest(module: str) -> dict:
    return {
        "schema": "ai-lubricant.channel-template/v1", "id": f"local.{module}",
        "name": f"local.{module}", "display_name": module.upper(), "version": "1.0.0",
        "summary": "s", "kind": "channel_template", "status": "published",
        "resource": {
            "type": "channel_template",
            "channel": {"name": module.upper(), "base_url": "https://api.example.com/v1",
                        "chat_protocols": [{"enabled": True, "protocol": "openai", "path": "/x"}]},
            "freeze_policy": {"enabled": True, "rules": []},
        },
    }


@pytest.fixture()
def invalidate_spy(monkeypatch):
    calls: list[str] = []

    class _CC:
        @staticmethod
        def invalidate(module=None):
            calls.append(f"mod:{module}")

        @staticmethod
        def invalidate_marker():
            calls.append("marker")

    import user_platform.marketplace.consumer_cache as cc

    monkeypatch.setattr(cc, "invalidate", _CC.invalidate)
    monkeypatch.setattr(cc, "invalidate_marker", _CC.invalidate_marker)
    return calls


def test_publisher_marker_scoped_to_source(invalidate_spy, monkeypatch):
    """两模块绑两源：各源 marker 只含绑定到自己的已填充模块，互不覆盖。"""
    module_map = {"channels": "sB", "skills": "sB", "prompts": "sA"}
    _patch_sources(monkeypatch, module_map, {})
    store = _FakeStore(["channels", "skills", "prompts"])

    client_b = _FakeGitClient()
    asyncio.run(publisher._publish_module_locked(
        store, client_b, "channels", [], source_id="sB",
    ))
    assert client_b.json_files["marketplace.json"]["modules"] == ["channels", "skills"]

    client_a = _FakeGitClient()
    asyncio.run(publisher._publish_module_locked(
        store, client_a, "prompts", [], source_id="sA",
    ))
    assert client_a.json_files["marketplace.json"]["modules"] == ["prompts"]


def test_publisher_marker_skips_when_unchanged(invalidate_spy, monkeypatch):
    module_map = {"channels": "official"}
    _patch_sources(monkeypatch, module_map, {})
    store = _FakeStore(["channels"])
    client = _FakeGitClient()
    client.json_files["marketplace.json"] = {
        "schema": "ai-lubricant.market.v1", "modules": ["channels"], "updated_at": "x",
    }
    asyncio.run(publisher._publish_module_locked(
        store, client, "channels", [], source_id="official",
    ))
    # 集合一致：marker 不重写（updated_at 保持原值）。
    assert client.json_files["marketplace.json"]["updated_at"] == "x"


# ── schedule_mirror_for_source（按源条目 mirror 字段）────────────────────────


def test_schedule_mirror_for_source_copies(monkeypatch, tmp_path):
    entries = {
        "sA": {"id": "sA", "type": "local", "root_dir": str(tmp_path / "a"), "mirror": "mB"},
        "mB": {"id": "mB", "type": "local", "root_dir": str(tmp_path / "b")},
    }
    _patch_sources(monkeypatch, {}, entries)

    async def run():
        storage_mirror.schedule_mirror_for_source("sA", "items/x.json", b'{"k":1}')
        await storage_mirror.drain_mirror_queue()

    asyncio.run(run())
    dest = Path(tmp_path / "b" / "items" / "x.json")
    assert dest.is_file()
    assert dest.read_bytes() == b'{"k":1}'


def test_schedule_mirror_for_source_no_mirror_noop(monkeypatch, tmp_path):
    entries = {"solo": {"id": "solo", "type": "local", "root_dir": str(tmp_path / "o")}}
    _patch_sources(monkeypatch, {}, entries)

    async def run():
        storage_mirror.schedule_mirror_for_source("solo", "a.bin", b"1")
        await storage_mirror.drain_mirror_queue()

    asyncio.run(run())
    assert not (tmp_path / "o" / "a.bin").exists()


def test_schedule_mirror_for_source_builtin_is_noop(monkeypatch):
    _patch_sources(monkeypatch, {}, {})
    # official 内置源无 mirror 字段 → no-op（不查配置层、不抛）。
    storage_mirror.schedule_mirror_for_source("official", "a.bin", b"1")
    asyncio.run(storage_mirror.drain_mirror_queue())
