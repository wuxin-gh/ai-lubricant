"""服务端节点发行包自动下载的行为契约。

重点锁三件事（用户明确要求，容易做错）：
1. **失败不忙循环**：单次失败走指数退避，整组成功才清零。
2. **下载中出新版本才切换**：同一目标版本的重试不算打断；只有 catalog 出现
   **更新的**版本才换目标。
3. **清理保留「最新 + 在用」**：其余旧版本目录删除，在用版本（按台账
   client_version）绝不误删，宽限期内新目录不删。

下载/网络层在这里用桩替换（不真连 GitHub），只测编排逻辑。
"""
from __future__ import annotations

import pytest

from server import node_release_sync as sync


@pytest.fixture
def downloader():
    return sync.NodeReleaseDownloader()


def _fake_catalog(version: str, assets=None):
    return {"version": version, "assets": assets or [
        {"role": "execution", "platform": "linux", "arch": "amd64",
         "version": version, "download_url": f"https://x/{version}/node-execution-linux-amd64",
         "digest": "sha256:" + "a" * 64},
    ]}


def _stub_catalog(monkeypatch, mapping):
    """把 node_release_catalog.get_latest_release 换成按调用次序返回的 async fake。"""
    import node_release_catalog

    box = {"values": list(mapping), "i": 0}

    async def _get():
        i = box["i"]
        box["i"] = min(i + 1, len(box["values"]) - 1)
        return _fake_catalog(box["values"][i])

    monkeypatch.setattr(node_release_catalog, "get_latest_release", _get)
    return box


async def _noop(*args, **kwargs):
    return None


# ── 1. 退避 ────────────────────────────────────────────────────────────────

def test_backoff_grows_and_caps(downloader):
    assert downloader.backoff_seconds() == 0.0
    downloader.failures = 1
    b1 = downloader.backoff_seconds()
    downloader.failures = 2
    b2 = downloader.backoff_seconds()
    assert b1 >= sync._BACKOFF_BASE_SECONDS
    assert b2 >= b1
    downloader.failures = 100
    assert downloader.backoff_seconds() <= sync._BACKOFF_MAX_SECONDS + 1


# ── 2. 「下载中出新版本才切换」编排 ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_same_target_retry_is_not_a_switch(downloader, monkeypatch):
    """正在下 v1，catalog 仍是 v1 → 继续下 v1（这是重试，不是新版本）。"""
    calls = []

    async def fake_download(version, assets, *, force=False):
        calls.append(version)
        raise RuntimeError("transient network failure")

    monkeypatch.setattr(downloader, "download_version", fake_download)
    _stub_catalog(monkeypatch, ["20261022-1842", "20261022-1842"])  # 两轮都是 v1

    r1 = await downloader.run_once()
    assert r1["action"] == "failed"
    assert downloader.target_version == "20261022-1842"
    assert downloader.failures == 1

    r2 = await downloader.run_once()
    assert r2["action"] == "failed"
    assert calls == ["20261022-1842", "20261022-1842"]  # 仍是同一目标，没有切换
    assert downloader.target_version == "20261022-1842"


@pytest.mark.asyncio
async def test_newer_version_switches_target(downloader, monkeypatch):
    """正在下 v1，catalog 变成 v2（更新）→ 切换目标到 v2。"""
    downloaded = []

    async def fake_download(version, assets, *, force=False):
        downloaded.append(version)
        if version == "20261022-1842":
            raise RuntimeError("fail v1")

    monkeypatch.setattr(downloader, "download_version", fake_download)
    monkeypatch.setattr(downloader, "_prune_async", _noop)
    _stub_catalog(monkeypatch, ["20261022-1842", "20261030-2316"])

    r1 = await downloader.run_once()
    assert r1["action"] == "failed" and downloader.target_version == "20261022-1842"

    r2 = await downloader.run_once()
    assert r2["action"] == "downloaded"
    assert downloader.target_version == "20261030-2316"
    assert downloaded == ["20261022-1842", "20261030-2316"]


@pytest.mark.asyncio
async def test_older_catalog_does_not_interrupt(downloader, monkeypatch):
    """正在下 v2，catalog 回退到 v1（旧）→ 不打断，继续 v2。"""
    async def fake_download(version, assets, *, force=False):
        raise RuntimeError("keep failing")

    monkeypatch.setattr(downloader, "download_version", fake_download)
    _stub_catalog(monkeypatch, ["20261030-2316", "20261022-1842"])

    await downloader.run_once()
    assert downloader.target_version == "20261030-2316"

    r = await downloader.run_once()
    assert downloader.target_version == "20261030-2316"  # 旧版本不改回目标
    assert r["action"] == "failed"


@pytest.mark.asyncio
async def test_success_resets_backoff(downloader, monkeypatch):
    async def ok_download(version, assets, force=False):
        return None

    monkeypatch.setattr(downloader, "download_version", ok_download)
    monkeypatch.setattr(downloader, "_prune_async", _noop)
    _stub_catalog(monkeypatch, ["20261031-0900"])
    downloader.failures = 5
    r = await downloader.run_once()
    assert r["action"] == "downloaded"
    assert downloader.failures == 0


# ── 2b. 管理员「立即缓存」= force：跳过「已完整就 up-to-date」的短路 ──────────────

@pytest.mark.asyncio
async def test_force_redownloads_even_when_complete(downloader, monkeypatch):
    """目标版本已完整落盘（自动循环会直接返回 up-to-date），但 force=True
    （管理员手动点「立即缓存」）时必须**仍然重新下载覆盖**，而不是回一句
    「已就绪」什么都不做——这正是用户实测反馈的 bug。"""
    calls: list[tuple[str, bool]] = []

    async def fake_download(version, assets, force=False):
        calls.append((version, force))

    monkeypatch.setattr(downloader, "download_version", fake_download)
    monkeypatch.setattr(downloader, "_prune_async", _noop)
    _stub_catalog(monkeypatch, ["20261102-0914", "20261102-0914"])
    # 伪造「已完成」短路。
    monkeypatch.setattr(downloader, "_version_complete", lambda v: True)

    # 非 force：命中短路，压根不调用 download。
    r1 = await downloader.run_once()
    assert r1["action"] == "up-to-date"
    assert calls == []

    # force：必须绕过短路，且 force=True 透传给 download_version。
    r2 = await downloader.run_once(force=True)
    assert r2["action"] == "downloaded"
    assert calls == [("20261102-0914", True)]


@pytest.mark.asyncio
async def test_force_targets_latest_ignoring_sticky_target(downloader, monkeypatch):
    """force 语义「要市场当前版本」：即使 sticky target 落后，也切到最新并 force 下载。"""
    seen: list[tuple[str, bool]] = []

    async def fake_download(version, assets, force=False):
        seen.append((version, force))

    monkeypatch.setattr(downloader, "download_version", fake_download)
    monkeypatch.setattr(downloader, "_prune_async", _noop)
    # 当前目标停在旧版（模拟下载中的状态）。
    downloader.target_version = "20261022-1842"
    downloader.target_assets = _fake_catalog("20261022-1842")["assets"]
    _stub_catalog(monkeypatch, ["20261102-0914"])

    r = await downloader.run_once(force=True)
    assert r["action"] == "downloaded"
    assert seen == [("20261102-0914", True)]


# ── 3. 清理保留策略 ──────────────────────────────────────────────────────────

def test_prune_keeps_latest_and_in_use(tmp_path, monkeypatch):
    import os
    root = tmp_path / "dist"
    old = 1_600_000_000  # 远早于宽限期
    for v in ("v1", "v2", "v3", "v4"):
        d = root / v
        d.mkdir(parents=True)
        (d / "node-execution-linux-amd64").write_text("x")
        os.utime(d, (old, old))
    monkeypatch.setattr(sync, "_dist_root", lambda: root)

    removed = sync.NodeReleaseDownloader().prune(keep_versions={"v2"}, latest_version="v4")
    remaining = sorted(p.name for p in root.iterdir() if p.is_dir())
    assert remaining == ["v2", "v4"]
    assert sorted(removed) == ["v1", "v3"]


def test_prune_never_deletes_latest_even_if_not_in_use(tmp_path, monkeypatch):
    import os
    root = tmp_path / "dist"
    old = 1_600_000_000
    for v in ("v1", "v9"):
        d = root / v
        d.mkdir(parents=True)
        os.utime(d, (old, old))
    monkeypatch.setattr(sync, "_dist_root", lambda: root)
    sync.NodeReleaseDownloader().prune(keep_versions=set(), latest_version="v9")
    assert sorted(p.name for p in root.iterdir() if p.is_dir()) == ["v9"]


def test_prune_respects_grace_period(tmp_path, monkeypatch):
    """刚创建（未过宽限期）的目录不删——保护刚手动打包/下载中的版本。"""
    root = tmp_path / "dist"
    (root / "fresh").mkdir(parents=True)  # mtime = now
    monkeypatch.setattr(sync, "_dist_root", lambda: root)
    removed = sync.NodeReleaseDownloader().prune(keep_versions=set(), latest_version="latest")
    assert removed == []
    assert (root / "fresh").is_dir()