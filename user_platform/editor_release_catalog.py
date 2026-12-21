"""编辑器 CLI 最新版本目录（npm dist-tags 定期预同步）。

机器详情页编辑器表的「能否升级」此前无从判定：节点只上报**已装**版本
（``editor_version_*`` 标签，探测自节点 PATH 上的 CLI），npm 上有没有新版本、
新版本是多少没人知道——升级按钮是个盲操作，点了才知道有没有更新（npm 装
一遍数分钟，白等）。本模块仿 :mod:`node_release_catalog`：后台定时从 npm
registry 拉 dist-tags，缓存内存 + PG；节点详情接口据此算每条编辑器线的
current/latest/needs_upgrade，前端直接消费。

registry 与节点安装**同源**（``mirror_settings`` 的 ``npm_registry``，国内默认
npmmirror）：节点升级编辑器时 npm 显式带 ``--registry``（见
nodes_service.manage_editor），实际能装到的是这个 registry 上的最新版——用它
判定才不会出现「页面说可升级、装完版本没变」（npmjs 与镜像的同步有时差）。

无 npm 版本线的编辑器不参与：cursor 走官方安装器，但最新版明文写在安装脚本里
（解析 ``$version``，见 :data:`CURSOR_INSTALL_SCRIPT_URL`）；qoderclicn 的 npm
latest 是 0.0.1 占位包、真实版发在 beta 标签（跟 beta）。真正没有外部版本线的
只剩 lubricant（内置运行时，升级=重部署，无「最新版」可言）与 ocr（非编辑器）。

远端失败保留最后一次成功快照并置 ``stale``；消费侧据此显示「版本信息可能
过期」，而不是把缺失的 latest 误判成「已最新」。
"""
from __future__ import annotations

import asyncio
import copy
import datetime as _dt
import os
import re
from typing import Any
from urllib.parse import quote

import aiohttp
from loguru import logger

SNAPSHOT_KEY = "editor_release_snapshot"
DEFAULT_SYNC_SECONDS = 3600

# editor → (npm 包名, dist-tag)。与 nodes/common/agent/editorreg.go 的
# npmPackage/npmTag 对齐（Go 侧是唯一真相源，这里镜像其子集；加编辑器时两边
# 同步）。dsh 官方把新版发在 next 标签上（editorreg.go npmTag: "next"）。
# qoderclicn 的 npm latest 标签是 0.0.1 占位包（无 bin，editorreg.go 注释同款
# 结论），真实版本发在 beta 标签（0.2.0 起带 bin）——检测跟 beta，否则永远
# 显示 0.0.1 误导。
EDITOR_NPM_SOURCES: dict[str, tuple[str, str]] = {
    "claude": ("@anthropic-ai/claude-code", "latest"),
    "codex": ("@openai/codex", "latest"),
    "gemini": ("@google/gemini-cli", "latest"),
    "opencode": ("opencode-ai", "latest"),
    "dsh": ("@deepseek-ai/dsh", "next"),
    "qwen": ("@qwen-code/qwen-code", "latest"),
    "codebuddy": ("@tencent-ai/codebuddy-code", "latest"),
    "qoder": ("@qoder-ai/qodercli", "latest"),
    "qoderclicn": ("@qoder-ai/qoderclicn", "beta"),
    "pi": ("@mariozechner/pi-coding-agent", "latest"),
    "atomcode": ("@atomgit.com/atomcode", "latest"),
}

# cursor 不在 npm 上：官方安装器分发（``curl https://cursor.com/install | bash``，
# Windows irm '?win32=true'）。最新版号明文写在安装脚本里（win32 脚本
# ``$version = '2026.11.11-b912975'``，与平台无关），解析它即可——与 npm
# dist-tags 同级「官方清单」真相源。升级动作本身走 ``agent update``
# （editorreg.go selfUpgrade），不依赖 npm。版本格式是日期制
# （2026.11.11-b912975），semver_key 按数字段正常比较。
CURSOR_INSTALL_SCRIPT_URL = "https://cursor.com/install?win32=true"
_CURSOR_VERSION_RE = re.compile(r"\$version\s*=\s*'([^']+)'")

# codearts（码道 CLI）也不在 npm 上：华为自有 OBS/CDN 分发（install.sh / install.ps1），
# 最新版本号明文写在版本清单 JSON 里（每行 {os, arch, url}，url 含
# codearts-install-<ver>-<os>-<arch>）。与 cursor 安装脚本同级「官方清单」真相源。
CODEARTS_VERSION_MANIFEST_URL = (
    "https://cnnorth4-cloudide-marketplace.obs.cn-north-4.myhuaweicloud.com"
    "/codearts/cli_tui/install_script/codearts_cli_versioninfo_v1.0.json"
)
_CODEARTS_VERSION_RE = re.compile(r"codearts-install-(\d+\.\d+\.\d+)-")

# 所有有版本线的编辑器（npm dist-tags + cursor 安装脚本 + codearts 版本清单）。
VERSION_TRACKED_EDITORS: tuple[str, ...] = (*EDITOR_NPM_SOURCES, "cursor", "codearts")

_lock = asyncio.Lock()
# 初始快照 stale=True：首轮拉取前消费侧不该把「没有 latest」当「已最新」。
_snapshot: dict[str, Any] = {"editors": {}, "updated_at": "", "stale": True}


# ── 版本比较（semver 子集） ──────────────────────────────────────────────────

def _clean_version(value: Any) -> str:
    """归一版本号：去前导 v/V、空白，统一成裸串用于比较与返回。"""
    return str(value or "").strip().lstrip("vV").strip()


_SEMVER_RE = re.compile(
    r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def _prerelease_key(pre: str) -> tuple[tuple[int, Any], ...]:
    """prerelease 标识符比较键：数字段按数值排且先于字符串段（semver 规范 11 条）。

    ``beta.1`` → ((1,'beta'), (0,1))；``1`` < ``beta``（数字段 (0,..) < 文本段 (1,..)）。
    """
    parts: list[tuple[int, Any]] = []
    for token in str(pre or "").split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token))
    return tuple(parts)


def semver_key(value: str) -> tuple | None:
    """解析 semver（带可选 prerelease/build 后缀）→ 可比较键；不可解析返回 None。

    build 元数据（``+build``）不参与比较（semver 规范第 10 条）。1.2 与 1.2.0
    等价（缺省段补 0）——节点端 versionNumberRe 探出来的版本偶尔只有两段。
    """
    match = _SEMVER_RE.match(_clean_version(value))
    if not match:
        return None
    major, minor, patch, pre = match.groups()
    return (
        int(major),
        int(minor or 0),
        int(patch or 0),
        (1, ()) if pre is None else (0, _prerelease_key(pre)),
    )


def editor_needs_upgrade(current: str, latest: str) -> bool:
    """已装版本是否落后于最新版。任一侧解析失败（不可比）一律 False——
    「比不了」不等于「能升级」，宁可少报也不虚报（升级一轮数分钟，误报
    让用户白等一场，漏报只是少个徽标）。"""
    current_key = semver_key(current)
    latest_key = semver_key(latest)
    if current_key is None or latest_key is None:
        return False
    return latest_key > current_key


# ── dist-tags 拉取 ────────────────────────────────────────────────────────────

def dist_tags_url(registry_base: str, package: str) -> str:
    """npm dist-tags 端点。scoped 包路径里的 ``/`` 必须编码（%2f）、``@`` 保留
    ——npm registry 与 npmmirror 都按 ``/-/package/<encoded>/dist-tags`` 承载
    scoped 包；裸斜杠路径会被当成嵌套路径 404。"""
    base = str(registry_base or "").strip().rstrip("/")
    return f"{base}/-/package/{quote(str(package), safe='@')}/dist-tags"


def _parse_dist_tags(data: Any, tag: str) -> str:
    """dist-tags JSON → 目标 tag 的版本号；形状不对/缺 tag 抛 RuntimeError。

    目标 tag 缺失时回退 latest（tag 改名不该把整条编辑器线判死）。
    """
    if not isinstance(data, dict):
        raise RuntimeError("dist-tags 响应不是对象")
    version = str(data.get(tag) or data.get("latest") or "").strip().lstrip("vV")
    if not version:
        raise RuntimeError(f"dist-tags 缺 {tag} 标签")
    return version


def _npm_registry_base() -> str:
    """与节点编辑器安装同源的 registry 基址；配置缺失回落 npmjs 官方源。"""
    try:
        from . import config

        base = str(config.settings.mirror_settings().get("npm_registry") or "").strip()
    except Exception:  # noqa: BLE001 - 配置层任何意外都退回官方源
        base = ""
    return (base or "https://registry.npmjs.org").rstrip("/")


async def _fetch_dist_tags(session: aiohttp.ClientSession, url: str, tag: str) -> str:
    async with session.get(url, headers={"User-Agent": "ai-lubricant-editor-catalog"}) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}（{url}）")
        data = await response.json(content_type=None)
    return _parse_dist_tags(data, tag)


def _parse_cursor_version(text: str) -> str:
    """从 cursor 官方安装脚本里解出版本号（``$version = '...'``）。

    解析不到抛 RuntimeError——脚本改版时就该如实报失败（stale），而不是塞一个
    猜的值。返回去 v 前缀的裸串（脚本里本来就没有 v）。
    """
    match = _CURSOR_VERSION_RE.search(str(text or ""))
    if not match:
        raise RuntimeError("cursor 安装脚本里未找到 $version")
    return _clean_version(match.group(1))


async def _fetch_cursor_version(session: aiohttp.ClientSession) -> str:
    async with session.get(
        CURSOR_INSTALL_SCRIPT_URL, headers={"User-Agent": "ai-lubricant-editor-catalog"}
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}（{CURSOR_INSTALL_SCRIPT_URL}）")
        return _parse_cursor_version(await response.text())


def _parse_codearts_version(data: Any) -> str:
    """从 codearts 版本清单 JSON（{os,arch,url} 数组）解出版本号。

    各行 url 同版本号，取第一行即可；解析不到抛 RuntimeError（同 cursor 口径：
    清单改版就该如实报失败，不塞猜的值）。
    """
    if not isinstance(data, list) or not data:
        raise RuntimeError("codearts 版本清单不是非空数组")
    url = str((data[0] or {}).get("url") or "")
    match = _CODEARTS_VERSION_RE.search(url)
    if not match:
        raise RuntimeError("codearts 版本清单 url 里未找到版本号")
    return _clean_version(match.group(1))


async def _fetch_codearts_version(session: aiohttp.ClientSession) -> str:
    async with session.get(
        CODEARTS_VERSION_MANIFEST_URL, headers={"User-Agent": "ai-lubricant-editor-catalog"}
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}（{CODEARTS_VERSION_MANIFEST_URL}）")
        return _parse_codearts_version(await response.json(content_type=None))


async def refresh() -> dict[str, Any]:
    """拉一轮全部编辑器的 dist-tags，合并进快照（内存 + PG，best-effort）。

    单包失败只丢该包本轮更新（保留上次值），其余照常；本轮有任何失败就把
    整体置 stale——「部分新」的快照比「看起来全对」的快照诚实。永远不抛。
    """
    global _snapshot
    registry = _npm_registry_base()
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    failures: list[str] = []
    timeout = aiohttp.ClientTimeout(total=20)
    async with _lock:
        merged = dict(_snapshot.get("editors") or {})
        # cursor.com 部分响应携带超长 header（aiohttp 默认 8KB 上限），放宽到 128KB；
        # 对 npm 的小响应无副作用。
        async with aiohttp.ClientSession(
            timeout=timeout, max_field_size=131072, max_line_size=131072
        ) as session:
            results = await asyncio.gather(
                *(
                    _fetch_dist_tags(session, dist_tags_url(registry, pkg), tag)
                    for pkg, tag in EDITOR_NPM_SOURCES.values()
                ),
                return_exceptions=True,
            )
            try:
                cursor_version = await _fetch_cursor_version(session)
            except Exception as exc:  # noqa: BLE001 - 单源失败不拖累其它编辑器
                cursor_version = exc
            try:
                codearts_version = await _fetch_codearts_version(session)
            except Exception as exc:  # noqa: BLE001 - 单源失败不拖累其它编辑器
                codearts_version = exc
        for (editor, _pkg_tag), result in zip(EDITOR_NPM_SOURCES.items(), results):
            if isinstance(result, BaseException):
                failures.append(editor)
                logger.debug("[editor-release] {} dist-tags fetch failed: {}", editor, result)
                continue
            merged[editor] = {"version": result, "fetched_at": now}
        if isinstance(cursor_version, BaseException):
            failures.append("cursor")
            logger.debug("[editor-release] cursor version fetch failed: {}", cursor_version)
        else:
            merged["cursor"] = {"version": cursor_version, "fetched_at": now}
        if isinstance(codearts_version, BaseException):
            failures.append("codearts")
            logger.debug("[editor-release] codearts version fetch failed: {}", codearts_version)
        else:
            merged["codearts"] = {"version": codearts_version, "fetched_at": now}
        next_snapshot = {
            "editors": merged,
            "updated_at": now,
            "stale": bool(failures),
        }
        # 内存先落地：PG 写失败（本地无 DB / 连接池未初始化）只降级不丢数据。
        _snapshot = copy.deepcopy(next_snapshot)
        try:
            from db import PostgresClient

            await PostgresClient.set_config(SNAPSHOT_KEY, next_snapshot)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[editor-release] set_config failed (in-memory snapshot still updated): {}", exc)
    if failures:
        logger.warning("[editor-release] refresh partially failed ({}): {}", len(failures), ",".join(failures))
    else:
        logger.info("[editor-release] synced {} editors from {}", len(merged), registry)
    return {"ok": not failures, **copy.deepcopy(_snapshot)}


async def load_snapshot() -> None:
    """启动时从 PG 恢复上次成功快照（多实例/重启后不等首轮拉取即有数据）。"""
    global _snapshot
    try:
        from db import PostgresClient

        stored = await PostgresClient.get_config(SNAPSHOT_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[editor-release] load snapshot failed: {}", exc)
        return
    if isinstance(stored, dict) and isinstance(stored.get("editors"), dict):
        _snapshot = copy.deepcopy(stored)
        logger.info(
            "[editor-release] loaded snapshot editors={} updated_at={}",
            len(_snapshot.get("editors") or {}),
            _snapshot.get("updated_at") or "(never)",
        )


async def reload_from_db() -> None:
    await load_snapshot()


async def sync_loop() -> None:
    interval = max(300, int(os.getenv("EDITOR_RELEASE_SYNC_INTERVAL", str(DEFAULT_SYNC_SECONDS))))
    while True:
        try:
            await refresh()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[editor-release] sync cycle failed: {}", exc)
        await asyncio.sleep(interval)


# ── 消费侧（节点详情接口） ────────────────────────────────────────────────────

def editor_upgrade_status_for(caps: dict | None, snapshot: dict | None = None) -> dict[str, Any]:
    """节点 capabilities + 最新版本快照 → 每条编辑器线的升级判定。

    返回 ``{stale, editors: [{editor, current, latest, needs_upgrade}]}``，只含
    有版本线的编辑器（npm dist-tags + cursor 安装脚本两路源；lubricant 内置、
    ocr 非编辑器不参与，消费侧显示「—」）。current 取 ``editor_version_<editor>``
    标签（节点探测上报）；latest 取快照（可能为空串=尚无数据）。``snapshot``
    参数是测试缝，生产读全局快照。
    """
    caps = caps or {}
    snap = snapshot if snapshot is not None else _snapshot
    latest_map = snap.get("editors") or {}
    rows = []
    for editor in VERSION_TRACKED_EDITORS:
        current = _clean_version(caps.get(f"editor_version_{editor}") or "")
        latest = _clean_version((latest_map.get(editor) or {}).get("version"))
        rows.append(
            {
                "editor": editor,
                "current": current,
                "latest": latest,
                "needs_upgrade": editor_needs_upgrade(current, latest),
            }
        )
    return {"stale": bool(snap.get("stale")), "editors": rows}
