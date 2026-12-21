"""内置 MCP 服务「agent」—— 智能体管理域投影（白名单版）。

工具全部来自智能体域注册表（`platform_service_plugin.project_domain`）。
身份口径：平台身份全量；用户身份只见/只管自己名下的智能体（归属校验在
handler 内部，见 user_platform.agent_methods 模块 docstring）。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: 智能体管理动词白名单（方法全名）。
_ALLOW = frozenset({
    "agent.list",
    "agent.get",
    "agent.create",
    "agent.update",
    "agent.delete",
    "agent.toggle",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("agent.",), allow=_ALLOW)
