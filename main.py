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
async def lifespan(_app):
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

    yield

    # 关闭时清理
    logger.info("服务关闭")


app = FastAPI(title="Qwen Reverse Proxy - OpenAI Compatible", lifespan=lifespan)


# ============ 工具函数 ============
def _extract_content(event_str: str) -> tuple[str, str, list]:
    """从 SSE 事件中提取内容和思考。返回 (content, thinking, tool_calls)"""
    content = ""
    thinking = ""
    tool_calls = []

    try:
        # 清理换行符
        event_str = event_str.strip()

        # SSE 可能有多行 data，逐行处理
        for line in event_str.split('\n'):
            if not line.startswith("data:"):
                continue
            line_data = line[5:].strip()
            if line_data == "[DONE]" or not line_data:
                continue

            event = json.loads(line_data)

            # 提取思考内容（增量累积）
            if "data" in event and isinstance(event["data"], dict):
                d = event["data"]
                if "thinking" in d and d["thinking"]:
                    thinking += d["thinking"]
                if "reasoning_content" in d and d["reasoning_content"]:
                    thinking += d["reasoning_content"]
                if "text" in d and d["text"]:
                    content += d["text"]
                # 提取 tool_calls
                if "tool_calls" in d and d["tool_calls"]:
                    tool_calls.extend(d["tool_calls"])

            # 提取普通内容（增量累积）
            if "choices" in event:
                for choice in event["choices"]:
                    delta = choice.get("delta", {})
                    if "content" in delta and delta["content"]:
                        content += delta["content"]
                    if "reasoning_content" in delta and delta["reasoning_content"]:
                        thinking += delta["reasoning_content"]
                    # 提取 tool_calls
                    if "tool_calls" in delta and delta["tool_calls"]:
                        tool_calls.extend(delta["tool_calls"])

                    # Qwen 特有格式：思考内容在 extra.summary_thought.content 中
                    extra = delta.get("extra", {})
                    if extra:
                        summary_thought = extra.get("summary_thought", {})
                        if summary_thought and "content" in summary_thought:
                            thought_content = summary_thought["content"]
                            if isinstance(thought_content, list):
                                thinking += "".join(thought_content)
                            else:
                                thinking += str(thought_content)

                    # Qwen 特有格式：工具调用在 function_call 中
                    function_call = delta.get("function_call", {})
                    if function_call and function_call.get("name"):
                        # 构建完整的工具调用参数
                        func_name = function_call.get("name")
                        func_args = function_call.get("arguments", "")
                        # 查找是否已有相同 function_id 的工具调用
                        func_id = delta.get("function_id", "")
                        existing_tc = None
                        for tc in tool_calls:
                            if tc.get("id") == func_id:
                                existing_tc = tc
                                break
                        if existing_tc:
                            # 追加参数
                            existing_tc["function"]["arguments"] += func_args
                        else:
                            # 新建工具调用
                            tool_calls.append({
                                "id": func_id or f"call_{len(tool_calls)}",
                                "type": "function",
                                "function": {
                                    "name": func_name,
                                    "arguments": func_args
                                }
                            })
    except json.JSONDecodeError:
        pass

    return content, thinking, tool_calls


def _parse_tool_calls_from_content(content: str) -> tuple[str, list[dict]]:
    """
    从模型输出中解析工具调用（使用 ```tool_call 格式）。
    返回: (清理后的内容, tool_calls列表)
    """
    import re
    tool_calls = []
    # 匹配 ```tool_call ... ``` 块
    pattern = r'```tool_call\s*(\{.*?\})\s*```'
    matches = re.findall(pattern, content, re.DOTALL)

    for i, match in enumerate(matches):
        try:
            tool_data = json.loads(match)
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {
                    "name": tool_data.get("name", ""),
                    "arguments": json.dumps(tool_data.get("arguments", {}))
                }
            })
        except json.JSONDecodeError:
            logger.warning(f"无法解析工具调用: {match}")
            continue

    # 移除工具调用块，保留其他内容
    cleaned_content = re.sub(pattern, '', content, flags=re.DOTALL).strip()

    return cleaned_content, tool_calls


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
    tools = body.get("tools", None)

    # feature_config 相关参数（默认禁用思考）
    thinking_enabled = body.get("thinking_enabled", False)
    auto_thinking = body.get("auto_thinking", False)
    thinking_mode = body.get("thinking_mode", "Disabled")  # Auto, Enabled, Disabled
    thinking_format = body.get("thinking_format", "summary")  # summary, raw
    auto_search = body.get("auto_search", False)
    research_mode = body.get("research_mode", "normal")  # normal, deep

    if not messages:
        raise HTTPException(status_code=400, detail="No messages provided")

    model_ids = [m["id"] for m in available_models]
    if model not in model_ids:
        raise HTTPException(status_code=400, detail=f"Model '{model}' not available. Available: {model_ids}")

    client = await pool.get_client()
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:29]}"

    # 构建 feature_config
    feature_config = {
        "thinking_enabled": thinking_enabled,
        "output_schema": "phase",
        "research_mode": research_mode,
        "auto_thinking": auto_thinking,
        "thinking_mode": thinking_mode,
        "thinking_format": thinking_format,
        "auto_search": auto_search
    }

    if stream:
        return StreamingResponse(
            _stream_response(client, model, messages, completion_id, temperature, feature_config, tools),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    else:
        result = None
        async for r in client.send_message(
            model, messages, stream=False, temperature=temperature,
            feature_config=feature_config, tools=tools
        ):
            result = r

        if not result:
            raise HTTPException(status_code=500, detail="No response from model")

        content = result.get("content", "")
        thinking = result.get("thinking", "")
        tool_calls = result.get("tool_calls", [])

        # 从内容中解析工具调用
        cleaned_content, parsed_tool_calls = _parse_tool_calls_from_content(content)

        # 合并工具调用
        all_tool_calls = tool_calls + parsed_tool_calls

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
                        "content": cleaned_content,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        if thinking:
            resp["choices"][0]["message"]["reasoning_content"] = thinking
        if all_tool_calls:
            resp["choices"][0]["message"]["tool_calls"] = all_tool_calls
            resp["choices"][0]["finish_reason"] = "tool_calls"

        return JSONResponse(resp)


async def _stream_response(client: Qwen, model: str, messages: list, completion_id: str, temperature: float, feature_config: dict, tools: list = None):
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

    # 累积完整内容用于解析工具调用
    full_content = ""
    full_thinking = ""
    full_tool_calls = []

    async for event_str in client.send_message(
        model, messages, stream=True, temperature=temperature,
        feature_config=feature_config, tools=tools
    ):
        logger.debug(event_str)
        content, thinking, tool_calls = _extract_content(event_str)

        # 累积内容
        full_content += content
        full_thinking += thinking
        full_tool_calls.extend(tool_calls)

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

        if tool_calls:
            tool_chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {"tool_calls": tool_calls}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(tool_chunk)}\n\n"

    # 流结束后，从完整内容中解析工具调用
    cleaned_content, parsed_tool_calls = _parse_tool_calls_from_content(full_content)

    # 如果解析出了工具调用，发送工具调用 chunk
    if parsed_tool_calls:
        # 先发送清理后的内容（如果有）
        if cleaned_content and cleaned_content != full_content:
            # 已经在流中发送过了，这里不再重复
            pass

        # 发送工具调用
        tool_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"tool_calls": parsed_tool_calls}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(tool_chunk)}\n\n"

        # 发送结束 chunk（工具调用）
        stop_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        }
        yield f"data: {json.dumps(stop_chunk)}\n\n"
    else:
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
