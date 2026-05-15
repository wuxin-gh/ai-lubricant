"""速率限制和账号池管理"""
import asyncio
import random
import time
import traceback
from collections import defaultdict
from typing import Optional

from fastapi import HTTPException
from loguru import logger

import config
from notice import NoticeUtil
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
        rpm = rate_config.get("requests_per_minute", 60)
        rpd = rate_config.get("requests_per_day", 1000)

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

    @classmethod
    def get_usage(cls, api_key: str) -> dict:
        """获取当前使用情况（不记录请求）"""
        rate_config = config.Config.get_api_key_rate_limit(api_key)
        rpm = rate_config.get("requests_per_minute", 60)
        rpd = rate_config.get("requests_per_day", 1000)
        now = time.time()
        minute_used = len([t for t in cls._minute_requests.get(api_key, []) if now - t < 60])
        day_used = len([t for t in cls._day_requests.get(api_key, []) if now - t < 86400])
        return {"rpm_limit": rpm, "rpm_used": minute_used, "rpd_limit": rpd, "rpd_used": day_used}


class RedisRateTracker:
    """Redis-backed RPM/TPM tracking - survives restarts"""

    @staticmethod
    def _redis():
        from rd import JdbcClient
        return JdbcClient.redis

    @classmethod
    async def check_and_record_rpm(cls, api_key: str, rpm_limit: int) -> bool:
        redis = cls._redis()
        if redis is None: return True
        key = f"model-api:ratelimit:rpm:{api_key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(key, 0, now - 60)
            count = await redis.zcard(key) or 0
            if count >= rpm_limit: return False
            await redis.zadd(key, {str(now): now})
            await redis.expire(key, 120)
        except Exception:
            pass
        return True

    @classmethod
    async def check_and_record_tpm(cls, account_key: str, tpm_limit: int, tokens: int) -> bool:
        if tpm_limit <= 0: return True
        redis = cls._redis()
        if redis is None: return True
        key = f"model-api:ratelimit:tpm:{account_key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(key, 0, now - 60)
            members = await redis.zrange(key, 0, -1, withscores=True)
            current = sum(s for _, s in (members or [])) if members else 0
            if current + tokens > tpm_limit: return False
            await redis.zadd(key, {f"{now}:{tokens}": tokens})
            await redis.expire(key, 120)
        except Exception:
            pass
        return True


class AccountClient:
    """单个账号客户端"""

    def __init__(self, provider: BaseProvider, rpm_limit: int, priority: int = 0, weight: int = 0, tpm_limit: int = 0):
        self.provider = provider
        self.rpm_limit = rpm_limit
        self.tpm_limit = tpm_limit
        self.priority = priority
        self.weight = max(1, weight)
        self.disabled = False
        self.disable_reason = ""
        self.balance_disabled = False
        self.last_balance: float | None = None
        self.balance_checked_at: float = 0
        self._requests: list[float] = []
        self._token_usages: list[tuple[float, int]] = []
        self._lock = asyncio.Lock()
        self._cooldown_until: float = 0  # 冷却时间戳
        # auth 状态缓存
        self.auth_ok: bool | None = None       # True=认证通过, False=认证失败, None=未检查
        self.auth_checked_at: float = 0        # 上次检查时间戳
        self.auth_error: str = ""              # 最近一次检查的错误信息
        # ModelScope 风格配额状态（从响应头同步）
        # 默认每日限额 2000，首次请求前使用默认值，请求后根据响应头更新
        self.daily_requests_limit: int = 2000
        self.daily_requests_remaining: int = 2000
        self.model_daily_remaining: dict[str, int] = {}

    async def is_available(self, record_request: bool = True) -> bool:
        """检查是否可用"""
        now = time.time()

        async with self._lock:
            if self.disabled:
                return False

            # 检查是否在冷却期
            if now < self._cooldown_until:
                return False

            self._requests = [t for t in self._requests if now - t < 60]
            self._token_usages = [(t, n) for t, n in self._token_usages if now - t < 60]

            if self.rpm_limit > 0 and len(self._requests) >= self.rpm_limit:
                return False

            if self.tpm_limit > 0 and sum(n for _, n in self._token_usages) >= self.tpm_limit:
                return False

            if self.daily_requests_remaining <= 0:
                logger.debug(f"[Quota] 账号 {self.username} 达到 ModelScope 每日请求限额")
                return False

            if record_request:
                # 每次成功请求后减少默认剩余额度（直到响应头更新真实值）
                self.daily_requests_remaining -= 1
                self._requests.append(now)
            return True

    async def record_tokens(self, tokens: int):
        if tokens <= 0:
            return
        async with self._lock:
            now = time.time()
            self._token_usages = [(t, n) for t, n in self._token_usages if now - t < 60]
            self._token_usages.append((now, tokens))

    def set_cooldown(self, seconds: int = 60):
        """设置冷却时间（429 后暂时不可用）"""
        self._cooldown_until = time.time() + seconds

    def is_model_available(self, model_id: str) -> bool:
        """检查指定模型是否还有每日剩余额度"""
        remaining = self.model_daily_remaining.get(model_id, 500)  # 默认模型每日限额 500
        if remaining <= 0:
            logger.debug(f"[Quota] 账号 {self.username} 模型 {model_id} 达到 ModelScope 每日限额")
            return False
        return True

    def update_quota_from_headers(self, headers: dict, model_id: str | None = None):
        """从 ModelScope 风格响应头更新每日配额（大小写不敏感）"""
        headers_lower = {k.lower(): v for k, v in headers.items()}

        remaining = headers_lower.get('modelscope-ratelimit-requests-remaining')
        if remaining is not None:
            try:
                self.daily_requests_remaining = int(remaining)
            except (ValueError, TypeError):
                pass

        limit = headers_lower.get('modelscope-ratelimit-requests-limit')
        if limit is not None:
            try:
                self.daily_requests_limit = int(limit)
            except (ValueError, TypeError):
                pass

        if model_id:
            model_remaining = headers_lower.get('modelscope-ratelimit-model-requests-remaining')
            if model_remaining is not None:
                try:
                    self.model_daily_remaining[model_id] = int(model_remaining)
                except (ValueError, TypeError):
                    pass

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
        self.event = asyncio.Event()
    def add_accounts(self, accounts: list[dict], rpm_limit: int, provider_extra: dict = None):
        """添加账号"""
        provider_extra = provider_extra or {}
        rate_limit = provider_extra.get("rate_limit", {})
        tpm_limit = int(rate_limit.get("tpm_per_account", 0) or 0)
        for acc in accounts:
            if acc.get('switch') is False:
                continue

            extra = dict(provider_extra)
            extra.update({k: v for k, v in acc.items() if k not in ("username", "password", "proxy", "switch")})

            provider = self.client_class(
                username=acc["username"],
                password=acc["password"],
                proxy=acc.get("proxy"),
                **extra
            )
            self.clients.append(AccountClient(
                provider,
                rpm_limit,
                int(provider_extra.get("account_priority", 0)),
                int(provider_extra.get("account_weight", 0)),
                int(acc.get("tpm_limit", acc.get("tpm_per_account", tpm_limit)) or 0),
            ))
            logger.info(f"添加({self.provider_name}) 账号: {acc['username']}")

    async def get_available_client(self, exclude_accounts: list[str] = None) -> BaseProvider | None:
        """轮询获取可用客户端，可排除指定账号"""
        if not self.clients:
            return None

        exclude_accounts = exclude_accounts or []

        async with self._lock:
            # 遍历所有账号
            for _ in range(len(self.clients)):
                client = self.clients[self._current_index]
                self._current_index = (self._current_index + 1) % len(self.clients)

                # 排除指定账号
                if client.username in exclude_accounts:
                    continue

                if await client.is_available():
                    return client.provider

            # 所有账号都被限制
            raise HTTPException(
                status_code=429,
                detail=f"{self.provider_name} 所有账号达到频率限制"
            )

    def mark_account_429(self, username: str):
        """标记账号遇到 429，设置冷却"""
        for client in self.clients:
            if client.username == username:
                client.set_cooldown(60)  # 冷却 60 秒
                logger.warning(f"[{self.provider_name}] 账号 {username} 遇到 429，已设置 60 秒冷却")
                break

    async def init_all(self):
        """初始化所有账号"""
        if len(self.clients) == 0:
            self.event.set()
        for c in self.clients:
            try:
                # 每个账号初始化间隔随机化，避免突发限制
                await c.provider.init_auth(True)
                c.auth_ok = True
                c.auth_checked_at = time.time()
                c.auth_error = ""
                if not self.event.is_set():
                    self.event.set()
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = "初始化失败"
                await NoticeUtil.send_title_notice(f"{c.provider.PROVIDER_NAME}渠道 {self.provider_name} 账号初始化失败", f"账号 {c.username} 初始化失败", 'wechat')
                logger.error(f"{self.provider_name} 账号 {c.username} 初始化失败: {traceback.format_exc()}")
            await asyncio.sleep(c.provider.invitation_interval)
        self.event.set()

        logger.info(f"{self.provider_name} 账号池初始化完成")

    async def clean_message(self, max_age_hours):
        for c in self.clients:
            try:
                # 每个账号初始化间隔随机化，避免突发限制
                if c.provider.is_init():
                    await c.provider.clear_conversations(max_age_hours)
            except:
                logger.error(f"{self.provider_name} 账号 {c.username} 清除历史消息失败: {traceback.format_exc()}")
            await asyncio.sleep(c.provider.invitation_interval)

    async def check_account(self):
        is_not_auth_list = {}
        for c in self.clients:
            try:
                if hasattr(c.provider, "check_balance"):
                    balance_ok, balance, balance_error = await c.provider.check_balance()
                    c.last_balance = balance
                    c.balance_checked_at = time.time()
                    if not balance_ok:
                        c.disabled = True
                        c.balance_disabled = True
                        c.disable_reason = balance_error or "余额不足"
                        c.auth_ok = False
                        c.auth_checked_at = time.time()
                        c.auth_error = c.disable_reason
                        continue
                    if c.balance_disabled:
                        c.disabled = False
                        c.balance_disabled = False
                        c.disable_reason = ""

                if c.provider.is_init():
                    is_auth = await c.provider.check_auth()
                    c.auth_ok = is_auth
                    c.auth_checked_at = time.time()
                    c.auth_error = "" if is_auth else "认证已失效"
                    if is_auth is False:
                        is_not_auth_list.setdefault(c.provider.PROVIDER_NAME, []).append(c.provider.username)
                else:
                    c.auth_ok = False
                    c.auth_checked_at = time.time()
                    c.auth_error = "未初始化"
            except Exception:
                c.auth_ok = False
                c.auth_checked_at = time.time()
                c.auth_error = traceback.format_exc()
                logger.error(f"{self.provider_name} 账号 {c.username} 校验过期报错: {traceback.format_exc()}")
            await asyncio.sleep(random.uniform(2, 5))
        for provider_name, not_auth_user_list in is_not_auth_list.items():
            if len(not_auth_user_list) > 0:
                message = f"渠道： {provider_name}, 这些账号({','.join(not_auth_user_list)})已经退登，请检查原因"
                await NoticeUtil.send_title_notice("模型平台账号检查异常", message, 'wechat')


class ModelClientPool:
    """模型客户端池 - 一个模型可有多个提供商"""

    _provider_pools: dict[str, ProviderPool] = {}
    _models: list[dict] = {}
    _model_providers: dict[str, list[str]] = {}  # model_id -> providers
    _model_rr_index: dict[str, int] = {}  # model_id -> 轮询索引
    _model_token_usages: dict[str, list[tuple[float, int]]] = defaultdict(list)
    _lock = asyncio.Lock()
    _rr_lock = asyncio.Lock()
    _refresh_task: Optional[asyncio.Task] = None
    _delete_task: Optional[asyncio.Task] = None
    _check_task: Optional[asyncio.Task] = None
    _clean_response_task: Optional[asyncio.Task] = None
    _last_response_clean_date: Optional[str] = None
    # 账号每日模型使用次数: {(provider, username, model_id, date_str): count}
    _daily_account_usage: dict[tuple[str, str, str, str], int] = {}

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
            model_aliases = config.Config.get_provider_model_aliases(provider_name)
            model_whitelist = config.Config.get_provider_model_whitelist(provider_name)
            provider_config = config.Config.get_providers().get(provider_name, {})
            provider_extra = {k: v for k, v in provider_config.items() if k not in ("accounts", "enabled", "rate_limit")}
            provider_extra.update({
                "model_aliases": model_aliases,
                "model_whitelist": model_whitelist,
                "provider_name": provider_name
            })
            pool.add_accounts(accounts, rpm, provider_extra)

    @classmethod
    def register_model(cls, model_id: str, providers: list[str]):
        """注册模型"""
        cls._model_providers[model_id] = providers

    @classmethod
    async def initialize(cls):
        """初始化"""
        tasks = [pool.init_all() for pool in cls._provider_pools.values()]
        asyncio.gather(*tasks)
        for provider_pool in cls._provider_pools.values():
            await provider_pool.event.wait()

        await cls.refresh_models()
        logger.info(f"模型初始化完成，加载 {len(cls._models)} 个模型")

        await ModelClientPool.clean_message()

        if config.Config.model_refresh_enabled():
            cls._refresh_task = asyncio.create_task(cls.refresh_models_loop())

        if config.Config.message_delete_enabled():
            cls._delete_task = asyncio.create_task(cls.delete_message_loop())

        cls._clean_response_task = asyncio.create_task(cls.clean_response_loop())

        cls._check_task = asyncio.create_task(cls.check_account_loop())

    @classmethod
    async def check_account_loop(cls):
        while True:
            await asyncio.sleep(30 * 60)
            try:
                logger.info("定时刷新账号状态...")
                await cls.check_account()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"刷新失败: {e}")

    @classmethod
    async def refresh_models_loop(cls):
        interval = config.Config.model_refresh_interval()
        logger.info(f"模型列表定时刷新启动，间隔 {interval} 分钟")
        while True:
            await asyncio.sleep(interval * 60)
            try:
                logger.info("定时刷新模型列表...")
                await cls.refresh_models()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"刷新失败: {e}")

    @classmethod
    async def delete_message_loop(cls):
        interval = config.Config.message_delete_interval()
        logger.info(f"模型列表定时刷新启动，间隔 {interval} 分钟")
        while True:
            await asyncio.sleep(interval * 60)
            try:
                logger.info("删除历史消息信息...")
                await cls.clean_message()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"刷新失败: {e}")

    @classmethod
    async def clean_response_data(cls):
        """执行 response_body 数据清理"""
        from db import PostgresClient
        keep_hours = config.Config.keep_response_hours()
        keep_days = config.Config.keep_log_days()
        logger.info(f"清理响应数据: keep_response_hours={keep_hours}, keep_log_days={keep_days}")
        try:
            await PostgresClient.cleanup_request_logs(keep_hours, keep_days)
        except Exception as e:
            logger.error(f"响应数据清理失败: {e}")

    @classmethod
    async def clean_response_loop(cls):
        """定时清理过期的 response_body 数据（每日 2:00 AM）"""
        logger.info("响应数据定时清理启动，每日 2:00 执行")
        while True:
            await asyncio.sleep(3600)
            try:
                from datetime import datetime
                today = datetime.now().strftime("%Y-%m-%d")
                if datetime.now().hour == 2 and cls._last_response_clean_date != today:
                    cls._last_response_clean_date = today
                    logger.info("执行定时 response_body 清理...")
                    await cls.clean_response_data()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"定时清理失败: {e}")

    @classmethod
    def stop(cls):
        """停止定时刷新"""
        if cls._refresh_task:
            cls._refresh_task.cancel()
            cls._refresh_task = None
        if cls._delete_task:
            cls._delete_task.cancel()
            cls._delete_task = None
        if cls._clean_response_task:
            cls._clean_response_task.cancel()
            cls._clean_response_task = None
        if cls._check_task:
            cls._check_task.cancel()
            cls._check_task = None

    @classmethod
    def get_models_response(cls) -> dict:
        """获取 OpenAI 格式模型列表"""
        return {
            "object": "list",
            "data": cls._models
        }

    @classmethod
    async def check_account(cls):
        """刷新所有模型列表（全量）"""
        for provider_name in ModelClientPool.get_provider_names():
            pool = ModelClientPool.get_provider_pool(provider_name)
            if not pool:
                continue
            try:
                await pool.check_account()
            except:
                logger.error(f"获取 {provider_name} 模型列表失败: {traceback.format_exc()}")

    @classmethod
    async def refresh_models(cls):
        """刷新所有模型列表（全量）"""
        model_list = []
        _model_providers = {}

        for provider_name in ModelClientPool.get_provider_names():
            pool = ModelClientPool.get_provider_pool(provider_name)
            if not pool:
                continue

            try:
                # 获取模型列表
                client = await pool.get_available_client()
                logger.debug(f"获取 {provider_name} 模型列表, {client}...")
                if client is None:
                    logger.debug(f"{provider_name}获取不到可用的客户端列表")
                    continue

                _model_list = await client.fetch_model_list()
                logger.debug(f"{provider_name} 模型列表: {[i['id'] for i in _model_list]}")
                for model in _model_list:
                    model_id = model["id"]
                    if model_id not in _model_providers:
                        model_list.append(model)
                    _model_providers.setdefault(model_id, []).append(provider_name)
            except:
                logger.error(f"获取 {provider_name} 模型列表失败: {traceback.format_exc()}")
        cls._models = model_list
        cls._model_providers = _model_providers

    @classmethod
    async def clean_message(cls):
        providers_config = config.Config.get_providers()
        clean_task = []
        for provider_name, provider_config in providers_config.items():
            if not provider_config.get("enabled", True):
                continue

            clear_config = config.Config.get_provider_clear_conversation_config(provider_name)
            if not clear_config.get("enabled", False):
                continue

            pool = ModelClientPool.get_provider_pool(provider_name)
            max_age_hours = clear_config.get("max_age_hours", 2)
            clean_task.append(pool.clean_message(max_age_hours))
        asyncio.gather(*clean_task)

    @classmethod
    async def _model_tpm_available(cls, model_id: str) -> bool:
        providers = cls._model_providers.get(model_id, [])
        limits = []
        for provider_name in providers:
            cfg = config.Config.get_providers().get(provider_name, {})
            limit = int(cfg.get("rate_limit", {}).get("tpm_per_model", 0) or 0)
            if limit > 0:
                limits.append(limit)
        if not limits:
            return True
        now = time.time()
        cls._model_token_usages[model_id] = [(t, n) for t, n in cls._model_token_usages[model_id] if now - t < 60]
        return sum(n for _, n in cls._model_token_usages[model_id]) < max(limits)

    @classmethod
    async def record_token_usage(cls, model_id: str, provider_name: str, username: str, tokens: int):
        if tokens <= 0:
            return
        now = time.time()
        cls._model_token_usages[model_id] = [(t, n) for t, n in cls._model_token_usages[model_id] if now - t < 60]
        cls._model_token_usages[model_id].append((now, tokens))
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return
        for client in pool.clients:
            if client.username == username:
                await client.record_tokens(tokens)
                return

    @classmethod
    async def _get_available_client_with_provider(cls, model_id: str, exclude_accounts: list[tuple[str, str]] = None) -> tuple[BaseProvider, str]:
        """轮询获取模型的可用客户端及提供商名称"""
        providers = cls._model_providers.get(model_id)

        if not providers:
            logger.debug(cls._model_providers)
            raise HTTPException(
                status_code=400,
                detail=f"模型 `{model_id}` 不存在"
            )

        exclude_accounts = exclude_accounts or []
        if not await cls._model_tpm_available(model_id):
            raise HTTPException(status_code=429, detail=f"模型 '{model_id}' 达到 TPM 限制")
        available_clients = []

        for provider_name in providers:
            pool = cls._provider_pools.get(provider_name)
            if not pool:
                continue

            for account_client in pool.clients:
                if (provider_name, account_client.username) in exclude_accounts:
                    continue

                if await account_client.is_available(record_request=False) and account_client.is_model_available(model_id):
                    available_clients.append((provider_name, account_client))

        if not available_clients:
            raise HTTPException(
                status_code=429,
                detail=f"模型 '{model_id}' 所有账号不可用"
            )

        # 按账号优先级选择，同优先级按权重随机
        best_priority = min(client.priority for _, client in available_clients)
        weighted_clients = [item for item in available_clients if item[1].priority == best_priority]
        provider_name, account_client = random.choice([
            item for item in weighted_clients
            for _ in range(item[1].weight)
        ])
        if not await account_client.is_available() or not account_client.is_model_available(model_id):
            # 当前选中的已被占满，递归重试（排除已知不可用的）
            exclude_accounts.append((provider_name, account_client.username))
            return await cls._get_available_client_with_provider(model_id, exclude_accounts)
        
        # 减少模型每日剩余额度（默认500，响应头会更新真实值）
        if model_id not in account_client.model_daily_remaining:
            account_client.model_daily_remaining[model_id] = 500
        account_client.model_daily_remaining[model_id] -= 1

        # 记录账号每日模型使用次数
        from datetime import datetime
        date_str = datetime.now().strftime('%Y-%m-%d')
        key = (provider_name, account_client.username, model_id, date_str)
        cls._daily_account_usage[key] = cls._daily_account_usage.get(key, 0) + 1

        return account_client.provider, provider_name

    @classmethod
    async def get_client(cls, model_id: str) -> BaseProvider | None:
        """轮询获取模型的可用客户端"""
        client, _ = await cls._get_available_client_with_provider(model_id)
        return client

    @classmethod
    async def get_client_with_provider(cls, model_id: str, exclude_accounts: list[tuple[str, str]] = None) -> tuple[BaseProvider, str]:
        """轮询获取模型的可用客户端及提供商名称，支持排除账号"""
        return await cls._get_available_client_with_provider(model_id, exclude_accounts)

    @classmethod
    def get_model_providers(cls, model_id: str) -> list[str]:
        """获取模型对应的提供商列表"""
        return cls._model_providers.get(model_id, [])

    @classmethod
    def get_provider_names(cls) -> list[str]:
        """获取所有提供商名称"""
        return list(cls._provider_pools.keys())

    @classmethod
    def get_provider_pool(cls, provider_name: str) -> ProviderPool:
        """获取提供商账号池"""
        return cls._provider_pools.get(provider_name)

    @classmethod
    def get_model_info(cls, model_id: str) -> dict | None:
        """获取模型信息"""
        for model in cls._models:
            if model.get("id") == model_id:
                return model
        return None

    @classmethod
    def update_account_quota_from_headers(cls, provider_name: str, username: str, headers: dict, model_id: str | None = None):
        """通过 provider + username 更新账号配额（大小写不敏感）"""
        pool = cls._provider_pools.get(provider_name)
        if not pool:
            return
        for client in pool.clients:
            if client.username == username:
                client.update_quota_from_headers(headers, model_id)
                # 同时同步到 provider 的 CountQuota
                if hasattr(client.provider, 'update_quota_from_headers'):
                    client.provider.update_quota_from_headers(headers)
                return

    @classmethod
    def get_account_daily_usage(cls, username: str) -> list[dict]:
        """获取指定账号今日每个模型的使用次数"""
        from datetime import datetime
        date_str = datetime.now().strftime('%Y-%m-%d')
        by_model: dict[str, int] = {}
        for (_provider, user, model_id, d), count in cls._daily_account_usage.items():
            if user == username and d == date_str:
                by_model[model_id] = by_model.get(model_id, 0) + count
        return [{"model": model, "count": count} for model, count in sorted(by_model.items())]

    @classmethod
    def reset_account_daily_usage(cls, username: str | None = None):
        """重置账号每日使用统计（不传则重置全部）"""
        from datetime import datetime
        date_str = datetime.now().strftime('%Y-%m-%d')
        if username is None:
            cls._daily_account_usage.clear()
        else:
            keys_to_remove = [k for k in cls._daily_account_usage if k[1] == username and k[3] == date_str]
            for k in keys_to_remove:
                del cls._daily_account_usage[k]
