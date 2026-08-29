"""FastAPI application and lifecycle for the standalone node control service."""
from __future__ import annotations

from contextlib import asynccontextmanager

from loguru import logger

from fastapi import FastAPI

from .database import close_database, init_database
from .wiring import get_service, mount, start_reaper, stop_reaper


async def _init_shared_config_store() -> None:
    """Initialize the shared Postgres pool + CONFIG_STORE cache.

    The node control service runs as its own process with a Tortoise-only
    ledger (``init_database``). But its onboarding / proxy-binding handlers
    resolve a ``proxy_config_id`` against the main config store
    (``CONFIG_STORE.read_main_async`` → ``PostgresClient``). Without this
    pool, those handlers crash with ``'NoneType' object has no attribute
    'acquire'`` because ``PostgresClient.pool`` is never initialized here.

    Lightweight init only builds the pool + idempotent tables; it skips the
    main-service backfill/migration passes (see ``PostgresClient.init``).
    Redis is optional — ``RedisConfigCache`` degrades to no caching when it
    is unavailable, so this never hard-fails on a missing Redis.
    """
    from db import PostgresClient
    import config

    try:
        await PostgresClient.init(lightweight=True)
        if hasattr(config.CONFIG_STORE, "init"):
            await config.CONFIG_STORE.init()
        logger.info("[node-server] shared config store ready")
    except Exception:
        logger.exception(
            "[node-server] shared config store init failed; "
            "onboarding/upgrading with a proxy_config_id will fail"
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_database()
    await _init_shared_config_store()
    await start_reaper()
    try:
        yield
    finally:
        await stop_reaper()
        try:
            from db import PostgresClient

            await PostgresClient.close()
        except Exception:
            logger.debug("[node-server] postgres pool close failed", exc_info=True)
        await close_database()


app = FastAPI(title="Model-API Node Control Plane", lifespan=lifespan)
mount(app)


@app.get("/health", include_in_schema=False)
async def health() -> dict[str, object]:
    service = get_service()
    registry = getattr(service, "registry", None)
    return {
        "ok": service is not None,
        "service": "node-control",
        "connected_nodes": len(registry.list()) if registry is not None else 0,
    }
