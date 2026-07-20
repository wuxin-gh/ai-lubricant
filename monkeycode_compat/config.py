"""Environment-driven configuration for the optional MonkeyCode compatibility layer."""
from __future__ import annotations

import os
from dataclasses import dataclass

_TRUE_VALUES = {"1", "true", "yes", "on"}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE_VALUES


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
    return MonkeyCodeCompatSettings(
        enabled=_env_bool("MONKEYCODE_COMPAT_ENABLED"),
        database_url=os.getenv("MONKEYCODE_DATABASE_URL", "").strip(),
        user_adapter_enabled=_env_bool("MONKEYCODE_USER_ADAPTER_ENABLED"),
        system_user_id=os.getenv(
            "MONKEYCODE_SYSTEM_USER_ID", "00000000-0000-0000-0000-000000000001"
        ).strip(),
        system_user_name=os.getenv("MONKEYCODE_SYSTEM_USER_NAME", "system").strip(),
        system_user_email=os.getenv(
            "MONKEYCODE_SYSTEM_USER_EMAIL", "system@model-api.local"
        ).strip(),
        clickhouse_enabled=_env_bool("CLICKHOUSE_REQUEST_PAYLOAD_ENABLED"),
        clickhouse_capture_enabled=_env_bool("CLICKHOUSE_REQUEST_PAYLOAD_CAPTURE_ENABLED"),
        clickhouse_addr=os.getenv("CLICKHOUSE_ADDR", "").strip(),
        clickhouse_database=os.getenv("CLICKHOUSE_DATABASE", "model_api_logs").strip(),
        clickhouse_username=os.getenv("CLICKHOUSE_USERNAME", "").strip(),
        clickhouse_password=os.getenv("CLICKHOUSE_PASSWORD", "").strip(),
        clickhouse_ttl_days=int(os.getenv("CLICKHOUSE_REQUEST_PAYLOAD_TTL_DAYS", "30")),
        clickhouse_max_payload_bytes=int(os.getenv("CLICKHOUSE_MAX_PAYLOAD_BYTES", "262144")),
        agent_compose_enabled=_env_bool("AGENT_COMPOSE_ENABLED"),
        agent_compose_base_url=os.getenv("AGENT_COMPOSE_BASE_URL", "").strip(),
        agent_compose_token=os.getenv("AGENT_COMPOSE_TOKEN", "").strip(),
        agent_compose_timeout=int(os.getenv("AGENT_COMPOSE_TIMEOUT", "30")),
    )


settings = load_settings()
