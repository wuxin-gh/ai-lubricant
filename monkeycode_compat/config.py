"""Environment-driven configuration for the optional MonkeyCode compatibility layer.

Resolution order for every setting: environment variable first, then the matching
key in ``env.ini`` (``[monkeycode]`` / ``[clickhouse]`` sections), then a built-in
default. This mirrors the main ``bootstrap_config`` contract so there is one
config mechanism across the whole service (env-first, ini fallback) — no more
config.json.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

_TRUE_VALUES = {"1", "true", "yes", "on"}


def _ini(section: str) -> dict[str, str]:
    """Read an env.ini section, tolerating any bootstrap import/parse failure."""
    try:
        from bootstrap_config import get_ini_section

        return get_ini_section(section)
    except Exception:
        return {}


def _resolve(env_name: str, ini_section: dict[str, str], ini_key: str, default: str) -> str:
    """Env var first, then env.ini section key, then default."""
    raw = os.getenv(env_name)
    if raw is not None and raw.strip():
        return raw.strip()
    value = ini_section.get(ini_key)
    if value is not None and str(value).strip():
        return str(value).strip()
    return default


def _resolve_bool(env_name: str, ini_section: dict[str, str], ini_key: str, default: bool = False) -> bool:
    raw = os.getenv(env_name)
    if raw is not None:
        return raw.strip().lower() in _TRUE_VALUES
    value = ini_section.get(ini_key)
    if value is not None and str(value).strip():
        return str(value).strip().lower() in _TRUE_VALUES
    return default


def _resolve_int(env_name: str, ini_section: dict[str, str], ini_key: str, default: int) -> int:
    raw = _resolve(env_name, ini_section, ini_key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class MonkeyCodeCompatSettings:
    enabled: bool
    database_url: str
    user_adapter_enabled: bool
    system_user_id: str
    system_user_name: str
    system_user_email: str
    clickhouse_enabled: bool
    clickhouse_capture_enabled: bool
    clickhouse_addr: str
    clickhouse_database: str
    clickhouse_username: str
    clickhouse_password: str
    clickhouse_ttl_days: int
    clickhouse_max_payload_bytes: int
    # agent-compose (external VM/task orchestration). Client adapter only;
    # disabled by default. When disabled, task orchestration calls are no-ops
    # and the task surface degrades to storage/read only.
    agent_compose_enabled: bool
    agent_compose_base_url: str
    agent_compose_token: str
    agent_compose_timeout: int


def load_settings() -> MonkeyCodeCompatSettings:
    mc = _ini("monkeycode")
    ch = _ini("clickhouse")
    return MonkeyCodeCompatSettings(
        enabled=_resolve_bool("MONKEYCODE_COMPAT_ENABLED", mc, "compat_enabled"),
        database_url=_resolve("MONKEYCODE_DATABASE_URL", mc, "database_url", ""),
        user_adapter_enabled=_resolve_bool("MONKEYCODE_USER_ADAPTER_ENABLED", mc, "user_adapter_enabled"),
        system_user_id=_resolve(
            "MONKEYCODE_SYSTEM_USER_ID", mc, "system_user_id", "00000000-0000-0000-0000-000000000001"
        ),
        system_user_name=_resolve("MONKEYCODE_SYSTEM_USER_NAME", mc, "system_user_name", "system"),
        system_user_email=_resolve(
            "MONKEYCODE_SYSTEM_USER_EMAIL", mc, "system_user_email", "system@model-api.local"
        ),
        clickhouse_enabled=_resolve_bool("CLICKHOUSE_REQUEST_PAYLOAD_ENABLED", ch, "request_payload_enabled"),
        clickhouse_capture_enabled=_resolve_bool(
            "CLICKHOUSE_REQUEST_PAYLOAD_CAPTURE_ENABLED", ch, "request_payload_capture_enabled"
        ),
        clickhouse_addr=_resolve("CLICKHOUSE_ADDR", ch, "addr", ""),
        clickhouse_database=_resolve("CLICKHOUSE_DATABASE", ch, "database", "model_api_logs"),
        clickhouse_username=_resolve("CLICKHOUSE_USERNAME", ch, "username", ""),
        clickhouse_password=_resolve("CLICKHOUSE_PASSWORD", ch, "password", ""),
        clickhouse_ttl_days=_resolve_int("CLICKHOUSE_REQUEST_PAYLOAD_TTL_DAYS", ch, "request_payload_ttl_days", 30),
        clickhouse_max_payload_bytes=_resolve_int("CLICKHOUSE_MAX_PAYLOAD_BYTES", ch, "max_payload_bytes", 262144),
        agent_compose_enabled=_resolve_bool("AGENT_COMPOSE_ENABLED", mc, "agent_compose_enabled"),
        agent_compose_base_url=_resolve("AGENT_COMPOSE_BASE_URL", mc, "agent_compose_base_url", ""),
        agent_compose_token=_resolve("AGENT_COMPOSE_TOKEN", mc, "agent_compose_token", ""),
        agent_compose_timeout=_resolve_int("AGENT_COMPOSE_TIMEOUT", mc, "agent_compose_timeout", 30),
    )


settings = load_settings()
