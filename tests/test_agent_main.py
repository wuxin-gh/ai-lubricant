import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.config import AgentConfig
from agent.llm_bridge import LLMBridge
from agent.tools import ToolRegistry
from agent.agent_main import GenericAgent


def test_constructor_creates_default_llm_and_tools_from_config(tmp_path):
    workspace = tmp_path / "workspace"
    temp = tmp_path / "temp"
    workspace.mkdir()
    temp.mkdir()
    config = AgentConfig(
        api_key="sk-test",
        model="test-model",
        workspace_root=str(workspace),
        allowed_roots=[str(workspace), str(temp)],
    )

    agent = GenericAgent(config)

    assert isinstance(agent.llm, LLMBridge)
    assert agent.llm.api_key == "sk-test"
    assert agent.llm.model == "test-model"
    assert isinstance(agent.tools, ToolRegistry)
    assert agent.tools.context.config is config
    assert agent.sub_agents == []


@pytest.mark.asyncio
async def test_run_task_delegates_into_agent_runner_loop(monkeypatch):
    config = AgentConfig(max_turns=9)
    llm = Mock()
    tools = Mock()
    tools.get_schema.return_value = [{"type": "function", "function": {"name": "lookup"}}]
    seen = {}

    async def fake_loop(client, system_prompt, user_input, handler, tools_schema, max_turns, verbose):
        seen.update(
            client=client,
            system_prompt=system_prompt,
            user_input=user_input,
            handler=handler,
            tools_schema=tools_schema,
            max_turns=max_turns,
            verbose=verbose,
        )
        yield {"turn": 1}
        yield {"result": "CURRENT_TASK_DONE", "data": "done"}

    import agent.agent_main as agent_main

    monkeypatch.setattr(agent_main, "agent_runner_loop", fake_loop)
    agent = GenericAgent(config, llm=llm, tools=tools)

    outputs = await agent.run_task("do work", system_prompt="system", max_turns=3)

    assert outputs == [{"turn": 1}, {"result": "CURRENT_TASK_DONE", "data": "done"}]
    assert seen["client"] is llm
    assert seen["system_prompt"] == "system"
    assert seen["user_input"] == "do work"
    assert seen["handler"].tools_registry is tools
    assert seen["tools_schema"] == tools.get_schema.return_value
    assert seen["max_turns"] == 3
    assert seen["verbose"] is False


@pytest.mark.asyncio
async def test_spawn_subagent_uses_llm_fork_with_overrides(monkeypatch):
    config = AgentConfig(api_key="parent-key", model="parent-model")
    child_llm = SimpleNamespace(name="child")
    parent_llm = Mock()
    parent_llm.fork.return_value = child_llm
    tools = Mock()
    tools.get_schema.return_value = []
    created = []

    async def fake_run_task(self, prompt):
        return [{"result": "CURRENT_TASK_DONE", "data": prompt}]

    monkeypatch.setattr(GenericAgent, "run_task", fake_run_task)

    real_create_task = __import__("asyncio").create_task

    def tracking_create_task(coro):
        task = real_create_task(coro)
        created.append(task)
        return task

    import agent.agent_main as agent_main

    monkeypatch.setattr(agent_main.asyncio, "create_task", tracking_create_task)
    agent = GenericAgent(config, llm=parent_llm, tools=tools)

    handle = agent.spawn_subagent("child task", model="child-model", api_key="child-key")

    parent_llm.fork.assert_called_once_with(api_key="child-key", model="child-model")
    assert handle.task == "child task"
    assert handle.llm is child_llm
    assert handle.asyncio_task is created[0]
    assert await handle.asyncio_task == [{"result": "CURRENT_TASK_DONE", "data": "child task"}]


@pytest.mark.asyncio
async def test_spawn_subagent_stores_created_handles(monkeypatch):
    parent_llm = Mock()
    parent_llm.fork.side_effect = [SimpleNamespace(name="child-1"), SimpleNamespace(name="child-2")]
    tools = Mock()
    tools.get_schema.return_value = []

    async def fake_run_task(self, prompt):
        return [{"data": prompt}]

    monkeypatch.setattr(GenericAgent, "run_task", fake_run_task)
    agent = GenericAgent(AgentConfig(), llm=parent_llm, tools=tools)

    first = agent.spawn_subagent("first")
    second = agent.spawn_subagent("second")

    assert agent.sub_agents == [first, second]
    assert first.task == "first"
    assert second.task == "second"
    await first.asyncio_task
    await second.asyncio_task
