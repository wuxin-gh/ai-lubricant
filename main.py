"""主应用"""
import asyncio
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse
from loguru import logger

import config
from providers import QwenProvider, XiaomiProvider, EaiChatProvider
from rate_limiter import RateLimiter, ModelClientPool
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic
from model_manager import ModelManager
from rd import JdbcClient

# 清除对话定时任务引用
_clear_tasks: list[asyncio.Task] = []


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """应用生命周期"""

    await JdbcClient.ping()

    # 注册提供商
    ModelClientPool.register_provider("qwen", QwenProvider)
    ModelClientPool.register_provider("xiaomi", XiaomiProvider)
    ModelClientPool.register_provider("eaichat", EaiChatProvider)

    # 添加账号
    for provider_name, provider_config in config.Config.get_providers().items():
        if provider_config.get("enabled", True):
            accounts = provider_config.get("accounts", [])
            ModelClientPool.add_accounts(provider_name, accounts)

    # 初始化账号与模型管理器
    asyncio.gather(
        ModelClientPool.init_all(),
        ModelManager.initialize(),
        ModelClientPool.clean_message()
    )

    logger.info("服务启动完成")

    yield

    # 清理
    ModelManager.stop_refresh()
    for task in _clear_tasks:
        task.cancel()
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
async def list_models():
    """获取模型列表"""
    return ModelManager.get_models_response()


@app.post("/v1/chat/completions")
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

    # 获取可用客户端（依次尝试所有提供商）
    client = await ModelClientPool.get_client(model)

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

    # 调用渠道 chat 方法
    if stream:
        return StreamingResponse(
            client.chat(model, messages, stream=True, **kwargs),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        result = None
        async for r in client.chat(model, messages, stream=False, **kwargs):
            result = r

        if not result:
            raise HTTPException(status_code=500, detail="模型无响应")

        return JSONResponse(result)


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

    # 转换 Anthropic 格式 → OpenAI 格式
    openai_messages, kwargs = anthropic_to_openai_messages(body)

    # 获取可用客户端
    client = await ModelClientPool.get_client(model)

    stream = body.get("stream", False)

    logger.debug(f"model: {model}, stream: {stream}, client: {client}, openai_messages: {openai_messages}, kwargs: {kwargs}")

    if stream:
        openai_stream = client.chat(model, openai_messages, stream=True, **kwargs)
        anthropic_stream = convert_stream_to_anthropic(openai_stream, model)

        return StreamingResponse(
            anthropic_stream,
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

        anthropic_result = openai_to_anthropic_response(result, model)
        return JSONResponse(anthropic_result)


# 兼容旧路由
@app.get("/models")
async def legacy_list_models():
    return await list_models()


@app.post("/chat/completions")
async def legacy_chat_completions(request: Request, authorization: Optional[str] = Header(None)):
    return await chat_completions(request, authorization)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=config.Config.get_server_host(),
        port=config.Config.get_server_port()
    )