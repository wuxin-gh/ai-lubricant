"""
OpenAI API 测试脚本
测试各种调用场景：stream、多消息体、工具调用、关闭思考、关闭搜索等
"""
import asyncio
import json
import time
import traceback

from openai import OpenAI


# 配置
BASE_URL = "http://127.0.0.1:8001/v1"
API_KEY = "sk-ant-m03-7y9X2wPq5zL1n8k4J6vR0tB9"  # 本地代理不需要真实key
# API_KEY = "sk-JvKvSGOnvSiREb9YPoPEZ3vspblpDB8QXuS0HcQq8F5gJUfB"  # 本地代理不需要真实key
# BASE_URL = "https://yyds.215.im/v1"
# BASE_URL = 'https://newapi.grep.dpdns.org/v1'
MODEL = "agnes-1.5-flash"  # 根据实际可用模型调整
MODEL = "opus"  # 根据实际可用模型调整
# MODEL = "test"  # 根据实际可用模型调整
# MODEL = "glm-5"  # 根据实际可用模型调整
# MODEL = "qwen3.6-max-preview"  # 根据实际可用模型调整
# IMAGE_MODEL = "gpt-image-2"

def get_client():
    return OpenAI(base_url=BASE_URL, api_key=API_KEY)


def print_separator(title):
    print("\n" + "=" * 60)
    print(f"  {title}")
    print("=" * 60)


def format_tool_call_arguments(arguments):
    if arguments is None:
        return "None"
    if isinstance(arguments, str):
        try:
            return json.dumps(json.loads(arguments), ensure_ascii=False, indent=2)
        except Exception:
            return arguments
    try:
        return json.dumps(arguments, ensure_ascii=False, indent=2)
    except Exception:
        return str(arguments)


def print_tool_calls(tool_calls):
    if not tool_calls:
        print("No tool calls detected")
        return

    print("Tool calls detected:")
    for i, tc in enumerate(tool_calls, 1):
        func = tc.function
        print(f"  [{i}] ID: {getattr(tc, 'id', None)}")
        print(f"      Function: {getattr(func, 'name', None)}")
        print(f"      Arguments: {format_tool_call_arguments(getattr(func, 'arguments', None))}")


def print_chat_response(response):
    message = response.choices[0].message
    print(f"Content: {message.content}")
    reasoning = getattr(message, 'reasoning_content', None)
    if reasoning:
        print(f"Reasoning: {reasoning[:800]}{'...' if len(reasoning) > 800 else ''}")
    if message.tool_calls:
        print_tool_calls(message.tool_calls)


# ============ 测试函数 ============

def test_basic_completion():
    """测试基本补全"""
    print_separator("1. 基本补全 (非流式)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "请介绍下自己"}],
        stream=False
    )

    print(f"Response: {response.choices[0].message.content}")
    print(response)


def test_stream_completion():
    """测试流式补全"""
    print_separator("2. 流式补全 (Stream)")
    client = get_client()

    stream = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "请写一首关于春天的短诗"}],
        stream=True
    )

    print("Stream response: ", end="")
    for chunk in stream:
        if len(chunk.choices) == 0:
            continue
        if chunk.choices[0].delta.content:
            print(chunk.choices[0].delta.content, end="", flush=True)
    print()


def test_multi_messages():
    """测试多消息体（多轮对话）—— 通过让模型复述前文中的私密信息来验证历史确实被透传"""
    print_separator("3. 多消息体 (多轮对话)")
    client = get_client()

    # 用一个上游不可能凭空猜到的暗号 + 数字，保证只能依赖历史回答出来
    secret_code = "Sisyphus-42"
    favorite_number = "7391"

    messages = [
        {"role": "system", "content": "你是一个严谨的助手，必须如实复述用户在历史消息中提到的信息，不要编造。"},
        {"role": "user", "content": f"请记住：我的项目代号是 {secret_code}，我的幸运数字是 {favorite_number}。"},
        {"role": "assistant", "content": f"好的，我已经记住你的项目代号是 {secret_code}，幸运数字是 {favorite_number}。"},
        {"role": "user", "content": "请只用一句话回答：我刚才告诉你的项目代号和幸运数字分别是什么？直接给出值即可，不要解释。"}
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        stream=False,
        temperature=0,
    )

    answer = response.choices[0].message.content or ""
    print(f"Response: {answer}")

    code_ok = secret_code in answer
    num_ok = favorite_number in answer
    print(f"  ↳ 历史信号 项目代号={secret_code!r} 命中: {code_ok}")
    print(f"  ↳ 历史信号 幸运数字={favorite_number!r} 命中: {num_ok}")

    if code_ok and num_ok:
        print("✅ 多轮上下文透传 OK，模型成功复述历史消息中的私密信息")
    else:
        missing = [n for n, ok in (("项目代号", code_ok), ("幸运数字", num_ok)) if not ok]
        raise AssertionError(f"多轮上下文校验失败：模型未复述出 {missing}，可能历史消息未被透传给上游")


def test_tool_call():
    """测试工具调用"""
    print_separator("4. 工具调用 (Tool Call)")
    client = get_client()

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气信息",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称，如：北京、上海"
                        },
                        "unit": {
                            "type": "string",
                            "enum": ["celsius", "fahrenheit"],
                            "description": "温度单位"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "今天北京天气怎么样？"}],
        tools=tools,
        tool_choice="auto",
        stream=False
    )

    message = response.choices[0].message
    if message.tool_calls:
        print_tool_calls(message.tool_calls)
    else:
        print(f"Response: {message.content}")


def test_tool_call_stream():
    """测试工具调用（流式）"""
    print_separator("5. 工具调用 (Stream)")
    client = get_client()

    tools = [
        {
            "type": "function",
            "function": {
                "name": "calculate",
                "description": "执行数学计算",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": "数学表达式，如：2+3*4"
                        }
                    },
                    "required": ["expression"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气信息",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称"
                        },
                        "unit": {
                            "type": "string",
                            "enum": ["celsius", "fahrenheit"],
                            "description": "温度单位"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]

    stream = client.chat.completions.create(
        model=MODEL,
        messages=[{
            "role": "user",
            "content": "先帮我计算 123 * 456，再查询北京今天天气。请优先使用工具完成。"
        }],
        tools=tools,
        tool_choice="auto",
        stream=True
    )

    print("Stream response: ", end="")
    tool_calls = []
    for chunk in stream:
        if len(chunk.choices) == 0:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            print(delta.content, end="", flush=True)
        if delta.tool_calls:
            tool_calls.extend(delta.tool_calls)

    print()
    if tool_calls:
        print_tool_calls(tool_calls)


def test_multi_tool_call():
    """测试多工具调用（非流式）"""
    print_separator("6. 多工具调用 (Non-Stream)")
    client = get_client()

    tools = [
        {
            "type": "function",
            "function": {
                "name": "calculate",
                "description": "执行数学计算",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": "数学表达式，如：2+3*4"
                        }
                    },
                    "required": ["expression"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气信息",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称"
                        },
                        "unit": {
                            "type": "string",
                            "enum": ["celsius", "fahrenheit"],
                            "description": "温度单位"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{
            "role": "user",
            "content": "先帮我计算 123 * 456，再查询北京今天天气。请优先使用工具完成。"
        }],
        tools=tools,
        tool_choice="auto",
        stream=False
    )

    message = response.choices[0].message
    if message.tool_calls:
        print_tool_calls(message.tool_calls)
    else:
        print(f"Response: {message.content}")


def test_thinking_disabled():
    """测试关闭思考"""
    print_separator("6. 关闭思考 (thinking_mode=Disabled)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "请解释一下相对论的基本原理"}],
        stream=False,
        extra_body={
            "thinking_mode": "Disabled",
            "thinking_enabled": False
        }
    )

    message = response.choices[0].message
    print(f"Content: {message.content}")
    if hasattr(message, 'reasoning_content') and message.reasoning_content:
        print(f"Reasoning: {message.reasoning_content[:200]}...")
    else:
        print("No reasoning content (thinking disabled)")


def test_thinking_enabled():
    """测试开启思考"""
    print_separator("7. 开启思考 (thinking_mode=Enabled)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "如果一个房间里有100个人，每人平均认识其中50人，那么房间里最少有多少对互相认识的人？"}],
        stream=False,
        extra_body={
            "thinking_mode": "Enabled",
            "thinking_enabled": True,
            "thinking_format": "summary"
        }
    )

    message = response.choices[0].message
    print(f"Content: {message.content}")
    if hasattr(message, 'reasoning_content') and message.reasoning_content:
        print(f"Reasoning: {message.reasoning_content[:500]}...")


def test_search_disabled():
    """测试关闭搜索"""
    print_separator("8. 关闭搜索 (auto_search=False)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "今天新闻头条是什么？"}],
        stream=False,
        extra_body={
            "auto_search": False,
            "research_mode": "normal"
        }
    )

    print(f"Response: {response.choices[0].message.content}")


def test_search_enabled():
    """测试开启搜索"""
    print_separator("9. 开启搜索 (auto_search=True)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "2024年奥运会金牌榜前三名是哪些国家？"}],
        stream=False,
        extra_body={
            "auto_search": True,
            "research_mode": "normal"
        }
    )

    print(f"Response: {response.choices[0].message.content}")


def test_deep_research():
    """测试深度研究模式"""
    print_separator("10. 深度研究模式 (research_mode=deep)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "分析一下人工智能在医疗领域的应用现状和未来趋势"}],
        stream=False,
        extra_body={
            "auto_search": True,
            "research_mode": "deep"
        }
    )

    print(f"Response: {response.choices[0].message.content}")


def test_thinking_stream():
    """测试思考模式（流式）"""
    print_separator("11. 思考模式 (Stream)")
    client = get_client()

    stream = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "请计算 1+2+3+...+100 等于多少，并说明计算方法"}],
        stream=True,
        extra_body={
            "thinking_mode": "Enabled",
            "thinking_enabled": True
        }
    )

    print("Stream response:")
    for chunk in stream:
        delta = chunk.choices[0].delta
        if hasattr(delta, 'reasoning_content') and delta.reasoning_content:
            print(f"[Thinking] {delta.reasoning_content}", end="", flush=True)
        if delta.content:
            print(f"[Content] {delta.content}", end="", flush=True)
    print()


def test_combined_features():
    """测试组合功能：多工具调用 + 思考 + 流式"""
    print_separator("13. 组合功能 (Multi Tool + Thinking + Stream)")
    client = get_client()

    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_web",
                "description": "搜索网页内容",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词"
                        }
                    },
                    "required": ["query"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "calculate",
                "description": "执行数学计算",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": "数学表达式"
                        }
                    },
                    "required": ["expression"]
                }
            }
        }
    ]

    stream = client.chat.completions.create(
        model=MODEL,
        messages=[{
            "role": "user",
            "content": "先帮我计算 2024 * 12，再搜索一下 Python 最新稳定版本。"
        }],
        tools=tools,
        stream=True,
        extra_body={
            "thinking_mode": "Enabled",
            "thinking_enabled": True
        }
    )

    print("Stream response:")
    tool_calls = []
    for chunk in stream:
        if len(chunk.choices) == 0:
            continue
        delta = chunk.choices[0].delta
        if hasattr(delta, 'reasoning_content') and delta.reasoning_content:
            print(f"[Thinking] {delta.reasoning_content}", end="", flush=True)
        if delta.content:
            print(f"[Content] {delta.content}", end="", flush=True)
        if delta.tool_calls:
            tool_calls.extend(delta.tool_calls)

    print()
    if tool_calls:
        print_tool_calls(tool_calls)


def test_list_models():
    """测试模型列表"""
    print_separator("0. 模型列表")
    client = get_client()

    models = client.models.list()
    print("Available models:")
    for model in models.data:
        print(f"  - {model.id}")


def test_image_generation():
    """测试图片生成"""
    print_separator("14. 图片生成")
    client = get_client()

    response = client.images.generate(
        model=IMAGE_MODEL,
        prompt="A serene landscape with mountains and a lake at sunset",
        size="1024x1024",
        quality="standard",
        n=1,
        response_format="url"
    )

    print(f"Created: {response.created}")
    for i, img in enumerate(response.data):
        url = img.url
        print(f"  [{i}] url={url[:100]}..." if len(url) > 100 else f"  [{i}] url={url}")


def test_image_generation_b64():
    """测试图片生成 (b64_json)"""
    print_separator("15. 图片生成 (b64_json)")
    client = get_client()

    response = client.images.generate(
        model=IMAGE_MODEL,
        prompt="A cute cat sitting on a desk",
        size="1024x1024",
        quality="standard",
        n=1,
        response_format="b64_json"
    )

    print(f"Created: {response.created}")
    for i, img in enumerate(response.data):
        b64 = img.b64_json or ""
        print(f"  [{i}] b64_json len={len(b64)}, preview={b64[:50]}...")


def test_system_variants():
    """测试 system 字段和 system 消息变体"""
    print_separator("16. System 变体")
    client = get_client()

    cases = [
        (
            "简短 system",
            [
                {"role": "system", "content": "你是一个严谨的中文技术助手，回答必须简洁。"},
                {"role": "user", "content": "用两句话说明什么是 API 网关。"},
            ],
        ),
        (
            "多段 system 内容",
            [
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": "你负责检查请求字段兼容性。"},
                        {"type": "text", "text": "输出格式固定为：结论、依据、风险。"},
                    ],
                },
                {"role": "user", "content": "判断 max_tokens 与 temperature 是否属于应透传字段。"},
            ],
        ),
    ]

    for name, messages in cases:
        print(f"\n-- {name} --")
        response = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            stream=False,
        )
        print_chat_response(response)


def test_diverse_message_content():
    """测试字符串、分段文本、工具调用结果等多样 messages"""
    print_separator("17. 多样 messages 内容")
    client = get_client()

    messages = [
        {"role": "system", "content": "你是请求兼容性测试助手。"},
        {"role": "user", "content": [
            {"type": "text", "text": "第一段：请记住项目名 ai-lubricant。"},
            {"type": "text", "text": "第二段：请后续只输出要点。"},
        ]},
        {"role": "assistant", "content": "已记住：项目名 ai-lubricant；后续只输出要点。"},
        {"role": "user", "content": "现在用三点总结这个项目的请求日志字段。"},
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        stream=False,
    )
    print_chat_response(response)


def test_tool_result_messages():
    """测试上一轮工具调用和 tool 结果消息"""
    print_separator("18. Tool Call + Tool Result Messages")
    client = get_client()

    messages = [
        {"role": "system", "content": "你会根据工具结果回答，不要编造工具结果之外的数据。"},
        {"role": "user", "content": "北京和上海今天分别多少度？"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_weather_beijing",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": json.dumps({"city": "北京"}, ensure_ascii=False)},
                },
                {
                    "id": "call_weather_shanghai",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": json.dumps({"city": "上海"}, ensure_ascii=False)},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_weather_beijing", "content": json.dumps({"city": "北京", "temperature": "12℃", "condition": "晴"}, ensure_ascii=False)},
        {"role": "tool", "tool_call_id": "call_weather_shanghai", "content": json.dumps({"city": "上海", "temperature": "18℃", "condition": "多云"}, ensure_ascii=False)},
        {"role": "user", "content": "请基于工具结果给出简短对比。"},
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        stream=False,
    )
    print_chat_response(response)


def test_thinking_variants():
    """测试多种 thinking 入参形式"""
    print_separator("19. Thinking 参数变体")
    client = get_client()

    cases = [
        ("thinking_enabled + budget", {"thinking_enabled": True, "thinking_budget": 1024}),
        ("thinking object enabled", {"thinking": {"type": "enabled", "budget_tokens": 1024}}),
        ("reasoning effort high", {"reasoning_effort": "high"}),
        ("auto thinking", {"auto_thinking": True, "thinking_format": "summary"}),
        ("disabled", {"thinking_enabled": False, "thinking_mode": "Disabled"}),
    ]

    for name, extra_body in cases:
        print(f"\n-- {name} --")
        response = client.chat.completions.create(
            model=MODEL,
            messages=[{"role": "user", "content": "比较 9.11 和 9.9 哪个数字更大，并说明判断依据。"}],
            stream=False,
            extra_body=extra_body,
        )
        print_chat_response(response)


def test_context_management():
    """测试 context_management 透传"""
    print_separator("20. Context Management")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "你是上下文管理测试助手。"},
            {"role": "user", "content": "请记住：A=请求体，B=渠道请求体，C=渠道响应体。"},
            {"role": "assistant", "content": "已记住 A/B/C 的含义。"},
            {"role": "user", "content": "现在只回答 B 是什么。"},
        ],
        stream=False,
        extra_body={
            "context_management": {
                "edits": [
                    {"type": "clear_tool_uses_20250919", "trigger": {"type": "input_tokens", "value": 20000}},
                ]
            },
            "metadata": {"test_case": "context_management"},
        },
    )
    print_chat_response(response)


def test_previous_reasoning_context():
    """测试上一轮思考内容作为上下文传入"""
    print_separator("21. 上一轮思考内容上下文")
    client = get_client()

    messages = [
        {"role": "system", "content": "你是推理上下文兼容性测试助手。"},
        {"role": "user", "content": "计算 17 * 23，并解释方法。"},
        {
            "role": "assistant",
            "content": "17 * 23 = 391。",
            "reasoning_content": "上一轮思考：把 23 拆成 20+3，17*20=340，17*3=51，总和 391。",
        },
        {"role": "user", "content": "沿用上一轮思路，计算 17 * 24，只输出最终结果和一句方法。"},
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        stream=False,
        extra_body={
            "thinking_enabled": True,
            "thinking_mode": "Enabled",
        },
    )
    print_chat_response(response)


def test_previous_reasoning_stream():
    """测试上一轮思考内容 + 流式 thinking"""
    print_separator("22. 上一轮思考内容 + Stream")
    client = get_client()

    stream = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "你是推理上下文兼容性测试助手。"},
            {"role": "user", "content": "判断 3.14 和 3.2 哪个更大。"},
            {
                "role": "assistant",
                "content": "3.2 更大。",
                "reasoning_content": "上一轮思考：对齐小数位，3.14 与 3.20 比较，所以 3.20 更大。",
            },
            {"role": "user", "content": "沿用这个比较方式，判断 5.09 和 5.1 哪个更大。"},
        ],
        stream=True,
        extra_body={"thinking_enabled": True, "thinking_mode": "Enabled"},
    )

    for chunk in stream:
        if len(chunk.choices) == 0:
            continue
        delta = chunk.choices[0].delta
        reasoning = getattr(delta, 'reasoning_content', None)
        if reasoning:
            print(f"[Thinking] {reasoning}", end="", flush=True)
        if delta.content:
            print(f"[Content] {delta.content}", end="", flush=True)
    print()


# ============ 主函数 ============

def main():
    """运行所有测试"""
    print("\n" + "=" * 60)
    print("  OpenAI API 测试脚本")
    print("  服务地址: " + BASE_URL)
    print("=" * 60)

    tests = [
        ("模型列表", test_list_models),
        ("基本补全", test_basic_completion),
        ("流式补全", test_stream_completion),
        ("多消息体", test_multi_messages),
        ("工具调用(非流式)", test_tool_call),
        ("工具调用(流式)", test_tool_call_stream),
        ("多工具调用(非流式)", test_multi_tool_call),
        ("关闭思考", test_thinking_disabled),
        ("开启思考", test_thinking_enabled),
        ("关闭搜索", test_search_disabled),
        ("开启搜索", test_search_enabled),
        ("深度研究", test_deep_research),
        ("思考模式(流式)", test_thinking_stream),
        ("组合功能", test_combined_features),
        ("图片生成", test_image_generation),
        ("图片生成(b64_json)", test_image_generation_b64),
        ("System 变体", test_system_variants),
        ("多样 messages 内容", test_diverse_message_content),
        ("Tool Result Messages", test_tool_result_messages),
        ("Thinking 参数变体", test_thinking_variants),
        ("Context Management", test_context_management),
        ("上一轮思考内容上下文", test_previous_reasoning_context),
        ("上一轮思考内容+Stream", test_previous_reasoning_stream),
    ]

    print("\n可用测试:")
    for i, (name, _) in enumerate(tests):
        print(f"  {i}. {name}")
    print(f"  all. 运行所有测试")
    print(f"  q. 退出")

    while True:
        choice = input("\n请选择测试 (输入数字/all/q): ").strip().lower()
        start_time = time.time()

        if choice == 'q':
            print("退出测试")
            break
        elif choice == 'all':
            for name, func in tests:
                try:
                    func()
                except Exception as e:
                    print(f"Error: {traceback.format_exc()}")
        else:
            try:
                idx = int(choice)
                if 0 <= idx < len(tests):
                    name, func = tests[idx]
                    try:
                        func()
                    except Exception as e:
                        print(f"Error: {e}")
                else:
                    print("无效选择")
            except ValueError:
                print("无效输入")
        print(f"\n测试耗时: {time.time() - start_time:.2f} 秒")


if __name__ == "__main__":
    main()
