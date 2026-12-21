"""内置 MCP 服务「node」—— 节点/机器运行域投影（白名单版）。

工具全部来自节点域注册表（`platform_service_plugin.project_domain`）。
身份口径：read 类平台身份全量、用户身份只见自己名下；write/execute 类
（入驻/删除/审批策略）仅平台身份——收口给平台运维 Agent，不替代网页的
归属权体系（见 user_platform.node_methods 模块 docstring）。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: 平台运维 Agent 的动词白名单（方法全名）。
_ALLOW = frozenset({
    "node.list",
    "node.get",
    "node.list_terminals",
    "node.shell_approval_catalog",
    "node.shell_approval",
    "node.onboard",
    "node.approve",
    "node.delete",
    "node.upgrade",
    "node.upgrade_status",
    "node.editor_install",
    "node.editor_install_status",
    "node.exec",
    "node.shell_approval_set",
    "node.shell_approval_clear",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("node.",), allow=_ALLOW)
