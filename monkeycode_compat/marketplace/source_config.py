"""市场仓库源配置（DB 主配置为真相源，env.ini 仅作首次部署兜底）。

市场仓库是 MCP / 插件 / Skill / 项目提示词 / 渠道模板 / 节点程序版本的**同一个**
GitHub 仓库。因此这里的一份配置同时决定：

- 市场展示与管理读哪个仓库（前端直读 raw，服务端写用 token）
- 渠道目录（``channel_catalog``）从哪个仓库同步、是否自动同步、多久同步一次
- 节点程序版本（``node-versions`` 模块）从哪个仓库的 Release 资产下载

存储位置与 ``node_server.github_config`` 同构：主配置 blob 的 ``marketplace`` key，
可在管理端「资源中心 → 配置」里改，改完热更新，不需要重启。

优先级：DB 主配置 > 环境变量 / ``env.ini [marketplace]`` > 内置默认。
内置默认仓库地址是 ``DEFAULT_REPO_URL``，因此全新部署不配任何东西也能看市场。
token 只保存在服务端，读接口一律只回 ``github_token_set`` 布尔，不回明文。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

DEFAULT_REPO_URL = "https://github.com/wuxin-gh/ai-lubricant-marketplace"
DEFAULT_BRANCH = "main"
DEFAULT_INDEX_NAME = "index.json"
DEFAULT_MODULES = "mcp,plugins,skills,channels,prompts,node-versions"
DEFAULT_SYNC_INTERVAL_MINUTES = 10

_CONFIG_KEY = "marketplace"

# 字符串项：DB 缺失时留空，由 marketplace.config 回落到 env/ini/内置默认。
_STRING_KEYS = ("repo_url", "github_branch", "github_token", "modules", "index_name", "proxy_id")


def _normalize(data: dict[str, Any] | None) -> dict[str, Any]:
    raw = data if isinstance(data, dict) else {}
    merged: dict[str, Any] = {key: str(raw.get(key, "") or "").strip() for key in _STRING_KEYS}
    auto_sync = raw.get("auto_sync_enabled", True)
    merged["auto_sync_enabled"] = auto_sync is not False
    try:
        interval = int(raw.get("sync_interval_minutes") or DEFAULT_SYNC_INTERVAL_MINUTES)
    except (TypeError, ValueError):
        interval = DEFAULT_SYNC_INTERVAL_MINUTES
    merged["sync_interval_minutes"] = max(1, min(1440, interval))
    return merged


def _read_config_blob() -> dict[str, Any]:
    """同步读主配置；配置层不可用时当作空（回落 env/ini）。"""
    try:
        from config import CONFIG_STORE

        data = CONFIG_STORE.read_main()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def _read_config_blob_async() -> dict[str, Any]:
    try:
        from config import CONFIG_STORE

        if hasattr(CONFIG_STORE, "read_main_async"):
            data = await CONFIG_STORE.read_main_async()
        else:
            data = CONFIG_STORE.read_main()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def get_source_config() -> dict[str, Any]:
    """DB 里保存的市场源配置（未配的字符串项为空串，由调用方回落）。"""
    return _normalize(_read_config_blob().get(_CONFIG_KEY))


async def get_source_config_async() -> dict[str, Any]:
    blob = await _read_config_blob_async()
    return _normalize(blob.get(_CONFIG_KEY))


async def update_source_config(patch: dict[str, Any]) -> dict[str, Any]:
    """按字段合并保存。``github_token`` 传空串表示不修改，传 ``null`` 表示清除。

    这样管理端表单可以不回显明文 token 也能保存其它字段：留空即保持原值。
    """
    current = await get_source_config_async()
    merged = deepcopy(current)
    for key in _STRING_KEYS:
        if key not in patch:
            continue
        value = patch.get(key)
        if key == "github_token":
            if value is None:
                merged[key] = ""
            elif str(value).strip():
                merged[key] = str(value).strip()
            # 空串 = 留空不改，保持原 token
            continue
        merged[key] = str(value or "").strip()
    if "auto_sync_enabled" in patch:
        merged["auto_sync_enabled"] = patch.get("auto_sync_enabled") is not False
    if "sync_interval_minutes" in patch:
        try:
            interval = int(patch.get("sync_interval_minutes") or DEFAULT_SYNC_INTERVAL_MINUTES)
        except (TypeError, ValueError):
            interval = DEFAULT_SYNC_INTERVAL_MINUTES
        merged["sync_interval_minutes"] = max(1, min(1440, interval))

    blob = await _read_config_blob_async()
    blob[_CONFIG_KEY] = merged

    from config import CONFIG_STORE

    if hasattr(CONFIG_STORE, "write_main_async"):
        await CONFIG_STORE.write_main_async(blob)
    else:
        CONFIG_STORE.write_main(blob)
    return merged


def public_view(source: dict[str, Any], resolved: dict[str, Any]) -> dict[str, Any]:
    """管理端读接口形态：DB 原值 + 已生效值，token 只给「是否已配」。"""
    return {
        "repo_url": source.get("repo_url") or "",
        "github_branch": source.get("github_branch") or "",
        "modules": source.get("modules") or "",
        "index_name": source.get("index_name") or "",
        "proxy_id": source.get("proxy_id") or "",
        "auto_sync_enabled": bool(source.get("auto_sync_enabled", True)),
        "sync_interval_minutes": int(source.get("sync_interval_minutes") or DEFAULT_SYNC_INTERVAL_MINUTES),
        "github_token_set": bool(source.get("github_token")),
        "default_repo_url": DEFAULT_REPO_URL,
        "effective": resolved,
    }
