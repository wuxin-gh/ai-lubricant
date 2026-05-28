import requests

token = 'fe_oa_b8624e2a0ad66314ae4855d63566f6112c7d34fe88a9c191'
# r = requests.get('https://api.apifree.ai/agent/v1/models', headers={'Authorization': 'Bearer sk-pfWaNca8M8ej8T98He962fwY7m6cn'})
r = requests.get('https://cc.freemodel.dev/v1/dashboard/billing/subscription', headers={'Authorization': f'Bearer {token}'})

print(r.text)
# for i in r.json()['data']:
#     print(i)


token = 'sk-2ke4LRNFwRoAK3WNNFRZ1zptv0Whls1XbvIMmebhRyTThT3r'
r = requests.get('https://a-ocnfniawgw.cn-shanghai.fcapp.run/v1/dashboard/billing/subscription', verify=False,
                 headers={'Authorization': f'Bearer {token}', 'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36'})
print(r.text)
