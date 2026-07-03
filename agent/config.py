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

    # 浏览器（可选）
    cdp_bridge_mode: str = "stdio"
    cdp_bridge_token: str = ""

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
            "cdp_bridge_mode": self.cdp_bridge_mode,
            "cdp_bridge_token": self.cdp_bridge_token,
            "workspace_root": self.workspace_root,
            "allowed_roots": self.allowed_roots,
            "denied_patterns": self.denied_patterns,
        }
