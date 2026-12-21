"""内置 MCP 服务「model」—— 模型策略元数据域投影（白名单版）。

工具全部来自模型元数据域注册表（`platform_service_plugin.project_domain`）。
身份口径：**全部仅管理身份**；模型元数据是网关全局策略（渠道标签过滤、
压缩候选、能力位），写后自动刷新运行时元数据快照。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: 模型策略元数据动词白名单（方法全名）。
_ALLOW = frozenset({
    "model.metadata_list",
    "model.metadata_get",
    "model.metadata_upsert",
    "model.metadata_delete",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("model.",), allow=_ALLOW)
