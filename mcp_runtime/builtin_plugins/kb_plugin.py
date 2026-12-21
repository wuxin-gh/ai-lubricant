"""内置 MCP 服务「kb」—— wiki（知识库）域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：agent 只检索、分页列页、读页、写页、触发 AI 属性生成；发布/下架/
版本快照/溯源复核/分块列表/配置是人的操作，不进 MCP 面。（容器 kb.list/get 与
目录 kb.folder.* 已随 wiki 重做退役；agent 用 project_id 定位，不需要「选库」。）

检索纪律（2026-11-19，agent 消费 wiki 需求池的唯一姿势）：
  kb.search（模块说明页/大纲）→ kb.doc.list（module_id 子树 + limit/offset 翻页，
  默认 50 条/页，投影纯元数据无正文）→ kb.doc.get（单页正文）。
kb.workspace / kb.doc.list_nav（全量导航投影）是前端页面用的，不进 agent 面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "kb.search",       # 元数据检索（模块说明页/需求页大纲入口，正文不进）
    "kb.doc.list",     # 按模块/版本/doc_kind 分页列页（需求池翻页的唯一正路）
    "kb.doc.get",      # 单页正文
    "kb.doc.create",
    "kb.doc.update",
    "kb.doc.enrich",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("kb.",), allow=_ALLOW)
