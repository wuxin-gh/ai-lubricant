import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse
from contextlib import asynccontextmanager

from qwen import Qwen
from loguru import logger

# ============ 配置加载 ============
CONFIG_FILE = Path(__file__).parent / "config.json"


def load_config():
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(f"配置文件 {CONFIG_FILE} 不存在")
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


# ============ 账号池管理 ============
class QwenPool:
    def __init__(self, accounts: list[dict]):
        self.clients: list[Qwen] = []
        self.current_index = 0
        self._lock = asyncio.Lock()

        for acc in accounts:
            client = Qwen(
                username=acc["username"],
                password=acc["password"],
                proxy=acc.get("proxy")
            )
            self.clients.append(client)
            logger.info(f"添加账号: {acc['username']}")

    async def get_client(self) -> Qwen:
        """轮询获取可用的客户端"""
        if not self.clients:
            raise HTTPException(status_code=503, detail="没有可用的账号")

        async with self._lock:
            client = self.clients[self.current_index]
            self.current_index = (self.current_index + 1) % len(self.clients)
            return client

    async def init_all(self):
        """初始化所有客户端（登录获取token）"""
        tasks = [client.sign_in() for client in self.clients]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"账号 {self.clients[i].username} 登录失败: {result}")


# ============ 全局变量 ============
pool: Optional[QwenPool] = None
available_models = []


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool, available_models

    # 启动时初始化
    config = load_config()
    pool = QwenPool(config["accounts"])
    await pool.init_all()

    # 获取模型列表
    try:
        client = await pool.get_client()
        models = await client.get_model_list()
        available_models.extend([{"id": m["id"], "name": m.get("name", m["id"])} for m in models])
        logger.info(f"已加载 {len(available_models)} 个模型")
    except Exception as e:
        logger.warning(f"获取模型列表失败，使用默认模型: {e}")
        available_models.extend([
            {"id": "qwen3.6-plus", "name": "Qwen3.6-Plus"},
            {"id": "qwen-plus", "name": "Qwen-Plus"},
            {"id": "qwen-turbo", "name": "Qwen-Turbo"},
            {"id": "qwen-max", "name": "Qwen-Max"},
        ])

    yield

    # 关闭时清理
    logger.info("服务关闭")


app = FastAPI(title="Qwen Reverse Proxy - OpenAI Compatible", lifespan=lifespan)


# ============ 工具函数 ============
def _extract_content(event_str: str) -> tuple[str, str]:
    """从 SSE 事件中提取内容和思考。返回 (content, thinking)"""
    content = ""
    thinking = ""

    try:
        if event_str.startswith("data:"):
            event_str = event_str[5:].strip()
        if event_str == "[DONE]" or not event_str:
            return content, thinking

        event = json.loads(event_str)

        # 提取思考内容
        if "data" in event and isinstance(event["data"], dict):
            d = event["data"]
            if "thinking" in d and d["thinking"]:
                thinking = d["thinking"]
            if "reasoning_content" in d and d["reasoning_content"]:
                thinking = d["reasoning_content"]
            if "text" in d and d["text"]:
                content = d["text"]

        # 提取普通内容
        if "choices" in event:
            for choice in event["choices"]:
                delta = choice.get("delta", {})
                if "content" in delta and delta["content"]:
                    content = delta["content"]
    except json.JSONDecodeError:
        pass

    return content, thinking


# ============ API 端点 ============

@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": m["id"],
                "object": "model",
                "created": int(time.time()),
                "owned_by": "qwen",
            }
            for m in available_models
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = body.get("model", "qwen3.6-plus")
    messages = body.get("messages", [])
    stream = body.get("stream", False)
    temperature = body.get("temperature", 0.7)

    if not messages:
        raise HTTPException(status_code=400, detail="No messages provided")

    model_ids = [m["id"] for m in available_models]
    if model not in model_ids:
        raise HTTPException(status_code=400, detail=f"Model '{model}' not available. Available: {model_ids}")

    client = await pool.get_client()
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:29]}"

    if stream:
        return StreamingResponse(
            _stream_response(client, model, messages, completion_id, temperature),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        result = None
        async for r in client.send_message(model, messages, stream=False, temperature=temperature):
            result = r

        if not result:
            raise HTTPException(status_code=500, detail="No response from model")

        resp = {
            "id": completion_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": result.get("content", ""),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        if result.get("thinking"):
            resp["choices"][0]["message"]["reasoning_content"] = result["thinking"]

        return JSONResponse(resp)


async def _stream_response(client: Qwen, model: str, messages: list, completion_id: str, temperature: float):
    """流式响应生成器"""
    # 发送角色 chunk
    role_chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
    }
    yield f"data: {json.dumps(role_chunk)}\n\n"

    async for event_str in client.send_message(model, messages, stream=True, temperature=temperature):
        content, thinking = _extract_content(event_str)

        if thinking:
            thinking_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {"reasoning_content": thinking}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(thinking_chunk)}\n\n"

        if content:
            content_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(content_chunk)}\n\n"

    # 发送结束 chunk
    stop_chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    yield f"data: {json.dumps(stop_chunk)}\n\n"
    yield "data: [DONE]\n\n"


if __name__ == "__main__":
    import uvicorn

    config = load_config()
    server_config = config.get("server", {})
    host = server_config.get("host", "0.0.0.0")
    port = server_config.get("port", 8000)

    uvicorn.run(app, host=host, port=port)
