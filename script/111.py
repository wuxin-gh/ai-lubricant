import requests

data = {
  "model": "gpt-5.5",
  "stream": False,
  "messages": [
    {
      "role": "user",
      "content": "hi"
    }
  ],
  "max_tokens": 8
}
headers = {
    'Authorization': 'Bearer sk-II2KB0t6xdz41KlcYe8Z34v0G0bqkKuZ3SgDySFVlqyHemfn'
}
r = requests.post("https://www.baidu.com", proxies={'http': 'http://ai.twgom.com'}, json=data, verify=False)
print(r.status_code)
print(r.text)
