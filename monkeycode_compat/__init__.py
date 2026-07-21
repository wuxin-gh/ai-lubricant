"""Optional MonkeyCode compatibility services.

The compatibility layer is disabled by default and must never become a hard
runtime dependency of the model request pipeline.
"""
from __future__ import annotations

from loguru import logger

from .config import settings

_initialized = False


async def init() -> bool:
    """Initialize optional compatibility services when explicitly enabled."""
    global _initialized
    if _initialized:
        return True
    if not settings.enabled:
        return False
    if not settings.database_url:
        logger.warning("[monkeycode-compat] enabled but database URL is empty; skipped")
        return False

    try:
        from .database import init_database

        await init_database()
        if settings.user_adapter_enabled:
            from .user_adapter import ensure_system_user

            await ensure_system_user()
        # Idempotent bootstrap admin: gives a login-able C-side account out of
        # the box when configured. No-op when the email is empty.
        from .user_adapter import seed_bootstrap_admin

        await seed_bootstrap_admin()
        _initialized = True
        logger.info("[monkeycode-compat] initialized")
        return True
    except Exception:
        logger.exception("[monkeycode-compat] initialization failed; main service continues")
        return False


async def close() -> None:
    """Close optional compatibility services without affecting the main app."""
    global _initialized
    if not _initialized:
        return
    try:
        from .database import close_database

        await close_database()
    except Exception:
        logger.exception("[monkeycode-compat] shutdown failed")
    finally:
        _initialized = False


def mount_routes(app) -> bool:
    """Mount C-side platform routes when the compat layer is enabled.

    Import is lazy and failure-tolerant: a missing optional dependency
    (e.g. tortoise) or any import error must never break the main app.
    Returns True when routes were mounted.
    """
    if not settings.enabled:
        return False
    try:
        from .routes import router as user_router
        from .routes_task import router as task_router
        from .routes_project import router as project_router
        from .routes_git import identity_router as git_identity_router, bot_router as git_bot_router
        from .routes_host import router as host_router
        from .routes_mcp import router as mcp_router
        from .routes_skill import skill_router, plugin_router
        from .routes_notify import router as notify_router
        from .routes_server import router as server_router
        # Team-administration domain (/api/v1/teams/*, /api/v1/license/*):
        # users/groups/audit, models/oidc/vm-idle/license, hosts/images.
        from .routes_team_users import router as team_users_router
        from .routes_team_models import router as team_models_router
        from .routes_team_hosts import router as team_hosts_router

        app.include_router(server_router)
        app.include_router(user_router)
        app.include_router(task_router)
        app.include_router(project_router)
        app.include_router(git_identity_router)
        app.include_router(git_bot_router)
        app.include_router(host_router)
        app.include_router(mcp_router)
        app.include_router(skill_router)
        app.include_router(plugin_router)
        app.include_router(notify_router)
        app.include_router(team_users_router)
        app.include_router(team_models_router)
        app.include_router(team_hosts_router)
        logger.info("[monkeycode-compat] platform routes mounted")
        return True
    except Exception:
        logger.exception("[monkeycode-compat] route mount failed; main service continues")
        return False


__all__ = ["close", "init", "mount_routes", "settings"]
