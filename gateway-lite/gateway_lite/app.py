"""gateway-lite HTTP 应用。"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import ApiKey, ConfigError, GatewayConfig, load_config
from .forward import Forwarder, NoChannelError, UpstreamError, iter_stream

logger = logging.getLogger("gateway_lite")

CONFIG_ENV = "GATEWAY_LITE_CONFIG"


def _default_config_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV, "config.json"))


def _extract_bearer(authorization: str | None, x_api_key: str | None) -> str:
    if x_api_key:
        return x_api_key.strip()
    value = (authorization or "").strip()
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return ""


def _json_error(message: str, status: int, *, error_type: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": error_type}},
    )


class AppState:
    config: GatewayConfig | None = None
    forwarder: Forwarder | None = None


state = AppState()


@asynccontextmanager
async def lifespan(app: FastAPI):
    config_path = _default_config_path()
    try:
        state.config = load_config(config_path)
    except (ConfigError, OSError) as exc:
        logger.error("配置加载失败：%s", exc)
        raise
    state.forwarder = Forwarder(state.config)
    logger.info("gateway-lite ready: %s:%s, channels=%s", state.config.server.host, state.config.server.port, list(state.config.channels))
    try:
        yield
    finally:
        if state.forwarder:
            await state.forwarder.aclose()
        state.forwarder = None
        state.config = None


app = FastAPI(title="gateway-lite", version="0.1.0", lifespan=lifespan)


async def _auth(authorization: str | None, x_api_key: str | None) -> tuple[GatewayConfig, ApiKey | None, str]:
    if state.config is None:
        raise HTTPException(503, "gateway not ready")
    raw = _extract_bearer(authorization, x_api_key)
    if not state.config.server.require_api_key:
        return state.config, state.config.find_key(raw), raw
    key = state.config.find_key(raw) if raw else None
    if key is None:
        raise HTTPException(401, "Invalid API key")
    return state.config, key, raw


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": state.config is not None, "service": "gateway-lite"}


@app.get("/v1/models")
@app.get("/models")
async def models(request: Request, authorization: str | None = Header(None), x_api_key: str | None = Header(None, alias="x-api-key")):
    config, key, _ = await _auth(authorization, x_api_key)
    return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "gateway-lite"} for m in config.public_models(key)]}


async def _read_model(body: Any, key: ApiKey | None) -> tuple[str | None, JSONResponse | None]:
    if not isinstance(body, dict):
        return None, _json_error("request body must be a JSON object", 400)
    model = str(body.get("model") or "")
    if not model:
        return None, _json_error("model is required", 400)
    if key and key.allow_models and model not in key.allow_models:
        return None, _json_error(f"model {model!r} is not allowed for this key", 403, error_type="permission_error")
    return model, None


async def _proxy(path: str, body: dict[str, Any], authorization: str | None, x_api_key: str | None):
    config, key, raw_key = await _auth(authorization, x_api_key)
    model, error = await _read_model(body, key)
    if error is not None:
        return error
    if state.forwarder is None:
        return _json_error("gateway not ready", 503)
    stream = bool(body.get("stream"))
    try:
        if stream:
            upstream, _channel = await state.forwarder.stream(
                model=model, path=path, payload=body, api_key=key, api_key_str=raw_key,
            )
            media_type = upstream.headers.get("content-type", "text/event-stream").split(";")[0]
            return StreamingResponse(
                iter_stream(upstream), status_code=upstream.status_code, media_type=media_type,
                headers={"cache-control": "no-cache"},
            )
        result = await state.forwarder.post_json(
            model=model, path=path, payload=body, api_key=key, api_key_str=raw_key,
        )
    except NoChannelError as exc:
        return _json_error(str(exc), 404, error_type="model_not_found")
    except UpstreamError as exc:
        if exc.body:
            return Response(content=exc.body, status_code=exc.status_code, media_type=exc.content_type.split(";")[0])
        return _json_error(str(exc), exc.status_code, error_type="upstream_error")
    return Response(content=result.body, status_code=result.status_code, media_type=result.content_type.split(";")[0])


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request, authorization: str | None = Header(None), x_api_key: str | None = Header(None, alias="x-api-key")):
    return await _proxy("/v1/chat/completions", await request.json(), authorization, x_api_key)


@app.post("/v1/messages")
@app.post("/messages")
async def messages(request: Request, authorization: str | None = Header(None), x_api_key: str | None = Header(None, alias="x-api-key")):
    return await _proxy("/v1/messages", await request.json(), authorization, x_api_key)


@app.post("/v1/responses")
@app.post("/responses")
async def responses(request: Request, authorization: str | None = Header(None), x_api_key: str | None = Header(None, alias="x-api-key")):
    return await _proxy("/v1/responses", await request.json(), authorization, x_api_key)


@app.post("/v1/embeddings")
@app.post("/embeddings")
async def embeddings(request: Request, authorization: str | None = Header(None), x_api_key: str | None = Header(None, alias="x-api-key")):
    return await _proxy("/v1/embeddings", await request.json(), authorization, x_api_key)


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException):
    return _json_error(str(exc.detail), exc.status_code)