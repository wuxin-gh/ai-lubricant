"""主应用"""
import asyncio
import time
from contextlib import asynccontextmanager
from collections import defaultdict
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse
from loguru import logger

import config
from providers import QwenProvider, XiaomiProvider, EaiChatProvider, JiekouProvider, ZenmuxProvider, PuterProvider
from rate_limiter import RateLimiter, ModelClientPool
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic
from rd import JdbcClient


# Token 使用统计
_token_stats: dict[str, dict] = defaultdict(lambda: {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "requests": 0})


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

    await JdbcClient.ping()

    # 注册提供商
    ModelClientPool.register_provider("qwen", QwenProvider)
    ModelClientPool.register_provider("xiaomi", XiaomiProvider)
    ModelClientPool.register_provider("eaichat", EaiChatProvider)
    ModelClientPool.register_provider("jiekou", JiekouProvider)
    ModelClientPool.register_provider("zenmux", ZenmuxProvider)
    ModelClientPool.register_provider("puter", PuterProvider)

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
    logger.info("服务关闭")


app = FastAPI(
    title="Multi-Model Proxy",
    description="OpenAI Compatible API",
    lifespan=lifespan
)


async def validate_api_key(api_key: Optional[str]) -> bool:
    """校验 API Key"""
    if not config.Config.api_keys_enabled():
        return True

    if not api_key:
        raise HTTPException(status_code=401, detail="缺少 API Key")

    if not config.Config.get_api_key_config(api_key):
        raise HTTPException(status_code=401, detail="无效的 API Key")

    # 检查速率限制
    await RateLimiter.acquire(api_key)
    return True


@app.get("/v1/models")
@app.get("/models")
async def list_models():
    """获取模型列表"""
    return ModelClientPool.get_models_response()


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request, authorization: Optional[str] = Header(None)):
    """聊天补全"""

    # 提取 API Key
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    # 校验 API Key
    await validate_api_key(api_key)

    # 获取请求体
    body = await request.json()

    # 基本校验
    model = body.get("model")
    if not model:
        logger.warning("缺少 model 参数")
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    messages = body.get("messages")
    if not messages:
        logger.warning("缺少 messages 参数")
        raise HTTPException(status_code=400, detail="缺少 messages 参数")

    # max_tokens 校验
    requested_max_tokens = body.get("max_tokens")
    if requested_max_tokens:
        model_info = ModelClientPool.get_model_info(model)
        if model_info:
            model_max_tokens = model_info.get("max_tokens")
            if model_max_tokens and requested_max_tokens > model_max_tokens:
                logger.warning(f"max_tokens 超限: requested={requested_max_tokens}, model_max={model_max_tokens}")
                raise HTTPException(
                    status_code=400,
                    detail=f"max_tokens ({requested_max_tokens}) 超过模型上限 ({model_max_tokens})"
                )

    # 提取参数
    stream = body.get("stream", False)
    kwargs = {
        "temperature": body.get("temperature", 0.7),
        "tools": body.get("tools"),
        "thinking_enabled": body.get("thinking_enabled", False),
        "auto_thinking": body.get("auto_thinking", False),
        "thinking_mode": body.get("thinking_mode", "Disabled"),
        "thinking_format": body.get("thinking_format", "summary"),
        "auto_search": body.get("auto_search", False),
        "research_mode": body.get("research_mode", "normal"),
    }

    # 429 重试逻辑
    max_retries = 3
    tried_accounts = []
    last_error = None
    current_client = None
    current_provider_name = None

    for retry_count in range(max_retries):
        try:
            # 获取可用客户端，排除已尝试的账号
            current_client, current_provider_name = await ModelClientPool.get_client_with_provider(model, tried_accounts)

            # 调用渠道 chat 方法
            if stream:
                return StreamingResponse(
                    current_client.chat(model, messages, stream=True, **kwargs),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )
            else:
                result = None
                async for r in current_client.chat(model, messages, stream=False, **kwargs):
                    result = r

                if not result:
                    raise HTTPException(status_code=500, detail="模型无响应")

                return JSONResponse(result)

        except HTTPException as e:
            last_error = e
            # 如果是 429 且开启了重试
            if e.status_code == 429:
                pool = ModelClientPool.get_provider_pool(current_provider_name)
                if pool and pool.retry_on_429 and current_client:
                    # 标记当前账号冷却，添加到已尝试列表
                    username = current_client.username
                    tried_accounts.append((current_provider_name, username))
                    pool.mark_account_429(username)
                    logger.info(f"[429_retry] 账号 {username} 遇到 429，尝试切换账号 (retry={retry_count + 1}/{max_retries})")
                    continue
            # 非 429 或未开启重试，直接抛出
            raise

    # 所有重试都失败
    raise last_error or HTTPException(status_code=429, detail="所有账号均不可用")


@app.post("/v1/messages")
async def anthropic_messages(request: Request, authorization: Optional[str] = Header(None)):
    """Anthropic Messages API 兼容接口"""

    # 提取 API Key
    api_key = None
    if authorization and authorization.startswith("Bearer "):
        api_key = authorization[7:]

    # x-api-key header
    x_api_key = request.headers.get("x-api-key")
    if x_api_key and not api_key:
        api_key = x_api_key

    await validate_api_key(api_key)

    body = await request.json()

    model = body.get("model")
    if not model:
        logger.warning("缺少 model 参数")
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    messages = body.get("messages")
    if not messages:
        logger.warning("缺少 messages 参数")
        raise HTTPException(status_code=400, detail="缺少 messages 参数")

    # max_tokens 校验
    requested_max_tokens = body.get("max_tokens")
    if requested_max_tokens:
        model_info = ModelClientPool.get_model_info(model)
        if model_info:
            model_max_tokens = model_info.get("max_tokens")
            if model_max_tokens and requested_max_tokens > model_max_tokens:
                logger.warning(f"max_tokens 超限: requested={requested_max_tokens}, model_max={model_max_tokens}")
                raise HTTPException(
                    status_code=400,
                    detail=f"max_tokens ({requested_max_tokens}) 超过模型上限 ({model_max_tokens})"
                )

    # 转换 Anthropic 格式 → OpenAI 格式
    openai_messages, kwargs = anthropic_to_openai_messages(body)

    # 获取可用客户端
    client = await ModelClientPool.get_client(model)

    stream = body.get("stream", False)

    logger.info(f"[anthropic_messages] model={model}, stream={stream}, tools_count={len(kwargs.get('tools') or [])}")

    if stream:
        openai_stream = client.chat(model, openai_messages, stream=True, **kwargs)
        anthropic_stream = convert_stream_to_anthropic(openai_stream, model)

        # 流式模式下收集 usage
        async def anthropic_stream_with_usage():
            async for chunk in anthropic_stream:
                yield chunk

        return StreamingResponse(
            anthropic_stream_with_usage(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        result = None
        async for r in client.chat(model, openai_messages, stream=False, **kwargs):
            result = r

        if not result:
            raise HTTPException(status_code=500, detail="模型无响应")

        # 收集 usage 信息
        if api_key and result and "usage" in result:
            usage_info = result["usage"]
            update_token_stats(
                api_key,
                usage_info.get("prompt_tokens", 0),
                usage_info.get("completion_tokens", 0)
            )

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
