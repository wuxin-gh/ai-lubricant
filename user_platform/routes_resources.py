"""Team-owned resource references and group grants."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .deps import get_current_team_id, get_current_user
from . import github_recognize
from .marketplace import config as marketplace_config
from .marketplace.github import MarketplaceGitHub
from .marketplace.validator import item_path, safe_item_id, validate_manifest
from .models import User
from . import resource_reference_service as references
from . import project_prompt_store

router = APIRouter(prefix="/api/v1/resources", tags=["resource-references"])


def _envelope(data, message: str = "ok") -> dict:
    return {"code": 0, "message": message, "data": data}


async def _market_manifest(module: str, market_id: str) -> dict:
    if module not in marketplace_config.settings.modules:
        raise HTTPException(400, f"unsupported module: {module}")
    safe = safe_item_id(str(market_id).replace("/", "."))
    if not safe:
        raise HTTPException(400, "invalid market id")
    try:
        data, _sha = await MarketplaceGitHub(marketplace_config.settings).read_json(
            item_path(module, safe)
        )
    except Exception as exc:
        raise HTTPException(502, f"读取市场 manifest 失败: {exc}") from exc
    errors = validate_manifest(module, data)
    if errors:
        raise HTTPException(422, {"error": "manifest 校验失败", "errors": errors})
    return data


async def _materialize_prompt(manifest: dict) -> tuple[str, str]:
    from .project_prompt_store import create_prompt, list_admin_prompts, update_prompt

    resource = manifest.get("resource") if isinstance(manifest.get("resource"), dict) else {}
    name = str(manifest.get("display_name") or manifest.get("name") or manifest.get("id"))
    content = str(resource.get("content") or "")
    providers = resource.get("providers") or (manifest.get("compatibility") or {}).get("providers") or []
    market_id = str(manifest.get("id") or "")
    for prompt in await list_admin_prompts():
        if prompt.get("market_id") == market_id:
            updated = await update_prompt(prompt["id"], {
                "name": name, "content": content, "providers": providers, "enabled": True,
                "market_id": market_id, "market_version": str(manifest.get("version") or ""),
            })
            return "project_prompt", str((updated or prompt)["id"])
    prompt = await create_prompt(
        name=name, content=content, providers=list(providers), enabled=True,
        market_id=market_id, market_version=str(manifest.get("version") or ""),
    )
    return "project_prompt", str(prompt["id"])


async def _materialize_mcp(manifest: dict) -> tuple[str | None, str | None]:
    """Reuse an existing MCP install when it came from this market item.

    Creating a new MCP service still needs its configuration dialog (credentials,
    env and deployment choices), so the resource page first installs through the
    existing MCP flow and then references the resulting service.  Bare market ids
    are never considered installed.
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise HTTPException(503, "Database not available")
    market_id = str(manifest.get("id") or "")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM mcp_services WHERE market_id=$1 ORDER BY id DESC LIMIT 1", market_id
        )
    if not row:
        raise HTTPException(409, "请先在 MCP 资源页完成安装配置，再引用给团队")
    return "mcp_service", str(row["id"])


@router.get("/references")
async def list_resource_references(
    resource_type: str | None = None,
    _: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """列团队的资源引用（旧表）。``resource_type`` 非法时返回 400。"""
    if resource_type and resource_type not in references.RESOURCE_TYPES:
        raise HTTPException(400, "unsupported resource type")
    return _envelope(await references.list_references(team_id, resource_type))


@router.post("/references")
async def create_resource_reference(
    body: dict = Body(...),
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """引用一个市场资源给团队（按 module 分流落实体）。

    Body: ``{"module": "prompts|mcp|skills|plugins", "market_id": ...}``。
    prompts 落 project_prompt、mcp 要求先完成安装配置（409）、skills/plugins
    留 manifest 引用本体。市场 manifest 拉取失败 502、校验失败 422。
    """
    module = str(body.get("module") or "")
    market_id = str(body.get("market_id") or "")
    manifest = await _market_manifest(module, market_id)
    owned_type: str | None = None
    owned_id: str | None = None
    if module == "prompts":
        owned_type, owned_id = await _materialize_prompt(manifest)
    elif module == "mcp":
        owned_type, owned_id = await _materialize_mcp(manifest)
    else:
        # Skills and plugins are reference-backed market resources.  Their
        # complete manifest is retained and resolved only for authorized users.
        owned_type, owned_id = "market_resource", market_id
    try:
        row = await references.upsert_reference(
            team_id, manifest, market_module=module, created_by=str(user.id),
            owned_entity_type=owned_type, owned_entity_id=owned_id,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _envelope(row, "已引用")


@router.delete("/references/{resource_id}")
async def delete_resource_reference(
    resource_id: str,
    _: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """删除团队的资源引用（旧表）。仍有分组授权时 409，需先撤销分配。"""
    try:
        deleted = await references.delete_reference(team_id, resource_id)
    except ValueError as exc:
        if str(exc) == "resource_has_grants":
            raise HTTPException(409, "资源仍分配给团队分组，请先撤销分配") from exc
        raise
    if not deleted:
        raise HTTPException(404, "resource reference not found")
    return _envelope({"deleted": True})


@router.post("/v2/references/from-resource")
async def create_reference_from_resource(
    body: dict = Body(...),
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """引用已有资源池行，不重复执行 GitHub 识别。"""
    import resource_store

    raw_id = body.get("resource_id")
    try:
        resource_id = int(raw_id)
    except (TypeError, ValueError):
        raise HTTPException(400, "invalid_resource_id") from None
    resource = await resource_store.get_resource(resource_id)
    if not resource:
        raise HTTPException(404, "resource_not_found")
    if str(resource.get("status") or "") != "published":
        raise HTTPException(409, "resource_not_published")
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    try:
        reference = await resource_store.create_reference(
            team_id=team_id,
            resource_id=resource_id,
            params=params,
            display_name=str(resource.get("display_name") or resource.get("name") or ""),
            description=str(resource.get("description") or ""),
            version=str(resource.get("version") or ""),
            created_by=str(user.id),
            user_id=str(user.id),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _envelope(reference, "已引用")


@router.post("/references/from-github")
async def create_reference_from_github(
    body: dict = Body(...),
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """引用一个 GitHub 仓库为团队资源引用（服务器零拷贝）。

    与 ``POST /references`` 不同，这里不要求仓库已进市场——直接用探针产
    出的坐标建引用。坐标服务端再探一次（不信任客户端字段，与
    resolve_reference_specs 同一纪律）。节点交付时按 ``install_method``：
    skill → ``git clone`` GitHub；plugin → 取 archive zip。服务器不留字节。

    Body: ``{"repo": "owner/repo 或 URL", "ref": "分支|commit",
    "kind": "skill"|"plugin", "entry_index": 0}``。``ref`` 为 commit sha 即
    钉死；分支则每次 setup 拉最新。
    """
    repo_input = str(body.get("repo") or "").strip()
    if not repo_input:
        raise HTTPException(400, "请输入 GitHub 仓库地址")
    kind = str(body.get("kind") or body.get("type") or "").strip().lower()
    if kind not in ("skills", "skill", "plugin"):
        raise HTTPException(400, "kind 只能是 skills、skill 或 plugin")
    ref = str(body.get("ref") or "").strip()
    force_type = kind
    recognized = await github_recognize.recognize_repo(repo_input, ref=ref, force_type=force_type)
    if recognized.get("error"):
        raise HTTPException(422, recognized["error"])
    full_name = recognized["repo_full_name"]
    use_ref = recognized["ref"]
    version = recognized.get("head_sha") or use_ref
    install_spec = recognized.get("install_spec") or {}
    name_override = str(body.get("name") or "").strip()
    display_name_override = str(body.get("display_name") or "").strip()
    description_override = str(body.get("description") or "").strip()
    if kind == "skills":
        entries = recognized.get("skill_entries") or (install_spec.get("skill") or {}).get("entries") or []
        if len({str(e.get("path") or "") for e in entries}) < 2:
            raise HTTPException(422, "未识别到可作为技能集合的多个技能条目")
        manifest = github_recognize.build_skills_collection_manifest(
            full_name, use_ref, entries, version=version,
            name=name_override, display_name=display_name_override, description=description_override,
            pin_commit=str(body.get("pin_commit") or "") if body.get("pin_commit") else "",
        )
        module = "skills"
    elif kind == "skill":
        entries = recognized.get("skill_entries") or (install_spec.get("skill") or {}).get("entries") or []
        entry = github_recognize.pick_skill_entry(entries, body.get("entry_index"))
        if entry is None:
            raise HTTPException(422, "未在该仓库识别到 SKILL.md / AGENTS.md / .cursor 规则")
        manifest = github_recognize.build_skill_manifest(
            full_name, use_ref, entry, version=version,
            name=name_override, display_name=display_name_override, description=description_override,
        )
        module = "skills"
    else:
        plugin_spec = install_spec.get("plugin") or {}
        if not plugin_spec:
            raise HTTPException(422, "未在该仓库识别到 .claude-plugin/marketplace.json")
        manifest = github_recognize.build_plugin_manifest(
            full_name, use_ref, plugin_spec, version=version,
            name=name_override, display_name=display_name_override, description=description_override,
        )
        module = "plugins"
    try:
        row = await references.upsert_reference(
            team_id, manifest, market_module=module, created_by=str(user.id),
            owned_entity_type="market_resource", owned_entity_id=manifest["id"],
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _envelope(row, "已引用（GitHub 直连，服务器不存字节）")


@router.post("/references/from-github-v2")
async def create_reference_from_github_v2(
    body: dict = Body(...),
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """Reference a GitHub repo (new schema: resources + resource_references).

    Recognition first lands in the resources table (source_type=github_recognize,
    upsert keyed by repo_full_name — re-recognition updates the same row), then the
    reference FKs to it. This is the "先落池再引用" design: the pool row carries
    type/data/association/editors; the reference carries params + version pin.

    Body: ``{"repo", "ref", "kind": "skills"|"skill"|"plugin"|"mcp", "name",
    "display_name", "description", "entry_index", "pin_commit", "params"}``.
    ``params`` is team-private MCP connection configuration.
    """
    import resource_store

    repo_input = str(body.get("repo") or "").strip()
    if not repo_input:
        raise HTTPException(400, "请输入 GitHub 仓库地址")
    kind = str(body.get("kind") or body.get("type") or "").strip().lower()
    # legacy 'skills'（技能集）→ plugin 容器：识别端点也做了同样归一，这里同步
    # 把落池类型/模块对齐——技能集本质是多技能的插件包。
    is_collection = kind == "skills"
    if kind not in ("skills", "skill", "plugin", "mcp"):
        raise HTTPException(400, "kind 只能是 skills、skill、plugin 或 mcp")
    ref = str(body.get("ref") or "").strip()
    recognized = await github_recognize.recognize_repo(repo_input, ref=ref, force_type=kind)
    if recognized.get("error"):
        raise HTTPException(422, recognized["error"])

    full_name = recognized["repo_full_name"]
    use_ref = recognized["ref"]
    head_sha = recognized.get("head_sha") or ""
    install_spec = recognized.get("install_spec") or {}
    name_override = str(body.get("name") or "").strip()
    display_name_override = str(body.get("display_name") or "").strip()
    description_override = str(body.get("description") or "").strip()
    pin_commit = str(body.get("pin_commit") or "").strip()
    clone_url = f"https://github.com/{full_name}.git"

    if is_collection:
        # 技能集 = 多技能插件容器：落 plugin 类型，resource_data 同时带 entries
        # （技能勾选按子技能 git clone 展开）与 download_url（插件勾选整包 zip）。
        entries = recognized.get("skill_entries") or (install_spec.get("skill") or {}).get("entries") or []
        if len({str(e.get("path") or "") for e in entries}) < 2:
            raise HTTPException(422, "未识别到可作为技能集合的多个技能条目")
        plugin_spec = install_spec.get("plugin") or {}
        download_url = str(plugin_spec.get("download_url") or "")
        if not download_url:
            download_url = f"https://github.com/{full_name}/archive/refs/heads/{use_ref}.zip"
        resource_type = "plugin"
        resource_data = {
            "install_method": "github_clone",
            "source": "github",
            "ref": use_ref,
            "clone_url": clone_url,
            "download_url": download_url,
            "entries": [
                {
                    "name": str(e.get("name") or ""),
                    "path": str(e.get("path") or "").strip("/"),
                    "entry": str(e.get("entry") or "SKILL.md"),
                    # 子技能描述（frontmatter）随容器入池：展开勾选时卡片显示描述而非路径。
                    **({"description": str(e.get("description") or "").strip()}
                       if str(e.get("description") or "").strip() else {}),
                }
                for e in entries
            ],
        }
        association = [str(e.get("name") or "") for e in entries if e.get("name")]
        editors: list[str] = []
        for e in entries:
            for ed in (e.get("editors") or []):
                if ed and ed not in editors:
                    editors.append(ed)
        name = name_override or full_name
    elif kind == "skill":
        entries = recognized.get("skill_entries") or (install_spec.get("skill") or {}).get("entries") or []
        entry = github_recognize.pick_skill_entry(entries, body.get("entry_index"))
        if entry is None:
            raise HTTPException(422, "未在该仓库识别到 SKILL.md / AGENTS.md / .cursor 规则")
        resource_type = "skill"
        resource_data = {
            "install_method": "github_clone",
            "source": "github",
            "ref": use_ref,
            "clone_url": clone_url,
            "path": str(entry.get("path") or "").strip("/"),
            "entry": str(entry.get("entry") or "SKILL.md"),
        }
        association = []
        editors = [str(ed) for ed in (entry.get("editors") or [])]
        name = name_override or str(entry.get("name") or full_name.split("/")[-1])
    elif kind == "plugin":
        plugin_spec = install_spec.get("plugin") or {}
        if not plugin_spec:
            raise HTTPException(422, "未在该仓库识别到 .claude-plugin/marketplace.json")
        resource_type = "plugin"
        resource_data = {
            "download_url": str(
                plugin_spec.get("download_url")
                or f"https://github.com/{full_name}/archive/refs/heads/{use_ref}.zip"
            ),
            "provider": str(plugin_spec.get("provider") or "claude"),
            "entry": str(plugin_spec.get("entry") or ".claude-plugin/marketplace.json"),
        }
        association = []
        provider = str(plugin_spec.get("provider") or "claude")
        editors = [provider] if provider in ("claude", "codex", "opencode", "cursor", "gemini", "dsh") else []
        name = name_override or str(plugin_spec.get("provider") or full_name.split("/")[-1])
    else:  # mcp
        launch = recognized.get("launch_spec") or {}
        mcp_kind = str(launch.get("kind") or "")
        if mcp_kind not in ("stdio", "remote"):
            raise HTTPException(422, "未在该仓库识别到 MCP 启动证据（.mcp.json / README npx·uvx）")
        resource_type = "mcp"
        # probe 的 launch_spec.env 是变量名列表（.mcp.json env 的键），展开成
        # {name: ""} 占位字典——实值由团队引用 params 提供（_mcp_spec_from_params
        # 的 params.env 优先覆盖）。remote 形态 env 恒为 {}，仅 stdio 有意义。
        resource_data = github_recognize.build_mcp_resource_data(launch)
        if not resource_data:
            raise HTTPException(422, "未在该仓库识别到 MCP 启动证据（.mcp.json / README npx·uvx 提示）")
        association = []
        editors = []
        name = name_override or full_name.split("/")[-1]

    # 先落池：upsert resources 行（github_recognize 来源，按 repo_full_name 去重）。
    # 不覆盖 status——识别永远不能替策展发布（与榜单 store 同一不变量）。
    resource = await resource_store.upsert_resource_by_source(
        "github_recognize", "repo_full_name", full_name,
        {
            "resource_type": resource_type,
            "resource_data": resource_data,
            "association": association,
            "editors": editors,
            "source_data": {
                "repo_full_name": full_name,
                "ref": use_ref,
                "head_sha": head_sha,
                "recognized_type": kind,
            },
            "name": name,
            "display_name": display_name_override or name,
            "description": description_override,
            "version": head_sha or use_ref,
        },
    )

    # 再引用：resource_references FK 池行；version 钉 commit（空=跟分支浮动）。
    # params 仅 mcp 用（团队私有 token/headers/env 连接凭证）；其余类型恒空。
    raw_params = body.get("params") if isinstance(body.get("params"), dict) else {}
    try:
        reference = await resource_store.create_reference(
            team_id=team_id,
            resource_id=resource["id"],
            params=raw_params if kind == "mcp" else {},
            display_name=display_name_override or name,
            description=description_override,
            version=pin_commit or "",
            created_by=str(user.id),
            user_id=str(user.id),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _envelope(reference, "已引用（新 schema：先落池再引用）")


@router.get("/v2/references")
async def list_references_v2(
    resource_type: str | None = None,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """列团队引用（新表：resource_references JOIN resources，含本体投影）。

    ``resource_type`` 兼容旧枚举：skill → 同时返回 skill、skills（存量集合）与
    plugin（容器插件按子技能展开进技能通道）；project_prompt → prompt。

    可见性（2026-11 收敛）：团队共享引用（user_id 为空）全员可见；个人引用仅
    本人可见；平台管理员全量。分组授权已退役。
    """
    import resource_store
    from .resource_reference_service import _team_is_admin

    requested = str(resource_type or "").strip()
    types: list[str] = []
    if requested:
        base = {"project_prompt": "prompt"}.get(requested, requested)
        types.append(base)
        if base == "skill":
            # skill 通道混排：单 skill + 存量 skills 集合 + plugin 容器（带 entries）。
            types.extend(["skills", "plugin"])
    is_admin = await _team_is_admin(str(user.id), team_id)
    rows: list[dict] = []
    seen: set[str] = set()
    for t in (types or [None]):
        for row in await resource_store.visible_references(
            str(user.id), team_id, resource_type=t, is_admin=is_admin,
        ):
            if row["id"] not in seen:
                # 前端按钮开关：只有自己的个人引用能「发布」，只有发布者/管理员能「取消发布」。
                row["can_publish"] = bool(row.get("user_id")) and str(row["user_id"]) == str(user.id)
                row["can_unpublish"] = (
                    row.get("user_id") is None
                    and (is_admin or str(row.get("created_by") or "") == str(user.id))
                )
                seen.add(row["id"])
                rows.append(row)
    return _envelope(rows)


@router.post("/v2/references/{reference_id}/publish")
async def publish_reference_v2(
    reference_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """把自己的个人引用发布到团队（全员可见）。

    同一资源只允许一份共享引用：已存在 → 409「该资源已由团队共享，无需重复发布」。
    """
    import resource_store

    try:
        row = await resource_store.publish_reference(team_id, reference_id, str(user.id))
    except ValueError as exc:
        if str(exc) == "already_shared":
            raise HTTPException(409, "该资源已由团队共享，无需重复发布") from exc
        raise HTTPException(404, "引用不存在或不属于你") from exc
    await audit_user_action(
        request, user, "resource.publish",
        request_body={"reference_id": reference_id}, response={"id": row.get("id")},
    )
    return _envelope(row)


@router.post("/v2/references/{reference_id}/unpublish")
async def unpublish_reference_v2(
    reference_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """撤销团队共享，资源退回发布者名下。发布者本人或平台管理员可撤。"""
    import resource_store
    from .resource_reference_service import _team_is_admin

    is_admin = await _team_is_admin(str(user.id), team_id)
    try:
        row = await resource_store.unpublish_reference(
            team_id, reference_id, str(user.id), is_admin=is_admin
        )
    except ValueError as exc:
        if str(exc) == "not_publisher":
            raise HTTPException(403, "只有发布者或平台管理员可以取消发布") from exc
        raise HTTPException(404, "引用不存在或尚未共享") from exc
    await audit_user_action(
        request, user, "resource.unpublish",
        request_body={"reference_id": reference_id}, response={"id": row.get("id")},
    )
    return _envelope(row)


@router.delete("/v2/references/{reference_id}")
async def delete_reference_v2(
    reference_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """删除引用。

    权限（2026-11）：个人引用只有本人（或平台管理员）能删；团队共享引用只有
    发布者或平台管理员能删。分组授权已退役，不再有「先撤授权再删」的限制。
    """
    import resource_store
    from .resource_reference_service import _team_is_admin

    is_admin = await _team_is_admin(str(user.id), team_id)
    row = await resource_store.get_reference(team_id, reference_id)
    if row is None:
        raise HTTPException(404, "reference not found")
    if not is_admin:
        if row.get("user_id"):
            if str(row["user_id"]) != str(user.id):
                raise HTTPException(403, "只能删除自己的资源引用")
        elif str(row.get("created_by") or "") != str(user.id):
            raise HTTPException(403, "只有发布者或平台管理员可以删除团队共享引用")
    deleted = await resource_store.delete_reference(team_id, reference_id)
    if not deleted:
        raise HTTPException(404, "reference not found")
    await audit_user_action(
        request, user, "resource.delete",
        request_body={"reference_id": reference_id}, response={"deleted": True},
    )
    return _envelope({"deleted": True})


# ── 分组资源授权端点（/v2/groups/{gid}/references、/groups/{gid}/{type}）──────
# 已于 2026-11 权限收敛批次删除：资源归属改由 resource_references.user_id 表达，
# 分组不再参与资源授权。


@router.get("/effective/{resource_type}")
async def list_effective_resources(
    resource_type: str,
    user: User = Depends(get_current_user),
    team_id: str = Depends(get_current_team_id),
) -> dict:
    """列调用者可见的生效资源（团队共享 + 自己的个人引用；管理员全量）。"""
    if resource_type not in references.RESOURCE_TYPES:
        raise HTTPException(400, "unsupported resource type")
    rows = await references.visible_references(str(user.id), team_id, resource_type)
    return _envelope(rows)
