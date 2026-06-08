import json

import tiktoken


def count_tools_tokens_calibrated(tools: list, encoding) -> int:
    """
    深度校准的 Tools Token 本地计算器
    完美补全了 OpenAI 转换机制引入的固定开销
    """
    if not tools:
        return 0

    tool_text_pure = ""
    for tool in tools:
        if tool.get("type") == "function":
            func = tool.get("function", {})
            # 1. 抽取核心字串
            tool_text_pure += func.get("name", "")
            tool_text_pure += func.get("description", "")

            params = func.get("parameters", {})
            properties = params.get("properties", {})
            for param_name, param_info in properties.items():
                tool_text_pure += param_name
                if isinstance(param_info, dict):
                    tool_text_pure += param_info.get("type", "")
                    tool_text_pure += param_info.get("description", "")
                    if "enum" in param_info:
                        tool_text_pure += str(param_info["enum"])

            tool_text_pure += "".join(params.get("required", []))

    # 核心字段基础 Token
    base_tokens = len(encoding.encode(tool_text_pure))

    # 核心修正：
    # 1. 全局系统注入：模型发现包含 tools 时，系统提示词自动插入 "You have access to the following tools:..." 等声明，固定损耗约 32 个 Token
    # 2. 单个函数结构损耗：每个 Function 定义转化为底层框架时，其标点、括号及类型定义占用的系统结构词，每个函数固定产生约 16 个 Token 的框架损耗
    global_overhead = 32
    per_function_overhead = len(tools) * 16

    return base_tokens + global_overhead + per_function_overhead


def count_calibrated_request_tokens(messages: list, tools: list = None, model: str = "gpt-4o") -> int:
    # 自动识别最新的编码器 (GPT-5/5.5/4o 系列皆为 o200k_base)
    try:
        if model in ["gpt-5.5", "gpt-5", "gpt-4o"]:
            encoding = tiktoken.get_encoding("o200k_base")
        else:
            encoding = tiktoken.encoding_for_model(model)
    except Exception:
        encoding = tiktoken.get_encoding("o200k_base")

    # 1. 计算标准 Messages
    tokens_per_message = 3
    tokens_per_name = 1
    message_tokens = 0

    for message in messages:
        message_tokens += tokens_per_message
        for key, value in message.items():
            message_tokens += len(encoding.encode(str(value)))
            if key == "name":
                message_tokens += tokens_per_name

    message_tokens += 3  # 最后的助理引导符损耗 (assistant priming)

    # 2. 计算精准校准后的 Tools
    tools_tokens = count_tools_tokens_calibrated(tools, encoding)

    return message_tokens + tools_tokens


# ==========================================
# 模拟包含 Messages + Tools 的 GPT-5.5 标准请求体
# ==========================================
if __name__ == "__main__":
    json_file = "test_data/1.json"
    with open(json_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    request_messages = data['messages']

    request_tools = data['tools']

    # 执行计算
    predicted_tokens = count_calibrated_request_tokens(
        messages=request_messages,
        tools=request_tools,
        model="gpt-5.5"
    )

    print(f"预计请求体总计消耗 Token 数量: {predicted_tokens}")

