"""服务端自动下载节点发行包到本地缓存（D1 后节点从本服务下载，不再直连 GitHub）。

背景
----
D1 把节点控制面并入主进程后，节点安装/升级的下载源统一收口到本服务
（``/api/v1/public/nodes/binaries/*`` 与 ``/binaries/*``）。但服务端的本地缓存
（``nodes/dist/<version>/``）此前只有「管理员手动打包上传」一条填充路径。本模块
补上自动化：定时用**资源管理里配置的市场拉取代理**（``marketplace.settings.proxy_id``）
把 ``node-releases/version.json`` 列出的全部平台二进制 + 通用 runtime 下载到本地，
让「服务端缓存」自动跟随市场最新版本。

设计要点（对齐用户要求）
------------------------
1. **失败不忙循环**：单次失败 → 指数退避（60s 起，30min 封顶），整组成功才清零。
2. **下载中出新版本不打断**：目标版本 ``target`` 记在实例上；每轮先看 catalog 最新
   版本 ``latest``：
   - ``latest == target`` → 继续（同一版本的重试不算打断）；
   - ``latest`` 比 ``target`` **更新** → 取消当前下载、转下新版本；
   - 其余（catalog 暂时回退/为空）→ 继续当前目标，不打断。
   关键：只有「又出现更新的版本」才切换，同版本的重试不切换。
3. **定时清理**：每次**成功下载新版本**后，扫描 ``nodes/dist/`` 下所有版本目录，
   保留「最新版本」+「仍有节点在用的版本」（按台账上报的 client_version），
   其余整体删除。清理只在成功下载后触发，不单独循环。

实现说明
--------
- 版本比较复用 ``user_platform.marketplace.render._version_sort_key``（市场侧的权威
  排序口径），避免两处对 ``YYYYMMDD-HHMM`` 新旧判断不一致。
- 下载走 ``providers.proxy_manager.get_proxy_manager().request(proxy_config_id=...)``，
  与 ``node_release_catalog._fetch_from_repo`` 同一代理路径（支持 network / url_prefix /
  直连三种模式，代理配置来自资源管理）。
- 二进制落盘目录与 ``node_server.binaries.resolve_node_bin_dir`` 一致：``nodes/dist/<version>/``。
  该函数按 mtime 取最新版本目录，下载器写完新版本即被自动选为「当前版本」。
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import os
import random
import time
from pathlib import Path
from typing import Any

import aiohttp
from loguru import logger

from user_platform.marketplace.render import _version_sort_key

# 下载循环间隔（秒）。与 catalog 的 NODE_RELEASE_SYNC_INTERVAL 复用同一 env 名，
# 但默认更短（300s）：版本发现靠 catalog 缓存，下载节奏可以快一点。
_DEFAULT_INTERVAL_SECONDS = 300
# 单次失败退避：60s 起，翻倍，30min 封顶。
_BACKOFF_BASE_SECONDS = 60
_BACKOFF_MAX_SECONDS = 30 * 60
# 单个文件下载超时（大二进制 ~25MB、runtime ~56MB，走代理时给足）。
_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=1800, connect=60)
# 单文件大小上限，防御异常响应（远大于最大的 runtime 包）。
_MAX_ASSET_BYTES = 512 * 1024 * 1024
# 整组下载成功后写的完成标记。区分「目录已建但下载半途」与「整组完成」：
# 下载循环重试时只认带标记的目录为 up-to-date；清理时也可借此区分。
_DONE_MARKER = ".sync-done"
# 清理宽限期（秒）：目录 mtime 新于此的不删，保护刚手动 pack-release / 正在下载的。
_PRUNE_GRACE_SECONDS = 24 * 3600


def _dist_root() -> Path:
    """本地缓存根目录——与 node_server.binaries 的 serve 目录**同源**。

    优先 ``AGENT_COMPOSE_NODE_BIN_DIR``（打包部署会把它指到自己的数据目录），
    未配置时退回仓库默认 ``nodes/dist``。自动下载器往 ``<root>/<version>/`` 写，
    serve 侧（resolve_node_bin_dir → 最新版本子目录）从同一个根读：下载到哪、
    serve 就从哪找，不会出现「下到 A、serve 找 B」的 404。
    """
    try:
        from node_server.config import settings  # noqa: PLC0415

        configured = (getattr(settings, "agent_compose_node_bin_dir", "") or "").strip()
        if configured:
            return Path(configured).expanduser()
    except Exception:  # noqa: BLE001 - 配置不可用时退默认，绝不挡下载
        pass
    return Path(__file__).resolve().parent.parent / "nodes" / "dist"


def _version_dir(root: Path, version: str) -> Path:
    return root / version


def cached_versions() -> list[str]:
    """本地已缓存（带完成标记）的版本号列表。供安装/告警侧查询。"""
    root = _dist_root()
    if not root.is_dir():
        return []
    out: list[str] = []
    for p in root.iterdir():
        if p.is_dir() and (p / _DONE_MARKER).is_file():
            out.append(p.name)
    return sorted(out)


def cache_ready(version: str) -> bool:
    """该版本是否已完整缓存到本地（可离线服务给节点下载）。"""
    if not version:
        return False
    return (_version_dir(_dist_root(), version) / _DONE_MARKER).is_file()


async def download_status() -> dict:
    """给管理端/前端看的缓存状态快照。

    ``ok``：有任意已缓存版本；``versions``：已缓存版本列表；``latest``：市场最新
    版本（来自 catalog 快照）；``latest_cached``：最新版本是否已缓存。当
    ``ok`` 为 False 时，前端应提示管理员「服务器尚未缓存节点包，请在资源管理里
    配置市场拉取代理，让服务器自动下载」——而不是让节点直连 GitHub 干等。

    ``cached_at`` 是各版本的缓存完成时间（目录 mtime），供界面显示「何时缓存的」。
    """
    versions = cached_versions()
    latest = ""
    try:
        # catalog 快照是同步缓存的，这里同步读其内存值即可（不触发网络）。
        # 兼容两种导入形态：运行时 main.py 把 server/ 加进 sys.path（裸名）；
        # 包导入（from server import ...）下走相对导入。
        try:
            import node_release_catalog  # noqa: PLC0415
        except ModuleNotFoundError:  # pragma: no cover - 包导入场景
            from . import node_release_catalog  # type: ignore
        snap = node_release_catalog._snapshot  # noqa: SLF001 - 同进程内部快照
        latest = str((snap or {}).get("version") or "")
    except Exception:  # noqa: BLE001
        latest = ""
    root = _dist_root()
    cached_at: dict[str, str] = {}
    for v in versions:
        try:
            ts = (_version_dir(root, v) / _DONE_MARKER).stat().st_mtime
            cached_at[v] = datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds")
        except OSError:
            pass
    return {
        "ok": bool(versions),
        "versions": versions,
        "latest": latest,
        "latest_cached": bool(latest) and latest in versions,
        "cached_at": cached_at,
    }


# 管理员手动触发的缓存任务（同一时刻只允许一个，避免并发重复下载）。
_manual_task: asyncio.Task | None = None
_manual_state: dict[str, Any] = {"running": False, "version": "", "result": None}


def manual_cache_state() -> dict:
    """当前手动缓存任务的状态（供前端轮询）。"""
    return dict(_manual_state)


async def trigger_manual_cache() -> dict:
    """管理员点击「立即缓存」：把 catalog 最新版本**强制重下**到本地。

    与自动循环共用同一个 ``NodeReleaseDownloader`` 逻辑，但**独立实例**，避免
    打断自动循环的退避/目标状态。``force=True``：忽略「已完整就跳过」的短路，
    整组重新下载、逐个校验 sha256、原子覆盖——这样手动点一下就真的会把磁盘
    版本刷成市场当前资产内容。已在运行则直接返回当前状态（幂等）。
    """
    global _manual_task
    if _manual_task is not None and not _manual_task.done():
        return {"started": False, "running": True, "version": _manual_state.get("version", "")}

    async def _run() -> None:
        _manual_state.update({"running": True, "version": "", "result": None})
        try:
            dl = NodeReleaseDownloader()
            result = await dl.run_once(force=True)
            _manual_state.update({
                "running": False,
                "version": str(result.get("version") or ""),
                "result": result,
            })
            logger.info("[node-release-sync] manual cache finished: {}", result)
        except Exception as exc:  # noqa: BLE001
            _manual_state.update({
                "running": False,
                "result": {"action": "failed", "error": str(exc)},
            })
            logger.warning("[node-release-sync] manual cache failed: {}", exc)

    _manual_task = asyncio.create_task(_run(), name="node-release-manual-cache")
    return {"started": True, "running": True}


def _existing_versions(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return [p.name for p in root.iterdir() if p.is_dir() and p.name and p.name != "dist"]


def _is_newer(candidate: str, current: str) -> bool:
    """candidate 是否严格比 current 新（市场侧排序口径）。"""
    if not current:
        return bool(candidate)
    return _version_sort_key(candidate) > _version_sort_key(current)


def _asset_filename(asset: dict) -> str:
    """从 asset 记录推出落盘文件名。

    优先 ``download_url`` 的 basename（version.json 里的下载 URL 末段就是规范文件名，
    如 ``node-execution-linux-amd64`` / ``node-runtime.tar.gz``）；退化到
    role+platform+arch 拼装，与 ``node_server.binaries.binary_name_for`` 同形。
    """
    url = str(asset.get("download_url") or "").strip()
    if url:
        name = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if name:
            return name
    role = str(asset.get("role") or "").strip()
    platform = str(asset.get("platform") or "").strip()
    arch = str(asset.get("arch") or "").strip()
    if role == "runtime":
        return "node-runtime.tar.gz"
    base = "node-execution"
    if role == "management":
        base = "agent-compose-node-management"
    elif role == "ios_host":
        base = "node-ios"
    ext = ".exe" if platform == "windows" else ""
    return f"{base}-{platform}-{arch}{ext}"


def _asset_sha256(asset: dict) -> str:
    digest = str(asset.get("digest") or "")
    return digest.split(":", 1)[1] if ":" in digest else digest


def _absolute_url(asset: dict) -> str:
    """asset 下载地址绝对化：相对 storage relay 路径补 origin，github 直链原样。

    后台定时任务无请求上下文：网关 env（AI_LUBRICANT_GATEWAY_PUBLIC_URL）配了
    就用；没配则回环自拼（服务端下载器访问的是本机 relay，回环地址必然可达）。
    """
    try:
        from user_platform.marketplace.urls import absolute_download_url

        url = absolute_download_url(asset)
        if url.startswith("/") and not url.startswith("//"):
            # 无 env：回环自拼。端口取服务端监听配置（server.config 的 port）。
            try:
                from server.config import get_server_port  # noqa: PLC0415

                url = f"http://127.0.0.1:{get_server_port()}{url}"
            except Exception:  # noqa: BLE001 - 端口配置不可用时保底 8000
                url = f"http://127.0.0.1:8000{url}"
        return url
    except Exception:  # noqa: BLE001 - 依赖缺失/配置异常时退回原 download_url
        return str(asset.get("download_url") or "").strip()


class NodeReleaseDownloader:
    """一次生命周期内复用的下载状态（目标版本 + 目标资产 + 退避计数）。"""

    def __init__(self) -> None:
        # 正在下载/最近一次尝试下载的目标版本。用于「下载中出新版本才切换」判断。
        self.target_version: str = ""
        # 目标版本对应的资产清单（切换目标时记下）。catalog 短暂回退/变体时仍按
        # 这份清单重试，绝不把旧版本的资产写进新版本目录。
        self.target_assets: list[dict] = []
        # 连续失败次数（整组成功才清零），驱动指数退避。
        self.failures: int = 0

    def backoff_seconds(self) -> float:
        if self.failures <= 0:
            return 0.0
        raw = _BACKOFF_BASE_SECONDS * (2 ** (self.failures - 1))
        return float(min(raw, _BACKOFF_MAX_SECONDS)) + random.random()

    async def _download_one(
        self, *, url: str, dest: Path, expected_sha: str, proxy_config_id: str | None
    ) -> None:
        """下载单个文件到 dest（先写 .part 再原子改名），校验 sha256（若提供）。"""
        from providers.proxy_manager import get_proxy_manager

        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(dest.suffix + ".part")
        digest = hashlib.sha256()
        written = 0
        resp = await get_proxy_manager().request(
            url=url,
            method="GET",
            headers={"User-Agent": "ai-lubricant-node-release-download"},
            timeout=_DOWNLOAD_TIMEOUT,
            proxy_config_id=proxy_config_id or None,
        )
        # async with 保证读完/出错都释放连接与代理槽（__aexit__ → _close_pump + closer）。
        async with resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} for {url}")
            with part.open("wb") as fh:
                async for chunk in resp.iter_any():
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > _MAX_ASSET_BYTES:
                        raise RuntimeError(f"asset too large (> {_MAX_ASSET_BYTES}B): {url}")
                    digest.update(chunk)
                    fh.write(chunk)
        actual = digest.hexdigest()
        if expected_sha and actual != expected_sha:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"sha256 mismatch for {dest.name}: {actual} != {expected_sha}")
        part.replace(dest)

    async def download_version(self, version: str, assets: list[dict], *, force: bool = False) -> Path:
        """下载一个版本的全部资产到 ``nodes/dist/<version>/``。

        整组成功才打 ``.sync-done`` 完成标记并返回；任一文件失败抛异常（调用方
        负责退避）。已存在且大小>0 的产物跳过、只补缺的部分（幂等重试——每个
        文件都是 .part 原子改名落盘，所以存在的文件必然是完整的）。

        ``force=True``（管理员手动点「立即缓存」）时**不跳过已存在文件**：整组
        重新下载、逐个校验 sha256、原子覆盖。这样管理员点一下就真的会把磁盘上的
        版本刷成市场当前的资产内容，而不是看到「已是最新」却什么都没变——手动
        触发的语义就是「我现在要它落地」。旧文件在全部新文件落盘前保留，下载
        失败时删掉 .sync-done 标记，让下一轮重试。
        """
        root = _dist_root()
        out_dir = _version_dir(root, version)
        out_dir.mkdir(parents=True, exist_ok=True)
        proxy_config_id = None
        try:
            from user_platform.marketplace import config as mp_config

            proxy_config_id = (mp_config.settings.proxy_id or "") or None
        except Exception:  # noqa: BLE001
            proxy_config_id = None
        if force:
            # 先摘完成标记：万一组内某个文件下载失败，这个版本不会被误判「完整」。
            (out_dir / _DONE_MARKER).unlink(missing_ok=True)
        for asset in assets:
            url = _absolute_url(asset)
            if not url:
                continue
            name = _asset_filename(asset)
            dest = out_dir / name
            if not force and dest.is_file() and dest.stat().st_size > 0:
                continue  # 幂等：上次已下完的跳过（force 时无条件重下并覆盖）
            logger.info(
                "[node-release-sync] downloading{} {} -> {}",
                " (force)" if force else "", url, dest.name,
            )
            await self._download_one(
                url=url,
                dest=dest,
                expected_sha=_asset_sha256(asset),
                proxy_config_id=proxy_config_id,
            )
        (out_dir / _DONE_MARKER).write_text(version, encoding="utf-8")
        return out_dir

    def _version_complete(self, version: str) -> bool:
        """版本目录存在且带完成标记 = 整组下载成功过（目录本身也可能是半途的）。"""
        return _version_dir(_dist_root(), version).joinpath(_DONE_MARKER).is_file()

    def prune(self, *, keep_versions: set[str], latest_version: str) -> list[str]:
        """删除除「最新版本 + 在用版本」外的、且过了宽限期的本地版本目录。

        返回被删的版本号。宽限期（默认 24h，按目录 mtime）是两道保险：
        - 管理员刚 pack-release 出来、还没节点在用的新目录，不会因为"不是最新
          （catalog 还没同步到它）也不在用"被立刻删；
        - 半途崩溃留下的无标记残目录，最终也会被清掉，不无限占盘。
        """
        root = _dist_root()
        keep = {v for v in keep_versions if v}
        if latest_version:
            keep.add(latest_version)
        # 正在下载的目标目录永不清理（哪怕它既不是最新也不在用）。
        if self.target_version:
            keep.add(self.target_version)
        cutoff = time.time() - _PRUNE_GRACE_SECONDS
        removed: list[str] = []
        for version in _existing_versions(root):
            if version in keep:
                continue
            target = _version_dir(root, version)
            try:
                if target.stat().st_mtime > cutoff:
                    continue
                import shutil

                shutil.rmtree(target)
                removed.append(version)
            except OSError as exc:
                logger.warning("[node-release-sync] prune {} failed: {}", version, exc)
        if removed:
            logger.info("[node-release-sync] pruned old versions {} (keep={})", removed, sorted(keep))
        return removed

    async def run_once(self, *, force: bool = False) -> dict[str, Any]:
        """跑一轮：发现最新版本 → 判断是否需要下载 → 下载 → 成功后清理。

        ``force=True``（管理员手动点「立即缓存」）跳过「已完整就跳过」的短路，
        整组强制重下并覆盖——手动触发的语义就是「把磁盘刷成市场当前内容」。

        返回 ``{"action": "downloaded"|"up-to-date"|"no-catalog"|"failed", ...}``。
        """
        import node_release_catalog

        try:
            latest = await node_release_catalog.get_latest_release()
        except Exception as exc:  # noqa: BLE001
            return {"action": "failed", "error": f"catalog read: {exc}"}
        latest_version = str(latest.get("version") or "").strip()
        assets = [a for a in (latest.get("assets") or []) if isinstance(a, dict)]
        if not latest_version or not assets:
            return {"action": "no-catalog"}

        # 「下载中出新版本才切换」：已有目标且 latest 不比它新 → 保持当前目标与
        # 清单继续重试；只有 catalog 出现更新的版本才改目标。force 时目标直接取
        # 最新（手动触发的意图就是「要市场当前版本」）。
        if not force and self.target_version and not _is_newer(latest_version, self.target_version):
            version_to_fetch = self.target_version
            assets_to_fetch = self.target_assets or assets
        else:
            if not force and self.target_version and _is_newer(latest_version, self.target_version):
                logger.info(
                    "[node-release-sync] newer version {} appeared while targeting {}; switching",
                    latest_version, self.target_version,
                )
            version_to_fetch, assets_to_fetch = latest_version, assets
            self.target_version = version_to_fetch
            self.target_assets = assets_to_fetch

        # 非 force：目标已完整落盘 → 无需下载；目标就是最新版时顺手清理一次。
        # force 不走这个短路（否则「立即缓存」永远看不到「已就绪」字样以外的动作）。
        if not force and self._version_complete(version_to_fetch):
            self.failures = 0
            if version_to_fetch == latest_version:
                await self._prune_async(latest_version)
            return {"action": "up-to-date", "version": version_to_fetch}

        try:
            await self.download_version(version_to_fetch, assets_to_fetch, force=force)
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            logger.warning(
                "[node-release-sync] download {} failed (attempt {}, backoff {}s): {}",
                version_to_fetch, self.failures, int(self.backoff_seconds()), exc,
            )
            return {"action": "failed", "version": version_to_fetch, "error": str(exc)}
        self.failures = 0
        await self._prune_async(latest_version)
        logger.info(
            "[node-release-sync] downloaded node release {}{}",
            version_to_fetch, " (forced overwrite)" if force else "",
        )
        return {"action": "downloaded", "version": version_to_fetch}

    @staticmethod
    def _assets_for(latest: dict, version: str) -> list[dict]:
        """从当前 catalog 里挑出属于指定版本的资产（catalog 通常只含最新版本）。"""
        out: list[dict] = []
        for a in latest.get("assets") or []:
            if not isinstance(a, dict):
                continue
            if str(a.get("version") or latest.get("version") or "") == version:
                out.append(a)
        return out

    async def _prune_async(self, latest_version: str) -> None:
        """取「在用版本」集合后清理（DB 读失败则只保最新，不阻断下载成功）。"""
        keep: set[str] = set()
        try:
            keep = await self._in_use_versions()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[node-release-sync] read in-use versions failed: {}", exc)
        self.prune(keep_versions=keep, latest_version=latest_version)

    @staticmethod
    async def _in_use_versions() -> set[str]:
        """台账里所有节点上报的 client_version 集合（= 仍需保留的旧版本）。"""
        from node_server.store import ACNode

        versions: set[str] = set()
        async for row in ACNode.all().only("capabilities_json"):
            try:
                import json

                caps = json.loads(row.capabilities_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            v = str((caps or {}).get("client_version") or "").strip()
            if v:
                versions.add(v)
        return versions


async def sync_loop() -> None:
    """后台循环：按间隔跑 run_once；失败时按退避 sleep，成功按固定间隔。"""
    interval = max(60, int(os.getenv("NODE_RELEASE_DOWNLOAD_INTERVAL", str(_DEFAULT_INTERVAL_SECONDS))))
    if os.getenv("NODE_RELEASE_AUTO_SYNC_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
        logger.info("[node-release-sync] disabled by NODE_RELEASE_AUTO_SYNC_ENABLED")
        return
    downloader = NodeReleaseDownloader()
    logger.info("[node-release-sync] auto-download loop started (interval={}s)", interval)
    while True:
        try:
            result = await downloader.run_once()
            if result.get("action") == "failed":
                delay = downloader.backoff_seconds() or interval
            else:
                delay = float(interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            downloader.failures += 1
            delay = downloader.backoff_seconds() or interval
            logger.warning("[node-release-sync] cycle crashed (backoff {}s): {}", int(delay), exc)
        await asyncio.sleep(delay)
