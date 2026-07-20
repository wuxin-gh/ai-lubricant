"""只读启动依赖配置：环境变量优先，其次 env.ini。

读取优先级：环境变量优先，其次 env.ini 对应 [section] 字段。
env.ini 取代旧的 config.json。业务配置（渠道/模型/api_keys 等）仍存 PostgreSQL/Redis，
不在此文件；此处只放连接依赖与可选兼容层开关。
"""
from __future__ import annotations

import configparser
import os
from pathlib import Path
from typing import Any


# 启动配置文件。名称保留为 CONFIG_FILE 以兼容既有 import（config.py），现指向 env.ini。
CONFIG_FILE = Path(__file__).parent / "env.ini"

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


class ConfigurationError(RuntimeError):
    """启动依赖配置缺失或无效。"""


def _error(message: str) -> ConfigurationError:
    return ConfigurationError(f"启动配置无效: {message}")


def load_bootstrap_config() -> dict[str, dict[str, str]]:
    """解析 env.ini 为 {section: {key: value}}。文件不存在时返回空（全部依赖环境变量）。"""
    if not CONFIG_FILE.exists():
        return {}
    parser = configparser.ConfigParser()
    try:
        # 保留 key 大小写；INI 默认会 lower-case，配置里统一用小写 key，无影响。
        parser.read(CONFIG_FILE, encoding="utf-8")
    except configparser.Error as exc:
        raise _error(f"{CONFIG_FILE.name} 不是有效 INI") from exc
    return {section: dict(parser.items(section)) for section in parser.sections()}


def _section(name: str) -> dict[str, str]:
    return load_bootstrap_config().get(name, {})


def get_ini_section(name: str) -> dict[str, str]:
    """公开的 section 读取入口，供可选兼容层（monkeycode/clickhouse）复用。"""
    return _section(name)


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
    if raw is None or not str(raw).strip():
        raw = section.get(name)
        source = f"{CONFIG_FILE.name}.{label}"
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _error(f"缺少 {label}；请设置 {env_name} 或 {CONFIG_FILE.name} 对应字段")
    try:
        value = int(str(raw).strip())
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
        if raw is None or not str(raw).strip():
            raw = section.get(field, default)
            source = f"{CONFIG_FILE.name}.postgres.{field}"
        try:
            value = int(str(raw).strip())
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
    """从 INI 字符串解析 bool（env.ini 值均为字符串）。缺失或无法解析则报错。"""
    if name not in section:
        raise _error(f"缺少 {label}；请设置 {CONFIG_FILE.name} 对应字段")
    raw = section.get(name)
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise _error(f"{CONFIG_FILE.name}.{label} 必须是 boolean（true/false）")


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
