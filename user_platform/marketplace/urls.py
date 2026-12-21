"""市场 raw URL 的平台渲染（github / gitee）。

生产侧（写）永远是 GitHub；Gitee 只作为只读镜像，靠 git fetch 同步把仓库内容
原生带走。消费侧的 raw 读取与资产下载则按部署配置的平台渲染绝对 URL：

- github → ``https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}``
- gitee → ``https://gitee.com/{owner}/{repo}/raw/{branch}/{path}``

资产 manifest 里存的 ``repo_path`` 是仓库相对路径（存储真相）；这里负责把它
按消费侧平台渲染成 ``download_url``。旧资产只有绝对 ``download_url``（GitHub
Release 直链）没有 repo_path，渲染时原样回退，双口径并存兼容存量。
"""
from __future__ import annotations

from urllib.parse import quote

PLATFORMS = ("github", "gitee")


def raw_url(platform: str, owner: str, repo: str, branch: str, path: str) -> str:
    """按平台渲染 raw 直链。未知平台按 github 处理。"""
    branch = branch or "main"
    quoted_path = quote(path.lstrip("/"), safe="/")
    if platform == "gitee":
        return (
            f"https://gitee.com/{quote(owner, safe='')}/{quote(repo, safe='')}"
            f"/raw/{quote(branch, safe='')}/{quoted_path}"
        )
    return (
        f"https://raw.githubusercontent.com/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/{quote(branch, safe='')}/{quoted_path}"
    )


def repo_web_url(platform: str, owner: str, repo: str) -> str:
    """仓库网页地址（前端展示/跳转用）。未知平台按 github 处理。"""
    if platform == "gitee":
        return f"https://gitee.com/{quote(owner, safe='')}/{quote(repo, safe='')}"
    return f"https://github.com/{quote(owner, safe='')}/{quote(repo, safe='')}"


def consumer_raw_url(path: str) -> str:
    """消费侧 raw 直链：owner/repo/branch/platform 全部来自 ``consumer_settings``。

    **deprecated**：消费读侧已切统一源模型（模块→源矩阵，见
    ``storage.module_storage`` / ``consumer_cache._fetch_raw``），本函数不再被
    消费链路使用；仅存量脚本/工具可能调用。坐标字段
    ``consumer_repo_url``/``consumer_platform`` 一并废弃（存储保留，读不再使用）。
    """
    from . import config as mp_config

    c = mp_config.consumer_settings
    return raw_url(c.platform, c.github_owner, c.github_repo, c.github_branch, path)


def render_asset_download_url(asset: dict, settings=None) -> str:
    """把 asset 的 ``repo_path`` 按消费侧平台渲染成绝对下载地址。

    没有仓库相对路径的旧资产（GitHub Release 直链时代）原样回退
    ``download_url``。settings 可显式传入（测试用），默认读 consumer_settings。
    """
    repo_path = str((asset or {}).get("repo_path") or "").strip()
    if not repo_path:
        return str((asset or {}).get("download_url") or "")
    if settings is not None:
        return raw_url(
            settings.platform, settings.github_owner, settings.github_repo,
            settings.github_branch, repo_path,
        )
    return consumer_raw_url(repo_path)


def normalize_release_assets(data: dict) -> dict:
    """就地（深改前需先拷贝）把 release payload 里每条 asset 渲染 download_url。

    在 catalog 摄取点调用：拉到/收到 version.json 后、validate 之前执行，让
    校验看到的 asset 永远带合法 HTTPS download_url，落库快照里的 download_url
    也永远是渲染好的绝对 URL —— 下游 select/coverage/安装脚本/升级帧零改动。
    无 repo_path 的旧资产保留原 download_url（可能为空，交给校验器报错）。
    """
    for asset in (data.get("assets") or []):
        if isinstance(asset, dict) and str(asset.get("repo_path") or "").strip():
            asset["download_url"] = render_asset_download_url(asset)
    return data


# ── 非 github 后端（control zone）资产寻址：平台中转 URL ────────────────────────
# 二进制落在 s3 / webdav / local 等后端时，asset 记 ``storage_backend``（backend_id）
# + ``zone`` + ``storage_key``（zone 内相对 key）三字段；消费地址恒为服务端中转
# /api/v1/public/storage/{backend_id}/{zone}/{key}（内部 302 直链优先 + 回落流中转，
# 见 storage_relay）。``storage_key`` 的存储真相归后端（跟 repo_path 之于 git 仓同位）。

STORAGE_RELAY_PREFIX = "/api/v1/public/storage"


def storage_public_base() -> str:
    """中转地址的绝对基址：**DB 热配置（管理端「存储源」页保存即生效）→ 平台
    既有网关 env → 空串（相对路径，消费端按请求 origin 拼接）**。

    绝大多数部署不需要任何配置：有请求上下文走 request.base_url，后台任务走
    网关 env 或回环自拼。DB 的 public_base 只在「想把市场下载面指到独立域名」
    时才需要填。
    """
    try:
        from .storage_config import get_public_base

        db_base = get_public_base()
        if db_base:
            return db_base
    except Exception:  # noqa: BLE001 - 配置层不可用回落 env
        pass
    import os

    for name in ("AI_LUBRICANT_GATEWAY_PUBLIC_URL",):
        raw = os.getenv(name)
        if raw and raw.strip():
            return raw.strip().rstrip("/")
    return ""


def storage_relay_url(backend_id: str, zone: str, key: str, base: str = "") -> str:
    """按中转约定渲染绝对（base 给定）或相对（base 空串）平台地址。"""
    from urllib.parse import quote

    quoted_key = quote(key.lstrip("/"), safe="/")
    return f"{base}{STORAGE_RELAY_PREFIX}/{quote(backend_id, safe='')}/{quote(zone, safe='')}/{quoted_key}"


def render_storage_asset_url(asset: dict) -> str:
    """带 ``storage_backend``+``storage_key`` 的 asset → 中转地址；否则空串。

    直链取舍不在这里：``browser_download_url`` 非空（后端 public_base 直链）时
    routes 直接用它，不进本函数。
    """
    backend_id = str((asset or {}).get("storage_backend") or "").strip()
    key = str((asset or {}).get("storage_key") or "").strip()
    zone = str((asset or {}).get("zone") or "").strip() or "control"
    if not backend_id or not key:
        return ""
    return storage_relay_url(backend_id, zone, key, base=storage_public_base())


def absolute_download_url(asset: dict, base: str = "") -> str:
    """asset 的下载地址绝对化，供消费端（远程节点 / 安装脚本 / 服务端下载）直接引用。

    只有「相对 storage relay 路径」（以 ``STORAGE_RELAY_PREFIX`` 开头、无 scheme）才
    需要补 origin，其余（github 完整 https 直链 / webdav/s3 public_base 直链）原样
    返回——github 资产逐字节不变。

    origin 自动推导，**零配置**：

    - ``base``（请求上下文传入，如 ``str(request.base_url)``——管理员从哪个
      地址访问平台，节点/App 就从哪个地址下载，与安装脚本同口径）；
    - ``base`` 为空（无请求上下文，如后台定时任务）回落
      ``AI_LUBRICANT_GATEWAY_PUBLIC_URL``（平台既有 env，多数部署已配）；
    - 都没有 → 保持相对路径：服务端自身回环下载（node_release_sync 的
      ``_absolute_url`` 已改走 request base / 回环自拼）与同源浏览器都能用，
      只有「远程节点 + 无网关 env」的组合需要显式网关 env——那是平台既有的
      节点连通前提，不是本抽象新增的配置。
    ``MARKETPLACE_STORAGE_PUBLIC_URL`` 仅作覆盖项保留（特殊部署把存储面挂到
    独立域名时才需要），不再是必须项。

    ``download_url`` 为空但带 ``storage_backend``+``storage_key`` 的存量 asset
    （旧落库形态）也一并兜底：按中转约定渲染。
    """
    url = str((asset or {}).get("download_url") or "").strip()
    if not url:
        rendered = render_storage_asset_url(asset)
        url = rendered  # 可能仍为空（非中转资产），交给调用方
    if not url or not url.startswith(STORAGE_RELAY_PREFIX):
        return url
    origin = (base or storage_public_base()).rstrip("/")
    return f"{origin}{url}" if origin else url
