import asyncio
import json

import aiohttp
from loguru import logger

import config


class AutoTool:
    token = None

    @classmethod
    async def send_request(cls, method, path, **kwargs):
        for i in range(3):
            try:
                async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as session:
                    async with session.request(method, config.tool_url + path, **kwargs) as resp:
                        return json.loads(await resp.text())
            except Exception as e:
                logger.error(e)

    @classmethod
    async def get_aistudio_cookies(cls, username, password):
        params = {'username': username, 'password': password}
        resp = await cls.send_request("GET", "/robot/xiaomi/aistudio/cookie", params=params)
        return resp['cookies']

    @classmethod
    async def get_wps_cookies(cls, username, password):
        params = {'username': username, 'password': password}
        resp = await cls.send_request("GET", "/robot/xiaomi/wps/cookie", params=params)
        return resp['cookies']


async def test():
    # cookies = await AutoTool.get_aistudio_cookies('19266898851', 'xiongrun@123')
    cookies = await AutoTool.get_aistudio_cookies('wx@comic.xin', 'xiongrun@123')
    # cookies = await AutoTool.get_wps_cookies('18668178362', 'xiongrun@123')
    print(cookies)

if __name__ == '__main__':
    asyncio.run(test())
