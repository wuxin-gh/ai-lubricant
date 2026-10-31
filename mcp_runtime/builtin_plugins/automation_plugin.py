"""内置 MCP 服务「automation」—— 自动化管理域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：只暴露 agent 的运行/观测动词；建改删自动化定义（能跑代码、写文件、
驱动浏览器的图）是人的操作且要审批；fire_event/schedulable_triggers 是 webhook/
调度器内部语义，不进 MCP 面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "automation.list",
    "automation.get",
    "automation.run",
    "automation.run_status",
    "automation.cancel",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("automation.",), allow=_ALLOW)
