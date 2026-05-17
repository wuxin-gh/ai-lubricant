import json
import uuid

import requests

headers = {
    'x-org-id': '3dad3fe5-2aff-488f-8b56-3031d8ba4821',
    'referer': 'https://chatlyai.app/',
    'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36',
    'authorization': 'Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1c2VySWQiOiIzZGFkM2ZlNS0yYWZmLTQ4OGYtOGI1Ni0zMDMxZDhiYTQ4MjEiLCJpbnRlZ3JpdHlDaGVjayI6ZmFsc2UsImJhc2VVcmwiOiJodHRwczovL2NoYXRseWFpLmFwcCIsInByb2R1Y3RWYWxpZEZvciI6IkNIQVRMWSIsImlzQWRtaW4iOmZhbHNlLCJpYXQiOjE3Nzg5NDM2NjksImV4cCI6MTc3ODk2NTI2OSwic3ViIjoiM2RhZDNmZTUtMmFmZi00ODhmLThiNTYtMzAzMWQ4YmE0ODIxIiwianRpIjoiNTZlNTk4ODAtOTk3MC00NWU4LTk1ZGYtOWYwYTllOTc4MmVjIn0.NAcgDb9iIYOY7cvqgwAyBhFbpACsUbyDPQ4vDYOagEg'
}

body = {
    "id": str(uuid.uuid4()),
    "temperature": 1,
    "model": "vgpt-cl-h4-5",
    "web_search": False,
    "ltm_summary": "",
    "messages": [
        {"id": str(uuid.uuid4()), "model": "vgpt-a1-1",
         "role": "user", "content": [{"type": "text", "text": "介绍下自己"}]}]

}
print(body)

data = {
    'data': json.dumps(body, ensure_ascii=False)
}

r = requests.post('https://streaming-chatly.vyro.ai/v2/incognito/completions', data=data, headers=headers)
print(r.text)
