import openai

client = openai.OpenAI(api_key="your-api-key")

# 你的标准请求体，直接原封不动传过去
request_payload = {
    "model": "gpt-4o",  # 或 gpt-5.5 / gpt-4o-mini 等
    "messages": [
        {"role": "system", "content": "你是一个天气助手。"},
        {"role": "user", "content": "北京天气如何？"}
    ],
    "tools": [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取指定城市的天气",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string", "description": "城市名"}
                    },
                    "required": ["location"]
                }
            }
        }
    ]
}

# 调用官方精准计数接口（不收取生成费用，毫秒级响应）
response = client.beta.chat.completions.count_tokens(**request_payload)

print(f"官方计算的精确输入 Token 数量: {response.input_tokens}")
