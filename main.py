"""主应用"""
import asyncio
import json
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

import config
import model_metadata
from admin import router as admin_router
from providers import QwenProvider, XiaomiProvider, EaiChatProvider, JiekouProvider, ZenmuxProvider, PuterProvider, GeminiProvider, TabbitProvider, CustomProvider, ModelScopeProvider
from rate_limiter import RateLimiter, ModelClientPool, NoAvailableAccountError
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic, map_reasoning_effort_to_qwen, normalize_legacy_thinking_mode, derive_auto_thinking_from_mode
from rd import JdbcClient
from db import PostgresClient
BASE_DIR = Path(__file__).resolve().parent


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
    await model_metadata.init_cache()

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

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.include_router(admin_router)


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
    if not config.Config.api_keys_enabled():
        return True

    if not api_key:
        raise HTTPException(status_code=401, detail="缺少 API Key")

    apikey = config.Config.get_api_key_config(api_key, include_disabled=True)
    if not apikey:
        raise HTTPException(status_code=401, detail="无效的 API Key")

    if apikey and apikey.get("disabled"):
        raise HTTPException(status_code=403, detail="API Key 已被禁用")

    # 检查速率限制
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


async def _acquire_api_key_limit(request: Request, api_key: str | None) -> None:
    if api_key and config.Config.api_keys_enabled():
        request.state.api_key_limit_lease = await RateLimiter.acquire(api_key)


async def _release_api_key_limit(request: Request) -> None:
    lease = getattr(request.state, "api_key_limit_lease", None)
    if lease:
        request.state.api_key_limit_lease = None
        await RateLimiter.release(lease)


async def _record_api_key_usage(api_key: str | None, usage: dict) -> None:
    if api_key:
        await RateLimiter.record_usage(api_key, usage.get("total_tokens", 0))


def _context_budget_parts(body: dict) -> list[tuple[str, object]]:
    parts = [("system", body.get("system")), ("tools", body.get("tools"))]
    for idx, message in enumerate(body.get("messages") or []):
        if isinstance(message, dict):
            parts.append((f"messages[{idx}].content", message.get("content")))
            if message.get("tool_calls"):
                parts.append((f"messages[{idx}].tool_calls", message.get("tool_calls")))
    return parts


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


def _model_context_info(model: str) -> dict | None:
    model_info = ModelClientPool.get_model_info(model)
    if not config.Config.is_model_group(model):
        return model_info
    members = config.Config.get_model_group_models(model)
    member_infos = [ModelClientPool.get_model_info(m) for m in members]
    member_infos = [m for m in member_infos if m]
    if not member_infos:
        return model_info
    result = dict(model_info or {})
    max_tokens = [m.get("max_tokens") for m in member_infos if m.get("max_tokens")]
    max_context_tokens = [m.get("max_context_tokens") for m in member_infos if m.get("max_context_tokens")]
    if max_tokens:
        result["max_tokens"] = min(max_tokens)
    if max_context_tokens:
        result["max_context_tokens"] = min(max_context_tokens)
    return result


def _validate_context_budget_for_parts(model: str, parts: list[tuple[str, object]], max_context_tokens: int, requested_max_tokens: int = 0):
    part_tokens = {name: _estimate_request_part_tokens(model, value) for name, value in parts if value is not None}
    prompt_tokens = sum(part_tokens.values())
    total_tokens = prompt_tokens + (requested_max_tokens or 0)
    if max_context_tokens and total_tokens > max_context_tokens:
        raise HTTPException(
            status_code=400,
            detail=f"context tokens ({total_tokens}) 超过模型上下文上限 ({max_context_tokens})",
        )


def _validate_chat_request(body: dict, api_key: str | None = None):
    """校验 chat 请求的 model、messages、max_tokens 参数，返回 (model, messages)"""
    model = body.get("model")
    if not model:
        logger.warning("缺少 model 参数")
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    messages = body.get("messages")
    if not messages:
        logger.warning("缺少 messages 参数")
        raise HTTPException(status_code=400, detail="缺少 messages 参数")

    api_key_name = _api_key_name(api_key)
    if config.Config.is_model_group(model) and not config.Config.model_group_allows_api_key(model, api_key, api_key_name):
        raise HTTPException(status_code=403, detail=f"API Key 无权使用模型组 '{model}'")

    requested_max_tokens = _request_max_tokens(body)
    model_info = _model_context_info(model)
    if model_info:
        model_max_tokens = model_info.get("max_tokens")
        if model_max_tokens and requested_max_tokens and requested_max_tokens > model_max_tokens:
            logger.debug(body)
            logger.warning(f"max_tokens 超限: model={model}, requested={requested_max_tokens}, model_max={model_max_tokens}")
            raise HTTPException(
                status_code=400,
                detail=f"max_tokens ({requested_max_tokens}) 超过模型上限 ({model_max_tokens})"
            )
        max_context_tokens = model_info.get("max_context_tokens") or 0
        _validate_context_budget_for_parts(model, _context_budget_parts(body), max_context_tokens, requested_max_tokens)

    return model, messages


async def _log_request(data: dict):
    try:
        await PostgresClient.insert_request_log(data)
    except Exception as e:
        logger.warning(f"写入请求日志失败: {e}")


def _schedule_log_request(data: dict):
    asyncio.create_task(_log_request(data))


def _api_key_name(api_key: str | None) -> str:
    if not api_key:
        return ""
    cfg = config.Config.get_api_key_config(api_key) or {}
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


def _stream_response_headers() -> dict:
    return {
        "content-type": "text/event-stream; charset=utf-8",
        "cache-control": "no-cache",
        "connection": "keep-alive",
        "x-accel-buffering": "no",
    }


def _duration_ms(start: float) -> int:
    return max(1, int(round((time.time() - start) * 1000)))


def _retry_path_first_token_ms(retry_path: list[dict]) -> int | None:
    if not retry_path:
        return None
    for item in reversed(retry_path):
        value = item.get("ttft_ms")
        if value is not None:
            return max(1, int(value))
    return None


def _retry_path_router_request_body(retry_path: list[dict]):
    if retry_path:
        return retry_path[-1].get("router_request_body")
    return None


def _retry_path_router_response_body(retry_path: list[dict]):
    if retry_path:
        return retry_path[-1].get("router_response_body")
    return None


def _append_limited_router_response(route_info: dict, body, limit: int = 20) -> None:
    if body is None:
        return
    if isinstance(body, str) and len(body) > 20000 and not config.Config.system_debug_enabled():
        body = body[:20000] + "...[truncated]"
    items = route_info.setdefault("router_response_body", [])
    if isinstance(items, list):
        if config.Config.system_debug_enabled() or len(items) < limit:
            items.append(body)
        elif len(items) == limit:
            items.append("...[truncated]")
    else:
        route_info["router_response_body"] = body


def _upstream_response_headers(retry_path: list[dict]) -> dict:
    if retry_path:
        return retry_path[-1].get("response_headers") or {}
    return {}


def _upstream_status(retry_path: list[dict]) -> str | None:
    if not retry_path:
        return None
    last = retry_path[-1] or {}
    status = last.get("upstream_status")
    if status:
        return str(status)
    headers = last.get("response_headers") or {}
    status = headers.get(":status")
    return str(status) if status else None


_BUILTIN_TOKENIZER_RULES = [
    {
        "name": "OpenAI-like",
        "enabled": True,
        "pattern": r"^(gpt|o[134]|chatgpt)-",
        "type": "tiktoken",
        "encoding": "cl100k_base",
    },
]
_DEFAULT_TOKENIZER_RULE = {"type": "chars", "chars_per_token": 2}


def _tokenizer_rules() -> list[dict]:
    custom_rules = config.Config.get_tokenizer_rules()
    rules = custom_rules if isinstance(custom_rules, list) else []
    return [*rules, *_BUILTIN_TOKENIZER_RULES]


def _resolve_tokenizer_rule(model: str) -> dict:
    model = model or ""
    for rule in _tokenizer_rules():
        if not isinstance(rule, dict) or rule.get("enabled") is False:
            continue
        pattern = str(rule.get("pattern") or "")
        if not pattern:
            continue
        try:
            if re.search(pattern, model):
                return rule
        except re.error as e:
            logger.warning(f"tokenizer 规则正则无效: name={rule.get('name')}, pattern={pattern}, error={e}")
            continue
    return dict(_DEFAULT_TOKENIZER_RULE)


def _estimate_chars_tokens(text: str, rule: dict) -> int:
    try:
        chars_per_token = float(rule.get("chars_per_token") or 2)
    except (TypeError, ValueError):
        chars_per_token = 2
    if chars_per_token <= 0:
        chars_per_token = 2
    return max(1, int((len(text) + chars_per_token - 1) // chars_per_token))


def _estimate_tiktoken_tokens(text: str, rule: dict) -> int | None:
    try:
        import tiktoken
    except ImportError:
        return None
    encoding_name = str(rule.get("encoding") or "cl100k_base")
    try:
        encoding = tiktoken.get_encoding(encoding_name)
    except Exception as e:
        logger.warning(f"tiktoken encoding 不可用: encoding={encoding_name}, error={e}")
        return None
    return len(encoding.encode(text))


def _estimate_request_part_tokens(model: str, value) -> int:
    text = _content_to_text(value)
    if not text:
        return 0
    rule = _resolve_tokenizer_rule(model)
    if rule.get("type") == "tiktoken":
        tokens = _estimate_tiktoken_tokens(text, rule)
        if tokens is not None:
            return max(1, tokens)
    return _estimate_chars_tokens(text, rule)


def _estimate_tokens_from_text(text: str) -> int:
    return _estimate_request_part_tokens("", text)


def _content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or item.get("input") or ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def _estimate_usage(request_body: dict | None, response_body: dict | None) -> dict:
    prompt_text = ""
    if isinstance(request_body, dict):
        prompt_text += _content_to_text(request_body.get("system"))
        for message in request_body.get("messages") or []:
            if isinstance(message, dict):
                prompt_text += "\n" + _content_to_text(message.get("content"))
                if message.get("tool_calls"):
                    prompt_text += "\n" + json.dumps(message.get("tool_calls"), ensure_ascii=False)
        if request_body.get("tools"):
            prompt_text += "\n" + json.dumps(request_body.get("tools"), ensure_ascii=False)

    completion_text = ""
    if isinstance(response_body, dict):
        choices = response_body.get("choices") or []
        if choices:
            message = (choices[0] or {}).get("message") or {}
            completion_text += _content_to_text(message.get("content"))
            completion_text += _content_to_text(message.get("reasoning_content"))
            if message.get("tool_calls"):
                completion_text += "\n" + json.dumps(message.get("tool_calls"), ensure_ascii=False)
        for block in response_body.get("content") or []:
            if isinstance(block, dict):
                completion_text += _content_to_text(block.get("text") or block.get("content") or block.get("input"))

    prompt = _estimate_tokens_from_text(prompt_text)
    completion = _estimate_tokens_from_text(completion_text)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion, "cached_tokens": 0, "cache_creation_tokens": 0}


def _usage(result: dict, request_body: dict | None = None) -> dict:
    usage = result.get("usage") or {}
    prompt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cached = int(usage.get("cached_tokens") or usage.get("prompt_tokens_details", {}).get("cached_tokens") or 0)
    cache_creation = int(usage.get("cache_creation_tokens") or usage.get("cache_creation_input_tokens") or usage.get("prompt_tokens_details", {}).get("cache_creation_input_tokens") or 0)
    total = int(usage.get("total_tokens") or prompt + completion)
    if total <= 0 and request_body is not None:
        return _estimate_usage(request_body, result)
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total, "cached_tokens": cached, "cache_creation_tokens": cache_creation}


def _zero_usage() -> dict:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "cache_creation_tokens": 0}


def _stream_payloads(chunk) -> list[dict]:
    if isinstance(chunk, dict):
        return [chunk]
    if not isinstance(chunk, str):
        return []
    payloads = []
    for line in chunk.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            payloads.append(json.loads(payload))
        except json.JSONDecodeError:
            continue
    return payloads


def _usage_from_stream_chunk(chunk) -> dict | None:
    for data in _stream_payloads(chunk):
        usage = data.get("usage")
        if usage:
            return usage
    return None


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
            summary["usage"] = data["usage"]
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
    retry_path = []
    try:
        async for r in stream_gen:
            if isinstance(r, dict) and "_retry_path" in r:
                retry_path = r.get("_retry_path") or []
                continue
            result = r
    except Exception as e:
        if retry_path:
            setattr(e, "_retry_path", retry_path)
        raise
    if not result:
        raise HTTPException(status_code=500, detail="模型无响应")
    first_token_ms = _retry_path_first_token_ms(retry_path)
    if isinstance(result, dict):
        if retry_path:
            result["_retry_path"] = retry_path
        if first_token_ms is not None:
            result["_first_token_ms"] = first_token_ms
    return result


@app.get("/v1/models")
@app.get("/models")
async def list_models():
    """获取模型列表 —— 直接返回内存里聚合好的 _models，id 即 provider_models.model_id。"""
    return ModelClientPool.get_models_response()


def _build_openai_kwargs(body: dict) -> dict:
    """从请求体构建统一的 OpenAI kwargs"""
    message_feature_config = {}
    for message in reversed(body.get("messages") or []):
        feature_config = message.get("feature_config") if isinstance(message, dict) else None
        if isinstance(feature_config, dict):
            message_feature_config = feature_config
            break

    reasoning_effort = body.get("reasoning_effort")
    thinking_config = body.get("thinking") if isinstance(body.get("thinking"), dict) else None
    thinking_budget = body.get("thinking_budget", message_feature_config.get("thinking_budget"))

    if reasoning_effort is not None and str(reasoning_effort).strip() != "":
        mapped = map_reasoning_effort_to_qwen(reasoning_effort)
        thinking_enabled = mapped["thinking_enabled"]
        thinking_mode = mapped["thinking_mode"]
        auto_thinking = mapped["auto_thinking"]
    elif thinking_config:
        thinking_enabled = thinking_config.get("type") == "enabled"
        thinking_mode = "Thinking" if thinking_enabled else "Fast"
        auto_thinking = False
        thinking_budget = thinking_config.get("budget_tokens", thinking_budget)
    else:
        legacy_mode = body.get("thinking_mode", message_feature_config.get("thinking_mode"))
        explicit_thinking_enabled = body.get("thinking_enabled", message_feature_config.get("thinking_enabled"))
        explicit_auto_thinking = body.get("auto_thinking", message_feature_config.get("auto_thinking"))
        if legacy_mode is not None:
            thinking_mode = normalize_legacy_thinking_mode(legacy_mode)
        elif explicit_auto_thinking is True:
            thinking_mode = "Auto"
        elif explicit_thinking_enabled is True:
            thinking_mode = "Thinking"
        else:
            thinking_mode = "Fast"
        thinking_enabled = explicit_thinking_enabled if explicit_thinking_enabled is not None else thinking_mode != "Fast"
        auto_thinking = explicit_auto_thinking if explicit_auto_thinking is not None else derive_auto_thinking_from_mode(thinking_mode)

    kwargs = {
        "temperature": body.get("temperature"),
        "max_tokens": body.get("max_tokens"),
        "tools": body.get("tools"),
        "thinking_enabled": thinking_enabled,
        "auto_thinking": auto_thinking,
        "thinking_mode": thinking_mode,
        "thinking_format": body.get("thinking_format", message_feature_config.get("thinking_format", "summary")),
        "auto_search": body.get("auto_search", message_feature_config.get("auto_search", False)),
        "research_mode": body.get("research_mode", message_feature_config.get("research_mode", "normal")),
    }
    if kwargs["temperature"] is None:
        kwargs.pop("temperature")
    if reasoning_effort is not None and str(reasoning_effort).strip() != "":
        kwargs["reasoning_effort"] = reasoning_effort
    if thinking_budget is not None:
        kwargs["thinking_budget"] = thinking_budget

    if body.get("stop_sequences") is not None and body.get("stop") is None:
        kwargs["stop"] = body.get("stop_sequences")

    # 透传可选采样和客户端控制参数（供兼容渠道使用）
    for key in (
        'tool_choice', 'top_p', 'top_k', 'stop', 'metadata', 'service_tier', 'container',
        'context_management', 'mcp_servers', 'frequency_penalty', 'presence_penalty',
        'repetition_penalty', 'min_p', 'top_a'
    ):
        val = body.get(key)
        if val is not None:
            kwargs[key] = val
    return kwargs


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request, authorization: Optional[str] = Header(None)):
    """聊天补全"""

    api_key = await _extract_api_key(request, authorization)
    request_headers = _sanitize_headers(request.headers)

    body = await request.json()
    model, messages = _validate_chat_request(body, api_key)
    await _acquire_api_key_limit(request, api_key)

    stream = body.get("stream", False)
    kwargs = _build_openai_kwargs(body)

    request_id = f"req_{uuid.uuid4().hex[:12]}_{int(time.time()*1000)}"
    kwargs["request_id"] = request_id
    start_time = time.time()
    stream_gen = _chat_with_retry(model, messages, stream, api_key=api_key, api_key_name=_api_key_name(api_key), **kwargs)

    if stream:
        response_headers = _stream_response_headers()

        async def logging_stream():
            retry_path = []
            status = "ok"
            error = ""
            usage_info = None
            response_summary = _new_stream_summary()
            response_body = _new_stream_log_body()
            skip_log = False
            try:
                async for chunk in stream_gen:
                    if isinstance(chunk, dict) and "_retry_path" in chunk:
                        retry_path = chunk.get("_retry_path") or []
                        continue
                    _append_stream_summary(response_summary, chunk)
                    _append_stream_log_body(response_body, chunk)
                    yield chunk
            except Exception as e:
                status = "error"
                error = str(e)
                if isinstance(e, NoAvailableAccountError):
                    skip_log = True
                raise
            finally:
                if skip_log:
                    await _release_api_key_limit(request)
                    return
                usage_body = _stream_summary_to_openai_response(model, response_summary) or {}
                log_response_body = usage_body or response_body
                first_token_ms = _retry_path_first_token_ms(retry_path)
                log_data = {
                    "request_id": request_id,
                    "parent_request_id": kwargs.get("parent_request_id"),
                    "created_at": start_time,
                    "api_key": api_key,
                    "api_key_name": _api_key_name(api_key),
                    "provider_name": retry_path[-1].get("provider") if retry_path else None,
                    "account_username": retry_path[-1].get("account") if retry_path else None,
                    "model": model,
                    "endpoint": "/v1/chat/completions",
                    "success": status == "ok",
                    "status": status,
                    "stream": True,
                    "duration_ms": _duration_ms(start_time),
                    "first_token_ms": first_token_ms,
                    "retry_path": retry_path,
                    "request_body": body,
                    "router_request_body": _retry_path_router_request_body(retry_path),
                    "router_response_body": _retry_path_router_response_body(retry_path),
                    "response_body": log_response_body,
                    "request_headers": request_headers,
                    "response_headers": _upstream_response_headers(retry_path),
            "upstream_status": _upstream_status(retry_path),
                    "error": error,
                }
                log_data.update(_zero_usage() if status != "ok" else _usage(usage_body, body))
                await _record_api_key_usage(api_key, log_data)
                await _release_api_key_limit(request)
                _schedule_log_request(log_data)

        return StreamingResponse(
            logging_stream(),
            media_type="text/event-stream",
            headers=response_headers,
        )

    try:
        result = await _collect_non_stream_result(stream_gen)
    except NoAvailableAccountError:
        # acquisition 失败，未发起上游请求；不写日志，直接抛给客户端
        await _release_api_key_limit(request)
        raise
    except Exception as e:
        retry_path = getattr(e, "_retry_path", []) or []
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
            "success": False,
            "status": "error",
            "stream": False,
            "duration_ms": _duration_ms(start_time),
            "retry_path": retry_path,
            "request_body": body,
            "router_request_body": _retry_path_router_request_body(retry_path),
            "router_response_body": _retry_path_router_response_body(retry_path),
            "response_body": {"error": str(e)},
            "request_headers": request_headers,
            "response_headers": _upstream_response_headers(retry_path),
            "upstream_status": _upstream_status(retry_path),
            "error": str(e),
        })
        await _release_api_key_limit(request)
        raise

    retry_path = result.pop("_retry_path", []) if isinstance(result, dict) else []
    first_token_ms = result.pop("_first_token_ms", None) if isinstance(result, dict) else None

    usage_for_stats = _usage(result, body)
    await _record_api_key_usage(api_key, usage_for_stats)
    if api_key:
        update_token_stats(
            api_key,
            usage_for_stats.get("prompt_tokens", 0),
            usage_for_stats.get("completion_tokens", 0)
        )
        if retry_path:
            routed_model = retry_path[-1].get("routed_model", model)
            await ModelClientPool.record_token_usage(
                routed_model,
                retry_path[-1].get("provider"),
                retry_path[-1].get("account"),
                usage_for_stats.get("total_tokens", 0)
            )
        _add_recent_log(api_key, model, "/v1/chat/completions", "ok",
                        usage_for_stats.get("prompt_tokens", 0),
                        usage_for_stats.get("completion_tokens", 0))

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
        "duration_ms": _duration_ms(start_time),
        "first_token_ms": first_token_ms,
        **usage_for_stats,
        "retry_path": retry_path,
        "request_body": body,
        "router_request_body": _retry_path_router_request_body(retry_path),
        "router_response_body": _retry_path_router_response_body(retry_path),
        "response_body": result,
        "request_headers": request_headers,
        "response_headers": _upstream_response_headers(retry_path),
            "upstream_status": _upstream_status(retry_path),
    })

    await _release_api_key_limit(request)
    return JSONResponse(result)


async def _chat_with_retry(model, messages, stream, api_key: str | None = None, api_key_name: str | None = None, chat_method: str = "chat", **kwargs):
    """带 429 自动切换账号的 chat 请求

    ``chat_method`` 默认 ``"chat"``（OpenAI SSE 输出）；当端点需要 anthropic 原生输出时
    传入 ``"chat_anthropic"``，由 BaseProvider.chat_anthropic 决定同协议直通或跨协议转换。
    """
    route = config.Config.resolve_model_route(model, api_key, api_key_name)
    route_entries = route.get("entries") if route and isinstance(route.get("entries"), list) else []
    route_provider = route_entries[0].get("provider") if route_entries and isinstance(route_entries[0], dict) else (route.get("provider") if route else None)
    model_providers = ModelClientPool.get_model_providers(model)
    if not model_providers and config.Config.is_model_group(model):
        for group_model in config.Config.get_model_group_models(model):
            model_providers = ModelClientPool.get_model_providers(group_model)
            if model_providers:
                break
    retry_provider = route_provider or (model_providers[0] if model_providers else model)
    max_retries = max(0, config.Config.get_provider_retry_count(retry_provider))
    total_attempts = max_retries + 1
    tried_accounts = []
    retry_path = []
    last_error = None

    client = None
    account_client = None
    for retry_count in range(total_attempts):
        provider_name = None
        username = None
        route_info = {}
        try:
            client, provider_name, account_client = await ModelClientPool.acquire_client_with_provider(model, tried_accounts, messages, route, api_key)
            username = getattr(client, 'username', None)
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info["retry"] = retry_count
            attempt_start = time.time()
            ttft_recorded = False
            upstream_headers = {}

            def response_headers_callback(headers):
                upstream_headers.clear()
                upstream_headers.update(_sanitize_headers(headers))
                status = upstream_headers.get(":status") or (headers or {}).get(":status")
                if status:
                    route_info["upstream_status"] = str(status)
                route_info["response_headers"] = dict(upstream_headers)

            def router_request_body_callback(payload):
                route_info["router_request_body"] = payload

            def router_response_body_callback(payload):
                _append_limited_router_response(route_info, payload)

            attempt_kwargs = dict(kwargs)
            attempt_kwargs["response_headers_callback"] = response_headers_callback
            attempt_kwargs["router_request_body_callback"] = router_request_body_callback
            attempt_kwargs["router_response_body_callback"] = router_response_body_callback
            logger.info(f"[重试调度._chat_with_retry] >>调用渠道 model={model}, provider={provider_name}, account={username}, attempt={retry_count + 1}/{total_attempts}, chat_method={chat_method}")
            chat_callable = getattr(client, chat_method)
            public_model_id = route_info.get("routed_model") or model
            upstream_model_id = ModelClientPool.resolve_upstream_id(provider_name, public_model_id)
            route_info["public_model_id"] = public_model_id
            route_info["upstream_model_id"] = upstream_model_id
            async for chunk in chat_callable(upstream_model_id, messages, stream=stream, **attempt_kwargs):
                if stream and not ttft_recorded and chunk:
                    ttft_ms = _duration_ms(attempt_start)
                    ModelClientPool.record_channel_ttft(provider_name, username, public_model_id, ttft_ms)
                    route_info["ttft_ms"] = ttft_ms
                    ttft_recorded = True
                yield chunk
            if upstream_headers:
                route_info["response_headers"] = dict(upstream_headers)
            route_info["status"] = "success"
            retry_path.append(route_info)
            yield {"_retry_path": retry_path}
            logger.info(f"[重试调度._chat_with_retry] <<渠道返回 model={model}, provider={provider_name}, completed successfully")
            return
        except NoAvailableAccountError:
            # acquisition 阶段失败：没碰到上游，重试无意义；直接抛给客户端，不写日志
            raise
        except HTTPException as e:
            last_error = e
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                ModelClientPool.record_channel_failure(provider_name, username, str(e.detail))
                route_info["status"] = "error"
                route_info["error"] = str(e.detail)
                route_info["upstream_status"] = str(e.status_code)
                if route_info and route_info not in retry_path:
                    retry_path.append(route_info)
            else:
                # acquisition 阶段就失败：补一条占位的 retry_path，避免重试链断档
                retry_path.append({
                    "provider": None,
                    "account": None,
                    "requested_model": model,
                    "routed_model": model,
                    "retry": retry_count,
                    "status": "error",
                    "error": str(e.detail),
                    "upstream_status": str(e.status_code),
                })
            is_rate_limit = e.status_code == 429 or (provider_name and e.status_code in config.Config.get_rate_limit_status_codes(provider_name))
            if client is not None:
                tried_accounts.append((provider_name, username))
                pool = ModelClientPool.get_provider_pool(provider_name)
                if pool:
                    kind = pool.handle_response_error(username, e.status_code)
                    if kind:
                        logger.info(f"[重试调度._chat_with_retry] 账号 {username} 遇到 {e.status_code} ({kind})，切换账号重试 (attempt={retry_count + 1}/{total_attempts})")
            # 任何上游错误（限频/异常）都触发重试；retry 耗尽后由循环外统一包装
            continue
        except Exception as e:
            if provider_name:
                route_info.setdefault("provider", provider_name)
                route_info.setdefault("account", username)
                route_info.setdefault("requested_model", model)
                route_info.setdefault("routed_model", route_info.get("routed_model") or model)
                route_info.setdefault("retry", retry_count)
                ModelClientPool.record_channel_failure(provider_name, username, str(e))
                route_info["status"] = "error"
                route_info["error"] = str(e)
                if route_info and route_info not in retry_path:
                    retry_path.append(route_info)
            yield {"_retry_path": retry_path}
            raise
        finally:
            if account_client is not None:
                await account_client.release()
                account_client = None
                client = None

    if retry_path:
        yield {"_retry_path": retry_path}
    # 重试耗尽：上游错误保留为限流包装；无可用账号返回服务不可用
    if last_error is not None:
        if isinstance(last_error, HTTPException):
            last_provider = retry_path[-1].get("provider") if retry_path else None
            rate_codes = set(config.Config.get_rate_limit_status_codes(last_provider)) | {429}
            is_rate_limit = last_error.status_code in rate_codes
            detail = {
                "upstream_status": last_error.status_code,
                "message": str(last_error.detail),
                "retries": max_retries,
                "kind": "rate_limit" if is_rate_limit else "exception",
            }
            raise HTTPException(status_code=429, detail=detail)
        raise last_error
    raise HTTPException(status_code=503, detail="所有账号均不可用")


@app.post("/v1/messages")
@app.post("/messages")
async def anthropic_messages(request: Request, authorization: Optional[str] = Header(None)):
    """Anthropic Messages API 兼容接口"""

    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)

    body = await request.json()
    model, _ = _validate_chat_request(body, api_key)
    await _acquire_api_key_limit(request, api_key)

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

    # 原始 anthropic body —— 同协议（anthropic→anthropic）渠道直接用，避免转换丢字段
    full_kwargs["_raw_anthropic_body"] = body

    stream = body.get("stream", False)

    # 转换后的实际请求统计
    actual_msg_count = len(openai_messages)
    actual_tools_count = len(full_kwargs.get('tools') or [])
    logger.info(f"[API.anthropic_messages] <<转换后请求>> model={model}, stream={stream}, "
                f"actual_msg_count={actual_msg_count} (客户端={client_msg_count}), "
                f"actual_tools_count={actual_tools_count}, "
                f"thinking_enabled={full_kwargs.get('thinking_enabled')}, thinking_mode={full_kwargs.get('thinking_mode')}, max_tokens={full_kwargs.get('max_tokens')}")

    request_id = f"req_{uuid.uuid4().hex[:12]}_{int(time.time()*1000)}"
    full_kwargs["request_id"] = request_id
    start_time = time.time()
    # chat_method=chat_anthropic：BaseProvider.chat_anthropic 决定同协议直通或跨协议转换
    # openai_messages 仅在跨协议路径被使用；同协议路径读取 kwargs._raw_anthropic_body
    anthropic_stream = _chat_with_retry(model, openai_messages, stream, api_key=api_key, api_key_name=_api_key_name(api_key), chat_method="chat_anthropic", **full_kwargs)

    if stream:
        response_headers = _stream_response_headers()
        retry_path = []
        status = "ok"
        error = ""
        response_body = _new_stream_log_body()
        captured_usage: dict | None = None
        captured_message_id: str | None = None
        skip_log = False

        async def anthropic_stream_with_error():
            nonlocal status, error, retry_path, captured_usage, captured_message_id, skip_log
            chunk_count = 0
            try:
                async for chunk in anthropic_stream:
                    if isinstance(chunk, dict):
                        if "_retry_path" in chunk:
                            retry_path = chunk.get("_retry_path") or []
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
                    _append_stream_log_body(response_body, chunk)
                    yield chunk
                logger.info(f"[anthropic_stream] passthrough completed, total_chunks={chunk_count}, usage={captured_usage}, message_id={captured_message_id}")
            except Exception as e:
                status = "error"
                error = str(e)
                if isinstance(e, NoAvailableAccountError):
                    skip_log = True
                logger.error(f"[anthropic_stream] error after {chunk_count} chunks: {type(e).__name__}: {e}")
                logger.exception(e)
                from message_utils import make_anthropic_sse_event
                error_event = make_anthropic_sse_event("error", {
                    "type": "error",
                    "error": {"type": "api_error", "message": str(e)}
                })
                _append_stream_log_body(response_body, error_event)
                yield error_event
            finally:
                if skip_log:
                    await _release_api_key_limit(request)
                    return
                usage_body = {"usage": captured_usage} if captured_usage else {}
                log_response_body = response_body
                first_token_ms = _retry_path_first_token_ms(retry_path)
                log_data = {
                    "request_id": request_id,
                    "created_at": start_time,
                    "api_key": api_key,
                    "api_key_name": _api_key_name(api_key),
                    "provider_name": retry_path[-1].get("provider") if retry_path else None,
                    "account_username": retry_path[-1].get("account") if retry_path else None,
                    "model": model,
                    "endpoint": "/v1/messages",
                    "success": status == "ok",
                    "status": status,
                    "stream": True,
                    "duration_ms": _duration_ms(start_time),
                    "first_token_ms": first_token_ms,
                    "retry_path": retry_path,
                    "request_body": body,
                    "router_request_body": _retry_path_router_request_body(retry_path),
                    "router_response_body": _retry_path_router_response_body(retry_path),
                    "response_body": log_response_body,
                    "request_headers": request_headers,
                    "response_headers": _upstream_response_headers(retry_path),
                    "upstream_status": _upstream_status(retry_path),
                    "error": error,
                }
                log_data.update(_zero_usage() if status != "ok" else _usage(usage_body, body))
                await _record_api_key_usage(api_key, log_data)
                await _release_api_key_limit(request)
                _schedule_log_request(log_data)

        return StreamingResponse(
            anthropic_stream_with_error(),
            media_type="text/event-stream",
            headers=response_headers,
        )

    try:
        result = await _collect_non_stream_result(anthropic_stream)
    except NoAvailableAccountError:
        # acquisition 失败，未发起上游请求；不写日志，直接抛给客户端
        await _release_api_key_limit(request)
        raise
    except Exception as e:
        retry_path = getattr(e, "_retry_path", []) or []
        await _log_request({
            "request_id": request_id,
            "created_at": start_time,
            "api_key": api_key,
            "api_key_name": _api_key_name(api_key),
            "provider_name": retry_path[-1].get("provider") if retry_path else None,
            "account_username": retry_path[-1].get("account") if retry_path else None,
            "model": model,
            "endpoint": "/v1/messages",
            "success": False,
            "status": "error",
            "stream": False,
            "duration_ms": _duration_ms(start_time),
            "retry_path": retry_path,
            "request_body": body,
            "router_request_body": _retry_path_router_request_body(retry_path),
            "router_response_body": _retry_path_router_response_body(retry_path),
            "response_body": {"error": str(e)},
            "request_headers": request_headers,
            "response_headers": _upstream_response_headers(retry_path),
            "upstream_status": _upstream_status(retry_path),
            "error": str(e),
        })
        await _release_api_key_limit(request)
        raise
    retry_path = result.pop("_retry_path", []) if isinstance(result, dict) else []
    first_token_ms = result.pop("_first_token_ms", None) if isinstance(result, dict) else None

    # chat_anthropic 非流式返回 {"_passthrough_anthropic": True, "body": ..., "usage": ..., "message_id": ...}
    if isinstance(result, dict) and result.get("_passthrough_anthropic"):
        anthropic_result = result.get("body") or {}
        usage_holder = {"usage": result.get("usage") or {}}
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
            usage_for_stats.get("completion_tokens", 0)
        )
        if retry_path:
            routed_model = retry_path[-1].get("routed_model", model)
            await ModelClientPool.record_token_usage(
                routed_model,
                retry_path[-1].get("provider"),
                retry_path[-1].get("account"),
                usage_for_stats.get("total_tokens", 0)
            )
        _add_recent_log(api_key, model, "/v1/messages", "ok",
                        usage_for_stats.get("prompt_tokens", 0),
                        usage_for_stats.get("completion_tokens", 0))
    await _log_request({
        "request_id": request_id,
        "created_at": start_time,
        "api_key": api_key,
        "api_key_name": _api_key_name(api_key),
        "provider_name": retry_path[-1].get("provider") if retry_path else None,
        "account_username": retry_path[-1].get("account") if retry_path else None,
        "model": model,
        "endpoint": "/v1/messages",
        "success": True,
        "status": "ok",
        "stream": False,
        "duration_ms": _duration_ms(start_time),
        "first_token_ms": first_token_ms,
        **usage_for_stats,
        "retry_path": retry_path,
        "request_body": body,
        "router_request_body": _retry_path_router_request_body(retry_path),
        "router_response_body": _retry_path_router_response_body(retry_path),
        "response_body": anthropic_result,
        "request_headers": request_headers,
        "response_headers": _upstream_response_headers(retry_path),
            "upstream_status": _upstream_status(retry_path),
    })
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
    if not api_key or not config.Config.get_api_key_config(api_key):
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


@app.post("/v1/images/generations")
@app.post("/images/generations")
async def images_generations(request: Request, authorization: Optional[str] = Header(None)):
    """OpenAI 图片生成接口"""

    # 提取 API Key
    api_key = await _extract_api_key(request, authorization)

    body = await request.json()

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")


    prompt = body.get("prompt")
    if not prompt:
        raise HTTPException(status_code=400, detail="缺少 prompt 参数")

    # 获取可用客户端
    await _acquire_api_key_limit(request, api_key)
    client, provider_name, account_client = await ModelClientPool.acquire_client_with_provider(model, api_key=api_key)

    try:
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
    finally:
        await account_client.release()
        await _release_api_key_limit(request)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=config.Config.get_server_host(), port=config.Config.get_server_port())
