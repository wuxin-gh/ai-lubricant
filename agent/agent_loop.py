"""Agent runner loop — the core execution engine.

Enhanced with GenericAgent-aligned mechanisms:
- Anchor prompt injection (working memory, turn counter)
- no_tool handling (max_tokens truncation, large code block detection)
- turn_end_callback (summary extraction, DANGER warnings)
- Context management (compress + trim before LLM call)
- Hook trigger points (7 hooks)
- ask_user support
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from agent.context_manager import compress_history, trim_messages
from agent.hooks import hooks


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
        # Working memory (anchor prompt components)
        self.key_info: str = ""
        self.related_sop: str = ""
        # History info for summary tracking
        self.history_info: list[str] = []
        # Consecutive empty response counter
        self._consecutive_empty: int = 0

    async def dispatch(
        self,
        tool_name: str,
        args: dict,
        response,
        index: int = 0,
        tool_num: int = 1,
    ) -> StepOutcome:
        # Hook: tool_before
        if hooks.has_hooks("tool_before"):
            await hooks.trigger("tool_before", {
                "tool_name": tool_name,
                "args": args,
                "response": response,
                "index": index,
                "turn": self.current_turn,
            })

        method_name = f"do_{tool_name}"
        if hasattr(self, method_name):
            outcome = await getattr(self, method_name)(args, response)
            if not isinstance(outcome, StepOutcome):
                outcome = StepOutcome(data=outcome)
        elif self.tools_registry is None:
            raise NotImplementedError(f"No handler for tool '{tool_name}'")
        else:
            result = await self.tools_registry.execute(tool_name, args)
            outcome = result if isinstance(result, StepOutcome) else StepOutcome(data=result)

        # Handle update_working_checkpoint: store key_info/related_sop
        if tool_name == "update_working_checkpoint" and isinstance(outcome.data, dict):
            if "key_info" in outcome.data and outcome.data["key_info"]:
                self.key_info = outcome.data["key_info"]
            if "related_sop" in outcome.data and outcome.data["related_sop"]:
                self.related_sop = outcome.data["related_sop"]

        # Hook: tool_after
        if hooks.has_hooks("tool_after"):
            await hooks.trigger("tool_after", {
                "tool_name": tool_name,
                "args": args,
                "outcome": outcome,
                "index": index,
                "turn": self.current_turn,
            })

        return outcome

    def build_anchor_prompt(self) -> str:
        """Build anchor prompt with working memory context.

        Injected after each tool execution, matching GenericAgent's _get_anchor_prompt().
        """
        parts = [f"Turn: {self.current_turn}/{self.max_turns}"]

        if self.key_info:
            parts.append(f"[key_info]\n{self.key_info}")
        if self.related_sop:
            parts.append(f"[related_sop] Re-read SOP: {self.related_sop}")

        return "\n".join(parts)


def _extract_summary(content: str, tool_calls: list[dict]) -> str:
    """Extract a summary from LLM response for history tracking.

    1. Try <summary>...</summary> tag
    2. Fallback to first tool call name + args
    """
    if not content:
        content = ""

    # Strip code blocks and thinking
    clean = re.sub(r'```[\s\S]*?```', '', content)
    clean = re.sub(r'<thinking>[\s\S]*?</thinking>', '', clean)

    # Try summary tag
    match = re.search(r'<summary>(.*?)</summary>', clean, re.DOTALL)
    if match:
        return match.group(1).strip()[:200]

    # Fallback: first tool call
    if tool_calls:
        tc = tool_calls[0]
        name = tc.get("function", {}).get("name", "unknown")
        if name != "no_tool":
            return f"[Tool: {name}]"

    return "Responded without tool call"


def _detect_max_tokens_truncation(response) -> bool:
    """Check if LLM output was truncated by max_tokens."""
    # Check stop_reason if available
    stop = getattr(response, "stop_reason", None) or getattr(response, "finish_reason", None)
    if stop and "max_tokens" in str(stop).lower():
        return True
    # Check content for truncation markers
    content = getattr(response, "content", "") or ""
    if content and ("max_tokens !!!]" in content[-100:] or "[!!! 流异常中断" in content[-100:]):
        return True
    return False


def _detect_large_code_block(content: str) -> bool:
    """Detect if response is just a large code block with minimal explanation."""
    if not content:
        return False
    code_blocks = re.findall(r'```(\w*)\n(.*?)```', content, re.DOTALL)
    if len(code_blocks) != 1:
        return False
    code_content = code_blocks[0][1]
    if len(code_content) < 50:
        return False
    # Check if residual text (outside code block) is very short
    plain = re.sub(r'```[\s\S]*?```', '', content, flags=re.DOTALL)
    plain = re.sub(r'<thinking>[\s\S]*?</thinking>', '', plain)
    plain = re.sub(r'<summary>[\s\S]*?</summary>', '', plain)
    return len(plain.strip()) < 30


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
    on_event: Callable[[dict], Awaitable[None]] | None = None,
    initial_messages: list[dict] | None = None,
    context_window: int = 90000,
):
    """Core agent loop: LLM → tools → repeat.

    Args:
        client: LLM client with async chat() method
        system_prompt: System prompt
        user_input: User's input text
        handler: Tool handler (BaseHandler subclass)
        tools_schema: OpenAI function-calling tool schemas
        max_turns: Maximum turns before forced exit
        yield_info: Whether to yield turn info dicts
        on_event: SSE event callback
        initial_messages: Pre-existing message history
        context_window: Character budget for context management
    """
    del verbose

    if initial_messages:
        messages = list(initial_messages)
    else:
        messages = [{"role": "system", "content": system_prompt}]
        messages.append({"role": "user", "content": initial_user_content or user_input})
    last_data = None

    for turn in range(1, max_turns + 1):
        handler.current_turn = turn

        if yield_info:
            yield {"turn": turn}
        if on_event:
            await on_event({"type": "turn_start", "turn": turn})

        # Hook: turn_before
        if hooks.has_hooks("turn_before"):
            await hooks.trigger("turn_before", {
                "turn": turn, "messages": messages, "handler": handler,
            })

        # Context management: compress and trim before LLM call
        compress_history(messages, keep_recent=10, interval=5)
        trim_messages(messages, context_window=context_window)

        # Hook: llm_before
        if hooks.has_hooks("llm_before"):
            await hooks.trigger("llm_before", {
                "turn": turn, "messages": messages,
            })

        response = await client.chat(messages=messages, tools=tools_schema)
        content = getattr(response, "content", "") or ""
        tool_calls = getattr(response, "tool_calls", None) or []

        # Hook: llm_after
        if hooks.has_hooks("llm_after"):
            await hooks.trigger("llm_after", {
                "turn": turn, "response": response, "content": content,
            })

        if on_event and content:
            await on_event({"type": "content", "text": content})

        # --- no_tool handling ---
        if not tool_calls:
            # max_tokens truncation → inject "continue" prompt
            if _detect_max_tokens_truncation(response):
                messages.append({"role": "assistant", "content": content})
                messages.append({
                    "role": "user",
                    "content": "[SYSTEM] Output was truncated. Continue from where you left off. Use smaller steps.",
                })
                if on_event:
                    await on_event({"type": "content", "text": "[SYSTEM] Truncation detected, continuing..."})
                continue  # next turn

            # Large code block detection → ask to use tools
            if _detect_large_code_block(content):
                messages.append({"role": "assistant", "content": content})
                messages.append({
                    "role": "user",
                    "content": "[SYSTEM] Code block detected. Please use code_run to execute it or file_write to save it.",
                })
                handler._consecutive_empty = 0
                continue  # next turn

            # Normal text response → exit
            handler._consecutive_empty = 0
            # turn_end_callback for final turn
            summary = _extract_summary(content, [])
            handler.history_info.append(f"[Agent] {summary}")

            if on_event:
                await on_event({"type": "done", "data": content})
            yield {"result": "CURRENT_TASK_DONE", "data": content}
            return

        # --- Tool dispatch ---
        handler._consecutive_empty = 0
        tool_results = []
        should_exit = False
        next_prompt = None

        for index, tool_call in enumerate(tool_calls):
            function = tool_call.get("function", {})
            tool_name = function.get("name", "")
            raw_args = function.get("arguments") or "{}"
            args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args)

            if on_event:
                await on_event({
                    "type": "tool_call", "name": tool_name, "args": args, "index": index,
                })

            outcome = await handler.dispatch(tool_name, args, response, index=index, tool_num=index + 1)
            last_data = outcome.data

            # Build anchor prompt for tool result
            anchor = handler.build_anchor_prompt()
            result_with_anchor = {
                "tool_name": tool_name,
                "args": args,
                "data": outcome.data,
            }
            tool_results.append(result_with_anchor)

            if on_event:
                await on_event({
                    "type": "tool_result", "name": tool_name, "data": outcome.data, "index": index,
                })

            if outcome.should_exit:
                should_exit = True
                break
            if outcome.next_prompt:
                next_prompt = outcome.next_prompt

        # --- turn_end_callback ---
        summary = _extract_summary(content, tool_calls)
        handler.history_info.append(f"[Agent] {summary}")

        # DANGER warnings (every 7 turns)
        if next_prompt and turn > 0 and turn % 7 == 0:
            next_prompt += (
                "\n\n[SYSTEM] You've been running for multiple turns. "
                "Avoid ineffective retries. Try a different approach or ask the user."
            )

        # Refresh memory injection (every 10 turns)
        if next_prompt and turn > 0 and turn % 10 == 0:
            if handler.key_info:
                next_prompt += f"\n\n[SYSTEM] Working memory refresh:\n{handler.key_info}"

        # Force exit at 75 turns
        if turn >= 75:
            if on_event:
                await on_event({"type": "done", "data": last_data})
            yield {"result": "MAX_TURNS_EXCEEDED", "data": "75 turn limit reached"}
            return

        if on_event:
            await on_event({"type": "turn_end", "turn": turn})

        # Hook: turn_after
        if hooks.has_hooks("turn_after"):
            await hooks.trigger("turn_after", {
                "turn": turn,
                "tool_calls": tool_calls,
                "tool_results": tool_results,
                "next_prompt": next_prompt,
                "handler": handler,
            })

        # --- Exit/continue logic ---
        if should_exit:
            # Distinguish ask_user question from a hard exit so the client can
            # render an input dialog instead of treating it as task completion.
            is_question = (
                isinstance(last_data, dict)
                and last_data.get("status") == "question"
            )
            if on_event:
                if is_question:
                    await on_event({"type": "question", "data": last_data})
                await on_event({"type": "done", "data": last_data})
            yield {"result": "EXITED", "data": last_data}
            return

        if not next_prompt:
            if on_event:
                await on_event({"type": "done", "data": last_data})
            yield {"result": "CURRENT_TASK_DONE", "data": last_data}
            return

        # Append anchor to next_prompt
        anchor = handler.build_anchor_prompt()
        if anchor:
            next_prompt += f"\n\n<anchor>\n{anchor}\n</anchor>"

        # Build assistant message (with content + tool_calls)
        messages.append({
            "role": "assistant",
            "content": content,
            "tool_calls": tool_calls,
        })
        # Build user message (with next_prompt + tool_results summary)
        user_content = next_prompt
        if tool_results:
            result_summary = json.dumps(
                [{"tool": r["tool_name"], "result": r["data"]} for r in tool_results],
                ensure_ascii=False,
                default=str,
            )
            user_content = f"Tool results:\n{result_summary}\n\n{next_prompt}"

        messages.append({
            "role": "user",
            "content": user_content,
        })

    if on_event:
        await on_event({"type": "done", "data": last_data})
    yield {"result": "MAX_TURNS_EXCEEDED", "data": last_data}
