"""AI 测试平台 · 能力面（design §17「对外唯一出口」）。

四个面里本包先落三个（AI 工作流 ``workflows/`` 待七角色模块后再接）：

* **工具方法** :mod:`.methods` —— 原子能力注册表（已实现的模块才注册）
* **MCP**      :mod:`.mcp`      —— 方法的 MCP 投影（纯 dict，不依赖 mcp 三方库）
* **接口**     :mod:`.api`      —— HTTP 路由骨架（**只建 APIRouter，不挂载**，
                                  集成方负责 ``app.include_router(surface.router)``）

agent 可插拔（design §6.2）：平台不绑定任何具体 agent，任何会说 MCP 的 agent
通过 :func:`.mcp.call_tool` 即可驱动测试域。

用法::

    from testing_platform.surface import call_method, list_tools
    tools = list_tools()                              # 能力发现
    out   = await call_tool("tool.list", {})          # MCP 语义（恒返回信封）
    val   = await call_method("script.validate", {...})  # 直调，异常抛穿
"""
from __future__ import annotations

from . import api, mcp, methods
from . import gen_methods  # noqa: F401 — 门①②/进度方法（testpoint.confirm/proposal.list/genrun.get）
from . import taskflow_methods  # noqa: F401 — 任务层 + 评论域（taskrun.* / comment.*，26 号文）
# 知识库维度（kb）：kb.* 方法，import 期注册。放在 api 之后与 gen/taskflow 同槽
# （三者均晚于 mcp_server 的 _METHOD_COUNT 计算 → 文案数字少算，既有行为；
# tools/list 实际返回不受影响）。不写"必须在 api 前"——那会与实际位置矛盾。
from kb import methods as _kb_methods  # noqa: F401
# 记忆子系统（memory）：memory.propose/search/index，import 期注册。记忆≠知识库，
# 与 kb.* 各走各的（docs/agent-memory/README.md）。
from user_platform import memory_methods as _memory_methods  # noqa: F401
# 平台七域（2026-10）：小队/任务/版本/自动化 —— 与测试域共享同一注册表（同 kb/memory
# 的复用先例）。主 MCP 中心的 `<domain>_plugin` 按前缀把它们投影成内置服务；
# agent 侧按绑定的域注册成一级工具。kb/testing/defect 三个域的方法已在上面的
# kb.methods / surface.methods 注册，无需重复 import。
from user_platform import squad_methods as _squad_methods  # noqa: F401
from user_platform import worktask_methods as _worktask_methods  # noqa: F401
from user_platform import collab_methods as _collab_methods  # noqa: F401
from user_platform import version_methods as _version_methods  # noqa: F401
from user_platform import automation_methods as _automation_methods  # noqa: F401
# 智能体自动化（Autopilot，2026-11-23）：autopilot.* —— 触发器点火 → 把说明书交给
# 智能体（对标 multica autopilot）。与上面的工作流自动化（automation.*）是两套。
from user_platform import autopilot_methods as _autopilot_methods  # noqa: F401
# git 绑定域（2026-11-16）：git.repos——成员查自己的仓库绑定（只看自己，凭据不出口）。
from user_platform import git_methods as _git_methods  # noqa: F401
# 平台管理域（2026-11-20）：运行时/机器（node.*）、智能体管理（agent.*）、渠道
# （provider.*）、模型策略元数据（model.*）、代理配置（proxy.*）、统一资源池
# （resource.*）。与七域同机制；write/execute 方法自带身份/归属门（handler 内部
# 从请求 token 解析）。延迟 import admin 的模块（provider/model/proxy）在 handler
# 里才碰 admin——本处 import 只注册方法声明，不触发重依赖。
from user_platform import node_methods as _node_methods  # noqa: F401
from user_platform import agent_methods as _agent_methods  # noqa: F401
from user_platform import provider_methods as _provider_methods  # noqa: F401
from user_platform import model_methods as _model_methods  # noqa: F401
from user_platform import proxy_methods as _proxy_methods  # noqa: F401
from user_platform import resource_methods as _resource_methods  # noqa: F401
from .mcp import PROTOCOL_VERSION, call_tool, list_tools, server_info
from .methods import (
    METHOD_KINDS,
    Method,
    MethodError,
    MethodNotFoundError,
    MethodParamError,
    MethodRegistry,
    call_method,
    default_method_registry,
    get_method,
    has_method,
    list_methods,
    register_method,
    to_jsonable,
    validate_params,
)

__all__ = [
    "METHOD_KINDS",
    "PROTOCOL_VERSION",
    "Method",
    "MethodError",
    "MethodNotFoundError",
    "MethodParamError",
    "MethodRegistry",
    "api",
    "call_method",
    "call_tool",
    "default_method_registry",
    "get_method",
    "has_method",
    "list_methods",
    "list_tools",
    "mcp",
    "methods",
    "register_method",
    "server_info",
    "to_jsonable",
    "validate_params",
]

__version__ = "0.1.0"
