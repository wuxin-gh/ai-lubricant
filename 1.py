import datetime
import uuid

import requests
import json

token = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6IjlmNzkxOGJlLTRlYzMtNDI2My1iNzMzLTAwNjk4NGUwNzY4MCIsImxhc3RfcGFzc3dvcmRfY2hhbmdlIjoxNzc0ODU4NjQzLCJleHAiOjE3Nzg5MTMyMTN9.x5_VWqfou4_Uh6PnhhY61Zna1bSVSSuu2akftXu9jGc'
user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def get_chat_response():
    # 1. 设置 API 端点
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        'Cookie': f"token={token}",
        'User-Agent': user_agent,
        'Source': 'web',
        'Version': '0.2.27',
        'X-Request-Id': str(uuid.uuid4()),
        'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
    }
    data = {
        "title": "新建对话",
        "models": [
            "qwen3.6-plus"
        ],
        "chat_mode": "normal",
        "chat_type": "t2t",
    }
    response = requests.post(f"https://chat.qwen.ai/api/v2/chats/new", headers=headers, data=json.dumps(data))

    chat_id = response.json()['data']['id']

    print(chat_id)
    url = f"https://chat.qwen.ai/api/v2/chat/completions?chat_id={chat_id}"

    # 2. 设置请求头 (确保替换为你的真实 API Key)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        'Cookie': f"token={token}",
        'User-Agent': user_agent,
        'Source': 'web',
        'Version': '0.2.27',
        'X-Request-Id': str(uuid.uuid4()),
        'Timezone': datetime.datetime.now().strftime('%a %b %d %Y %H:%M:%S GMT+0800')
    }

    # 3. 设置请求体
    data = {
        "chat_id": chat_id,
        "model": "qwen3.6-plus",  # 或者是 qwen-plus, qwen-turbo 等
        "messages": [
            {

                "role": "user",
                "content": "你好",
                "chat_type": "t2t",
                "feature_config": {
                    "thinking_enabled": True,
                    "output_schema": "phase",
                    "research_mode": "normal",
                    "auto_thinking": True,
                    "thinking_mode": "Auto",
                    "thinking_format": "summary",
                    "auto_search": True
                },
            }
        ],
        "incremental_output": True,
        "stream": True,
        "temperature": 0.7
    }

    try:
        # 4. 发送 POST 请求
        response = requests.post(url, headers=headers, data=json.dumps(data), stream=True)

        for i in response.iter_lines():
            print(i)

    except Exception as e:
        print(f"发生错误: {e}")


if __name__ == "__main__":
    get_chat_response()
