"""工具相关工具方法"""
import json
import re
import uuid
from loguru import logger


def generate_tools_prompt(tools: list[dict]) -> str:
    """根据 OpenAI tools 格式生成工具描述 prompt。"""
    if not tools:
        return ""

    tool_descriptions = []
    for i, tool in enumerate(tools):
        if tool.get("type") == "function":
            func = tool.get("function", {})
            name = func.get("name", "")
            desc = func.get("description", "")
            params = func.get("parameters", {})

            params_desc = ""
            if params:
                props = params.get("properties", {})
                required = params.get("required", [])
                for prop_name, prop_info in props.items():
                    prop_type = prop_info.get("type", "any")
                    prop_desc = prop_info.get("description", "")
                    req_mark = " (必需)" if prop_name in required else " (可选)"
                    params_desc += f"    - {prop_name}: {prop_type}{req_mark} - {prop_desc}\n"

            tool_descriptions.append(f"{i+1}. {name}: {desc}\n   参数:\n{params_desc}")

    tools_prompt = """你可以使用以下工具来帮助回答问题：

{tool_list}

当你需要使用工具时，请严格按照以下 JSON 格式输出，不要输出其他内容：
```tool_call
{{"name": "工具名称", "arguments": {{参数对象}}}}
```

重要规则：
1. 如果需要调用工具，必须使用上述格式，不要输出其他内容
2. 参数必须是有效的 JSON 格式
3. 如果不需要调用工具，直接回答用户问题即可
4. 可以同时调用多个工具，每个工具调用单独一行
""".format(tool_list="\n".join(tool_descriptions))

    return tools_prompt


def parse_tool_calls_from_content(content: str) -> tuple[str, list[dict]]:
    """从模型输出中解析工具调用。

    返回:
        tuple[str, list[dict]]: (清理后的内容, 工具调用列表)
    """
    tool_calls = []
    pattern = r'```tool_call\s*(\{.*?\})\s*```'
    matches = re.findall(pattern, content, re.DOTALL)

    for i, match in enumerate(matches):
        try:
            tool_data = json.loads(match)
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": tool_data.get("name", ""),
                    "arguments": json.dumps(tool_data.get("arguments", {}))
                }
            })
        except json.JSONDecodeError:
            logger.warning(f"无法解析工具调用: {match}")
            continue

    cleaned_content = re.sub(pattern, '', content, flags=re.DOTALL).strip()
    return cleaned_content, tool_calls


def build_tool_result_message(tool_call_id: str, name: str, result: str) -> dict:
    """构建工具结果消息（OpenAI 格式）。"""
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "name": name,
        "content": result
    }


def build_tool_call_message(tool_calls: list[dict], content: str = "") -> dict:
    """构建工具调用消息（OpenAI 格式）。"""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": tool_calls
    }