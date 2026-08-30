"""市场路由。

GitHub 仍是市场数据的唯一真相源。分两组，对应「看市场」与「管市场」：

- ``router``（公开 ``/status``）：只要配了 owner/repo 就挂载，供前端拿仓库坐标后
  直读 GitHub raw。不返回 token。
- ``admin_router``（``/admin/*``）：额外要求 github_token 才挂载，复用平台管理员
  登录（``_require_admin``），用服务端 token 代管写入 GitHub。

因此普通部署只填仓库地址即可看市场；只有市场管理员需要再配 token。未配 token 时
``/admin/*`` 不挂载，端点返回 404，管理导航也不显示。
"""
from __future__ import annotations

import datetime as _dt
import asyncio
import hashlib
import json
import os
import re
from functools import wraps
from typing import Any
from urllib.parse import quote

import aiohttp
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile

from ..deps import get_current_user
from ..git_clients import GitClientError
from ..models import User
from . import config as mp_config
from .github import MarketplaceGitHub
from .source_config import (
    get_source_config_async,
    public_view,
    update_source_config,
)
from .validator import (
    MARKET_EXPORT_SCHEMA,
    MARKET_INDEX_SCHEMA,
    empty_index,
    identify_mobile_asset,
    identify_node_asset,
    index_path,
    index_summary,
    item_path,
    normalize_import_body,
    safe_item_id,
    validate_manifest,
    validate_mobile_release,
    validate_node_release,
)

# 升级链路的唯一真相源：仓库里这份文件描述"当前最新正式版本"。
NODE_RELEASE_PATH = "node-releases/version.json"
NODE_RELEASE_SCHEMA = "ai-lubricant.node-release/v1"
# 移动端（控制 App）发行链路，与节点同构但独立管线。
MOBILE_RELEASE_PATH = "mobile-releases/version.json"
MOBILE_RELEASE_SCHEMA = "ai-lubricant.mobile-release/v1"
MOBILE_VERSION_SCHEMA = "ai-lubricant.mobile-version/v1"

router = APIRouter(prefix="/api/v1/marketplace", tags=["marketplace"])
# 管理接口单独成组：只有配了 github_token 时才挂载（见 mount_routes）。
admin_router = APIRouter(prefix="/api/v1/marketplace", tags=["marketplace-admin"])

# channels index 是 read-modify-write；导入任务与批量删除共用一把进程内锁，避免同进程
# 并发请求互相覆盖索引。多实例/仓库外部写入仍由 GitHub SHA 冲突反馈。
_marketplace_channels_write_lock = asyncio.Lock()


async def _require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def _client() -> MarketplaceGitHub:
    return MarketplaceGitHub(mp_config.settings)


def _valid_module(module: str) -> bool:
    return module in mp_config.settings.modules


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


async def _touch_market_marker(client: MarketplaceGitHub, module: str) -> None:
    """Keep a small root marker so raw consumers can reject arbitrary repositories."""
    path = "marketplace.json"
    existing = await client.read_json_or_none(path)
    marker = existing[0] if existing and isinstance(existing[0], dict) else {}
    modules = set(marker.get("modules") or [])
    modules.add(module)
    await client.write_json(
        path,
        {"schema": "ai-lubricant.market.v1", "modules": sorted(modules), "updated_at": _now()},
        "market: update root marker",
    )


def _explain_git_write_error(detail: str) -> str:
    """把 GitHub Contents/Releases 写失败的错误翻译成可执行的人话。

    ``detail`` 是 ``GitClientError`` 的 ``str()``，按设计不含 token，可直接回显。
    """
    if "not accessible by personal access token" in detail or "HTTP 403" in detail:
        return (
            "GitHub token 没有仓库 Contents 写权限。fine-grained PAT 需在 GitHub token "
            "设置里勾选该仓库的 Contents: Read and write；或改用具备 repo 权限的 classic PAT。"
        )
    if "HTTP 404" in detail:
        return "仓库或分支访问不到（404）：检查仓库地址/分支，以及 token 的仓库访问范围。"
    return detail


def _explain_write_failures(failed: list[dict]) -> str:
    """把 ``import_current_channels`` 的 per-item 失败汇总成一条人话。"""
    flat: list[str] = []
    for item in failed:
        flat.extend(str(e) for e in (item.get("errors") or []))
    joined = " | ".join(flat)[:800]
    if not joined:
        return "没有写入任何渠道模板（未知原因）"
    return f"没有写入任何渠道模板：{_explain_git_write_error(joined)}"


def _github_write_guard(action: str):
    """把市场写侧 GitHub 错误统一翻译后返回给前端，避免裸 500。"""
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except GitClientError as exc:
                raise HTTPException(status_code=502, detail=f"{action}失败：{_explain_git_write_error(str(exc))}")
        return wrapper
    return decorator


async def _refresh_node_release_marker(client: MarketplaceGitHub) -> dict:
    """把所有 published 非测试版本投影成 ``node-releases/version.json``。

    升级链路只读这一个文件，因此这里是它的唯一写入点。草稿与测试版本被排除：
    它们可以在市场管理里查看，但不该让线上节点自动认为需要升级。没有可用版本时
    仍写一份空 schema 文件，让消费侧能区分"暂无版本"与"仓库不是市场"。

    一个版本不一定覆盖所有平台——某平台可能只在较旧的版本里存在。因此这里不再
    只取全局最新一个版本的全部 assets，而是遍历全部 published 非测试版本，按
    ``(component, role, platform, arch)`` 分组，组内取版本号最大的那条 asset，
    合并成一份 assets 列表。每条 asset 带上它来源版本的 ``version`` 字段，这样
    升级/安装能拿到该平台各自的版本号与下载链接。顶层 ``version`` 仍取全局最大，
    供"是否有更新"粗略指示。
    """
    index, _sha = await _read_index(client, "node-versions")
    rows = [row for row in (index.get("items") or []) if isinstance(row, dict)]
    candidates = [
        row for row in rows
        if row.get("status") == "published" and not row.get("test_version")
    ]

    payload: dict = {"schema": NODE_RELEASE_SCHEMA, "version": "", "version_notes": "", "assets": [], "updated_at": _now()}
    best_manifest: dict | None = None  # 全局版本号最大的 manifest，用于顶层 version_notes/release_tag
    # (component, role, platform, arch) -> (version_sort_key, asset_with_version)
    latest_assets: dict[tuple, tuple[tuple, dict]] = {}
    for row in candidates:
        raw_id = str(row.get("id") or "")
        safe = safe_item_id(raw_id.replace("/", "."))
        if not safe:
            continue
        got = await client.read_json_or_none(item_path("node-versions", safe))
        if not got or not isinstance(got[0], dict):
            continue
        manifest = got[0]
        if manifest.get("status") != "published" or manifest.get("test_version"):
            continue
        version = str(manifest.get("version") or "")
        version_key = _version_sort_key(version)
        if best_manifest is None or version_key > _version_sort_key(str(best_manifest.get("version") or "")):
            best_manifest = manifest
        for asset in (manifest.get("assets") or []):
            if not isinstance(asset, dict):
                continue
            # 用 identify_node_asset 拿权威的 component/role/platform/arch，与校验口径一致。
            ident = identify_node_asset(asset.get("filename"))
            if not ident:
                continue
            key = (ident["component"], ident["role"], ident["platform"], ident["arch"])
            existing = latest_assets.get(key)
            if existing is None or version_key > existing[0]:
                asset_with_version = {**asset, "version": version}
                latest_assets[key] = (version_key, asset_with_version)

    if latest_assets:
        assets = [latest_assets[key][1] for key in latest_assets]
        # 稳定排序，避免每次写 version.json 因字典顺序漂移产生无意义的 diff。
        assets.sort(key=lambda a: (str(a.get("component") or ""), str(a.get("role") or ""), str(a.get("platform") or ""), str(a.get("arch") or "")))
        payload["assets"] = assets
    if best_manifest is not None:
        payload.update({
            "version": str(best_manifest.get("version") or ""),
            "version_notes": str(best_manifest.get("version_notes") or ""),
            "release_tag": str(best_manifest.get("release_tag") or ""),
        })
        errors = validate_node_release(payload)
        if errors:
            raise HTTPException(status_code=400, detail={"error": "version.json 生成失败", "errors": errors})
    await client.write_json(
        NODE_RELEASE_PATH,
        payload,
        f"market(node-versions): version.json -> {payload['version'] or 'empty'}",
    )
    return payload


def _version_sort_key(version: str) -> tuple:
    """semver 排序键；非法版本排到最后（视作最小）。"""
    parts = re.split(r"[.\-+]", version.strip())
    key = []
    for part in parts[:3]:
        key.append(int(part) if part.isdigit() else -1)
    while len(key) < 3:
        key.append(-1)
    return tuple(key)


async def _refresh_mobile_release_marker(client: MarketplaceGitHub) -> dict:
    """把最新 published 移动端版本投影成 ``mobile-releases/version.json``。

    与节点侧 ``_refresh_node_release_marker`` 同构，也是这份文件的唯一写入点。
    差别在于移动端只有一个 Android 产物、不分平台/架构矩阵，因此不需要按
    ``(platform, arch)`` 分组取各自最新——直接取全局版本号最大的那条 published
    manifest 即可。草稿被排除，避免线上 App 自动认为需要升级。

    iOS 没有可下载资产（只能去 App Store），因此它的最新版本与商店链接放在顶层
    可选 ``ios`` 块里，取自同一条 manifest。
    """
    index, _sha = await _read_index(client, "mobile-versions")
    rows = [row for row in (index.get("items") or []) if isinstance(row, dict)]
    candidates = [row for row in rows if row.get("status") == "published"]

    payload: dict = {
        "schema": MOBILE_RELEASE_SCHEMA, "version": "", "version_notes": "",
        "assets": [], "updated_at": _now(),
    }
    best_manifest: dict | None = None
    for row in candidates:
        raw_id = str(row.get("id") or "")
        safe = safe_item_id(raw_id.replace("/", "."))
        if not safe:
            continue
        got = await client.read_json_or_none(item_path("mobile-versions", safe))
        if not got or not isinstance(got[0], dict):
            continue
        manifest = got[0]
        if manifest.get("status") != "published":
            continue
        version = str(manifest.get("version") or "")
        if best_manifest is None or _version_sort_key(version) > _version_sort_key(str(best_manifest.get("version") or "")):
            best_manifest = manifest

    if best_manifest is not None:
        version = str(best_manifest.get("version") or "")
        assets = []
        for asset in (best_manifest.get("assets") or []):
            if not isinstance(asset, dict):
                continue
            if not identify_mobile_asset(asset.get("filename")):
                continue
            assets.append({**asset, "version": version})
        payload.update({
            "version": version,
            "version_notes": str(best_manifest.get("version_notes") or ""),
            "release_tag": str(best_manifest.get("release_tag") or ""),
            "assets": assets,
        })
        store_url = str(best_manifest.get("ios_store_url") or "")
        if store_url:
            payload["ios"] = {"version": version, "store_url": store_url}
        errors = validate_mobile_release(payload)
        if errors:
            raise HTTPException(status_code=400, detail={"error": "mobile version.json 生成失败", "errors": errors})
    await client.write_json(
        MOBILE_RELEASE_PATH,
        payload,
        f"market(mobile-versions): version.json -> {payload['version'] or 'empty'}",
    )
    # 同进程立即生效：上传侧已有权威 payload，不必等 raw 定时同步（并广播给其他实例）。
    if payload.get("version"):
        try:
            import mobile_release_catalog
            await mobile_release_catalog.apply_release(payload)
        except Exception:  # noqa: BLE001 - 缓存写失败不该让发布失败，下轮 sync 会补上
            pass
    return payload


async def _refresh_channel_catalog_if_needed(module: str) -> None:
    if module != "channels":
        return
    from .channel_catalog import refresh
    await refresh()


async def _read_index(client: MarketplaceGitHub, module: str) -> tuple[dict, str]:
    """读模块索引；新仓库缺文件时返回空索引（不 500）。"""
    got = await client.read_json_or_none(index_path(module, mp_config.settings.index_name))
    if got is None:
        return empty_index(module), ""
    data, sha = got
    if not isinstance(data, dict):
        return empty_index(module), sha
    return data, sha


# ── public ──────────────────────────────────────────────────────────────────


@router.get("/status")
async def status() -> dict:
    """消费侧市场坐标；生产侧是否可写只作为独立状态返回。"""
    settings = mp_config.settings
    return {
        "enabled": settings.enabled,
        "writable": settings.writable,
        "modules": list(settings.modules),
        "owner": settings.github_owner,
        "repo": settings.github_repo,
        "branch": settings.github_branch,
        "repo_url": f"https://github.com/{settings.github_owner}/{settings.github_repo}" if settings.enabled else "",
    }


@router.get("/consumer/status")
async def consumer_status() -> dict:
    """用根标识文件校验消费侧仓库，而不是只校验配置字符串。"""
    c = mp_config.consumer_settings
    result = {
        "enabled": c.enabled,
        "verified": False,
        "modules": list(c.modules),
        "owner": c.github_owner,
        "repo": c.github_repo,
        "branch": c.github_branch,
        "repo_url": f"https://github.com/{c.github_owner}/{c.github_repo}" if c.enabled else "",
    }
    if not c.enabled:
        return result
    try:
        from providers.proxy_manager import get_proxy_manager

        url = f"https://raw.githubusercontent.com/{c.github_owner}/{c.github_repo}/{c.github_branch}/marketplace.json"
        resp = await get_proxy_manager().request(
            url=url,
            method="GET",
            headers={"User-Agent": "ai-lubricant-marketplace-consumer"},
            timeout=aiohttp.ClientTimeout(total=10),
            proxy_config_id=mp_config.settings.proxy_id or None,
        )
        if resp.status != 200:
            return result
        marker = await resp.json()
    except Exception:
        return result
    if isinstance(marker, dict) and marker.get("schema") == "ai-lubricant.market.v1":
        modules = marker.get("modules")
        if isinstance(modules, list):
            result["modules"] = [str(item) for item in modules if str(item)]
        result["verified"] = True
    return result


# ── consumer: server-proxied reads ──────────────────────────────────────────
#
# 前端不再直读 raw.githubusercontent.com（浏览器走不到服务端代理，国内必断）。改为
# 调这些公开端点，服务端经 proxy_manager 用资源中心配置的 proxy_id 出网，把 raw
# JSON 拉回来加工成页面要的形态返回。读公开仓库 raw 不需要 token；未配 proxy_id 时
# proxy_manager 隐式直连。用户侧与管理侧共用这一套，保证实时（3 秒缓存由前端持有）。

_CONSUMER_TIMEOUT = aiohttp.ClientTimeout(total=15)


def _consumer_raw_url(path: str) -> str:
    """消费侧 raw URL（无 token）：owner/repo/branch 来自 consumer_settings。"""
    c = mp_config.consumer_settings
    return (
        f"https://raw.githubusercontent.com/{quote(c.github_owner, safe='')}/"
        f"{quote(c.github_repo, safe='')}/{quote(c.github_branch or 'main', safe='')}/{path}"
    )


async def _fetch_consumer_raw(path: str) -> Any:
    """经 proxy_manager 拉 raw JSON，失败抛 GitClientError（调用方决定降级）。"""
    from providers.proxy_manager import get_proxy_manager

    url = _consumer_raw_url(path)
    try:
        resp = await get_proxy_manager().request(
            url=url,
            method="GET",
            headers={"User-Agent": "ai-lubricant-marketplace-consumer"},
            timeout=_CONSUMER_TIMEOUT,
            proxy_config_id=mp_config.settings.proxy_id or None,
        )
    except Exception as exc:  # proxy_manager 自身异常（非 HTTP 错误）
        raise GitClientError(f"GET {path} failed: {exc}") from exc
    if resp.status == 404:
        raise GitClientError(f"GET {path} returned HTTP 404")
    if resp.status >= 400:
        raise GitClientError(f"GET {path} returned HTTP {resp.status}")
    return await resp.json()


@router.get("/consumer/index/{module}")
async def consumer_index(module: str) -> dict:
    """消费侧条目列表：过滤 hidden/deleted/draft，只留 published。

    与管理端 ``/admin/catalog`` 的区别：不保留 hidden/draft（消费侧不该看到），
    不需要管理员身份。失败时返回空索引，不 500（市场不可用不应打断主功能）。
    """
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    try:
        data = await _fetch_consumer_raw(
            index_path(module, mp_config.consumer_settings.index_name)
        )
    except GitClientError:
        return empty_index(module)
    if not isinstance(data, dict):
        return empty_index(module)
    items = [
        it for it in (data.get("items") or [])
        if isinstance(it, dict) and it.get("status") == "published"
    ]
    return {**data, "module": module, "items": items}


@router.get("/consumer/item/{module}/{item}")
async def consumer_item(module: str, item: str) -> dict:
    """消费侧单条 manifest。文件不存在返回 404（调用方据此判断「无此条目」）。"""
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    safe = safe_item_id(item)
    if not safe:
        raise HTTPException(status_code=400, detail="invalid item id")
    try:
        data = await _fetch_consumer_raw(item_path(module, safe))
    except GitClientError as exc:
        if "HTTP 404" in str(exc):
            raise HTTPException(status_code=404, detail="item not found")
        raise HTTPException(status_code=502, detail=str(exc))
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="manifest is not an object")
    return data


@router.get("/consumer/version")
async def consumer_version() -> dict:
    """节点程序版本信息：返回 version.json（消费侧视图）。

    读 node_release_catalog 的内存快照（refresh 定时同步）；未同步过时现拉一次。
    不暴露 test_version 草稿：``_refresh_node_release_marker`` 已在写入侧排除。
    """
    import node_release_catalog as nrc

    snapshot = await nrc.get_latest_release()
    if not snapshot.get("version") and not snapshot.get("assets"):
        # 内存空：触发一次同步（不阻塞响应过久——失败就返回当前空快照）。
        try:
            snapshot = await nrc.refresh(publish=False)
        except Exception:
            pass
    return {
        "version": str(snapshot.get("version") or ""),
        "version_notes": str(snapshot.get("version_notes") or ""),
        "release_tag": str(snapshot.get("release_tag") or ""),
        "assets": snapshot.get("assets") or [],
        "updated_at": str(snapshot.get("updated_at") or ""),
        "stale": bool(snapshot.get("stale")),
    }


@router.get("/consumer/mobile-version")
async def consumer_mobile_version() -> dict:
    """移动端（控制 App）版本信息：返回 mobile-releases/version.json（消费侧视图）。

    与节点 ``/consumer/version`` 同构且同样公开：APK 直链本身就是公开的 GitHub
    Release 资产，App 在登录前也要能查更新。Android 拿 assets 里的直链自行下载
    安装；iOS 只用 ``ios`` 块跳商店。
    """
    import mobile_release_catalog as mrc

    snapshot = await mrc.get_latest_release()
    if not snapshot.get("version") and not snapshot.get("assets"):
        try:
            snapshot = await mrc.refresh(publish=False)
        except Exception:
            pass
    android = mrc.select_android_asset(snapshot) or {}
    ios = snapshot.get("ios") if isinstance(snapshot.get("ios"), dict) else {}
    return {
        "version": str(snapshot.get("version") or ""),
        "version_notes": str(snapshot.get("version_notes") or ""),
        "release_tag": str(snapshot.get("release_tag") or ""),
        "android": {
            "version": str(android.get("version") or snapshot.get("version") or ""),
            "download_url": str(android.get("download_url") or ""),
            "digest": str(android.get("digest") or ""),
            "size_bytes": int(android.get("size_bytes") or 0),
        },
        "ios": {
            "version": str(ios.get("version") or ""),
            "store_url": str(ios.get("store_url") or ""),
        },
        "updated_at": str(snapshot.get("updated_at") or ""),
        "stale": bool(snapshot.get("stale")),
    }


# ── source config（仓库源 / 同步策略 / 代理）─────────────────────────────────
#
# 挂在公开 router 而不是 admin_router：admin_router 只在已配 token 时挂载，而“配
# token”本身就要走这里，否则第一次部署会陷入鸡生蛋。鉴权仍是平台管理员。


def _effective_view() -> dict:
    settings = mp_config.settings
    return {
        "repo_url": settings.repo_url,
        "owner": settings.github_owner,
        "repo": settings.github_repo,
        "branch": settings.github_branch,
        "modules": list(settings.modules),
        "index_name": settings.index_name,
        "enabled": settings.enabled,
        "writable": settings.writable,
    }


@router.get("/admin/source-config")
async def get_source_config_route(_: User = Depends(_require_admin)) -> dict:
    """市场源配置：DB 原值 + 已生效值。token 只回「是否已配」，不回明文。"""
    source = await get_source_config_async()
    return public_view(source, _effective_view())


@router.put("/admin/source-config")
async def update_source_config_route(
    body: dict = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """保存市场源配置并热更新。

    ``repo_url`` 传空串表示回落到内置默认仓库；``github_token`` 传空串表示保持原值
    （表单不回显明文），传 null 表示清除。保存后立刻 reload，市场无需重启即指向新仓库。
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="配置必须是对象")
    repo_url = str(body.get("repo_url") or "").strip()
    if repo_url:
        owner, repo, _branch = mp_config.parse_repo_url(repo_url)
        if not (owner and repo):
            raise HTTPException(status_code=400, detail=f"无法解析仓库地址：{repo_url}")
    source = await update_source_config(body)
    mp_config.reload_settings()
    # 渠道目录同步策略也来自这份配置：仓库/周期变了就立刻按新仓库重同步一次。
    try:
        from .channel_catalog import refresh

        await refresh()
    except Exception:
        pass
    return {"ok": True, **public_view(source, _effective_view())}


# ── admin: read ───────────────────────────────────────────────────────────────


@admin_router.get("/admin/catalog")
async def catalog(
    module: str = Query(...),
    q: str | None = None,
    kind: str | None = None,
    _: User = Depends(_require_admin),
) -> dict:
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    data, _sha = await _read_index(_client(), module)
    items = data.get("items") if isinstance(data.get("items"), list) else []
    # 管理视图保留 hidden：隐藏是可逆操作，管理员要能看到并改回 published。
    # 消费侧（前端直读 raw）自己过滤 hidden/deleted，与这里无关。
    items = [it for it in items if it.get("status") != "deleted"]
    if kind:
        items = [it for it in items if it.get("kind") == kind]
    if q:
        needle = q.lower()
        items = [it for it in items if needle in str(it).lower()]
    return {**data, "module": module, "items": items}


@admin_router.get("/admin/items/{module}/{item}")
async def get_item(module: str, item: str, _: User = Depends(_require_admin)) -> dict:
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    safe = safe_item_id(item)
    if not safe:
        raise HTTPException(status_code=400, detail="invalid item id")
    try:
        data, _sha = await _client().read_json(item_path(module, safe))
    except GitClientError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return data


@admin_router.get("/admin/export")
async def export(module: str | None = None, _: User = Depends(_require_admin)) -> dict:
    client = _client()
    mods = [module] if module else list(mp_config.settings.modules)
    out: dict[str, Any] = {}
    for mod in mods:
        if not _valid_module(mod):
            raise HTTPException(status_code=400, detail=f"unknown module: {mod}")
        index, _sha = await _read_index(client, mod)
        manifests: dict[str, Any] = {}
        for it in index.get("items", []) or []:
            raw_id = str(it.get("id") or "")
            path = it.get("item_path") or item_path(mod, raw_id.replace("/", "."))
            try:
                data, _s = await client.read_json(path)
                manifests[raw_id] = data
            except GitClientError:
                pass
        out[mod] = {"index": index, "manifests": manifests}
    return {"schema": MARKET_EXPORT_SCHEMA, "exported_modules": mods, "modules": out}


# ── admin: write ──────────────────────────────────────────────────────────────


@admin_router.get("/admin/channels/exportable")
async def list_exportable_channels(_: User = Depends(_require_admin)) -> dict:
    """当前平台可发布为模板的渠道清单，供「从当前平台导入」弹框多选。

    只读基础配置（不碰账号/密钥），并标出该渠道是否已在市场发布过对应模板，
    弹框据此默认只勾选未发布的。
    """
    import config
    from db import PostgresClient
    from .channel_template_export import build_manifest

    index, _sha = await _read_index(_client(), "channels")
    published = {str(item.get("id") or "") for item in (index.get("items") or []) if isinstance(item, dict)}

    items: list[dict] = []
    for name in sorted(await config.Config.get_providers()):
        cfg = await PostgresClient.get_provider_base_config(name)
        if not isinstance(cfg, dict):
            continue
        # 复用导出器算 id，保证弹框里显示的「已发布」判定与真正写入的 id 完全一致。
        manifest = build_manifest(name, cfg, {})
        template_id = str(manifest.get("id") or "")
        items.append({
            "provider": name,
            "display_name": str(cfg.get("remark") or name),
            "builtin_type": str(cfg.get("builtin_type") or cfg.get("type") or "custom"),
            "base_url": str(cfg.get("base_url") or ""),
            "enabled": cfg.get("enabled") is not False,
            "template_id": template_id,
            "published": template_id in published,
        })
    return {"items": items}


@admin_router.post("/admin/channels/import-current")
async def import_current_channels(
    body: dict = Body(default={}), _: User = Depends(_require_admin)
) -> dict:
    """把选中渠道的基础配置发布到市场仓库；从不读取账号。

    ``body.providers`` 为空/缺省时导出全部（脚本与旧调用方沿用这一行为）。
    """
    import config
    from db import PostgresClient
    from limit_policy_store import get_effective_provider_policy
    from .channel_template_export import build_manifest, resolve_requested_providers

    client = _client()
    index, _sha = await _read_index(client, "channels")
    by_id = {str(item.get("id")): item for item in (index.get("items") or []) if isinstance(item, dict)}
    written: list[str] = []
    failed: list[dict] = []
    available = set(await config.Config.get_providers())
    providers, unknown = resolve_requested_providers(
        body.get("providers") if isinstance(body, dict) else None, available,
    )
    if unknown:
        raise HTTPException(status_code=400, detail=f"渠道不存在：{', '.join(unknown)}")
    for name in providers:
        try:
            cfg = await PostgresClient.get_provider_base_config(name)
            if not isinstance(cfg, dict):
                raise ValueError("渠道基础配置不存在")
            policy = await get_effective_provider_policy(name, refresh=True)
            manifest = build_manifest(name, cfg, policy)
            errors = validate_manifest("channels", manifest)
            if errors:
                failed.append({"provider": name, "errors": errors})
                continue
            safe = safe_item_id(str(manifest["id"]).replace("/", "."))
            await client.write_json(item_path("channels", safe), manifest, f"market(channels): import {name}")
            by_id[str(manifest["id"])] = index_summary("channels", manifest)
            written.append(str(manifest["id"]))
        except GitClientError as exc:
            # 网络/权限类错误（含 token 缺 Contents 写权限的 403）：逐条记下，不中断其余渠道。
            failed.append({"provider": name, "errors": [_explain_git_write_error(str(exc))]})
        except Exception as exc:
            failed.append({"provider": name, "errors": [str(exc)]})
    # 一条都没写成功就别再去碰 index/marker：没有写权限时那只会再抛一次 403，
    # 且把可执行的逐条错误信息吞成不透明的 500。
    if not written:
        return {
            "written": [],
            "failed": failed,
            "index_count": len(by_id),
            "error": _explain_write_failures(failed),
        }
    index.update({
        "schema": MARKET_INDEX_SCHEMA,
        "module": "channels",
        "updated_at": _now(),
        "items": sorted(by_id.values(), key=lambda item: str(item.get("id") or "")),
    })
    try:
        await client.write_json(index_path("channels", mp_config.settings.index_name), index, "market(channels): import current providers")
    except GitClientError as exc:
        # 条目已写但 index 没更新：如实返回，前端据此提示「已写 N 条但目录更新失败」。
        return {
            "written": written,
            "failed": failed,
            "index_count": len(by_id),
            "error": f"渠道模板已写入，但目录更新失败：{_explain_git_write_error(str(exc))}",
        }
    try:
        await _touch_market_marker(client, "channels")
    except GitClientError as exc:
        return {
            "written": written,
            "failed": failed,
            "index_count": len(index["items"]),
            "error": f"渠道模板和目录已写入，但市场标记更新失败：{_explain_git_write_error(str(exc))}",
        }
    await _refresh_channel_catalog_if_needed("channels")
    return {"written": written, "failed": failed, "index_count": len(index["items"])}


async def _run_channel_import_job(job_id: str, providers: list[str], overwrite: bool) -> None:
    """后台顺序导入渠道模板并持续更新内存 job 状态。"""
    import config
    from db import PostgresClient
    from limit_policy_store import get_effective_provider_policy
    from . import channel_import_jobs
    from .channel_template_export import build_manifest

    client = _client()
    try:
        async with _marketplace_channels_write_lock:
            channel_import_jobs.set_phase(job_id, "importing")
            index, _sha = await _read_index(client, "channels")
            by_id = {str(item.get("id")): item for item in (index.get("items") or []) if isinstance(item, dict)}
            changed = False
            for name in providers:
                channel_import_jobs.set_item(job_id, name, "importing")
                try:
                    cfg = await PostgresClient.get_provider_base_config(name)
                    if not isinstance(cfg, dict):
                        raise ValueError("渠道基础配置不存在")
                    policy = await get_effective_provider_policy(name, refresh=True)
                    manifest = build_manifest(name, cfg, policy)
                    template_id = str(manifest.get("id") or "")
                    errors = validate_manifest("channels", manifest)
                    if errors:
                        raise ValueError("；".join(errors))
                    if template_id in by_id and not overwrite:
                        channel_import_jobs.set_item(job_id, name, "skipped", template_id=template_id)
                        continue
                    safe = safe_item_id(template_id.replace("/", "."))
                    if not safe:
                        raise ValueError("模板 id 非法")
                    await client.write_json(item_path("channels", safe), manifest, f"market(channels): import {name}")
                    by_id[template_id] = index_summary("channels", manifest)
                    changed = True
                    channel_import_jobs.set_item(job_id, name, "written", template_id=template_id)
                except GitClientError as exc:
                    channel_import_jobs.set_item(job_id, name, "failed", error=_explain_git_write_error(str(exc)))
                except Exception as exc:  # noqa: BLE001
                    channel_import_jobs.set_item(job_id, name, "failed", error=str(exc))

            job = channel_import_jobs.get_job(job_id)
            if job is None:
                return
            if changed:
                channel_import_jobs.set_phase(job_id, "finalizing_index")
                index.update({
                    "schema": MARKET_INDEX_SCHEMA,
                    "module": "channels",
                    "updated_at": _now(),
                    "items": sorted(by_id.values(), key=lambda item: str(item.get("id") or "")),
                })
                await client.write_json(
                    index_path("channels", mp_config.settings.index_name),
                    index,
                    "market(channels): import selected providers",
                )
                channel_import_jobs.set_phase(job_id, "finalizing_marker")
                await _touch_market_marker(client, "channels")
                channel_import_jobs.set_phase(job_id, "refreshing_catalog")
                from . import channel_catalog
                refresh_result = await channel_catalog.refresh()
                warning = "" if refresh_result.get("ok") else str(refresh_result.get("error") or "渠道目录缓存刷新失败")
            else:
                warning = ""
            channel_import_jobs.mark_done(job_id, warning=warning)
    except asyncio.CancelledError:
        raise
    except GitClientError as exc:
        channel_import_jobs.mark_failed(job_id, _explain_git_write_error(str(exc)))
    except Exception as exc:  # noqa: BLE001
        channel_import_jobs.mark_failed(job_id, str(exc))


@admin_router.post("/admin/channels/import-jobs", status_code=202)
async def start_channel_import_job(
    body: dict = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """启动渠道模板后台导入；job API 要求显式非空选择，绝不把空数组解释为全部。"""
    import config
    from . import channel_import_jobs
    from .channel_template_export import resolve_requested_providers

    raw = body.get("providers") if isinstance(body, dict) else None
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="providers 必须是非空数组，请明确选择要导入的渠道")
    available = set(await config.Config.get_providers())
    providers, unknown = resolve_requested_providers(raw, available)
    if unknown:
        raise HTTPException(status_code=400, detail=f"渠道不存在：{', '.join(unknown)}")
    if not providers:
        raise HTTPException(status_code=400, detail="请至少选择一个渠道")
    job_id, active_job_id = channel_import_jobs.create_job(
        providers, overwrite=bool(body.get("overwrite", False)),
    )
    if not job_id:
        raise HTTPException(
            status_code=409,
            detail={"error": "已有渠道模板导入任务正在执行", "active_job_id": active_job_id},
        )
    task = asyncio.create_task(
        _run_channel_import_job(job_id, providers, bool(body.get("overwrite", False))),
        name=f"channel-import-{job_id}",
    )
    channel_import_jobs.set_task(job_id, task)
    return {"job_id": job_id, "status": "queued", "total": len(providers)}


@admin_router.get("/admin/channels/import-jobs/{job_id}")
async def get_channel_import_job(job_id: str, _: User = Depends(_require_admin)) -> dict:
    from . import channel_import_jobs
    job = channel_import_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="导入任务不存在、已过期或服务已重启")
    return channel_import_jobs.public_state(job)


@admin_router.post("/admin/channels/batch-delete")
async def batch_delete_channel_templates(
    body: dict = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """批量硬删除渠道模板：manifest 顺序删，channels index 只重写一次。"""
    raw_ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    requested: list[str] = []
    for raw in raw_ids:
        item_id = str(raw or "").strip()
        if item_id and item_id not in requested:
            requested.append(item_id)
    if not requested:
        raise HTTPException(status_code=400, detail="请至少选择一个渠道模板")

    client = _client()
    deleted: list[str] = []
    failed: list[dict] = []
    results: list[dict] = []
    warnings: list[str] = []
    index_updated = False
    marker_updated = False
    catalog_refreshed = False

    async with _marketplace_channels_write_lock:
        index, _sha = await _read_index(client, "channels")
        rows = [item for item in (index.get("items") or []) if isinstance(item, dict)]
        by_id = {str(item.get("id") or ""): item for item in rows}
        successful_ids: set[str] = set()
        for requested_id in requested:
            canonical = requested_id if requested_id in by_id else requested_id.replace(".", "/")
            if canonical not in by_id:
                error = "模板不在渠道目录中"
                failed.append({"id": requested_id, "error": error, "phase": "lookup"})
                results.append({"id": requested_id, "ok": False, "error": error, "phase": "lookup"})
                continue
            safe = safe_item_id(canonical.replace("/", "."))
            if not safe:
                error = "模板 id 非法"
                failed.append({"id": canonical, "error": error, "phase": "validate"})
                results.append({"id": canonical, "ok": False, "error": error, "phase": "validate"})
                continue
            try:
                # False=manifest 已不存在，仍视为幂等成功，顺便修复悬空 index。
                await client.delete_file(item_path("channels", safe), f"market(channels): batch delete {canonical}")
                successful_ids.add(canonical)
                deleted.append(canonical)
                results.append({"id": canonical, "ok": True})
            except GitClientError as exc:
                error = _explain_git_write_error(str(exc))
                failed.append({"id": canonical, "error": error, "phase": "manifest"})
                results.append({"id": canonical, "ok": False, "error": error, "phase": "manifest"})

        if successful_ids:
            index.update({
                "schema": MARKET_INDEX_SCHEMA,
                "module": "channels",
                "updated_at": _now(),
                "items": sorted(
                    [item for item in rows if str(item.get("id") or "") not in successful_ids],
                    key=lambda item: str(item.get("id") or ""),
                ),
            })
            try:
                await client.write_json(
                    index_path("channels", mp_config.settings.index_name),
                    index,
                    "market(channels): batch delete templates",
                )
                index_updated = True
            except GitClientError as exc:
                error = _explain_git_write_error(str(exc))
                return {
                    "ok": False, "phase": "index", "requested": len(requested),
                    "deleted": deleted, "failed": failed, "results": results, "count": len(deleted),
                    "index_updated": False, "marker_updated": False, "catalog_refreshed": False,
                    "warnings": [f"模板文件已删除，但目录更新失败：{error}"],
                }
            try:
                await _touch_market_marker(client, "channels")
                marker_updated = True
            except GitClientError as exc:
                warnings.append(f"市场标记更新失败：{_explain_git_write_error(str(exc))}")
            from . import channel_catalog
            refreshed = await channel_catalog.refresh()
            catalog_refreshed = bool(refreshed.get("ok"))
            if not catalog_refreshed:
                warnings.append(f"渠道目录缓存刷新失败：{refreshed.get('error') or '未知错误'}")

    return {
        "ok": not failed and not warnings,
        "requested": len(requested), "deleted": deleted, "failed": failed,
        "results": results, "count": len(deleted), "index_updated": index_updated,
        "marker_updated": marker_updated, "catalog_refreshed": catalog_refreshed,
        "warnings": warnings,
    }


@admin_router.post("/admin/node-versions/upload")
@_github_write_guard("上传节点版本")
async def upload_node_version(
    version: str = Form(...),
    version_notes: str = Form(...),
    status: str = Form("published"),
    test_version: bool = Form(False),
    files: list[UploadFile] = File(...),
    _: User = Depends(_require_admin),
) -> dict:
    """第①阶段：收文件、识别、暂存临时目录、起后台第②阶段转传 GitHub。

    立即返回 ``{job_id}``，前端轮询 ``/admin/node-versions/upload/{job_id}`` 看进度。
    """
    version = version.strip()
    status = status.strip() or "published"
    if not version:
        raise HTTPException(status_code=400, detail="version 必填")
    if status not in ("draft", "published"):
        raise HTTPException(status_code=400, detail="status 必须为 draft 或 published")
    if not files:
        raise HTTPException(status_code=400, detail="至少上传一个节点发行文件")

    from .validator import identify_node_asset, _is_node_version
    if not _is_node_version(version):
        raise HTTPException(status_code=400, detail="version 必须是日期后缀格式（YYYYMMDD-HHMM）或 semver（1.2.3）")

    from . import upload_jobs

    max_bytes = 500 * 1024 * 1024
    files_meta: list[dict] = []
    seen: set[tuple] = set()
    job_id = upload_jobs.create_job(version, [])
    tmpdir = upload_jobs.tmp_dir(job_id)
    os.makedirs(tmpdir, exist_ok=True)

    received = 0
    for upload in files:
        filename = (upload.filename or "").strip()
        ident = identify_node_asset(filename)
        if not ident:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(status_code=400, detail=f"无法识别文件「{filename or '(空)'}」；文件名必须符合节点发行产物规范")
        key = (ident["role"], ident["platform"], ident["arch"])
        if key in seen:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(status_code=400, detail=f"重复资产「{filename}」（role/platform/arch 相同）")
        seen.add(key)
        out_path = upload_jobs.tmp_path_for(job_id, filename)
        size = 0
        with open(out_path, "wb") as fh:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    upload_jobs.cleanup_job(job_id)
                    raise HTTPException(status_code=413, detail=f"单文件不能超过 500MB：{filename}")
                fh.write(chunk)
                received += len(chunk)
                upload_jobs.set_received(job_id, received)
        if size == 0:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(status_code=400, detail=f"上传文件为空：{filename}")
        files_meta.append({
            "filename": filename, "role": ident["role"], "platform": ident["platform"],
            "arch": ident["arch"], "size": size, "tmp_path": out_path,
            "content_type": upload.content_type or "application/octet-stream",
        })

    # 回填文件元信息到已创建的 job（同步 total_files，否则进度条分母恒 0）。
    job = upload_jobs.get_job(job_id)
    upload_jobs.set_files(job_id, files_meta)
    # 暂存版本说明/状态/测试标记，第②阶段写 manifest 时用。
    job["version_notes"] = version_notes
    job["status_form"] = status
    job["test_version"] = bool(test_version)

    upload_jobs.mark_to_github(job_id)
    _start_github_transfer(job_id)
    return {"job_id": job_id}


async def _run_github_transfer(job_id: str) -> None:
    """第②阶段后台任务：逐个把临时文件转传到 GitHub Release，写 manifest/index。"""
    from . import upload_jobs
    job = upload_jobs.get_job(job_id)
    if job is None:
        return
    client = _client()
    version = job["version"]
    tag = f"node-suite-{version}"
    version_notes = job.get("version_notes") or ""
    status = job.get("status_form") or "published"
    test_version = bool(job.get("test_version"))

    try:
        release = await client.get_or_create_release(
            tag, tag, version_notes, prerelease=test_version, draft=(status == "draft")
        )
        existing_assets = release.get("assets") or []
        new_assets: list[dict] = []
        # 上一轮已成功的资产（重试时从 manifest 读回，避免重复传）。先尝试读已存 manifest。
        item_id = f"node-suite-{version}"
        release_path = f"node-releases/{version}/manifest.json"
        existing_manifest = await client.read_json_or_none(release_path)
        prior_assets: list[dict] = []
        if existing_manifest and isinstance(existing_manifest[0], dict):
            prior_assets = [a for a in (existing_manifest[0].get("assets") or []) if isinstance(a, dict)]
        prior_by_key = {(a.get("role"), a.get("platform"), a.get("arch")): a for a in prior_assets}

        for f in job["files"]:
            if f["state"] == "done":
                # 已成功的（重试场景），直接沿用 prior asset。
                pa = prior_by_key.get((f["role"], f["platform"], f["arch"]))
                if pa:
                    new_assets.append(pa)
                continue
            f["state"] = "uploading"
            upload_jobs.set_file_state(job_id, f["filename"], "uploading")
            try:
                existing = next((a for a in existing_assets if a.get("name") == f["filename"]), None)
                if existing and existing.get("id"):
                    await client.delete_release_asset(int(existing["id"]))
                with open(f["tmp_path"], "rb") as fh:
                    data = fh.read()
                asset = await client.upload_release_asset(release, f["filename"], data, f.get("content_type") or "application/octet-stream")
                new_assets.append({
                    "filename": f["filename"], "component": _component_for_role(f["role"]),
                    "role": f["role"], "platform": f["platform"], "arch": f["arch"],
                    "format": "tar.gz" if f["role"] == "runtime" else "executable",
                    "download_url": asset.get("browser_download_url"),
                    "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                    "size_bytes": f["size"], "asset_id": asset.get("id"),
                })
                upload_jobs.set_file_state(job_id, f["filename"], "done")
            except Exception as exc:  # noqa: BLE001
                upload_jobs.set_file_state(job_id, f["filename"], "failed", str(exc))
                continue

        failed = [f for f in upload_jobs.get_job(job_id)["files"] if f["state"] == "failed"]
        if failed:
            upload_jobs.mark_failed(job_id, f"{len(failed)} 个文件转传 GitHub 失败")
            return

        # 全部成功：finalizing —— 写 manifest / index / version.json。
        job["phase"] = "finalizing"
        safe = safe_item_id(item_id)
        by_key = {(a.get("role"), a.get("platform"), a.get("arch")): a for a in prior_assets}
        for asset in new_assets:
            by_key[(asset["role"], asset["platform"], asset["arch"])] = asset
        merged_assets = list(by_key.values())
        manifest = {
            "schema": "ai-lubricant.node-version/v1", "id": item_id, "kind": "node_program_version",
            "name": "node-suite", "display_name": f"节点程序套件 {version}", "version": version,
            "version_notes": version_notes, "status": status, "test_version": test_version,
            "assets": merged_assets, "release_tag": tag,
            "category": "node-suite", "tags": ["node", "agent-compose"],
        }
        errors = validate_manifest("node-versions", manifest)
        if errors:
            upload_jobs.mark_failed(job_id, "manifest 校验失败: " + "; ".join(errors))
            return
        await client.write_json(release_path, manifest, f"market(node-versions): release {item_id}")
        await client.write_json(item_path("node-versions", safe), manifest, f"market(node-versions): publish {item_id}")
        index, _sha = await _read_index(client, "node-versions")
        items = [item for item in (index.get("items") or []) if item.get("id") != item_id]
        if status == "published":
            items.append(index_summary("node-versions", manifest))
        index.update({"schema": MARKET_INDEX_SCHEMA, "module": "node-versions", "updated_at": _now(), "items": sorted(items, key=lambda item: str(item.get("id") or ""))})
        await client.write_json(index_path("node-versions", mp_config.settings.index_name), index, f"market(node-versions): index {item_id}")
        await _touch_market_marker(client, "node-versions")
        await _refresh_node_release_marker(client)
        upload_jobs.mark_done(job_id)
        upload_jobs.cleanup_job(job_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        upload_jobs.mark_failed(job_id, f"转传任务异常: {exc}")


def _component_for_role(role: str) -> str:
    return "agent-compose" if role == "runtime" else "node"


def _start_github_transfer(job_id: str) -> None:
    from . import upload_jobs
    old = upload_jobs.get_task(job_id)
    if old is not None and not old.done():
        old.cancel()
    task = asyncio.create_task(_run_github_transfer(job_id), name=f"node-upload-{job_id}")
    upload_jobs.set_task(job_id, task)


@admin_router.get("/admin/node-versions/upload/{job_id}")
async def get_upload_job(job_id: str, _: User = Depends(_require_admin)) -> dict:
    """轮询上传进度。"""
    from . import upload_jobs
    job = upload_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="上传任务不存在或已过期")
    return upload_jobs.public_state(job)


@admin_router.post("/admin/node-versions/upload/{job_id}/retry")
async def retry_upload_job(job_id: str, _: User = Depends(_require_admin)) -> dict:
    """重试：把 failed 文件标回 pending，重启第②阶段后台任务。已 done 的不重传。"""
    from . import upload_jobs
    job = upload_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="上传任务不存在或已过期")
    if not upload_jobs.reset_failed_for_retry(job_id):
        raise HTTPException(status_code=400, detail="没有可重试的失败文件")
    _start_github_transfer(job_id)
    return {"job_id": job_id, "retried": True}


# ── 移动端（控制 App）版本发布 ───────────────────────────────────────────────
#
# 与节点版本上传同构、复用同一套 upload_jobs 两阶段骨架，只是产物更简单：
# 一个 Android APK（iOS 走 App Store，只在表单里填商店链接）。


@admin_router.post("/admin/mobile-versions/upload")
@_github_write_guard("上传移动端版本")
async def upload_mobile_version(
    version: str = Form(...),
    version_notes: str = Form(...),
    status: str = Form("published"),
    ios_store_url: str = Form(""),
    files: list[UploadFile] = File(...),
    _: User = Depends(_require_admin),
) -> dict:
    """第①阶段：收 APK、识别、暂存，起后台第②阶段转传 GitHub。

    立即返回 ``{job_id}``，前端轮询 ``/admin/mobile-versions/upload/{job_id}``。
    """
    version = version.strip()
    status = status.strip() or "published"
    ios_store_url = ios_store_url.strip()
    if not version:
        raise HTTPException(status_code=400, detail="version 必填")
    if status not in ("draft", "published"):
        raise HTTPException(status_code=400, detail="status 必须为 draft 或 published")
    if not files:
        raise HTTPException(status_code=400, detail="至少上传一个移动端发行文件（APK）")

    from .validator import _is_mobile_version, is_https_url
    if not _is_mobile_version(version):
        raise HTTPException(status_code=400, detail="version 必须是数字/日期串（如 260608）或 semver（1.2.3）")
    if ios_store_url and not is_https_url(ios_store_url):
        raise HTTPException(status_code=400, detail="iOS 商店链接必须是 HTTPS URL")

    from . import upload_jobs

    max_bytes = 500 * 1024 * 1024
    files_meta: list[dict] = []
    seen: set[str] = set()
    job_id = upload_jobs.create_job(version, [])
    tmpdir = upload_jobs.tmp_dir(job_id)
    os.makedirs(tmpdir, exist_ok=True)

    for upload in files:
        filename = (upload.filename or "").strip()
        ident = identify_mobile_asset(filename)
        if not ident:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(
                status_code=400,
                detail=f"无法识别文件「{filename or '(空)'}」；文件名必须为 ai-lubricant-<版本>-android.apk",
            )
        # 文件名里的版本号必须与表单一致，否则 App 装上后自报版本与发布版本对不上。
        if ident["version"] != version:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(
                status_code=400,
                detail=f"文件名版本「{ident['version']}」与填写的版本「{version}」不一致",
            )
        if ident["platform"] in seen:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(status_code=400, detail=f"重复资产「{filename}」（platform 相同）")
        seen.add(ident["platform"])
        out_path = upload_jobs.tmp_path_for(job_id, filename)
        size = 0
        with open(out_path, "wb") as fh:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    upload_jobs.cleanup_job(job_id)
                    raise HTTPException(status_code=400, detail=f"文件过大（>500MB）：{filename}")
                fh.write(chunk)
        if size == 0:
            upload_jobs.cleanup_job(job_id)
            raise HTTPException(status_code=400, detail=f"上传文件为空：{filename}")
        files_meta.append({
            "filename": filename, "platform": ident["platform"], "format": ident["format"],
            # upload_jobs 的进度视图按 role/platform/arch 展示，这里填成移动端口径的占位值。
            "role": "mobile-app", "arch": "universal",
            "size": size, "tmp_path": out_path,
            "content_type": upload.content_type or "application/vnd.android.package-archive",
        })

    job = upload_jobs.get_job(job_id)
    upload_jobs.set_files(job_id, files_meta)
    job["version_notes"] = version_notes
    job["status_form"] = status
    job["ios_store_url"] = ios_store_url

    upload_jobs.mark_to_github(job_id)
    _start_mobile_github_transfer(job_id)
    return {"job_id": job_id}


async def _run_mobile_github_transfer(job_id: str) -> None:
    """第②阶段后台任务：APK 转传 GitHub Release，写 manifest/index/version.json。"""
    from . import upload_jobs
    job = upload_jobs.get_job(job_id)
    if job is None:
        return
    client = _client()
    version = job["version"]
    tag = f"mobile-{version}"
    version_notes = job.get("version_notes") or ""
    status = job.get("status_form") or "published"
    ios_store_url = job.get("ios_store_url") or ""

    try:
        release = await client.get_or_create_release(
            tag, tag, version_notes, prerelease=False, draft=(status == "draft")
        )
        existing_assets = release.get("assets") or []
        new_assets: list[dict] = []
        item_id = f"mobile-{version}"
        release_path = f"mobile-releases/{version}/manifest.json"
        existing_manifest = await client.read_json_or_none(release_path)
        prior_assets: list[dict] = []
        if existing_manifest and isinstance(existing_manifest[0], dict):
            prior_assets = [a for a in (existing_manifest[0].get("assets") or []) if isinstance(a, dict)]
        prior_by_key = {a.get("platform"): a for a in prior_assets}

        for f in job["files"]:
            if f["state"] == "done":
                pa = prior_by_key.get(f.get("platform"))
                if pa:
                    new_assets.append(pa)
                continue
            f["state"] = "uploading"
            upload_jobs.set_file_state(job_id, f["filename"], "uploading")
            try:
                existing = next((a for a in existing_assets if a.get("name") == f["filename"]), None)
                if existing and existing.get("id"):
                    await client.delete_release_asset(int(existing["id"]))
                with open(f["tmp_path"], "rb") as fh:
                    data = fh.read()
                asset = await client.upload_release_asset(
                    release, f["filename"], data,
                    f.get("content_type") or "application/vnd.android.package-archive",
                )
                new_assets.append({
                    "filename": f["filename"], "platform": f["platform"], "format": f["format"],
                    "download_url": asset.get("browser_download_url"),
                    "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                    "size_bytes": f["size"], "asset_id": asset.get("id"),
                })
                upload_jobs.set_file_state(job_id, f["filename"], "done")
            except Exception as exc:  # noqa: BLE001
                upload_jobs.set_file_state(job_id, f["filename"], "failed", str(exc))
                continue

        failed = [f for f in upload_jobs.get_job(job_id)["files"] if f["state"] == "failed"]
        if failed:
            upload_jobs.mark_failed(job_id, f"{len(failed)} 个文件转传 GitHub 失败")
            return

        job["phase"] = "finalizing"
        safe = safe_item_id(item_id)
        by_key = {a.get("platform"): a for a in prior_assets}
        for asset in new_assets:
            by_key[asset["platform"]] = asset
        merged_assets = list(by_key.values())
        manifest = {
            "schema": MOBILE_VERSION_SCHEMA, "id": item_id, "kind": "mobile_app_version",
            "name": "ai-lubricant-mobile", "display_name": f"移动控制端 {version}", "version": version,
            "version_notes": version_notes, "status": status,
            "assets": merged_assets, "release_tag": tag, "ios_store_url": ios_store_url,
            "category": "mobile-app", "tags": ["mobile", "android"],
        }
        errors = validate_manifest("mobile-versions", manifest)
        if errors:
            upload_jobs.mark_failed(job_id, "manifest 校验失败: " + "; ".join(errors))
            return
        await client.write_json(release_path, manifest, f"market(mobile-versions): release {item_id}")
        await client.write_json(item_path("mobile-versions", safe), manifest, f"market(mobile-versions): publish {item_id}")
        index, _sha = await _read_index(client, "mobile-versions")
        items = [item for item in (index.get("items") or []) if item.get("id") != item_id]
        if status == "published":
            items.append(index_summary("mobile-versions", manifest))
        index.update({
            "schema": MARKET_INDEX_SCHEMA, "module": "mobile-versions", "updated_at": _now(),
            "items": sorted(items, key=lambda item: str(item.get("id") or "")),
        })
        await client.write_json(index_path("mobile-versions", mp_config.settings.index_name), index, f"market(mobile-versions): index {item_id}")
        await _touch_market_marker(client, "mobile-versions")
        await _refresh_mobile_release_marker(client)
        upload_jobs.mark_done(job_id)
        upload_jobs.cleanup_job(job_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        upload_jobs.mark_failed(job_id, f"转传任务异常: {exc}")


def _start_mobile_github_transfer(job_id: str) -> None:
    from . import upload_jobs
    old = upload_jobs.get_task(job_id)
    if old is not None and not old.done():
        old.cancel()
    task = asyncio.create_task(_run_mobile_github_transfer(job_id), name=f"mobile-upload-{job_id}")
    upload_jobs.set_task(job_id, task)


@admin_router.get("/admin/mobile-versions/upload/{job_id}")
async def get_mobile_upload_job(job_id: str, _: User = Depends(_require_admin)) -> dict:
    """轮询移动端上传进度。"""
    from . import upload_jobs
    job = upload_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="上传任务不存在或已过期")
    return upload_jobs.public_state(job)


@admin_router.post("/admin/mobile-versions/upload/{job_id}/retry")
async def retry_mobile_upload_job(job_id: str, _: User = Depends(_require_admin)) -> dict:
    """重试：把 failed 文件标回 pending，重启第②阶段。已 done 的不重传。"""
    from . import upload_jobs
    job = upload_jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="上传任务不存在或已过期")
    if not upload_jobs.reset_failed_for_retry(job_id):
        raise HTTPException(status_code=400, detail="没有可重试的失败文件")
    _start_mobile_github_transfer(job_id)
    return {"job_id": job_id, "retried": True}


@admin_router.post("/admin/items")
async def upsert(
    body: dict = Body(...), _: User = Depends(_require_admin)
) -> dict:
    module = str(body.get("module") or "")
    manifest = body.get("manifest") if isinstance(body.get("manifest"), dict) else body
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    errors = validate_manifest(module, manifest)
    if errors:
        raise HTTPException(status_code=400, detail={"error": "manifest 校验失败", "errors": errors})
    safe = safe_item_id(str(manifest.get("id")).replace("/", "."))
    if not safe:
        raise HTTPException(status_code=400, detail="invalid item id")

    client = _client()
    try:
        await client.write_json(
            item_path(module, safe), manifest, f"market({module}): upsert {manifest.get('id')}"
        )
        index, _sha = await _read_index(client, module)
        items = [it for it in (index.get("items") or []) if it.get("id") != manifest.get("id")]
        items.append(index_summary(module, manifest))
        index["schema"] = MARKET_INDEX_SCHEMA
        index["module"] = module
        index["items"] = sorted(items, key=lambda x: str(x.get("id")))
        index["updated_at"] = _now()
        await client.write_json(
            index_path(module, mp_config.settings.index_name),
            index,
            f"market({module}): index {manifest.get('id')}",
        )
    except GitClientError as exc:
        raise HTTPException(status_code=502, detail=_explain_git_write_error(str(exc)))
    await _refresh_channel_catalog_if_needed(module)
    await _touch_market_marker(client, module)
    if module == "node-versions":
        await _refresh_node_release_marker(client)
    if module == "mobile-versions":
        await _refresh_mobile_release_marker(client)
    return {"ok": True, "item": index_summary(module, manifest)}


@admin_router.post("/admin/import")
async def import_data(body: dict = Body(...), _: User = Depends(_require_admin)) -> dict:
    mode = str(body.get("mode") or "merge")
    if mode not in ("merge", "replace"):
        raise HTTPException(status_code=400, detail="mode 必须是 merge 或 replace")

    normalized = normalize_import_body(body)
    client = _client()
    written: list[str] = []
    deleted: list[str] = []
    failed: list[dict] = []

    for module, entry in normalized.items():
        if not _valid_module(module):
            failed.append({"module": module, "id": "*", "errors": ["unknown module"]})
            continue
        incoming = entry.get("manifests") or {}
        current, _sha = await _read_index(client, module)
        current_items = current.get("items") if isinstance(current.get("items"), list) else []

        # 校验全部；任一无效不写入并记录字段级错误。
        valid: dict[str, dict] = {}
        for key, manifest in incoming.items():
            m = {**(manifest or {})}
            m.setdefault("id", key)
            errs = validate_manifest(module, m)
            if errs:
                failed.append({"module": module, "id": str(m.get("id")), "errors": errs})
                continue
            valid[str(m.get("id"))] = m

        next_by_id: dict[str, dict] = {}
        if mode == "merge":
            for it in current_items:
                next_by_id[str(it.get("id"))] = it

        for mid, m in valid.items():
            safe = safe_item_id(mid.replace("/", "."))
            if not safe:
                failed.append({"module": module, "id": mid, "errors": ["invalid id"]})
                continue
            try:
                await client.write_json(item_path(module, safe), m, f"market({module}): import {mid}")
                next_by_id[mid] = index_summary(module, m)
                written.append(f"{module}/{mid}")
            except GitClientError as exc:
                failed.append({"module": module, "id": mid, "errors": [str(exc)]})

        if mode == "replace":
            keep = set(valid.keys())
            for it in current_items:
                iid = str(it.get("id"))
                if iid in keep:
                    continue
                safe = safe_item_id(iid.replace("/", "."))
                if not safe:
                    continue
                try:
                    if await client.delete_file(
                        item_path(module, safe), f"market({module}): replace cleanup {iid}"
                    ):
                        deleted.append(f"{module}/{iid}")
                except GitClientError as exc:
                    failed.append({"module": module, "id": iid, "errors": [f"cleanup delete failed: {exc}"]})

        index = {**current, "schema": MARKET_INDEX_SCHEMA, "module": module}
        index["items"] = sorted(next_by_id.values(), key=lambda x: str(x.get("id")))
        index["updated_at"] = _now()
        try:
            await client.write_json(
                index_path(module, mp_config.settings.index_name), index, f"market({module}): import index"
            )
        except GitClientError as exc:
            failed.append({"module": module, "id": "index", "errors": [str(exc)]})

    for changed_module in {item.split("/", 1)[0] for item in [*written, *deleted] if "/" in item}:
        await _refresh_channel_catalog_if_needed(changed_module)
        await _touch_market_marker(client, changed_module)
        if changed_module == "node-versions":
            await _refresh_node_release_marker(client)
        if changed_module == "mobile-versions":
            await _refresh_mobile_release_marker(client)
    return {"written": written, "deleted": deleted, "failed": failed, "count": len(written)}


@admin_router.post("/admin/rebuild-index")
async def rebuild_index(body: dict = Body(default={}), _: User = Depends(_require_admin)) -> dict:
    module = str(body.get("module") or "")
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    client = _client()
    data, _sha = await _read_index(client, module)
    items = []
    for it in data.get("items", []) or []:
        raw_id = str(it.get("id") or "")
        path = it.get("item_path") or item_path(module, raw_id.replace("/", "."))
        try:
            manifest, _s = await client.read_json(path)
            items.append(index_summary(module, manifest))
        except GitClientError:
            pass
    index = {
        **data,
        "schema": MARKET_INDEX_SCHEMA,
        "module": module,
        "updated_at": _now(),
        "items": sorted(items, key=lambda x: str(x.get("id"))),
    }
    try:
        await client.write_json(
            index_path(module, mp_config.settings.index_name), index, f"market({module}): rebuild index"
        )
    except GitClientError as exc:
        raise HTTPException(status_code=502, detail=_explain_git_write_error(str(exc)))
    await _touch_market_marker(client, module)
    if module == "node-versions":
        await _refresh_node_release_marker(client)
    if module == "mobile-versions":
        await _refresh_mobile_release_marker(client)
    return {"module": module, "count": len(items)}


@admin_router.delete("/admin/items/{module}/{item}")
async def delete_item(
    module: str, item: str, hard: bool = False, _: User = Depends(_require_admin)
) -> dict:
    if not _valid_module(module):
        raise HTTPException(status_code=400, detail=f"unknown module: {module}")
    safe = safe_item_id(item)
    if not safe:
        raise HTTPException(status_code=400, detail="invalid item id")
    client = _client()
    data, _sha = await _read_index(client, module)
    items = data.get("items") if isinstance(data.get("items"), list) else []
    alt = item.replace(".", "/")
    exists = any(it.get("id") in (item, alt) for it in items)
    if not exists:
        raise HTTPException(status_code=404, detail="not found")

    try:
        if hard:
            await client.delete_file(item_path(module, safe), f"market({module}): delete {item}")
            next_items = [it for it in items if it.get("id") not in (item, alt)]
        else:
            next_items = [
                {**it, "status": "hidden"} if it.get("id") in (item, alt) else it for it in items
            ]
        data["items"] = next_items
        data["updated_at"] = _now()
        await client.write_json(
            index_path(module, mp_config.settings.index_name),
            data,
            f"market({module}): {'delete' if hard else 'hide'} {item}",
        )
    except GitClientError as exc:
        raise HTTPException(status_code=502, detail=_explain_git_write_error(str(exc)))
    await _refresh_channel_catalog_if_needed(module)
    if module == "node-versions":
        await _refresh_node_release_marker(client)
    if module == "mobile-versions":
        await _refresh_mobile_release_marker(client)
    return {"module": module, "id": item, "deleted": hard, "hidden": not hard}


# ── consumer: 外部榜单发现视图 ──────────────────────────────────────────────
#
# 与上面 GitHub 原文消费侧不同：榜单候选池是数据库表，发布只是把 status 改成
# published。这里只读 published 行,草稿永远漏不出去（``list_published_for_consumer``
# 在 SQL 层钉死 status='published',路由参数无法覆盖）。


@router.get("/consumer/leaderboard")
async def consumer_leaderboard(
    target_module: str | None = None,
    board: str | None = None,
    installable: bool | None = None,
    q: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """消费侧榜单发现视图：只返回已发布条目。

    不鉴权——榜单是公开发现物。``installable=false`` 的条目（开发框架、研究程序、
    awesome 目录）也会出现,但前端只渲染成「仅浏览」卡片(跳 GitHub,无安装入口)。
    未配同步或没有已发布条目时返回空列表,不报错。
    """
    import marketplace_leaderboard_store as store

    items = await store.list_published_for_consumer(
        target_module=target_module, board=board,
        installable=installable, query=q, limit=limit, offset=offset,
    )
    return {"items": items, "count": len(items)}


# ── admin: 外部榜单候选池 ──────────────────────────────────────────────────────
#
# 同步进来的一律是 draft，用户不可见。发布只走这里的显式接口（含批量），
# 没有任何自动发布路径：同步与 agent 补全都只写草稿字段。


@admin_router.get("/admin/leaderboard/items")
async def list_leaderboard_items(
    board: str | None = None,
    status: str | None = None,
    target_module: str | None = None,
    installable: bool | None = None,
    q: str = "",
    limit: int = 200,
    offset: int = 0,
    _: User = Depends(_require_admin),
) -> dict:
    import marketplace_leaderboard_store as store

    items = await store.list_items(
        board=board, status=status, target_module=target_module,
        installable=installable, query=q, limit=limit, offset=offset,
    )
    return {
        "items": items,
        "total": await store.count_items(board=board, status=status),
        "draft_count": await store.count_items(status="draft"),
        "published_count": await store.count_items(status="published"),
    }


@admin_router.get("/admin/leaderboard/status")
async def leaderboard_status(_: User = Depends(_require_admin)) -> dict:
    """同步开关与上次结果。未启用时前端据此显示引导而不是空列表。"""
    from . import leaderboard_sync
    import marketplace_leaderboard_store as store

    source = await get_source_config_async()
    return {
        "enabled": await leaderboard_sync.is_enabled(),
        "configured": bool(source.get("leaderboard_sync_enabled")),
        "interval_hours": int(source.get("leaderboard_sync_interval_hours") or 24),
        "repo": source.get("leaderboard_repo") or leaderboard_sync.DEFAULT_LEADERBOARD_REPO,
        "boards": leaderboard_sync.resolve_boards(source),
        "launch_agent_id": int(source.get("leaderboard_launch_agent_id") or 0),
        "last_sync": leaderboard_sync.last_result(),
        "draft_count": await store.count_items(status="draft"),
        "published_count": await store.count_items(status="published"),
    }


@admin_router.post("/admin/leaderboard/sync", status_code=202)
async def trigger_leaderboard_sync(_: User = Depends(_require_admin)) -> dict:
    """手动触发一次同步。仍然只写草稿，不发布任何条目。"""
    from . import leaderboard_sync

    if not await leaderboard_sync.is_enabled():
        raise HTTPException(status_code=409, detail="外部榜单同步未启用，请先在市场管理的外部榜单配置里打开")
    result = await leaderboard_sync.sync_once()
    return result


@admin_router.patch("/admin/leaderboard/items/{item_id}")
async def update_leaderboard_item(
    item_id: int, body: dict = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """管理员收口归类/可安装性/标签/启动方式。不含发布——发布是独立动作。"""
    import marketplace_leaderboard_store as store

    try:
        row = await store.update_curation(item_id, body if isinstance(body, dict) else {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="条目不存在")
    return row


@admin_router.post("/admin/leaderboard/publish")
async def publish_leaderboard_items(
    body: dict = Body(...), user: User = Depends(_require_admin)
) -> dict:
    """批量发布（也用于单条：传一个 id）。

    逐条校验后放行：已发布的算 skipped（幂等），声明可装但未归类的进 failed 并说明
    原因，互不影响。发布 = 用户侧可见；仅浏览条目也能发布，只是没有安装入口。
    """
    import marketplace_leaderboard_store as store

    raw_ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    ids: list[int] = []
    for raw in raw_ids:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in ids:
            ids.append(value)
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一个条目")
    result = await store.publish_items(ids, operator=str(getattr(user, "username", "") or user.id))
    return {**result, "requested": len(ids), "count": len(result["published"])}


@admin_router.post("/admin/leaderboard/unpublish")
async def unpublish_leaderboard_items(
    body: dict = Body(...), _: User = Depends(_require_admin)
) -> dict:
    """批量撤回发布（回 draft，用户侧立即不可见）。"""
    import marketplace_leaderboard_store as store

    raw_ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="ids 必须是非空数组")
    ids = [int(r) for r in raw_ids if str(r).strip().isdigit()]
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一个条目")
    reverted = await store.unpublish_items(ids)
    return {"unpublished": reverted, "count": len(reverted)}


@admin_router.post("/admin/leaderboard/items/{item_id}/fill-launch-spec", status_code=202)
async def fill_leaderboard_launch_spec(
    item_id: int, _: User = Depends(_require_admin)
) -> dict:
    """让配置的专用 agent 去补这条 MCP 的启动方式。产出是**草稿**。

    按需触发而非同步时全量跑：候选池里绝大多数条目永远不会被发布，全量跑纯属
    浪费 token。补出的 ``launch_spec`` 需要人工确认后再发布——agent 从 README 猜
    启动命令可能猜错，错的启动方式比缺失更糟。
    """
    from . import leaderboard_launch_agent

    try:
        return await leaderboard_launch_agent.fill_launch_spec(item_id)
    except leaderboard_launch_agent.LaunchAgentUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
