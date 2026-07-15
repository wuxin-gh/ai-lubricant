"""主应用"""
import asyncio
import base64
import json
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response, StreamingResponse, JSONResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
import config
import model_metadata
from channel import chat_protocols_from_legacy, _LEGACY_CHAT_KEYS
from admin import router as admin_router
from providers import QwenProvider, XiaomiProvider, EaiChatProvider, JiekouProvider, PuterProvider, GeminiProvider, QoderProvider, TabbitProvider, CustomProvider, KimiAiProvider, EdgeOneAIProvider, MimoCodeFreeProvider, CopilotProvider, CodexProvider, AtomcodeProvider, CodeBuddyProvider, CodeBuddyProvider, CodeBuddyProvider
from providers.cloudflare import CloudflareProvider
from providers.base import IncompleteStreamError, EmptyNonStreamResponseError, normalize_upstream_error_message
from rate_limiter import RateLimiter, ModelClientPool, NoAvailableAccountError
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic, responses_to_openai_messages, openai_to_responses_response, iter_sse_payloads
from rd import JdbcClient
from db import PostgresClient
from usage_utils import normalize_usage, usage_value, estimate_usage, set_tokenizer_rules_getter, estimate_request_part_tokens
from relay_admin import RelayTaskScheduler
from shared_init import init_shared_services
from agent.config import AgentConfig
from agent.runner import AgentTaskRunner


def _merge_default_request_params(*sources: dict | None) -> dict:
    merged: dict = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if value is None:
                continue
            canonical_key = "max_tokens" if key in ("max_token", "max_completion_tokens", "max_output_tokens") else key
            merged[canonical_key] = value
    return merged


async def _request_defaults_from_metadata(model: str) -> dict:
    metadata, _ = await model_metadata.get_model_metadata(model)
    defaults = metadata.get("default_parameters") or metadata.get("parameters") or {}
    defaults = _merge_default_request_params(defaults if isinstance(defaults, dict) else {})
    try:
        max_tokens = int(metadata.get("max_tokens") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    if max_tokens > 0 and defaults.get("max_tokens") is None:
        defaults = {**defaults, "max_tokens": max_tokens}
    return dict(defaults)


def _apply_request_defaults(kwargs: dict, defaults: dict | None) -> dict:
    if not isinstance(defaults, dict) or not defaults:
        return kwargs
    for key, value in defaults.items():
        if value is None or str(key).startswith("_"):
            continue
        if kwargs.get(key) is None:
            kwargs[key] = value
    return kwargs


async def _apply_global_request_defaults(model: str, kwargs: dict) -> dict:
    return _apply_request_defaults(kwargs, await _request_defaults_from_metadata(model))

BASE_DIR = Path(__file__).resolve().parent


# Token 使用统计
_token_stats: dict[str, dict] = defaultdict(lambda: {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "cache_creation_tokens": 0, "requests": 0})

# 最近请求日志（环形缓冲区，大小从配置读取）
_recent_logs: deque[dict] = deque()
_MAX_LOG_ENTRIES = 200  # 可通过配置修改


def _add_recent_log(api_key: str, model: str, endpoint: str, status: str, prompt_tokens: int = 0, completion_tokens: int = 0, cached_tokens: int = 0, cache_creation_tokens: int = 0, total_tokens: int | None = None, duration_ms: int = 0, error: str = ""):
    """添加一条请求日志，超过上限时剔除旧数据"""
    global _MAX_LOG_ENTRIES
    normalized_total = int(total_tokens) if total_tokens and int(total_tokens) > 0 else prompt_tokens + completion_tokens
    _recent_logs.append({
        "time": time.time(),
        "api_key": api_key,
        "model": model,
        "endpoint": endpoint,
        "status": status,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "total_tokens": normalized_total,
        "duration_ms": duration_ms,
        "error": error,
    })
    while len(_recent_logs) > _MAX_LOG_ENTRIES:
        _recent_logs.popleft()


def update_token_stats(api_key: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0, cache_creation_tokens: int = 0, total_tokens: int | None = None):
    """更新 token 统计"""
    stats = _token_stats[api_key]
    stats["total_tokens"] += int(total_tokens) if total_tokens and int(total_tokens) > 0 else prompt_tokens + completion_tokens
    stats["prompt_tokens"] += prompt_tokens
    stats["completion_tokens"] += completion_tokens
    stats["cached_tokens"] += cached_tokens
    stats["cache_creation_tokens"] += cache_creation_tokens
    stats["requests"] += 1


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """应用生命周期"""

    logger.debug(f"Starting lifespan")

    await init_shared_services()

    # 先订阅、再全量加载：注册 pubsub handler + 启动订阅/对账，避免加载空窗期漏消息。
    import runtime_sync
    import runtime_handlers
    runtime_handlers.register_all()
    await runtime_sync.start()

    await model_metadata.init_cache()

    # 灌渠道配置内存快照（get_providers 之后全部读内存，不再查库）。
    await config.Config.reload_from_db()

    # 注册内置提供商
    ModelClientPool.register_provider("qwen", QwenProvider)
    ModelClientPool.register_provider("xiaomi", XiaomiProvider)
    ModelClientPool.register_provider("eaichat", EaiChatProvider)
    ModelClientPool.register_provider("jiekou", JiekouProvider)
    ModelClientPool.register_provider("puter", PuterProvider)
    ModelClientPool.register_provider("gemini", GeminiProvider)
    ModelClientPool.register_provider("tabbit", TabbitProvider)
    ModelClientPool.register_provider("kimi-ai", KimiAiProvider)
    ModelClientPool.register_provider("edgeone-ai", EdgeOneAIProvider)
    ModelClientPool.register_provider("mimocode-free", MimoCodeFreeProvider)
    ModelClientPool.register_provider("copilot", CopilotProvider)
    ModelClientPool.register_provider("codex", CodexProvider)
    ModelClientPool.register_provider("atomcode", AtomcodeProvider)
    ModelClientPool.register_provider("qoder", QoderProvider)
    ModelClientPool.register_provider("codebuddy", CodeBuddyProvider)

    provider_configs = await config.Config.get_providers()

    # 一次性迁移：旧渠道只有顶层 protocol/chat_path 而无 chat_protocols 时，合成一条协议行写回 DB。
    # 迁移后单一事实来源统一为 chat_protocols；顶层旧字段被移除。
    for provider_name, provider_config in list(provider_configs.items()):
        if not isinstance(provider_config, dict):
            continue
        existing = provider_config.get("chat_protocols")
        has_rows = isinstance(existing, list) and any(isinstance(x, dict) for x in existing)
        has_legacy = any(k in provider_config for k in _LEGACY_CHAT_KEYS)
        if has_rows and not has_legacy:
            continue
        rows = chat_protocols_from_legacy(provider_config)
        migrated = dict(provider_config)
        if rows:
            migrated["chat_protocols"] = rows
        for legacy_key in _LEGACY_CHAT_KEYS:
            migrated.pop(legacy_key, None)
        if migrated == provider_config:
            continue
        provider_configs[provider_name] = migrated
        try:
            await config.CONFIG_STORE.write_provider_async(provider_name, migrated)
            logger.info(f"渠道 {provider_name} 已迁移顶层协议字段到 chat_protocols")
        except Exception as exc:
            logger.warning(f"渠道 {provider_name} 协议字段迁移写回失败: {exc}")

    # 注册自定义渠道 / 基于内置模板创建的派生渠道（排除已内置的固定名称）
    BUILTIN_PROVIDERS = {"qwen", "xiaomi", "eaichat", "jiekou", "puter", "gemini", "tabbit", "kimi-ai", "cloudflare", "edgeone-ai", "mimocode-free", "copilot", "codex", "atomcode", "qoder", "codebuddy"}
    BUILTIN_PROVIDER_CLASSES = {
        "qwen": QwenProvider,
        "xiaomi": XiaomiProvider,
        "eaichat": EaiChatProvider,
        "jiekou": JiekouProvider,
        "puter": PuterProvider,
        "gemini": GeminiProvider,
        "tabbit": TabbitProvider,
        "kimi-ai": KimiAiProvider,
        "cloudflare": CloudflareProvider,
        "edgeone-ai": EdgeOneAIProvider,
        "mimocode-free": MimoCodeFreeProvider,
        "copilot": CopilotProvider,
        "codex": CodexProvider,
        "atomcode": AtomcodeProvider,
        "qoder": QoderProvider,
        "codebuddy": CodeBuddyProvider,
    }
    for provider_name, provider_config in provider_configs.items():
        if provider_name in BUILTIN_PROVIDERS:
            continue
        builtin_type = provider_config.get("builtin_type") or ""
        builtin_class = BUILTIN_PROVIDER_CLASSES.get(builtin_type)
        if builtin_class:
            ModelClientPool.register_provider(provider_name, builtin_class)
            continue
        if provider_config.get("type") == "custom" or provider_config.get("custom_channel"):
            ModelClientPool.register_provider(provider_name, CustomProvider)

    # 添加账号：渠道禁用只影响发送消息路由，不影响账号加载/认证/初始化/测试/模型同步。
    for provider_name, provider_config in provider_configs.items():
        accounts = provider_config.get("accounts", [])
        await ModelClientPool.add_accounts(provider_name, accounts)

    # 初始化账号与模型管理器
    asyncio.create_task(
        ModelClientPool.initialize(),
    )

    logger.info("服务启动完成")
    RelayTaskScheduler.start()

    # 启动定时任务调度器
    try:
        main_cfg = await config.CONFIG_STORE.read_main_async() if hasattr(config.CONFIG_STORE, "read_main_async") else config.Config._load()
        agent_cfg = AgentConfig.from_dict(main_cfg.get("agent", {}))
    except Exception:
        agent_cfg = AgentConfig()
    AgentTaskRunner.start(config=agent_cfg)

    # 启动 device_code 授权中央扫描器
    from admin import start_auth_scanner, stop_auth_scanner, start_atomcode_daily_refresh, stop_atomcode_daily_refresh
    await start_auth_scanner()
    # 启动 atomcode 每日 10:00 token 定时刷新
    await start_atomcode_daily_refresh()

    # 启动 MCP Runtime 监督器（独立进程，crash 自动重启；进程组隔离，主服务退出不连坐）
    # 默认关闭，设置 MCP_RUNTIME_AUTOSTART=1 开启
    from mcp_runtime.supervisor import start_mcp_runtime_supervisor, stop_mcp_runtime_supervisor
    await start_mcp_runtime_supervisor()

    yield

    # 清理：每步独立超时 + 日志。任何一步卡住（例如 asyncpg pool.close 等待
    # 未释放的连接、provider.close 长连接收尾）都不会让 Ctrl+C 无声挂死——
    # 超时后记录告警并继续下一步，保证进程一定能退出。
    async def _shutdown_step(name: str, coro, timeout: float = 5.0):
        try:
            await asyncio.wait_for(coro, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"[shutdown] {name} 超时 {timeout}s，跳过继续关闭")
        except Exception as e:
            logger.warning(f"[shutdown] {name} 失败: {e}")

    import runtime_sync
    await _shutdown_step("runtime_sync", runtime_sync.stop())
    await _shutdown_step("mcp_runtime_supervisor", stop_mcp_runtime_supervisor())
    await _shutdown_step("auth_scanner", stop_auth_scanner())
    await _shutdown_step("atomcode_daily_refresh", stop_atomcode_daily_refresh())
    await _shutdown_step("agent_task_runner", AgentTaskRunner.stop())
    await _shutdown_step("relay_task_scheduler", RelayTaskScheduler.stop())
    await _shutdown_step("model_client_pool", ModelClientPool.stop())
    await _shutdown_step("postgres", PostgresClient.close())
    logger.info("服务关闭")


app = FastAPI(
    title="Multi-Model Proxy",
    description="OpenAI Compatible API",
    lifespan=lifespan
)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(admin_router)


@app.get("/", include_in_schema=False)
async def home():
    return FileResponse(BASE_DIR / "static" / "docs-viewer.html")


@app.get("/project-docs")
async def project_docs():
    return FileResponse(BASE_DIR / "static" / "docs-viewer.html")


@app.get("/project-docs/raw/{doc_path:path}")
async def project_docs_raw(doc_path: str):
    docs_root = (BASE_DIR / "docs").resolve()
    plans_root = (BASE_DIR / "plans").resolve()
    if doc_path.startswith("plans/"):
        path = (plans_root / doc_path.removeprefix("plans/")).resolve()
        allowed_root = plans_root
    else:
        path = (docs_root / doc_path).resolve()
        allowed_root = docs_root
    if allowed_root not in path.parents or path.suffix.lower() != ".md" or not path.exists():
        raise HTTPException(status_code=404, detail="document not found")
    with path.open("r", encoding="utf-8") as f:
        return PlainTextResponse(f.read(), media_type="text/markdown; charset=utf-8")


async def validate_api_key(api_key: Optional[str]) -> bool:
    """校验 API Key"""
    config.Config.clear_api_key_request_config()
    config.Config.clear_model_group_request_cache()
    model_metadata.clear_request_cache()
    if not config.Config.api_keys_enabled():
        return True

    if not api_key:
        raise HTTPException(status_code=401, detail="缺少 API Key")

    apikey = await config.Config.get_api_key_config(api_key, include_disabled=True)
    if not apikey:
        raise HTTPException(status_code=401, detail="无效的 API Key")

    if apikey.get("disabled"):
        raise HTTPException(status_code=403, detail="API Key 已被禁用")
    config.Config.set_api_key_request_config(apikey)

    # 检查速率限制
    return True


async def _extract_api_key(request: Request, authorization: Optional[str], support_x_api_key: bool = False) -> Optional[str]:
    """提取并校验 API Key，支持 Bearer token 和可选的 x-api-key header。
    当 support_x_api_key=True 且请求带 x-api-key 时，x-api-key 优先于登录 Bearer，
    以便操练场等场景使用所选 API Key 而非当前登录态。"""
    api_key = None

    if support_x_api_key:
        api_key = request.headers.get("x-api-key")

    if not api_key and authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    await validate_api_key(api_key)
    return api_key


async def _acquire_api_key_limit(request: Request, api_key: str | None) -> None:
    if api_key and config.Config.api_keys_enabled():
        request.state.api_key_limit_lease = await RateLimiter.acquire(api_key)


async def _release_api_key_limit(request: Request) -> None:
    lease = getattr(request.state, "api_key_limit_lease", None)
    if lease:
        request.state.api_key_limit_lease = None
        await RateLimiter.release(lease)


def _openai_error(message: str, error_type: str = "invalid_request_error", code: str | None = None, param: str | None = None) -> dict:
    error = {"message": normalize_upstream_error_message(message), "type": error_type, "code": code}
    if param is not None:
        error["param"] = param
    return {"error": error}


def _error_message_from_detail(detail) -> str:
    if isinstance(detail, dict):
        error = detail.get("error")
        if isinstance(error, dict) and error.get("message"):
            return normalize_upstream_error_message(str(error.get("message")))
        if detail.get("message"):
            return normalize_upstream_error_message(str(detail.get("message")))
    if isinstance(detail, str):
        return normalize_upstream_error_message(detail)
    return normalize_upstream_error_message(str(detail))


def _openai_error_type_for_status(status_code: int) -> str:
    if status_code == 401:
        return "authentication_error"
    if status_code == 403:
        return "permission_error"
    if status_code == 404:
        return "not_found_error"
    if status_code == 429:
        return "rate_limit_error"
    if status_code >= 500:
        return "server_error"
    return "invalid_request_error"


def _anthropic_error_type_for_status(status_code: int) -> str:
    if status_code == 401:
        return "authentication_error"
    if status_code == 403:
        return "permission_error"
    if status_code == 404:
        return "not_found_error"
    if status_code == 429:
        return "rate_limit_error"
    if status_code >= 500:
        return "api_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def openai_http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        normalized_detail = dict(detail)
        normalized_error = dict(normalized_detail["error"])
        if normalized_error.get("message") is not None:
            normalized_error["message"] = normalize_upstream_error_message(str(normalized_error.get("message")))
        normalized_detail["error"] = normalized_error
        return JSONResponse(normalized_detail, status_code=exc.status_code, headers=exc.headers)
    message = _error_message_from_detail(detail)
    extra = {}
    if isinstance(exc, NoAvailableAccountError):
        message = _error_message_from_detail(detail) or "无可用账号"
        extra = {"kind": "no_available_account"}
    if isinstance(detail, dict) and detail.get("kind"):
        for field in ("kind", "retries", "upstream_status"):
            if detail.get(field) is not None:
                extra[field] = detail[field]
    if request.url.path in ("/v1/messages", "/messages"):
        body = {"type": "error", "error": {"type": _anthropic_error_type_for_status(exc.status_code), "message": message}}
        if extra:
            body["error"].update(extra)
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)
    body = _openai_error(message, _openai_error_type_for_status(exc.status_code), extra.get("kind"))
    if extra:
        body["error"].update(extra)
    return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def openai_validation_exception_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(
        _openai_error(str(exc), "invalid_request_error", "validation_error"),
        status_code=422,
    )


def _chat_context_parts(body: dict) -> list[tuple[str, object]]:
    return [
        ("system", body.get("system")),
        ("messages", body.get("messages")),
        ("tools", body.get("tools")),
        ("functions", body.get("functions")),
        ("tool_choice", body.get("tool_choice")),
        ("function_call", body.get("function_call")),
        ("response_format", body.get("response_format")),
        ("prediction", body.get("prediction")),
    ]


def _responses_context_parts(body: dict) -> list[tuple[str, object]]:
    return [
        ("instructions", body.get("instructions")),
        ("input", body.get("input")),
        ("tools", body.get("tools")),
        ("tool_choice", body.get("tool_choice")),
        ("text", body.get("text")),
        ("response_format", body.get("response_format")),
    ]


def _anthropic_context_parts(body: dict) -> list[tuple[str, object]]:
    return [
        ("system", body.get("system")),
        ("messages", body.get("messages")),
        ("tools", body.get("tools")),
        ("tool_choice", body.get("tool_choice")),
        ("thinking", body.get("thinking")),
        ("metadata", body.get("metadata")),
        ("stop_sequences", body.get("stop_sequences")),
    ]


def _upstream_context_parts(body: dict) -> list[tuple[str, object]]:
    return [
        ("system", body.get("system")),
        ("messages", body.get("messages")),
        ("input", body.get("input")),
        ("instructions", body.get("instructions")),
        ("tools", body.get("tools")),
        ("functions", body.get("functions")),
        ("tool_choice", body.get("tool_choice")),
        ("function_call", body.get("function_call")),
        ("thinking", body.get("thinking")),
        ("text", body.get("text")),
        ("response_format", body.get("response_format")),
        ("prediction", body.get("prediction")),
    ]


def _requested_output_tokens(body: dict, model_info: dict) -> int:
    for key in ("max_tokens", "max_completion_tokens"):
        value = body.get(key)
        if value is not None:
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                return 0
    return 0


async def _maybe_await(value):
    if hasattr(value, "__await__"):
        return await value
    return value


def _default_max_tokens() -> int:
    try:
        return max(0, int(model_metadata.FALLBACK_DEFAULT_MODEL_METADATA.get("max_tokens") or 0))
    except (TypeError, ValueError):
        return 0


def _effective_route_max_tokens(route_info: dict, requested_max_tokens) -> int:
    try:
        route_max_tokens = int(route_info.get("max_tokens") or 0)
    except (TypeError, ValueError):
        route_max_tokens = 0
    if route_max_tokens > 0:
        return route_max_tokens
    try:
        requested = int(requested_max_tokens or 0)
    except (TypeError, ValueError):
        requested = 0
    if requested > 0:
        return 0
    return _default_max_tokens()


async def _get_model_info(model: str) -> dict:
    return await _maybe_await(ModelClientPool.get_model_info(model)) or {}


async def _validate_context_budget(model: str, body: dict, endpoint: str = "chat") -> None:
    model_info = await _get_model_info(model)
    _validate_context_budget_for_parts(model, body, model_info, endpoint)


def validate_upstream_context_budget(model: str, payload: dict, model_info: dict | None = None) -> None:
    _validate_context_budget_for_parts(model, payload, model_info or {}, "upstream")


def _validate_context_budget_for_parts(model: str, body: dict, model_info: dict, endpoint: str = "chat") -> None:
    return
    try:
        context_limit = int(model_info.get("max_context_tokens") or 0)
    except (TypeError, ValueError):
        context_limit = 0
    if context_limit <= 0:
        return

    if endpoint == "responses":
        parts = _responses_context_parts(body)
    elif endpoint == "anthropic":
        parts = _anthropic_context_parts(body)
    elif endpoint == "upstream":
        parts = _upstream_context_parts(body)
    else:
        parts = _chat_context_parts(body)

    part_tokens = {name: estimate_request_part_tokens(model, value) for name, value in parts if value is not None}
    input_tokens = sum(part_tokens.values())
    output_tokens = _requested_output_tokens(body, model_info)
    total_tokens = input_tokens + output_tokens
    if total_tokens <= context_limit:
        return

    largest_parts = ", ".join(
        name for name, _ in sorted(part_tokens.items(), key=lambda item: item[1], reverse=True)[:3]
    ) or "request"
    logger.warning(
        f"请求上下文超限: model={model}, endpoint={endpoint}, input≈{input_tokens}, "
        f"output={output_tokens}, limit={context_limit}, fields={largest_parts}"
    )
    raise HTTPException(
        status_code=400,
        detail=_openai_error(
            "Your input exceeds the context window of this model. Please adjust your input and try again.",
            "invalid_request_error",
            "context_too_large",
            largest_parts,
        ),
    )


async def _record_api_key_usage(api_key: str | None, usage: dict) -> None:
    if api_key:
        await RateLimiter.record_usage(api_key, usage.get("total_tokens", 0))


def _request_max_tokens(body: dict) -> int:
    raw = body.get("max_tokens")
    if raw in (None, ""):
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="max_tokens 必须是整数")
    if value < 0:
        raise HTTPException(status_code=400, detail="max_tokens 必须大于等于 0")
    return value


async def _validate_chat_request(body: dict, api_key: str | None = None):
    """校验 chat 请求的 model、messages、max_tokens 参数，返回 (model, messages)"""
    model = body.get("model")
    if not model:
        logger.warning("缺少 model 参数")
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    messages = body.get("messages")
    if not messages:
        logger.warning("缺少 messages 参数")
        raise HTTPException(status_code=400, detail="缺少 messages 参数")

    # 访问控制按请求名（组主名/别名/真实模型名）匹配 API Key 的模型白/黑名单。
    if not await config.Config.api_key_allows_model(api_key, model):
        raise HTTPException(status_code=403, detail=f"API Key 无权使用模型 '{model}'")
    if await config.Config.is_model_group(model):
        if not await model_metadata.has_explicit_metadata(model):
            raise HTTPException(status_code=400, detail=f"模型组 '{model}' 未配置元数据，不可使用")
        if not await ModelClientPool.get_model_group_available_members(model):
            raise HTTPException(status_code=429, detail=f"模型组 '{model}' 没有已配置元数据的可用成员")
    else:
        if not ModelClientPool.get_model_routes(model):
            raise HTTPException(status_code=404, detail=f"模型 '{model}' 不存在")
        if not await model_metadata.has_explicit_metadata(model):
            raise HTTPException(status_code=400, detail=f"模型 '{model}' 未配置元数据，不可使用")

    requested_max_tokens = _request_max_tokens(body)
    model_info = await _get_model_info(model)
    if requested_max_tokens and model_info:
        model_max_tokens = model_info.get("max_tokens")
        if model_max_tokens and requested_max_tokens > model_max_tokens:
            logger.debug(body)
            logger.warning(f"max_tokens 超限: model={model}, requested={requested_max_tokens}, model_max={model_max_tokens}")
            raise HTTPException(
                status_code=400,
                detail=f"max_tokens ({requested_max_tokens}) 超过模型上限 ({model_max_tokens})"
            )

    await _validate_context_budget(model, body, "chat")

    return model, messages


def _actual_model_from_route(route_info: dict, fallback: str) -> str:
    return route_info.get("public_model_id") or route_info.get("routed_model") or fallback


def _extract_response_model(payload) -> str:
    if isinstance(payload, str):
        for line in payload.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            try:
                model = _extract_response_model(json.loads(data))
            except json.JSONDecodeError:
                continue
            if model:
                return model
        return ""
    if not isinstance(payload, dict):
        return ""
    model = payload.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    response = payload.get("response")
    if isinstance(response, dict):
        model = response.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
    message = payload.get("message")
    if isinstance(message, dict):
        model = message.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
    return ""


def _response_with_public_model(payload, public_model: str, rewrite_nested: bool = False):
    if not isinstance(payload, dict) or not public_model:
        return payload
    result = payload

    def _copy():
        nonlocal result
        if result is payload:
            result = dict(payload)
        return result

    # 顶层 model：OpenAI chat SSE / OpenAI 非流式响应
    if isinstance(payload.get("model"), str):
        _copy()["model"] = public_model
    if rewrite_nested:
        # 嵌套 response.model：Responses 协议 SSE 事件（response.created 等）
        response = payload.get("response")
        if isinstance(response, dict) and isinstance(response.get("model"), str):
            _copy()["response"] = {**response, "model": public_model}
        # 嵌套 message.model：Anthropic 协议 message_start 事件
        message = payload.get("message")
        if isinstance(message, dict) and isinstance(message.get("model"), str):
            _copy()["message"] = {**message, "model": public_model}
        # 直通/转换包裹 body.model：chat_anthropic / chat_responses 非流式返回
        body = payload.get("body")
        if isinstance(body, dict) and isinstance(body.get("model"), str):
            _copy()["body"] = {**body, "model": public_model}
    return result


def _stream_chunk_with_public_model(chunk, public_model: str, rewrite_nested: bool = False):
    if not public_model:
        return chunk
    if isinstance(chunk, dict):
        return _response_with_public_model(chunk, public_model, rewrite_nested)
    if not isinstance(chunk, str):
        return chunk
    parts = []
    changed = False
    for line in chunk.splitlines(keepends=True):
        stripped = line.lstrip()
        prefix_len = len(line) - len(stripped)
        if not stripped.startswith("data:"):
            parts.append(line)
            continue
        data = stripped[5:].strip()
        if not data or data == "[DONE]":
            parts.append(line)
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            parts.append(line)
            continue
        updated = _response_with_public_model(payload, public_model, rewrite_nested)
        if updated is payload:
            parts.append(line)
            continue
        newline = "\n" if line.endswith("\n") else ""
        parts.append(f"{line[:prefix_len]}data: {json.dumps(updated, ensure_ascii=False)}{newline}")
        changed = True
    return "".join(parts) if changed else chunk


async def _log_request(data: dict):
    try:
        return await PostgresClient.insert_request_log(data)
    except Exception as e:
        logger.warning(f"写入请求日志失败: {e}")
        return None


async def _update_request_log(log_id: int, data: dict):
    try:
        await PostgresClient.update_request_log(log_id, data)
    except Exception as e:
        logger.warning(f"更新请求日志失败: {e}")


def _schedule_update_request_log(log_id: int, data: dict):
    asyncio.create_task(_update_request_log(log_id, data))


async def _finalize_after_route_log_id(route_info: dict, data: dict):
    log_id = await _ensure_route_log_id(route_info)
    if log_id:
        await _update_request_log(log_id, data)
    else:
        await _log_request(data)


def _schedule_finalize_request_log(route_info: dict, data: dict):
    log_id = route_info.get("log_id")
    if log_id:
        _schedule_update_request_log(log_id, data)
        return
    if route_info.get("log_id_task") is not None:
        asyncio.create_task(_finalize_after_route_log_id(route_info, data))
        return
    _schedule_log_request(data)


def _schedule_log_request(data: dict):
    return asyncio.create_task(_log_request(data))


async def _log_notification(data: dict):
    try:
        return await PostgresClient.upsert_notification(data)
    except Exception as e:
        logger.warning(f"写入通知失败: {e}")
        return None


def _schedule_notification(data: dict):
    asyncio.create_task(_log_notification(data))


def _client_ip(request: Request) -> str | None:
    """提取客户端 IP（兼容反代场景）。"""
    try:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        real = request.headers.get("x-real-ip")
        if real:
            return real.strip()
        if request.client and request.client.host:
            return request.client.host
    except Exception:
        return None
    return None


def _build_security_block_log_data(*, request_id, api_key, api_key_name, endpoint, body, scan_result, client_type, request_headers) -> dict:
    """构造被安全拦截请求的日志数据，用于在 request_log 里留下拦截记录。

    原代码：被安全拦截的请求仅 raise HTTPException，从未写 request_log，导致
    前端请求日志页面看不到拦截发生过，也无法从记录里查到命中规则、触发片段。
    """
    return {
        "request_id": request_id,
        "api_key": api_key,
        "api_key_name": api_key_name,
        "model": body.get("model", ""),
        "endpoint": endpoint,
        "success": False,
        "status": "security_blocked",
        "stream": bool(body.get("stream")),
        "error": scan_result.block_reason,
        "client_type": client_type,
        "session_id": _extract_client_session_context(request_headers).get("session_id"),
        "request_body": body,
        "request_headers": request_headers,
    }


async def _record_security_block(*, scan_result, request_id, api_key, api_key_name, endpoint, body, client_type, request_headers, source_ip=None) -> None:
    """安全拦截闭环：写 request_log(security_blocked) + security_events(带 request_id 与关联 log_id) + 通知。

    1) 写入一条 request_log(status=security_blocked)，便于前端请求日志能查阅；
    2) 把每条安全事件的 request_id/关联的 request_log_id 都填好，便于从前端跳转到通知与详情；
    3) 由 event_log.py 内部的 _maybe_create_notification 自动建通知。
    """
    from security import log_security_events as _log_security_events  # 延迟 import 避免顶层强依赖
    model = body.get("model", "")
    log_data = _build_security_block_log_data(
        request_id=request_id, api_key=api_key, api_key_name=api_key_name,
        endpoint=endpoint, body=body, scan_result=scan_result,
        client_type=client_type, request_headers=request_headers,
    )
    # 同步等 log_id 以便关联到 security_events
    log_id = await _log_request(log_data)
    await _log_security_events(
        scan_result.tags,
        request_id=request_id,
        api_key=api_key,
        model=model,
        source_ip=source_ip,
        request_log_id=log_id,
    )


def _new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:12]}"


def _client_header(headers, name: str) -> str:
    try:
        return str(headers.get(name) or "").strip()
    except Exception:
        return ""


def _extract_client_session_context(headers) -> dict:
    claude_session = _client_header(headers, "x-claude-code-session-id")
    codex_session = _client_header(headers, "session-id")
    opencode_session = _client_header(headers, "x-session-affinity")
    client_request_id = (
        _client_header(headers, "x-client-request-id")
        or _client_header(headers, "x-request-id")
    )
    context = {}
    if claude_session or codex_session or opencode_session:
        context["session_id"] = claude_session or codex_session or opencode_session
    if client_request_id:
        context["client_request_id"] = client_request_id
    return context


def _channel_attempt_endpoint(provider_name: str | None, username: str | None) -> str:
    provider = provider_name or "unknown"
    account = username or "unknown"
    return f"channel://{provider}/{account}"


def _build_channel_attempt_log(
    *,
    parent_log_id: int | None,
    request_id: str,
    route_info: dict,
    model: str,
    messages: list,
    stream: bool,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    start_time: float,
    duration_ms: int,
    success: bool,
    status: str,
    response_body: dict | None,
    error: str,
    usage: dict | None = None,
    client_request_path: str | None = None,
    client_request_body: dict | None = None,
) -> dict:
    provider_name = route_info.get("provider")
    username = route_info.get("account")
    client_type = route_info.get("client_type") or _detect_client_type(None, request_headers, client_request_path)
    if isinstance(client_request_body, dict):
        request_body = dict(client_request_body)
    elif messages:
        request_body = {"model": model, "messages": messages, "stream": stream, "path": client_request_path, "client_type": client_type}
    else:
        request_body = {"model": model, "stream": stream, "path": client_request_path, "client_type": client_type}
    log_data = {
        "request_id": request_id,
        "parent_log_id": parent_log_id,
        "created_at": start_time,
        "api_key": api_key,
        "api_key_name": api_key_name,
        "provider_name": provider_name,
        "account_username": username,
        "model": model,
        "actual_model": _actual_model_from_route(route_info, model),
        "upstream_returned_model": route_info.get("upstream_returned_model") or "",
        "endpoint": client_request_path or "",
        "client_type": client_type,
        "session_id": route_info.get("session_id"),
        "success": success,
        "status": status,
        "stream": stream,
        "duration_ms": duration_ms,
        "first_token_ms": route_info.get("ttft_ms"),
        "request_body": request_body,
        "router_request_body": route_info.get("router_request_body"),
        "router_request_headers": route_info.get("router_request_headers"),
        "router_request_path": route_info.get("router_request_path"),
        "router_response_body": route_info.get("router_response_body"),
        "response_body": response_body,
        "request_headers": request_headers,
        "response_headers": route_info.get("response_headers"),
        "upstream_status": route_info.get("upstream_status"),
        "error": error,
    }
    log_data.update(usage or _zero_usage())
    return log_data


async def _ensure_route_log_id(route_info: dict) -> int | None:
    if route_info.get("log_id"):
        return route_info["log_id"]
    task = route_info.get("log_id_task")
    if task is not None:
        try:
            log_id = await task
        except Exception as e:
            logger.warning(f"等待请求日志写入失败: {e}")
            log_id = None
        route_info.pop("log_id_task", None)
        if log_id:
            route_info["log_id"] = log_id
            return log_id
    return None


async def _finalize_channel_attempt_log(
    *,
    parent_log_id: int | None,
    request_id: str | None = None,
    route_info: dict,
    model: str,
    messages: list,
    stream: bool,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    attempt_start: float,
    success: bool,
    status: str,
    response_body: dict | None,
    error: str,
    usage: dict | None = None,
    client_request_path: str | None = None,
    client_request_body: dict | None = None,
) -> None:
    if not request_id or not route_info.get("provider"):
        return
    log_data = _build_channel_attempt_log(
        parent_log_id=parent_log_id,
        request_id=request_id,
        route_info=route_info,
        model=model,
        messages=messages,
        stream=stream,
        api_key=api_key,
        api_key_name=api_key_name,
        request_headers=request_headers,
        start_time=attempt_start,
        duration_ms=_duration_ms(attempt_start),
        success=success,
        status=status,
        response_body=response_body,
        error=error,
        usage=usage,
        client_request_path=client_request_path,
        client_request_body=client_request_body,
    )
    if route_info.get("log_id") or route_info.get("log_id_task") is not None:
        await _finalize_after_route_log_id(route_info, log_data)
        return
    _schedule_log_request(log_data)


async def _api_key_name(api_key: str | None) -> str:
    if not api_key:
        return ""
    cfg = await config.Config.get_api_key_config(api_key) or {}
    return cfg.get("name") or cfg.get("remark") or api_key[:12]


def _sanitize_headers(headers) -> dict:
    sensitive_parts = ("authorization", "cookie", "token", "api-key", "apikey", "secret", "credential")
    result = {}
    for key, value in dict(headers or {}).items():
        lower_key = str(key).lower()
        result[str(key)] = "***" if any(part in lower_key for part in sensitive_parts) else str(value)
    return result


def _json_response_headers() -> dict:
    return {"content-type": "application/json"}


def _request_stream_enabled(body: dict | None) -> bool:
    """Return a strict boolean for client stream flag.

    Some clients/proxies send JSON-like booleans as strings ("false", "0").
    Treating those with Python truthiness routes a non-stream request into the
    streaming path, which can later be logged as cancelled when the client reads
    it as a normal JSON response.
    """
    if not isinstance(body, dict):
        return False
    value = body.get("stream", False)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("", "0", "false", "no", "off", "null", "none"):
            return False
        if normalized in ("1", "true", "yes", "on"):
            return True
    return bool(value)


def _detect_header_client_type(headers: dict | None) -> str | None:
    normalized = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
    user_agent = normalized.get("user-agent", "").lower()

    if "claude-cli/" in user_agent or user_agent == "claude-code":
        return "claude-code"
    if "codex desktop" in user_agent or "codex_cli" in user_agent:
        return "codex-cli"
    if "opencode/" in user_agent or user_agent.startswith("opencode "):
        return "opencode"
    if "cursor" in user_agent:
        return "cursor"
    if "cline" in user_agent:
        return "cline"
    if "roo-code" in user_agent:
        return "roo-code"
    if "geminicli" in user_agent or "gemini" in user_agent:
        return "gemini-cli"
    return None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item.get("content"), str):
                    parts.append(item["content"])
        return " ".join(parts)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("content"), str):
            return content["content"]
    return ""


def _detect_message_client_type(body: dict | None) -> str | None:
    if not isinstance(body, dict):
        return None
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    first_message = messages[0]
    if not isinstance(first_message, dict) or first_message.get("role") != "system":
        return None
    text = _content_text(first_message.get("content")).strip().lower()
    if text.startswith("you are claude code") or "anthropic's official cli for claude" in text:
        return "claude-code"
    if text.startswith("you are codex") or "coding agent based on gpt-5" in text:
        return "codex-cli"
    if text.startswith("you are a title generator") and "you output only a thread title" in text:
        return "opencode"
    return None


def _detect_body_client_type(body: dict | None) -> str | None:
    if not isinstance(body, dict):
        return None
    for key in ("client_type", "client_preset"):
        value = body.get(key)
        if value:
            return str(value).lower()
    return None


def _detect_client_type(headers_or_body: dict | None, request_headers: dict | None = None, path: str | None = None) -> str:
    body = headers_or_body if request_headers is not None else None
    headers = request_headers if request_headers is not None else headers_or_body
    client_type = _detect_header_client_type(headers) or _detect_body_client_type(body) or _detect_message_client_type(body)
    if client_type:
        return client_type
    if path and "messages" in path:
        return "anthropic"
    if path and "responses" in path:
        return "responses"
    return "openai" if path else "unknown"


def _client_label(client_type: str | None) -> str:
    if not client_type or client_type == "unknown":
        return "未知"
    return CLIENT_PRESET_LABELS.get(client_type, client_type)


async def _api_key_thinking_config(api_key: str | None) -> dict:
    if not api_key:
        return {}
    cfg = await config.Config.get_api_key_config(api_key) or {}
    thinking = cfg.get("thinking_config") or {}
    return thinking if isinstance(thinking, dict) and thinking.get("enabled") else {}


def _thinking_config_supports_client(thinking: dict, client_type: str) -> bool:
    client_scope = thinking.get("client_scope") or thinking.get("scope")
    clients = thinking.get("client_types")
    if clients is None:
        clients = thinking.get("clients") or []
    if client_scope == "all":
        return True
    if client_scope == "selected":
        return client_type in clients
    return not clients or client_type in clients


def _thinking_config_mode(thinking: dict) -> str:
    mode = str(thinking.get("thinking_mode") or thinking.get("mode") or "").strip().lower()
    if mode in {"auto", "thinking", "none"}:
        return mode
    return "thinking" if thinking.get("enabled") is True else ""


def _inject_thinking_for_protocol(body: dict, mode: str, max_thinking_tokens: int, protocol: str) -> dict:
    """按协议注入 thinking/reasoning 标准参数（不注入任何非标准参数）。

    "关闭思考"（mode=none）的语义：省略对应参数，不显式下发 none
    （与 _convert_thinking_for_protocol 保持一致）。anthropic 用 {type:disabled}
    表达关闭（这是 anthropic 协议的标准关闭表示）。
    """
    body = dict(body)
    if protocol == "openai":
        if mode == "none":
            body.pop("reasoning_effort", None)
        elif mode == "auto":
            body["reasoning_effort"] = "medium"
        elif mode == "thinking":
            body["reasoning_effort"] = "high"
    elif protocol == "anthropic":
        if mode == "none":
            body["thinking"] = {"type": "disabled"}
        else:
            body["thinking"] = {"type": "enabled", "budget_tokens": max_thinking_tokens}
    elif protocol == "responses":
        if mode == "none":
            body.pop("reasoning", None)
        elif mode == "auto":
            body["reasoning"] = {"effort": "medium", "max_tokens": max_thinking_tokens}
        elif mode == "thinking":
            body["reasoning"] = {"effort": "high", "max_tokens": max_thinking_tokens}
    return body


def _apply_api_key_thinking(body: dict, thinking: dict, client_type: str, protocol: str) -> dict:
    if not thinking or thinking.get("enabled") is not True or not _thinking_config_supports_client(thinking, client_type):
        return body
    # 客户端已显式带该协议标准 thinking 参数 → 不覆盖
    if protocol == "openai" and body.get("reasoning_effort") is not None:
        return body
    if protocol == "anthropic" and body.get("thinking") is not None:
        return body
    if protocol == "responses" and body.get("reasoning") is not None:
        return body
    mode = _thinking_config_mode(thinking)
    if not mode:
        return body
    max_thinking_tokens = int(
        thinking.get("max_thinking_tokens")
        or thinking.get("thinking_max_tokens")
        or thinking.get("budget_tokens")
        or 1024
    )
    return _inject_thinking_for_protocol(body, mode, max_thinking_tokens, protocol)


async def _prepare_client_request_body(body: dict, api_key: str | None, headers: dict | None, endpoint: str, protocol: str = "openai") -> tuple[dict, str]:
    client_type = _detect_client_type(body, headers, endpoint)
    body = _apply_api_key_thinking(body, await _api_key_thinking_config(api_key), client_type, protocol)
    return body, client_type


def _has_first_token_content(chunk):
    if chunk is None:
        return False
    if isinstance(chunk, str):
        lines = chunk.splitlines()
        looks_like_sse = any(line.lstrip().startswith(("data:", "event:", "id:", "retry:", ":")) for line in lines)
        if not looks_like_sse:
            return bool(chunk.strip())
        for line in lines:
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            line = line[5:].strip()
            if not line or line == "[DONE]":
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                return True
            if _has_first_token_content(payload):
                return True
        return False
    if isinstance(chunk, dict):
        for choice in chunk.get("choices", []) or []:
            delta = choice.get("delta") or {}
            if isinstance(delta, str):
                if delta.strip():
                    return True
            elif isinstance(delta, dict):
                if delta.get("content") or delta.get("text") or delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking") or delta.get("thinking_delta") or delta.get("tool_calls") or delta.get("function_call"):
                    return True
            message = choice.get("message") or {}
            if isinstance(message, str):
                if message.strip():
                    return True
            elif isinstance(message, dict) and (message.get("content") or message.get("tool_calls") or message.get("function_call")):
                return True
            text = choice.get("text")
            if text:
                return True
        if chunk.get("type") == "content_block_start":
            content_block = chunk.get("content_block") or {}
            if isinstance(content_block, dict) and content_block.get("type") in ("text", "thinking", "tool_use"):
                return True
        if chunk.get("type") == "content_block_delta":
            delta_obj = chunk.get("delta") or {}
            if isinstance(delta_obj, str):
                if delta_obj.strip():
                    return True
            elif isinstance(delta_obj, dict) and (delta_obj.get("text") or delta_obj.get("thinking") or delta_obj.get("partial_json") or delta_obj.get("input_json_delta")):
                return True
        if chunk.get("type") == "response.output_item.added":
            item = chunk.get("item") or {}
            if isinstance(item, dict) and item.get("type") in ("message", "function_call"):
                return True
        if chunk.get("type") == "text_delta" and chunk.get("text"):
            return True
        if chunk.get("type") == "thinking_delta" and chunk.get("thinking"):
            return True
        delta = chunk.get("delta") or {}
        if isinstance(delta, str):
            if delta.strip():
                return True
        elif isinstance(delta, dict) and (delta.get("content") or delta.get("text") or delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking") or delta.get("thinking_delta") or delta.get("tool_calls") or delta.get("function_call")):
            return True
        if chunk.get("text") or chunk.get("content") or chunk.get("tool_calls") or chunk.get("function_call"):
            return True
        return False
    return bool(chunk)


def _stream_response_headers() -> dict:
    return {
        "content-type": "text/event-stream; charset=utf-8",
        "cache-control": "no-cache",
        "connection": "keep-alive",
        "x-accel-buffering": "no",
    }


def _openai_stream_error_chunk(message: str, code: str = "rate_limit_exceeded", error_type: str = "rate_limit_error", status_code: int = 429) -> str:
    payload = {"error": {"message": normalize_upstream_error_message(message) or message, "type": error_type, "code": code, "status_code": status_code}}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class StreamStartedChannelError(Exception):
    def __init__(self, message: str, status_code: int = 429, code: str = "rate_limit_exceeded", error_type: str = "rate_limit_error", last_route_info: dict | None = None, upstream_status: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.error_type = error_type
        self.last_route_info = last_route_info or {}
        self.upstream_status = upstream_status


def _stream_error_from_exception(error: Exception, last_route_info: dict | None = None) -> StreamStartedChannelError:
    message = _error_message_from_detail(error.detail) if isinstance(error, HTTPException) else str(error)
    upstream_status = error.status_code if isinstance(error, HTTPException) else None
    return StreamStartedChannelError(
        message or "upstream stream failed after response started",
        last_route_info=last_route_info or getattr(error, "_last_route_info", {}) or {},
        upstream_status=upstream_status,
    )


async def _prepend_stream_chunk(first_chunk, stream_iter):
    try:
        yield first_chunk
        async for chunk in stream_iter:
            yield chunk
    finally:
        close = getattr(stream_iter, "aclose", None)
        if close:
            await close()


async def _prime_stream_before_response(stream_iter):
    while True:
        try:
            chunk = await anext(stream_iter)
        except StopAsyncIteration:
            raise HTTPException(status_code=500, detail="模型无响应")
        if isinstance(chunk, dict) and "_last_route_info" in chunk:
            continue
        return chunk


def _duration_ms(start: float) -> int:
    return max(1, int(round((time.time() - start) * 1000)))


def _last_route_field(last_route_info: dict | None, key: str, default=None):
    if isinstance(last_route_info, dict):
        return last_route_info.get(key, default)
    return default


def _last_route_first_token_ms(last_route_info: dict | None) -> int | None:
    value = _last_route_field(last_route_info, "ttft_ms")
    if value is None:
        return None
    return max(1, int(value))


def _last_route_response_headers(last_route_info: dict | None) -> dict:
    return _last_route_field(last_route_info, "response_headers", {}) or {}


def _last_route_upstream_status(last_route_info: dict | None) -> str | None:
    status = _last_route_field(last_route_info, "upstream_status")
    if status:
        return str(status)
    headers = _last_route_response_headers(last_route_info)
    status = headers.get(":status")
    return str(status) if status else None


def _append_limited_router_response(route_info: dict, body) -> None:
    if body is None:
        return
    if isinstance(body, str) and len(body) > 20000 and not config.Config.system_debug_enabled():
        body = body[:20000] + "...[truncated]"
    items = route_info.setdefault("router_response_body", [])
    if isinstance(items, list):
        items.append(body)
    else:
        route_info["router_response_body"] = body



set_tokenizer_rules_getter(config.Config.get_tokenizer_rules)


def _normalize_usage(usage: dict | None) -> dict:
    return normalize_usage(usage)


def _usage_value(usage: dict, *keys: str) -> int:
    return usage_value(usage, *keys)


def _usage(result: dict, request_body: dict | None = None, estimate: bool = True) -> dict:
    usage = result.get("usage") or {}
    normalized = normalize_usage(usage)
    if normalized["prompt_tokens"] + normalized["completion_tokens"] + normalized["cached_tokens"] + normalized["cache_creation_tokens"] + normalized["reasoning_tokens"] <= 0 and estimate and request_body is not None:
        return estimate_usage(request_body, result)
    return normalized


UPSTREAM_ZERO_COMPLETION_MESSAGE = "upstream response usage reports zero completion tokens"


def _usage_has_zero_completion(usage: dict | None) -> bool:
    if not isinstance(usage, dict):
        return False
    normalized = normalize_usage(usage)
    return normalized["completion_tokens"] <= 0


def _raise_zero_completion_usage(stream: bool) -> None:
    if stream:
        raise IncompleteStreamError(UPSTREAM_ZERO_COMPLETION_MESSAGE, "upstream_incomplete_usage")
    raise EmptyNonStreamResponseError(UPSTREAM_ZERO_COMPLETION_MESSAGE)


def _response_has_content(data: dict) -> bool:
    """检查响应块是否实际包含生成内容"""
    if not isinstance(data, dict):
        return False
    choices = data.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message") or choice.get("delta")
            if isinstance(msg, dict):
                if msg.get("content") or msg.get("tool_calls") or msg.get("reasoning_content"):
                    return True
    if isinstance(data.get("content"), (list, str)) and data["content"]:
        return True
    if isinstance(data.get("events"), list) and data["events"]:
        return True
    return False


def _validate_upstream_usage_payload(payload, stream: bool = False, had_content: bool = False) -> None:
    payload_has_content = had_content
    zero_usage_payloads: list[dict] = []
    for data in _stream_payloads(payload):
        if _response_has_content(data):
            payload_has_content = True
        usage = _extract_usage_payload(data)
        if usage is None or not _usage_has_zero_completion(usage):
            continue
        zero_usage_payloads.append(data)

    if not zero_usage_payloads:
        return

    # 有真实内容时，零 completion usage 只是不可靠的上游统计，不能判失败。
    # 删除顶层 usage，后续 _usage(..., estimate=True) / 流式估算会按内容兜底。
    if payload_has_content:
        for data in zero_usage_payloads:
            if "usage" in data:
                del data["usage"]
        return

    _raise_zero_completion_usage(stream)


def _chunk_has_stream_content(chunk) -> bool:
    """协议无关的内容检测：判断原始 chunk 是否包含实际生成内容。

    覆盖 OpenAI / Gemini（经 base.py 转为 OpenAI 格式）、
    Anthropic（content_block_delta / content_block_start）、
    Responses API（response.output_text.delta / response.output_item.added）等格式。
    """
    if isinstance(chunk, dict):
        return False
    if not isinstance(chunk, str):
        return False
    has_event_line = False
    for line in chunk.split("\n"):
        stripped = line.strip()
        if stripped.startswith("event:"):
            has_event_line = True
            continue
        if not stripped.startswith("data:"):
            continue
        data = stripped[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, ValueError):
            if any(marker in data for marker in (
                "content_block_delta", "content_block_start",
                "response.output_text.delta", "response.output_item.added",
                "finish_reason",
            )):
                return True
            continue
        if not isinstance(obj, dict):
            continue
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                return True
            delta = choice.get("delta") or {}
            if isinstance(delta, dict):
                if delta.get("content") or delta.get("tool_calls") or delta.get("reasoning_content"):
                    return True
        obj_type = obj.get("type", "")
        if not isinstance(obj_type, str):
            obj_type = ""
        if "content_block_delta" in obj_type:
            delta = obj.get("delta") or {}
            if isinstance(delta, dict) and (delta.get("text") or delta.get("partial_json") is not None):
                return True
        if "content_block_start" in obj_type:
            cb = obj.get("content_block") or {}
            if isinstance(cb, dict) and cb.get("type") in ("tool_use", "text"):
                return True
        if obj_type in ("response.output_text.delta", "response.output_item.added"):
            return True
        if "delta" in obj and has_event_line:
            return True
    return False


def _validate_stream_completion(accumulated_usage: dict | None, had_content: bool) -> None:
    """流结束后统一校验：只有缺乏真实内容才视为不完整流。

    Anthropic/Responses 协议转换会产生 output_tokens=0 的中间 usage 事件；
    已有真实输出时不能因此判失败，usage 缺失/为 0 由后续统计估算兜底。
    """
    if not had_content:
        raise IncompleteStreamError(UPSTREAM_ZERO_COMPLETION_MESSAGE, "upstream_incomplete_usage")


def _zero_usage() -> dict:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0}


def _stream_payloads(chunk) -> list[dict]:
    if isinstance(chunk, dict):
        return [chunk]
    if not isinstance(chunk, str):
        return []
    return [payload for payload in iter_sse_payloads(chunk) if isinstance(payload, dict)]


def _merge_usage_dict(current: dict | None, incoming: dict | None) -> dict:
    merged = dict(current or {})
    if not isinstance(incoming, dict):
        return merged
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_usage_dict(merged.get(key), value)
        elif value is not None and value != 0:
            merged[key] = value
    return merged


def _extract_usage_payload(data: dict) -> dict | None:
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("usage"), dict):
        return data["usage"]
    response = data.get("response")
    if isinstance(response, dict) and isinstance(response.get("usage"), dict):
        return response["usage"]
    message = data.get("message")
    if isinstance(message, dict) and isinstance(message.get("usage"), dict):
        return message["usage"]
    return None


def _usage_from_stream_chunk(chunk) -> dict | None:
    usage = {}
    for data in _stream_payloads(chunk):
        payload = _extract_usage_payload(data)
        if payload:
            usage = _merge_usage_dict(usage, payload)
    if usage:
        prompt = usage_value(usage, "prompt_tokens", "input_tokens", "promptTokens", "inputTokens")
        completion = usage_value(usage, "completion_tokens", "output_tokens", "completionTokens", "outputTokens")
        total = usage_value(usage, "total_tokens", "total")
        if total > 0 and prompt + completion > total:
            usage["total_tokens"] = prompt + completion
    return usage or None


def _accumulate_stream_usage(accumulated: dict, chunk) -> bool:
    """从 chunk 中提取 usage 并合并到 accumulated（跳过零值）。返回是否有更新。"""
    updated = False
    for data in _stream_payloads(chunk):
        usage = _extract_usage_payload(data)
        if usage is not None:
            merged = _merge_usage_dict(accumulated, usage)
            accumulated.clear()
            accumulated.update(merged)
            updated = True
    return updated


def _new_stream_summary() -> dict:
    return {"content": "", "reasoning_content": "", "tool_calls": [], "finish_reason": None, "usage": {}}


def _new_stream_log_body() -> dict:
    return {"stream": True, "events": []}


def _append_stream_log_body(log_body: dict, chunk) -> None:
    if isinstance(chunk, str):
        log_body["events"].append(chunk)
    else:
        log_body["events"].append(chunk)


def _append_stream_summary(summary: dict, chunk) -> None:
    for data in _stream_payloads(chunk):
        if data.get("usage"):
            summary["usage"] = _merge_usage_dict(summary.get("usage"), data["usage"])
        for choice in data.get("choices", []) or []:
            delta = choice.get("delta") or {}
            if choice.get("finish_reason"):
                summary["finish_reason"] = choice.get("finish_reason")
            if delta.get("content"):
                summary["content"] += delta["content"]
            if delta.get("reasoning_content"):
                summary["reasoning_content"] += delta["reasoning_content"]
            for tool_call in delta.get("tool_calls") or []:
                index = int(tool_call.get("index") or 0)
                while len(summary["tool_calls"]) <= index:
                    summary["tool_calls"].append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                target = summary["tool_calls"][index]
                if tool_call.get("id"):
                    target["id"] = tool_call["id"]
                if tool_call.get("type"):
                    target["type"] = tool_call["type"]
                function_delta = tool_call.get("function") or {}
                if function_delta.get("name"):
                    target["function"]["name"] += function_delta["name"]
                if function_delta.get("arguments"):
                    target["function"]["arguments"] += function_delta["arguments"]


def _stream_summary_to_openai_response(model: str, summary: dict) -> dict | None:
    if not (summary.get("content") or summary.get("reasoning_content") or summary.get("tool_calls") or summary.get("finish_reason") or summary.get("usage")):
        return None
    message = {"role": "assistant", "content": summary.get("content", "")}
    if summary.get("reasoning_content"):
        message["reasoning_content"] = summary["reasoning_content"]
    if summary.get("tool_calls"):
        message["tool_calls"] = summary["tool_calls"]
    return {
        "id": f"chatcmpl-log-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": summary.get("finish_reason"),
        }],
        "usage": summary.get("usage") or {},
    }


async def _collect_non_stream_result(stream_gen):
    """收集非流式结果，若为空则抛出 500"""
    result = None
    last_route_info = {}
    try:
        async for r in stream_gen:
            if isinstance(r, dict) and "_last_route_info" in r:
                last_route_info = r.get("_last_route_info") or last_route_info
                continue
            result = r
    except Exception as e:
        if last_route_info:
            setattr(e, "_last_route_info", last_route_info)
        raise
    if not result:
        raise HTTPException(status_code=500, detail="模型无响应")
    first_token_ms = _last_route_first_token_ms(last_route_info)
    if isinstance(result, dict):
        if last_route_info:
            result["_last_route_info"] = last_route_info
        if first_token_ms is not None:
            result["_first_token_ms"] = first_token_ms
    return result


@app.get("/v1/models")
@app.get("/models")
async def list_models():
    """获取模型列表 —— 直接返回内存里聚合好的 _models，id 即 provider_models.model_id。"""
    return await ModelClientPool.get_models_response()


# "关闭思考"的等价 effort 取值（跨协议均视为 disabled）
_DISABLED_EFFORTS = ("minimal", "none")


def _normalize_openai_effort(effort: str) -> str:
    """把 Anthropic output_config.effort 值域对齐到 OpenAI reasoning_effort 值域。

    OpenAI 接受 none/low/medium/high/xhigh；Anthropic 用 low/medium/high/max。
    仅 max↔xhigh 需要互映，其余原样透传。
    """
    if effort == "max":
        return "xhigh"
    return effort


def _normalize_anthropic_effort(effort: str) -> str:
    """把 OpenAI reasoning_effort 值域对齐到 Anthropic output_config.effort 值域。

    xhigh↔max 互映，其余原样透传。
    """
    if effort == "xhigh":
        return "max"
    return effort


def _convert_thinking_for_protocol(
    source_params: dict,
    source_protocol: str,
    target_protocol: str,
) -> dict:
    """跨协议 thinking 参数转换。

    提取源协议的 thinking 语义（是否开启 / effort 强度 / 思考预算），
    映射到目标协议标准字段。仅返回目标协议有对应字段的格式。

    约定（见记忆 feedback_protocol_passthrough / 用户确认）：
    - "关闭思考"一律通过"省略参数"表达，不再向 OpenAI 发 reasoning_effort:none。
    - Anthropic 的 thinking.type=="adaptive" 表示自适应思考（开启），
      不能当作关闭；其思考强度由 output_config.effort 决定。
    - effort 值域对齐：OpenAI 的 xhigh ↔ Anthropic 的 max，其余原样。
    """
    effort = None            # 目标为 openai 时使用（openai 值域）
    anthropic_effort = None  # 目标为 anthropic 时使用（anthropic 值域）
    budget = 1024
    enabled = True

    if source_protocol == "openai":
        raw_effort = source_params.get("reasoning_effort")
        if raw_effort:
            enabled = raw_effort not in _DISABLED_EFFORTS
            effort = raw_effort
            anthropic_effort = _normalize_anthropic_effort(raw_effort)
        else:
            # 用户用 thinking 对象传递（OpenAI 不标准但用户可能传）
            thinking_obj = source_params.get("thinking")
            if isinstance(thinking_obj, dict):
                enabled = thinking_obj.get("type") in ("enabled", "adaptive")
                budget = thinking_obj.get("budget_tokens", 1024)
                effort = "high" if enabled else "none"
                anthropic_effort = effort
    elif source_protocol == "anthropic":
        thinking_obj = source_params.get("thinking")
        if isinstance(thinking_obj, dict):
            # enabled=显式开启并给预算；adaptive=自适应开启（由模型/effort 决定深度）
            t_type = thinking_obj.get("type")
            enabled = t_type in ("enabled", "adaptive")
            budget = thinking_obj.get("budget_tokens", 1024)
            # 思考强度取自 output_config.effort（GA 参数，位于顶层 output_config 内）
            output_config = source_params.get("output_config")
            cfg_effort = output_config.get("effort") if isinstance(output_config, dict) else None
            if enabled:
                anthropic_effort = cfg_effort or "high"
                effort = _normalize_openai_effort(anthropic_effort)
            else:
                effort = "none"
                anthropic_effort = "none"
    elif source_protocol == "responses":
        reasoning_obj = source_params.get("reasoning")
        if isinstance(reasoning_obj, dict):
            raw_effort = reasoning_obj.get("effort", "medium")
            budget = reasoning_obj.get("max_tokens", 1024)
            enabled = raw_effort not in _DISABLED_EFFORTS if raw_effort else True
            effort = raw_effort
            anthropic_effort = _normalize_anthropic_effort(raw_effort) if raw_effort else None

    if effort is None:
        return {}

    disabled = not enabled or effort in _DISABLED_EFFORTS

    result = {}
    if target_protocol == "openai":
        # 关闭思考 → 省略参数（不发 reasoning_effort），开启 → 发规范化后的 effort
        if not disabled:
            result["reasoning_effort"] = _normalize_openai_effort(effort)
    elif target_protocol == "anthropic":
        if disabled:
            result["thinking"] = {"type": "disabled"}
        else:
            result["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if anthropic_effort and anthropic_effort not in _DISABLED_EFFORTS:
                result["output_config"] = {"effort": anthropic_effort}
    elif target_protocol == "responses":
        # 关闭思考 → 省略 reasoning，开启 → 发规范化后的 effort
        if not disabled:
            result["reasoning"] = {"effort": _normalize_openai_effort(effort), "max_tokens": budget}
    # Gemini: 丢弃
    return result


def _build_protocol_kwargs(body: dict, target_protocol: str, source_protocol: str = "openai") -> dict:
    """按目标协议构建 kwargs。

    Args:
        body: 请求体（OpenAI / Anthropic / Responses 格式之一）
        target_protocol: 目标协议 (openai/anthropic/responses)
        source_protocol: body 的实际协议格式（默认 openai）

    Returns:
        适配目标协议的 kwargs dict，不包含任何非标准参数。
    """
    kwargs = {}

    # 通用参数（所有协议共有）。注意：stream 由调用方单独传入，不放 kwargs 以免与位置参数冲突
    common_params = (
        "temperature", "top_p", "top_k",
    )
    for key in common_params:
        val = body.get(key)
        if val is not None:
            kwargs[key] = val

    # 按源协议提取字段
    if source_protocol == "openai":
        # OpenAI body
        for key in (
            "max_tokens", "tools", "tool_choice",
            "reasoning_effort", "reasoning",
            "parallel_tool_calls", "store", "include",
            "truncation", "previous_response_id", "user", "stream_options",
            "metadata", "service_tier", "container", "context_management", "mcp_servers",
            "prompt_cache_key", "client_metadata", "input",
            "frequency_penalty", "presence_penalty", "repetition_penalty", "min_p", "top_a",
        ):
            val = body.get(key)
            if val is not None:
                kwargs[key] = val
        if body.get("stop") is not None:
            kwargs["stop"] = body["stop"]
        if body.get("stop_sequences") is not None and "stop" not in kwargs:
            kwargs["stop"] = body["stop_sequences"]
    elif source_protocol == "anthropic":
        # Anthropic body
        for key in ("max_tokens", "tools", "tool_choice", "metadata", "system"):
            val = body.get(key)
            if val is not None:
                kwargs[key] = val
        if body.get("stop_sequences") is not None:
            kwargs["stop"] = body["stop_sequences"]
        elif body.get("stop") is not None:
            kwargs["stop"] = body["stop"]
        if body.get("thinking") is not None:
            kwargs["thinking"] = body["thinking"]
        for key in ("container", "context_management", "mcp_servers"):
            val = body.get(key)
            if val is not None:
                kwargs[key] = val
    elif source_protocol == "responses":
        # Responses body
        for key in (
            "reasoning", "input", "instructions", "previous_response_id",
            "tools", "tool_choice", "parallel_tool_calls", "store", "include",
            "truncation", "user", "metadata", "prompt_cache_key", "client_metadata",
        ):
            val = body.get(key)
            if val is not None:
                kwargs[key] = val
        if body.get("max_output_tokens") is not None:
            kwargs["max_tokens"] = body["max_output_tokens"]
        elif body.get("max_tokens") is not None:
            kwargs["max_tokens"] = body["max_tokens"]

    # thinking 参数转换：源协议 → 目标协议
    thinking_converted = _convert_thinking_for_protocol(body, source_protocol, target_protocol)
    kwargs.update(thinking_converted)

    # stream_options 默认（仅 OpenAI 协议需要）
    if target_protocol == "openai" and body.get("stream") is True and "stream_options" not in kwargs:
        kwargs["stream_options"] = {"include_usage": True}

    return kwargs


def _post_process_anthropic_kwargs(kwargs: dict, body: dict) -> dict:
    """对 anthropic_to_openai_messages 返回的 kwargs 做后处理。

    - 将 Qwen 风格 thinking 参数转为 OpenAI 标准 reasoning_effort
    - 删除非标准 thinking 参数

    注意：思考强度以 _convert_thinking_for_protocol 的结果为准（它已读取
    anthropic 的 output_config.effort）。这里的 Qwen 风格映射仅作兜底，
    不覆盖已算好的 reasoning_effort，避免 output_config.effort 被拉平成 high。
    关闭思考一律省略 reasoning_effort，不发 none。
    """
    if kwargs.get("thinking_enabled") is True or kwargs.get("thinking_mode"):
        thinking_mode = kwargs.get("thinking_mode", "Fast")
        if "reasoning_effort" not in kwargs and kwargs.get("thinking_enabled") is True:
            kwargs["reasoning_effort"] = "medium" if thinking_mode == "Auto" else "high"
        for key in ("thinking_enabled", "thinking_mode", "auto_thinking", "thinking_budget", "thinking_format", "auto_search", "research_mode"):
            kwargs.pop(key, None)
    if body.get("stream") is True and "stream_options" not in kwargs and body.get("stream_options") is None:
        kwargs["stream_options"] = {"include_usage": True}
    return kwargs


def _responses_access_error(message: str, status_code: int, code: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail=_openai_error(message, _openai_error_type_for_status(status_code), code, "model"),
    )


async def _raise_responses_route_error(model: str, api_key: str | None, api_key_name: str | None, reason: str) -> None:
    is_group = await config.Config.is_model_group(model)
    has_runtime_route = bool(ModelClientPool.get_model_routes(model))
    has_info = bool(ModelClientPool.get_model_info(model))
    has_metadata = await model_metadata.has_explicit_metadata(model)
    if config.Config.system_debug_enabled():
        logger.warning(
            f"[/v1/responses] route error: model={model}, "
            f"reason={reason}, is_group={is_group}, "
            f"has_runtime_route={has_runtime_route}, has_info={has_info}, has_metadata={has_metadata}"
        )
    if not is_group and not has_runtime_route and not has_info and not has_metadata:
        raise _responses_access_error(f"The model '{model}' does not exist.", 404, "model_not_found")
    raise _responses_access_error(f"You do not have access to model '{model}'.", 403, "model_access_denied")


async def _validate_responses_request(body: dict, api_key: str | None = None):
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    if "input" not in body:
        raise HTTPException(status_code=400, detail="缺少 input 参数")
    if api_key:
        api_key_name = await _api_key_name(api_key)
        if not await config.Config.api_key_allows_model(api_key, model):
            await _raise_responses_route_error(model, api_key, api_key_name, "api_key_not_allowed_for_model")
        if await config.Config.is_model_group(model):
            if not await model_metadata.has_explicit_metadata(model):
                raise HTTPException(status_code=400, detail=f"模型组 '{model}' 未配置元数据，不可使用")
            if not await ModelClientPool.get_model_group_available_members(model):
                raise HTTPException(status_code=429, detail=f"模型组 '{model}' 没有已配置元数据的可用成员")
        else:
            if not ModelClientPool.get_model_routes(model):
                await _raise_responses_route_error(model, api_key, api_key_name, "model_not_found")
            if not await model_metadata.has_explicit_metadata(model):
                raise HTTPException(status_code=400, detail=f"模型 '{model}' 未配置元数据，不可使用")
    openai_messages, kwargs = responses_to_openai_messages(body)
    if body.get("reasoning") is not None:
        kwargs["_thinking_explicit"] = True
    await _apply_global_request_defaults(model, kwargs)
    if not openai_messages:
        raise HTTPException(status_code=400, detail="input 不能为空")
    await _validate_context_budget(model, body, "responses")
    return model, openai_messages, kwargs


async def dispatch_entry(
    *,
    endpoint: str,
    body: dict,
    headers: dict | None,
    api_key: str | None,
    api_key_name: str | None,
    provider_whitelist: set[str] | None = None,
    provider_blacklist: set[str] | None = None,
    account_whitelist: set[str] | None = None,
    is_test: bool = False,
    request_protocol: str = "openai",
    chat_method: str = "chat",
    operation: str | None = None,
    client_type: str = "unknown",
    extra_kwargs: dict | None = None,
) -> dict:
    """统一入口：校验请求 → 组装 kwargs → 调对应 retry。

    正常请求由 HTTP 端点校验 api key、提取渠道白/黑名单后调用；测试额外传
    ``account_whitelist`` + ``is_test`` 直接调用。返回一个 dispatch 结果 dict：

    - 对话（``operation`` 为 None/"chat"）：``{"kind": "chat", "stream": bool,
      "generator": async-gen, "model": str, "parent_log_id": int|None,
      "request_id": str, "start_time": float}``。调用方负责迭代生成器 + 包
      Streaming/JSON + 统计。
    - 媒体（``operation`` in image/video/tts_generation）：``{"kind": operation,
      "result": dict|bytes, "model": str, "start_time": float}``。

    职责：校验后到调 retry 之前的共性准备段（协议 kwargs 组装、模型 & modality
    校验）。不含：api key 校验、白名单提取、限流、Response 包装 —— 这些留在 HTTP
    端点，测试直接调本函数天然绕开。
    """
    provider_whitelist = provider_whitelist or set()
    provider_blacklist = provider_blacklist or set()
    extra_kwargs = extra_kwargs or {}
    request_headers = _sanitize_headers(headers) if headers is not None else {}
    start_time = time.time()

    # ── 媒体分支：图片 / 视频 / TTS ─────────────────────────────
    if operation in ("image", "image_generation", "video", "video_generation"):
        kind = "image" if operation in ("image", "image_generation") else "video"
        model = body.get("model")
        if not model:
            raise HTTPException(status_code=400, detail="缺少 model 参数")
        prompt = body.get("prompt")
        if not prompt:
            raise HTTPException(status_code=400, detail="缺少 prompt 参数")
        required_modality = "image" if kind == "image" else "video"
        output_modalities = await _model_output_modalities(model)
        if required_modality not in output_modalities:
            raise HTTPException(status_code=400, detail=f"模型 {model} 不支持{required_modality}生成")
        result = await _media_generation_with_retry(
            kind=kind,
            model=model,
            prompt=prompt,
            body=body,
            api_key=api_key,
            api_key_name=api_key_name,
            request_headers=request_headers,
            client_request_path=endpoint,
            client_type=client_type,
            provider_whitelist=provider_whitelist,
            provider_blacklist=provider_blacklist,
            account_whitelist=account_whitelist,
            is_test=is_test,
        )
        return {"kind": kind, "result": result, "model": model, "start_time": start_time}

    if operation in ("tts", "tts_generation", "speech"):
        model = body.get("model")
        if not model:
            raise HTTPException(status_code=400, detail="缺少 model 参数")
        text = body.get("input") or body.get("text")
        if not text:
            raise HTTPException(status_code=400, detail="缺少 input 参数")
        result = await _tts_generation_with_retry(
            model=model,
            text=text,
            body=body,
            api_key=api_key,
            api_key_name=api_key_name,
            request_headers=request_headers,
            client_request_path=endpoint,
            client_type=client_type,
            provider_whitelist=provider_whitelist,
            provider_blacklist=provider_blacklist,
            account_whitelist=account_whitelist,
            is_test=is_test,
        )
        return {"kind": "tts_generation", "result": result, "model": model, "start_time": start_time}

    # ── 对话分支：chat / responses / anthropic ─────────────────
    proto = (request_protocol or "openai").lower()
    if proto == "responses":
        model, messages, full_kwargs = await _validate_responses_request(body, api_key)
        if body.get("reasoning") is not None:
            full_kwargs["_thinking_explicit"] = True
        full_kwargs["_raw_responses_body"] = body
        full_kwargs["_client_protocol"] = "responses"
    elif proto == "anthropic":
        model, _ = await _validate_chat_request(body, api_key)
        await _validate_context_budget(model, body, "anthropic")
        messages, conv_kwargs = anthropic_to_openai_messages(body)
        full_kwargs = _build_protocol_kwargs(body, "openai", "anthropic")
        full_kwargs.update(conv_kwargs)
        _post_process_anthropic_kwargs(full_kwargs, body)
        await _apply_global_request_defaults(model, full_kwargs)
        full_kwargs["_raw_anthropic_body"] = body
        full_kwargs["_client_protocol"] = "anthropic"
    else:
        model, messages = await _validate_chat_request(body, api_key)
        full_kwargs = _build_protocol_kwargs(body, "openai", "openai")
        await _apply_global_request_defaults(model, full_kwargs)

    stream = _request_stream_enabled(body)
    request_id = _new_request_id()
    full_kwargs["request_id"] = request_id
    full_kwargs.update(_extract_client_session_context(headers if headers is not None else {}))
    full_kwargs["request_headers"] = request_headers
    full_kwargs["client_request_path"] = endpoint
    full_kwargs["client_type"] = client_type
    full_kwargs["client_request_body"] = body
    full_kwargs["request_protocol"] = proto
    full_kwargs["provider_whitelist"] = provider_whitelist
    full_kwargs["provider_blacklist"] = provider_blacklist
    full_kwargs["account_whitelist"] = account_whitelist
    full_kwargs["is_test"] = is_test
    # 测试注入 client_preset / _endpoint_config 等
    for k, v in extra_kwargs.items():
        full_kwargs[k] = v

    # responses 端点历史上会预建父日志，其它协议不建（首个渠道尝试即顶层日志）。
    parent_log_id = None
    if proto == "responses" and not is_test:
        parent_log_id = await _log_request({
            "request_id": request_id,
            "created_at": start_time,
            "api_key": api_key,
            "api_key_name": api_key_name,
            "provider_name": "",
            "account_username": "",
            "model": model,
            "actual_model": model,
            "upstream_returned_model": "",
            "endpoint": endpoint,
            "client_type": client_type,
            "session_id": full_kwargs.get("session_id"),
            "success": False,
            "status": "requesting",
            "stream": stream,
            "duration_ms": 0,
            "first_token_ms": None,
            "request_body": body,
            "request_headers": request_headers,
            "response_body": None,
            "error": "",
            **_zero_usage(),
        })
        if parent_log_id:
            full_kwargs["parent_log_id"] = parent_log_id

    generator = _chat_with_retry(
        model, messages, stream,
        api_key=api_key, api_key_name=api_key_name, chat_method=chat_method,
        **full_kwargs,
    )
    return {
        "kind": "chat",
        "stream": stream,
        "generator": generator,
        "model": model,
        "messages": messages,
        "kwargs": full_kwargs,
        "parent_log_id": parent_log_id,
        "request_id": request_id,
        "start_time": start_time,
    }


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request, authorization: Optional[str] = Header(None)):
    """聊天补全"""

    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)

    body = await request.json()
    body, client_type = await _prepare_client_request_body(body, api_key, request_headers, request.url.path, "openai")

    # 安全扫描：凭据泄露、提示注入、输入校验
    # 被安全拦截时同时写入 request_log 与 security_events，使前端请求记录 + 通知中心能查询命中详情
    if config.Config.security_enabled():
        from security import scan_request, ScanRequest
        scan_req = ScanRequest.from_body(body, api_key=api_key)
        scan_result = await scan_request(scan_req)
        if scan_result.has_tags:
            security_request_id = _new_request_id()
            api_key_name_preview = await _api_key_name(api_key)
            await _record_security_block(
                scan_result=scan_result, request_id=security_request_id,
                api_key=api_key, api_key_name=api_key_name_preview,
                endpoint=request.url.path, body=body, client_type=client_type,
                request_headers=request_headers, source_ip=_client_ip(request),
            )
        if scan_result.blocked:
            raise HTTPException(status_code=400, detail=_openai_error(scan_result.block_reason, "security_error"))

    # 凭据遮蔽：替换请求中的真实密钥为假值
    mask_restore_map = {}
    if config.Config.security_masking_enabled():
        from security import mask_credentials
        mask_result = mask_credentials(body)
        body = mask_result.masked_body
        mask_restore_map = mask_result.restore_map

    # 统一入口：校验 + kwargs 组装 + 建生成器（惰性，不触发上游）。白/黑名单由端点层显式提取。
    provider_whitelist, provider_blacklist = await config.Config.get_api_key_provider_filter(api_key)
    api_key_name = await _api_key_name(api_key)
    dispatch = await dispatch_entry(
        endpoint=request.url.path,
        body=body,
        headers=request.headers,
        api_key=api_key,
        api_key_name=api_key_name,
        provider_whitelist=provider_whitelist,
        provider_blacklist=provider_blacklist,
        request_protocol="openai",
        chat_method="chat",
        client_type=client_type,
    )
    await _acquire_api_key_limit(request, api_key)

    model = dispatch["model"]
    stream = dispatch["stream"]
    start_time = dispatch["start_time"]
    stream_gen = dispatch["generator"]

    if stream:
        response_headers = _stream_response_headers()
        try:
            first_chunk = await _prime_stream_before_response(stream_gen)
        except Exception:
            await _release_api_key_limit(request)
            raise
        primed_stream = _prepend_stream_chunk(first_chunk, stream_gen)

        async def logging_stream():
            last_route_info = {}
            status = "ok"
            error = ""
            response_summary = _new_stream_summary()
            try:
                async for chunk in primed_stream:
                    if isinstance(chunk, dict) and "_last_route_info" in chunk:
                        last_route_info = chunk.get("_last_route_info") or last_route_info
                        continue
                    _append_stream_summary(response_summary, chunk)
                    yield chunk
            except StreamStartedChannelError as e:
                status = "error"
                error = str(e)
                last_route_info = e.last_route_info or last_route_info
                yield _openai_stream_error_chunk(error, e.code, e.error_type, e.status_code)
                yield "data: [DONE]\n\n"
            except IncompleteStreamError as e:
                status = "error"
                error = str(e)
                last_route_info = getattr(e, "_last_route_info", last_route_info) or last_route_info
                yield _openai_stream_error_chunk(error)
                yield "data: [DONE]\n\n"
            except asyncio.CancelledError:
                status = "cancelled"
                error = "client disconnected"
                last_route_info = getattr(stream_gen, "_last_route_info", last_route_info) or last_route_info
                raise
            except Exception as e:
                status = "error"
                error = str(e)
                stream_error = _stream_error_from_exception(e, last_route_info)
                yield _openai_stream_error_chunk(str(stream_error), stream_error.code, stream_error.error_type, stream_error.status_code)
                yield "data: [DONE]\n\n"
            finally:
                if status == "ok":
                    usage_body = _stream_summary_to_openai_response(model, response_summary) or {}
                    usage_for_stats = _usage(usage_body, body)
                    await _record_api_key_usage(api_key, usage_for_stats)
                    if api_key:
                        update_token_stats(
                            api_key,
                            usage_for_stats.get("prompt_tokens", 0),
                            usage_for_stats.get("completion_tokens", 0),
                            usage_for_stats.get("cached_tokens", 0),
                            usage_for_stats.get("cache_creation_tokens", 0),
                            usage_for_stats.get("total_tokens", 0)
                        )
                        routed_model = _last_route_field(last_route_info, "routed_model", model)
                        await ModelClientPool.record_token_usage(
                            routed_model,
                            _last_route_field(last_route_info, "provider"),
                            _last_route_field(last_route_info, "account"),
                            usage_for_stats.get("total_tokens", 0)
                        )
                        _add_recent_log(api_key, model, "/v1/chat/completions", "ok",
                                        usage_for_stats.get("prompt_tokens", 0),
                                        usage_for_stats.get("completion_tokens", 0),
                                        usage_for_stats.get("cached_tokens", 0),
                                        usage_for_stats.get("cache_creation_tokens", 0),
                                        usage_for_stats.get("total_tokens", 0))
                else:
                    if api_key:
                        _add_recent_log(api_key, model, "/v1/chat/completions", status, duration_ms=_duration_ms(start_time), error=error)
                await _release_api_key_limit(request)

        return StreamingResponse(
            logging_stream(),
            media_type="text/event-stream",
            headers=response_headers,
        )

    try:
        result = await _collect_non_stream_result(stream_gen)
    except NoAvailableAccountError:
        await _release_api_key_limit(request)
        raise
    except Exception:
        await _release_api_key_limit(request)
        raise

    last_route_info = result.pop("_last_route_info", {}) if isinstance(result, dict) else {}
    result.pop("_first_token_ms", None) if isinstance(result, dict) else None

    usage_for_stats = _usage(result, body)
    await _record_api_key_usage(api_key, usage_for_stats)
    if api_key:
        update_token_stats(
            api_key,
            usage_for_stats.get("prompt_tokens", 0),
            usage_for_stats.get("completion_tokens", 0),
            usage_for_stats.get("cached_tokens", 0),
            usage_for_stats.get("cache_creation_tokens", 0),
            usage_for_stats.get("total_tokens", 0)
        )
        routed_model = _last_route_field(last_route_info, "routed_model", model)
        await ModelClientPool.record_token_usage(
            routed_model,
            _last_route_field(last_route_info, "provider"),
            _last_route_field(last_route_info, "account"),
            usage_for_stats.get("total_tokens", 0)
        )
        _add_recent_log(api_key, model, "/v1/chat/completions", "ok",
                        usage_for_stats.get("prompt_tokens", 0),
                        usage_for_stats.get("completion_tokens", 0),
                        usage_for_stats.get("cached_tokens", 0),
                        usage_for_stats.get("cache_creation_tokens", 0),
                        usage_for_stats.get("total_tokens", 0))

    await _release_api_key_limit(request)
    return JSONResponse(result)


def _parse_error_detail(detail) -> tuple[str, str, str, str]:
    if isinstance(detail, dict):
        data = detail
    elif isinstance(detail, str):
        try:
            data = json.loads(detail)
        except (json.JSONDecodeError, ValueError):
            return "", "", "", detail.lower()
    else:
        return "", "", "", str(detail).lower()

    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        err_type = str(error.get("type") or "").lower()
        code = str(error.get("code") or "").lower()
        param = str(error.get("param") or "").lower()
        message = str(error.get("message") or data).lower()
        return err_type, code, param, message
    return str(data.get("type") or "").lower(), str(data.get("code") or "").lower(), str(data.get("param") or "").lower(), str(data).lower()


def _as_lower_str_list(value) -> list[str]:
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip().lower() for item in value if str(item).strip()]


def _as_int_set(value) -> set[int]:
    if isinstance(value, (str, int)):
        value = [value]
    if not isinstance(value, list):
        return set()
    codes = set()
    for item in value:
        try:
            codes.add(int(item))
        except (TypeError, ValueError):
            continue
    return codes


def _is_protocol_parameter_error(err_type: str, code: str, param: str, message: str) -> bool:
    haystack = f"{err_type} {code} {param} {message}"
    parameter_markers = (
        "invalid_request_error",
        "invalid_request",
        "invalid parameter",
        "invalid_param",
        "unsupported parameter",
        "unsupported_param",
        "unsupported value",
        "invalid value",
        "invalid messages",
        "invalid message",
        "invalid tools",
        "invalid tool",
        "invalid schema",
        "json schema",
        "context_too_large",
        "context_length_exceeded",
        "context window",
        "context length",
        "maximum context",
        "too many tokens",
        "max tokens",
        "token limit",
        "request too large",
        "payload too large",
    )
    return bool(param) or any(marker in haystack for marker in parameter_markers)


def _is_non_retryable_upstream_error(error: HTTPException) -> bool:
    err_type, code, param, message = _parse_error_detail(getattr(error, "detail", ""))
    if not _is_protocol_parameter_error(err_type, code, param, message):
        return False
    rules = config.Config.get_non_retryable_parameter_errors()
    if error.status_code in _as_int_set(rules.get("status_codes")):
        return True
    if err_type and err_type in _as_lower_str_list(rules.get("types")):
        return True
    if code and code in _as_lower_str_list(rules.get("codes")):
        return True
    if param and param in _as_lower_str_list(rules.get("params")):
        return True
    haystack = f"{err_type} {code} {param} {message}"
    return any(marker in haystack for marker in _as_lower_str_list(rules.get("markers")))


def _attach_last_route(error: Exception, last_route_info: dict | None = None):
    if last_route_info:
        setattr(error, "_last_route_info", last_route_info)
    return error


RETRYABLE_CLIENT_MESSAGE = "服务端异常，请重试"


def _retryable_client_error_detail(kind: str, retries: int, upstream_status: int | None = None) -> dict:
    return {
        "upstream_status": upstream_status,
        "message": RETRYABLE_CLIENT_MESSAGE,
        "retries": retries,
        "kind": kind,
    }


def _retryable_client_status(is_rate_limit: bool, upstream_status: int | None = None) -> int:
    return 429


async def _chat_with_retry_for_model(model, messages, stream, api_key: str | None = None, api_key_name: str | None = None, chat_method: str = "chat", **kwargs):
    """带 429 自动切换账号的 chat 请求

    ``chat_method`` 默认 ``"chat"``（OpenAI SSE 输出）；当端点需要 anthropic 原生输出时
    传入 ``"chat_anthropic"``，由 BaseProvider.chat_anthropic 决定同协议直通或跨协议转换。
    `model` 既可指向单一模型也可指向模型组（向后兼容，由 _chat_with_retry 编排）。
    """
    route = None
    provider_whitelist = kwargs.pop("provider_whitelist", None) or set()
    provider_blacklist = kwargs.pop("provider_blacklist", None) or set()
    account_whitelist = kwargs.pop("account_whitelist", None)
    is_test = bool(kwargs.pop("is_test", False))
    model_providers = ModelClientPool.get_model_providers(model)
    if not model_providers and await config.Config.is_model_group(model):
        for group_model in await config.Config.get_model_group_models(model):
            model_providers = ModelClientPool.get_model_providers(group_model)
            if model_providers:
                break
    retry_provider = model_providers[0] if model_providers else model
    max_retries = max(0, config.Config.get_provider_retry_count(retry_provider))
    total_attempts = 1 if is_test else max_retries + 1  # 测试模式不重试
    tried_accounts = []
    last_error = None
    request_id = kwargs.get("request_id")
    first_attempt_log_id = None
    first_attempt_log_task = None
    last_route_info = {}
    request_headers = kwargs.pop("request_headers", None)
    client_request_path = kwargs.pop("client_request_path", None)
    client_type = kwargs.pop("client_type", "unknown")
    session_id = kwargs.pop("session_id", None) or kwargs.pop("client_session_id", None)
    client_request_body = kwargs.pop("client_request_body", None)
    request_protocol = kwargs.pop("request_protocol", None)
    parent_log_id = kwargs.pop("parent_log_id", None)
    first_attempt_log_id = parent_log_id

    client = None
    account_client = None
    for retry_count in range(total_attempts):
        provider_name = None
        username = None
        route_info = {}
        if first_attempt_log_id is None and first_attempt_log_task is not None:
            try:
                first_attempt_log_id = await first_attempt_log_task
            except Exception as e:
                logger.warning(f"等待首个请求日志写入失败: {e}")
            first_attempt_log_task = None
        attempt_parent_log_id = first_attempt_log_id
        try:
            client, provider_name, account_client = await ModelClientPool.acquire_client_with_provider(
                model, tried_accounts, messages, route, api_key, session_id=session_id, request_protocol=request_protocol,
                provider_whitelist=provider_whitelist, provider_blacklist=provider_blacklist,
                account_whitelist=account_whitelist, is_test=is_test,
            )
            username = getattr(client, 'username', None)
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info["client_type"] = client_type
            route_info["session_id"] = session_id
            route_info["retry"] = retry_count
            attempt_start = time.time()
            ttft_recorded = False
            attempt_logged = False
            upstream_headers = {}
            attempt_response_body = None
            attempt_usage_body = None
            attempt_stream_summary = _new_stream_summary() if stream else None
            attempt_client_response_body = _new_stream_log_body() if stream else None

            def response_headers_callback(headers):
                upstream_headers.clear()
                upstream_headers.update(_sanitize_headers(headers))
                status = upstream_headers.get(":status") or (headers or {}).get(":status")
                if status:
                    route_info["upstream_status"] = str(status)
                route_info["response_headers"] = dict(upstream_headers)

            def router_request_headers_callback(headers):
                route_info["router_request_headers"] = _sanitize_headers(headers)

            def router_request_body_callback(payload):
                route_info["router_request_body"] = payload

            def router_request_path_callback(path):
                route_info["router_request_path"] = path

            def router_response_body_callback(payload):
                _append_limited_router_response(route_info, payload)

            attempt_kwargs = dict(kwargs)
            effective_max_tokens = _effective_route_max_tokens(route_info, attempt_kwargs.get("max_tokens"))
            if effective_max_tokens > 0:
                attempt_kwargs["max_tokens"] = effective_max_tokens
                raw_responses = attempt_kwargs.get("_raw_responses_body")
                if isinstance(raw_responses, dict):
                    raw_responses = dict(raw_responses)
                    raw_responses["max_output_tokens"] = effective_max_tokens
                    raw_responses.pop("max_tokens", None)
                    attempt_kwargs["_raw_responses_body"] = raw_responses
                raw_anthropic = attempt_kwargs.get("_raw_anthropic_body")
                if isinstance(raw_anthropic, dict):
                    raw_anthropic = dict(raw_anthropic)
                    raw_anthropic["max_tokens"] = effective_max_tokens
                    attempt_kwargs["_raw_anthropic_body"] = raw_anthropic
            route_thinking_mode = (route_info.get("thinking_mode") or "").strip()
            if route_thinking_mode:
                max_thinking_tokens = int(
                    route_info.get("max_thinking_tokens")
                    or route_info.get("thinking_max_tokens")
                    or 0
                ) or int(attempt_kwargs.get("thinking_budget") or 1024)
                protocol = route_info.get("protocol") or getattr(client, "protocol", None) or "openai"
                attempt_kwargs = _inject_thinking_for_protocol(
                    attempt_kwargs, route_thinking_mode, max_thinking_tokens, protocol
                )
                raw_responses = attempt_kwargs.get("_raw_responses_body")
                raw_anthropic = attempt_kwargs.get("_raw_anthropic_body")
                if isinstance(raw_responses, dict):
                    attempt_kwargs["_raw_responses_body"] = _inject_thinking_for_protocol(
                        raw_responses, route_thinking_mode, max_thinking_tokens, "responses"
                    )
                if isinstance(raw_anthropic, dict):
                    attempt_kwargs["_raw_anthropic_body"] = _inject_thinking_for_protocol(
                        raw_anthropic, route_thinking_mode, max_thinking_tokens, "anthropic"
                    )
            attempt_kwargs["response_headers_callback"] = response_headers_callback
            attempt_kwargs["router_request_headers_callback"] = router_request_headers_callback
            attempt_kwargs["router_request_body_callback"] = router_request_body_callback
            attempt_kwargs["router_request_path_callback"] = router_request_path_callback
            attempt_kwargs["router_response_body_callback"] = router_response_body_callback
            attempt_kwargs["stream_incomplete_error_enabled"] = config.Config.stream_incomplete_error_enabled()
            attempt_kwargs["client_type"] = client_type
            # 渠道模型级客户端模拟：优先级高于渠道 client_preset（服务端配置无条件覆盖）。
            _per_model_preset = route_info.get("client_preset")
            if route_info.get("endpoint_config"):
                attempt_kwargs["_endpoint_config"] = route_info.get("endpoint_config")
            logger.info(f"[重试调度._chat_with_retry] >>调用渠道 model={model}, provider={provider_name}, account={username}, attempt={retry_count + 1}/{total_attempts}, chat_method={chat_method}")
            chat_callable = getattr(client, chat_method)
            public_model_id = route_info.get("routed_model") or model
            upstream_model_id = route_info.get("upstream_model_id") or ModelClientPool.resolve_upstream_id(provider_name, public_model_id)
            route_info["public_model_id"] = public_model_id
            route_info["upstream_model_id"] = upstream_model_id
            # 客户端可见的返回模型名：自定义模型可配置 response_model 覆盖，留空则用自定义模型名（请求名）。
            # 仅影响回给客户端的 model 字段，不改变 provider 侧逻辑 / 计费 / 上游解析所用的 public_model_id。
            # 自定义模型才改写嵌套 model（Anthropic message.model / Responses response.model / 直通 body.model），
            # 直连模型保持同协议原始直通不变。
            is_group_request = await config.Config.is_model_group(model)
            client_response_model = public_model_id
            if is_group_request:
                client_response_model = await config.Config.get_model_group_response_model(model) or model
            route_info["response_model"] = client_response_model
            pending_log = _build_channel_attempt_log(
                parent_log_id=attempt_parent_log_id,
                request_id=request_id,
                route_info=route_info,
                model=model,
                messages=messages,
                stream=stream,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                start_time=attempt_start,
                duration_ms=0,
                success=False,
                status="requesting",
                response_body=None,
                error="",
                client_request_path=client_request_path,
                client_request_body=client_request_body,
            )
            route_info["log_id_task"] = _schedule_log_request(pending_log)
            if first_attempt_log_id is None and first_attempt_log_task is None:
                first_attempt_log_task = route_info["log_id_task"]
            attempt_kwargs["public_model_id"] = public_model_id
            accumulated_usage = {}
            stream_had_content = False
            nonstream_had_content = False
            async for chunk in chat_callable(upstream_model_id, messages, stream=stream, **attempt_kwargs):
                raw_chunk = chunk
                if stream:
                    _accumulate_stream_usage(accumulated_usage, raw_chunk)
                    if not stream_had_content and _chunk_has_stream_content(raw_chunk):
                        stream_had_content = True
                else:
                    if not nonstream_had_content and _response_has_content(raw_chunk):
                        nonstream_had_content = True
                    _validate_upstream_usage_payload(raw_chunk, stream=False, had_content=nonstream_had_content)
                upstream_model = _extract_response_model(raw_chunk)
                if upstream_model:
                    route_info["upstream_returned_model"] = upstream_model
                chunk = _stream_chunk_with_public_model(raw_chunk, client_response_model, rewrite_nested=is_group_request)
                if isinstance(chunk, dict):
                    if not any(key in chunk for key in ("_passthrough_done", "_last_route_info")):
                        attempt_response_body = chunk
                    if chunk.get("usage"):
                        attempt_usage_body = chunk
                elif attempt_stream_summary is not None:
                    _append_stream_summary(attempt_stream_summary, chunk)
                if stream and not ttft_recorded and _has_first_token_content(chunk):
                    ttft_ms = _duration_ms(attempt_start)
                    if not is_test:  # 测试不改健康度/速度统计
                        ModelClientPool.record_channel_ttft(provider_name, username, public_model_id, ttft_ms)
                    route_info["ttft_ms"] = ttft_ms
                    ttft_recorded = True
                if attempt_client_response_body is not None and isinstance(chunk, str):
                    _append_stream_log_body(attempt_client_response_body, chunk)
                yield chunk
            if stream and accumulated_usage:
                _validate_stream_completion(accumulated_usage, stream_had_content)
            if upstream_headers:
                route_info["response_headers"] = dict(upstream_headers)
            if attempt_stream_summary is not None and attempt_usage_body is None:
                attempt_usage_body = _stream_summary_to_openai_response(model, attempt_stream_summary)
            route_info["status"] = "success"
            if not is_test:  # 测试不改健康度
                ModelClientPool.record_account_success(
                    provider_name,
                    username,
                    model,
                    session_id=session_id,
                    upstream_model_id=route_info.get("upstream_model_id"),
                    duration_ms=_duration_ms(attempt_start),
                )
            last_route_info = dict(route_info)
            attempt_logged = True
            finalize_usage_body = attempt_usage_body or (_stream_summary_to_openai_response(model, attempt_stream_summary) if attempt_stream_summary is not None else None)
            await _finalize_channel_attempt_log(
                parent_log_id=attempt_parent_log_id,
                request_id=request_id,
                route_info=route_info,
                model=model,
                messages=messages,
                stream=stream,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                client_request_path=client_request_path,
                client_request_body=client_request_body,
                attempt_start=attempt_start,
                success=True,
                status="ok",
                response_body=attempt_client_response_body or attempt_response_body or {},
                error="",
                usage=_usage(
                    finalize_usage_body,
                    {"messages": messages, "tools": attempt_kwargs.get("tools")},
                ) if finalize_usage_body else None,
            )
            yield {"_last_route_info": last_route_info}
            logger.info(f"[重试调度._chat_with_retry] <<渠道返回 model={model}, provider={provider_name}, completed successfully")
            return
        except NoAvailableAccountError:
            # acquisition 阶段失败：无可用账号，继续重试
            if retry_count < total_attempts - 1:
                continue
            raise
        except IncompleteStreamError as e:
            last_error = e
            error_text = str(e)
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, error_text)
                    ModelClientPool.record_account_failure(provider_name, username, error_text, session_id=session_id)
                route_info["status"] = "error"
                route_info["error"] = error_text
                route_info["error_code"] = e.code
                if route_info:
                    last_route_info = dict(route_info)
                attempt_logged = True
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=messages,
                    stream=stream,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=client_request_body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": error_text},
                    error=error_text,
                )
                if client is not None and not is_test:  # 测试失败不冻结/冷却
                    tried_accounts.append((provider_name, username))
                    pool = ModelClientPool.get_provider_pool(provider_name)
                    if pool:
                        pool.mark_account_exception(username, reason=error_text, error_code=getattr(e, "code", None), model_id=route_info.get("routed_model") or model)
            setattr(e, "_last_route_info", last_route_info)
            yield {"_last_route_info": last_route_info}
            continue
        except EmptyNonStreamResponseError as e:
            last_error = e
            error_text = str(e)
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, error_text)
                    ModelClientPool.record_account_failure(provider_name, username, error_text, session_id=session_id)
                route_info["status"] = "empty_non_stream"
                route_info["error"] = error_text
                route_info["error_code"] = e.code
                if route_info:
                    last_route_info = dict(route_info)
                attempt_logged = True
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=messages,
                    stream=stream,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=client_request_body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": error_text},
                    error=error_text,
                )
                if client is not None and not is_test:  # 测试失败不冻结、不打冷却
                    tried_accounts.append((provider_name, username))
                    pool = ModelClientPool.get_provider_pool(provider_name)
                    if pool:
                        pool.mark_account_exception(username, reason=error_text, error_code=getattr(e, "code", None), model_id=route_info.get("routed_model") or model)
            continue
        except HTTPException as e:
            last_error = e
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, str(e.detail))
                    ModelClientPool.record_account_failure(provider_name, username, str(e.detail), session_id=session_id)
                route_info["status"] = "error"
                route_info["error"] = str(e.detail)
                route_info["upstream_status"] = str(e.status_code)
                if route_info:
                    last_route_info = dict(route_info)
                attempt_logged = True
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=messages,
                    stream=stream,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=client_request_body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": e.detail},
                    error=str(e.detail),
                )
            else:
                last_route_info = {
                    "provider": None,
                    "account": None,
                    "requested_model": model,
                    "routed_model": model,
                    "retry": retry_count,
                    "status": "error",
                    "error": str(e.detail),
                            "upstream_status": str(e.status_code),
                }
            rate_codes = await config.Config.get_rate_limit_status_codes(provider_name) if provider_name else []
            is_rate_limit = e.status_code == 429 or e.status_code in rate_codes
            if _is_non_retryable_upstream_error(e) and not is_rate_limit:
                yield {"_last_route_info": last_route_info}
                logger.info(f"[重试调度._chat_with_retry] 上游返回不可重试请求错误，直接返回客户端，不冻结账号: provider={provider_name}, account={username}, status={e.status_code}, error={e.detail}")
                raise _attach_last_route(e, last_route_info)
            if e.status_code == 403 and config.Config.system_debug_enabled():
                logger.warning(
                    f"[重试调度._chat_with_retry] 上游 403: provider={provider_name}, account={username}, "
                    f"requested_model={model}, routed_model={route_info.get('routed_model')}, "
                    f"upstream_model={route_info.get('upstream_model_id')}, detail={e.detail}, "
                    f"headers={route_info.get('response_headers')}, body={route_info.get('router_response_body')}"
                )
            if client is not None and not is_test:  # 测试失败不冻结、不打冷却
                tried_accounts.append((provider_name, username))
                pool = ModelClientPool.get_provider_pool(provider_name)
                if pool:
                    kind = pool.handle_response_error(username, e.status_code, str(e.detail))
                    if kind:
                        logger.info(f"[重试调度._chat_with_retry] 账号 {username} 遇到 {e.status_code} ({kind})，切换账号重试 (attempt={retry_count + 1}/{total_attempts})")
            # 可恢复上游错误（限频/服务异常）触发重试；retry 耗尽后由循环外统一包装
            continue
        except Exception as e:
            last_error = e
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                error_text = str(e)
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, error_text)
                    ModelClientPool.record_account_failure(provider_name, username, error_text, session_id=session_id)
                route_info["status"] = "error"
                route_info["error"] = error_text
                if route_info:
                    last_route_info = dict(route_info)
                attempt_logged = True
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=messages,
                    stream=stream,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=client_request_body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": error_text},
                    error=error_text,
                )
                if client is not None:
                    tried_accounts.append((provider_name, username))
                    if not is_test:  # 测试失败不冻结、不打冷却
                        pool = ModelClientPool.get_provider_pool(provider_name)
                        if pool:
                            pool.mark_account_exception(username, reason=error_text, error_code=getattr(e, "code", None), model_id=route_info.get("routed_model") or model)
                logger.warning(f"[重试调度._chat_with_retry] 账号 {username} 遇到异常，切换账号重试 (attempt={retry_count + 1}/{total_attempts}): {error_text}")
                logger.warning(f"[重试调度._chat_with_retry] 异常堆栈:\n{traceback.format_exc()}")
            continue
        finally:
            if account_client is not None:
                if not attempt_logged and provider_name:
                    route_info.setdefault("provider", provider_name)
                    route_info.setdefault("account", username)
                    route_info.setdefault("requested_model", model)
                    route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                    route_info.setdefault("retry", retry_count)
                    route_info["status"] = "cancelled"
                    route_info["error"] = "request cancelled before upstream completed"
                    if route_info:
                        last_route_info = dict(route_info)
                    cancel_usage_body = _stream_summary_to_openai_response(model, attempt_stream_summary) if attempt_stream_summary is not None else None
                    await _finalize_channel_attempt_log(
                        parent_log_id=attempt_parent_log_id,
                        request_id=request_id,
                        route_info=route_info,
                        model=model,
                        messages=messages,
                        stream=stream,
                        api_key=api_key,
                        api_key_name=api_key_name,
                        request_headers=request_headers,
                        client_request_path=client_request_path,
                        client_request_body=client_request_body,
                        attempt_start=attempt_start,
                        success=False,
                        status="cancelled",
                        response_body=cancel_usage_body or {"error": route_info["error"]},
                        error=route_info["error"],
                        usage=_usage(cancel_usage_body, {"messages": messages}, estimate=False) if cancel_usage_body else None,
                    )
                await account_client.release()
                account_client = None
                client = None

    yield {"_last_route_info": last_route_info}
    # 重试耗尽：上游错误保留为限流包装；无可用账号返回服务不可用
    if last_error is not None:
        if isinstance(last_error, (EmptyNonStreamResponseError, IncompleteStreamError)):
            detail = _retryable_client_error_detail(last_error.code, max_retries)
            raise HTTPException(status_code=429, detail=detail)
        if isinstance(last_error, HTTPException):
            if _is_non_retryable_upstream_error(last_error):
                raise _attach_last_route(last_error, last_route_info)
            last_provider = _last_route_field(last_route_info, "provider")
            rate_codes = set(await config.Config.get_rate_limit_status_codes(last_provider)) | {429}
            is_rate_limit = last_error.status_code in rate_codes
            kind = "rate_limit" if is_rate_limit else "upstream_exception"
            detail = _retryable_client_error_detail(kind, max_retries, last_error.status_code)
            raise HTTPException(status_code=429, detail=detail)
        detail = _retryable_client_error_detail("retry_exhausted", max_retries)
        raise HTTPException(status_code=429, detail=detail)
    raise HTTPException(status_code=429, detail={"message": "所有账号均不可用", "retries": max_retries, "kind": "no_available_account"})


async def _chat_with_retry(model, messages, stream, api_key: str | None = None, api_key_name: str | None = None, chat_method: str = "chat", **kwargs):
    """主→备用组级联调度：当主模型组触达 NoAvailableAccountError（组内所有渠道账号都不可用）时，
    自动切换到该模型组配置的 ``backup_group`` 继续处理。备份链可级联（备份组也可以再配备份组）。

    单组内的账号级 429 重试由 ``_chat_with_retry_for_model`` 负责；本函数仅做组级别的回退编排，
    对调用方保持与原 ``_chat_with_retry`` 完全相同的 async-generator 接口。
    """
    primary_gen = _chat_with_retry_for_model(model, messages, stream, api_key=api_key, api_key_name=api_key_name, chat_method=chat_method, **kwargs)
    fallback_from = model
    last_exc: NoAvailableAccountError | None = None
    try:
        async for chunk in primary_gen:
            yield chunk
        return
    except NoAvailableAccountError as exc:
        last_exc = exc
    finally:
        try:
            await primary_gen.aclose()
        except Exception:
            pass

    # 主组组级耗尽：尝试备份链
    chain = await config.Config.list_model_group_backup_chain(model)
    backups = chain[1:] if chain else []  # chain[0] 即主组本身
    for backup_model in backups:
        logger.info(f"[备份组回退] 主组 '{fallback_from}' 全部不可用，切换到备份组 '{backup_model}'")
        backup_gen = _chat_with_retry_for_model(backup_model, messages, stream, api_key=api_key, api_key_name=api_key_name, chat_method=chat_method, **kwargs)
        try:
            async for chunk in backup_gen:
                yield chunk
            return  # 备份组成功完成
        except NoAvailableAccountError as exc:
            last_exc = exc
            fallback_from = backup_model
            continue  # 当前备份组也耗尽，尝试下一个
        finally:
            try:
                await backup_gen.aclose()
            except Exception:
                pass

    # 链全部耗尽，抛最后一次的不可用错误（上层会按 NoAvailableAccountError 处理）
    if last_exc is not None:
        raise last_exc
    raise HTTPException(status_code=429, detail={"message": "所有模型组（含备份组）均不可用"})


@app.post("/v1/responses")
@app.post("/responses")
async def responses_api(request: Request, authorization: Optional[str] = Header(None)):
    """OpenAI Responses API 兼容接口"""
    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)

    body = await request.json()
    body, client_type = await _prepare_client_request_body(body, api_key, request_headers, request.url.path, "responses")

    # 安全扫描
    if config.Config.security_enabled():
        from security import scan_request, ScanRequest
        scan_req = ScanRequest.from_body(body, api_key=api_key)
        scan_result = await scan_request(scan_req)
        if scan_result.has_tags:
            security_request_id = _new_request_id()
            api_key_name_preview = await _api_key_name(api_key)
            await _record_security_block(
                scan_result=scan_result, request_id=security_request_id,
                api_key=api_key, api_key_name=api_key_name_preview,
                endpoint=request.url.path, body=body, client_type=client_type,
                request_headers=request_headers, source_ip=_client_ip(request),
            )
        if scan_result.blocked:
            raise HTTPException(status_code=400, detail=_openai_error(scan_result.block_reason, "security_error"))

    # 凭据遮蔽
    if config.Config.security_masking_enabled():
        from security import mask_credentials
        mask_result = mask_credentials(body)
        body = mask_result.masked_body

    # 统一入口：校验 + kwargs 组装 + 父日志 + 建生成器（惰性）。白/黑名单由端点层显式提取。
    provider_whitelist, provider_blacklist = await config.Config.get_api_key_provider_filter(api_key)
    api_key_name = await _api_key_name(api_key)
    dispatch = await dispatch_entry(
        endpoint=request.url.path,
        body=body,
        headers=request.headers,
        api_key=api_key,
        api_key_name=api_key_name,
        provider_whitelist=provider_whitelist,
        provider_blacklist=provider_blacklist,
        request_protocol="responses",
        chat_method="chat_responses",
        client_type=client_type,
    )
    model = dispatch["model"]
    stream = dispatch["stream"]
    start_time = dispatch["start_time"]
    parent_log_id = dispatch["parent_log_id"]
    responses_stream = dispatch["generator"]
    try:
        await _acquire_api_key_limit(request, api_key)
    except HTTPException as e:
        # 父日志已建：标记限流失败，避免遗留 "requesting" 孤儿记录
        if parent_log_id:
            await _update_request_log(parent_log_id, {
                "success": False,
                "status": "error",
                "error": str(e.detail),
                "duration_ms": _duration_ms(start_time),
            })
        raise

    if stream:
        response_headers = _stream_response_headers()
        try:
            first_chunk = await _prime_stream_before_response(responses_stream)
        except NoAvailableAccountError:
            if parent_log_id:
                await _update_request_log(parent_log_id, {
                    "success": False,
                    "status": "no_account",
                    "error": "NoAvailableAccountError",
                    "duration_ms": _duration_ms(start_time),
                })
            await _release_api_key_limit(request)
            raise
        except Exception as e:
            if parent_log_id:
                await _update_request_log(parent_log_id, {
                    "success": False,
                    "status": "error",
                    "error": str(e),
                    "duration_ms": _duration_ms(start_time),
                })
            await _release_api_key_limit(request)
            raise
        primed_stream = _prepend_stream_chunk(first_chunk, responses_stream)
        last_route_info = {}
        status = "ok"
        error = ""
        captured_usage: dict | None = None
        captured_response_id: str | None = None
        response_log_body = _new_stream_log_body()

        async def responses_stream_with_logging():
            nonlocal status, error, last_route_info, captured_usage, captured_response_id
            try:
                async for chunk in primed_stream:
                    if isinstance(chunk, dict):
                        if "_last_route_info" in chunk:
                            last_route_info = chunk.get("_last_route_info") or last_route_info
                            continue
                        if chunk.get("_passthrough_done"):
                            if chunk.get("usage"):
                                captured_usage = chunk["usage"]
                            if chunk.get("response_id"):
                                captured_response_id = chunk["response_id"]
                            continue
                        continue
                    _append_stream_log_body(response_log_body, chunk)
                    yield chunk
            except asyncio.CancelledError:
                status = "cancelled"
                error = "client disconnected"
                last_route_info = getattr(primed_stream, "_last_route_info", last_route_info) or last_route_info
                raise
            except Exception as e:
                status = "error"
                error = str(e)
                raise
            finally:
                captured_normalized = normalize_usage(captured_usage or {})
                usage_holder = {"usage": captured_usage or {}}
                if captured_normalized["completion_tokens"] <= 0:
                    usage_holder = response_log_body
                usage_for_stats = _usage(usage_holder, body)
                if status == "ok":
                    await _record_api_key_usage(api_key, usage_for_stats)
                    if api_key:
                        update_token_stats(
                            api_key,
                            usage_for_stats.get("prompt_tokens", 0),
                            usage_for_stats.get("completion_tokens", 0),
                            usage_for_stats.get("cached_tokens", 0),
                            usage_for_stats.get("cache_creation_tokens", 0),
                            usage_for_stats.get("total_tokens", 0),
                        )
                        routed_model = _last_route_field(last_route_info, "routed_model", model)
                        await ModelClientPool.record_token_usage(
                            routed_model,
                            _last_route_field(last_route_info, "provider"),
                            _last_route_field(last_route_info, "account"),
                            usage_for_stats.get("total_tokens", 0),
                        )
                        _add_recent_log(
                            api_key,
                            model,
                            "/v1/responses",
                            "ok",
                            usage_for_stats.get("prompt_tokens", 0),
                            usage_for_stats.get("completion_tokens", 0),
                            usage_for_stats.get("cached_tokens", 0),
                            usage_for_stats.get("cache_creation_tokens", 0),
                            usage_for_stats.get("total_tokens", 0),
                        )
                elif api_key:
                    _add_recent_log(api_key, model, "/v1/responses", status, duration_ms=_duration_ms(start_time), error=error)
                if parent_log_id:
                    await _update_request_log(parent_log_id, {
                        "success": status == "ok",
                        "status": "ok" if status == "ok" else status,
                        "actual_model": _last_route_field(last_route_info, "routed_model", model),
                        "upstream_returned_model": _last_route_field(last_route_info, "upstream_returned_model", ""),
                        "duration_ms": _duration_ms(start_time),
                        "first_token_ms": _last_route_field(last_route_info, "ttft_ms"),
                        "response_body": {"stream": True, "response_id": captured_response_id},
                        "response_headers": _last_route_field(last_route_info, "response_headers"),
                        "upstream_status": _last_route_field(last_route_info, "upstream_status"),
                        "router_request_body": _last_route_field(last_route_info, "router_request_body"),
                        "router_request_headers": _last_route_field(last_route_info, "router_request_headers"),
                        "router_request_path": _last_route_field(last_route_info, "router_request_path"),
                        "router_response_body": _last_route_field(last_route_info, "router_response_body"),
                        "error": error,
                        **usage_for_stats,
                    })
                await _release_api_key_limit(request)

        return StreamingResponse(responses_stream_with_logging(), media_type="text/event-stream", headers=response_headers)

    try:
        result = await _collect_non_stream_result(responses_stream)
    except NoAvailableAccountError:
        if parent_log_id:
            await _update_request_log(parent_log_id, {
                "success": False,
                "status": "no_account",
                "error": "NoAvailableAccountError",
                "duration_ms": _duration_ms(start_time),
            })
        await _release_api_key_limit(request)
        raise
    except Exception as e:
        if parent_log_id:
            await _update_request_log(parent_log_id, {
                "success": False,
                "status": "error",
                "error": str(e),
                "duration_ms": _duration_ms(start_time),
            })
        await _release_api_key_limit(request)
        raise

    last_route_info = result.pop("_last_route_info", {}) if isinstance(result, dict) else {}
    result.pop("_first_token_ms", None) if isinstance(result, dict) else None
    if isinstance(result, dict) and result.get("_passthrough_responses"):
        responses_result = result.get("body") or {}
        usage_holder = dict(responses_result) if isinstance(responses_result, dict) else {}
        usage_holder["usage"] = result.get("usage") or {}
    else:
        responses_result = openai_to_responses_response(result, model)
        usage_holder = responses_result

    usage_for_stats = _usage(usage_holder, body)
    await _record_api_key_usage(api_key, usage_for_stats)
    if api_key:
        update_token_stats(
            api_key,
            usage_for_stats.get("prompt_tokens", 0),
            usage_for_stats.get("completion_tokens", 0),
            usage_for_stats.get("cached_tokens", 0),
            usage_for_stats.get("cache_creation_tokens", 0),
        )
        routed_model = _last_route_field(last_route_info, "routed_model", model)
        await ModelClientPool.record_token_usage(
            routed_model,
            _last_route_field(last_route_info, "provider"),
            _last_route_field(last_route_info, "account"),
            usage_for_stats.get("total_tokens", 0),
        )
        _add_recent_log(
            api_key,
            model,
            "/v1/responses",
            "ok",
            usage_for_stats.get("prompt_tokens", 0),
            usage_for_stats.get("completion_tokens", 0),
            usage_for_stats.get("cached_tokens", 0),
            usage_for_stats.get("cache_creation_tokens", 0),
            usage_for_stats.get("total_tokens", 0),
        )
    if parent_log_id:
        await _update_request_log(parent_log_id, {
            "success": True,
            "status": "ok",
            "actual_model": _last_route_field(last_route_info, "routed_model", model),
            "upstream_returned_model": _last_route_field(last_route_info, "upstream_returned_model", ""),
            "duration_ms": _duration_ms(start_time),
            "first_token_ms": _last_route_field(last_route_info, "ttft_ms"),
            "response_body": usage_holder,
            "response_headers": _last_route_field(last_route_info, "response_headers"),
            "upstream_status": _last_route_field(last_route_info, "upstream_status"),
            "router_request_body": _last_route_field(last_route_info, "router_request_body"),
            "router_request_headers": _last_route_field(last_route_info, "router_request_headers"),
            "router_request_path": _last_route_field(last_route_info, "router_request_path"),
            "router_response_body": _last_route_field(last_route_info, "router_response_body"),
            **usage_for_stats,
        })

    await _release_api_key_limit(request)
    return JSONResponse(responses_result)


@app.post("/v1/messages")
@app.post("/messages")
async def anthropic_messages(request: Request, authorization: Optional[str] = Header(None)):
    """Anthropic Messages API 兼容接口"""

    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)

    body = await request.json()
    body, client_type = await _prepare_client_request_body(body, api_key, request_headers, request.url.path, "anthropic")

    # 安全扫描
    if config.Config.security_enabled():
        from security import scan_request, ScanRequest
        scan_req = ScanRequest.from_body(body, api_key=api_key)
        scan_result = await scan_request(scan_req)
        if scan_result.has_tags:
            security_request_id = _new_request_id()
            api_key_name_preview = await _api_key_name(api_key)
            await _record_security_block(
                scan_result=scan_result, request_id=security_request_id,
                api_key=api_key, api_key_name=api_key_name_preview,
                endpoint=request.url.path, body=body, client_type=client_type,
                request_headers=request_headers, source_ip=_client_ip(request),
            )
        if scan_result.blocked:
            raise HTTPException(status_code=400, detail=_openai_error(scan_result.block_reason, "security_error"))

    # 凭据遮蔽
    if config.Config.security_masking_enabled():
        from security import mask_credentials
        mask_result = mask_credentials(body)
        body = mask_result.masked_body

    # 客户端原始请求统计
    client_messages = body.get("messages", [])
    client_system = body.get("system", "")
    client_tools = body.get("tools", [])
    client_msg_count = len(client_messages)
    client_system_len = len(client_system) if isinstance(client_system, str) else sum(len(b.get("text", "")) for b in client_system if isinstance(b, dict) and b.get("type") == "text")
    logger.info(f"[API.anthropic_messages] <<客户端请求>> model={body.get('model')}, stream={body.get('stream', False)}, "
                f"client_msg_count={client_msg_count}, client_system_len={client_system_len}, "
                f"client_tools_count={len(client_tools)}, max_tokens={body.get('max_tokens')}")

    # 统一入口：校验 + Anthropic→OpenAI 转换 + kwargs 组装 + 建生成器（惰性）。
    # chat_method=chat_anthropic：BaseProvider.chat_anthropic 决定同协议直通或跨协议转换；
    # 转换后的 openai messages 仅在跨协议路径被使用，同协议路径读取 kwargs._raw_anthropic_body。
    provider_whitelist, provider_blacklist = await config.Config.get_api_key_provider_filter(api_key)
    api_key_name = await _api_key_name(api_key)
    dispatch = await dispatch_entry(
        endpoint=request.url.path,
        body=body,
        headers=request.headers,
        api_key=api_key,
        api_key_name=api_key_name,
        provider_whitelist=provider_whitelist,
        provider_blacklist=provider_blacklist,
        request_protocol="anthropic",
        chat_method="chat_anthropic",
        client_type=client_type,
    )
    await _acquire_api_key_limit(request, api_key)

    model = dispatch["model"]
    stream = dispatch["stream"]
    start_time = dispatch["start_time"]
    anthropic_stream = dispatch["generator"]

    # 转换后的实际请求统计
    dispatched_kwargs = dispatch["kwargs"]
    logger.info(f"[API.anthropic_messages] <<转换后请求>> model={model}, stream={stream}, "
                f"actual_msg_count={len(dispatch['messages'])} (客户端={client_msg_count}), "
                f"actual_tools_count={len(dispatched_kwargs.get('tools') or [])}, "
                f"reasoning_effort={dispatched_kwargs.get('reasoning_effort')}, thinking={dispatched_kwargs.get('thinking')}, max_tokens={dispatched_kwargs.get('max_tokens')}")

    if stream:
        response_headers = _stream_response_headers()
        try:
            first_chunk = await _prime_stream_before_response(anthropic_stream)
        except Exception:
            await _release_api_key_limit(request)
            raise
        primed_stream = _prepend_stream_chunk(first_chunk, anthropic_stream)
        last_route_info = {}
        status = "ok"
        error = ""
        captured_usage: dict | None = None
        captured_message_id: str | None = None
        anthropic_log_body = _new_stream_log_body()

        async def anthropic_stream_with_error():
            nonlocal status, error, last_route_info, captured_usage, captured_message_id
            chunk_count = 0
            try:
                async for chunk in primed_stream:
                    if isinstance(chunk, dict):
                        if "_last_route_info" in chunk:
                            last_route_info = chunk.get("_last_route_info") or last_route_info
                            continue
                        if chunk.get("_passthrough_done"):
                            if chunk.get("usage"):
                                captured_usage = chunk["usage"]
                            if chunk.get("message_id"):
                                captured_message_id = chunk["message_id"]
                            continue
                        # 其他 dict（如 TTFT 信号空字典）忽略
                        continue
                    chunk_count += 1
                    _append_stream_log_body(anthropic_log_body, chunk)
                    yield chunk
                logger.info(f"[anthropic_stream] passthrough completed, total_chunks={chunk_count}, usage={captured_usage}, message_id={captured_message_id}")
            except asyncio.CancelledError:
                status = "cancelled"
                error = "client disconnected"
                last_route_info = getattr(primed_stream, "_last_route_info", last_route_info) or last_route_info
                raise
            except Exception as e:
                status = "error"
                error = str(e)
                logger.error(f"[anthropic_stream] error after {chunk_count} chunks: {type(e).__name__}: {e}")
                logger.exception(e)
                from message_utils import make_anthropic_sse_event
                normalized_error_message = normalize_upstream_error_message(str(e))
                error_event = make_anthropic_sse_event("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": normalized_error_message}
                })
                yield error_event
            finally:
                captured_normalized = normalize_usage(captured_usage or {})
                usage_holder = {"usage": captured_usage or {}}
                if captured_normalized["completion_tokens"] <= 0:
                    usage_holder = anthropic_log_body
                usage_for_stats = _usage(usage_holder, body)
                if status == "ok":
                    await _record_api_key_usage(api_key, usage_for_stats)
                    if api_key:
                        update_token_stats(
                            api_key,
                            usage_for_stats.get("prompt_tokens", 0),
                            usage_for_stats.get("completion_tokens", 0),
                            usage_for_stats.get("cached_tokens", 0),
                            usage_for_stats.get("cache_creation_tokens", 0),
                            usage_for_stats.get("total_tokens", 0),
                        )
                        routed_model = _last_route_field(last_route_info, "routed_model", model)
                        await ModelClientPool.record_token_usage(
                            routed_model,
                            _last_route_field(last_route_info, "provider"),
                            _last_route_field(last_route_info, "account"),
                            usage_for_stats.get("total_tokens", 0),
                        )
                        _add_recent_log(
                            api_key,
                            model,
                            "/v1/messages",
                            "ok",
                            usage_for_stats.get("prompt_tokens", 0),
                            usage_for_stats.get("completion_tokens", 0),
                            usage_for_stats.get("cached_tokens", 0),
                            usage_for_stats.get("cache_creation_tokens", 0),
                            usage_for_stats.get("total_tokens", 0),
                        )
                elif api_key:
                    _add_recent_log(api_key, model, "/v1/messages", status, duration_ms=_duration_ms(start_time), error=error)
                await _release_api_key_limit(request)

        return StreamingResponse(
            anthropic_stream_with_error(),
            media_type="text/event-stream",
            headers=response_headers,
        )

    try:
        result = await _collect_non_stream_result(anthropic_stream)
    except NoAvailableAccountError:
        await _release_api_key_limit(request)
        raise
    except Exception:
        await _release_api_key_limit(request)
        raise
    last_route_info = result.pop("_last_route_info", {}) if isinstance(result, dict) else {}
    result.pop("_first_token_ms", None) if isinstance(result, dict) else None

    # chat_anthropic 非流式返回 {"_passthrough_anthropic": True, "body": ..., "usage": ..., "message_id": ...}
    if isinstance(result, dict) and result.get("_passthrough_anthropic"):
        anthropic_result = result.get("body") or {}
        usage_holder = dict(anthropic_result) if isinstance(anthropic_result, dict) else {}
        usage_holder["usage"] = result.get("usage") or {}
    else:
        # 兜底：未识别格式时按 openai 响应处理
        anthropic_result = openai_to_anthropic_response(result, model)
        usage_holder = anthropic_result
    usage_for_stats = _usage(usage_holder, body)
    await _record_api_key_usage(api_key, usage_for_stats)
    if api_key:
        update_token_stats(
            api_key,
            usage_for_stats.get("prompt_tokens", 0),
            usage_for_stats.get("completion_tokens", 0),
            usage_for_stats.get("cached_tokens", 0),
            usage_for_stats.get("cache_creation_tokens", 0),
            usage_for_stats.get("total_tokens", 0)
        )
        routed_model = _last_route_field(last_route_info, "routed_model", model)
        await ModelClientPool.record_token_usage(
            routed_model,
            _last_route_field(last_route_info, "provider"),
            _last_route_field(last_route_info, "account"),
            usage_for_stats.get("total_tokens", 0)
        )
        _add_recent_log(api_key, model, "/v1/messages", "ok",
                        usage_for_stats.get("prompt_tokens", 0),
                        usage_for_stats.get("completion_tokens", 0),
                        usage_for_stats.get("cached_tokens", 0),
                        usage_for_stats.get("cache_creation_tokens", 0),
                        usage_for_stats.get("total_tokens", 0))
    await _release_api_key_limit(request)
    return JSONResponse(anthropic_result)


@app.get("/v1/dashboard/billing/usage")
@app.get("/dashboard/billing/usage")
async def billing_usage(authorization: Optional[str] = Header(None)):
    """获取 billing 用量信息"""
    # 提取 API Key
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    # 如果没有有效 API Key，返回空统计
    if not api_key or not await config.Config.get_api_key_config(api_key):
        api_key = "anonymous"

    stats = await PostgresClient.billing_usage(api_key)

    return {
        "object": "billing_usage",
        "total_tokens": stats["total_tokens"],
        "prompt_tokens": stats["prompt_tokens"],
        "completion_tokens": stats["completion_tokens"],
        "requests": stats["requests"],
        "timestamp": int(time.time())
    }


@app.post("/v1/token/count")
@app.post("/token/count")
async def token_count(request: Request, authorization: Optional[str] = Header(None)):
    """计算 token 数量（估算）"""
    body = await request.json()

    # 提取 API Key
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    messages = body.get("messages", [])
    model = body.get("model", "unknown")

    # 简单估算：中文约 1.5 字符/token，英文约 4 字符/token
    # 这里使用一个简单的估算公式
    total_chars = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            total_chars += len(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    total_chars += len(item.get("text", ""))

    # 估算 token 数量 (混合中英文，使用约 2 字符/token 的估算)
    estimated_tokens = total_chars // 2

    return {
        "object": "token_count",
        "model": model,
        "estimated_tokens": estimated_tokens,
        "message_count": len(messages),
        "timestamp": int(time.time())
    }


async def _model_output_modalities(model: str) -> list[str]:
    model_info = ModelClientPool.get_model_info(model) or {}
    modalities = model_info.get("output_modalities")
    if not modalities:
        metadata, _ = await model_metadata.get_model_metadata(model)
        modalities = metadata.get("output_modalities")
    if isinstance(modalities, str):
        modalities = [modalities]
    if not isinstance(modalities, list):
        return ["text"]
    return [str(item).lower() for item in modalities if item]


def _media_generation_kwargs(body: dict, kind: str) -> dict:
    keys = ["size", "n", "response_format", "user"]
    if kind == "image":
        keys.extend(["quality", "style", "input_image", "input_image_mime_type", "image"])
    else:
        keys.extend(["duration", "seconds", "fps", "resolution", "quality", "image", "input_image", "input_image_mime_type"])
    kwargs = {key: body[key] for key in keys if body.get(key) is not None}
    extra_body = body.get("extra_body")
    if isinstance(extra_body, dict):
        kwargs.update(extra_body)
    if kind == "image":
        kwargs.setdefault("size", "1024x1024")
        kwargs.setdefault("quality", "standard")
        kwargs.setdefault("n", 1)
        kwargs.setdefault("response_format", "url")
    else:
        kwargs.setdefault("size", "1280x720")
        kwargs.setdefault("seconds", body.get("seconds") or body.get("duration") or 8)
        kwargs.setdefault("n", 1)
        kwargs.setdefault("response_format", "url")
    return kwargs


def _tts_generation_kwargs(body: dict) -> dict:
    keys = ["voice", "response_format", "speed", "instructions", "user"]
    kwargs = {key: body[key] for key in keys if body.get(key) is not None}
    extra_body = body.get("extra_body")
    if isinstance(extra_body, dict):
        kwargs.update(extra_body)
    kwargs.setdefault("voice", "alloy")
    kwargs.setdefault("response_format", "mp3")
    kwargs.setdefault("speed", 1.0)
    return kwargs


def _audio_content_type(response_format: str | None) -> str:
    mapping = {
        "mp3": "audio/mpeg",
        "opus": "audio/opus",
        "aac": "audio/aac",
        "flac": "audio/flac",
        "wav": "audio/wav",
        "pcm": "audio/pcm",
    }
    return mapping.get((response_format or "").lower(), "audio/mpeg")


def _tts_result_response(result, response_format: str | None = None) -> Response | JSONResponse:
    if isinstance(result, (bytes, bytearray)):
        return Response(content=result, media_type=_audio_content_type(response_format))
    if isinstance(result, dict):
        audio = result.get("audio")
        if isinstance(audio, str):
            try:
                audio_bytes = base64.b64decode(audio)
            except Exception:
                return JSONResponse(result)
            ct = result.get("content_type") or _audio_content_type(response_format)
            return Response(content=audio_bytes, media_type=ct)
        return JSONResponse(result)
    return JSONResponse({"created": int(time.time()), "data": [{"url": result}]})



async def _media_generation_with_retry(
    *,
    kind: str,
    model: str,
    prompt: str,
    body: dict,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    client_request_path: str,
    client_type: str,
    provider_whitelist: set[str] | None = None,
    provider_blacklist: set[str] | None = None,
    account_whitelist: set[str] | None = None,
    is_test: bool = False,
) -> dict:
    operation = "image_generation" if kind == "image" else "video_generation"
    method_name = "generate_image" if kind == "image" else "generate_video"
    route = None
    provider_whitelist = provider_whitelist or set()
    provider_blacklist = provider_blacklist or set()
    model_providers = ModelClientPool.get_model_providers(model)
    retry_provider = model_providers[0] if model_providers else model
    max_retries = max(0, config.Config.get_provider_retry_count(retry_provider))
    total_attempts = 1 if is_test else max_retries + 1  # 测试模式不重试
    tried_accounts = []
    last_error = None
    request_id = _new_request_id()
    first_attempt_log_id = None
    first_attempt_log_task = None
    media_kwargs = _media_generation_kwargs(body, kind)
    session_id = _extract_client_session_context(request_headers).get("session_id")

    for retry_count in range(total_attempts):
        provider_name = None
        username = None
        account_client = None
        route_info = {}
        if first_attempt_log_id is None and first_attempt_log_task is not None:
            try:
                first_attempt_log_id = await first_attempt_log_task
            except Exception as e:
                logger.warning(f"等待首个媒体请求日志写入失败: {e}")
            first_attempt_log_task = None
        attempt_parent_log_id = first_attempt_log_id
        attempt_start = time.time()
        try:
            client, provider_name, account_client = await ModelClientPool.acquire_client_with_provider(
                model,
                tried_accounts,
                None,
                route,
                api_key,
                operation=operation,
                session_id=session_id,
                provider_whitelist=provider_whitelist,
                provider_blacklist=provider_blacklist,
                account_whitelist=account_whitelist,
                is_test=is_test,
            )
            username = getattr(client, "username", None)
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info["client_type"] = client_type
            route_info["retry"] = retry_count
            public_model_id = route_info.get("routed_model") or model
            upstream_model_id = route_info.get("upstream_model_id") or ModelClientPool.resolve_upstream_id(provider_name, public_model_id)
            route_info["public_model_id"] = public_model_id
            route_info["upstream_model_id"] = upstream_model_id

            def response_headers_callback(headers):
                sanitized = _sanitize_headers(headers)
                status = sanitized.get(":status") or (headers or {}).get(":status")
                if status:
                    route_info["upstream_status"] = str(status)
                route_info["response_headers"] = sanitized

            def router_request_headers_callback(headers):
                route_info["router_request_headers"] = _sanitize_headers(headers)

            def router_request_body_callback(payload):
                route_info["router_request_body"] = payload

            def router_request_path_callback(path):
                route_info["router_request_path"] = path

            def router_response_body_callback(payload):
                _append_limited_router_response(route_info, payload)

            attempt_kwargs = dict(media_kwargs)
            attempt_kwargs["response_headers_callback"] = response_headers_callback
            attempt_kwargs["router_request_headers_callback"] = router_request_headers_callback
            attempt_kwargs["router_request_body_callback"] = router_request_body_callback
            attempt_kwargs["router_request_path_callback"] = router_request_path_callback
            attempt_kwargs["router_response_body_callback"] = router_response_body_callback
            attempt_kwargs["client_type"] = client_type

            pending_log = _build_channel_attempt_log(
                parent_log_id=attempt_parent_log_id,
                request_id=request_id,
                route_info=route_info,
                model=model,
                messages=[],
                stream=False,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                start_time=attempt_start,
                duration_ms=0,
                success=False,
                status="requesting",
                response_body=None,
                error="",
                client_request_path=client_request_path,
                client_request_body=body,
            )
            route_info["log_id_task"] = _schedule_log_request(pending_log)
            if first_attempt_log_id is None and first_attempt_log_task is None:
                first_attempt_log_task = route_info["log_id_task"]

            result = await getattr(client, method_name)(upstream_model_id, prompt, **attempt_kwargs)
            if not isinstance(result, dict):
                result = {"created": int(time.time()), "data": [{"url": result}]}
            route_info["status"] = "success"
            if not is_test:  # 测试不改健康度
                ModelClientPool.record_account_success(provider_name, username, model, session_id=session_id)
            await _finalize_channel_attempt_log(
                parent_log_id=attempt_parent_log_id,
                request_id=request_id,
                route_info=route_info,
                model=model,
                messages=[],
                stream=False,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                client_request_path=client_request_path,
                client_request_body=body,
                attempt_start=attempt_start,
                success=True,
                status="ok",
                response_body=result,
                error="",
                usage=_zero_usage(),
            )
            return result
        except HTTPException as e:
            last_error = e
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                route_info["status"] = "error"
                route_info["error"] = str(e.detail)
                route_info["upstream_status"] = str(e.status_code)
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, str(e.detail))
                    ModelClientPool.record_account_failure(provider_name, username, str(e.detail), session_id=session_id)
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=[],
                    stream=False,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": e.detail},
                    error=str(e.detail),
                )
            rate_codes = await config.Config.get_rate_limit_status_codes(provider_name) if provider_name else []
            retryable = e.status_code == 429 or e.status_code in rate_codes or e.status_code >= 500
            if not retryable:
                raise e
            if not is_test and provider_name and username:  # 测试失败不打冷却
                tried_accounts.append((provider_name, username))
                pool = ModelClientPool.get_provider_pool(provider_name)
                if pool:
                    pool.handle_response_error(username, e.status_code, str(e.detail))
            continue
        except Exception as e:
            last_error = e
            if provider_name:
                error_text = str(e)
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                route_info["status"] = "error"
                route_info["error"] = error_text
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, error_text)
                    ModelClientPool.record_account_failure(provider_name, username, error_text, session_id=session_id)
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=[],
                    stream=False,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": error_text},
                    error=error_text,
                )
                if not is_test:  # 测试失败不打冷却
                    tried_accounts.append((provider_name, username))
                    pool = ModelClientPool.get_provider_pool(provider_name)
                    if pool:
                        pool.mark_account_exception(username, reason=error_text, error_code=getattr(e, "code", None), model_id=route_info.get("routed_model") or model)
            continue
        finally:
            if account_client is not None:
                await account_client.release()

    if isinstance(last_error, HTTPException):
        if _is_non_retryable_upstream_error(last_error):
            raise last_error
        last_provider = _last_route_field(last_route_info, "provider")
        rate_codes = set(await config.Config.get_rate_limit_status_codes(last_provider)) | {429}
        is_rate_limit = last_error.status_code in rate_codes
        kind = "rate_limit" if is_rate_limit else "upstream_exception"
        detail = _retryable_client_error_detail(kind, max_retries, last_error.status_code)
        raise HTTPException(status_code=_retryable_client_status(is_rate_limit, last_error.status_code), detail=detail)
    if last_error is not None:
        detail = _retryable_client_error_detail("retry_exhausted", max_retries)
        raise HTTPException(status_code=429, detail=detail)
    raise HTTPException(status_code=503, detail="所有账号均不可用")


async def _tts_generation_with_retry(
    *,
    model: str,
    text: str,
    body: dict,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    client_request_path: str,
    client_type: str,
    provider_whitelist: set[str] | None = None,
    provider_blacklist: set[str] | None = None,
    account_whitelist: set[str] | None = None,
    is_test: bool = False,
) -> dict | bytes:
    operation = "tts_generation"
    route = None
    provider_whitelist = provider_whitelist or set()
    provider_blacklist = provider_blacklist or set()
    model_providers = ModelClientPool.get_model_providers(model)
    retry_provider = model_providers[0] if model_providers else model
    max_retries = max(0, config.Config.get_provider_retry_count(retry_provider))
    total_attempts = 1 if is_test else max_retries + 1  # 测试模式不重试
    tried_accounts = []
    last_error = None
    request_id = _new_request_id()
    first_attempt_log_id = None
    first_attempt_log_task = None
    tts_kwargs = _tts_generation_kwargs(body)
    session_id = _extract_client_session_context(request_headers).get("session_id")

    for retry_count in range(total_attempts):
        provider_name = None
        username = None
        account_client = None
        route_info = {}
        if first_attempt_log_id is None and first_attempt_log_task is not None:
            try:
                first_attempt_log_id = await first_attempt_log_task
            except Exception as e:
                logger.warning(f"等待首个 TTS 请求日志写入失败: {e}")
            first_attempt_log_task = None
        attempt_parent_log_id = first_attempt_log_id
        attempt_start = time.time()
        try:
            client, provider_name, account_client = await ModelClientPool.acquire_client_with_provider(
                model,
                tried_accounts,
                None,
                route,
                api_key,
                operation=operation,
                session_id=session_id,
                provider_whitelist=provider_whitelist,
                provider_blacklist=provider_blacklist,
                account_whitelist=account_whitelist,
                is_test=is_test,
            )
            username = getattr(client, "username", None)
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info["client_type"] = client_type
            route_info["retry"] = retry_count
            public_model_id = route_info.get("routed_model") or model
            upstream_model_id = route_info.get("upstream_model_id") or ModelClientPool.resolve_upstream_id(provider_name, public_model_id)
            route_info["public_model_id"] = public_model_id
            route_info["upstream_model_id"] = upstream_model_id

            def response_headers_callback(headers):
                sanitized = _sanitize_headers(headers)
                status = sanitized.get(":status") or (headers or {}).get(":status")
                if status:
                    route_info["upstream_status"] = str(status)
                route_info["response_headers"] = sanitized

            def router_request_headers_callback(headers):
                route_info["router_request_headers"] = _sanitize_headers(headers)

            def router_request_body_callback(payload):
                route_info["router_request_body"] = payload

            def router_request_path_callback(path):
                route_info["router_request_path"] = path

            def router_response_body_callback(payload):
                _append_limited_router_response(route_info, payload)

            attempt_kwargs = dict(tts_kwargs)
            attempt_kwargs["response_headers_callback"] = response_headers_callback
            attempt_kwargs["router_request_headers_callback"] = router_request_headers_callback
            attempt_kwargs["router_request_body_callback"] = router_request_body_callback
            attempt_kwargs["router_request_path_callback"] = router_request_path_callback
            attempt_kwargs["router_response_body_callback"] = router_response_body_callback
            attempt_kwargs["client_type"] = client_type

            pending_log = _build_channel_attempt_log(
                parent_log_id=attempt_parent_log_id,
                request_id=request_id,
                route_info=route_info,
                model=model,
                messages=[],
                stream=False,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                start_time=attempt_start,
                duration_ms=0,
                success=False,
                status="requesting",
                response_body=None,
                error="",
                client_request_path=client_request_path,
                client_request_body=body,
            )
            route_info["log_id_task"] = _schedule_log_request(pending_log)
            if first_attempt_log_id is None and first_attempt_log_task is None:
                first_attempt_log_task = route_info["log_id_task"]

            result = await client.generate_speech(upstream_model_id, text, **attempt_kwargs)
            if not isinstance(result, (dict, bytes, bytearray)):
                result = {"created": int(time.time()), "data": [{"url": result}]}
            route_info["status"] = "success"
            if not is_test:  # 测试不改健康度
                ModelClientPool.record_account_success(provider_name, username, model, session_id=session_id)
            await _finalize_channel_attempt_log(
                parent_log_id=attempt_parent_log_id,
                request_id=request_id,
                route_info=route_info,
                model=model,
                messages=[],
                stream=False,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                client_request_path=client_request_path,
                client_request_body=body,
                attempt_start=attempt_start,
                success=True,
                status="ok",
                response_body=result if isinstance(result, dict) else {"audio": "bytes"},
                error="",
                usage=_zero_usage(),
            )
            return result
        except HTTPException as e:
            last_error = e
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                route_info["status"] = "error"
                route_info["error"] = str(e.detail)
                route_info["upstream_status"] = str(e.status_code)
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, str(e.detail))
                    ModelClientPool.record_account_failure(provider_name, username, str(e.detail), session_id=session_id)
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=[],
                    stream=False,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": e.detail},
                    error=str(e.detail),
                )
            rate_codes = await config.Config.get_rate_limit_status_codes(provider_name) if provider_name else []
            retryable = e.status_code == 429 or e.status_code in rate_codes or e.status_code >= 500
            if not retryable:
                raise e
            if not is_test and provider_name and username:  # 测试失败不打冷却
                tried_accounts.append((provider_name, username))
                pool = ModelClientPool.get_provider_pool(provider_name)
                if pool:
                    pool.handle_response_error(username, e.status_code, str(e.detail))
            continue
        except Exception as e:
            last_error = e
            if provider_name:
                error_text = str(e)
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                route_info["status"] = "error"
                route_info["error"] = error_text
                if not is_test:  # 测试失败不改健康度
                    ModelClientPool.record_channel_failure(provider_name, username, error_text)
                    ModelClientPool.record_account_failure(provider_name, username, error_text, session_id=session_id)
                await _finalize_channel_attempt_log(
                    parent_log_id=attempt_parent_log_id,
                    request_id=request_id,
                    route_info=route_info,
                    model=model,
                    messages=[],
                    stream=False,
                    api_key=api_key,
                    api_key_name=api_key_name,
                    request_headers=request_headers,
                    client_request_path=client_request_path,
                    client_request_body=body,
                    attempt_start=attempt_start,
                    success=False,
                    status="error",
                    response_body={"error": error_text},
                    error=error_text,
                )
                if not is_test:  # 测试失败不打冷却
                    tried_accounts.append((provider_name, username))
                    pool = ModelClientPool.get_provider_pool(provider_name)
                    if pool:
                        pool.mark_account_exception(username, reason=error_text, error_code=getattr(e, "code", None), model_id=route_info.get("routed_model") or model)
            continue
        finally:
            if account_client is not None:
                await account_client.release()

    if isinstance(last_error, HTTPException):
        if _is_non_retryable_upstream_error(last_error):
            raise last_error
        last_provider = _last_route_field(route_info, "provider")
        rate_codes = set(await config.Config.get_rate_limit_status_codes(last_provider)) | {429}
        is_rate_limit = last_error.status_code in rate_codes
        kind = "rate_limit" if is_rate_limit else "upstream_exception"
        detail = _retryable_client_error_detail(kind, max_retries, last_error.status_code)
        raise HTTPException(status_code=_retryable_client_status(is_rate_limit, last_error.status_code), detail=detail)
    if last_error is not None:
        detail = _retryable_client_error_detail("retry_exhausted", max_retries)
        raise HTTPException(status_code=429, detail=detail)
    raise HTTPException(status_code=503, detail="所有账号均不可用")


async def _media_generation_endpoint(kind: str, request: Request, authorization: Optional[str]) -> JSONResponse:
    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)
    body = await request.json()
    body, client_type = await _prepare_client_request_body(body, api_key, request_headers, request.url.path)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    prompt = body.get("prompt")
    if not prompt:
        raise HTTPException(status_code=400, detail="缺少 prompt 参数")

    required_modality = "image" if kind == "image" else "video"
    output_modalities = await _model_output_modalities(model)
    if required_modality not in output_modalities:
        raise HTTPException(status_code=400, detail=f"模型 {model} 不支持{required_modality}生成")

    await _acquire_api_key_limit(request, api_key)
    start_time = time.time()
    api_key_name = await _api_key_name(api_key)
    provider_whitelist, provider_blacklist = await config.Config.get_api_key_provider_filter(api_key)
    try:
        dispatch = await dispatch_entry(
            endpoint=request.url.path,
            body=body,
            headers=request.headers,
            api_key=api_key,
            api_key_name=api_key_name,
            provider_whitelist=provider_whitelist,
            provider_blacklist=provider_blacklist,
            operation=kind,
            client_type=client_type,
        )
        result = dispatch["result"]
        if api_key:
            _add_recent_log(api_key, model, request.url.path, "ok", duration_ms=_duration_ms(start_time))
        return JSONResponse(result)
    except Exception as e:
        if api_key:
            _add_recent_log(api_key, model, request.url.path, "error", duration_ms=_duration_ms(start_time), error=str(e))
        raise
    finally:
        await _release_api_key_limit(request)


async def _tts_endpoint(request: Request, authorization: Optional[str]) -> Response | JSONResponse:
    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)
    body = await request.json()
    body, client_type = await _prepare_client_request_body(body, api_key, request_headers, request.url.path)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    text = body.get("input") or body.get("text")
    if not text:
        raise HTTPException(status_code=400, detail="缺少 input 参数")

    await _acquire_api_key_limit(request, api_key)
    start_time = time.time()
    api_key_name = await _api_key_name(api_key)
    provider_whitelist, provider_blacklist = await config.Config.get_api_key_provider_filter(api_key)
    try:
        dispatch = await dispatch_entry(
            endpoint=request.url.path,
            body=body,
            headers=request.headers,
            api_key=api_key,
            api_key_name=api_key_name,
            provider_whitelist=provider_whitelist,
            provider_blacklist=provider_blacklist,
            operation="tts_generation",
            client_type=client_type,
        )
        result = dispatch["result"]
        if api_key:
            _add_recent_log(api_key, model, request.url.path, "ok", duration_ms=_duration_ms(start_time))
        return _tts_result_response(result, body.get("response_format"))
    except Exception as e:
        if api_key:
            _add_recent_log(api_key, model, request.url.path, "error", duration_ms=_duration_ms(start_time), error=str(e))
        raise
    finally:
        await _release_api_key_limit(request)


@app.post("/v1/images/generations")
@app.post("/images/generations")
async def images_generations(request: Request, authorization: Optional[str] = Header(None)):
    return await _media_generation_endpoint("image", request, authorization)


@app.post("/v1/videos/generations")
@app.post("/videos/generations")
async def videos_generations(request: Request, authorization: Optional[str] = Header(None)):
    return await _media_generation_endpoint("video", request, authorization)


@app.post("/v1/audio/speech")
@app.post("/audio/speech")
async def audio_speech(request: Request, authorization: Optional[str] = Header(None)):
    return await _tts_endpoint(request, authorization)


from agent.api import router as agent_router

app.include_router(agent_router)

from agent.llm_config_api import router as agent_llm_config_router

app.include_router(agent_llm_config_router)

from mcp.api import router as mcp_router

app.include_router(mcp_router)


# ── Admin 前端 SPA 静态资源与路由回退 ──────────────────────────────────
# 生产环境：将 web/admin-frontend/dist 作为 SPA 资产目录暴露，并对未匹配的
# 浏览器路径回退到 index.html，避免刷新 /agent-chat 等子路由时 404。
_ADMIN_DIST_DIR = BASE_DIR / "web" / "admin-frontend" / "dist"
_ADMIN_INDEX_FILE = _ADMIN_DIST_DIR / "index.html"

# API 前缀：这些路径交给后端路由处理，绝不回退到 SPA
_API_PREFIXES = ("/admin", "/agent", "/mcp", "/v1", "/static", "/docs", "/project-docs", "/openapi", "/redoc")

if _ADMIN_DIST_DIR.exists():
    app.mount("/admin-static", StaticFiles(directory=_ADMIN_DIST_DIR), name="admin-static")


@app.get("/{full_path:path}", include_in_schema=False)
async def admin_spa_fallback(full_path: str):
    # 命中 API 前缀时让 FastAPI 返回正常 404（由上层异常处理）
    stripped = full_path.lstrip("/")
    if any(stripped == prefix.lstrip("/") or stripped.startswith(prefix.lstrip("/") + "/") for prefix in _API_PREFIXES):
        raise HTTPException(status_code=404, detail="Not Found")
    if not _ADMIN_INDEX_FILE.exists():
        # 没有构建产物时回退到 docs viewer，保留原行为
        return FileResponse(BASE_DIR / "static" / "docs-viewer.html")
    return FileResponse(_ADMIN_INDEX_FILE)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=8001)
