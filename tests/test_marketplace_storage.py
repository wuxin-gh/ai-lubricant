"""storage.py（zone 注册表 + 后端接口）的行为回归。

P0 覆盖三件事：
1. 默认绑定恒为 github（未配置 / 配置层不可用都回落），行为零变化的根基；
2. ``GitHubReleaseBackend`` 按 kind 产出正确 tag / 展示名，方法委托 github 模块
   （晚绑定——测试 monkeypatch 模块函数即生效）；
3. 未知 zone / kind / 未可用的非 github 绑定报 ``StorageError``。
"""
from __future__ import annotations

import sys

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import storage  # noqa: E402
from user_platform.marketplace.release_repos import ReleaseRepoSettings  # noqa: E402


def _patch_main_config(monkeypatch, blob: dict | None):
    """CONFIG_STORE.read_main 是同步读、跨模块缓存的；直接打 storage 的读入口。"""
    if blob is None:
        monkeypatch.setattr(storage, "_zone_binding", lambda zone: "github")
        return

    def fake_binding(zone: str) -> str:
        zones = (blob.get("marketplace_storage") or {}).get("zones") or {}
        return str(zones.get(zone) or "") or "github"

    monkeypatch.setattr(storage, "_zone_binding", fake_binding)


def test_default_binding_is_github_for_all_zones(monkeypatch):
    _patch_main_config(monkeypatch, {})
    for zone in storage.ZONE_ALL:
        assert storage.zone_backend(zone) == "github"
    assert isinstance(storage.meta_storage(), storage.GitHubContentsStorage)
    assert isinstance(storage.content_storage(), storage.GitHubContentsStorage)
    assert isinstance(storage.release_backend("node"), storage.GitHubReleaseBackend)


def test_release_backend_tags_and_names_per_kind(monkeypatch):
    _patch_main_config(monkeypatch, {})
    cases = {
        "node": ("node-v20260808-1200", "节点程序套件 v20260808-1200"),
        "mobile": ("mobile-v260608", "移动控制端 v260608"),
        "device-control": ("device-control-v0.1.9", "设备控制 App v0.1.9"),
        "server": ("server-v20261108", "服务端升级包 20261108"),
    }
    for kind, (tag, name) in cases.items():
        backend = storage.release_backend(kind)
        version = tag.split("-v", 1)[1]
        assert backend.release_tag(version) == tag
        assert backend.release_name(version) == name


def test_release_backend_delegates_to_github_module(monkeypatch):
    """方法委托 github 模块函数（调用时点晚绑定）：monkeypatch 模块函数即生效。"""
    _patch_main_config(monkeypatch, {})
    from user_platform.marketplace import github as mp_github

    settings = ReleaseRepoSettings(
        repo_url="https://github.com/wuxin-gh/ai-lubricant-nodes",
        github_owner="wuxin-gh", github_repo="ai-lubricant-nodes", github_token="t",
    )
    backend = storage.GitHubReleaseBackend("node", settings=settings)
    assert backend.enabled is True
    seen: dict[str, tuple] = {}

    async def fake_get(owner, repo, token, tag):
        seen["get"] = (owner, repo, token, tag)
        return None

    async def fake_create(owner, repo, token, tag, name, body, draft=False, prerelease=False):
        seen["create"] = (owner, repo, tag, name, prerelease)
        return {"upload_url": "u", "html_url": "h"}

    async def fake_upload(upload_url, token, filename, content, content_type="x"):
        seen["upload"] = (upload_url, token, filename, content, content_type)
        return {"browser_download_url": "d", "size": len(content), "name": filename}

    monkeypatch.setattr(mp_github, "get_release_by_tag", fake_get)
    monkeypatch.setattr(mp_github, "create_release", fake_create)
    monkeypatch.setattr(mp_github, "upload_release_asset", fake_upload)

    import asyncio

    info = asyncio.run(backend.ensure_release("1.0.0", body="notes", prerelease=True))
    assert seen["get"] == ("wuxin-gh", "ai-lubricant-nodes", "t", "node-v1.0.0")
    assert seen["create"][2] == "node-v1.0.0" and seen["create"][4] is True
    asset = asyncio.run(backend.upload_asset(info, "a.bin", b"data"))
    assert asset["browser_download_url"] == "d"
    # 未传 content_type 走接口默认值；token/坐标来自 settings 而非调用方。
    assert seen["upload"] == ("u", "t", "a.bin", b"data", "application/octet-stream")


def test_ensure_release_reuses_existing(monkeypatch):
    """已存在同 tag Release 时复用，不再 create（补传/重试语义）。"""
    from user_platform.marketplace import github as mp_github

    settings = ReleaseRepoSettings(
        repo_url="https://github.com/wuxin-gh/ai-lubricant-nodes",
        github_owner="o", github_repo="r", github_token="t",
    )
    backend = storage.GitHubReleaseBackend("node", settings=settings)
    created: list[str] = []

    async def fake_get(owner, repo, token, tag):
        return {"upload_url": "u", "tag_name": tag}

    async def fake_create(**kwargs):
        created.append(kwargs.get("tag"))
        return {}

    monkeypatch.setattr(mp_github, "get_release_by_tag", fake_get)
    monkeypatch.setattr(mp_github, "create_release", fake_create)

    import asyncio

    info = asyncio.run(backend.ensure_release("2.0.0", body="", prerelease=False))
    assert info["tag_name"] == "node-v2.0.0"
    assert created == []


def test_non_github_binding_not_available_yet(monkeypatch):
    """P0 只有 github 后端：zone 绑到其它类型直接报 StorageError（显式失败，不静默回落）。"""
    _patch_main_config(monkeypatch, {"marketplace_storage": {"zones": {"meta": "s3"}}})
    with pytest.raises(storage.StorageError):
        storage.meta_storage()


def test_unknown_zone_and_kind_rejected(monkeypatch):
    _patch_main_config(monkeypatch, {})
    with pytest.raises(storage.StorageError):
        storage.zone_backend("nope")
    with pytest.raises(storage.StorageError):
        storage.release_backend("web")
    with pytest.raises(storage.StorageError):
        storage.GitHubReleaseBackend("nope")
