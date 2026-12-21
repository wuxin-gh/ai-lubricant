"""内置 MCP 服务「provider」—— 渠道（供应商）管理域投影（白名单版）。

工具全部来自渠道域注册表（`platform_service_plugin.project_domain`）。
身份口径：**全部仅管理身份**（平台级 principal / 平台 Agent / 管理员用户）；
渠道是网关全局配置（账号凭据/选路/计费），用户身份的渠道自助操作走网页。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: 渠道管理动词白名单（方法全名）。
_ALLOW = frozenset({
    "provider.list",
    "provider.get",
    "provider.models",
    "provider.create",
    "provider.update",
    "provider.delete",
    "provider.refresh_models",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("provider.",), allow=_ALLOW)
