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
        config = await self._ensure_config()
        self._llm = LLMBridge(api_key=config.api_key, model=config.model)
        return self._llm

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

    def spawn_subagent(
        self,
        task: str,
        model: str | None = None,
        api_key: str | None = None,
    ) -> SubagentHandle:
        child_llm = self._llm.fork(api_key=api_key, model=model) if self._llm else None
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
