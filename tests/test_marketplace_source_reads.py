"""统一源模型的消费读侧回归：consumer_cache / channel_catalog / server catalog
的 version.json 拉取都按「模块绑定的源」读，不再走 consumer raw 坐标。

Track R3 的核心断言：
1. path → 模块推导：modules/<m>/… → m；<kind>-releases/… → kind 对应模块；
   marker（marketplace.json）回落 official（官方聚合面）；
2. 严格读：所选源读失败就是失败，不回落官方源；
3. 404 缓存 / stale 保留语义照旧（GitClientError 口径兼容 StorageError）；
4. server catalog（node 线）经 module_storage("node-versions") 读。
"""
from __future__ import annotations

import asyncio
import sys

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import consumer_cache  # noqa: E402
from user_platform.marketplace import storage as mp_storage  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402


class _FakeSource:
    """假 MarketStorage：记录调用路径，可配置 404 / 异常 / 数据。"""

    def __init__(self, files: dict[str, dict] | None = None, *, fail: bool = False):
        self.files = files or {}
        self.fail = fail
        self.reads: list[str] = []

    async def read_json(self, path: str, *, use_cache: bool = True):
        self.reads.append(path)
        if self.fail:
            raise StorageError("fake source unavailable")
        if path not in self.files:
            raise StorageError(f"GET {path} returned HTTP 404")
        return self.files[path], "sha"

    async def read_json_or_none(self, path: str, *, use_cache: bool = True):
        try:
            return await self.read_json(path, use_cache=use_cache)
        except StorageError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise


@pytest.fixture()
def clear_cache():
    consumer_cache._cache.clear()
    yield
    consumer_cache._cache.clear()


def _bind_modules(monkeypatch, mapping: dict[str, _FakeSource]):
    """把 storage.module_storage 钉到 mapping（缺省键回落 official 假源）。"""

    def factory(module: str):
        if module in mapping:
            return mapping[module]
        return mapping.get("official") or next(iter(mapping.values()))

    monkeypatch.setattr(mp_storage, "module_storage", factory, raising=False)


def _bind_marker(monkeypatch, src: _FakeSource):
    """marker（marketplace.json）的源绑定：R2 落地前走 meta_storage()（缺省=
    官方仓，行为等价）；R2 落地后实现侧会切 official 源，此处打点保持有效。"""
    monkeypatch.setattr(mp_storage, "meta_storage", lambda: src)


def test_path_module_resolution(monkeypatch, clear_cache):
    """modules/<m>/ → m；<kind>-releases/ → kind 模块；marker → official。"""
    mcp_src = _FakeSource({"modules/mcp/index.json": {"items": []}})
    node_src = _FakeSource({"node-releases/version.json": {"version": "1.0.0"}})
    official_src = _FakeSource({"marketplace.json": {"modules": ["mcp"]}})
    _bind_modules(monkeypatch, {"mcp": mcp_src, "node-versions": node_src})
    _bind_marker(monkeypatch, official_src)

    data, _ = asyncio.run(consumer_cache.get_raw("modules/mcp/index.json", fresh=True))
    assert data == {"items": []} and mcp_src.reads == ["modules/mcp/index.json"]
    data, _ = asyncio.run(consumer_cache.get_raw("node-releases/version.json", fresh=True))
    assert data["version"] == "1.0.0" and node_src.reads == ["node-releases/version.json"]
    data, _ = asyncio.run(consumer_cache.get_raw("marketplace.json", fresh=True))
    assert data == {"modules": ["mcp"]} and official_src.reads == ["marketplace.json"]


def test_strict_read_no_official_fallback(monkeypatch, clear_cache):
    """所选源读失败即失败（自定义源坏了不回落 official）——读严格。"""
    broken = _FakeSource(fail=True)
    official = _FakeSource({"modules/mcp/index.json": {"items": []}})
    _bind_modules(monkeypatch, {"mcp": broken, "official": official})
    with pytest.raises(Exception):
        asyncio.run(consumer_cache.get_raw("modules/mcp/index.json", fresh=True))
    assert official.reads == []


def test_404_cached_and_stale_kept(monkeypatch, clear_cache):
    """404 进缓存（确认不存在）；TTL 过期 + 源故障时旧快照降级 stale 返回。"""
    src = _FakeSource({"modules/skills/index.json": {"items": [1]}})
    _bind_modules(monkeypatch, {"skills": src})
    data, stale = asyncio.run(consumer_cache.get_raw("modules/skills/index.json", fresh=True))
    assert data == {"items": [1]} and stale is False
    # 命中缓存（不再打源）
    data, stale = asyncio.run(consumer_cache.get_raw("modules/skills/index.json"))
    assert stale is False and src.reads == ["modules/skills/index.json"]
    # TTL 过期（条目仍在缓存）+ 源故障 → 旧快照 stale 返回（不 blank、不抛）。
    # _item_ttl_seconds 有 max(30,…) 下限，直接让 _get_entry 视条目为过期。
    src.fail = True
    real_get_entry = consumer_cache._get_entry
    consumer_cache._get_entry = lambda path, now=None: (False, None)
    try:
        data, stale = asyncio.run(consumer_cache.get_raw("modules/skills/index.json"))
    finally:
        consumer_cache._get_entry = real_get_entry
    assert data == {"items": [1]} and stale is True
    # 源恢复；prompts 路径 404（factory 回落同一假源，任何未配路径都 404）
    src.fail = False
    with pytest.raises(Exception):
        asyncio.run(consumer_cache.get_raw("modules/prompts/index.json", fresh=True))
    # 404 已入缓存：第二次读命中「确认不存在」，不再打源
    data, stale = asyncio.run(consumer_cache.get_raw("modules/prompts/index.json"))
    assert data is None and stale is False
    assert src.reads.count("modules/prompts/index.json") == 1


def test_channel_catalog_reads_channels_module(monkeypatch, clear_cache):
    """channel_catalog._fetch_json 走 channels 模块的源。"""
    from user_platform.marketplace import channel_catalog

    ch_src = _FakeSource({"modules/channels/index.json": {"items": [{"id": "a"}]}})
    _bind_modules(monkeypatch, {"channels": ch_src})
    data = asyncio.run(channel_catalog._fetch_json("modules/channels/index.json"))
    assert data == {"items": [{"id": "a"}]}
    assert ch_src.reads == ["modules/channels/index.json"]


def test_node_catalog_reads_node_versions_module(monkeypatch):
    """node_release_catalog._fetch_from_repo 走 node-versions 模块的源（严格读）。"""
    import node_release_catalog as nrc

    node_src = _FakeSource({"node-releases/version.json": {"version": "2.0.0", "assets": []}})
    _bind_modules(monkeypatch, {"node-versions": node_src})
    data = asyncio.run(nrc._fetch_from_repo())
    assert data["version"] == "2.0.0"
    assert node_src.reads == ["node-releases/version.json"]

    # 源故障 → RuntimeError（与旧 raw 非 200 同型），不回落 official
    node_src.fail = True
    with pytest.raises(RuntimeError):
        asyncio.run(nrc._fetch_from_repo())


def test_no_module_storage_fallback_meta(monkeypatch, clear_cache):
    """R2 契约未落地（storage 无 module_storage）时回落 meta 主源——行为与旧
    consumer raw 一致，部署升级无感。"""
    class _HasNoFactory:
        pass

    monkeypatch.setattr(
        mp_storage, "module_storage", None, raising=False,
    )
    meta_src = _FakeSource({"modules/mcp/index.json": {"items": []}})
    monkeypatch.setattr(mp_storage, "meta_storage", lambda: meta_src)
    data, _ = asyncio.run(consumer_cache.get_raw("modules/mcp/index.json", fresh=True))
    assert data == {"items": []}
