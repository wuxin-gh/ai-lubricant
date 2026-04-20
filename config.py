"""配置管理模块"""
import json
import os
from pathlib import Path
from typing import Optional

CONFIG_FILE = Path(__file__).parent / "config.json"


class Config:
    """配置管理 - 静态类"""

    _config: dict = None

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
    def reload(cls) -> dict:
        """重新加载配置"""
        cls._config = None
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
            return key_config.get("rate_limit", {"rpm": 60, "rpd": 1000})
        return {"rpm": 60, "rpd": 1000}

    # ==================== Providers ====================
    @classmethod
    def get_providers(cls) -> dict:
        return cls._load().get("providers", {})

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

    # ==================== Server ====================
    @classmethod
    def get_server_host(cls) -> str:
        return cls._load().get("server", {}).get("host", "0.0.0.0")

    @classmethod
    def get_server_port(cls) -> int:
        return cls._load().get("server", {}).get("port", 8000)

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

    @classmethod
    def get_browser_ws_endpoint(cls) -> str:
        return os.getenv(
            "BROWSER_WS_ENDPOINT",
            "ws://nas.21497624.xyz:3009?proxy=residential" if cls.is_debug()
            else "ws://10.31.2.56:3009?proxy=residential"
        )

    @classmethod
    def get_proxy_url(cls) -> str:
        return os.getenv(
            "PROXY_URL",
            "http://10.31.2.56:20171" if not cls.is_debug() else "http://127.0.0.1:7890"
        )


# 兼容旧代码
is_debug = Config.is_debug()
redis = Config.get_redis_config()
browser_ws_endpoint = Config.get_browser_ws_endpoint()
proxy_server_url = Config.get_proxy_url()
tool_url = os.getenv("TOOL_URL", "http://127.0.0.1:8000" if is_debug else "http://10.31.2.56:8080")
cf_proxy_url = os.getenv("PROXY_URL", "https://proxy.comic.xin")