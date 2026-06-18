from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass
class StepOutcome:
    data: Any = None
    next_prompt: str | None = None
    should_exit: bool = False


class BaseHandler:
    def __init__(self, tools_registry, max_turns: int = 40):
        self.max_turns = max_turns
        self.tools_registry = tools_registry
        self.current_turn = 0

    async def dispatch(
        self,
        tool_name: str,
        args: dict,
        response,
        index: int = 0,
        tool_num: int = 1,
    ) -> StepOutcome:
        method_name = f"do_{tool_name}"
        if hasattr(self, method_name):
            outcome = await getattr(self, method_name)(args, response)
            return outcome if isinstance(outcome, StepOutcome) else StepOutcome(data=outcome)
        if self.tools_registry is None:
            raise NotImplementedError(f"No handler for tool '{tool_name}'")
        result = await self.tools_registry.execute(tool_name, args)
        return result if isinstance(result, StepOutcome) else StepOutcome(data=result)


async def agent_runner_loop(
    client,
    system_prompt: str,
    user_input: str,
    handler: BaseHandler,
    tools_schema: list[dict],
    max_turns: int = 40,
    verbose: bool = True,
    yield_info: bool = False,
    initial_user_content: str | None = None,
):
    del verbose

    messages = [{"role": "system", "content": system_prompt}]
    messages.append({"role": "user", "content": initial_user_content or user_input})
    last_data = None

    for turn in range(1, max_turns + 1):
        handler.current_turn = turn
        if yield_info:
            yield {"turn": turn}

        response = await client.chat(messages=messages, tools=tools_schema)
        content = getattr(response, "content", "") or ""
        tool_calls = getattr(response, "tool_calls", None) or []

        if not tool_calls:
            yield {"result": "CURRENT_TASK_DONE", "data": content}
            return

        tool_results = []
        should_exit = False
        next_prompt = None

        for index, tool_call in enumerate(tool_calls):
            function = tool_call.get("function", {})
            tool_name = function.get("name", "")
            raw_args = function.get("arguments") or "{}"
            args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args)
            outcome = await handler.dispatch(tool_name, args, response, index=index, tool_num=index + 1)
            last_data = outcome.data
            tool_results.append({"tool_name": tool_name, "args": args, "data": outcome.data})
            if outcome.should_exit:
                should_exit = True
                break
            if outcome.next_prompt:
                next_prompt = outcome.next_prompt

        if should_exit:
            yield {"result": "EXITED", "data": last_data}
            return

        if not next_prompt:
            yield {"result": "CURRENT_TASK_DONE", "data": last_data}
            return

        messages.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls,
            }
        )
        messages.append(
            {
                "role": "user",
                "content": next_prompt,
                "tool_results": tool_results,
            }
        )

    yield {"result": "MAX_TURNS_EXCEEDED", "data": last_data}
