import requests
import json

API_KEY = "C+IVGRDWj7steHYg9vW7DZMBX2n00AK6"

# url = "https://zcode.z.ai/api/v1/zcode-plan/anthropic/messages"
url = "https://52mx.net/pg/chat/completions"

headers = {
    # "x-api-key": API_KEY,
    # "x-api-key": f"Bearer {API_KEY}",
    # "Authorization": f"Bearer {API_KEY}",
    "New-Api-User": "2153",
    'Cookie': 'session=MTc4MTQ1MjM4NHxEWDhFQVFMX2dBQUJFQUVRQUFEX2tQLUFBQVVHYzNSeWFXNW5EQVFBQW1sa0EybHVkQVFFQVA0UTBnWnpkSEpwYm1jTUNnQUlkWE5sY201aGJXVUdjM1J5YVc1bkRBY0FCWGQxZUdsdUJuTjBjbWx1Wnd3R0FBUnliMnhsQTJsdWRBUUNBQUlHYzNSeWFXNW5EQWdBQm5OMFlYUjFjd05wYm5RRUFnQUNCbk4wY21sdVp3d0hBQVZuY205MWNBWnpkSEpwYm1jTUNRQUhaR1ZtWVhWc2RBPT18YCYO8RPhSO_cSmYcyr2GKESU1wGoyhvsEIXtXknhmeQ=',
    # "anthropic-version": "2023-06-01",
    "content-type": "application/json"
}

payload = {
    "model": "free/glm-5.1",
    "group": "default",
     "messages": [
    {
      "role": "user",
      "content": "北京现在天气怎么样？"
    }
  ],
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "获取指定城市天气",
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
  ],
  "tool_choice": "auto",
    "stream": True,
    "temperature": 0.7,
    "top_p": 1,
    "frequency_penalty": 0,
    "presence_penalty": 0
}

resp = requests.post(
    url,
    headers=headers,
    json=payload,
    timeout=120
)
print(resp.text)
print(resp.status_code)
