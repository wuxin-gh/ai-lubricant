"""
OpenAI API 测试脚本
测试各种调用场景：stream、多消息体、工具调用、关闭思考、关闭搜索等
"""
import asyncio
import json
import traceback

import httpx
from openai import OpenAI


# 配置
# Kimi Code	Open AI 兼容： https://api.kimi.com/coding/v1
# Anthropic 兼容：https://api.kimi.com/coding/
BASE_URL = "https://a-ocnfniawgw.cn-shanghai.fcapp.run/v1"
API_KEY = "sk-2ke4LRNFwRoAK3WNNFRZ1zptv0Whls1XbvIMmebhRyTThT3r"  # 本地代理不需要真实key
# MODEL = "skywork-ai/skyclaw-v1-lite"  # 根据实际可用模型调整
MODEL = "claude-opus-4-6"  # 根据实际可用模型调整


def get_client():
    # proxy_url = "http://127.0.0.1:7890"
    # http_client = httpx.Client(proxy=proxy_url)
    # return OpenAI(base_url=BASE_URL, api_key=API_KEY, http_client=http_client)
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


# ============ 测试函数 ============

def test_basic_completion():
    """测试基本补全"""
    print_separator("1. 基本补全 (非流式)")
    client = get_client()

    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": "你好，请用一句话介绍你自己"}],
        stream=False
    )

    print(f"Response: {response.choices[0].message.content}")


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
    """测试多消息体（多轮对话）"""
    print_separator("3. 多消息体 (多轮对话)")
    client = get_client()

    messages = [
        {"role": "system", "content": "你是一个专业的Python编程助手"},
        {"role": "user", "content": "什么是装饰器？"},
        {"role": "assistant", "content": "装饰器是Python中一种用于修改函数行为的语法糖..."},
        {"role": "user", "content": "请给我一个简单的装饰器示例"}
    ]

    response = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        stream=False
    )

    print(f"Response: {response.choices[0].message.content}")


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
    ]

    print("\n可用测试:")
    for i, (name, _) in enumerate(tests):
        print(f"  {i}. {name}")
    print(f"  all. 运行所有测试")
    print(f"  q. 退出")

    while True:
        choice = input("\n请选择测试 (输入数字/all/q): ").strip().lower()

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


if __name__ == "__main__":
    main()
