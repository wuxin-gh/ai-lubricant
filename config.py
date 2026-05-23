"""配置管理模块"""
import os
import secrets
from pathlib import Path
from typing import Optional

from config_store import FileConfigStore, PostgresConfigStore, RedisConfigStore

CONFIG_FILE = Path(__file__).parent / "config.json"
CONFIG_STORE = RedisConfigStore(PostgresConfigStore(FileConfigStore(CONFIG_FILE)))


class Config:
    """配置管理 - 静态类"""

    _config: dict = None
    _providers: dict = None
    _api_keys_cache: list[dict] = []

    @classmethod
    def _load(cls) -> dict:
        """加载配置"""
        if cls._config is None:
            cls._config = CONFIG_STORE.read_main()
        return cls._config

    @classmethod
    def _load_providers(cls) -> dict:
        """从数据库加载渠道配置"""
        if cls._providers is not None:
            return cls._providers

        cls._providers = CONFIG_STORE.list_providers()
        return cls._providers

    @classmethod
    async def initialize_store(cls):
        if hasattr(CONFIG_STORE, "init"):
            await CONFIG_STORE.init()
        cls.reload()
        await cls.refresh_api_keys_cache()

    @classmethod
    async def refresh_api_keys_cache(cls):
        try:
            from db import PostgresClient
            keys = await PostgresClient.list_api_keys()
            cls._api_keys_cache = keys
        except Exception:
            cls._api_keys_cache = []

    @classmethod
    async def reload_async(cls) -> dict:
        cls._config = None
        cls._providers = None
        return await cls._load_async()

    @classmethod
    async def _load_async(cls) -> dict:
        if cls._config is None:
            if hasattr(CONFIG_STORE, "read_main_async"):
                cls._config = await CONFIG_STORE.read_main_async()
            else:
                cls._config = CONFIG_STORE.read_main()
        return cls._config

    @classmethod
    async def _load_providers_async(cls) -> dict:
        if cls._providers is not None:
            return cls._providers
        if hasattr(CONFIG_STORE, "list_providers_async"):
            cls._providers = await CONFIG_STORE.list_providers_async()
        else:
            cls._providers = CONFIG_STORE.list_providers()
        return cls._providers

    @classmethod
    async def get_providers_async(cls) -> dict:
        return await cls._load_providers_async()

    @classmethod
    async def get_main_async(cls) -> dict:
        return await cls._load_async()

    @classmethod
    def reload(cls) -> dict:
        """重新加载配置"""
        cls._config = None
        cls._providers = None
        return cls._load()

    # ==================== API Key ====================
    @classmethod
    def api_keys_enabled(cls) -> bool:
        return cls._load().get("api_keys", {}).get("enabled", False)

    @classmethod
    def get_api_key_config(cls, api_key: str, include_disabled: bool = False) -> Optional[dict]:
        if not api_key:
            return None
        for k in cls._api_keys_cache:
            key = k.get("key") or ""
            if secrets.compare_digest(str(key), str(api_key)) and (include_disabled or not k.get("disabled")):
                return k
        return None

    @classmethod
    def get_api_key_rate_limit(cls, api_key: str) -> dict:
        key_config = cls.get_api_key_config(api_key)
        if key_config:
            rate_limit = key_config.get("rate_limit") or {}
            return rate_limit if isinstance(rate_limit, dict) else {}
        return {"requests_per_minute": 60, "requests_per_day": 1000}

    # ==================== Model Routing ====================
    @classmethod
    def get_model_routes(cls) -> list[dict]:
        routes = cls._load().get("model_routes", {}).get("routes", [])
        return routes if isinstance(routes, list) else []

    @classmethod
    def get_model_groups(cls) -> dict:
        groups = cls._load().get("model_groups", {}).get("groups", {})
        return groups if isinstance(groups, dict) else {}

    @classmethod
    def get_enabled_model_groups(cls) -> dict:
        return {
            name: group for name, group in cls.get_model_groups().items()
            if isinstance(group, dict) and group.get("enabled", True) and isinstance(group.get("models"), list) and group.get("models")
        }

    @classmethod
    def is_model_group(cls, model: str) -> bool:
        return model in cls.get_enabled_model_groups()

    @classmethod
    def get_model_group_models(cls, model: str) -> list[str]:
        group = cls.get_enabled_model_groups().get(model) or {}
        groups = cls.get_enabled_model_groups()
        return [m for m in group.get("models", []) if isinstance(m, str) and m and m not in groups]

    @classmethod
    def _api_key_scope_matches(cls, scoped: dict, api_key: str | None = None, api_key_name: str | None = None) -> bool:
        if scoped.get("use_all_api_keys") is True:
            return True

        key_config = cls.get_api_key_config(api_key) if api_key else None
        api_key_id = key_config.get("id") if key_config else None
        names = {str(x) for x in scoped.get("api_key_names", []) if x is not None}
        ids = {str(x) for x in scoped.get("api_key_ids", []) if x is not None}
        keys = {str(x) for x in scoped.get("api_keys", []) if x is not None}

        legacy_api_key = scoped.get("api_key")
        legacy_api_key_name = scoped.get("api_key_name")
        has_scope = bool(names or ids or keys or legacy_api_key or legacy_api_key_name)
        if not has_scope:
            return False

        if api_key and (legacy_api_key == api_key or api_key in keys):
            return True
        if api_key_name and (legacy_api_key_name == api_key_name or api_key_name in names or api_key_name in keys):
            return True
        if api_key_id is not None and str(api_key_id) in ids:
            return True
        if key_config and key_config.get("name") and str(key_config.get("name")) in names:
            return True
        return False

    @classmethod
    def model_group_allows_api_key(cls, model: str, api_key: str | None = None, api_key_name: str | None = None) -> bool:
        group = cls.get_enabled_model_groups().get(model)
        return bool(group and cls._api_key_scope_matches(group, api_key, api_key_name))

    @classmethod
    def resolve_model_route(cls, model: str, api_key: str | None = None, api_key_name: str | None = None) -> dict | None:
        routes = [r for r in cls.get_model_routes() if isinstance(r, dict) and r.get("enabled", True) and r.get("model") == model]
        for route in routes:
            if cls._api_key_scope_matches(route, api_key, api_key_name):
                return dict(route)
        return None

    # ==================== Providers ====================
    @classmethod
    def get_providers(cls) -> dict:
        return cls._load_providers()

    @classmethod
    def get_provider_accounts(cls, provider: str) -> list[dict]:
        provider_config = cls.get_providers().get(provider)
        if provider_config:
            return provider_config.get("accounts", [])
        return []

    @classmethod
    def get_provider_rpm_limit(cls, provider: str) -> int:
        provider_config = cls.get_providers().get(provider)
        if provider_config:
            rate_limit = provider_config.get("rate_limit", {})
            return rate_limit.get("rpm_per_account", rate_limit.get("requests_per_minute_per_account", 30))
        return 30

    @classmethod
    def get_provider_retry_count(cls, provider: str) -> int:
        provider_config = cls.get_providers().get(provider) or {}
        if provider_config.get("retry_count") is not None:
            return int(provider_config.get("retry_count") or 0)
        return int(cls._load().get("retry", {}).get("max_retries", 3) or 0)

    @classmethod
    def get_provider_model_aliases(cls, provider: str) -> dict:
        """获取提供商模型别名配置（配置文件固定映射）"""
        provider_config = cls.get_providers().get(provider)
        if provider_config:
            return provider_config.get("model_aliases", {})
        return {}

    @classmethod
    def get_provider_model_whitelist(cls, provider: str) -> list[str]:
        """获取提供商模型白名单"""
        provider_config = cls.get_providers().get(provider)
        if provider_config:
            return provider_config.get("model_whitelist", [])
        return []

    @classmethod
    def is_provider_enabled(cls, provider: str) -> bool:
        provider_config = cls.get_providers().get(provider)
        return provider_config.get("enabled", True) if provider_config else False

    # ==================== Model Refresh ====================
    @classmethod
    def model_refresh_enabled(cls) -> bool:
        return cls._load().get("model_refresh", {}).get("enabled", False)

    @classmethod
    def model_refresh_interval(cls) -> int:
        return cls._load().get("model_refresh", {}).get("interval_minutes", 30)

    # ==================== Chat Delete ====================
    @classmethod
    def message_delete_enabled(cls) -> bool:
        return cls._load().get("message_delete", {}).get("enabled", False)

    @classmethod
    def message_delete_interval(cls) -> int:
        return cls._load().get("message_delete", {}).get("interval_minutes", 30)

    @classmethod
    def get_provider_clear_conversation_config(cls, provider: str) -> dict:
        """获取提供商清除对话配置"""
        provider_config = cls.get_providers().get(provider)
        if provider_config:
            return provider_config.get("clear_conversation", {})
        return {}

    # ==================== Logging ====================
    @classmethod
    def get_log_level(cls) -> str:
        return cls._load().get("logging", {}).get("level", "DEBUG").upper()

    @classmethod
    def system_debug_enabled(cls) -> bool:
        return bool(cls._load().get("system", {}).get("debug", False))

    # ==================== Server ====================
    @classmethod
    def get_server_host(cls) -> str:
        return cls._load().get("server", {}).get("host", "0.0.0.0")

    @classmethod
    def get_server_port(cls) -> int:
        return cls._load().get("server", {}).get("port", 8000)

    # ==================== Log Retention ====================
    @classmethod
    def get_log_retention_max_entries(cls) -> int:
        return cls._load().get("log_retention", {}).get("max_entries", 200)

    # ==================== Environment ====================
    @classmethod
    def is_debug(cls) -> bool:
        return os.getenv("DEBUG", "true").lower() == "true"

    @classmethod
    def get_redis_config(cls) -> dict:
        config = cls._load().get("redis", {})
        return {
            "prefix_key": config.get("prefix_key", "marsview"),
            "host": config.get("host") or os.getenv("REDIS_HOST", "10.31.2.56" if not cls.is_debug() else "nas.21497624.xyz"),
            "port": config.get("port") if config.get("port") is not None else int(os.getenv("REDIS_PORT", 6479)),
            "db": config.get("db") if config.get("db") is not None else int(os.getenv("REDIS_DB", 8)),
            "decode_responses": config.get("decode_responses", True),
            "max_connections": config.get("max_connections", 500),
        }


    # ==================== Data Retention ====================
    @classmethod
    def keep_response_hours(cls) -> int:
        return cls._load().get("data_retention", {}).get("keep_response_hours", 24)

    @classmethod
    def keep_log_days(cls) -> int:
        return cls._load().get("data_retention", {}).get("keep_log_days", 7)


# 兼容旧代码
is_debug = Config.is_debug()
redis = Config.get_redis_config()
tool_url = os.getenv("TOOL_URL", "http://nas.21497624.xyz:14828" if is_debug else "http://10.31.2.56:14828")
notice_url = os.getenv("TOOL_URL", "http://nas.21497624.xyz:14827" if is_debug else "http://10.31.2.56:14827")

