"""absolute_download_url（storage relay 相对地址绝对化）与消费面接线的行为回归。

三态：github 等完整 https 直链原样；相对 relay 路径 + origin（base 参数或 env）
→ 绝对；两者皆空 → 保持相对（消费端需配 MARKETPLACE_STORAGE_PUBLIC_URL）。
接线面：``_collect_install_assets``（安装脚本资产收集）与 ``upgrade_node`` 的
target/探测 URL 构造（nodes_service），``node_release_sync._absolute_url``（服务端
自动下载）。github 行为逐字节不变是回归红线。
"""
from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "server")

from user_platform.marketplace import urls  # noqa: E402

# ── absolute_download_url 三态 ────────────────────────────────────────────────


def test_https_direct_link_passes_through():
    """github / public_base 直链（完整 URL）原样返回，逐字节不变。"""
    asset = {"download_url": "https://github.com/o/r/releases/download/v1/a.bin"}
    assert urls.absolute_download_url(asset) == asset["download_url"]
    asset_gitee = {"download_url": "https://gitee.com/o/r/raw/main/x.bin"}
    assert urls.absolute_download_url(asset_gitee) == asset_gitee["download_url"]


def test_relative_relay_url_becomes_absolute_with_base(monkeypatch):
    """相对 relay 路径 + base 参数 → 绝对地址。"""
    monkeypatch.setattr(urls, "storage_public_base", lambda: "")  # 排除 env 干扰
    asset = {
        "download_url": "/api/v1/public/storage/s3-main/control/node-releases/v1/files/a.bin",
    }
    got = urls.absolute_download_url(asset, base="https://gw.example.com")
    assert got == "https://gw.example.com/api/v1/public/storage/s3-main/control/node-releases/v1/files/a.bin"


def test_relative_relay_url_uses_env_origin(monkeypatch):
    """base 未传时回落 env origin（storage_public_base）。"""
    monkeypatch.setattr(urls, "storage_public_base", lambda: "https://env.example.com/")
    asset = {"download_url": urls.STORAGE_RELAY_PREFIX + "/b1/control/k.bin"}
    got = urls.absolute_download_url(asset)
    assert got == "https://env.example.com/api/v1/public/storage/b1/control/k.bin"


def test_relative_relay_url_stays_relative_without_origin(monkeypatch):
    """env 也未配 → 保持相对路径（部署需显式配 MARKETPLACE_STORAGE_PUBLIC_URL
    才能让远程消费端下载非 github 资产；服务端回环仍可用）。"""
    monkeypatch.setattr(urls, "storage_public_base", lambda: "")
    asset = {"download_url": urls.STORAGE_RELAY_PREFIX + "/b1/control/k.bin"}
    assert urls.absolute_download_url(asset) == urls.STORAGE_RELAY_PREFIX + "/b1/control/k.bin"


def test_empty_download_url_renders_from_storage_fields(monkeypatch):
    """download_url 为空但带 storage_backend/zone/storage_key → 按中转约定渲染。"""
    monkeypatch.setattr(urls, "storage_public_base", lambda: "https://env.example.com")
    asset = {"storage_backend": "s3-main", "zone": "control", "storage_key": "k/v/a.bin"}
    got = urls.absolute_download_url(asset)
    assert got == "https://env.example.com/api/v1/public/storage/s3-main/control/k/v/a.bin"


def test_empty_asset_returns_empty():
    assert urls.absolute_download_url(None) == ""
    assert urls.absolute_download_url({}) == ""


# ── 接线面：node_release_sync（服务端自动下载）─────────────────────────────────


def test_node_release_sync_absolute_url(monkeypatch):
    import node_release_sync as nrs

    monkeypatch.setattr(urls, "storage_public_base", lambda: "https://env.example.com")
    asset = {"download_url": urls.STORAGE_RELAY_PREFIX + "/b1/control/k.bin"}
    assert nrs._absolute_url(asset) == "https://env.example.com/api/v1/public/storage/b1/control/k.bin"
    # github 直链原样
    gh = {"download_url": "https://github.com/o/r/releases/download/v1/a.bin"}
    assert nrs._absolute_url(gh) == gh["download_url"]
    # 依赖异常兜底：把 helper 打成抛错，回落原 download_url
    def _boom(a):
        raise RuntimeError("boom")

    monkeypatch.setattr("user_platform.marketplace.urls.absolute_download_url", _boom)
    assert nrs._absolute_url(asset) == urls.STORAGE_RELAY_PREFIX + "/b1/control/k.bin"


# ── 接线面：_collect_install_assets（安装脚本资产收集）─────────────────────────


def _fake_catalog(monkeypatch, assets: list[dict]):
    """node_release_catalog.get_latest_release 返回给定 assets 的假 catalog。"""
    import node_release_catalog as nrc

    async def fake_latest():
        return {"version": "v-test", "assets": assets}

    monkeypatch.setattr(nrc, "get_latest_release", fake_latest)


def test_collect_install_assets_rewrites_relay_url(monkeypatch, tmp_path):
    """非 github 资产（相对 relay URL）→ 按 env origin 绝对化后进资产映射。"""
    from user_platform import nodes_service

    monkeypatch.setattr(urls, "storage_public_base", lambda: "https://env.example.com")
    _fake_catalog(monkeypatch, [
        {
            "role": "execution", "platform": "linux", "arch": "amd64",
            "version": "v-test", "digest": "sha256:" + "a" * 64,
            "download_url": urls.STORAGE_RELAY_PREFIX + "/s3-main/control/node-releases/v-test/files/node-execution-linux-amd64",
        },
    ])
    # 本机缓存探测要 import server.node_release_sync._dist_root；给个不存在的目录
    # 让 local mirror 路径自然 miss（不干扰断言）。
    monkeypatch.setattr("server.node_release_sync._dist_root", lambda: tmp_path / "nope")

    maps = asyncio.run(nodes_service._collect_install_assets())
    entry = maps["execution"][("linux", "amd64")]
    assert entry["url"] == (
        "https://env.example.com/api/v1/public/storage/s3-main/control/"
        "node-releases/v-test/files/node-execution-linux-amd64"
    )
    assert entry["sha256"] == "a" * 64


def test_collect_install_assets_github_url_unchanged(monkeypatch, tmp_path):
    """github 资产：本地缓存 miss 时 url 与 version.json 原值逐字节一致。"""
    from user_platform import nodes_service

    gh_url = "https://github.com/o/r/releases/download/v1/node-execution-linux-amd64"
    _fake_catalog(monkeypatch, [
        {
            "role": "execution", "platform": "linux", "arch": "amd64",
            "version": "v-test", "digest": "sha256:" + "b" * 64,
            "download_url": gh_url,
        },
    ])
    monkeypatch.setattr("server.node_release_sync._dist_root", lambda: tmp_path / "nope")

    maps = asyncio.run(nodes_service._collect_install_assets())
    entry = maps["execution"][("linux", "amd64")]
    assert entry["url"] == gh_url


def test_collect_install_assets_base_param_wins(monkeypatch, tmp_path):
    """请求上下文的 public_base_url 优先于 env origin（与本地镜像 URL 同 base）。"""
    from user_platform import nodes_service

    monkeypatch.setattr(urls, "storage_public_base", lambda: "https://env.example.com")
    _fake_catalog(monkeypatch, [
        {
            "role": "runtime", "platform": "any", "arch": "any",
            "version": "v-test", "digest": "sha256:" + "c" * 64,
            "download_url": urls.STORAGE_RELAY_PREFIX + "/s3-main/control/node-releases/v-test/files/node-runtime.tar.gz",
        },
    ])
    monkeypatch.setattr("server.node_release_sync._dist_root", lambda: tmp_path / "nope")

    maps = asyncio.run(nodes_service._collect_install_assets(public_base_url="https://req.example.com/"))
    entry = maps["runtime"][("linux", "amd64")]
    assert entry["url"].startswith("https://req.example.com/api/v1/public/storage/")


# ── 接线面：upgrade_node 的 target 构造 ────────────────────────────────────────


def test_upgrade_target_download_url_absolute(monkeypatch):
    """upgrade 路径 target(asset) 的 download_url 相对 relay 路径被绝对化。

    不发真帧：只验证「target 构造用的 helper 语义」，直接调
    absolute_download_url 与 select_upgrade_assets 产出的资产字典组合断言。
    端到端发帧属 node_client 契约测试范畴，不在本文件重复。
    """
    import node_upgrade_targets  # noqa: F401 - 仅确认模块可导入

    monkeypatch.setattr(urls, "storage_public_base", lambda: "https://env.example.com")
    asset = {
        "version": "v-test",
        "download_url": urls.STORAGE_RELAY_PREFIX + "/s3-main/control/node-releases/v-test/files/a.bin",
    }
    # upgrade_node.target() 内部即 absolute_download_url(asset)——语义等价断言。
    assert urls.absolute_download_url(asset) == (
        "https://env.example.com/api/v1/public/storage/s3-main/control/node-releases/v-test/files/a.bin"
    )
