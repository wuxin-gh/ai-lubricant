"""GA 配置模块。

统一智能体（D6 收敛）后，``agents`` 表只剩「本体（node×provider/project）+ 身份
+ 大脑（网关 Key/模型/模型映射/thinking）+ 访问 + metadata」。本 dataclass 是
GenericAgent **运行时**视图，由 ``GenericAgent._apply_agent_row`` 把 DB 行装填进来：
大部分配置直接对应列；编辑器专属/可选旋钮（auto_compact/max_turns/llm_retry_429/
approval_timeout/browser_code_run/denied_patterns/subagent_model_map 等）从
``agents.metadata`` JSONB 解析；工作目录按 ``data/agents/<id>/`` 派生（节点编辑器
则由 env 走派发链路）。
"""
from dataclasses import dataclass, field

# 单个 Agent 一轮任务的轮数上限默认值。唯一真相源：所有调用点（交互态 / CDP）
# 取「请求级 max_turns → agents.metadata.max_turns → 本默认」。
DEFAULT_MAX_TURNS = 200


@dataclass
class AgentConfig:
    """GenericAgent 运行时配置（DB 行 → 内存视图）。"""

    enabled: bool = False

    # 大脑：网关 Key + 模型 + per-provider 映射 + 思考档位。
    main_api_key_id: int | None = None
    main_model: str = ""
    model_mapping: dict = field(default_factory=dict)   # {main, slots} 编辑器侧
    thinking: str = ""                                   # ''|low|medium|high|xhigh

    # 子 Agent：空 key/model 表示跟随主 Agent（同 key 同模型）。岗位/难度 → 模型映射
    # 仍由 metadata.subagent_model_map 承载（可选）。
    subagent_api_key_id: int | None = None
    subagent_model: str = ""
    subagent_model_map: dict = field(default_factory=dict)

    # 运行控制
    max_turns: int = DEFAULT_MAX_TURNS
    max_concurrent_tasks: int = 5

    # 功能开关
    browser_enabled: bool = False
    subagent_enabled: bool = True

    # agent 层 429 自动重试（瞬时可重试业务码带退避重试；配置类失败不重试）。
    llm_retry_429: int = 2
    # 需确认工具挂起等人裁决的上限（秒）。0=不过期。
    approval_timeout_seconds: int = 24 * 60 * 60
    # 上下文压缩：auto_compact 每轮自动压缩历史；compact_threshold 是占比阈值。
    auto_compact: bool = True
    compact_threshold: float = 0.8

    # 浏览器（可选）
    cdp_bridge_mode: str = "stdio"
    cdp_bridge_token: str = ""

    # 绑定的 MCP 用户 id；空表示未绑定。
    mcp_user_id: int | None = None

    # 安全：工作目录运行时由 ``agent_root(agent_id)`` 派生，不再读 DB 列。
    workspace_root: str = "agent/workspace"
    # 空 = 跟随 workspace_root（2026-11-19）：默认的 "agent/workspace" 相对路径
    # 在节点真实工作目录下必然判越界，工具结果的 spill 文件读不回来。显式传值时
    # 以传入为准；不传由 __post_init__ 同步成 [workspace_root]。
    allowed_roots: list[str] = field(default_factory=list)
    denied_patterns: list[str] = field(
        default_factory=lambda: [
            r"^/etc/",
            r"^/var/",
            r"config\.json$",
            r"db\.py$",
            r"\.env$",
            r"\.git/",
            r"node_modules/",
        ]
    )

    # 编辑器专属/可选旋钮原文（透传写回用，运行时已展开到上面的具名字段）。
    metadata: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        # allowed_roots 空 = 跟随 workspace_root（见字段注释）。节点上 workspace 是
        # 真实绝对路径，不跟上就会把 agent 自己写的 spill 文件判成越界。
        if not self.allowed_roots:
            self.allowed_roots = [self.workspace_root]

    @classmethod
    def from_dict(cls, data: dict) -> "AgentConfig":
        """从 dict 加载配置，忽略未知字段。"""
        if not isinstance(data, dict):
            return cls()
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in data.items() if k in valid_keys})

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "main_api_key_id": self.main_api_key_id,
            "main_model": self.main_model,
            "model_mapping": self.model_mapping,
            "thinking": self.thinking,
            "subagent_api_key_id": self.subagent_api_key_id,
            "subagent_model": self.subagent_model,
            "subagent_model_map": self.subagent_model_map,
            "max_turns": self.max_turns,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "browser_enabled": self.browser_enabled,
            "subagent_enabled": self.subagent_enabled,
            "llm_retry_429": self.llm_retry_429,
            "approval_timeout_seconds": self.approval_timeout_seconds,
            "auto_compact": self.auto_compact,
            "compact_threshold": self.compact_threshold,
            "cdp_bridge_mode": self.cdp_bridge_mode,
            "cdp_bridge_token": self.cdp_bridge_token,
            "mcp_user_id": self.mcp_user_id,
            "workspace_root": self.workspace_root,
            "allowed_roots": self.allowed_roots,
            "denied_patterns": self.denied_patterns,
            "metadata": self.metadata,
        }
