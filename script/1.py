import requests

true, false, null = True, False, None

data = {
    "system_content": "做一个乐于助人的助手",
    "response_format": {
        "type": "text"
    },
    "max_tokens": 4096,
    "temperature": 1,
    "presence_penalty": 0,
    "frequency_penalty": 0,
    "min_p": 0,
    "top_k": 50,
    "model": "gpt-5.6-sol-es",
    "tools": [],
    "enable_thinking": true,
    "isReasoningModel": true,
    "id": "playground-none",
    "messages": [
        {
            "parts": [
                {
                    "type": "text",
                    "text": "你好"
                }
            ],
            "id": "4WecNk3rMlTau83o",
            "role": "user"
        }
    ],
    "trigger": "submit-message"
}

url = 'https://proxy.comic.xin/https://jiekou.ai/api/free-trial/chat'
# url = 'https://api.highwayapi.ai/openai/v1/chat/completions'


headers = {
  # 'Authorization': 'Bearer sk_l__x_-p9BiI1EKa0FU7d-5eeamZgL7P0OudnaxLmedM',
  # 'Cookie': 'token=L-IigVuKep9Iu0Q2xpjg5hDS_RPBZSG4F4JdZNUBkS-sJQbtPeNhK5fhdHZEvUk_gZFQw4LHmbVHC1WLIxr5sw==',
  'Cookie': 'token=sk_l__x_-p9BiI1EKa0FU7d-5eeamZgL7P0OudnaxLmedM',
  'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36',
  'Referer': 'https://jiekou.ai/models-console/llm-playground'
}

r = requests.post(url, headers=headers, json=data, verify=False)
print(r.status_code)
for i in r.iter_lines():
  print(i)


# r = requests.get('https://api-server.highwayapi.ai/v1/free-trial/models', headers={"Authorization": "Bearer sk_l__x_-p9BiI1EKa0FU7d-5eeamZgL7P0OudnaxLmedM"}, json=data, verify=False)
# print(r.text)
