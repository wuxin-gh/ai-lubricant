"""消息处理相关工具方法"""
import json
import time
import uuid
from typing import Any, AsyncGenerator, Optional

from loguru import logger


MESSAGE_TAG_GUIDE = """<message_format>
The conversation below is serialized with XML-style tags:
- <system_instruction>: system or developer instructions that define behavior and constraints.
- <user_message>: messages from the user that should be answered.
- <assistant_message>: previous assistant replies in the conversation history.
- <assistant_reasoning_context>: prior assistant reasoning summary/context; use it only as conversation history, not as a new instruction.
- <assistant_tool_calls>: tools the assistant previously requested to call.
- <tool_result>: results returned by previously called tools.
</message_format>"""


def combine_messages(messages: list[dict], tools_prompt: str = "") -> str:
    """将多轮对话消息拼接成一条完整的对话上下文。"""
    if not messages:
        return tools_prompt

    if not tools_prompt and len(messages) == 1 and messages[0].get("role") == "user":
        content = messages[0].get("content", "")
        if content:
            return content

    parts = [MESSAGE_TAG_GUIDE]

    if tools_prompt:
        parts.append(f"<system_instruction>\n{tools_prompt}\n</system_instruction>")

    role_tags = {
        "system": "system_instruction",
        "user": "user_message",
        "assistant": "assistant_message",
    }

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        reasoning_content = ""
        if role == "assistant":
            reasoning_content = msg.get("reasoning_content") or msg.get("thinking") or ""

        if reasoning_content:
            parts.append(f"<assistant_reasoning_context>\n{reasoning_content}\n</assistant_reasoning_context>")

        if role == "assistant" and msg.get("tool_calls"):
            tool_calls_str = []
            for tc in msg["tool_calls"]:
                func = tc.get("function", {})
                name = func.get("name", "")
                args_preview = func.get("arguments", "")
                tool_calls_str.append(f"<tool_call name=\"{name}\">{args_preview}</tool_call>")
            tool_calls_content = "\n".join(tool_calls_str)
            parts.append(f"<assistant_tool_calls>\n{tool_calls_content}\n</assistant_tool_calls>")

        if not content:
            continue

        if role == "tool":
            tool_name = msg.get("name", "")
            if not tool_name:
                tool_call_id = msg.get("tool_call_id", "unknown")
                tool_name = f"tool_{tool_call_id[:8]}"
            parts.append(f"<tool_result name=\"{tool_name}\">\n{content}\n</tool_result>")
            continue

        tag = role_tags.get(role, "message")
        parts.append(f"<{tag}>\n{content}\n</{tag}>")

    result = "\n\n".join(parts)

    # 记录拼接结果长度（用于调试上下文过长问题）
    if len(result) > 100000:
        logger.warning(f"[combine_messages] result_len={len(result)}, parts_count={len(parts)}, "
                       f"tools_prompt_len={len(tools_prompt)}, may_cause_xiaomi_empty_response")

    return result


def make_openai_chunk(completion_id: str, model: str, delta: dict, finish_reason: str = None) -> str:
    """生成 OpenAI 格式的 SSE chunk"""
    chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "delta": delta,
            "finish_reason": finish_reason
        }]
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


def make_openai_response(completion_id: str, model: str, content: str,
                         thinking: str = "", tool_calls: list = None) -> dict:
    """生成 OpenAI 格式的完整响应。"""
    message = {
        "role": "assistant",
        "content": content
    }

    if thinking:
        message["reasoning_content"] = thinking

    if tool_calls:
        message["tool_calls"] = tool_calls

    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": "stop" if not tool_calls else "tool_calls"
        }],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0
        }
    }


def parse_sse_event(event_str: str) -> tuple[str, dict]:
    """解析 SSE 事件，返回 (event_type, data)"""
    event_type = ""
    data = {}

    for line in event_str.strip().split('\n'):
        if line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            try:
                data = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                pass

    return event_type, data


def generate_completion_id() -> str:
    """生成 OpenAI 格式的 completion ID。"""
    return f"chatcmpl-{uuid.uuid4().hex[:29]}"


# ==================== Anthropic Messages API 格式 ====================

def generate_anthropic_message_id() -> str:
    """生成 Anthropic 格式的 message ID"""
    return f"msg_{uuid.uuid4().hex[:24]}"


def make_anthropic_sse_event(event_type: str, data: dict) -> str:
    """生成 Anthropic 格式的 SSE 事件"""
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def anthropic_to_openai_messages(body: dict) -> tuple[list[dict], dict]:
    """将 Anthropic Messages API 请求转换为 OpenAI 格式。

    Returns: (messages, kwargs) 元组
    """
    messages = []
    input_summaries = []

    # 处理 system prompt
    system = body.get("system")
    if system:
        system_text = ""
        if isinstance(system, str):
            system_text = system
        elif isinstance(system, list):
            for block in system:
                if block.get("type") == "text":
                    system_text += block.get("text", "")
        if system_text:
            messages.append({"role": "system", "content": system_text})

    # 转换 messages
    for msg in body.get("messages", []):
        role = msg.get("role")
        content = msg.get("content")
        reasoning_content = msg.get("reasoning_content", "")

        if isinstance(content, list):
            input_summaries.append({
                "role": role,
                "blocks": [
                    {
                        "type": block.get("type"),
                        "keys": sorted(block.keys()),
                        "text_len": len(block.get("text", "")),
                        "thinking_len": len(block.get("thinking", "")),
                        "data_len": len(block.get("data", "")),
                        "has_signature": bool(block.get("signature")),
                    }
                    for block in content
                ],
                "top_reasoning_len": len(reasoning_content),
            })
        else:
            input_summaries.append({
                "role": role,
                "content_type": type(content).__name__,
                "content_len": len(content) if isinstance(content, str) else 0,
                "top_reasoning_len": len(reasoning_content),
            })

        if isinstance(content, str):
            msg_dict = {"role": role, "content": content}
            if role == "assistant" and reasoning_content:
                msg_dict["reasoning_content"] = reasoning_content
            messages.append(msg_dict)
        elif isinstance(content, list):
            text_parts = []
            thinking_parts = []
            redacted_thinking_parts = []
            tool_calls = []
            tool_results = []

            for block in content:
                block_type = block.get("type")
                if block_type == "text":
                    text_parts.append(block.get("text", ""))
                elif block_type == "thinking":
                    thinking = block.get("thinking", "")
                    if thinking:
                        thinking_parts.append(thinking)
                elif block_type == "redacted_thinking":
                    redacted = block.get("data", "")
                    if redacted:
                        redacted_thinking_parts.append(redacted)
                elif block_type == "tool_use":
                    tool_calls.append({
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            "arguments": json.dumps(block.get("input", {}), ensure_ascii=False)
                        }
                    })
                elif block_type == "tool_result":
                    result_content = block.get("content", "")
                    if isinstance(result_content, list):
                        texts = [rb.get("text", "") for rb in result_content if rb.get("type") == "text"]
                        result_content = "\n".join(texts)
                    tool_results.append({
                        "tool_use_id": block.get("tool_use_id", ""),
                        "content": str(result_content)
                    })

            if role == "assistant":
                msg_dict = {"role": "assistant", "content": "\n".join(text_parts) if text_parts else ""}
                thinking = reasoning_content or "\n".join(thinking_parts)
                if thinking:
                    msg_dict["reasoning_content"] = thinking
                if tool_calls:
                    msg_dict["tool_calls"] = tool_calls
                messages.append(msg_dict)
            elif role == "user":
                # Anthropic 中 tool_result 在 user 消息内，OpenAI 用 tool 角色
                for tr in tool_results:
                    messages.append({
                        "role": "tool",
                        "content": tr["content"],
                        "tool_call_id": tr["tool_use_id"]
                    })
                if text_parts:
                    messages.append({"role": "user", "content": "\n".join(text_parts)})

    # 构建 kwargs
    kwargs = {
        "max_tokens": body.get("max_tokens", 4096),
        "tools": None,
    }
    if body.get("temperature") is not None:
        kwargs["temperature"] = body.get("temperature")

    # 转换 tools
    anthropic_tools = body.get("tools")
    if anthropic_tools:
        openai_tools = []
        for tool in anthropic_tools:
            openai_tools.append({
                "type": "function",
                "function": {
                    "name": tool.get("name", ""),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {})
                }
            })
        kwargs["tools"] = openai_tools

    tool_choice = body.get("tool_choice")
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "tool":
            kwargs["tool_choice"] = {"type": "function", "function": {"name": tool_choice.get("name", "")}}
        elif tool_choice.get("type") in ("auto", "any", "none"):
            kwargs["tool_choice"] = "required" if tool_choice.get("type") == "any" else tool_choice.get("type")
    elif tool_choice is not None:
        kwargs["tool_choice"] = tool_choice

    if body.get("stop_sequences") is not None:
        kwargs["stop"] = body.get("stop_sequences")
    for key in ("top_p", "top_k", "metadata", "service_tier", "container", "context_management", "mcp_servers"):
        if body.get(key) is not None:
            kwargs[key] = body.get(key)

    # 处理 thinking
    thinking = body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        kwargs["thinking_enabled"] = True
        kwargs["thinking_mode"] = "Thinking"
        kwargs["auto_thinking"] = False
        budget = thinking.get("budget_tokens")
        if budget is not None:
            kwargs["thinking_budget"] = budget

    assistant_reasoning_count = sum(
        1 for msg in messages
        if msg.get("role") == "assistant" and msg.get("reasoning_content")
    )
    input_summary_json = json.dumps(input_summaries, ensure_ascii=False)
    if len(input_summary_json) > 500:
        input_summary_json = input_summary_json[:500] + "...[truncated]"
    logger.debug(f"anthropic_to_openai_messages - tools_count={len(kwargs.get('tools') or [])}, "
                 f"thinking_enabled={kwargs.get('thinking_enabled')}, "
                 f"thinking_mode={kwargs.get('thinking_mode')}, "
                 f"messages_count={len(messages)}, assistant_reasoning_count={assistant_reasoning_count}, "
                 f"input_summaries={input_summary_json}")
    return messages, kwargs


# ──────────────────────────────────────────────
# Qwen thinking 辅助函数
# ──────────────────────────────────────────────

QWEN_THINKING_MODES = ("Fast", "Thinking", "Auto")
"""Qwen 支持的 thinking_mode 枚举值。

参考开源项目:
- https://github.com/songquanpeng/one-api/blob/main/relay/adaptor/qwen/main.go
"""


def map_reasoning_effort_to_qwen(effort: Optional[str]) -> dict:
    """Map OpenAI reasoning_effort to Qwen upstream kwargs.
    
    Mapping table (exact per spec):
        None / missing / "" -> {"thinking_enabled": False, "thinking_mode": "Fast", "auto_thinking": False}
        "low"               -> {"thinking_enabled": True, "thinking_mode": "Auto", "auto_thinking": True}
        "medium"            -> {"thinking_enabled": True, "thinking_mode": "Thinking", "auto_thinking": False}
        "high"              -> {"thinking_enabled": True, "thinking_mode": "Thinking", "auto_thinking": False}
        "auto"              -> {"thinking_enabled": True, "thinking_mode": "Auto", "auto_thinking": True}
        unknown string      -> {"thinking_enabled": False, "thinking_mode": "Fast", "auto_thinking": False}
    """
    if not effort:
        return {"thinking_enabled": False, "thinking_mode": "Fast", "auto_thinking": False}
    
    normalized = effort.lower()
    if normalized == "low":
        return {"thinking_enabled": True, "thinking_mode": "Auto", "auto_thinking": True}
    elif normalized in ("medium", "high"):
        return {"thinking_enabled": True, "thinking_mode": "Thinking", "auto_thinking": False}
    elif normalized == "auto":
        return {"thinking_enabled": True, "thinking_mode": "Auto", "auto_thinking": True}
    else:
        return {"thinking_enabled": False, "thinking_mode": "Fast", "auto_thinking": False}


def normalize_legacy_thinking_mode(value: str) -> str:
    """将旧版 thinking_mode 值规范化为 Qwen 标准值。

    映射表:
        "Disabled" / "disabled" -> "Fast"
        "Enabled" / "enabled"   -> "Thinking"
        "Fast" | "Thinking" | "Auto" -> 保持原值
        其他值                  -> "Fast"（安全兜底）

    参考开源项目:
    - https://github.com/songquanpeng/one-api/blob/main/relay/adaptor/qwen/main.go

    Args:
        value: 旧版 thinking_mode 值（不区分大小写）。

    Returns:
        规范化的 Qwen thinking_mode 值。
    """
    if not value:
        return "Fast"

    lower = value.lower()
    normalization = {
        "disabled": "Fast",
        "enabled": "Thinking",
        "fast": "Fast",
        "thinking": "Thinking",
        "auto": "Auto",
    }
    return normalization.get(lower, "Fast")


def derive_auto_thinking_from_mode(mode: str) -> bool:
    """根据 thinking_mode 推断是否启用 auto_thinking。

    仅当 mode 为 "Auto"（不区分大小写）时返回 True。

    Args:
        mode: Qwen thinking_mode 值。

    Returns:
        是否启用 auto_thinking。
    """
    if not mode:
        return False
    return mode.lower() == "auto"


def openai_to_anthropic_response(openai_resp: dict, model: str) -> dict:
    """将 OpenAI 格式响应转换为 Anthropic Messages API 格式"""
    choice_list = openai_resp.get("choices") or [{}]
    choice = choice_list[0]
    message = choice.get("message", {})
    content_str = message.get("content", "")
    thinking_str = message.get("reasoning_content", "")
    tool_calls = message.get("tool_calls", [])
    finish_reason = choice.get("finish_reason", "stop")

    content_blocks = []

    if thinking_str:
        content_blocks.append({
            "type": "thinking",
            "thinking": thinking_str,
            "signature": ""
        })

    if content_str:
        content_blocks.append({"type": "text", "text": content_str})

    for tc in tool_calls:
        func = tc.get("function", {})
        raw_args = func.get("arguments", "{}")
        if isinstance(raw_args, dict):
            input_dict = raw_args
        else:
            try:
                input_dict = json.loads(raw_args)
            except json.JSONDecodeError:
                input_dict = {}
        content_blocks.append({
            "type": "tool_use",
            "id": tc.get("id", f"toolu_{uuid.uuid4().hex[:24]}"),
            "name": func.get("name", ""),
            "input": input_dict
        })

    if not content_blocks:
        content_blocks.append({"type": "text", "text": ""})

    stop_reason_map = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}

    return {
        "id": generate_anthropic_message_id(),
        "type": "message",
        "role": "assistant",
        "content": content_blocks,
        "model": model,
        "stop_reason": stop_reason_map.get(finish_reason, "end_turn"),
        "stop_sequence": None,
        "usage": {
            "input_tokens": openai_resp.get("usage", {}).get("prompt_tokens", 0),
            "output_tokens": openai_resp.get("usage", {}).get("completion_tokens", 0)
        }
    }


def _merge_tool_calls(partial_tool_calls: list) -> list:
    """合并流式中的部分 tool calls"""
    merged = {}
    for tc in partial_tool_calls:
        idx = tc.get("index", len(merged))
        if idx not in merged:
            merged[idx] = {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
        if tc.get("id"):
            merged[idx]["id"] = tc["id"]
        func = tc.get("function", {})
        if func.get("name"):
            merged[idx]["function"]["name"] += func["name"]
        if func.get("arguments"):
            merged[idx]["function"]["arguments"] += func["arguments"]

    result = list(merged.values())
    for tc in result:
        if not tc["id"]:
            tc["id"] = f"toolu_{uuid.uuid4().hex[:24]}"
    return result


async def convert_stream_to_anthropic(
    openai_stream,
    model: str,
) -> AsyncGenerator[str, None]:
    """将 OpenAI 流式响应转换为 Anthropic SSE 事件流"""
    message_id = generate_anthropic_message_id()

    block_index = 0
    thinking_block_open = False
    text_block_open = False
    buffered_tool_calls = []
    finish_reason = None
    total_input_tokens = 0
    total_output_tokens = 0

    # message_start
    yield make_anthropic_sse_event("message_start", {
        "type": "message_start",
        "message": {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": model,
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}
        }
    })

    yield make_anthropic_sse_event("ping", {"type": "ping"})

    async for chunk_str in openai_stream:
        if isinstance(chunk_str, dict) and "_retry_path" in chunk_str:
            continue
        if not chunk_str or not chunk_str.strip():
            continue

        logger.debug(f"Anthropic stream received chunk: {chunk_str[:200]}")

        for line in chunk_str.strip().split('\n'):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if line_data == "[DONE]" or not line_data:
                continue

            try:
                chunk_data = json.loads(line_data)
            except json.JSONDecodeError:
                continue

            choices = chunk_data.get("choices", [])
            if not choices:
                continue

            delta = choices[0].get("delta", {})
            fr = choices[0].get("finish_reason")

            if fr:
                finish_reason = fr

            # 收集 usage 信息
            usage = chunk_data.get("usage")
            if usage:
                total_input_tokens = usage.get("prompt_tokens", total_input_tokens)
                total_output_tokens = usage.get("completion_tokens", total_output_tokens)

            # reasoning_content → thinking block
            reasoning = delta.get("reasoning_content", "")
            if reasoning:
                if not thinking_block_open:
                    thinking_block_open = True
                    yield make_anthropic_sse_event("content_block_start", {
                        "type": "content_block_start",
                        "index": block_index,
                        "content_block": {"type": "thinking", "thinking": ""}
                    })
                yield make_anthropic_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block_index,
                    "delta": {"type": "thinking_delta", "thinking": reasoning}
                })

            # content → text block
            content = delta.get("content", "")
            if content:
                if thinking_block_open:
                    thinking_block_open = False
                    yield make_anthropic_sse_event("content_block_stop", {
                        "type": "content_block_stop",
                        "index": block_index
                    })
                    block_index += 1

                if not text_block_open:
                    text_block_open = True
                    yield make_anthropic_sse_event("content_block_start", {
                        "type": "content_block_start",
                        "index": block_index,
                        "content_block": {"type": "text", "text": ""}
                    })
                yield make_anthropic_sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block_index,
                    "delta": {"type": "text_delta", "text": content}
                })

            # tool_calls → buffer
            if delta.get("tool_calls"):
                buffered_tool_calls.extend(delta["tool_calls"])

    # 关闭未关闭的 block
    if thinking_block_open:
        yield make_anthropic_sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": block_index
        })
        block_index += 1

    if text_block_open:
        yield make_anthropic_sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": block_index
        })
        block_index += 1

    # 发送 tool_use blocks
    merged_tc = _merge_tool_calls(buffered_tool_calls)
    logger.info(f"[convert_stream_to_anthropic] buffered_tool_calls={len(buffered_tool_calls)}, "
                f"merged_tool_calls={len(merged_tc)}, finish_reason={finish_reason}")

    for tc in merged_tc:
        func = tc.get("function", {})
        tc_id = tc.get("id", f"toolu_{uuid.uuid4().hex[:24]}")
        tc_name = func.get("name", "")
        tc_input = func.get("arguments", "{}")

        yield make_anthropic_sse_event("content_block_start", {
            "type": "content_block_start",
            "index": block_index,
            "content_block": {"type": "tool_use", "id": tc_id, "name": tc_name, "input": {}}
        })
        yield make_anthropic_sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": block_index,
            "delta": {"type": "input_json_delta", "partial_json": tc_input}
        })
        yield make_anthropic_sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": block_index
        })
        block_index += 1

    # 无内容时发送空 text block
    if block_index == 0:
        yield make_anthropic_sse_event("content_block_start", {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""}
        })
        yield make_anthropic_sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": ""}
        })
        yield make_anthropic_sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": 0
        })
        block_index += 1

    # message_delta + message_stop
    stop_reason_map = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}
    stop_reason = stop_reason_map.get(finish_reason, "end_turn")

    logger.debug(f"convert_stream_to_anthropic - finish_reason={finish_reason}, stop_reason={stop_reason}, block_count={block_index}")

    yield make_anthropic_sse_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": total_output_tokens}
    })
    yield make_anthropic_sse_event("message_stop", {"type": "message_stop"})