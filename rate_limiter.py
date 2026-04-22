"""速率限制和账号池管理"""
import asyncio
import random
import time
import traceback
from collections import defaultdict

from fastapi import HTTPException
from loguru import logger

import config
from providers.base import BaseProvider


class RateLimiter:
    """API Key 速率限制器"""

    _minute_requests: dict[str, list[float]] = defaultdict(list)
    _day_requests: dict[str, list[float]] = defaultdict(list)
    _lock = asyncio.Lock()

    @classmethod
    async def check(cls, api_key: str) -> bool:
        """检查速率限制"""
        rate_config = config.Config.get_api_key_rate_limit(api_key)
        rpm = rate_config.get("rpm", 60)
        rpd = rate_config.get("rpd", 1000)

        async with cls._lock:
            now = time.time()

            cls._minute_requests[api_key] = [
                t for t in cls._minute_requests[api_key] if now - t < 60
            ]
            cls._day_requests[api_key] = [
                t for t in cls._day_requests[api_key] if now - t < 86400
            ]

            if len(cls._minute_requests[api_key]) >= rpm:
                return False

            if len(cls._day_requests[api_key]) >= rpd:
                return False

            cls._minute_requests[api_key].append(now)
            cls._day_requests[api_key].append(now)
            return True

    @classmethod
    async def acquire(cls, api_key: str):
        """获取许可，超过报 429"""
        if not await cls.check(api_key):
            raise HTTPException(status_code=429, detail="Rate limit exceeded")


class AccountClient:
    """单个账号客户端"""

    def __init__(self, provider: BaseProvider, rpm_limit: int):
        self.provider = provider
        self.rpm_limit = rpm_limit
        self._requests: list[float] = []
        self._lock = asyncio.Lock()

    async def is_available(self) -> bool:
        """检查是否可用"""
        now = time.time()

        async with self._lock:
            self._requests = [t for t in self._requests if now - t < 60]

            if len(self._requests) >= self.rpm_limit:
                return False

            self._requests.append(now)
            return True

    @property
    def username(self) -> str:
        return self.provider.username


class ProviderPool:
    """单个提供商的账号池"""

    def __init__(self, provider_name: str, client_class: type[BaseProvider]):
        self.provider_name = provider_name
        self.client_class = client_class
        self.clients: list[AccountClient] = []
        self._current_index = 0
        self._lock = asyncio.Lock()

    def add_accounts(self, accounts: list[dict], rpm_limit: int):
        """添加账号"""
        for acc in accounts:
            if acc.get('switch') is False:
                continue

            provider = self.client_class(
                username=acc["username"],
                password=acc["password"],
                proxy=acc.get("proxy"),
                **{k: v for k, v in acc.items() if k not in ("username", "password", "proxy", "switch")}
            )
            self.clients.append(AccountClient(provider, rpm_limit))
            logger.info(f"添加({self.provider_name}) 账号: {acc['username']}")

    async def get_available_client(self) -> BaseProvider | None:
        """轮询获取可用客户端"""
        if not self.clients:
            return None

        async with self._lock:
            # 遍历所有账号
            for _ in range(len(self.clients)):
                client = self.clients[self._current_index]
                self._current_index = (self._current_index + 1) % len(self.clients)

                if await client.is_available():
                    return client.provider

            # 所有账号都被限制
            raise HTTPException(
                status_code=429,
                detail=f"{self.provider_name} 所有账号达到频率限制"
            )

    async def init_all(self):
        """初始化所有账号"""
        for c in self.clients:
            try:
                # 每个账号初始化间隔随机化，避免突发限制
                await c.provider.init_auth()
            except:
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化失败: {traceback.format_exc()}")
            await asyncio.sleep(random.uniform(2, 5))

        logger.info(f"{self.provider_name} 账号池初始化完成")


class ModelClientPool:
    """模型客户端池 - 一个模型可有多个提供商"""

    _provider_pools: dict[str, ProviderPool] = {}
    _model_providers: dict[str, list[str]] = {}  # model_id -> providers
    _lock = asyncio.Lock()

    @classmethod
    def register_provider(cls, provider_name: str, client_class: type[BaseProvider]):
        """注册提供商"""
        cls._provider_pools[provider_name] = ProviderPool(provider_name, client_class)

    @classmethod
    def add_accounts(cls, provider_name: str, accounts: list[dict]):
        """添加账号"""
        pool = cls._provider_pools.get(provider_name)
        if pool:
            rpm = config.Config.get_provider_rpm_limit(provider_name)
            pool.add_accounts(accounts, rpm)

    @classmethod
    def register_model(cls, model_id: str, providers: list[str]):
        """注册模型"""
        cls._model_providers[model_id] = providers

    @classmethod
    async def init_all(cls):
        """初始化所有提供商"""
        tasks = [pool.init_all() for pool in cls._provider_pools.values()]
        await asyncio.gather(*tasks)

    @classmethod
    async def clean_message(cls):
        providers_config = config.Config.get_providers()
        for provider_name, provider_config in providers_config.items():
            if not provider_config.get("enabled", True):
                continue

            clear_config = config.Config.get_provider_clear_conversation_config(provider_name)
            if not clear_config.get("enabled", False):
                continue

            interval = clear_config.get("interval_minutes", 60)
            asyncio.create_task(cls.clear_loop(provider_name, interval))

    @classmethod
    async def clear_loop(cls, provider_name, interval_min):
        logger.info(f"[定时清除] {provider_name} 已启动，间隔 {interval_min} 分钟")
        while True:
            try:
                await asyncio.sleep(interval_min * 60)
                logger.info(f"[定时清除] {provider_name} 开始清除对话...")

                pool = ModelClientPool.get_provider_pool(provider_name)
                if not pool or not pool.clients:
                    logger.warning(f"[定时清除] {provider_name} 无可用账号，跳过")
                    return

                # 获取该提供商类级别的锁，确保同一渠道不并发
                provider_class = pool.client_class
                if hasattr(provider_class, 'get_clear_lock'):
                    clear_lock = provider_class.get_clear_lock()
                    if clear_lock.locked():
                        logger.info(f"[定时清除] {provider_name} 正在执行清除，跳过本次")
                        return
                    async with clear_lock:
                        # 使用第一个可用账号清除
                        client = await pool.get_available_client()
                        if client is None:
                            logger.debug(f"{provider_name}获取不到可用的客户端列表")
                            continue
                        else:
                            await client.clear_conversations()
                else:
                    # 没有锁机制的提供商直接执行
                    client = await pool.get_available_client()
                    if client is None:
                        logger.debug(f"{provider_name}获取不到可用的客户端列表")
                    else:
                        await client.clear_conversations()

                logger.info(f"[定时清除] {provider_name} 对话清除完成")
            except Exception as e:
                logger.error(f"[定时清除] {provider_name} 清除失败: {e}")

    @classmethod
    async def get_client(cls, model_id: str) -> BaseProvider:
        """获取模型的可用客户端，依次尝试所有提供商"""
        providers = cls._model_providers.get(model_id)

        if not providers:
            logger.debug(cls._model_providers)
            raise HTTPException(
                status_code=400,
                detail=f"模型 `{model_id}` 不存在"
            )

        errors = []
        for provider_name in providers:
            pool = cls._provider_pools.get(provider_name)
            if not pool:
                continue

            client = await pool.get_available_client()
            if client is None:
                raise HTTPException(
                    status_code=429,
                    detail=f"模型 '{model_id}' 所有提供商不可用: {', '.join(errors)}"
                )

            return client

    @classmethod
    def get_provider_names(cls) -> list[str]:
        """获取所有提供商名称"""
        return list(cls._provider_pools.keys())

    @classmethod
    def get_provider_pool(cls, provider_name: str) -> ProviderPool:
        """获取提供商账号池"""
        return cls._provider_pools.get(provider_name)
