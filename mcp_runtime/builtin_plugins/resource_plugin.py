"""内置 MCP 服务「resource」—— 统一资源池域投影（白名单版）。

工具全部来自资源域注册表（`platform_service_plugin.project_domain`）。
身份口径：团队归属（调用者可见的引用 = 团队共享 + 本人个人；管理员全量）；
写入动作（安装/发布/撤销/删除）带归属校验（见 user_platform.resource_methods）。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: 资源池动词白名单（方法全名）。
_ALLOW = frozenset({
    "resource.search",
    "resource.get",
    "resource.list",
    "resource.install",
    "resource.publish",
    "resource.unpublish",
    "resource.delete",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("resource.",), allow=_ALLOW)
