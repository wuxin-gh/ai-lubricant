"""GA 配置模块"""
from dataclasses import dataclass, field


@dataclass
class AgentConfig:
    """GenericAgent 子系统配置。"""

    enabled: bool = False

    # LLM 配置（核心）
    api_key: str = ""
    model: str = ""

    # 关联 agent_llm_configs.id（agent 服务专用 LLM 配置；空表示用默认 LLM 配置）
    llm_config_id: int | None = None

    # Subagent 默认 LLM（可选覆盖）
    subagent_api_key: str = ""
    subagent_model: str = ""

    # 运行控制
    max_turns: int = 80
    max_concurrent_tasks: int = 5

    # 功能开关
    memory_enabled: bool = True
    skill_auto_learn: bool = True
    browser_enabled: bool = False
    subagent_enabled: bool = True
    scheduler_enabled: bool = False

    # 思考模式（agent 级策略；注入 agent LLM 请求体，独立于主系统）
    thinking_enabled: bool = False
    reasoning_effort: str = ""

    # 浏览器（可选）
    cdp_bridge_mode: str = "stdio"
    cdp_bridge_token: str = ""

    # 绑定的 MCP 用户（cdp-bridge 客户端）id；空表示未绑定。
    # 绑定后：agent 跑 cdp-bridge 工具用该用户 token（操作打开面板的那个浏览器会话）。
    mcp_user_id: int | None = None

    # 安全
    workspace_root: str = "agent/workspace"
    allowed_roots: list[str] = field(default_factory=lambda: ["agent/workspace", "agent/temp"])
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

    # MCP 服务选择（运行时解析为有效服务集）。每项形如：
    #   {"name": <service>, "builtin": bool, "enabled": bool, "transport": ..., "command": ..., "args": ..., "url": ...}
    # 内置服务默认挂载，除非此处显式 enabled=False；非内置服务按命中且已启用挂载。
    mcp_servers: list[dict] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "AgentConfig":
        """从 dict 加载配置，忽略未知字段"""
        if not isinstance(data, dict):
            return cls()
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in data.items() if k in valid_keys})

    def to_dict(self) -> dict:
        """导出为 dict"""
        return {
            "enabled": self.enabled,
            "api_key": self.api_key,
            "model": self.model,
            "llm_config_id": self.llm_config_id,
            "subagent_api_key": self.subagent_api_key,
            "subagent_model": self.subagent_model,
            "max_turns": self.max_turns,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "memory_enabled": self.memory_enabled,
            "skill_auto_learn": self.skill_auto_learn,
            "browser_enabled": self.browser_enabled,
            "subagent_enabled": self.subagent_enabled,
            "scheduler_enabled": self.scheduler_enabled,
            "thinking_enabled": self.thinking_enabled,
            "reasoning_effort": self.reasoning_effort,
            "cdp_bridge_mode": self.cdp_bridge_mode,
            "cdp_bridge_token": self.cdp_bridge_token,
            "mcp_user_id": self.mcp_user_id,
            "workspace_root": self.workspace_root,
            "allowed_roots": self.allowed_roots,
            "denied_patterns": self.denied_patterns,
            "mcp_servers": self.mcp_servers,
        }
