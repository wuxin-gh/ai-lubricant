"""存储源配置（DB 主配置 blob ``marketplace_sources`` key 的读写）。

对齐 :mod:`.source_config` 的模式（DB 主配置为真相源，读取失败当未配置）。

**统一源模型**（2026-11-08 定稿）：配置只有两件事——

``{ "sources": [ {自定义源条目…} ], "modules": { "mcp": "official", … } }``

- ``sources``：自定义源条目（local / webdav / s3 / github / aliyundrive / pan189 /
  pan123）。内置官方源 ``official`` 不落库——坐标来自 ``.env``（
  ``MARKETPLACE_REPO_URL`` / ``MARKETPLACE_GITHUB_TOKEN``），DB 只通过市场仓库
  配置管分支。每条源可选 ``mirror`` 字段（逗号分隔镜像源 id，写后异步复制）。
- ``modules``：9 个市场模块各自绑定的**源 id**（缺省 ``official``）。这是读写的
  唯一选择矩阵——发布写入与消费拉取共用同一份绑定，读严格不回落官方源。
  ``meta`` / ``mcp-skill`` / ``control`` 三个 zone 是它的运行时投影（旧链路 shim）。

安全口径：凭据（secret_access_key / password / github_token / refresh_token /
client_secret / app_secret / access_token）只存服务端 DB blob；
:func:`public_view` / :func:`get_source_config_public` 一律脱敏为
``"__set__"``（已配置）/ ``""``（未配置），绝不明文返回。

兼容：旧 blob key ``marketplace_storage``（``backends`` + ``zones`` 两段式）在
读取时迁移（backends→sources，zones→modules 投影），不回写；旧函数名
（``get_config_async`` / ``upsert_backend`` / ``set_zone`` / ``get_zone_binding`` …）
保留为 shim，与源模型读写双向换算。
"""
from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from .storage import CONTROL_KINDS, ZONE_ALL, StorageError

# 新模型 blob key；旧部署的 ``marketplace_storage`` 读取时迁移。
_CONFIG_KEY = "marketplace_sources"
_LEGACY_CONFIG_KEY = "marketplace_storage"

# 市场模块（模块→源矩阵的行）。前 5 个是内容模块（meta zone），后 4 个是发行
# 模块（control zone）。mcp-skill zone 没有独立模块行：MCP/插件/Skill 的包体
# 跟随各自模块行。
MODULES = (
    "mcp", "plugins", "skills", "channels", "prompts",
    "node-versions", "mobile-versions", "device-control-versions", "server-versions",
)
CONTENT_MODULES = MODULES[:5]
RELEASE_MODULES = MODULES[5:]

_OFFICIAL_ID = "official"

# 各 type 的必填字段（条目校验用）；official 内置不需要条目。
# github = 自定义 GitHub 仓库源（repo_url 必填，owner/repo 自动解析）。
_BACKEND_TYPES = ("local", "webdav", "s3", "github", "aliyundrive", "pan189", "pan123")
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "local": ("root_dir",),
    "webdav": ("base_url",),
    "s3": ("endpoint_url", "bucket", "access_key_id", "secret_access_key"),
    "github": ("repo_url",),
    "aliyundrive": ("refresh_token",),
    "pan189": ("app_key", "app_secret"),
    "pan123": ("client_id", "client_secret"),
}

# 源条目里的字符串字段（归一化时 strip）；布尔/其余字段单独处理。
_BACKEND_STRING_KEYS = (
    "type", "name", "root_dir", "base_url", "username", "password",
    "endpoint_url", "region", "bucket", "access_key_id", "secret_access_key",
    "proxy_id", "public_base",
    # 自定义 GitHub 仓库源（type=github）。
    "repo_url", "github_token", "github_branch", "github_owner", "github_repo",
    # 写后镜像（单源 id 或逗号分隔多镜像）。
    "mirror",
    # 网盘类（P2）：refresh_token / drive_id（aliyundrive）、app_key/app_secret/
    # access_token/family_id/parent_folder_id（pan189）。
    "refresh_token", "drive_id", "client_id", "client_secret",
    "app_key", "app_secret", "access_token", "family_id", "parent_folder_id",
)
_BACKEND_SECRET_KEYS = (
    "password", "secret_access_key", "github_token",
    "refresh_token", "client_secret", "app_secret", "access_token",
)


def _split_zone(value: Any) -> list[str]:
    """逗号串拆 id 列表：``"a,b"`` → ["a", "b"]；去空、去重保序。"""
    tokens = [str(t).strip() for t in str(value or "").split(",")]
    out: list[str] = []
    for token in tokens:
        if token and token not in out:
            out.append(token)
    return out


def _canon_source(source_id: Any) -> str:
    """源 id 归一：``""``/``github``/``official`` 都是内置官方源。"""
    value = str(source_id or "").strip()
    return _OFFICIAL_ID if value in ("", "github", _OFFICIAL_ID) else value


def _normalize_source(raw: Any) -> dict[str, Any]:
    """单条自定义源归一化：字符串 strip、布尔归一、id/type/必填校验。

    type=github 时从 ``repo_url`` 解析 owner/repo（显式给的值优先），分支缺省 main。
    """
    if not isinstance(raw, dict):
        raise StorageError("源条目必须是对象")
    entry: dict[str, Any] = {"id": str(raw.get("id") or "").strip()}
    for key in _BACKEND_STRING_KEYS:
        entry[key] = str(raw.get(key) or "").strip()
    entry["path_style"] = raw.get("path_style") is not False
    # 直链优先是设计定稿的缺省语义（docs/marketplace-storage-abstraction.md §5）：
    # 未配置 = True（配了 public_base 的后端缺省走 302 直链，失败回落中转）；
    # 显式 False 才恒中转。
    entry["direct_link_prefer"] = raw.get("direct_link_prefer") is not False
    btype = entry["type"]
    if btype not in _BACKEND_TYPES:
        raise StorageError(f"未知的存储源类型: {btype or '(空)'}")
    if not entry["id"]:
        raise StorageError("源条目缺少 id")
    if entry["id"] in ("", "github", _OFFICIAL_ID):
        raise StorageError(f"源 id 不能使用内置保留名: {entry['id']}")
    if btype == "github":
        _fill_github_coords(entry)
    for field in _REQUIRED_FIELDS.get(btype, ()):
        if not entry.get(field):
            raise StorageError(f"源 {entry['id']}（{btype}）缺少必填字段: {field}")
    return entry


def _fill_github_coords(entry: dict[str, Any]) -> None:
    """type=github：repo_url → owner/repo（显式字段优先），分支缺省 main。"""
    if not entry.get("github_owner") or not entry.get("github_repo"):
        try:
            from .config import parse_repo_url  # noqa: PLC0415 - 避免环导入

            owner, repo, url_branch = parse_repo_url(entry.get("repo_url") or "")
        except Exception:  # noqa: BLE001 - 解析失败交给必填校验报错
            owner, repo, url_branch = "", "", ""
        entry["github_owner"] = entry.get("github_owner") or owner
        entry["github_repo"] = entry.get("github_repo") or repo
        if not entry.get("github_branch") and url_branch:
            entry["github_branch"] = url_branch
    if not entry.get("github_branch"):
        entry["github_branch"] = "main"


def _empty() -> dict[str, Any]:
    return {
        "sources": [],
        "modules": {module: _OFFICIAL_ID for module in MODULES},
        # 官方源坐标覆盖（UI 热配置）：repo_url/token 为空 = 跟随 .env；
        # 配了即覆盖（token 是市场写凭据，跟 MARKETPLACE_GITHUB_TOKEN 同义）。
        "official": {"repo_url": "", "github_branch": "", "github_token": ""},
        # 平台对外地址（UI 热配置）：市场下载地址的 origin（absolute_download_url
        # 在无请求上下文时用）。空 = 自动推导（请求 base / 网关 env / 回环）。
        "public_base": "",
    }


def _modules_from_zones(zones: dict[str, str]) -> dict[str, str]:
    """旧 zones（meta/mcp-skill/control 三键）→ 9 模块矩阵（迁移用）。"""
    out: dict[str, str] = {}
    for module, zone in _MARKET_MODULES.items():
        primary = _split_zone(zones.get(zone))
        out[module] = _canon_source(primary[0] if primary else "")
    return out


def _zones_from_modules(
    modules: dict[str, str], sources: list[dict[str, Any]]
) -> dict[str, str]:
    """模块矩阵 → 三 zone 投影（运行时旧链路 shim 用）。

    每 zone 取归属模块里**多数非 official 绑定**（并列取第一个），全 official →
    ``"github"``（zone 语境的内部主源名）。镜像位取主源条目的 ``mirror`` 字段。
    """
    by_id = {str(s.get("id") or ""): s for s in sources}
    out: dict[str, str] = {}
    for zone in ZONE_ALL:
        zone_modules = _ZONE_MODULE_GROUPS[zone]
        ids = [_canon_source(modules.get(m)) for m in zone_modules]
        counts = Counter(i for i in ids if i != _OFFICIAL_ID)
        primary = counts.most_common(1)[0][0] if counts else _OFFICIAL_ID
        if primary == _OFFICIAL_ID:
            out[zone] = "github"
            continue
        entry = by_id.get(primary) or {}
        mirrors = [m for m in _split_zone(entry.get("mirror")) if m != primary]
        # 读时宽松：镜像 id 必须是存在的源，坏 id 剔除（条目被跳过/已删）。
        valid = {_canon_source(s.get("id")) for s in sources}
        mirrors = [m for m in mirrors if _canon_source(m) in valid]
        out[zone] = ",".join([primary, *mirrors])
    return out


# 模块 → 归属 zone（用于旧链路投影与迁移）。
_MARKET_MODULES: dict[str, str] = {
    "mcp": "meta",
    "plugins": "meta",
    "skills": "meta",
    "channels": "meta",
    "prompts": "meta",
    "node-versions": "control",
    "mobile-versions": "control",
    "device-control-versions": "control",
    "server-versions": "control",
}

# zone → 归属模块组（mcp-skill 无独立模块行，取 MCP/插件/Skill 三行）。
_ZONE_MODULE_GROUPS: dict[str, tuple[str, ...]] = {
    "meta": CONTENT_MODULES,
    "mcp-skill": ("mcp", "plugins", "skills"),
    "control": RELEASE_MODULES,
}

_MODULES_ALL = MODULES


def _normalize(raw: Any) -> dict[str, Any]:
    """任意形态的 blob → 统一归一形态。

    返回 ``{"sources": [自定义源…], "modules": {...}, "backends": 同 sources,
    "zones": 投影}``——``backends``/``zones`` 是旧调用方（storage.py fallback、
    旧测试）的兼容投影，``sources``/``modules`` 是源模型真相。
    """
    if not isinstance(raw, dict):
        raw = {}
    kept: dict[str, dict[str, Any]] = {}
    raw_sources = raw.get("sources")
    if isinstance(raw_sources, list):
        for item in raw_sources:
            try:
                entry = _normalize_source(item)
            except StorageError:
                continue
            kept[entry["id"]] = entry
    else:
        # 旧形态迁移：backends 条目原样进 sources（旧条目没有内置保留名冲突）。
        for item in raw.get("backends") or []:
            try:
                entry = _normalize_source(item)
            except StorageError:
                continue
            kept[entry["id"]] = entry

    modules_raw = raw.get("modules")
    if isinstance(modules_raw, dict):
        modules = {
            module: _canon_source(modules_raw.get(module))
            for module in MODULES
        }
    else:
        # 旧形态迁移：zones 三键投影出模块矩阵。
        zones_raw = raw.get("zones") if isinstance(raw.get("zones"), dict) else {}
        legacy_zones = {}
        for zone in ZONE_ALL:
            tokens = _split_zone(zones_raw.get(zone))
            legacy_zones[zone] = tokens[0] if tokens else ""
        modules = _modules_from_zones(legacy_zones)

    sources = list(kept.values())
    valid = {_OFFICIAL_ID, *kept.keys()}
    # 读时宽松：未知源 id 的模块绑定回落 official。
    modules = {
        module: (binding if _canon_source(binding) in valid else _OFFICIAL_ID)
        for module, binding in modules.items()
    }
    zones = _zones_from_modules(modules, sources)
    # 官方源覆盖与平台对外地址（UI 热配置项，字符串白名单归一）。
    raw_official = raw.get("official") if isinstance(raw.get("official"), dict) else {}
    official = {
        key: str(raw_official.get(key) or "").strip()
        for key in ("repo_url", "github_branch", "github_token")
    }
    return {
        "sources": sources, "modules": modules, "backends": sources, "zones": zones,
        "official": official,
        "public_base": str(raw.get("public_base") or "").strip().rstrip("/"),
    }


# ── blob 读写（同 source_config 的 CONFIG_STORE 口径）──────────────────────────


def _read_blob_sync() -> dict[str, Any]:
    try:
        from config import CONFIG_STORE  # noqa: PLC0415

        data = CONFIG_STORE.read_main()
    except Exception:  # noqa: BLE001 - 配置层不可用当未配置
        return {}
    return data if isinstance(data, dict) else {}


async def _read_blob() -> dict[str, Any]:
    try:
        from config import CONFIG_STORE  # noqa: PLC0415

        if hasattr(CONFIG_STORE, "read_main_async"):
            data = await CONFIG_STORE.read_main_async()
        else:
            data = CONFIG_STORE.read_main()
    except Exception:  # noqa: BLE001 - 配置层不可用当未配置
        return {}
    return data if isinstance(data, dict) else {}


async def _write_blob(blob: dict[str, Any]) -> None:
    from config import CONFIG_STORE  # noqa: PLC0415

    if hasattr(CONFIG_STORE, "write_main_async"):
        await CONFIG_STORE.write_main_async(blob)
    else:
        CONFIG_STORE.write_main(blob)


def _raw_for(blob: dict[str, Any]) -> Any:
    """取源模型原始段；新 key 缺失时回旧 key（读时迁移，不回写）。"""
    if isinstance(blob.get(_CONFIG_KEY), dict):
        return blob[_CONFIG_KEY]
    return blob.get(_LEGACY_CONFIG_KEY)


# ── 源模型读 API ──────────────────────────────────────────────────────────────


def _cfg_sync() -> dict[str, Any]:
    return _normalize(_raw_for(_read_blob_sync()))


async def _cfg_async() -> dict[str, Any]:
    return _normalize(_raw_for(await _read_blob()))


def _official_overrides() -> dict[str, str]:
    """官方源坐标的 DB 覆盖（UI 热配置）：空值 = 跟随 .env。"""
    return dict(_cfg_sync().get("official") or {})


def official_overridden() -> bool:
    """官方源坐标是否被 DB 覆盖过（有覆盖时注册表用条目实例化，否则走 env 内置）。"""
    return any(bool(v) for v in _official_overrides().values())


def official_source() -> dict[str, Any]:
    """官方源条目（合成，不落独立库）：**DB 覆盖优先，.env 兜底**。

    管理端「存储源」页可直接改官方仓地址/分支/token（保存即热生效，无需重启）；
    DB 未覆盖的坐标回落 .env（MARKETPLACE_REPO_URL / MARKETPLACE_GITHUB_TOKEN），
    保持「全新部署零配置」的开箱体验。
    """
    from . import config as mp_config  # noqa: PLC0415
    from .config import parse_repo_url  # noqa: PLC0415 - 避免环导入

    settings = mp_config.settings
    over = _official_overrides()
    repo_url = over.get("repo_url") or settings.repo_url
    branch = over.get("github_branch") or settings.github_branch or "main"
    token_over = over.get("github_token") or ""
    try:
        owner, repo, url_branch = parse_repo_url(repo_url)
    except Exception:  # noqa: BLE001 - 解析失败交给管理端展示原值
        owner, repo, url_branch = "", "", ""
    return {
        "id": _OFFICIAL_ID,
        "builtin": True,
        "type": "github",
        "name": "官方市场",
        "repo_url": repo_url,
        "github_owner": owner,
        "github_repo": repo,
        "github_branch": branch,
        # token 覆盖在 DB（明文不外泄），.env 兜底；对外只报状态。
        "github_token": "__set__" if (token_over or settings.github_token) else "",
        "writable": bool(token_over or settings.writable),
    }


def _official_plain() -> dict[str, Any]:
    """官方源明文形态（内部实例化用；**DB 覆盖优先，.env 兜底**）。"""
    from . import config as mp_config  # noqa: PLC0415
    from .config import parse_repo_url  # noqa: PLC0415 - 避免环导入

    settings = mp_config.settings
    over = _official_overrides()
    repo_url = over.get("repo_url") or settings.repo_url
    branch = over.get("github_branch") or settings.github_branch or "main"
    token = over.get("github_token") or settings.github_token
    try:
        owner, repo, url_branch = parse_repo_url(repo_url)
    except Exception:  # noqa: BLE001
        owner, repo, url_branch = "", "", ""
    return {
        "id": _OFFICIAL_ID,
        "builtin": True,
        "type": "github",
        "repo_url": repo_url,
        "github_owner": owner,
        "github_repo": repo,
        "github_branch": branch or url_branch or "main",
        "github_token": token,
    }


def get_public_base() -> str:
    """平台对外地址（UI 热配置的 ``public_base``；空 = 自动推导）。

    :func:`urls.absolute_download_url` 在无请求上下文时经
    ``storage_public_base()`` 取这里——管理端「存储源」页保存即热生效。
    """
    return str(_cfg_sync().get("public_base") or "").strip().rstrip("/")


async def update_storage_settings(
    *, official: dict[str, Any] | None = None, public_base: str | None = None
) -> dict[str, Any]:
    """管理端热配置：官方源坐标覆盖 + 平台对外地址。保存即生效（无重启）。

    - ``official``：{"repo_url","github_branch","github_token"} 子集合并；凭据
      留空保留旧值（编辑表单回显 ``__set__``，空提交不抹真实 token）。
    - ``public_base``：空串 = 自动推导（清掉覆盖）。
    """
    def _apply(cfg: dict[str, Any]) -> None:
        if official is not None and isinstance(official, dict):
            cur = cfg.setdefault("official", {})
            for key in ("repo_url", "github_branch", "github_token"):
                if key not in official:
                    continue
                val = str(official.get(key) or "").strip()
                if key == "github_token" and not val:
                    continue  # 留空保留旧 token
                cur[key] = val
        if public_base is not None:
            cfg["public_base"] = str(public_base or "").strip().rstrip("/")

    await _mutate(_apply)
    return {
        "official": _sanitize_official_view(),
        "public_base": get_public_base(),
    }


def _sanitize_official_view() -> dict[str, Any]:
    """官方源的管理端展示形态（脱敏：token 只报状态）。"""
    view = official_source()
    # official_source 本就不含明文 token（只报 __set__），repo_url/branch 是坐标可回显。
    return view


def get_module_source(module: str) -> str:
    """模块绑定的源 id（同步读，缺省 official）。official/github 同义。

    供 storage 注册表（``_zone_binding`` 等）探测调用——注册表入口是同步函数。
    """
    if module not in _MODULES_ALL:
        raise StorageError(f"unknown market module: {module}")
    return _cfg_sync()["modules"].get(module) or _OFFICIAL_ID


async def get_module_source_async(module: str) -> str:
    if module not in _MODULES_ALL:
        raise StorageError(f"unknown market module: {module}")
    return (await _cfg_async())["modules"].get(module) or _OFFICIAL_ID


def get_source_config(source_id: str) -> dict[str, Any] | None:
    """源 id → 条目（**明文形态**，同步读；仅限服务端内部实例化用）。

    official/github 内置返回 None（调用方按内置实现实例化）。
    """
    if _canon_source(source_id) == _OFFICIAL_ID:
        return None
    for entry in _cfg_sync()["sources"]:
        if entry["id"] == source_id:
            return entry
    return None


async def get_source_config_async(source_id: str) -> dict[str, Any] | None:
    if _canon_source(source_id) == _OFFICIAL_ID:
        return None
    for entry in (await _cfg_async())["sources"]:
        if entry["id"] == source_id:
            return entry
    return None


def _sanitize(entry: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(entry)
    for key in _BACKEND_SECRET_KEYS:
        out[key] = "__set__" if out.get(key) else ""
    return out


def get_source_config_public_sync(source_id: str) -> dict[str, Any] | None:
    """源 id → 脱敏条目（同步版；official 走合成）。"""
    if _canon_source(source_id) == _OFFICIAL_ID:
        return official_source()
    entry = get_source_config(source_id)
    return _sanitize(entry) | {"builtin": False} if entry is not None else None


async def get_source_config_public(source_id: str) -> dict[str, Any] | None:
    """源 id → 脱敏条目（async 版；official 走合成）。"""
    if _canon_source(source_id) == _OFFICIAL_ID:
        return official_source()
    entry = await get_source_config_async(source_id)
    return _sanitize(entry) | {"builtin": False} if entry is not None else None


async def get_sources_config_async() -> dict[str, Any]:
    """源模型读形态：官方源 + 自定义源（脱敏）+ 9 模块矩阵。"""
    cfg = await _cfg_async()
    sources = [official_source()]
    sources.extend(_sanitize(e) | {"builtin": False} for e in cfg["sources"])
    return {"sources": sources, "modules": dict(cfg["modules"])}


# ── 写 API（部分更新，全量读改写 blob）────────────────────────────────────────


async def _mutate(mutator) -> dict[str, Any]:
    blob = await _read_blob()
    cfg = _normalize(_raw_for(blob))
    mutator(cfg)
    # 写回落源模型三段（zones 是投影，读时重算，不再持久化；official/public_base
    # 是 UI 热配置段，与 sources/modules 同级持久化）。
    blob[_CONFIG_KEY] = {
        "sources": cfg["sources"],
        "modules": cfg["modules"],
        "official": cfg.get("official") or {},
        "public_base": cfg.get("public_base") or "",
    }
    await _write_blob(blob)
    return cfg


def _validate_mirror(entry: dict[str, Any], sources: list[dict[str, Any]]) -> None:
    """mirror 字段校验：每个镜像 id 必须存在（或 official），且不能自引。"""
    sid = entry.get("id")
    valid = {_OFFICIAL_ID, *{s["id"] for s in sources}}
    for mirror_id in _split_zone(entry.get("mirror")):
        if _canon_source(mirror_id) == _canon_source(sid):
            raise StorageError(f"源 {sid} 的 mirror 不能指向自身")
        if _canon_source(mirror_id) not in valid:
            raise StorageError(f"源 {sid} 的 mirror 指向不存在的源: {mirror_id}")


async def upsert_source(entry: dict[str, Any]) -> dict[str, Any]:
    """新增/更新自定义源（同 id 覆盖）。凭据留空且已有同 id 条目时保留旧凭据。

    official 内置源不可写；mirror 目标必须存在且非自身。
    """
    raw = dict(entry or {})
    sid = str(raw.get("id") or "").strip()
    if sid in ("", "github", _OFFICIAL_ID):
        raise StorageError("official 是内置官方源，不可修改（分支请走市场仓库配置）")

    def _apply(cfg: dict[str, Any]) -> None:
        existing = next((e for e in cfg["sources"] if e.get("id") == sid), None)
        if existing is not None:
            for key in _BACKEND_SECRET_KEYS:
                if not raw.get(key):
                    raw[key] = existing.get(key) or ""
        norm = _normalize_source(raw)
        others = [e for e in cfg["sources"] if e["id"] != sid]
        _validate_mirror(norm, others)
        if existing is not None:
            cfg["sources"] = [norm if e["id"] == sid else e for e in cfg["sources"]]
        else:
            cfg["sources"].append(norm)

    cfg = await _mutate(_apply)
    norm = next((e for e in cfg["sources"] if e["id"] == sid), None)
    return _sanitize(norm) | {"builtin": False} if norm is not None else {}


async def remove_source(source_id: str) -> dict[str, Any]:
    """删除自定义源；official 不可删，仍被模块绑定或镜像引用则拒绝。"""
    sid = str(source_id or "").strip()
    if _canon_source(sid) == _OFFICIAL_ID:
        raise StorageError("official 是内置官方源，不可删除")

    def _apply(cfg: dict[str, Any]) -> None:
        bound = [
            module for module, binding in cfg["modules"].items()
            if _canon_source(binding) == sid
        ]
        mirrored_by = [
            e["id"] for e in cfg["sources"]
            if sid in {_canon_source(m) for m in _split_zone(e.get("mirror"))}
        ]
        if bound or mirrored_by:
            refs = [*bound, *[f"{e}（镜像）" for e in mirrored_by]]
            raise StorageError(f"源 {sid} 仍被 zone 绑定: {', '.join(refs)}")
        cfg["sources"] = [e for e in cfg["sources"] if e["id"] != sid]

    await _mutate(_apply)
    return await get_sources_config_async()


async def set_module_source(module: str, source_id: str) -> dict[str, Any]:
    """设置模块 → 源绑定（读写共用）；空串回落 official。

    modules 矩阵是唯一选择真相：只改该模块一行，同 zone 其他模块不受影响。
    """
    if module not in _MODULES_ALL:
        raise StorageError(f"unknown market module: {module}")
    target = _canon_source(source_id)

    def _apply(cfg: dict[str, Any]) -> None:
        if target != _OFFICIAL_ID and target not in {e["id"] for e in cfg["sources"]}:
            raise StorageError(f"unknown storage source: {target}")
        cfg["modules"][module] = target

    await _mutate(_apply)
    return await get_sources_config_async()


async def resolve_module_source(module: str) -> tuple[str, str]:
    """模块当前生效的 ``(source_id, zone)``（诊断/展示用）。"""
    zone = _MARKET_MODULES.get(module)
    if not zone:
        raise StorageError(f"unknown market module: {module}")
    return await get_module_source_async(module), zone


# ── 旧模型 shim（backends + zones 两段式；行为与 P0~P3 一致）──────────────────


async def get_config_async() -> dict[str, Any]:
    """旧形态投影：``{"backends": [...], "zones": {...}}``（外加源模型两段）。"""
    return await _cfg_async()


async def get_backend_config(backend_id: str) -> dict[str, Any] | None:
    """旧名 shim：同 :func:`get_source_config_async`（明文）。"""
    return await get_source_config_async(backend_id)


async def get_backend_config_public(backend_id: str) -> dict[str, Any] | None:
    """旧名 shim：同 :func:`get_source_config_public`。"""
    return await get_source_config_public(backend_id)


async def public_view() -> dict[str, Any]:
    """管理端读形态：源列表（脱敏）+ 模块矩阵 + 字典 + 官方源/对外地址热配置。"""
    cfg = await _cfg_async()
    sources = [official_source()]
    sources.extend(_sanitize(e) | {"builtin": False} for e in cfg["sources"])
    return {
        # 源模型视图（管理 API / 前端主用）。
        "sources": sources,
        "modules": dict(cfg["modules"]),
        "modules_all": list(_MODULES_ALL),
        "source_types": list(_BACKEND_TYPES),
        "module_zones": dict(_MARKET_MODULES),
        # 官方源坐标覆盖与平台对外地址（UI 热配置；空 = 跟随 env / 自动推导）。
        "official": official_source(),
        "public_base": get_public_base(),
        # 旧视图投影（兼容旧前端/测试）。
        "backends": [_sanitize(e) for e in cfg["sources"]],
        "zones": dict(cfg["zones"]),
        "backend_types": list(_BACKEND_TYPES),
        "zones_all": list(ZONE_ALL),
        "kinds_all": list(CONTROL_KINDS),
    }


async def upsert_backend(entry: dict[str, Any]) -> dict[str, Any]:
    """旧名 shim：同 :func:`upsert_source`，返回旧形态配置。"""
    await upsert_source(entry)
    return await get_config_async()


async def remove_backend(backend_id: str) -> dict[str, Any]:
    """旧名 shim：同 :func:`remove_source`，返回旧形态配置。"""
    await remove_source(backend_id)
    return await get_config_async()


def get_zone_binding(zone: str) -> tuple[str, tuple[str, ...]]:
    """zone 绑定的 ``(primary, mirrors)``（同步读版，旧注册表/镜像 worker shim）。

    由模块矩阵投影：zone 归属模块的多数非 official 绑定为主源，镜像位取主源
    条目的 ``mirror`` 字段。全 official 返回 ``("github", ())``。
    """
    if zone not in ZONE_ALL:
        raise StorageError(f"unknown zone: {zone}")
    binding = _cfg_sync()["zones"].get(zone) or "github"
    tokens = _split_zone(binding)
    return (tokens[0] if tokens else "github"), tuple(tokens[1:])


async def get_zone_binding_async(zone: str) -> tuple[str, tuple[str, ...]]:
    if zone not in ZONE_ALL:
        raise StorageError(f"unknown zone: {zone}")
    binding = (await _cfg_async())["zones"].get(zone) or "github"
    tokens = _split_zone(binding)
    return (tokens[0] if tokens else "github"), tuple(tokens[1:])


async def set_zone(zone: str, backend_id: str) -> dict[str, Any]:
    """旧名 shim：zone 绑定写模块矩阵。

    ``"a,b"`` 语义 = 该 zone 所有模块绑 a、a 的 mirror 字段写 b（镜像仍按源条目
    存放，与源模型一致）。空串 = 全部回落 official。
    """
    if zone not in ZONE_ALL:
        raise StorageError(f"unknown zone: {zone}")
    tokens = _split_zone(backend_id) or ["github"]
    primary = _canon_source(tokens[0])
    mirrors = [_canon_source(t) for t in tokens[1:]]

    def _apply(cfg: dict[str, Any]) -> None:
        ids = {e["id"] for e in cfg["sources"]}
        if primary != _OFFICIAL_ID and primary not in ids:
            raise StorageError(f"unknown storage backend: {primary}")
        for mirror_id in mirrors:
            if mirror_id != _OFFICIAL_ID and mirror_id not in ids:
                raise StorageError(f"unknown storage backend: {mirror_id}")
        for module in _ZONE_MODULE_GROUPS[zone]:
            cfg["modules"][module] = primary
        if primary != _OFFICIAL_ID and mirrors:
            for entry in cfg["sources"]:
                if entry["id"] == primary:
                    entry["mirror"] = ",".join(m for m in mirrors if m != primary)

    await _mutate(_apply)
    return await get_config_async()