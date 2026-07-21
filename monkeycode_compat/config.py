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
from urllib.parse import quote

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
    # Bootstrap admin (idempotent first C-side platform user). Empty email
    # disables seeding — the layer then starts with an empty ``mc_users`` table.
    # This gives a login-able account out of the box for verification.
    bootstrap_admin_email: str
    bootstrap_admin_password: str
    bootstrap_admin_name: str
    # agent-compose (external VM/task orchestration). Client adapter only;
    # disabled by default. When disabled, task orchestration calls are no-ops
    # and the task surface degrades to storage/read only.
    agent_compose_enabled: bool
    agent_compose_base_url: str
    agent_compose_token: str
    agent_compose_timeout: int


def _derive_main_database_url() -> str:
    """Build a Tortoise/asyncpg DSN from the main PostgreSQL bootstrap config.

    Used when ``MONKEYCODE_DATABASE_URL`` / ``[monkeycode] database_url`` is not
    set: the compatibility layer then shares the *same* PostgreSQL database as the
    main service. This is safe because all compat tables are additive ``mc_*``
    tables that never clash with the main service tables. Returns "" if the main
    postgres config cannot be resolved (compat layer then stays disabled).
    """
    try:
        from bootstrap_config import get_postgres_config

        pg = get_postgres_config()
    except Exception:
        return ""
    user = quote(str(pg["user"]), safe="")
    password = quote(str(pg["password"]), safe="")
    host = pg["host"]
    port = pg["port"]
    database = pg["database"]
    return f"asyncpg://{user}:{password}@{host}:{port}/{database}"


def load_settings() -> MonkeyCodeCompatSettings:
    mc = _ini("monkeycode")
    database_url = _resolve("MONKEYCODE_DATABASE_URL", mc, "database_url", "")
    if not database_url:
        # No dedicated URL configured: reuse the main service's PostgreSQL
        # database (additive mc_* tables only).
        database_url = _derive_main_database_url()
    return MonkeyCodeCompatSettings(
        enabled=_resolve_bool("MONKEYCODE_COMPAT_ENABLED", mc, "compat_enabled"),
        database_url=database_url,
        user_adapter_enabled=_resolve_bool("MONKEYCODE_USER_ADAPTER_ENABLED", mc, "user_adapter_enabled"),
        system_user_id=_resolve(
            "MONKEYCODE_SYSTEM_USER_ID", mc, "system_user_id", "00000000-0000-0000-0000-000000000001"
        ),
        system_user_name=_resolve("MONKEYCODE_SYSTEM_USER_NAME", mc, "system_user_name", "system"),
        system_user_email=_resolve(
            "MONKEYCODE_SYSTEM_USER_EMAIL", mc, "system_user_email", "system@model-api.local"
        ),
        agent_compose_enabled=_resolve_bool("AGENT_COMPOSE_ENABLED", mc, "agent_compose_enabled"),
        agent_compose_base_url=_resolve("AGENT_COMPOSE_BASE_URL", mc, "agent_compose_base_url", ""),
        agent_compose_token=_resolve("AGENT_COMPOSE_TOKEN", mc, "agent_compose_token", ""),
        agent_compose_timeout=_resolve_int("AGENT_COMPOSE_TIMEOUT", mc, "agent_compose_timeout", 30),
        bootstrap_admin_email=_resolve("MONKEYCODE_BOOTSTRAP_ADMIN_EMAIL", mc, "bootstrap_admin_email", ""),
        bootstrap_admin_password=_resolve("MONKEYCODE_BOOTSTRAP_ADMIN_PASSWORD", mc, "bootstrap_admin_password", ""),
        bootstrap_admin_name=_resolve("MONKEYCODE_BOOTSTRAP_ADMIN_NAME", mc, "bootstrap_admin_name", ""),
    )


settings = load_settings()
