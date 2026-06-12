import requests

headers = {
    'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36',
    'Authorization': 'Bearer QNkewNWXLfc6Tek7duPVDajNee4TggI=',
    'new-api-user': '2758',
    'referer': 'https://api.pie-xian.com/profile',
}
r = requests.get('https://api.pie-xian.com/api/user/self/groups', headers=headers)
print(r.text)
