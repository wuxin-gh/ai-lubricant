"""内置 MCP 服务「worktask」—— 编程任务域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：只暴露任务动词；allowed_transitions 是前端下拉框 helper
（task.get 返回里已带 allowed_transitions），不进 MCP 面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "worktask.create",
    "worktask.list",
    "worktask.get",
    "worktask.update",
    "worktask.transition",
    "worktask.dispatch",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("worktask.",), allow=_ALLOW)
