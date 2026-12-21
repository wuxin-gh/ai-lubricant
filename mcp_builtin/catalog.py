"""Single declaration source for in-process MCP built-in services.

This module is intentionally dependency-free: database initialization can import
service metadata without importing adapters or optional browser/mail drivers.
The runtime resolves ``adapter_module`` lazily through importlib.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BuiltinServiceSpec:
    name: str
    adapter_module: str
    persisted: bool
    display_name: str = ""
    description: str = ""
    category: str = "custom"
    version: str = "1.0.0"
    author: str = "ai-lubricant"
    docs_url: str = ""
    # 该服务鉴权所需的 principal param key（cdp-bridge→cdp_client_id 等）。
    # 空 = 不需 param 的内置服务（marketplace-status 等走 identity 特判）。
    # 与 mcp_runtime.sse_gateway._BUILTIN_SERVICE_PARAM_KEY 同源：本字段是单一声明源，
    # DB seed 时落 mcp_services.required_param，sse_gateway 启动时从 catalog 读，
    # 不再各处手写映射。
    required_param: str = ""


BUILTIN_SERVICE_SPECS: tuple[BuiltinServiceSpec, ...] = (
    BuiltinServiceSpec(
        name="cdp-bridge",
        adapter_module="mcp_runtime.builtin_plugins.cdp_bridge_plugin",
        persisted=True,
        display_name="CDP Bridge",
        description=(
            "Chrome browser automation via CDP protocol. Connects to a real "
            "browser with login sessions preserved."
        ),
        category="browser",
        version="0.1.19",
        author="Unagi-cq",
        docs_url="https://github.com/unagi-cq/cdp-bridge",
        required_param="cdp_client_id",
    ),
    BuiltinServiceSpec(
        name="mail",
        adapter_module="mcp_runtime.builtin_plugins.mail_plugin",
        persisted=True,
        display_name="邮件读取",
        description=(
            "Read configured upstream mailboxes by their primary address or "
            "configured forwarding alias."
        ),
        category="media",
        required_param="mail_account_id",
    ),
    BuiltinServiceSpec(
        name="device-control",
        adapter_module="mcp_runtime.builtin_plugins.device_control_plugin",
        persisted=True,
        display_name="设备控制",
        description=(
            "Android 远控：通过无障碍服务读屏/截图，下发 16 个命令驱动手机。"
            "设备经配对码接入，按用户实例隔离。"
        ),
        category="device",
        required_param="device_id",
    ),
    BuiltinServiceSpec(
        name="marketplace-status",
        adapter_module="mcp_runtime.builtin_plugins.marketplace_plugin",
        persisted=True,
        display_name="市场资源管理",
        description=(
            "市场管理场景保留能力：维护普通市场 manifest 与外部榜单草稿（查询、修改、"
            "排序、发布/撤回、手动添加 GitHub）。仅市场管理页面的管理员 Agent 临时获权，"
            "普通 Agent MCP 选择器不暴露。"
        ),
        category="code",
    ),
    BuiltinServiceSpec(
        name="issue-workflow",
        adapter_module="mcp_runtime.builtin_plugins.issue_workflow_plugin",
        persisted=False,
    ),
    BuiltinServiceSpec(
        name="review-result",
        adapter_module="mcp_runtime.builtin_plugins.review_result_plugin",
        persisted=False,
    ),
    # ── 平台七域（2026-10）：服务端业务域的方法面 ──────────────────────────
    # 业务域不绑设备/账号资源（required_param=""）：授权走 principal 的
    # service 行 + 方法级 tool/tool_kind 行（见 mcp_plugin_store 的方法级授权约定）。
    # 每个服务是一张独立 MCP 端点（/mcp/{name}/sse），外部编辑器按域接入；
    # 内建 agent 侧同一批方法另注册成一级工具（见 agent/agent_main._attach_mcp_tools）。
    # adapter 全部走同一个通用投影器 platform_service_plugin.project_domain。
    # 注意：version 这里是**平台版本容器**（mc_version），不是测试域版本
    # （mc_test_project_version / project.version.*），两者是不同实体。
    BuiltinServiceSpec(
        name="squad",
        adapter_module="mcp_runtime.builtin_plugins.squad_plugin",
        persisted=True,
        display_name="小队管理",
        description="跨角色协作小队：查小队/成员名册、派任务给 leader agent 路由、队长落决策（建队与成员管理在网页端）。",
        category="team",
    ),
    BuiltinServiceSpec(
        name="worktask",
        adapter_module="mcp_runtime.builtin_plugins.worktask_plugin",
        persisted=True,
        display_name="任务管理",
        description="编程任务（mc_work_task）：创建/列表/状态机流转/派发。",
        category="task",
    ),
    BuiltinServiceSpec(
        name="collab",
        adapter_module="mcp_runtime.builtin_plugins.collab_plugin",
        persisted=True,
        display_name="任务协作",
        description="任务评论读写：小队派活与汇报的主通道（@mention 触发对方）。",
        category="team",
    ),
    BuiltinServiceSpec(
        name="version",
        adapter_module="mcp_runtime.builtin_plugins.version_plugin",
        persisted=True,
        display_name="版本管理",
        description="平台版本容器（mc_version，发布切片）：版本查询/聚合/link_doc。"
                    "与测试域版本（project.version.*）是两回事。",
        category="version",
    ),
    BuiltinServiceSpec(
        name="automation",
        adapter_module="mcp_runtime.builtin_plugins.automation_plugin",
        persisted=True,
        display_name="自动化管理",
        description="带触发器的工作流：定义 CRUD / 运行 / 事件触发 / 运行历史。",
        category="automation",
    ),
    # 智能体自动化（Autopilot，2026-11-23，对标 multica autopilot）：触发器点火 →
    # 建任务指派智能体 / 直接起会话。与上面「工作流自动化」是两套自动化。
    BuiltinServiceSpec(
        name="autopilot",
        adapter_module="mcp_runtime.builtin_plugins.autopilot_plugin",
        persisted=True,
        display_name="智能体自动化",
        description="触发器驱动的智能体自动化（对标 multica autopilot）：列表/详情/"
                    "立即运行/运行历史。触发时把说明书交给智能体干活。",
        category="automation",
    ),
    BuiltinServiceSpec(
        name="kb",
        adapter_module="mcp_runtime.builtin_plugins.kb_plugin",
        persisted=True,
        display_name="知识库管理",
        description="知识库检索 + wiki 元数据检索 + 页面读写 + AI 属性生成（kb.* 方法面）。",
        category="knowledge",
    ),
    BuiltinServiceSpec(
        name="defect",
        adapter_module="mcp_runtime.builtin_plugins.defect_plugin",
        persisted=True,
        display_name="缺陷管理",
        description="缺陷（bug.* 方法面）：CRUD / 状态机流转 / 根因。",
        category="quality",
    ),
    BuiltinServiceSpec(
        name="testing",
        adapter_module="mcp_runtime.builtin_plugins.testing_plugin",
        persisted=True,
        display_name="测试平台",
        description="测试域全量方法面（项目/资产/场景/执行/报告/策略/工作流等）。",
        category="testing",
    ),
    # ── 记忆（平台基础能力）────────────────────────────────────────────────
    # 方法面来自 user_platform/memory_methods.py（memory.propose/search/index），
    # 走 platform_service_plugin.project_domain 投影（同 kb/defect 七域机制）。
    # 所有 agent 恒挂：内置 agent 运行时强制注入；节点编辑器下发链路在能力 tab
    # 显示为不可取消的已选项（必选语义由平台 grants 保证，见 agent_main 强制挂载）。
    BuiltinServiceSpec(
        name="memory",
        adapter_module="mcp_runtime.builtin_plugins.memory_plugin",
        persisted=True,
        display_name="记忆",
        description="平台记忆（mc_memory）：提出/检索/索引 fact 与 procedure 断言。",
        category="memory",
    ),
    # ── git 绑定（2026-11-16）──────────────────────────────────────────────
    # 方法面来自 user_platform/git_methods.py（git.repos），走 platform_service_plugin
    # project_domain 投影（同 squad/工作七域机制）。成员自查自己的仓库绑定：
    # 只看自己（token 解析 agent_id），打码地址 + provision 状态 + 注册表简介，
    # 本地路径与凭据永不出口。
    BuiltinServiceSpec(
        name="git",
        adapter_module="mcp_runtime.builtin_plugins.git_plugin",
        persisted=True,
        display_name="git 绑定",
        description="成员查自己绑定的 git 仓库：打码地址/分支/准备状态 + 仓库绑定回写简介。",
        category="team",
    ),
    # ── 平台管理域（2026-11-20）：节点/智能体/渠道/模型元数据/代理/资源池 ─────
    # 方法注册在 user_platform/{node,agent,provider,model,proxy,resource}_methods.py，
    # 投影走 platform_service_plugin.project_domain；write/execute 方法自带身份/归属
    # 门（handler 内部从请求 token 解析，不接受调用方指定身份）。
    BuiltinServiceSpec(
        name="node",
        adapter_module="mcp_runtime.builtin_plugins.node_plugin",
        persisted=True,
        display_name="运行时/机器管理",
        description="节点/机器运维：列表、详情、接入、审批、统一升级、编辑器安装升级、"
                    "终端查看与 shell 命令执行。",
        category="runtime",
    ),
    BuiltinServiceSpec(
        name="agent",
        adapter_module="mcp_runtime.builtin_plugins.agent_plugin",
        persisted=True,
        display_name="智能体管理",
        description="智能体 CRUD：列表、详情、创建、更新、删除、启停。用户身份只见/只管自己名下。",
        category="agent",
    ),
    BuiltinServiceSpec(
        name="provider",
        adapter_module="mcp_runtime.builtin_plugins.provider_plugin",
        persisted=True,
        display_name="渠道管理",
        description="供应商渠道增删改查、启停、模型清单与上游模型刷新（管理面）。",
        category="channel",
    ),
    BuiltinServiceSpec(
        name="model",
        adapter_module="mcp_runtime.builtin_plugins.model_plugin",
        persisted=True,
        display_name="模型策略元数据",
        description="模型策略元数据读写（渠道标签过滤/压缩候选/能力位），写后刷新运行时快照（管理面）。",
        category="model",
    ),
    BuiltinServiceSpec(
        name="proxy",
        adapter_module="mcp_runtime.builtin_plugins.proxy_plugin",
        persisted=True,
        display_name="代理配置",
        description="出站代理池的增删改查（写后热更新并广播；列表遮蔽密码）。",
        category="network",
    ),
    BuiltinServiceSpec(
        name="resource",
        adapter_module="mcp_runtime.builtin_plugins.resource_plugin",
        persisted=True,
        display_name="资源池",
        description="统一资源池检索 + 团队资源引用（安装/发布/撤销/删除）。",
        category="resource",
    ),
)

PERSISTED_BUILTIN_SERVICE_SPECS = tuple(spec for spec in BUILTIN_SERVICE_SPECS if spec.persisted)
INTERNAL_BUILTIN_SERVICE_SPECS = tuple(spec for spec in BUILTIN_SERVICE_SPECS if not spec.persisted)


__all__ = [
    "BuiltinServiceSpec",
    "BUILTIN_SERVICE_SPECS",
    "PERSISTED_BUILTIN_SERVICE_SPECS",
    "INTERNAL_BUILTIN_SERVICE_SPECS",
]
