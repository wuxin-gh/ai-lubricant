"""内置 MCP 服务「squad」—— 小队管理域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：agent 动词 + **小队管理 CRUD**（2026-11-20 扩面：团队配置操作
建队/改队/加减成员进 MCP 面，供队长/管理 Agent 自助编排）。delete 走
squad.update(enabled=false) 软禁用（平台无硬删除入口）。

``squad.assign_member``（及 ``squad.activity``）是**遗留/辅助路径**：正常派活走
@mention 评论或 ``worktask.create``；assign_member 与它们叠加使用会造成双唤醒。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。leader 落决策的 assign_member 也在内
#: （遗留兼容路径，见模块 docstring）。
_ALLOW = frozenset({
    "squad.list",
    "squad.get",
    "squad.create",
    "squad.update",
    "squad.add_member",
    "squad.remove_member",
    "squad.assign_to_squad",
    "squad.assign_member",
    "squad.activity",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("squad.",), allow=_ALLOW)
