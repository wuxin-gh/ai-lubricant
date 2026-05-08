"""配置管理模块"""
import json
import os
from pathlib import Path
from typing import Optional

CONFIG_FILE = Path(__file__).parent / "config.json"
CONFIG_DIR = Path(__file__).parent / "config"


class Config:
    """配置管理 - 静态类"""

    _config: dict = None
    _providers: dict = None

    @classmethod
    def _load(cls) -> dict:
        """加载配置"""
        if cls._config is None:
            if not CONFIG_FILE.exists():
                raise FileNotFoundError(f"配置文件不存在: {CONFIG_FILE}")
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cls._config = json.load(f)
        return cls._config

    @classmethod
    def _load_providers(cls) -> dict:
        """从 config/ 目录加载各渠道独立配置文件"""
        if cls._providers is not None:
            return cls._providers

        cls._providers = {}
        if not CONFIG_DIR.exists():
            return cls._providers

        for config_file in sorted(CONFIG_DIR.glob("*.json")):
            provider_name = config_file.stem
            try:
                with open(config_file, "r", encoding="utf-8") as f:
                    cls._providers[provider_name] = json.load(f)
            except Exception:
                pass
        return cls._providers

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
    def get_api_key_config(cls, api_key: str) -> Optional[dict]:
        keys = cls._load().get("api_keys", {}).get("keys", [])
        for k in keys:
            if k.get("key") == api_key:
                return k
        return None

    @classmethod
    def get_api_key_rate_limit(cls, api_key: str) -> dict:
        key_config = cls.get_api_key_config(api_key)
        if key_config:
            return key_config.get("rate_limit", {"requests_per_minute": 60, "requests_per_day": 1000})
        return {"requests_per_minute": 60, "requests_per_day": 1000}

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
            return provider_config.get("rate_limit", {}).get("rpm_per_account", 30)
        return 30

    @classmethod
    def get_provider_retry_on_429(cls, provider: str) -> bool:
        """获取提供商 429 重试配置"""
        provider_config = cls.get_providers().get(provider)
        if provider_config:
            return provider_config.get("retry_on_429", False)
        return False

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
        return {
            "prefix_key": "marsview",
            "host": os.getenv("REDIS_HOST", "10.31.2.56" if not cls.is_debug() else "nas.21497624.xyz"),
            "port": int(os.getenv("REDIS_PORT", 6479)),
            "db": int(os.getenv("REDIS_DB", 8)),
            "decode_responses": True,
            "max_connections": 500,
        }


# 兼容旧代码
is_debug = Config.is_debug()
redis = Config.get_redis_config()
tool_url = os.getenv("TOOL_URL", "http://nas.21497624.xyz:14828" if is_debug else "http://10.31.2.56:14828")
notice_url = os.getenv("TOOL_URL", "http://nas.21497624.xyz:14827" if is_debug else "http://10.31.2.56:14827")

