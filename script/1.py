import requests

true, false, null = True, False, None

data = {
  "model": "gpt-5.5-r",
  "stream": true,
  "messages": [

    {
      "role": "user",
      "content": "介绍下自己"
    }
  ],
  "max_tokens": 32000,
  
}


# r = requests.post('https://api.highwayapi.ai/openai/v1/chat/completions', headers={"Authorization": "Bearer sk_l__x_-p9BiI1EKa0FU7d-5eeamZgL7P0OudnaxLmedM"}, json=data, verify=False)
# print(r.status_code)
# for i in r.iter_lines():
#   print(i)


r = requests.get('https://api-server.highwayapi.ai/v1/free-trial/models', headers={"Authorization": "Bearer sk_l__x_-p9BiI1EKa0FU7d-5eeamZgL7P0OudnaxLmedM"}, json=data, verify=False)
print(r.text)
