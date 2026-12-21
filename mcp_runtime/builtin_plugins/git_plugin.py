"""内置 MCP 服务「git」—— git 绑定域投影（白名单版）。

工具全部来自测试域注册表（`platform_service_plugin.project_domain`）。
白名单口径：成员 agent 只需要「查自己绑定」这一个动词——绑定的增删改是
网页里的配置操作（routes_environment / agent_git 链路），不进 MCP 面。

``git.repos`` 是身份安全方法：服务端从调用方 token 解析 agent_id（见
``user_platform.git_methods._resolve_caller_agent_id``），不接受参数指定别的
agent；返回打码地址 + 状态 + 注册表简介，永不带凭据。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名）。
_ALLOW = frozenset({
    "git.repos",
    "git.set_repo_description",
})


def register(reg: PluginRegistrar) -> None:
    project_domain(reg, ("git.",), allow=_ALLOW)
