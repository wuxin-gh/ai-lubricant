"""Independent configuration for the node control service.

This module intentionally duplicates the root application's INI/env parsing.
node_server must not import bootstrap_config or monkeycode_compat.config.

Field names mirror monkeycode_compat.config so the copied server modules
(service.py, wiring.py) reference them unchanged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import quote

from .bootstrap_ini import read_ini_section

_TRUE = {"1", "true", "yes", "on"}


def _value(env: str, section: dict[str, str], key: str, default: str = "") -> str:
    raw = os.getenv(env)
    if raw is not None and raw.strip():
        return raw.strip()
    value = section.get(key)
    return str(value).strip() if value is not None and str(value).strip() else default


def _value_first(envs: tuple[str, ...], section: dict[str, str], keys: tuple[str, ...], default: str = "") -> str:
    """First non-empty of: each env var in order, then each INI key in order.

    Lets a renamed setting keep reading its legacy env/INI names as a fallback
    so existing deployments do not break on the rename.
    """
    for env in envs:
        raw = os.getenv(env)
        if raw is not None and raw.strip():
            return raw.strip()
    for key in keys:
        value = section.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return default


def _integer(env: str, section: dict[str, str], key: str, default: int) -> int:
    try:
        return int(_value(env, section, key, str(default)))
    except (TypeError, ValueError):
        return default


def _floating(env: str, section: dict[str, str], key: str, default: float) -> float:
    try:
        return float(_value(env, section, key, str(default)))
    except (TypeError, ValueError):
        return default


def _boolean(env: str, section: dict[str, str], key: str, default: bool) -> bool:
    raw = os.getenv(env)
    if raw is not None:
        return raw.strip().lower() in _TRUE
    value = section.get(key)
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in _TRUE


@dataclass(frozen=True)
class NodeServerSettings:
    database_url: str
    node_server_enabled: bool
    node_credential_encryption_key: str
    node_control_token: str
    node_server_public_url: str
    agent_compose_agent_image: str
    agent_compose_node_bin_dir: str
    node_default_session_cpu: float
    node_default_session_memory: int
    host: str
    port: int
    # Host-terminal lifecycle. A browser websocket is only an observer: closing
    # the tab detaches it, it does NOT kill the node PTY. These bound how long a
    # detached (no-browser) terminal survives, and how many terminals one node may
    # keep alive across ALL entry points (admin / user) at once.
    node_terminal_max_active_per_node: int
    node_terminal_detached_ttl_seconds: float


def load_settings() -> NodeServerSettings:
    pg = read_ini_section("postgres")
    mc = read_ini_section("monkeycode")
    database_url = _value("MONKEYCODE_DATABASE_URL", mc, "database_url", "")
    if not database_url:
        user = quote(_value("POSTGRES_USER", pg, "user"), safe="")
        password = quote(_value("POSTGRES_PASSWORD", pg, "password"), safe="")
        host = _value("POSTGRES_HOST", pg, "host", "127.0.0.1")
        port = _integer("POSTGRES_PORT", pg, "port", 5432)
        database = _value("POSTGRES_DATABASE", pg, "database", "model-api")
        database_url = f"asyncpg://{user}:{password}@{host}:{port}/{database}"
    return NodeServerSettings(
        database_url=database_url,
        node_server_enabled=_boolean("AGENT_COMPOSE_NODE_SERVER_ENABLED", mc, "node_server_enabled", True),
        node_credential_encryption_key=_value_first(
            ("NODE_CREDENTIAL_ENCRYPTION_KEY", "AGENT_COMPOSE_NODE_MASTER_KEY"),
            mc,
            ("node_credential_encryption_key", "node_server_master_key"),
            "",
        ),
        # Unified internal token; legacy keys read as a fallback so existing
        # env.ini files do not break. Persisted under the new name only.
        node_control_token=_value_first(
            ("NODE_CONTROL_TOKEN", "AGENT_COMPOSE_NODE_API_TOKEN"),
            mc,
            ("node_control_token", "node_server_api_token"),
            "",
        ),
        node_server_public_url=_value("AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL", mc, "node_server_public_url", ""),
        agent_compose_agent_image=_value("AGENT_COMPOSE_AGENT_IMAGE", mc, "agent_compose_agent_image", "ai-lubricant-node:local"),
        agent_compose_node_bin_dir=_value("AGENT_COMPOSE_NODE_BIN_DIR", mc, "agent_compose_node_bin_dir", ""),
        node_default_session_cpu=max(0.0, _floating("NODE_DEFAULT_SESSION_CPU", mc, "node_default_session_cpu", 1.0)),
        node_default_session_memory=max(0, _integer("NODE_DEFAULT_SESSION_MEMORY", mc, "node_default_session_memory", 1 << 30)),
        host=_value("NODE_CONTROL_HOST", mc, "node_control_host", "0.0.0.0"),
        port=_integer("NODE_CONTROL_PORT", mc, "node_control_port", 8003),
        node_terminal_max_active_per_node=max(
            1, _integer("NODE_TERMINAL_MAX_ACTIVE_PER_NODE", mc, "node_terminal_max_active_per_node", 10)
        ),
        node_terminal_detached_ttl_seconds=max(
            60.0, _floating("NODE_TERMINAL_DETACHED_TTL_SECONDS", mc, "node_terminal_detached_ttl_seconds", 1800.0)
        ),
    )


settings = load_settings()


def reload_settings() -> NodeServerSettings:
    global settings
    settings = load_settings()
    return settings
