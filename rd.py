from typing import Union

from loguru import logger

from coredis import Redis
from coredis.typing import StringT, ValueT

import config


class RedisJdbc(Redis):

    def __init__(self, *args, prefix_key=None, **kwargs):
        kwargs.pop("is_cluster", False)
        kwargs.setdefault("connect_timeout", 10)
        self.prefix_key = prefix_key
        super().__init__(*args, **kwargs)

    def get_key(self, key) -> str:
        """
        获取key
        :param key:
        :return:
        """
        if self.prefix_key is not None:
            return f"{self.prefix_key}:{key}"
        else:
            return key

    async def list_all(self, key) -> list:
        """
        所有列表内所有的值
        :param key:
        :return:
        """
        key = self.get_key(key)
        count = await self.llen(key)
        if count == 0:
            return []
        else:
            return await self.lrange(key, 0, count)

    async def lset(self, key, values) -> list:
        """
        所有列表内所有的值
        :param key:
        :return:
        """
        key = self.get_key(key)
        return await super().lset(key, values)

    def lock(self, key):
        return super().lock(self.get_key(key))

    async def get(self, key):
        return await super().get(self.get_key(key))

    async def set(self, key, *args, **kwargs):
        return await super().set(self.get_key(key), *args, **kwargs)

    async def delete(self, *keys):
        return await super().delete([self.get_key(key) for key in keys])

    async def hgetall(self, key):
        return await super().hgetall(self.get_key(key))

    async def hget(self, key, field):
        return await super().hget(self.get_key(key), field)

    async def hset(self, key, *args, **kwargs):
        return await super().hset(self.get_key(key), *args, **kwargs)

    async def hincrby(self, key, field, amount=1):
        return await super().hincrby(self.get_key(key), field, amount)

    async def expire(self, key, seconds):
        return await super().expire(self.get_key(key), seconds)

    async def zadd(self, key, *args, **kwargs):
        return await super().zadd(self.get_key(key), *args, **kwargs)

    async def zcard(self, key):
        return await super().zcard(self.get_key(key))

    async def zrange(self, key, *args, **kwargs):
        return await super().zrange(self.get_key(key), *args, **kwargs)

    async def zremrangebyscore(self, key, *args, **kwargs):
        return await super().zremrangebyscore(self.get_key(key), *args, **kwargs)

    async def zcount(self, key, *args, **kwargs):
        return await super().zcount(self.get_key(key), *args, **kwargs)


class JdbcClient(object):

    redis: Union[None, RedisJdbc] = None

    @classmethod
    async def ping(cls):
        redis_config = config.Config.get_redis_config()
        cls.redis = redis = RedisJdbc(**redis_config)
        await cls.redis.connection_pool.__aenter__()
        await redis.ping()
        logger.debug(f"redis连接成功")
