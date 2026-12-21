"""内置 MCP 服务「proxy」—— 出站代理配置域投影（白名单版）。

工具全部来自代理域注册表（`platform_service_plugin.project_domain`）。
身份口径：**全部仅管理身份**；代理池是网关全局出站配置，列表统一遮蔽
password。写后热更新代理池并广播跨实例事件。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: 代理配置动词白名单（方法全名）。
_ALLOW = frozenset({
    "proxy.list",
    "proxy.upsert",
    "proxy.delete",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("proxy.",), allow=_ALLOW)
