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

import asyncio
import inspect
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import aiohttp
from loguru import logger

from agent.context_manager import compress_history, trim_messages
from agent.hooks import hooks

_NETWORK_EXC = (aiohttp.ClientError, asyncio.TimeoutError)
_RETRY_BACKOFF_BASE_MS = 1000
_RETRY_BACKOFF_CAP_MS = 8000


def _backoff_delay_ms(attempt: int) -> int:
    return min(_RETRY_BACKOFF_BASE_MS * (2 ** attempt), _RETRY_BACKOFF_CAP_MS)


# 工具执行后若未显式给出 next_prompt，用此默认提示把工具结果喂回 LLM，
# 让其在下一轮基于结果继续或给出最终回答。通用 ToolRegistry 工具不会主动
# 设置 next_prompt，因此「无 next_prompt」不能被当作任务完成（否则会在第一次
# 工具调用后就提前结束，看不到最终回答）。任务结束由以下三种情况决定：
# 模型返回纯文本（无 tool_calls）、should_exit、或达到 max_turns。
_DEFAULT_CONTINUE_PROMPT = (
    "请根据上面的工具结果继续完成用户的任务；"
    "如果任务已经完成，请直接给出最终回答（不要再调用工具）。"
)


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


def _serialize_tool_result(value: Any) -> str:
    """Serialize one tool result deterministically for an OpenAI tool message.

    Plain strings pass through unquoted; everything else becomes stable JSON so
    the same result never produces two different payloads across turns.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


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
    on_tool_batch: Callable[[list[dict]], Awaitable[None]] | None = None,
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
        on_tool_batch: Called with the turn's whole tool_calls list before any
            of them run. Lets a tool family (node_shell_exec) resolve one
            all-or-nothing approval for the set instead of prompting per call.
    """
    del verbose

    if initial_messages:
        messages = list(initial_messages)
    else:
        messages = [{"role": "system", "content": system_prompt}]
        messages.append({"role": "user", "content": initial_user_content or user_input})
    last_data = None
    # 跨 turn 累计 token 用量，done 事件带回前端展示
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0}

    def _accumulate_usage(u: dict | None) -> None:
        if not isinstance(u, dict):
            return
        try:
            from usage_utils import normalize_usage
            norm = normalize_usage(u)
        except Exception:
            norm = u
        for key in total_usage:
            if key in norm:
                try:
                    total_usage[key] = int(total_usage[key]) + int(norm[key])
                except (TypeError, ValueError):
                    pass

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

        content_parts: list[str] = []
        tool_calls: list[dict] = []
        usage: dict | None = None
        finish_reason: str | None = None
        streamed = False
        did_fallback = False

        def _absorb_non_stream(resp) -> None:
            """把非流式整段响应并入本轮状态，正文按统一格式发一次 content 事件。"""
            nonlocal usage, finish_reason
            delta = getattr(resp, "content", "") or ""
            if delta:
                content_parts.append(delta)
            tc = getattr(resp, "tool_calls", None)
            if tc:
                tool_calls[:] = tc
            u = getattr(resp, "usage", None)
            if u:
                usage = u
            fr = getattr(resp, "finish_reason", None)
            if not fr:
                raw = getattr(resp, "raw", None)
                if isinstance(raw, dict):
                    choices = raw.get("choices") or []
                    fr = (choices[0] if choices else {}).get("finish_reason")
            finish_reason = fr

        # 先尝试流式；上游不支持 stream（报错或无 chunk）则 fallback 非流式，
        # 但事件格式保持统一：正文只走 content，done 只带 usage。
        #
        # 分层重试（与主系统 retry 体系完全独立）：
        # - 网络异常（连接/超时/断流）已在 LLMBridge 内重试并发 retry 事件；
        #   此处再收到网络异常即代表 bridge 已耗尽，直接抛。
        # - 其他异常（HTTP 非 200、JSON 解析失败等）在此层重试：仅当本轮尚未
        #   吐过任何 content/tool_call 时重试，否则直接抛（避免重复回答）。
        client_max_retries = int(getattr(client, "max_retries", 0) or 0)
        loop_max_retries = max(0, client_max_retries)

        async def _emit_loop_retry(attempt: int, reason: str, delay_ms: int) -> None:
            if not on_event:
                return
            await on_event({
                "type": "retry",
                "attempt": attempt,
                "max": loop_max_retries,
                "reason": reason,
                "scope": "stream",
                "delay_ms": delay_ms,
            })

        def _supports_on_retry(method_name: str) -> bool:
            """真 LLMBridge 的 stream_chat/chat 接受 on_retry；测试用假 client 不接受。
            用签名探测，避免改动测试桩就能透传网络层重试事件。"""
            method = getattr(client, method_name, None)
            if method is None:
                return False
            try:
                return "on_retry" in inspect.signature(method).parameters
            except (ValueError, TypeError):
                return False

        stream_kwargs: dict[str, Any] = {}
        if _supports_on_retry("stream_chat"):

            async def _bridge_on_retry(info: dict) -> None:
                if on_event:
                    await on_event({"type": "retry", "scope": "network", **info})

            stream_kwargs["on_retry"] = _bridge_on_retry
        chat_kwargs: dict[str, Any] = {}
        if _supports_on_retry("chat"):
            chat_kwargs["on_retry"] = stream_kwargs.get("on_retry")

        for attempt in range(loop_max_retries + 1):
            content_parts.clear()
            tool_calls[:] = []
            usage = None
            finish_reason = None
            streamed = False
            did_fallback = False

            async def _retry_or_raise(err: Exception) -> bool:
                """返回 True 表示已安排下一次重试；False 不会返回（直接 raise）。"""
                if content_parts or tool_calls:
                    raise err
                if isinstance(err, _NETWORK_EXC):
                    # 网络异常由 LLMBridge 负责重试；到这里说明已耗尽，本层不再 fallback/retry。
                    raise err
                if attempt >= loop_max_retries:
                    raise err
                delay_ms = _backoff_delay_ms(attempt)
                await _emit_loop_retry(
                    attempt + 1,
                    f"{type(err).__name__}: {err}".strip(),
                    delay_ms,
                )
                logger.debug(f"[agent_loop] retry {attempt + 1}/{loop_max_retries} after: {err}")
                await asyncio.sleep(delay_ms / 1000)
                return True

            try:
                async for chunk in client.stream_chat(messages=messages, tools=tools_schema, **stream_kwargs):
                    streamed = True
                    if getattr(chunk, "content", ""):
                        delta = chunk.content or ""
                        content_parts.append(delta)
                        if on_event:
                            await on_event({"type": "content", "text": delta})
                    if getattr(chunk, "tool_calls", None):
                        tool_calls = chunk.tool_calls or tool_calls
                    if getattr(chunk, "usage", None):
                        usage = chunk.usage
                    if getattr(chunk, "finish_reason", None):
                        finish_reason = chunk.finish_reason
            except Exception as stream_err:
                # 已吐过部分内容才失败 → 不重试，直接抛给上层（避免重复回答）。
                # 网络异常也直接抛：它只归 LLMBridge 层处理。
                if content_parts or tool_calls or isinstance(stream_err, _NETWORK_EXC):
                    raise
                # 还没产出任何内容 → 先退回非流式整段拉取（兼容不支持 stream 的上游）。
                try:
                    resp = await client.chat(messages=messages, tools=tools_schema, **chat_kwargs)
                    _absorb_non_stream(resp)
                    did_fallback = True
                    if content_parts and on_event:
                        await on_event({"type": "content", "text": content_parts[-1]})
                    logger.debug(f"[agent_loop] stream fallback to non-stream: {stream_err}")
                    break
                except Exception as fallback_err:
                    if await _retry_or_raise(fallback_err):
                        continue
            else:
                # 流式没报错但一个 chunk 都没解析出（上游把响应当整段 JSON 返回，非 SSE）→ fallback 非流式。
                if not did_fallback and not content_parts and not tool_calls:
                    try:
                        resp = await client.chat(messages=messages, tools=tools_schema, **chat_kwargs)
                        _absorb_non_stream(resp)
                        if content_parts and on_event:
                            await on_event({"type": "content", "text": content_parts[-1]})
                        logger.debug("[agent_loop] stream produced no output, fell back to non-stream")
                    except Exception as fallback_err:
                        if await _retry_or_raise(fallback_err):
                            continue
                break  # 本轮成功，跳出重试循环

        content = "".join(content_parts)
        _accumulate_usage(usage)

        class _StreamResponse:
            __slots__ = ("content", "tool_calls", "usage", "finish_reason")
            def __init__(self):
                self.content = content
                self.tool_calls = tool_calls
                self.usage = usage
                self.finish_reason = finish_reason
        response = _StreamResponse()

        # Hook: llm_after
        if hooks.has_hooks("llm_after"):
            await hooks.trigger("llm_after", {
                "turn": turn, "response": response, "content": content,
            })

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
                await on_event({"type": "done", "usage": dict(total_usage), "model": getattr(client, "model", "") or ""})
            yield {"result": "CURRENT_TASK_DONE", "data": content}
            return

        # --- Tool dispatch ---
        handler._consecutive_empty = 0
        tool_results = []
        should_exit = False
        next_prompt = None

        # Give the batch coordinator the whole set first: a turn that asks for
        # several node commands gets one all-or-nothing approval, and the tools
        # below then execute in order against that single decision.
        if on_tool_batch is not None:
            await on_tool_batch(tool_calls)

        for index, tool_call in enumerate(tool_calls):
            function = tool_call.get("function", {})
            tool_name = function.get("name", "")
            raw_args = function.get("arguments") or "{}"
            args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args)

            # Some OpenAI-compatible upstreams omit an id.  Keep the generated id
            # on both sides of the assistant/tool pair so the next request remains
            # valid for providers that enforce tool-call correlation.
            tool_call_id = str(tool_call.get("id") or f"call_agent_{turn}_{index}")
            tool_call["id"] = tool_call_id
            tool_call.setdefault("type", "function")

            if on_event:
                await on_event({
                    "type": "tool_call", "id": tool_call_id, "name": tool_name, "args": args, "index": index,
                })

            outcome = await handler.dispatch(tool_name, args, response, index=index, tool_num=index + 1)
            last_data = outcome.data

            # Keep results structured for events/history, but send each result as
            # a standard role=tool message below instead of misclassifying it as
            # user-authored content.
            anchor = handler.build_anchor_prompt()
            result_with_anchor = {
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "args": args,
                "data": outcome.data,
            }
            tool_results.append(result_with_anchor)

            if on_event:
                await on_event({
                    "type": "tool_result", "id": tool_call_id, "name": tool_name, "data": outcome.data, "index": index,
                })

            if outcome.should_exit:
                should_exit = True
                break
            if outcome.next_prompt:
                next_prompt = outcome.next_prompt

        # 走到这里说明本轮 LLM 返回了 tool_calls 且工具已执行（无 tool_calls 的情况
        # 已在上方 no_tool 分支处理并 return）。若工具未显式给出 next_prompt，
        # 用默认续跑提示把结果喂回 LLM，避免第一次工具调用后就误判任务完成而提前结束。
        if not should_exit and not next_prompt:
            next_prompt = _DEFAULT_CONTINUE_PROMPT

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
                await on_event({"type": "done", "usage": dict(total_usage), "model": getattr(client, "model", "") or ""})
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
                await on_event({"type": "done", "usage": dict(total_usage), "model": getattr(client, "model", "") or ""})
            yield {"result": "EXITED", "data": last_data}
            return

        # Append anchor to next_prompt
        anchor = handler.build_anchor_prompt()
        if anchor:
            next_prompt += f"\n\n<anchor>\n{anchor}\n</anchor>"

        # Build assistant message. Only advertise the tool_calls we actually
        # executed and can answer — a mid-batch should_exit must not leave a
        # declared tool_call without its matching role=tool reply, which some
        # providers reject.
        executed_ids = {r["tool_call_id"] for r in tool_results}
        executed_tool_calls = [tc for tc in tool_calls if tc.get("id") in executed_ids]
        messages.append({
            "role": "assistant",
            "content": content,
            "tool_calls": executed_tool_calls,
        })
        # One standard role=tool message per executed call, in dispatch order.
        # Tool data stays attributed to the tool role instead of being folded
        # into a user message (which upstreams may treat as user-authored bulk
        # content and moderate).
        for result in tool_results:
            messages.append({
                "role": "tool",
                "tool_call_id": result["tool_call_id"],
                "name": result["tool_name"],
                "content": _serialize_tool_result(result["data"]),
            })
        # Continuation prompt is a separate user message carrying no tool data.
        messages.append({
            "role": "user",
            "content": next_prompt,
        })

    if on_event:
        await on_event({"type": "done", "usage": dict(total_usage), "model": getattr(client, "model", "") or ""})
    yield {"result": "MAX_TURNS_EXCEEDED", "data": last_data}
