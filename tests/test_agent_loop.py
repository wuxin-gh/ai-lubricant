import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.agent_loop import BaseHandler, StepOutcome, agent_runner_loop


def _response(content="", tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls or [])


def _tool_call(name="lookup", arguments='{"q":"x"}'):
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


async def _collect_loop(*args, **kwargs):
    return [item async for item in agent_runner_loop(*args, **kwargs)]


class ScriptedHandler(BaseHandler):
    def __init__(self, outcomes):
        super().__init__(tools_registry=AsyncMock())
        self.outcomes = list(outcomes)
        self.calls = []

    async def dispatch(self, tool_name, args, response, index=0, tool_num=1):
        self.calls.append((tool_name, args, response, index, tool_num))
        return self.outcomes.pop(0)


@pytest.mark.asyncio
async def test_agent_loop_no_tool_terminates():
    client = SimpleNamespace(chat=AsyncMock(return_value=_response("done")))
    handler = ScriptedHandler([])

    outputs = await _collect_loop(
        client,
        "system",
        "do work",
        handler,
        tools_schema=[],
        verbose=False,
    )

    assert outputs[-1] == {"result": "CURRENT_TASK_DONE", "data": "done"}
    client.chat.assert_awaited_once_with(
        messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "do work"},
        ],
        tools=[],
    )
    assert handler.calls == []


@pytest.mark.asyncio
async def test_agent_loop_single_tool_then_done():
    first = _response("calling tool", [_tool_call("lookup", '{"q":"x"}')])
    second = _response("final answer")
    client = SimpleNamespace(chat=AsyncMock(side_effect=[first, second]))
    handler = ScriptedHandler([
        StepOutcome(data={"answer": 42}, next_prompt="continue after lookup"),
    ])

    outputs = await _collect_loop(
        client,
        "system",
        "question",
        handler,
        tools_schema=[{"type": "function", "function": {"name": "lookup"}}],
        verbose=False,
    )

    assert outputs[-1] == {"result": "CURRENT_TASK_DONE", "data": "final answer"}
    assert handler.calls[0][0] == "lookup"
    assert handler.calls[0][1] == {"q": "x"}
    assert handler.calls[0][3:] == (0, 1)
    second_messages = client.chat.await_args_list[1].kwargs["messages"]
    assert second_messages[-1] == {
        "role": "user",
        "content": "continue after lookup",
        "tool_results": [
            {"tool_name": "lookup", "args": {"q": "x"}, "data": {"answer": 42}}
        ],
    }


@pytest.mark.asyncio
async def test_agent_loop_max_turns_exceeded():
    client = SimpleNamespace(chat=AsyncMock(return_value=_response("tool", [_tool_call()])))
    handler = ScriptedHandler([
        StepOutcome(data={"n": 1}, next_prompt="again"),
        StepOutcome(data={"n": 2}, next_prompt="again"),
    ])

    outputs = await _collect_loop(
        client,
        "system",
        "start",
        handler,
        tools_schema=[],
        max_turns=2,
        verbose=False,
    )

    assert outputs[-1] == {"result": "MAX_TURNS_EXCEEDED", "data": {"n": 2}}
    assert client.chat.await_count == 2


@pytest.mark.asyncio
async def test_agent_loop_exits_on_should_exit():
    client = SimpleNamespace(chat=AsyncMock(return_value=_response("tool", [_tool_call()])))
    handler = ScriptedHandler([
        StepOutcome(data={"status": "stopped"}, next_prompt="ignored", should_exit=True),
    ])

    outputs = await _collect_loop(
        client,
        "system",
        "start",
        handler,
        tools_schema=[],
        max_turns=5,
        verbose=False,
    )

    assert outputs[-1] == {"result": "EXITED", "data": {"status": "stopped"}}
    assert client.chat.await_count == 1


@pytest.mark.asyncio
async def test_agent_loop_yields_turn_markers():
    client = SimpleNamespace(
        chat=AsyncMock(side_effect=[
            _response("tool", [_tool_call()]),
            _response("done"),
        ])
    )
    handler = ScriptedHandler([
        StepOutcome(data="tool data", next_prompt="next"),
    ])

    outputs = await _collect_loop(
        client,
        "system",
        "start",
        handler,
        tools_schema=[],
        yield_info=True,
        verbose=False,
    )

    assert outputs[0] == {"turn": 1}
    assert outputs[1] == {"turn": 2}
    assert outputs[-1] == {"result": "CURRENT_TASK_DONE", "data": "done"}
