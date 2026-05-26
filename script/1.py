import requests

r = requests.get('http://localhost:8001/v1/models')

for i in r.json()['data']:
    print(i)
