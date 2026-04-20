"""消息处理相关工具方法"""
import json
import time
import uuid


def combine_messages(messages: list[dict], tools_prompt: str = "") -> str:
    """将多轮对话消息拼接成一条完整的对话上下文。"""
    if not messages:
        return tools_prompt

    parts = []

    if tools_prompt:
        parts.append(f"[系统]: {tools_prompt}")

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if not content:
            continue

        if role == "assistant" and msg.get("tool_calls"):
            tool_calls_str = []
            for tc in msg["tool_calls"]:
                func = tc.get("function", {})
                tool_calls_str.append(f"{func.get('name', '')}({func.get('arguments', '')})")
            content = f"[工具调用: {', '.join(tool_calls_str)}]"

        if role == "tool":
            tool_name = msg.get("name", "unknown")
            content = f"[工具结果({tool_name}): {content}]"

        role_name = {"user": "用户", "assistant": "助手", "system": "系统", "tool": "工具"}.get(role, role)
        parts.append(f"[{role_name}]: {content}")

    return "\n\n".join(parts)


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