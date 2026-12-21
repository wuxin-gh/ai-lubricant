"""本地镜像优先：服务端已缓存的版本，安装/升级资产 URL 改走本机 /binaries/。

这是「节点下载使用服务端的产物」（需求 2）的落点：``node_release_sync`` 把版本
缓存进 ``nodes/dist/<version>/`` 后，``_collect_install_assets`` 必须把 download_url
换成本机镜像地址，节点不再直连 GitHub；没缓存（或没传 base）时退回市场直链。
"""
from __future__ import annotations

import pytest

from user_platform import nodes_service


@pytest.mark.asyncio
async def test_local_cache_hit_rewrites_urls(tmp_path, monkeypatch):
    import node_release_catalog
    from server import node_release_sync as sync

    version = "20261031-1200"
    cached = tmp_path / version
    cached.mkdir(parents=True)
    (cached / "node-execution-linux-amd64").write_bytes(b"bin")
    (cached / "node-runtime.tar.gz").write_bytes(b"tar")

    monkeypatch.setattr(sync, "_dist_root", lambda: tmp_path)

    async def _latest():
        return {
            "version": version,
            "assets": [
                {"role": "execution", "platform": "linux", "arch": "amd64", "version": version,
                 "download_url": f"https://github.com/o/r/d/node-execution-linux-amd64",
                 "digest": "sha256:" + "a" * 64},
                {"role": "runtime", "platform": "any", "arch": "any", "version": version,
                 "download_url": "https://github.com/o/r/d/node-runtime.tar.gz",
                 "digest": "sha256:" + "b" * 64},
            ],
        }

    monkeypatch.setattr(node_release_catalog, "get_latest_release", _latest)

    assets = await nodes_service._collect_install_assets(public_base_url="http://10.31.2.46:8001")
    exec_url = assets["execution"][("linux", "amd64")]["url"]
    rt_url = assets["runtime"][("windows", "amd64")]["url"]
    assert exec_url == "http://10.31.2.46:8001/api/v1/public/nodes/binaries/node-execution-linux-amd64"
    assert rt_url == "http://10.31.2.46:8001/api/v1/public/nodes/binaries/node-runtime.tar.gz"
    # sha256 仍取市场 catalog 的摘要（两边同一份产物）。
    assert assets["execution"][("linux", "amd64")]["sha256"] == "a" * 64


@pytest.mark.asyncio
async def test_no_cache_or_no_base_keeps_marketplace_url(tmp_path, monkeypatch):
    import node_release_catalog
    from server import node_release_sync as sync

    monkeypatch.setattr(sync, "_dist_root", lambda: tmp_path)  # 空目录：没缓存

    async def _latest():
        return {
            "version": "20261031-1200",
            "assets": [
                {"role": "execution", "platform": "linux", "arch": "amd64",
                 "version": "20261031-1200",
                 "download_url": "https://github.com/o/r/d/node-execution-linux-amd64",
                 "digest": "sha256:" + "a" * 64},
            ],
        }

    monkeypatch.setattr(node_release_catalog, "get_latest_release", _latest)

    # 没缓存 → 市场直链
    a1 = await nodes_service._collect_install_assets(public_base_url="http://s:8001")
    assert a1["execution"][("linux", "amd64")]["url"].startswith("https://github.com")

    # 有缓存目录但没传 base（无请求上下文）→ 仍市场直链，不拼相对路径
    (tmp_path / "20261031-1200").mkdir()
    (tmp_path / "20261031-1200" / "node-execution-linux-amd64").write_bytes(b"x")
    a2 = await nodes_service._collect_install_assets()
    assert a2["execution"][("linux", "amd64")]["url"].startswith("https://github.com")


@pytest.mark.asyncio
async def test_partial_cache_falls_back_per_asset(tmp_path, monkeypatch):
    """缓存了二进制但没 runtime → 二进制走本机、runtime 仍市场直链（逐资产判断）。"""
    import node_release_catalog
    from server import node_release_sync as sync

    version = "20261031-1200"
    cached = tmp_path / version
    cached.mkdir(parents=True)
    (cached / "node-execution-linux-amd64").write_bytes(b"bin")  # 只有二进制

    monkeypatch.setattr(sync, "_dist_root", lambda: tmp_path)

    async def _latest():
        return {
            "version": version,
            "assets": [
                {"role": "execution", "platform": "linux", "arch": "amd64", "version": version,
                 "download_url": "https://github.com/o/r/d/node-execution-linux-amd64",
                 "digest": "sha256:" + "a" * 64},
                {"role": "runtime", "platform": "any", "arch": "any", "version": version,
                 "download_url": "https://github.com/o/r/d/node-runtime.tar.gz",
                 "digest": "sha256:" + "b" * 64},
            ],
        }

    monkeypatch.setattr(node_release_catalog, "get_latest_release", _latest)

    assets = await nodes_service._collect_install_assets(public_base_url="http://s:8001")
    assert "/api/v1/public/nodes/binaries/" in assets["execution"][("linux", "amd64")]["url"]
    assert assets["runtime"][("linux", "amd64")]["url"].startswith("https://github.com")
