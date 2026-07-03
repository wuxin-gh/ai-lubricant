import asyncio
import base64
import email
import hashlib
import hmac
import json
import re
import time
from email import policy

import aiohttp
import jwt
import requests

user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"


class Email:

    def __init__(self, username, password):
        self.username = username
        self.secret_key = 'GZFS_SECRET_KEY_2024'
        self.password = hashlib.sha256(password.encode('utf-8')).hexdigest()
        self.base_url = "https://mail-server.comic.xin"
        self.user_token = None
        self.access_token = None

    def get_password(self, password):
        return hmac.new(self.secret_key.encode(), password.encode(), hashlib.sha256).hexdigest()

    async def request(self, method, path, **kwargs):
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.base_url + path, **kwargs) as response:
                return await response.json()

    def is_jwt_valid(self, token):
        return token is not None and jwt.decode(token, options={"verify_signature": False})['exp'] > time.time() + 600

    async def login(self):
        if self.is_jwt_valid(self.user_token) is False:
            headers = {
                'User-Agent': user_agent,
            }
            data = {
                "email": self.username,
                "password": self.password,
            }
            r = await self.request('POST', '/user_api/login', json=data, headers=headers)
            self.user_token = r['jwt']

        if self.is_jwt_valid(self.access_token) is False:
            headers = {
                "Authorization": self.authorization,
                'X-User-Token': self.user_token,
                'X-Admin-Auth': '',
                'X-Custom-Auth': '',
            }
            r = await self.request("GET", "/user_api/settings", headers=headers)
            self.access_token = r['access_token']

    @property
    def authorization(self):
        if self.is_jwt_valid(self.user_token) is False:
            raise TypeError("请先登录")
        origin_payload = jwt.decode(self.user_token, options={"verify_signature": False})
        auth_payload = {
            "address": origin_payload.get("user_email"),
            "address_id": str(origin_payload.get("user_id"))
        }

        # 3. 使用 PyJWT 生成 Token
        # 指定 headers 以确保与前端 index.js 中的 JWT 头部一致
        new_token = jwt.encode(
            auth_payload,
            self.secret_key,
            algorithm="HS256",
            headers={"alg": "HS256", "typ": "JWT"}
        )
        return new_token

    async def send_request(self, method, path, **kwargs):
        await self.login()
        headers = {
            "Authorization": self.authorization,
            'X-User-Token': self.user_token,
            "User-Agent": user_agent,
            'X-Admin-Auth': '',
            'X-Custom-Auth': '',
            'X-User-Access-Token': self.access_token,
        }
        headers.update(kwargs.pop("headers", {}))
        return await self.request(method, path, headers=headers, **kwargs)

    async def get_mail_list(self, limit=20, offset=0, address=None, keyword=None):
        params = {"limit": limit, "offset": offset}
        if address:
            params['address'] = address
        if keyword:
            params['keyword'] = keyword
        res = await self.send_request("GET", "/admin/mails", params=params)
        return [dict(i, content=self.decrypt(i['raw'])) for i in res['results']]

    async def wait_mail_content(self, email, timeout=60):
        for i in range(timeout // 2):
            mail_list = await self.get_mail_list(address=email)
            if len(mail_list) > 0:
                return mail_list[0]['content']
            await asyncio.sleep(2)
        raise TypeError(f"获取{email}邮件超时")

    @staticmethod
    def decrypt(mail_text):
        msg = email.message_from_string(mail_text, policy=policy.default)

        # 遍历邮件的所有部分
        for part in msg.walk():
            # 我们优先找 HTML 内容，找不到再找 plain
            content_type = part.get_content_type()
            if content_type in ["text/html", "text/plain"]:
                try:
                    # get_content() 会自动处理 base64 或 quoted-printable 解码
                    return part.get_content()
                except:
                    continue
        return mail_text

    async def get_email(self, mail):
        for i in range(100):
            params = {"limit": 20, "offset": i+1, 'keyword': mail}
            res = await self.send_request("GET", "/admin/mails", params=params)
            yield [i['address'] for i in res['results']]


async def test():
    email = Email("wuxin@comic.xin", "wuxin@123")
    mail_list = []
    async for mails in email.get_email('qwenlm@service.qwenlm.ai'):
        for i in mails:
            if i not in mail_list:
                mail_list.append(i)
                print(json.dumps(dict(username=i, password='wuxin@123', proxy=None), ensure_ascii=False, )+',')
    print(mail_list)


if __name__ == '__main__':
    asyncio.run(test())
