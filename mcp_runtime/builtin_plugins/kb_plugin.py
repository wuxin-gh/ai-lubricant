"""内置 MCP 服务「kb」—— wiki（知识库）域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：agent 只检索、读页、写页、触发 AI 属性生成；发布/下架/版本快照/
溯源复核/分块列表/配置是人的操作，不进 MCP 面。（容器 kb.list/get 与目录
kb.folder.* 已随 wiki 重做退役；agent 用 project_id 定位，不需要「选库」。）
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "kb.search",
    "kb.doc.get",
    "kb.doc.create",
    "kb.doc.update",
    "kb.doc.enrich",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("kb.",), allow=_ALLOW)
