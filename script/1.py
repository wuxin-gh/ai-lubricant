import json

import requests

headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36',
    'Referer': 'https://puter.chat/',
    'Content-Type': 'text/plain;actually=json',
    'origin': 'https://puter.chat',
    'pragma': 'no-cache',
    'priority': 'u=1, i',
    # 'Cookie': 'AWSALBCORS=xSRcAUL410fYwGfYeN/qIOAxklpM5WlkAvgpKcoLwMNQINjdyqqdFGO5V+Xyn+bDHvwY3aWepQbNMKqbDMIdpKtkEOIkEJaN2fYait/XyUCMA7EWOGR3CJm53bol1NVsskkxPs0tNPJJPLaQihqOG9ovRU9Ww0zosBbaOlYm257o0aWFCJjiqHcECi16QA==',
}

false, true, null = False, True, None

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

data = {
    "interface": "puter-video-generation",
    "driver": "ai-video",
    "test_mode": false,
    "method": "generate",
    "args": {
      "model": "google:google/veo-2.0",
      "seconds": 8,
      "size": "1280x720",
      "prompt": "赛博朋克城市夜景，细雨蒙蒙，湿润的街道倒映着霓虹灯光，一个身穿透明发光雨衣的独行者站在路中央，四周是高耸的全息广告牌，中文字符和日文字符闪烁，电影级冷蓝与霓虹紫调色，体积雾，浅景深，照片级真实，8K超精细"
    },
    # "auth_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ0eXBlIjoiZ3VpIiwidmVyc2lvbiI6IjAuMC4wIiwidXVpZCI6IjZjMjcyMGVkLWZmMWEtNDY4OC04YmI3LWRjNTQyMDY4ZGMwYSIsInVzZXJfdWlkIjoiYWNkNmM5ZWQtZjdmNi00YTViLThlMDktNmZlNTcxYWI4ODAzIiwiaWF0IjoxNzc2NzYxOTQ3fQ.DVFNBnEyHc31LoxBQSA69WfoO6wpTKh3ENgMrMUNEyI"
}
r = requests.post('https://api.puter.com/drivers/call', data=json.dumps(data, ensure_ascii=False), headers=headers)
print(r.text)

