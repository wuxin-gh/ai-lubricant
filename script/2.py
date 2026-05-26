import requests


headers={'Authorization': 'Bearer fe_oa_b8624e2a0ad66314ae4855d63566f6112c7d34fe88a9c191'}

# data = {
#   'model': 'gpt-3.5-turbo',
#   'messages': [{ 'role': 'user', 'content': 'Hi' }]
# }
# r= requests.post("https://api.freemodel.dev/v1/chat/completions", json=data, headers=headers)
# print(r.text)
# print(r.headers)

r = requests.get('https://api.freemodel.dev/v1zdin/api/usage', headers=headers)
print(r.text)
