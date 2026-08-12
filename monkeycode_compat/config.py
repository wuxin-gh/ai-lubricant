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


def _resolve_first(
    env_names: tuple[str, ...],
    ini_section: dict[str, str],
    ini_keys: tuple[str, ...],
    default: str,
) -> str:
    """First non-empty of: each env var in order, then each INI key in order.

    Lets a renamed setting keep reading its legacy env/INI names as a fallback
    so existing deployments do not break on the rename.
    """
    for env_name in env_names:
        raw = os.getenv(env_name)
        if raw is not None and raw.strip():
            return raw.strip()
    for key in ini_keys:
        value = ini_section.get(key)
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
    # Data-side remote node-control adapter. The base URL is required for calls
    # to the standalone control process; the token is the shared internal
    # secret the control service also reads.
    agent_compose_base_url: str
    node_control_token: str
    agent_compose_timeout: int
    # Directory holding the node binaries (node-execution / agent-compose-node-management)
    # served to node operators for download (the daemon no longer hosts the binary). Empty →
    # the service auto-detects ``nodes/dist`` under the repo, then a sibling
    # ``../agent-compose/dist`` (dev convenience).
    agent_compose_node_bin_dir: str
    # Container image the bootstrap install script runs for docker/docker-compose
    # startup methods, and that a management node reuses when launching its child
    # execution nodes. Defaults to ``ai-lubricant-node:local``: the install script
    # BUILDS this image locally on the node host (from the two role binaries plus
    # the Dockerfile served at /api/v1/public/nodes/docker/*), so nothing is
    # pulled from a public registry. Override to use a registry image instead.
    agent_compose_agent_image: str
    # Optional full execution image for Review-capable Docker nodes. Ordinary
    # nodes keep using agent_compose_agent_image; the Review config page opts in.
    node_review_image: str
    # In-process NodeService server (the Python reimplementation of the
    # agent-compose daemon's node control plane). Enabled by default when the
    # compatibility layer is enabled; the env switch remains an emergency
    # shutdown escape hatch.
    node_server_enabled: bool
    # AES-256 key encrypting every node's TOTP credential. Owned by the
    # standalone control service; read here only because single-host deploys
    # share one env.ini. Never transmitted.
    node_credential_encryption_key: str
    # Public origin baked into onboarding scriptURL/installCommand for node
    # operators (e.g. https://console.example.com). Empty → relative path only.
    node_server_public_url: str
    # Login/register PoW CAPTCHA. When true, password-login and register require
    # a valid cap.js verification token (redeemed via /api/v1/public/captcha/*).
    # Escape hatch: set false to disable enforcement if the CAPTCHA store (Redis)
    # is unavailable and would otherwise lock users out of login.
    captcha_required: bool
    # Global per-session resource request the scheduler charges against a node's
    # configured capacity (users do not fill these per session). CPU is in cores,
    # memory in bytes. 0 disables that dimension of admission.
    node_default_session_cpu: float
    node_default_session_memory: int
    # Session cookie attrs. Default SameSite=Lax + non-secure — correct for native
    # clients (they ignore these) and same-origin web. For cross-origin browser
    # previews (e.g. mobile web at http://localhost:11190 hitting a remote backend),
    # set samesite="none" and secure=true so the browser accepts and resends the
    # cross-site cookie. Secure=True requires an HTTPS backend (localhost is treated
    # as a secure context, so it also works for local http backends).
    session_cookie_samesite: str
    session_cookie_secure: bool
    # Public origin baked into the webhook callback URL we register on Git
    # platforms (e.g. https://console.example.com). Empty → derive from the
    # request origin at call time so single-host deploys need no extra config.
    webhook_public_origin: str
    # Max concurrent reviews per project (each project gets its own queue).
    # Env-driven global default so it can be tuned for the host without a
    # per-webhook knob; the worker drains the rest of the queue past this.
    review_project_max_concurrency: int


def _resolve_float(env_name: str, ini_section: dict[str, str], ini_key: str, default: float) -> float:
    raw = _resolve(env_name, ini_section, ini_key, "")
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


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
        agent_compose_base_url=_resolve("AGENT_COMPOSE_BASE_URL", mc, "agent_compose_base_url", ""),
        # Unified internal token; legacy keys read as a fallback so existing
        # env.ini files do not break on the rename.
        node_control_token=_resolve_first(
            ("NODE_CONTROL_TOKEN", "AGENT_COMPOSE_TOKEN", "AGENT_COMPOSE_NODE_API_TOKEN"),
            mc,
            ("node_control_token", "agent_compose_token", "node_server_api_token"),
            "",
        ),
        agent_compose_timeout=_resolve_int("AGENT_COMPOSE_TIMEOUT", mc, "agent_compose_timeout", 30),
        agent_compose_node_bin_dir=_resolve("AGENT_COMPOSE_NODE_BIN_DIR", mc, "agent_compose_node_bin_dir", ""),
        agent_compose_agent_image=_resolve("AGENT_COMPOSE_AGENT_IMAGE", mc, "agent_compose_agent_image", "ai-lubricant-node:local"),
        node_review_image=_resolve(
            "MONKEYCODE_NODE_REVIEW_IMAGE", mc, "node_review_image",
            "ai-lubricant-node-review:local",
        ),
        node_server_enabled=_resolve_bool("AGENT_COMPOSE_NODE_SERVER_ENABLED", mc, "node_server_enabled", default=True),
        node_credential_encryption_key=_resolve_first(
            ("NODE_CREDENTIAL_ENCRYPTION_KEY", "AGENT_COMPOSE_NODE_MASTER_KEY"),
            mc,
            ("node_credential_encryption_key", "node_server_master_key"),
            "",
        ),
        node_server_public_url=_resolve("AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL", mc, "node_server_public_url", ""),
        bootstrap_admin_email=_resolve("MONKEYCODE_BOOTSTRAP_ADMIN_EMAIL", mc, "bootstrap_admin_email", ""),
        bootstrap_admin_password=_resolve("MONKEYCODE_BOOTSTRAP_ADMIN_PASSWORD", mc, "bootstrap_admin_password", ""),
        bootstrap_admin_name=_resolve("MONKEYCODE_BOOTSTRAP_ADMIN_NAME", mc, "bootstrap_admin_name", ""),
        captcha_required=_resolve_bool("MONKEYCODE_CAPTCHA_REQUIRED", mc, "captcha_required", True),
        node_default_session_cpu=max(0.0, _resolve_float("NODE_DEFAULT_SESSION_CPU", mc, "node_default_session_cpu", 1.0)),
        node_default_session_memory=max(0, _resolve_int("NODE_DEFAULT_SESSION_MEMORY", mc, "node_default_session_memory", 1024 * 1024 * 1024)),
        session_cookie_samesite=_resolve("MONKEYCODE_SESSION_SAMESITE", mc, "session_cookie_samesite", "lax").lower(),
        session_cookie_secure=_resolve_bool("MONKEYCODE_SESSION_SECURE", mc, "session_cookie_secure", False),
        webhook_public_origin=_resolve(
            "MONKEYCODE_WEBHOOK_PUBLIC_ORIGIN", mc, "webhook_public_origin", ""
        ),
        review_project_max_concurrency=max(
            1,
            _resolve_int(
                "MONKEYCODE_REVIEW_PROJECT_MAX_CONCURRENCY",
                mc,
                "review_project_max_concurrency",
                2,
            ),
        ),
    )


settings = load_settings()


def reload_settings() -> MonkeyCodeCompatSettings:
    """Re-read configuration and rebind the module-level ``settings``.

    Call after mutating ``env.ini`` at runtime (e.g. the agent-compose server
    config endpoint) so the new values take effect without a process restart.
    Consumers that read ``config.settings`` live (rather than capturing it at
    import) pick up the change immediately.
    """
    global settings
    settings = load_settings()
    return settings
