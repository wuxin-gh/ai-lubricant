"""内置 MCP 服务「autopilot」—— 智能体自动化域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。

白名单口径：暴露 agent 能自服务的读/运行动词 —— 列/看/立即运行/查运行历史。
建改删自动化（决定「谁、何时、干什么」）是人的配置决策，不进 MCP 面（同
automation_plugin 对建图定义的口径）。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "autopilot.list",
    "autopilot.get",
    "autopilot.run_now",
    "autopilot.runs",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("autopilot.",), allow=_ALLOW)
