"""Isolated Tortoise ORM bootstrap for the compatibility layer.

This connection is fully separate from the main asyncpg ``PostgresClient`` pool
and must only host compatibility tables (``mc_*``). It never runs against the
main service tables and never runs Aerich against the main database.
"""
from __future__ import annotations

from loguru import logger

from .config import settings

# Compatibility models live in their own namespace to avoid clashing with the
# main service tables. Only additive ``mc_*`` tables are generated here.
MODEL_MODULES = [
    "monkeycode_compat.models",
    "monkeycode_compat.models_task",
    "monkeycode_compat.models_project",
    "monkeycode_compat.models_git",
    "monkeycode_compat.models_host",
    "monkeycode_compat.models_mcp",
    "monkeycode_compat.models_skill",
    "monkeycode_compat.models_notify",
    "monkeycode_compat.models_team_admin",
]
APP_LABEL = "monkeycode_compat"

_TORTOISE_CONFIG = {
    "connections": {"monkeycode_compat": settings.database_url},
    "apps": {
        APP_LABEL: {
            "models": MODEL_MODULES,
            "default_connection": "monkeycode_compat",
        }
    },
}


async def init_database() -> None:
    """Initialize the isolated Tortoise connection and create ``mc_*`` tables."""
    from tortoise import Tortoise

    config = dict(_TORTOISE_CONFIG)
    config["connections"] = {"monkeycode_compat": settings.database_url}
    await Tortoise.init(config=config)
    # Only creates tables that do not yet exist; safe to call repeatedly.
    await Tortoise.generate_schemas(safe=True)
    logger.debug("[monkeycode-compat] tortoise schemas ready")


async def close_database() -> None:
    from tortoise import Tortoise

    await Tortoise.close_connections()
