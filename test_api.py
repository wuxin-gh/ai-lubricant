"""
测试脚本 - 使用 OpenAI 库测试 Qwen Reverse Proxy API
"""
from openai import OpenAI

# 创建客户端，指向本地服务
client = OpenAI(
    api_key="sk_cvTVDxYvlgUwChd6F8Xi0Uq2N5PRYJBIMo8GSoSPVks",  # 可以是任意值，服务端不验证
    base_url="https://api.jiekou.ai/openai/v1"
)

model = 'claude-opus-4-7'


def test_list_models():
    """测试获取模型列表"""
    print("=" * 50)
    print("测试: 获取模型列表")
    print("=" * 50)

    models = client.models.list()
    print(f"可用模型数量: {len(models.data)}")
    for model in models.data:
        print(f"  - {model.id}")
    print()


def test_chat_completion():
    """测试非流式对话"""
    print("=" * 50)
    print("测试: 非流式对话")
    print("=" * 50)
    messages = [
        {"role": "user", "content": "你好，请用一句话介绍你自己。"}
    ]
    print(messages)
    print("=" * 50)

    response = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=False
    )

    print(f"模型: {response.model}")
    print(f"回复: {response.choices[0].message.content}")
    print()


def test_chat_completion_stream():
    """测试流式对话"""
    print("=" * 50)
    print("测试: 流式对话")
    print("=" * 50)
    messages = [
            {"role": "user", "content": "请写一首关于春天的短诗，四句话即可。"}
        ]
    print(messages)
    print("=" * 50)

    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=True
    )

    print("回复: ", end="", flush=True)
    for chunk in stream:
        if chunk.choices[0].delta.content:
            print(chunk.choices[0].delta.content, end="", flush=True)
    print("\n")


def test_multi_turn_conversation():
    """测试多轮对话（客户端管理对话历史，服务端拼接发送）"""
    print("=" * 50)
    print("测试: 多轮对话（消息拼接模式）")
    print("=" * 50)

    # 客户端维护完整的对话历史
    messages = []

    # 第一轮对话
    messages.append({"role": "user", "content": "我叫小明，今年25岁"})
    print(f"第一轮消息: {[m['content'] for m in messages]}")

    response1 = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=False
    )
    assistant_msg1 = response1.choices[0].message.content
    messages.append({"role": "assistant", "content": assistant_msg1})
    print(f"回复: {assistant_msg1}")
    print()

    # 第二轮对话（客户端传入完整历史）
    messages.append({"role": "user", "content": "我住在北京"})
    print(f"第二轮消息: {[m.get('role', '') + ': ' + m.get('content', '')[:20] for m in messages]}")

    response2 = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=False
    )
    assistant_msg2 = response2.choices[0].message.content
    messages.append({"role": "assistant", "content": assistant_msg2})
    print(f"回复: {assistant_msg2}")
    print()

    # 第三轮对话（测试上下文记忆）
    messages.append({"role": "user", "content": "根据我们之前的对话，请总结一下我的个人信息"})
    print(f"第三轮消息: {[m.get('role', '') + ': ' + m.get('content', '')[:20] for m in messages]}")

    response3 = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=False
    )
    assistant_msg3 = response3.choices[0].message.content
    messages.append({"role": "assistant", "content": assistant_msg3})
    print(f"回复: {assistant_msg3}")
    print()


def test_multi_turn_stream():
    """测试多轮对话（流式输出）"""
    print("=" * 50)
    print("测试: 多轮对话（流式输出）")
    print("=" * 50)

    messages = []

    # 第一轮
    messages.append({"role": "user", "content": "讲一个关于小猫的故事开头"})
    print(f"用户: {messages[-1]['content']}")

    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=True
    )
    print("助手: ", end="", flush=True)
    assistant_content = ""
    for chunk in stream:
        if chunk.choices[0].delta.content:
            content = chunk.choices[0].delta.content
            print(content, end="", flush=True)
            assistant_content += content
    print("\n")
    messages.append({"role": "assistant", "content": assistant_content})

    # 第二轮（继续故事）
    messages.append({"role": "user", "content": "继续这个故事，加入一只小狗"})
    print(f"用户: {messages[-1]['content']}")

    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        stream=True
    )
    print("助手: ", end="", flush=True)
    assistant_content = ""
    for chunk in stream:
        if chunk.choices[0].delta.content:
            content = chunk.choices[0].delta.content
            print(content, end="", flush=True)
            assistant_content += content
    print("\n")


def test_tool_calling():
    """测试工具调用"""
    print("=" * 50)
    print("测试: 工具调用 (Tool Calling)")
    print("=" * 50)

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "这是工具1",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "城市名称"
                        }
                    },
                    "required": ["city"]
                }
            }
        }
    ]

    messages = [{"role": "user", "content": "调用下工具1"}]
    print(f"消息: {messages}")
    print(f"工具: {[t['function']['name'] for t in tools]}")
    print("=" * 50)

    response = client.chat.completions.create(
        model=model,
        messages=messages,
        tools=tools,
        stream=False
    )

    print(f"回复: {response.choices[0].message.content}")
    if response.choices[0].message.tool_calls:
        print("工具调用:")
        for tc in response.choices[0].message.tool_calls:
            print(f"  - {tc.function.name}({tc.function.arguments})")
    print()


def test_thinking_disabled():
    """测试禁用思考"""
    print("=" * 50)
    print("测试: 禁用思考模式")
    print("=" * 50)

    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "1+1等于多少？"}],
        stream=False,
        extra_body={"thinking_mode": "Disabled"}
    )

    print(f"回复: {response.choices[0].message.content}")
    print()


if __name__ == "__main__":
    try:
        # test_list_models()
        test_chat_completion()
        test_chat_completion_stream()
        test_multi_turn_conversation()
        test_multi_turn_stream()
        test_tool_calling()
        test_thinking_disabled()
        print("\n所有测试完成!")
    except Exception as e:
        print(f"测试出错: {e}")
        import traceback
        traceback.print_exc()