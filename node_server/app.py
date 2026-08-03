"""FastAPI application and lifecycle for the standalone node control service."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from .database import close_database, init_database
from .wiring import get_service, mount, start_reaper, stop_reaper


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_database()
    await start_reaper()
    try:
        yield
    finally:
        await stop_reaper()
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
