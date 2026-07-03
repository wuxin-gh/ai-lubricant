"""GenericAgent — the top-level agent orchestrator.

Supports two modes:
1. Config-based: pass AgentConfig directly (legacy, for internal use)
2. DB-based: pass agent_id, config loaded from agents table (multi-tenant)
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from agent.agent_loop import BaseHandler, agent_runner_loop
from agent.config import AgentConfig
from agent.llm_bridge import LLMBridge
from agent.memory import MemorySystem
from agent.tools import ToolContext, ToolRegistry

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SubagentHandle:
    task: str
    llm: LLMBridge
    asyncio_task: asyncio.Task


class _AgentHandler(BaseHandler):
    def __init__(self, tools_registry: ToolRegistry, max_turns: int) -> None:
        super().__init__(tools_registry=tools_registry, max_turns=max_turns)


class GenericAgent:
    def __init__(
        self,
        config: AgentConfig | None = None,
        agent_id: int | None = None,
        llm: LLMBridge | None = None,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.agent_id = agent_id
        self._llm = llm
        self._tools = tools
        self.sub_agents: list[SubagentHandle] = []

        if config is not None:
            self.config = config
        elif agent_id is not None:
            self.config = None  # Lazy load from DB
        else:
            self.config = AgentConfig()

        if self.config is not None:
            # LLM 延迟解析：需要从 DB 读 agent_llm_configs，交由 _ensure_llm 处理
            if self._tools is None:
                self._tools = ToolRegistry(ToolContext(self.config))

    async def _ensure_config(self) -> AgentConfig:
        if self.config is not None:
            return self.config
        if self.agent_id is None:
            self.config = AgentConfig()
            return self.config

        from db import PostgresClient
        if not PostgresClient.pool:
            self.config = AgentConfig()
            return self.config

        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM agents WHERE id=$1", self.agent_id)
        if not row:
            logger.warning("Agent %d not found, using default config", self.agent_id)
            self.config = AgentConfig()
            return self.config

        d = dict(row)
        self.config = AgentConfig.from_dict({
            "api_key": d.get("api_key", ""),
            "model": d.get("model", ""),
            "llm_config_id": d.get("llm_config_id"),
            "max_turns": d.get("max_turns", 80),
            "memory_enabled": d.get("memory_enabled", True),
            "skill_auto_learn": d.get("skill_auto_learn", True),
            "workspace_root": d.get("workspace_root", "agent/workspace"),
            "allowed_roots": d.get("allowed_roots", ["agent/workspace", "agent/temp"]),
            "denied_patterns": d.get("denied_patterns", ["/etc/", "/var/", ".env"]),
        })
        return self.config

    async def _ensure_llm(self) -> LLMBridge:
        if self._llm is not None:
            return self._llm
        await self._ensure_config()
        llm_config, model_name = await self._resolve_llm_for_role("main_agent")
        self._llm = LLMBridge(llm_config, model_name)
        return self._llm

    async def _resolve_llm_for_role(self, role: str) -> tuple[dict, str]:
        """按角色解析 (llm_config, model_name)。

        顺序：角色映射 -> 旧字段 llm_config_id + model -> 默认 LLM 配置 + model。
        解析失败抛 RuntimeError，提示需要配置。
        """
        from db import PostgresClient
        config = self.config or await self._ensure_config()
        if PostgresClient.pool and self.agent_id is not None:
            resolved = await PostgresClient.resolve_agent_llm_role(self.agent_id, role)
            if resolved:
                return resolved, resolved.get("model_name") or config.model

        # fallback：旧字段 / 默认 LLM 配置
        llm_config = await self._resolve_llm_config(config)
        if not llm_config:
            raise RuntimeError(
                f"Agent 没有关联可用的 LLM 配置（role={role}, llm_config_id={config.llm_config_id}），"
                "请在 Agent 编辑器的「模型选择」中关联模型"
            )
        model_name = config.model or (llm_config.get("models") or [None])[0]
        if not model_name:
            raise RuntimeError(
                f"Agent 未配置 role={role} 的模型名，请在「模型选择」中选择模型"
            )
        return llm_config, model_name

    async def _resolve_subagent_llm(self) -> LLMBridge | None:
        """子 agent 角色映射解析；找不到则返回 None，由调用方 fallback。"""
        from db import PostgresClient
        if not PostgresClient.pool or self.agent_id is None:
            return None
        try:
            resolved = await PostgresClient.resolve_agent_llm_role(self.agent_id, "subagent")
        except Exception:
            return None
        if not resolved:
            return None
        return LLMBridge(resolved, resolved.get("model_name") or "")

    async def _resolve_llm_config(self, config: AgentConfig) -> dict | None:
        """按 llm_config_id 解析 LLM 配置行；空则取默认（第一个 enabled）。"""
        from db import PostgresClient
        if not PostgresClient.pool:
            return None
        if config.llm_config_id:
            row = await PostgresClient.get_agent_llm_config(config.llm_config_id)
            if row and row.get("enabled"):
                return row
        return await PostgresClient.get_default_agent_llm_config()

    async def _ensure_tools(self) -> ToolRegistry:
        if self._tools is not None:
            return self._tools
        config = await self._ensure_config()
        self._tools = ToolRegistry(ToolContext(config))
        return self._tools

    @property
    def llm(self) -> LLMBridge | None:
        return self._llm

    @property
    def tools(self) -> ToolRegistry | None:
        return self._tools

    async def run_task(
        self,
        prompt: str,
        system_prompt: str = "",
        max_turns: int | None = None,
        on_event=None,
    ) -> list[dict[str, Any]]:
        config = await self._ensure_config()
        llm = await self._ensure_llm()
        tools = await self._ensure_tools()

        handler = _AgentHandler(tools, max_turns or config.max_turns)
        outputs: list[dict[str, Any]] = []
        async for item in agent_runner_loop(
            llm,
            system_prompt or "",
            prompt,
            handler,
            tools.get_schema(),
            max_turns=max_turns or config.max_turns,
            verbose=False,
            on_event=on_event,
        ):
            outputs.append(item)
        return outputs

    async def spawn_subagent_async(
        self,
        task: str,
        model: str | None = None,
        api_key: str | None = None,
        llm_model_id: int | None = None,
    ) -> SubagentHandle:
        """异步派生子 agent，支持按角色映射/显式覆盖选择 LLM 与模型。

        解析顺序：
        1. 显式 llm_model_id：从模型库存解析具体 LLM 配置+模型名
        2. 显式 model 字符串：复用主 agent 的 LLM 配置，仅覆盖模型名
        3. subagent 角色映射：使用映射的 LLM 配置+模型
        4. 旧配置 config.subagent_model：复用主 LLM 配置
        5. 跟随主 agent
        """
        parent_llm = await self._ensure_llm()
        child_llm: LLMBridge
        if llm_model_id is not None:
            from db import PostgresClient
            row = await PostgresClient.get_agent_llm_model_with_config(llm_model_id)
            if not row or not row.get("model_enabled") or not row.get("config_enabled"):
                raise RuntimeError(f"子 Agent 模型 {llm_model_id} 不可用")
            child_llm = LLMBridge(
                {
                    "id": row.get("llm_config_id"),
                    "name": row.get("name"),
                    "base_url": row.get("base_url"),
                    "chat_path": row.get("chat_path"),
                    "api_key": row.get("api_key"),
                    "protocol": row.get("protocol"),
                    "enabled": row.get("config_enabled"),
                },
                row["model_name"],
            )
        elif model is not None:
            child_llm = parent_llm.fork(model=model)
        else:
            config = self.config or await self._ensure_config()
            mapped = await self._resolve_subagent_llm()
            if mapped is not None:
                child_llm = mapped
            elif config.subagent_model:
                child_llm = parent_llm.fork(model=config.subagent_model)
            else:
                child_llm = parent_llm.fork()
        task_handle = asyncio.create_task(self._run_subagent_task(task, child_llm))
        handle = SubagentHandle(task=task, llm=child_llm, asyncio_task=task_handle)
        self.sub_agents.append(handle)
        return handle

    def spawn_subagent(
        self,
        task: str,
        model: str | None = None,
        api_key: str | None = None,
    ) -> SubagentHandle:
        """同步派生子 agent（兼容入口）。

        仅支持显式模型覆盖；不读取 subagent 角色映射（同步函数无法做 DB I/O）。
        需要按角色映射派生时请使用 spawn_subagent_async。
        """
        if self._llm is None:
            raise RuntimeError("LLM 尚未初始化，无法派生子 agent（请先调用 _ensure_llm）")
        child_llm = self._llm.fork(model=model)
        task_handle = asyncio.create_task(self._run_subagent_task(task, child_llm))
        handle = SubagentHandle(task=task, llm=child_llm, asyncio_task=task_handle)
        self.sub_agents.append(handle)
        return handle

    async def _run_subagent_task(self, task: str, llm: LLMBridge | None) -> list[dict[str, Any]]:
        child = GenericAgent(
            config=self.config,
            agent_id=self.agent_id,
            llm=llm,
            tools=self._tools,
        )
        return await child.run_task(task)
