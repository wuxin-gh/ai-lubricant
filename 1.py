import requests

headers = {
    'Authorization': 'Bearer sk-M51aqohVCR9C5VDJsteU829YimJW6TLUT7yTs78XX11Q5yb0',
}

data = {
    "model": "gpt-image-2",
    "prompt": "A serene landscape with mountains and a lake at sunset",
    "response_format": "url",
    "size": "1024x1024",
    "quality": "medium",
    "n": 1
}
r = requests.get('http://sisapi.dadongbei.asia/v1/models', headers=headers)
print(r.text)

