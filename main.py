"""主应用"""
import asyncio
import json
import sys
import time
import uuid
from contextlib import asynccontextmanager
from collections import defaultdict, deque
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse
from loguru import logger

import config
from admin import router as admin_router
from providers import QwenProvider, XiaomiProvider, EaiChatProvider, JiekouProvider, ZenmuxProvider, PuterProvider, GeminiProvider, TabbitProvider, CustomProvider, ModelScopeProvider
from rate_limiter import RateLimiter, ModelClientPool
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic, map_reasoning_effort_to_qwen, normalize_legacy_thinking_mode, derive_auto_thinking_from_mode
from rd import JdbcClient
from db import PostgresClient


# Token 使用统计
_token_stats: dict[str, dict] = defaultdict(lambda: {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "requests": 0})

# 最近请求日志（环形缓冲区，大小从配置读取）
_recent_logs: deque[dict] = deque()
_MAX_LOG_ENTRIES = 200  # 可通过配置修改


def _add_recent_log(api_key: str, model: str, endpoint: str, status: str, prompt_tokens: int = 0, completion_tokens: int = 0, duration_ms: int = 0, error: str = ""):
    """添加一条请求日志，超过上限时剔除旧数据"""
    global _MAX_LOG_ENTRIES
    _recent_logs.append({
        "time": time.time(),
        "api_key": api_key,
        "model": model,
        "endpoint": endpoint,
        "status": status,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "duration_ms": duration_ms,
        "error": error,
    })
    while len(_recent_logs) > _MAX_LOG_ENTRIES:
        _recent_logs.popleft()


def update_token_stats(api_key: str, prompt_tokens: int, completion_tokens: int):
    """更新 token 统计"""
    stats = _token_stats[api_key]
    stats["total_tokens"] += prompt_tokens + completion_tokens
    stats["prompt_tokens"] += prompt_tokens
    stats["completion_tokens"] += completion_tokens
    stats["requests"] += 1


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """应用生命周期"""

    await PostgresClient.init()
    await config.Config.initialize_store()
    await JdbcClient.ping()

    # 注册内置提供商
    ModelClientPool.register_provider("qwen", QwenProvider)
    ModelClientPool.register_provider("xiaomi", XiaomiProvider)
    ModelClientPool.register_provider("eaichat", EaiChatProvider)
    ModelClientPool.register_provider("jiekou", JiekouProvider)
    ModelClientPool.register_provider("zenmux", ZenmuxProvider)
    ModelClientPool.register_provider("puter", PuterProvider)
    ModelClientPool.register_provider("gemini", GeminiProvider)
    ModelClientPool.register_provider("tabbit", TabbitProvider)
    ModelClientPool.register_provider("modelscope", ModelScopeProvider)

    # 注册自定义渠道（排除已内置的）
    BUILTIN_PROVIDERS = {"qwen", "xiaomi", "eaichat", "jiekou", "zenmux", "puter", "gemini", "tabbit", "modelscope"}
    for provider_name, provider_config in config.Config.get_providers().items():
        if provider_name in BUILTIN_PROVIDERS:
            continue
        if provider_config.get("type") == "custom" or provider_config.get("custom_channel"):
            ModelClientPool.register_provider(provider_name, CustomProvider)

    # 添加账号
    for provider_name, provider_config in config.Config.get_providers().items():
        if provider_config.get("enabled", True):
            accounts = provider_config.get("accounts", [])
            ModelClientPool.add_accounts(provider_name, accounts)

    # 初始化账号与模型管理器
    asyncio.create_task(
        ModelClientPool.initialize(),
    )

    logger.info("服务启动完成")

    yield

    # 清理
    ModelClientPool.stop()
    await PostgresClient.close()
    logger.info("服务关闭")


app = FastAPI(
    title="Multi-Model Proxy",
    description="OpenAI Compatible API",
    lifespan=lifespan
)

app.include_router(admin_router)


async def validate_api_key(api_key: Optional[str]) -> bool:
    """校验 API Key"""
    if not config.Config.api_keys_enabled():
        return True

    if not api_key:
        raise HTTPException(status_code=401, detail="缺少 API Key")

    if not config.Config.get_api_key_config(api_key):
        raise HTTPException(status_code=401, detail="无效的 API Key")

    apikey = config.Config.get_api_key_config(api_key)
    if apikey and apikey.get("disabled"):
        raise HTTPException(status_code=403, detail="API Key 已被禁用")

    # 检查速率限制
    await RateLimiter.acquire(api_key)
    return True


async def _extract_api_key(request: Request, authorization: Optional[str], support_x_api_key: bool = False) -> Optional[str]:
    """提取并校验 API Key，支持 Bearer token 和可选的 x-api-key header"""
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    if support_x_api_key and not api_key:
        api_key = request.headers.get("x-api-key")

    await validate_api_key(api_key)
    return api_key


def _validate_chat_request(body: dict):
    """校验 chat 请求的 model、messages、max_tokens 参数，返回 (model, messages)"""
    model = body.get("model")
    if not model:
        logger.warning("缺少 model 参数")
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    messages = body.get("messages")
    if not messages:
        logger.warning("缺少 messages 参数")
        raise HTTPException(status_code=400, detail="缺少 messages 参数")

    requested_max_tokens = body.get("max_tokens")
    if requested_max_tokens:
        model_info = ModelClientPool.get_model_info(model)
        if model_info:
            model_max_tokens = model_info.get("max_tokens")
            if model_max_tokens and requested_max_tokens > model_max_tokens:
                logger.warning(f"max_tokens 超限: model={model}, requested={requested_max_tokens}, model_max={model_max_tokens}")
                raise HTTPException(
                    status_code=400,
                    detail=f"max_tokens ({requested_max_tokens}) 超过模型上限 ({model_max_tokens})"
                )

    return model, messages


async def _log_request(data: dict):
    try:
        await PostgresClient.insert_request_log(data)
    except Exception as e:
        logger.warning(f"写入请求日志失败: {e}")


def _api_key_name(api_key: str | None) -> str:
    if not api_key:
        return ""
    cfg = config.Config.get_api_key_config(api_key) or {}
    return cfg.get("name") or cfg.get("remark") or api_key[:12]


def _usage(result: dict) -> dict:
    usage = result.get("usage") or {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    cached = int(usage.get("cached_tokens") or usage.get("prompt_tokens_details", {}).get("cached_tokens") or 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": int(usage.get("total_tokens") or prompt + completion), "cached_tokens": cached}


def _usage_from_stream_chunk(chunk) -> dict | None:
    if isinstance(chunk, dict):
        return chunk.get("usage")
    if not isinstance(chunk, str):
        return None
    for line in chunk.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        usage = data.get("usage")
        if usage:
            return usage
    return None


async def _collect_non_stream_result(stream_gen):
    """收集非流式结果，若为空则抛出 500"""
    result = None
    retry_path = []
    async for r in stream_gen:
        if isinstance(r, dict) and "_retry_path" in r:
            retry_path = r.get("_retry_path") or []
            continue
        result = r
    if not result:
        raise HTTPException(status_code=500, detail="模型无响应")
    if retry_path and isinstance(result, dict):
        result["_retry_path"] = retry_path
    return result


@app.get("/v1/models")
@app.get("/models")
async def list_models():
    """获取模型列表"""
    return ModelClientPool.get_models_response()


def _build_openai_kwargs(body: dict) -> dict:
    """从请求体构建统一的 OpenAI kwargs"""
    reasoning_effort = body.get("reasoning_effort")
    if reasoning_effort is not None and str(reasoning_effort).strip() != "":
        mapped = map_reasoning_effort_to_qwen(reasoning_effort)
        thinking_enabled = mapped["thinking_enabled"]
        thinking_mode = mapped["thinking_mode"]
        auto_thinking = mapped["auto_thinking"]
    else:
        legacy_mode = body.get("thinking_mode")
        if legacy_mode is not None:
            thinking_mode = normalize_legacy_thinking_mode(legacy_mode)
            thinking_enabled = body.get("thinking_enabled", thinking_mode != "Fast")
            auto_thinking = body.get("auto_thinking", derive_auto_thinking_from_mode(thinking_mode))
        else:
            thinking_mode = "Fast"
            thinking_enabled = False
            auto_thinking = False

    kwargs = {
        "temperature": body.get("temperature", 0.7),
        "max_tokens": body.get("max_tokens"),
        "tools": body.get("tools"),
        "thinking_enabled": thinking_enabled,
        "auto_thinking": auto_thinking,
        "thinking_mode": thinking_mode,
        "thinking_format": body.get("thinking_format", "summary"),
        "auto_search": body.get("auto_search", False),
        "research_mode": body.get("research_mode", "normal"),
    }
    # 透传可选采样参数（供 zenmux 等渠道使用）
    for key in ('frequency_penalty', 'presence_penalty', 'repetition_penalty', 'min_p', 'top_a', 'top_k'):
        val = body.get(key)
        if val is not None:
            kwargs[key] = val
    return kwargs


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request, authorization: Optional[str] = Header(None)):
    """聊天补全"""

    api_key = await _extract_api_key(request, authorization)

    body = await request.json()
    model, messages = _validate_chat_request(body)

    stream = body.get("stream", False)
    kwargs = _build_openai_kwargs(body)

    request_id = f"req_{uuid.uuid4().hex[:12]}_{int(time.time()*1000)}"
    kwargs["request_id"] = request_id
    start_time = time.time()
    stream_gen = _chat_with_retry(model, messages, stream, **kwargs)

    if stream:
        async def logging_stream():
            first_token_ms = None
            retry_path = []
            status = "ok"
            error = ""
            usage_info = None
            try:
                async for chunk in stream_gen:
                    if first_token_ms is None and chunk:
                        first_token_ms = int((time.time() - start_time) * 1000)
                    if isinstance(chunk, dict) and "_retry_path" in chunk:
                        retry_path = chunk.get("_retry_path") or []
                        continue
                    usage = _usage_from_stream_chunk(chunk)
                    if usage:
                        usage_info = usage
                    yield chunk
            except Exception as e:
                status = "error"
                error = str(e)
                raise
            finally:
                log_data = {
                    "request_id": request_id,
                    "parent_request_id": kwargs.get("parent_request_id"),
                    "created_at": start_time,
                    "api_key": api_key,
                    "api_key_name": _api_key_name(api_key),
                    "model": model,
                    "endpoint": "/v1/chat/completions",
                    "success": status == "ok",
                    "status": status,
                    "stream": True,
                    "duration_ms": int((time.time() - start_time) * 1000),
                    "first_token_ms": first_token_ms,
                    "retry_path": retry_path,
                    "request_body": body,
                    "error": error,
                }
                if usage_info:
                    log_data.update(_usage({"usage": usage_info}))
                await _log_request(log_data)

        return StreamingResponse(
            logging_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    try:
        result = await _collect_non_stream_result(stream_gen)
    except Exception as e:
        await _log_request({
            "request_id": request_id,
            "parent_request_id": kwargs.get("parent_request_id"),
            "created_at": start_time,
            "api_key": api_key,
            "api_key_name": _api_key_name(api_key),
            "model": model,
            "endpoint": "/v1/chat/completions",
            "success": False,
            "status": "error",
            "stream": False,
            "duration_ms": int((time.time() - start_time) * 1000),
            "request_body": body,
            "error": str(e),
        })
        raise

    retry_path = result.pop("_retry_path", []) if isinstance(result, dict) else []

    # 记录 token 用量统计
    if api_key and "usage" in result:
        usage_info = result["usage"]
        update_token_stats(
            api_key,
            usage_info.get("prompt_tokens", 0),
            usage_info.get("completion_tokens", 0)
        )
        if retry_path:
            await ModelClientPool.record_token_usage(model, retry_path[-1].get("provider"), retry_path[-1].get("account"), usage_info.get("total_tokens", 0) or usage_info.get("prompt_tokens", 0) + usage_info.get("completion_tokens", 0))
        _add_recent_log(api_key, model, "/v1/chat/completions", "ok",
                        usage_info.get("prompt_tokens", 0),
                        usage_info.get("completion_tokens", 0))
    elif api_key:
        _add_recent_log(api_key, model, "/v1/chat/completions", "ok")

    await _log_request({
        "request_id": request_id,
        "parent_request_id": kwargs.get("parent_request_id"),
        "created_at": start_time,
        "api_key": api_key,
        "api_key_name": _api_key_name(api_key),
        "provider_name": retry_path[-1].get("provider") if retry_path else None,
        "account_username": retry_path[-1].get("account") if retry_path else None,
        "model": model,
        "endpoint": "/v1/chat/completions",
        "success": True,
        "status": "ok",
        "stream": False,
        "duration_ms": int((time.time() - start_time) * 1000),
        **_usage(result),
        "retry_path": retry_path,
        "request_body": body,
        "response_body": result,
    })

    return JSONResponse(result)


async def _chat_with_retry(model, messages, stream, **kwargs):
    """带 429 自动切换账号的 chat 请求"""
    model_providers = ModelClientPool.get_model_providers(model)
    retry_provider = model_providers[0] if model_providers else model
    max_retries = max(1, config.Config.get_provider_retry_count(retry_provider))
    tried_accounts = []
    last_error = None

    client = None
    for retry_count in range(max_retries):
        try:
            client, provider_name = await ModelClientPool.get_client_with_provider(model, tried_accounts)
            username = getattr(client, 'username', None)
            logger.info(f"[重试调度._chat_with_retry] >>调用渠道 model={model}, provider={provider_name}, account={username}, retry={retry_count}/{max_retries}")
            async for chunk in client.chat(model, messages, stream=stream, **kwargs):
                yield chunk
            yield {"_retry_path": [{"provider": p, "account": u} for p, u in tried_accounts + [(provider_name, username)]]}
            logger.info(f"[重试调度._chat_with_retry] <<渠道返回 model={model}, provider={provider_name}, completed successfully")
            return
        except HTTPException as e:
            last_error = e
            if e.status_code == 429:
                if client is not None:
                    username = getattr(client, 'username', None)
                    tried_accounts.append((provider_name, username))
                    pool = ModelClientPool.get_provider_pool(provider_name)
                    if pool and username:
                        pool.mark_account_429(username)
                    logger.info(f"[429重试._chat_with_retry] 账号 {username} 遇到 429，切换账号重试 (retry={retry_count + 1}/{max_retries})")
                continue
            elif e.status_code == 404 and provider_name == 'modelscope':
                if client is not None:
                    username = getattr(client, 'username', None)
                    tried_accounts.append((provider_name, username))
                    logger.info(f"[404重试._chat_with_retry] 账号 {username} 遇到 404，切换账号重试 (retry={retry_count + 1}/{max_retries})")
                continue
            raise

    raise last_error or HTTPException(status_code=429, detail="所有账号均不可用")


@app.post("/v1/messages")
@app.post("/messages")
async def anthropic_messages(request: Request, authorization: Optional[str] = Header(None)):
    """Anthropic Messages API 兼容接口"""

    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)

    body = await request.json()
    model, _ = _validate_chat_request(body)

    # 客户端原始请求统计
    client_messages = body.get("messages", [])
    client_system = body.get("system", "")
    client_tools = body.get("tools", [])
    client_msg_count = len(client_messages)
    client_system_len = len(client_system) if isinstance(client_system, str) else sum(len(b.get("text", "")) for b in client_system if isinstance(b, dict) and b.get("type") == "text")
    logger.info(f"[API.anthropic_messages] <<客户端请求>> model={model}, stream={body.get('stream', False)}, "
                f"client_msg_count={client_msg_count}, client_system_len={client_system_len}, "
                f"client_tools_count={len(client_tools)}, max_tokens={body.get('max_tokens')}")

    # 转换 Anthropic 格式 → OpenAI 格式
    openai_messages, kwargs = anthropic_to_openai_messages(body)

    # 用 _build_openai_kwargs 补全 anthropic_to_openai_messages 缺失的参数
    full_kwargs = _build_openai_kwargs(body)
    full_kwargs.update(kwargs)  # anthropic 转换的 kwargs 优先（tools、thinking 等已正确转换）

    stream = body.get("stream", False)

    # 转换后的实际请求统计
    actual_msg_count = len(openai_messages)
    actual_tools_count = len(full_kwargs.get('tools') or [])
    logger.info(f"[API.anthropic_messages] <<转换后请求>> model={model}, stream={stream}, "
                f"actual_msg_count={actual_msg_count} (客户端={client_msg_count}), "
                f"actual_tools_count={actual_tools_count}, "
                f"thinking_enabled={full_kwargs.get('thinking_enabled')}, thinking_mode={full_kwargs.get('thinking_mode')}, max_tokens={full_kwargs.get('max_tokens')}")

    openai_stream = _chat_with_retry(model, openai_messages, stream, **full_kwargs)

    if stream:
        anthropic_stream = convert_stream_to_anthropic(openai_stream, model)

        async def anthropic_stream_with_error():
            try:
                chunk_count = 0
                async for chunk in anthropic_stream:
                    chunk_count += 1
                    yield chunk
                logger.info(f"[anthropic_stream] stream completed, total_chunks={chunk_count}")
            except Exception as e:
                logger.error(f"[anthropic_stream] error after {chunk_count} chunks: {type(e).__name__}: {e}")
                logger.exception(e)
                from message_utils import make_anthropic_sse_event
                yield make_anthropic_sse_event("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": str(e)}
                })

        return StreamingResponse(
            anthropic_stream_with_error(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    result = await _collect_non_stream_result(openai_stream)

    # 收集 usage 信息
    if api_key and "usage" in result:
        usage_info = result["usage"]
        update_token_stats(
            api_key,
            usage_info.get("prompt_tokens", 0),
            usage_info.get("completion_tokens", 0)
        )
        _add_recent_log(api_key, model, "/v1/messages", "ok",
                        usage_info.get("prompt_tokens", 0),
                        usage_info.get("completion_tokens", 0))
    elif api_key:
        _add_recent_log(api_key, model, "/v1/messages", "ok")

    anthropic_result = openai_to_anthropic_response(result, model)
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
    if not api_key or not config.Config.get_api_key_config(api_key):
        api_key = "anonymous"

    stats = _token_stats.get(api_key, {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "requests": 0})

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


@app.post("/v1/images/generations")
@app.post("/images/generations")
async def images_generations(request: Request, authorization: Optional[str] = Header(None)):
    """OpenAI 图片生成接口"""

    # 提取 API Key
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    await validate_api_key(api_key)

    body = await request.json()

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    prompt = body.get("prompt")
    if not prompt:
        raise HTTPException(status_code=400, detail="缺少 prompt 参数")

    # 获取可用客户端
    client, provider_name = await ModelClientPool.get_client_with_provider(model)

    # 提取图片生成参数
    kwargs = {
        "size": body.get("size", "1024x1024"),
        "quality": body.get("quality", "standard"),
        "n": body.get("n", 1),
        "response_format": body.get("response_format", "url"),
    }

    # 调用渠道 generate_image 方法
    if hasattr(client, 'generate_image'):
        result = await client.generate_image(model, prompt, **kwargs)
        return JSONResponse(result)
    else:
        raise HTTPException(status_code=400, detail=f"渠道 {provider_name} 不支持图片生成")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=config.Config.get_server_host(), port=config.Config.get_server_port())
