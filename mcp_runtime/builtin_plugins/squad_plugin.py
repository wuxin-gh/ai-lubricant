"""内置 MCP 服务「squad」—— 小队管理域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：只暴露 agent 干活需要的动词；建队/改队/加减成员是人在网页里的
配置操作，不进 MCP 面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。leader 落决策的 assign_member 也在内。
_ALLOW = frozenset({
    "squad.list",
    "squad.get",
    "squad.assign_to_squad",
    "squad.assign_member",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("squad.",), allow=_ALLOW)
