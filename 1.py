import json

import requests
from loguru import logger

user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36'

headers = {
        'User-Agent': user_agent,
        'Origin': 'https://zenmux.ai',
        'Referer': 'https://zenmux.ai/',
        'x-zenmux-accept-processing': 'true',
        'x-zenmux-apikey-source': 'subscription',
    'Cookie': 'sessionId=40d64ccb-cd93-4ca9-9e8e-479fc1fe3227;sessionId.sig=LiVtC45EFRb-jrTm-TphtuEhqQvcozm2hCc9BDbzIHg',
    }
r = requests.get('https://zenmux.ai/api/frontend/model/available/list?ctoken=bigfish_ctoken_1a8b4ed8d1&sort=newest', headers=headers)
for item in r.json()['data']:
    flags = item.get('flags', '')
    model_name = item.get('model_slug') or item.get('name')
    if 'disallow_role_developer' in flags and 'role_system_only_to_user' not in flags:
        logger.error(model_name)
