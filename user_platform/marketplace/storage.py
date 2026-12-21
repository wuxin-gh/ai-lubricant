"""市场存储抽象（P0）：Zone 划分 + MarketStorage / ReleaseBackend 接口 + zone 注册表。

设计文档 ``docs/marketplace-storage-abstraction.md``。P0 只引入接口与注册表，
所有 zone 默认绑定内置 github 后端——调用点全部改走注册表，但行为零变化；
P1 起逐个补非 GitHub 后端（local / webdav / s3），P2 补网盘类（pan123 / pan189 /
aliyundrive），届时 zone 绑定配置才真正可改。

两类后端接口对应两种存储形态：

- :class:`MarketStorage` —— 仓库文件型存储：市场 JSON 元数据（index / item /
  release manifest / version.json / marker）与入仓内容资产。键即 zone 内相对
  路径（与现有仓库路径约定一致）。github 实现委托 :mod:`.github` Contents API。
- :class:`ReleaseBackend` —— 控制程序二进制存储：node / mobile / device-control /
  server 四类发行物。github 实现委托 :mod:`.github` Releases API（独立发行仓）。

Zone 划分（默认 key 布局 = 现有仓库路径，P0 行为零变化的根基）：

- ``meta`` —— ``modules/<module>/index.json``、``modules/<module>/items/<id>.json``、
  ``<kind>-releases/<version>/manifest.json``、``<kind>-releases/version.json``、
  ``marketplace.json``
- ``mcp-skill`` —— MCP / 插件 / Skill 包体（当前与 meta 同仓入仓，路径即仓库路径）
- ``control`` —— 二进制发行物，github 后端落在各 kind 独立发行仓的 Release
  （tag ``<kind>-v<version>``），不占 meta 仓库路径

出站代理、凭据、超时、读缓存全部沿用被委托模块的现有口径，本模块不做任何
网络行为；错误统一 :class:`StorageError`，信息绝不含凭据。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .release_repos import ReleaseRepoSettings

# ── zone 常量 ─────────────────────────────────────────────────────────────────

ZONE_META = "meta"
ZONE_MCP_SKILL = "mcp-skill"
ZONE_CONTROL = "control"
ZONE_ALL = (ZONE_META, ZONE_MCP_SKILL, ZONE_CONTROL)

# control zone 的四类发行物（与 release_repos 的四个 loader、routes 四条上传线对齐）。
CONTROL_KINDS = ("node", "mobile", "device-control", "server")

# 市场模块（统一源模型的绑定单位）。R1 的 storage_config.MODULES 存在时以它为准；
# 这里的内置清单是同口径兜底（R1 未落地/配置层不可用时也能路由）。
MODULES_FALLBACK = (
    "mcp", "plugins", "skills", "channels", "prompts",
    "node-versions", "mobile-versions", "device-control-versions", "server-versions",
)
RELEASE_MODULES_FALLBACK = (
    "node-versions", "mobile-versions", "device-control-versions", "server-versions",
)
# release 模块 → control kind（发行物后端按 kind 区分上传 target/tag/展示名）。
RELEASE_MODULE_KIND = {
    "node-versions": "node",
    "mobile-versions": "mobile",
    "device-control-versions": "device-control",
    "server-versions": "server",
}
# zone 的「代表模块」：旧 zone shim 与镜像语义按它映射到统一源模型。
_ZONE_REPRESENTATIVE_MODULE = {
    ZONE_META: "mcp",
    ZONE_MCP_SKILL: "mcp",
    ZONE_CONTROL: "node-versions",
}

# 内置源的合法别名（official 是统一源模型里的缺省 id；github 是旧口径）。
BUILTIN_SOURCES = ("", "official", "github")

# 主配置 blob 里的 zone 绑定 key（与 source_config 的 "marketplace" 同表同口径）。
_CONFIG_KEY = "marketplace_storage"


class StorageError(Exception):
    """存储后端操作失败。信息只含操作与坐标，绝不含凭据（与 GitClientError 同口径）。"""


# ── 仓库文件型存储（meta / mcp-skill zone）────────────────────────────────────


class MarketStorage(ABC):
    """仓库文件型存储接口。键为 zone 内相对路径（正斜杠、UTF-8）。

    语义与 :class:`.github.MarketplaceGitHub` 对齐：``read_json`` 404 抛
    ``StorageError``（调用方决定是否当空）；``write_*`` 幂等覆盖；``delete_file``
    文件不存在返回 False。
    """

    @abstractmethod
    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        """读 JSON，返回 ``(data, sha)``。缺失抛 StorageError。"""

    @abstractmethod
    async def read_json_or_none(
        self, path: str, *, use_cache: bool = True
    ) -> tuple[Any, str] | None:
        """读 JSON；文件不存在返回 None，其余错误照抛。"""

    @abstractmethod
    async def write_json(self, path: str, data: Any, message: str) -> None:
        """带审计消息写入/覆盖 JSON 文件。"""

    @abstractmethod
    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        """带审计消息写入/覆盖二进制文件（入仓内容资产）。"""

    @abstractmethod
    async def delete_file(self, path: str, message: str) -> bool:
        """删除文件；不存在返回 False，成功返回 True。"""

    async def resolve_direct_url(self, key: str) -> str | None:
        """实时解析短时效直链（网盘类后端覆写）。

        网盘直链要调 OpenAPI 现场换短时效签名 URL（区别于 public_base 静态拼接
        的 ``direct_url``）。实现约定：**解析失败恒返回 None，绝不抛**——调用方
        （中转端点）把 None 当「无直链」回落流中转，500 不该由直链解析引发。
        默认 None = 无此能力，回落 ``direct_url`` / 中转。
        """
        return None


class GitHubContentsStorage(MarketStorage):
    """github 后端（meta / mcp-skill）：委托 ``MarketplaceGitHub`` Contents API。

    客户端按需惰性构造（首次调用时才 import/实例化），保证测试对
    ``marketplace.github`` 的 monkeypatch 与配置热更新都按调用时点生效。
    """

    def __init__(self, settings: Any = None) -> None:
        self._settings = settings
        self._client: Any = None

    def _impl(self) -> Any:
        if self._client is None:
            from . import config as mp_config
            from .github import MarketplaceGitHub

            self._client = MarketplaceGitHub(self._settings or mp_config.settings)
        return self._client

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        return await self._impl().read_json(path, use_cache=use_cache)

    async def read_json_or_none(
        self, path: str, *, use_cache: bool = True
    ) -> tuple[Any, str] | None:
        return await self._impl().read_json_or_none(path, use_cache=use_cache)

    async def write_json(self, path: str, data: Any, message: str) -> None:
        await self._impl().write_json(path, data, message)

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        await self._impl().write_bytes(path, data, message)

    async def delete_file(self, path: str, message: str) -> bool:
        return await self._impl().delete_file(path, message)


# ── 控制程序二进制存储（control zone）────────────────────────────────────────


class ReleaseBackend(ABC):
    """控制 zone 发行物后端接口。

    契约（P1 起各后端一致遵守，调用方零改动）：

    - ``release_info``：至少含 ``upload_url``（上传会话地址，直链型后端可为空串，
      由 ``upload_asset`` 自行处理）与 ``html_url``。
    - ``upload_asset`` 返回 asset dict：至少 ``browser_download_url``（直链）、
      ``size``（字节）、``name``（文件名）——manifest asset 的 ``download_url``
      即取 ``browser_download_url``。
    - ``settings``：后端坐标与凭据（:class:`ReleaseRepoSettings`），供调用方
      判断 ``enabled`` 与拼错误文案。
    - ``backend_id``：配置条目 id（github 恒为内置 ``"github"``）；asset 落库时
      记 ``storage_backend`` 即取此值，中转路由按它解析后端。
    """

    settings: ReleaseRepoSettings
    backend_id: str = "github"

    @property
    @abstractmethod
    def enabled(self) -> bool:
        """是否可写入（坐标与凭据齐备）。"""

    @abstractmethod
    def release_tag(self, version: str) -> str:
        """该 kind 的 Release tag（github 形态 ``<kind>-v<version>``）。"""

    @abstractmethod
    def release_name(self, version: str) -> str:
        """该 kind 的 Release 展示名（中文，与现行为一致）。"""

    @abstractmethod
    async def get_release_by_tag(self, tag: str) -> dict | None:
        """按 tag 取 release_info；不存在返回 None。"""

    @abstractmethod
    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        """创建 Release，返回 release_info。tag 已存在由调用方先查重。"""

    @abstractmethod
    async def upload_asset(
        self,
        release_info: dict,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict:
        """上传单个资产到 release，返回 asset dict（含直链与大小）。"""

    async def ensure_release(
        self, version: str, body: str, prerelease: bool
    ) -> dict:
        """已存在则复用（补传/重试语义），否则创建。调用方的唯一入口。"""
        tag = self.release_tag(version)
        return await self.get_release_by_tag(tag) or await self.create_release(
            tag=tag, name=self.release_name(version), body=body, prerelease=prerelease
        )


class GitHubReleaseBackend(ReleaseBackend):
    """github 后端（control zone）：独立发行仓的 GitHub Releases。

    全部委托 :mod:`.github` 的模块级函数（调用时点晚绑定），仓库坐标来自
    :mod:`.release_repos` 对应 kind 的 loader——与四条上传线的现行为完全一致。
    """

    _LOADERS = {
        "node": "load_node_release_repo",
        "mobile": "load_mobile_release_repo",
        "device-control": "load_device_control_release_repo",
        "server": "load_server_release_repo",
    }
    _TAG_PREFIX = {
        "node": "node-v",
        "mobile": "mobile-v",
        "device-control": "device-control-v",
        "server": "server-v",
    }
    _RELEASE_NAMES = {
        "node": "节点程序套件 v{version}",
        "mobile": "移动控制端 v{version}",
        "device-control": "设备控制 App v{version}",
        "server": "服务端升级包 {version}",
    }

    def __init__(self, kind: str, settings: ReleaseRepoSettings | None = None) -> None:
        if kind not in CONTROL_KINDS:
            raise StorageError(f"unknown control kind: {kind}")
        self.kind = kind
        self._settings = settings

    @property
    def settings(self) -> ReleaseRepoSettings:
        if self._settings is None:
            from . import release_repos

            self._settings = getattr(release_repos, self._LOADERS[self.kind])()
        return self._settings

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    def release_tag(self, version: str) -> str:
        return f"{self._TAG_PREFIX[self.kind]}{version}"

    def release_name(self, version: str) -> str:
        return self._RELEASE_NAMES[self.kind].format(version=version)

    async def get_release_by_tag(self, tag: str) -> dict | None:
        from . import github as mp_github

        s = self.settings
        return await mp_github.get_release_by_tag(
            s.github_owner, s.github_repo, s.github_token, tag,
        )

    async def create_release(
        self, tag: str, name: str, body: str, draft: bool = False, prerelease: bool = False
    ) -> dict:
        from . import github as mp_github

        s = self.settings
        return await mp_github.create_release(
            owner=s.github_owner, repo=s.github_repo, token=s.github_token,
            tag=tag, name=name, body=body, draft=draft, prerelease=prerelease,
        )

    async def upload_asset(
        self,
        release_info: dict,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream",
    ) -> dict:
        from . import github as mp_github

        s = self.settings
        return await mp_github.upload_release_asset(
            upload_url=release_info["upload_url"],
            token=s.github_token,
            filename=filename,
            content=content,
            content_type=content_type,
        )


# ── 自定义 GitHub 仓库源（type="github"，坐标/凭据来自源条目而非全局 settings）──


class GitHubRepoStorage(GitHubContentsStorage):
    """自定义 GitHub 仓库源（仓库文件型）：owner/repo/token/branch 来自源条目。

    与内置 ``official`` 源的区别只在坐标来源：内置源用 ``mp_config.settings``
    （.env），自定义源用条目字段（DB blob，凭据服务端保存）。读取语义完全复用
    ``MarketplaceGitHub``（Contents API 读缓存、404 语义、代理口径都一致）。
    """

    def __init__(self, entry: dict[str, Any]) -> None:
        from types import SimpleNamespace

        settings = SimpleNamespace(
            github_owner=str(entry.get("github_owner") or "").strip(),
            github_repo=str(entry.get("github_repo") or "").strip(),
            github_token=str(entry.get("github_token") or "").strip(),
            github_branch=str(entry.get("github_branch") or "").strip() or "main",
            proxy_id=str(entry.get("proxy_id") or "").strip(),
        )
        super().__init__(settings=settings)
        self.entry = entry


class GitHubRepoReleaseBackend(GitHubReleaseBackend):
    """自定义 GitHub 仓库源（控制二进制型）：坐标/凭据来自源条目。

    Release tag / 展示名沿用 :class:`GitHubReleaseBackend` 的 kind 映射（各 kind
    的 tag 前缀是市场协议的一部分，不随源变化）。
    """

    def __init__(self, kind: str, entry: dict[str, Any]) -> None:
        super().__init__(kind)
        self.entry = entry or {}

    @property
    def settings(self) -> ReleaseRepoSettings:
        if self._settings is None:
            owner = str(self.entry.get("github_owner") or "").strip()
            repo = str(self.entry.get("github_repo") or "").strip()
            token = str(self.entry.get("github_token") or "").strip()
            self._settings = ReleaseRepoSettings(
                repo_url=f"https://github.com/{owner}/{repo}" if owner and repo else "",
                github_owner=owner,
                github_repo=repo,
                github_token=token,
            )
        return self._settings


# ── zone 注册表（P1：zones 绑 backend_id，github 默认，非 github 按 type 实例化）──


def _legacy_zone_binding(zone: str) -> str:
    """旧模型（blob ``marketplace_storage.zones``）的 zone 绑定读法。

    统一源模型（R1，``marketplace_sources``）落地后仅作兼容兜底；读不到按
    ``github``（= official）处理，与 P0 行为一致。
    """
    try:
        from config import CONFIG_STORE

        data = CONFIG_STORE.read_main()
    except Exception:  # noqa: BLE001 - 配置层不可用按未配置处理
        return "github"
    raw = (data if isinstance(data, dict) else {}).get(_CONFIG_KEY)
    zones = raw.get("zones") if isinstance(raw, dict) and isinstance(raw.get("zones"), dict) else {}
    binding = str((zones.get(zone) or "").strip()) if isinstance(zones, dict) else ""
    # 旧模型逗号绑定（主源,镜像）：zone shim 只取主源。
    return binding.split(",")[0].strip() or "github"


def _zone_binding(zone: str) -> str:
    """zone 当前主源（统一源模型：zone → 代表模块 → 模块绑定的源 id）。

    模块级函数：测试 monkeypatch 的打点（tests/test_marketplace_storage.py 的
    ``_patch_main_config`` 直接替换本函数），入口（meta_storage 等）仍经此解析。
    新模型下返回 ``"official"``；旧模型兼容期返回 ``"github"``（语义等价）。
    """
    if zone not in ZONE_ALL:
        raise StorageError(f"unknown zone: {zone}")
    from . import storage_config

    getter = getattr(storage_config, "get_module_source", None)
    if getter is not None:
        try:
            binding = str(getter(_ZONE_REPRESENTATIVE_MODULE[zone]) or "").strip()
            return binding or "official"
        except Exception:  # noqa: BLE001 - 新配置层不可用回落旧读法
            pass
    return _legacy_zone_binding(zone)


def _source_entry_sync(source_id: str) -> dict[str, Any] | None:
    """源 id → 配置条目（明文，仅服务端实例化用）。统一源模型优先，旧模型兜底。

    内置源（official/github/空）返回 None——由调用方按内置实现实例化。
    """
    if source_id in BUILTIN_SOURCES:
        return None
    from . import storage_config

    getter = getattr(storage_config, "get_source_config", None)
    if getter is not None:
        try:
            entry = getter(source_id)
        except Exception:  # noqa: BLE001 - 新配置层异常回落旧读法
            entry = None
        return entry if isinstance(entry, dict) else None
    # 旧模型兼容：blob marketplace_storage.backends。
    try:
        from config import CONFIG_STORE

        data = CONFIG_STORE.read_main()
    except Exception:  # noqa: BLE001 - 配置层不可用 = 条目必然找不到
        data = {}
    blob = data if isinstance(data, dict) else {}
    raw = blob.get(storage_config._CONFIG_KEY)  # noqa: SLF001 - 同包内协作模块
    cfg = storage_config._normalize(raw)  # noqa: SLF001 - 同包内协作模块
    for entry in cfg["backends"]:
        if entry["id"] == source_id:
            return entry
    return None


def _resolve_backend(backend_id: str) -> dict[str, Any] | None:
    """backend_id → 配置条目（明文形态，仅限服务端实例化后端用）。

    ``"github"``/``"official"`` 是内置源，返回 None（由入口自行实例化 GitHub* 类）；
    其余 id 必须存在，找不到显式抛 StorageError——绝不静默回落 official（误配
    悄悄写回官方源比报错危险）。
    """
    if backend_id in BUILTIN_SOURCES:
        return None
    entry = _source_entry_sync(backend_id)
    if entry is None:
        raise StorageError(f"storage backend not configured: {backend_id}")
    return entry


def _resolve_backend_sync(backend_id: str) -> dict[str, Any]:
    """``_resolve_backend`` 的同步版（注册表入口是同步函数）。走 :func:`_source_entry_sync`。"""
    if backend_id in BUILTIN_SOURCES:
        raise StorageError("internal: builtin backend handled by caller")
    entry = _source_entry_sync(backend_id)
    if entry is None:
        raise StorageError(f"storage backend not configured: {backend_id}")
    return entry


def _new_storage_for(entry: dict[str, Any]) -> MarketStorage:
    """按配置条目 type 实例化仓库文件型后端（meta / mcp-skill 用）。"""
    btype = str(entry.get("type") or "")
    if btype == "local":
        from .storage_local import LocalDirStorage

        return LocalDirStorage(entry)
    if btype == "webdav":
        from .storage_webdav import WebDavStorage

        return WebDavStorage(entry)
    if btype == "s3":
        from .storage_s3 import S3Storage

        return S3Storage(entry)
    if btype == "pan123":
        from .storage_pan123 import Pan123Storage

        return Pan123Storage(entry)
    if btype == "aliyundrive":
        from .storage_aliyundrive import AliyunDriveStorage

        return AliyunDriveStorage(entry)
    if btype == "pan189":
        from .storage_pan189 import Pan189Storage

        return Pan189Storage(entry)
    if btype == "github":
        # 自定义 GitHub 仓库源：坐标/凭据来自条目。
        return GitHubRepoStorage(entry)
    raise StorageError(f"storage backend not available: {entry.get('id') or btype or 'unknown'}")


def _new_release_for(kind: str, entry: dict[str, Any]) -> ReleaseBackend:
    """按配置条目 type 实例化控制二进制后端（control zone 用）。"""
    btype = str(entry.get("type") or "")
    backend: ReleaseBackend
    if btype == "local":
        from .storage_local import LocalDirReleaseBackend

        backend = LocalDirReleaseBackend(kind, entry)
    elif btype == "webdav":
        from .storage_webdav import WebDavReleaseBackend

        backend = WebDavReleaseBackend(kind, entry)
    elif btype == "s3":
        from .storage_s3 import S3ReleaseBackend

        backend = S3ReleaseBackend(kind, entry)
    elif btype == "pan123":
        from .storage_pan123 import Pan123ReleaseBackend

        backend = Pan123ReleaseBackend(kind, entry)
    elif btype == "aliyundrive":
        from .storage_aliyundrive import AliyunDriveReleaseBackend

        backend = AliyunDriveReleaseBackend(kind, entry)
    elif btype == "pan189":
        from .storage_pan189 import Pan189ReleaseBackend

        backend = Pan189ReleaseBackend(kind, entry)
    elif btype == "github":
        # 自定义 GitHub 仓库源：坐标/凭据来自条目。
        backend = GitHubRepoReleaseBackend(kind, entry)
    else:
        raise StorageError(f"storage backend not available: {entry.get('id') or btype or 'unknown'}")
    # backend_id 由注册表统一注入（后端类只管存储语义，不关心自己在配置里的 id）。
    backend.backend_id = str(entry.get("id") or "")
    return backend


def zone_backend(zone: str) -> str:
    """zone 当前生效的主源绑定（backend_id，管理端展示 / 诊断用）。"""
    if zone not in ZONE_ALL:
        raise StorageError(f"unknown zone: {zone}")
    return _zone_binding(zone)


def _builtin_entry(source_id: str) -> dict[str, Any] | None:
    """内置源在「被 UI 热配置覆盖」时返回官方源明文条目（走 GitHubRepoStorage 实例化）；
    否则返回 None——调用方回落 env 内置 GitHub* 类（零配置开箱）。"""
    if source_id not in BUILTIN_SOURCES:
        return _resolve_backend_sync(source_id)
    from . import storage_config

    try:
        if getattr(storage_config, "official_overridden", lambda: False)():
            return storage_config._official_plain()  # noqa: SLF001 - 同包协作
    except Exception:  # noqa: BLE001 - 配置层异常按未覆盖处理
        pass
    return None


def _storage_for_source(source_id: str) -> MarketStorage:
    entry = _builtin_entry(source_id)
    return _new_storage_for(entry) if entry is not None else GitHubContentsStorage()


def _release_for_source(source_id: str, kind: str) -> ReleaseBackend:
    entry = _builtin_entry(source_id)
    return _new_release_for(kind, entry) if entry is not None else GitHubReleaseBackend(kind)


def meta_storage() -> MarketStorage:
    """meta zone 主源（zone shim，行为兼容）。内置源被 UI 覆盖时按条目实例化，
    否则走 env 内置 GitHubContentsStorage（零配置开箱）。"""
    return _storage_for_source(_zone_binding(ZONE_META))


def content_storage() -> MarketStorage:
    """mcp-skill zone 主源（zone shim，行为兼容）。"""
    return _storage_for_source(_zone_binding(ZONE_MCP_SKILL))


def release_backend(kind: str) -> ReleaseBackend:
    """control zone 指定 kind 的发行后端（zone shim，行为兼容）。"""
    if kind not in CONTROL_KINDS:
        raise StorageError(f"unknown control kind: {kind}")
    return _release_for_source(_zone_binding(ZONE_CONTROL), kind)


# ── 统一源模型入口（按模块路由，读写共用，读严格不兜底）──────────────────────


def module_source_id(module: str) -> str:
    """模块绑定的源 id（缺省 official）。读 :func:`storage_config.get_module_source`
    （R1 实现）；不可用时按旧 zone 绑定兜底。"""
    from . import storage_config

    getter = getattr(storage_config, "get_module_source", None)
    if getter is not None:
        try:
            binding = str(getter(module) or "").strip()
            return binding or "official"
        except Exception:  # noqa: BLE001 - 新配置层不可用回落旧读法
            pass
    # 旧模型兜底：release 模块按 control zone，内容模块按 meta zone，mcp 按 mcp-skill。
    zone = ZONE_CONTROL if module in RELEASE_MODULE_KIND else (
        ZONE_MCP_SKILL if module == "mcp" else ZONE_META
    )
    return _legacy_zone_binding(zone)


def module_storage(module: str) -> MarketStorage:
    """模块的仓库文件型源（meta JSON / 内容包体同源）。

    - 绑 official（或未配）→ env 内置 GitHubContentsStorage（零配置）；UI 改过官方
      源坐标 → 按 DB 条目实例化 GitHubRepoStorage（保存即热生效，无需重启）。
    - 绑自定义源 → ``_new_storage_for`` 实例化。
    读严格：绑定的源读失败就是失败，不回落官方源（设计定稿）。
    """
    return _storage_for_source(module_source_id(module))


def module_release_backend(module: str) -> ReleaseBackend:
    """release 模块（node-versions / mobile-versions / device-control-versions /
    server-versions）的发行物后端。非 release 模块报 StorageError。"""
    kind = RELEASE_MODULE_KIND.get(module)
    if kind is None:
        raise StorageError(f"not a release module: {module}")
    return _release_for_source(module_source_id(module), kind)


# ── failover（读主源，失败自动试镜像源）────────────────────────────────────────


def _storage_from_binding(binding: str) -> MarketStorage:
    """源 id → 实例（内置 official/github 用内置实现，其余查注册表）。"""
    if binding in BUILTIN_SOURCES:
        return GitHubContentsStorage()
    entry = _resolve_backend_sync(binding)
    return _new_storage_for(entry)


def _zone_mirrors(zone: str) -> tuple[str, ...]:
    """zone 绑定的镜像源 id 列表（主源之外的）。同步读 blob，坏 id 剔除。"""
    from . import storage_config

    try:
        return storage_config.get_zone_binding(zone)[1]
    except StorageError:
        return ()


class FailoverStorage(MarketStorage):
    """读侧 failover 包装：按 (主源, 镜像…) 依次尝试读，写只打主源。

    - ``read_json``/``read_json_or_none``：主源先试，失败（StorageError 含
      ``HTTP 404`` 或网络类错误）依次试镜像；全部失败抛最后一次的 StorageError。
    - ``write_json``/``write_bytes``/``delete_file``：只打主源，不复制到镜像。
    """

    def __init__(self, backends: list[MarketStorage]) -> None:
        self._backends = backends

    async def _try_read(self, path: str, *, use_cache: bool) -> tuple[Any, str]:
        last: StorageError | None = None
        for backend in self._backends:
            try:
                return await backend.read_json(path, use_cache=use_cache)
            except StorageError as exc:
                last = exc
                # 主源 404/网络错才试镜像；继续下一源。
                continue
        if last is not None:
            raise last
        raise StorageError("failover: no backend configured")

    async def read_json(self, path: str, *, use_cache: bool = True) -> tuple[Any, str]:
        return await self._try_read(path, use_cache=use_cache)

    async def read_json_or_none(
        self, path: str, *, use_cache: bool = True
    ) -> tuple[Any, str] | None:
        """逐源尝试；任一源给出结果（含 404→None）即返回，网络类错误试下一源。

        语义：404 是「确认不存在」的有效答案，不必 failover；网络/其它错误才
        换镜像重试。全部源都 404 → None；全部报网络类错误 → 抛最后一次。
        """
        last: StorageError | None = None
        for backend in self._backends:
            try:
                return await backend.read_json_or_none(path, use_cache=use_cache)
            except StorageError as exc:
                last = exc
                continue
        if last is not None:
            raise last
        return None

    async def write_json(self, path: str, data: Any, message: str) -> None:
        await self._backends[0].write_json(path, data, message)

    async def write_bytes(self, path: str, data: bytes, message: str) -> None:
        await self._backends[0].write_bytes(path, data, message)

    async def delete_file(self, path: str, message: str) -> bool:
        return await self._backends[0].delete_file(path, message)


def meta_storage_failover() -> MarketStorage:
    """meta zone failover 读：主源 + 镜像源依次尝试。无镜像时退化为单主源。"""
    primary = meta_storage()
    mirrors = [_storage_from_binding(m) for m in _zone_mirrors(ZONE_META)]
    if not mirrors:
        return primary
    return FailoverStorage([primary, *mirrors])


def content_storage_failover() -> MarketStorage:
    """mcp-skill zone failover 读。语义同 ``meta_storage_failover``。"""
    primary = content_storage()
    mirrors = [_storage_from_binding(m) for m in _zone_mirrors(ZONE_MCP_SKILL)]
    if not mirrors:
        return primary
    return FailoverStorage([primary, *mirrors])
