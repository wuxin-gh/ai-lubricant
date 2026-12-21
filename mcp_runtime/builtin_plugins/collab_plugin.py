"""内置 MCP 服务「collab」—— 任务协作域投影（白名单版）。

工具全部来自平台域注册表（`platform_service_plugin.project_domain`）。
白名单口径：只暴露任务评论读写——这是交付小队的派活/汇报主通道
（@mention 语法见 ``models_collab.parse_mentions``）。产物登记/订阅管理/
关系维护是前端操作，不进 MCP 面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "collab.comment.add",
    "collab.comment.list",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("collab.",), allow=_ALLOW)