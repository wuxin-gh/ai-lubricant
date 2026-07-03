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
from agent.tools import ToolContext, ToolRegistry
from agent.agent_main import GenericAgent


def test_constructor_lazy_llm_and_builds_tools_from_config(tmp_path):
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

    assert agent.llm is None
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

    async def fake_loop(client, system_prompt, user_input, handler, tools_schema, max_turns, verbose, on_event=None):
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

    parent_llm.fork.assert_called_once_with(model="child-model")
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


def test_constructor_with_config_and_tools_defers_llm(tmp_path):
    """LLM 延迟解析（需 DB 读 agent_llm_configs），构造时不立即创建。
    send_message 路径通过 await agent._ensure_llm() 解析，因此 agent.llm 在构造后可为 None。"""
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
    tools = ToolRegistry(ToolContext(config))

    agent = GenericAgent(config, tools=tools)

    # tools passed in is reused; llm deferred (lazy) until _ensure_llm() resolves a config row
    assert agent.tools is tools
    assert agent.llm is None


@pytest.mark.asyncio
async def test_ensure_llm_uses_main_agent_role_mapping(monkeypatch):
    """主 agent 优先用 agent_llm_role_mappings 的 main_agent 映射。"""
    config = AgentConfig(api_key="k", model="legacy-model", llm_config_id=5)
    agent = GenericAgent(config, agent_id=42)
    resolved = {
        "llm_config_id": 7,
        "model_name": "role-model",
        "name": "role-llm",
        "base_url": "https://role",
        "chat_path": "/chat/completions",
        "api_key": "sk-role",
        "protocol": "openai",
        "enabled": True,
    }

    fake_pc = SimpleNamespace(pool=object())
    fake_pc.resolve_agent_llm_role = AsyncMock(return_value=resolved)
    import db
    monkeypatch.setattr(db, "PostgresClient", fake_pc, raising=False)

    llm = await agent._ensure_llm()
    assert isinstance(llm, LLMBridge)
    assert llm.model == "role-model"
    assert llm.name == "role-llm"
    fake_pc.resolve_agent_llm_role.assert_awaited_once_with(42, "main_agent")


@pytest.mark.asyncio
async def test_ensure_llm_fallback_to_default_config(monkeypatch):
    """无角色映射时回退到默认 LLM 配置 + config.model。"""
    config = AgentConfig(api_key="k", model="fallback-model")
    agent = GenericAgent(config, agent_id=42)
    default_cfg = {
        "id": 1,
        "name": "default-llm",
        "base_url": "https://default",
        "chat_path": "/chat/completions",
        "api_key": "sk-default",
        "protocol": "openai",
        "enabled": True,
    }
    fake_pc = SimpleNamespace(pool=object())
    fake_pc.resolve_agent_llm_role = AsyncMock(return_value=None)
    fake_pc.get_default_agent_llm_config = AsyncMock(return_value=default_cfg)
    import db
    monkeypatch.setattr(db, "PostgresClient", fake_pc, raising=False)

    llm = await agent._ensure_llm()
    assert llm.model == "fallback-model"
    assert llm.name == "default-llm"


@pytest.mark.asyncio
async def test_spawn_subagent_async_uses_subagent_mapping(monkeypatch):
    """spawn_subagent_async 在有 subagent 映射时使用独立的 LLM 配置+模型。"""
    config = AgentConfig(api_key="k", model="main-model")
    parent_llm = Mock()
    parent_llm.fork.return_value = SimpleNamespace(name="should-not-be-used")
    tools = Mock()
    tools.get_schema.return_value = []
    agent = GenericAgent(config, llm=parent_llm, tools=tools, agent_id=42)

    sub_resolved = {
        "llm_config_id": 9,
        "model_name": "sub-model",
        "name": "sub-llm",
        "base_url": "https://sub",
        "chat_path": "/chat/completions",
        "api_key": "sk-sub",
        "protocol": "openai",
        "enabled": True,
    }
    fake_pc = SimpleNamespace(pool=object())
    fake_pc.resolve_agent_llm_role = AsyncMock(return_value=sub_resolved)
    fake_pc.get_agent_llm_model_with_config = AsyncMock(return_value=None)
    import db
    monkeypatch.setattr(db, "PostgresClient", fake_pc, raising=False)

    async def fake_run_task(self, prompt):
        return [{"result": "CURRENT_TASK_DONE", "data": prompt}]
    monkeypatch.setattr(GenericAgent, "run_task", fake_run_task)

    handle = await agent.spawn_subagent_async("sub task")
    assert isinstance(handle.llm, LLMBridge)
    assert handle.llm.model == "sub-model"
    assert handle.llm.name == "sub-llm"
    parent_llm.fork.assert_not_called()
    await handle.asyncio_task

