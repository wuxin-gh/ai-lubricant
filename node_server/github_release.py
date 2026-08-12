"""节点 runtime 归档下载（来源：市场 node-versions 模块）。

旧实现从全局配置里的 ``release_owner/repo/tag`` 拉 GitHub Release，这一套已作废：
节点程序版本现在由市场 ``node-versions`` 模块统一发布——上传时把资产作为 GitHub
Release 的 asset 推到**市场仓库**，并把一份 manifest 写进 ``node-releases/<ver>/``。

因此下载流程改为：读市场仓库 ``modules/node-versions/index.json`` 找最新已发布版本，
读对应 manifest，按 ``platform/arch`` 取 runtime 资产的 ``download_url`` 与 ``digest``，
经代理池下载、校验 sha256、缓存进节点二进制目录，并落 ``runtime-VERSION`` 与
``runtime-checksums-sha256.txt``，与 ``binaries.py`` 的校验/版本读取口径对齐。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from .binaries import resolve_node_bin_dir, runtime_binary_name
from monkeycode_compat.marketplace import config as mp_config
from monkeycode_compat.marketplace.source_config import get_source_config_async

logger = logging.getLogger(__name__)

# Per-asset lock keyed by the asset filename. 同平台并发升级只下载一次。
_locks: dict[str, asyncio.Lock] = {}


def _get_lock(name: str) -> asyncio.Lock:
    if name not in _locks:
        _locks[name] = asyncio.Lock()
    return _locks[name]


def _raw_url(owner: str, repo: str, branch: str, path: str) -> str:
    return (
        f"https://raw.githubusercontent.com/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/{quote(branch or 'main', safe='')}/{path}"
    )


async def _fetch_json(url: str, proxy_id: str) -> Any:
    """经代理池读市场 raw JSON；市场挂了抛 RuntimeError。"""
    from providers.proxy_manager import get_proxy_manager

    resp = await get_proxy_manager().request(
        url=url,
        proxy_config_id=proxy_id,
        account_id="",
        method="GET",
        timeout=aiohttp.ClientTimeout(total=60),
    )
    if resp.status != 200:
        raise RuntimeError(f"{url} -> HTTP {resp.status}")
    return json.loads(await resp.text())


async def _resolve_runtime_asset(os_name: str, arch: str) -> dict:
    """从市场 node-versions 找最新已发布版本里匹配 platform/arch 的 runtime 资产。"""
    source = await get_source_config_async()
    proxy_id = source.get("proxy_id") or ""
    settings = mp_config.settings
    if not settings.enabled:
        raise RuntimeError("市场仓库未配置：无法定位 node-versions 资产")

    index = await _fetch_json(
        _raw_url(
            settings.github_owner,
            settings.github_repo,
            settings.github_branch,
            f"modules/node-versions/{settings.index_name}",
        ),
        proxy_id,
    )
    rows = index.get("items") if isinstance(index, dict) else None
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("市场 node-versions 索引为空")
    # 取最新已发布版本（published，非 test_version 优先）。
    published = [r for r in rows if isinstance(r, dict) and r.get("status") not in ("hidden", "deleted", "draft")]
    if not published:
        raise RuntimeError("市场没有已发布的节点版本")
    published.sort(key=lambda r: str(r.get("latest_version") or r.get("id") or ""), reverse=True)
    latest = published[0]
    raw_id = str(latest.get("id") or "")
    if not raw_id:
        raise RuntimeError("最新节点版本缺少 id")
    manifest = await _fetch_json(
        _raw_url(
            settings.github_owner,
            settings.github_repo,
            settings.github_branch,
            f"modules/node-versions/items/{raw_id.replace('/', '.')}.json",
        ),
        proxy_id,
    )
    version = str(manifest.get("version") or latest.get("latest_version") or "").strip()
    assets = manifest.get("assets") if isinstance(manifest, dict) else None
    if not isinstance(assets, list):
        raise RuntimeError(f"节点版本 {raw_id} manifest 缺少 assets")
    wanted = next(
        (
            a for a in assets
            if isinstance(a, dict)
            and a.get("component") == "agent-compose"
            and a.get("role") == "runtime"
            and str(a.get("platform")) == os_name
            and str(a.get("arch")) == arch
        ),
        None,
    )
    if not wanted:
        raise RuntimeError(f"节点版本 {raw_id} 没有 {os_name}/{arch} 的 runtime 资产")
    return {"asset": wanted, "version": version, "proxy_id": proxy_id}


async def ensure_runtime_artifact(os_name: str, arch: str) -> Path:
    """下载并缓存 runtime 归档，返回本地路径。

    与旧实现一致：同平台并发只下载一次；下载后写 ``runtime-VERSION`` 与
    ``runtime-checksums-sha256.txt``，让 ``binaries.py`` 的版本/校验读取口径保持不变。
    """
    name = runtime_binary_name(os_name, arch)
    root = resolve_node_bin_dir()
    if root is None:
        raise RuntimeError("node binary directory not configured; cannot cache runtime artifact")
    target = root / name
    version_path = root / "runtime-VERSION"
    checksums_path = root / "runtime-checksums-sha256.txt"

    # 已有缓存且版本与市场最新一致就直接用。
    resolved = await _resolve_runtime_asset(os_name, arch)
    version = resolved["version"]
    if target.is_file() and version:
        try:
            cached_version = version_path.read_text(encoding="utf-8").strip()
        except OSError:
            cached_version = ""
        if cached_version == version:
            return target

    asset = resolved["asset"]
    download_url = str(asset.get("download_url") or "").strip()
    if not download_url:
        raise RuntimeError(f"runtime 资产 {name} 缺少 download_url")
    digest_field = str(asset.get("digest") or "").strip()
    expected = digest_field.split(":", 1)[-1].strip() if digest_field else ""

    lock = _get_lock(name)
    async with lock:
        # Double-check：等锁期间可能已有人下完。
        if target.is_file() and version:
            try:
                cached_version = version_path.read_text(encoding="utf-8").strip()
            except OSError:
                cached_version = ""
            if cached_version == version:
                return target

        logger.info("downloading runtime artifact %s from %s", name, download_url)
        from providers.proxy_manager import get_proxy_manager

        resp = await get_proxy_manager().request(
            url=download_url,
            proxy_config_id=resolved["proxy_id"],
            account_id="",
            method="GET",
            timeout=aiohttp.ClientTimeout(total=600),
        )
        if resp.status != 200:
            body = await resp.text()
            raise RuntimeError(f"download {name} failed: HTTP {resp.status} {body[:200]}")
        data = await resp.read()

        if expected:
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected:
                raise RuntimeError(f"sha256 mismatch for {name}: expected {expected}, got {actual}")
        else:
            logger.warning("runtime asset %s has no digest in manifest; skipping verification", name)

        tmp = target.with_suffix(target.suffix + ".new")
        tmp.write_bytes(data)
        tmp.replace(target)

        # 写版本号与 checksums 文件，口径与 binaries.py 对齐。
        version_tmp = version_path.with_suffix(".new")
        version_tmp.write_text(version + "\n", encoding="utf-8")
        version_tmp.replace(version_path)
        _write_checksum_line(checksums_path, name, expected)
        logger.info("cached runtime artifact %s (%d bytes) version %s", name, len(data), version)
        return target


def _write_checksum_line(checksums_path: Path, name: str, sha256: str) -> None:
    """把 ``<sha256>  <name>`` 写进 checksums 文件（幂等覆盖同名行）。"""
    if not sha256:
        return
    lines: list[str] = []
    try:
        lines = [
            line for line in checksums_path.read_text(encoding="utf-8").splitlines()
            if line.split() and line.split()[-1].lstrip("*") != name
        ]
    except OSError:
        pass
    lines.append(f"{sha256}  {name}")
    tmp = checksums_path.with_suffix(".new")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(checksums_path)
