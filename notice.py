
import traceback
import aiohttp
from loguru import logger

import config


class NoticeUtil:

    @classmethod
    async def send_message(cls, body, channel_id, is_send_mq=True):
        await cls.send_request(body, channel_id)

    @classmethod
    async def send_request(cls, body, channel_id):
        try:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as session:
                async with session.post(
                        f"{config.notice_url}/message/wuxin_123/{channel_id}",
                        json=body,
                ) as response:
                    logger.debug(await response.text())
        except:
            logger.error(traceback.format_exc())

    @classmethod
    async def send_title_notice(cls, title, description, chanel_id):
        await cls.send_message({
            "title": title,
            "description": description,
        }, chanel_id)

    @classmethod
    async def send_image_notice(cls, title, description, picurl, chanel_id):
        await cls.send_message({
            "title": title,
            "description": description,
            'picurl': picurl,
        }, chanel_id)

    @classmethod
    async def send_notice(cls, description, chanel_id):
        await cls.send_message({
            "description": description,
        }, chanel_id)
