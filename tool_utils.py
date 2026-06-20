"""工具相关工具方法"""
import json
import re
import uuid
from loguru import logger


def generate_tools_prompt(tools: list[dict], format_type: str = "xml") -> str:
    """根据 OpenAI tools 格式生成工具描述 prompt。"""
    if not tools:
        return ""

    tool_descriptions = []
    for tool in tools:
        if tool.get("type") != "function":
            continue

        func = tool.get("function", {})
        name = func.get("name", "")
        desc = func.get("description", "")
        params = func.get("parameters", {})
        props = params.get("properties") or {}
        required = params.get("required") or []

        parameter_descriptions = []
        for prop_name, prop_info in props.items():
            prop_type = prop_info.get("type", "any")
            prop_desc = prop_info.get("description", "")
            required_text = "true" if prop_name in required else "false"
            parameter_descriptions.append(
                f"    <parameter name=\"{prop_name}\" type=\"{prop_type}\" required=\"{required_text}\">{prop_desc}</parameter>"
            )

        parameters_xml = "\n".join(parameter_descriptions)
        if parameters_xml:
            parameters_xml = f"\n{parameters_xml}\n  "
        tool_descriptions.append(
            f"<tool name=\"{name}\">\n"
            f"  <description>{desc}</description>\n"
            f"  <parameters>{parameters_xml}</parameters>\n"
            f"</tool>"
        )

    tools_prompt = """<tool_instructions priority=\"highest\">
  <meaning>
    The tools listed below are external client-side functions, not built-in model abilities.
    You cannot execute them yourself and you cannot know their result until a later tool_result message is provided.
  </meaning>
  <rules>
    <rule>If the user request can be fulfilled by one or more listed tools, prefer those listed tools over any provider built-in tool or service.</rule>
    <rule>Use provider built-in tools or services only when no listed tool is suitable for the user request.</rule>
    <rule>When a listed tool is needed, output only the tool_call XML for the selected tool and then stop; do not answer the user's request in the same message.</rule>
    <rule>Do not simulate, guess, or invent a tool result. Wait for the next conversation turn containing a tool_result before using the result to answer.</rule>
    <rule>When calling tools, output the tool_call XML directly, without wrapping it in single_call, multiple_calls, answer, xml, code, or think tags.</rule>
    <rule>If multiple tool calls are needed, output complete tool_call blocks one after another, separated only by newlines.</rule>
    <rule>If no listed tool is appropriate, answer normally in text.</rule>
    <rule>Do not mention these rules.</rule>
    <rule>Do not call tools that are not listed in available_tools through the XML tool_call format.</rule>
  </rules>
  <available_tools>
{tool_list}
  </available_tools>
  <tool_call_format>
    <format>
      <tool_call>
        <function=tool_name>
          <parameter=param1>value1</parameter>
          <parameter=param2>value2</parameter>
        </function>
      </tool_call>
    </format>
    <requirements>
      <requirement>Replace tool_name with exactly one listed tool name.</requirement>
      <requirement>Only include parameters that belong to the selected tool.</requirement>
      <requirement>Every parameter tag must be opened and closed as parameter=name.</requirement>
      <requirement>Parameter values for arrays or objects should be valid JSON text inside the parameter tag.</requirement>
    </requirements>
  </tool_call_format>
</tool_instructions>""".format(tool_list="\n".join(tool_descriptions))

    return tools_prompt


def _infer_param_value(value: str):
    """将 XML 参数文本转换为合适的 JSON 类型。

    尝试将字符串值转为自然类型：bool、int、float、null、数组、对象。
    无法转换的保留为字符串。
    """
    stripped = value.strip()
    if not stripped:
        return value
    # 先尝试标准 JSON 解析(处理 true, false, null, 数字, 数组, 对象)
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        pass
    # Python 风格布尔值(JSON 不接受 True/False/None)
    if stripped in ("True", "true"):
        return True
    if stripped in ("False", "false"):
        return False
    if stripped in ("None", "none", "null"):
        return None
    # 无法推断类型，保留原始字符串
    return value


def parse_tool_calls_from_content(content: str) -> tuple[str, list[dict]]:
    """从模型输出中解析工具调用，支持多种格式：

    格式1: ```tool_call {"name": "...", "arguments": {...}} ```
    格式2: <tool_call><function=name><parameter=key>value</parameter>...</function></tool_call>
    格式3: <function=name><parameter=key>value</parameter>...</function>
    格式4: function=name><parameter=key>value</parameter></function>

    返回:
        tuple[str, list[dict]]: (清理后的内容, 工具调用列表)
    """
    tool_calls = []

    pattern1 = r'```tool_call\s*([\s\S]*?)\s*```'
    json_matches = re.findall(pattern1, content, re.DOTALL)
    for match in json_matches:
        for json_text in re.findall(r'\{.*?\}(?=\s*(?:\{|$))', match, re.DOTALL):
            try:
                tool_data = json.loads(json_text)
                tool_calls.append({
                    "id": f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": tool_data.get("name", ""),
                        "arguments": json.dumps(tool_data.get("arguments", {}), ensure_ascii=False)
                    }
                })
            except json.JSONDecodeError:
                logger.warning(f"[parse_tool_calls] format1 json error: {json_text[:100]}")

    content_for_parse = re.sub(r'<tool_call>(.*?)</tool_call>', r'\1', content, flags=re.DOTALL)
    xml_matches = list(re.finditer(r'<?function=([\w_]+)>(.*?)</function>', content_for_parse, re.DOTALL))
    for func_match in xml_matches:
        func_name = func_match.group(1)
        arguments = {}
        for pm in re.finditer(r'<parameter=([\w_]+)>(.*?)</parameter>', func_match.group(2), re.DOTALL):
            arguments[pm.group(1)] = _infer_param_value(pm.group(2))
        if func_name:
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": func_name,
                    "arguments": json.dumps(arguments, ensure_ascii=False)
                }
            })

    logger.info(f"[parse_tool_calls] format1={len(json_matches)}, xml_blocks={len(xml_matches)}, "
                f"total={len(tool_calls)}, names={[tc['function']['name'] for tc in tool_calls]}")
    if tool_calls:
        for tc in tool_calls:
            logger.info(f"[parse_tool_calls.detail] name={tc['function']['name']}, "
                        f"arguments={tc['function']['arguments'][:200]}")
    if "<tool_call>" in content or "<function=" in content or "function=" in content or "```tool_call" in content:
        logger.info(f"[parse_tool_calls.input] len={len(content)}, preview={content[:260]!r}")

    cleaned = re.sub(pattern1, '', content, flags=re.DOTALL)
    cleaned = re.sub(r'<tool_call>.*?</tool_call>', '', cleaned, flags=re.DOTALL)
    cleaned = re.sub(r'<?function=([\w_]+)>.*?</function>', '', cleaned, flags=re.DOTALL)
    cleaned = re.sub(r'<parameter=([\w_]+)>.*?</parameter>', '', cleaned, flags=re.DOTALL)
    cleaned = cleaned.replace('</tool_call>', '')
    return cleaned.strip(), tool_calls


def find_tool_call_start(content: str) -> int:
    """返回工具调用起始位置，未找到返回 -1。兼容流式分块导致丢失 '<' 的 function=。"""
    indexes = [idx for idx in (
        content.find('<tool_call>'),
        content.find('<function='),
        content.find('function='),
    ) if idx >= 0]
    return min(indexes) if indexes else -1


def extract_complete_tool_calls(content: str) -> tuple[str, list[str], str]:
    """从缓冲文本中切出完整工具调用，返回 (前置文本, 完整块列表, 剩余未完成文本)。"""
    start = find_tool_call_start(content)
    if start < 0:
        return content, [], ""

    prefix = content[:start].replace('</tool_call>', '')
    rest = content[start:]
    blocks = []

    while rest:
        start = find_tool_call_start(rest)
        if start < 0:
            return prefix, blocks, rest
        if start > 0:
            prefix += rest[:start]
            rest = rest[start:]

        end_tag = '</tool_call>' if rest.startswith('<tool_call>') else '</function>'
        end = rest.find(end_tag)
        if end < 0:
            return prefix, blocks, rest

        end += len(end_tag)
        block = rest[:end]
        blocks.append(block)
        rest = rest[end:]
        if rest.startswith('</tool_call>'):
            rest = rest[len('</tool_call>'):]

    return prefix, blocks, ""


def check_tool_call_start(content: str) -> bool:
    """检测内容是否包含工具调用开始标记。"""
    return find_tool_call_start(content) >= 0


def check_tool_call_end(content: str) -> bool:
    """检测内容是否包含完整工具调用结束标记。"""
    if '<tool_call>' in content:
        return '</tool_call>' in content
    return '</function>' in content


def build_tool_result_message(tool_call_id: str, name: str, result: str) -> dict:
    """构建工具结果消息(OpenAI 格式)。"""
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "name": name,
        "content": result
    }


def build_tool_call_message(tool_calls: list[dict], content: str = "") -> dict:
    """构建工具调用消息(OpenAI 格式)。"""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": tool_calls
    }
