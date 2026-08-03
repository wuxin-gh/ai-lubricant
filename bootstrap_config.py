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


def update_ini_section(section: str, updates: dict[str, str]) -> None:
    """Read-modify-write a single ``env.ini`` section, touching only given keys.

    Comment-preserving: operates line-by-line rather than through
    ``configparser.write`` (which would strip every ``#`` comment and blank
    line — env.ini is heavily documented in Chinese). Existing ``key = value``
    lines inside the target section are rewritten in place; keys not already
    present are appended at the end of the section. Every other section, key,
    comment, and blank line is preserved byte-for-byte. Creates the section (and
    the file) when missing. Values are written verbatim as strings — the caller
    serializes bool/int to INI text (``true``/``false`` for bools). The write is
    atomic: a temp file in the same directory is fully written then
    ``os.replace``-d over the target, so a crash mid-write never truncates
    env.ini.
    """
    remaining = dict(updates)
    lines = CONFIG_FILE.read_text(encoding="utf-8").splitlines() if CONFIG_FILE.exists() else []

    out: list[str] = []
    in_target = False
    section_seen = False
    target_header = f"[{section}]"

    def _flush_remaining() -> None:
        """Append any keys not found in the section before leaving it."""
        for key, value in remaining.items():
            out.append(f"{key} = {'' if value is None else str(value)}")
        remaining.clear()

    for raw in lines:
        stripped = raw.strip()
        # Section header line: entering/leaving sections.
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_target:
                # Leaving the target section — append leftover keys first.
                _flush_remaining()
                in_target = False
            if stripped == target_header:
                in_target = True
                section_seen = True
            out.append(raw)
            continue
        if in_target and remaining:
            # Match ``key = value`` / ``key=value`` (ignore comment lines).
            if stripped and not stripped.startswith(("#", ";")) and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in remaining:
                    value = remaining.pop(key)
                    out.append(f"{key} = {'' if value is None else str(value)}")
                    continue
        out.append(raw)

    # File ended while still inside the target section: flush leftovers there.
    if in_target and remaining:
        _flush_remaining()
    # Target section never appeared: append it (with remaining keys) at EOF.
    if not section_seen and remaining:
        if out and out[-1].strip():
            out.append("")
        out.append(target_header)
        _flush_remaining()

    tmp_path = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
    tmp_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp_path, CONFIG_FILE)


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
        # 命令级响应超时（秒）：单条 Redis 命令等回包超过此值即抛 TimeoutError，由
        # coredis 默认 RetryPolicy 重试/重连自愈，避免网络半开/服务端卡顿时命令永久
        # 挂死拖垮整个进程（所有 admin 接口鉴权都要过 Redis）。默认 10s；正常命令毫秒
        # 返回，绝不会误伤。不影响 pubsub 消息消费（走独立 push buffer，不经此超时）。
        "stream_timeout": _optional_int(section, "stream_timeout", ("REDIS_STREAM_TIMEOUT",), 10),
        # 连接获取超时（秒）：从连接池 acquire 一条可用连接的最长等待。stream_timeout 只
        # 管「拿到连接后等回包」，管不到「等着从池里拿连接」——若某条连接被弄脏/卡死后
        # 未能正确归还，后续请求会在 pool.get_connection() 里永久无超时等待（不自愈、
        # 必须重启）。此值给「等连接」也加上硬超时兜底。默认 10s。
        "pool_timeout": _optional_int(section, "pool_timeout", ("REDIS_POOL_TIMEOUT",), 10),
    }


def _optional_text(section: dict[str, Any], name: str, env_names: tuple[str, ...], default: str) -> str:
    """可选文本：环境变量优先，其次 env.ini，最后默认（缺失不报错）。"""
    for env_name in env_names:
        raw = os.getenv(env_name)
        if raw is not None and raw.strip():
            return raw.strip()
    value = section.get(name)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _optional_bool(section: dict[str, Any], name: str, env_names: tuple[str, ...], default: bool = False) -> bool:
    """可选布尔：环境变量优先，其次 env.ini，最后默认。无法解析视为默认。"""
    for env_name in env_names:
        raw = os.getenv(env_name)
        if raw is not None and str(raw).strip():
            return str(raw).strip().lower() in _TRUE_VALUES
    value = section.get(name)
    if value is not None and str(value).strip():
        return str(value).strip().lower() in _TRUE_VALUES
    return default


def _optional_int(section: dict[str, Any], name: str, env_names: tuple[str, ...], default: int) -> int:
    """可选整数：环境变量优先，其次 env.ini，最后默认。无法解析视为默认。"""
    raw: Any = None
    for env_name in env_names:
        candidate = os.getenv(env_name)
        if candidate is not None and candidate.strip():
            raw = candidate
            break
    if raw is None:
        raw = section.get(name)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def get_clickhouse_config() -> dict[str, Any]:
    """ClickHouse 请求 payload 双写数据源配置（可选，默认关闭）。

    与 postgres/redis 并列的一等数据源：环境变量优先，其次 env.ini [clickhouse]，
    最后内置默认。缺失不报错——未启用时整个双写通道短路。
    """
    section = _section("clickhouse")
    return {
        "enabled": _optional_bool(section, "request_payload_enabled", ("CLICKHOUSE_REQUEST_PAYLOAD_ENABLED",)),
        "capture_enabled": _optional_bool(
            section, "request_payload_capture_enabled", ("CLICKHOUSE_REQUEST_PAYLOAD_CAPTURE_ENABLED",)
        ),
        "addr": _optional_text(section, "addr", ("CLICKHOUSE_ADDR",), ""),
        "database": _optional_text(section, "database", ("CLICKHOUSE_DATABASE",), "model_api_logs"),
        "username": _optional_text(section, "username", ("CLICKHOUSE_USERNAME",), ""),
        "password": _optional_text(section, "password", ("CLICKHOUSE_PASSWORD",), ""),
        "ttl_days": _optional_int(section, "request_payload_ttl_days", ("CLICKHOUSE_REQUEST_PAYLOAD_TTL_DAYS",), 30),
        "max_payload_bytes": _optional_int(section, "max_payload_bytes", ("CLICKHOUSE_MAX_PAYLOAD_BYTES",), 262144),
    }
