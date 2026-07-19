"""只读启动依赖配置：环境变量优先，其次 config.json。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


CONFIG_FILE = Path(__file__).parent / "config.json"


class ConfigurationError(RuntimeError):
    """启动依赖配置缺失或无效。"""


def _error(message: str) -> ConfigurationError:
    return ConfigurationError(f"启动配置无效: {message}")


def load_bootstrap_config() -> dict[str, Any]:
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        # 所有必填值都由环境变量提供时，不要求存在启动文件。
        return {}
    except json.JSONDecodeError as exc:
        raise _error(f"{CONFIG_FILE.name} 不是有效 JSON") from exc
    if not isinstance(data, dict):
        raise _error(f"{CONFIG_FILE.name} 顶层必须是对象")
    return data


def _section(name: str) -> dict[str, Any]:
    value = load_bootstrap_config().get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _error(f"{CONFIG_FILE.name}.{name} 必须是对象")
    return value


def _required_text(section: dict[str, Any], name: str, env_names: tuple[str, ...], label: str) -> str:
    for env_name in env_names:
        value = os.getenv(env_name)
        if value is not None:
            value = value.strip()
            if value:
                return value
    value = section.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip()
    env_hint = env_names[0] if env_names else None
    if env_hint:
        raise _error(f"缺少 {label}；请设置 {env_hint} 或 {CONFIG_FILE.name} 对应字段")
    raise _error(f"缺少 {label}；请设置 {CONFIG_FILE.name} 对应字段")


def _required_int(
    section: dict[str, Any],
    name: str,
    env_name: str,
    label: str,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    raw = os.getenv(env_name)
    source = env_name
    if raw is None or not raw.strip():
        raw = section.get(name)
        source = f"{CONFIG_FILE.name}.{label}"
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _error(f"缺少 {label}；请设置 {env_name} 或 {CONFIG_FILE.name} 对应字段")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise _error(f"{source} 必须是整数") from exc
    if value < minimum or (maximum is not None and value > maximum):
        range_text = f"{minimum}-{maximum}" if maximum is not None else f">= {minimum}"
        raise _error(f"{source} 必须在范围 {range_text} 内")
    return value


def get_postgres_config() -> dict[str, Any]:
    section = _section("postgres")
    return {
        "host": _required_text(section, "host", ("POSTGRES_HOST",), "PostgreSQL host"),
        "port": _required_int(section, "port", "POSTGRES_PORT", "postgres.port", minimum=1, maximum=65535),
        "user": _required_text(section, "user", ("POSTGRES_USER",), "PostgreSQL user"),
        "password": _required_text(section, "password", ("POSTGRES_PASSWORD",), "PostgreSQL password"),
        "database": _required_text(
            section,
            "database",
            ("POSTGRES_DATABASE", "POSTGRES_DB"),
            "PostgreSQL database",
        ),
    }


def get_postgres_pool_limits() -> dict[str, int]:
    section = _section("postgres")

    def optional_int(env_name: str, field: str, default: int) -> int:
        raw = os.getenv(env_name)
        source = env_name
        if raw is None or not raw.strip():
            raw = section.get(field, default)
            source = f"{CONFIG_FILE.name}.postgres.{field}"
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise _error(f"{source} 必须是整数") from exc
        if value < 1:
            raise _error(f"{source} 必须大于等于 1")
        return value

    min_size = optional_int("POSTGRES_POOL_MIN_SIZE", "pool_min_size", 1)
    max_size = optional_int("POSTGRES_POOL_MAX_SIZE", "pool_max_size", 10)
    if min_size > max_size:
        raise _error("postgres.pool_min_size 不能大于 postgres.pool_max_size")
    return {"min_size": min_size, "max_size": max_size}


def _required_bool(section: dict[str, Any], name: str, label: str) -> bool:
    if name not in section:
        raise _error(f"缺少 {label}；请设置 {CONFIG_FILE.name} 对应字段")
    value = section.get(name)
    if not isinstance(value, bool):
        raise _error(f"{CONFIG_FILE.name}.{label} 必须是 boolean")
    return value


def get_redis_config() -> dict[str, Any]:
    section = _section("redis")
    prefix_key = _required_text(section, "prefix_key", (), "redis.prefix_key")
    max_connections = _required_int(section, "max_connections", "REDIS_MAX_CONNECTIONS", "redis.max_connections", minimum=1)

    return {
        "prefix_key": prefix_key,
        "host": _required_text(section, "host", ("REDIS_HOST",), "Redis host"),
        "port": _required_int(section, "port", "REDIS_PORT", "redis.port", minimum=1, maximum=65535),
        "db": _required_int(section, "db", "REDIS_DB", "redis.db", minimum=0),
        "decode_responses": _required_bool(section, "decode_responses", "redis.decode_responses"),
        "max_connections": max_connections,
    }
