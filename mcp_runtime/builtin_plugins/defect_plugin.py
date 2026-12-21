"""内置 MCP 服务「defect」—— 缺陷管理域投影（白名单版）。

方法面里缺陷域的前缀是 ``bug.*``（服务名叫 defect，方法叫 bug.*——禅道对齐的
历史命名）。工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：agent 提缺陷/改缺陷/流转/查询；enums（schema 已表达）、
available_actions（前端守卫表自算）、cycle_report（人的周报）、delete（高危低频）
不进 MCP 面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名，缺陷域在注册表里是 bug.* 前缀）。
_ALLOW = frozenset({
    "bug.create",
    "bug.update",
    "bug.transition",
    "bug.list",
    # 交付小队（2026-11-05）：分诊与根因是缺陷闭环的 agent 动词；
    # 根因门（evidence_chain 空拒写）在 service 层把关。
    "bug.triage",
    "bug.root_cause",
    "bug.available_actions",
    "bug.history",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("bug.",), allow=_ALLOW)
