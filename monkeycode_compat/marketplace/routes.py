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
import hashlib
import json
import re
from typing import Any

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
    index_path,
    index_summary,
    item_path,
    normalize_import_body,
    safe_item_id,
    validate_manifest,
    validate_node_release,
)

# 升级链路的唯一真相源：仓库里这份文件描述"当前最新正式版本"。
NODE_RELEASE_PATH = "node-releases/version.json"
NODE_RELEASE_SCHEMA = "model-api.node-release/v1"

router = APIRouter(prefix="/api/v1/marketplace", tags=["marketplace"])
# 管理接口单独成组：只有配了 github_token 时才挂载（见 mount_routes）。
admin_router = APIRouter(prefix="/api/v1/marketplace", tags=["marketplace-admin"])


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


async def _refresh_node_release_marker(client: MarketplaceGitHub) -> dict:
    """把"最新 published 非测试版本"投影成 ``node-releases/version.json``。

    升级链路只读这一个文件，因此这里是它的唯一写入点。草稿与测试版本被排除：
    它们可以在市场管理里查看，但不该让线上节点自动认为需要升级。没有可用版本时
    仍写一份空 schema 文件，让消费侧能区分"暂无版本"与"仓库不是市场"。
    """
    index, _sha = await _read_index(client, "node-versions")
    rows = [row for row in (index.get("items") or []) if isinstance(row, dict)]
    candidates = [
        row for row in rows
        if row.get("status") == "published" and not row.get("test_version")
    ]

    payload: dict = {"schema": NODE_RELEASE_SCHEMA, "version": "", "version_notes": "", "assets": [], "updated_at": _now()}
    # 索引行按 id 排序，id 形如 node-suite-<version>；取版本号最大的一条。
    chosen = None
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
        if chosen is None or _version_sort_key(str(manifest.get("version") or "")) > _version_sort_key(str(chosen.get("version") or "")):
            chosen = manifest
    if chosen is not None:
        payload.update({
            "version": str(chosen.get("version") or ""),
            "version_notes": str(chosen.get("version_notes") or ""),
            "release_tag": str(chosen.get("release_tag") or ""),
            "assets": [a for a in (chosen.get("assets") or []) if isinstance(a, dict)],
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
    url = f"https://raw.githubusercontent.com/{c.github_owner}/{c.github_repo}/{c.github_branch}/marketplace.json"
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                if response.status != 200:
                    return result
                marker = json.loads(await response.text())
        if isinstance(marker, dict) and marker.get("schema") == "ai-lubricant.market.v1":
            modules = marker.get("modules")
            if isinstance(modules, list):
                result["modules"] = [str(item) for item in modules if str(item)]
            result["verified"] = True
    except Exception:
        pass
    return result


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
        except Exception as exc:
            failed.append({"provider": name, "errors": [str(exc)]})
    index.update({
        "schema": MARKET_INDEX_SCHEMA,
        "module": "channels",
        "updated_at": _now(),
        "items": sorted(by_id.values(), key=lambda item: str(item.get("id") or "")),
    })
    await client.write_json(index_path("channels", mp_config.settings.index_name), index, "market(channels): import current providers")
    await _touch_market_marker(client, "channels")
    await _refresh_channel_catalog_if_needed("channels")
    return {"written": written, "failed": failed, "index_count": len(index["items"])}


@admin_router.post("/admin/node-versions/upload")
async def upload_node_version(
    version: str = Form(...),
    version_notes: str = Form(...),
    status: str = Form("published"),
    test_version: bool = Form(False),
    files: list[UploadFile] = File(...),
    _: User = Depends(_require_admin),
) -> dict:
    """一次上传多个平台/架构文件；文件名识别 role/platform/arch，合并进同一 Release。"""
    version = version.strip()
    status = status.strip() or "published"
    if not version:
        raise HTTPException(status_code=400, detail="version 必填")
    if status not in ("draft", "published"):
        raise HTTPException(status_code=400, detail="status 必须为 draft 或 published")
    if not files:
        raise HTTPException(status_code=400, detail="至少上传一个节点发行文件")

    from .validator import identify_node_asset, _is_semver
    if not _is_semver(version):
        raise HTTPException(status_code=400, detail="version 必须是 semver 形如 1.2.3")

    max_bytes = 500 * 1024 * 1024
    prepared: list[dict] = []
    seen: set[tuple] = set()
    for upload in files:
        filename = (upload.filename or "").strip()
        ident = identify_node_asset(filename)
        if not ident:
            raise HTTPException(status_code=400, detail=f"无法识别文件「{filename or '(空)'}」；文件名必须符合节点发行产物规范")
        key = (ident["role"], ident["platform"], ident["arch"])
        if key in seen:
            raise HTTPException(status_code=400, detail=f"重复资产「{filename}」（role/platform/arch 相同）")
        seen.add(key)
        chunks, size = [], 0
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(status_code=413, detail=f"单文件不能超过 500MB：{filename}")
            chunks.append(chunk)
        data = b"".join(chunks)
        if not data:
            raise HTTPException(status_code=400, detail=f"上传文件为空：{filename}")
        prepared.append({"filename": filename, "ident": ident, "data": data, "size": size, "content_type": upload.content_type or "application/octet-stream"})

    client = _client()
    tag = f"node-suite-{version}"
    release = await client.get_or_create_release(
        tag, tag, version_notes, prerelease=bool(test_version), draft=(status == "draft")
    )
    existing_assets = release.get("assets") or []
    new_assets: list[dict] = []
    for item in prepared:
        existing = next((a for a in existing_assets if a.get("name") == item["filename"]), None)
        if existing and existing.get("id"):
            await client.delete_release_asset(int(existing["id"]))
        asset = await client.upload_release_asset(release, item["filename"], item["data"], item["content_type"])
        ident = item["ident"]
        new_assets.append({
            "filename": item["filename"], "component": ident["component"], "role": ident["role"],
            "platform": ident["platform"], "arch": ident["arch"], "format": ident["format"],
            "download_url": asset.get("browser_download_url"), "digest": "sha256:" + hashlib.sha256(item["data"]).hexdigest(),
            "size_bytes": item["size"], "asset_id": asset.get("id"),
        })

    item_id = f"node-suite-{version}"
    safe = safe_item_id(item_id)
    release_path = f"node-releases/{version}/manifest.json"
    existing_manifest = await client.read_json_or_none(release_path)
    prior_assets = []
    if existing_manifest and isinstance(existing_manifest[0], dict):
        prior_assets = [a for a in (existing_manifest[0].get("assets") or []) if isinstance(a, dict)]
    by_key = {(a.get("role"), a.get("platform"), a.get("arch")): a for a in prior_assets}
    for asset in new_assets:
        by_key[(asset["role"], asset["platform"], asset["arch"])] = asset
    merged_assets = list(by_key.values())
    manifest = {
        "schema": "model-api.node-version/v1", "id": item_id, "kind": "node_program_version",
        "name": "node-suite", "display_name": f"节点程序套件 {version}", "version": version,
        "version_notes": version_notes, "status": status, "test_version": bool(test_version),
        "assets": merged_assets, "release_tag": tag,
        "category": "node-suite", "tags": ["node", "agent-compose"],
    }
    errors = validate_manifest("node-versions", manifest)
    if errors:
        for asset in new_assets:
            if asset.get("asset_id"):
                await client.delete_release_asset(int(asset["asset_id"]))
        raise HTTPException(status_code=400, detail={"error": "manifest 校验失败", "errors": errors})
    await client.write_json(release_path, manifest, f"market(node-versions): release {item_id}")
    await client.write_json(item_path("node-versions", safe), manifest, f"market(node-versions): publish {item_id}")
    index, _sha = await _read_index(client, "node-versions")
    items = [item for item in (index.get("items") or []) if item.get("id") != item_id]
    if status == "published":
        items.append(index_summary("node-versions", manifest))
    index.update({"schema": MARKET_INDEX_SCHEMA, "module": "node-versions", "updated_at": _now(), "items": sorted(items, key=lambda item: str(item.get("id") or ""))})
    await client.write_json(index_path("node-versions", mp_config.settings.index_name), index, f"market(node-versions): index {item_id}")
    await _touch_market_marker(client, "node-versions")
    release = await _refresh_node_release_marker(client)
    return {
        "ok": True,
        "item": index_summary("node-versions", manifest),
        "release_tag": tag,
        "assets": new_assets,
        "current_release_version": release.get("version") or "",
    }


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
        raise HTTPException(status_code=502, detail=str(exc))
    await _refresh_channel_catalog_if_needed(module)
    await _touch_market_marker(client, module)
    if module == "node-versions":
        await _refresh_node_release_marker(client)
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
        raise HTTPException(status_code=502, detail=str(exc))
    await _touch_market_marker(client, module)
    if module == "node-versions":
        await _refresh_node_release_marker(client)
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
        raise HTTPException(status_code=502, detail=str(exc))
    await _refresh_channel_catalog_if_needed(module)
    if module == "node-versions":
        await _refresh_node_release_marker(client)
    return {"module": module, "id": item, "deleted": hard, "hidden": not hard}
