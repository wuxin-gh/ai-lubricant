import requests
import urllib3
import ssl

# 禁用警告
context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
context.minimum_version = ssl.TLSVersion.TLSv1_2
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
token = 'sk-2ke4LRNFwRoAK3WNNFRZ1zptv0Whls1XbvIMmebhRyTThT3r'
response = requests.get('https://anyrouter.top/v1/models', verify=True, cert=None, headers={'Authorization': f'Bearer {token}'})
print(response.status_code)
