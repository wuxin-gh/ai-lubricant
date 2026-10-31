"""内置 MCP 服务「memory」——平台记忆域投影（白名单版）。

工具全部来自记忆域注册表（`platform_service_plugin.project_domain`）。
白名单口径：agent 只提出（memory.propose，强制 evidence）、检索
（memory.search）、读常驻索引（memory.index）；预筛/终审/衰减/审计是人的
操作，不进 MCP 面（审核状态机见 models_memory.py 顶部注释）。

所有 agent 恒挂（内置 agent 运行时强制注入；节点编辑器在能力 tab 显示为
不可取消的已选项）——记忆是平台基础能力，不是可勾选的扩展。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "memory.propose",
    "memory.search",
    "memory.index",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("memory.",), allow=_ALLOW)
