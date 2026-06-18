from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from agent.agent_loop import BaseHandler, agent_runner_loop
from agent.config import AgentConfig
from agent.llm_bridge import LLMBridge
from agent.tools import ToolContext, ToolRegistry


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
        config: AgentConfig,
        llm: LLMBridge | None = None,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.config = config
        self.llm = llm or LLMBridge(api_key=config.api_key, model=config.model)
        self.tools = tools or ToolRegistry(ToolContext(config))
        self.sub_agents: list[SubagentHandle] = []

    async def run_task(
        self,
        prompt: str,
        system_prompt: str = "",
        max_turns: int | None = None,
    ) -> list[dict[str, Any]]:
        handler = _AgentHandler(self.tools, max_turns or self.config.max_turns)
        outputs: list[dict[str, Any]] = []
        async for item in agent_runner_loop(
            self.llm,
            system_prompt,
            prompt,
            handler,
            self.tools.get_schema(),
            max_turns=max_turns or self.config.max_turns,
            verbose=False,
        ):
            outputs.append(item)
        return outputs

    def spawn_subagent(
        self,
        task: str,
        model: str | None = None,
        api_key: str | None = None,
    ) -> SubagentHandle:
        child_llm = self.llm.fork(api_key=api_key, model=model)
        task_handle = asyncio.create_task(self._run_subagent_task(task, child_llm))
        handle = SubagentHandle(task=task, llm=child_llm, asyncio_task=task_handle)
        self.sub_agents.append(handle)
        return handle

    async def _run_subagent_task(self, task: str, llm: LLMBridge) -> list[dict[str, Any]]:
        child = GenericAgent(self.config, llm=llm, tools=self.tools)
        return await child.run_task(task)
