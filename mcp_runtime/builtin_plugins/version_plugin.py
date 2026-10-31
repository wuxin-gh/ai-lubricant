"""内置 MCP 服务「version」—— 平台版本容器域投影（白名单版）。

平台版本容器 ``mc_version``（D8）是「发布切片」：项目 → 版本 →
（WorkTask + agent 会话 + 测试资产(桥接) + kb 文档）。**与测试域版本
``mc_test_project_version``（project.version.*）是两回事**——本表是平台级
唯一版本实体，覆盖纯编程/agent 项目；测试资产经 ``test_version_id`` 桥接进来。

版本域是干净的小域：7 个方法全是 agent 动词，没有 UI 杂物（无目录树/导入任务/
来源跟踪/审计 diff）。``link_doc`` 是 wiki 方向的桥——kb 文档挂到版本切片
（kind=requirement/design/other），需求进 wiki 后这条边就是 wiki↔版本的关联。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。版本域 7 个全是动词，全留。
_ALLOW = frozenset({
    "version.list",
    "version.get",
    "version.collect",
    "version.create",
    "version.update",
    "version.default_for_project",
    "version.link_doc",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("version.",), allow=_ALLOW)
