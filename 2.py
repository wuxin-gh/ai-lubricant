import requests

API_KEY = "sk-ant-m03-7y9X2wPq5zL1n8k4J6vR0tB9"
headers = {
    "Authorization": f"Bearer {API_KEY}"
}
r = requests.get('http://localhost:8001/v1/models',headers=headers)
print(r.text)

