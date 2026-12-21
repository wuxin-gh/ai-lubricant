"""LLM 请求面（/v1 全部端点 + 重试编排 + 流工具）。

从 main.py 剪切而来的网关块。两个消费方：

- ``main.py``：内嵌部署时 ``register_on(app)`` 把路由/中间件/异常处理器挂到主 app
  （行为与拆分前完全一致，反向 import 的旧名字全部保留）
- ``llm/gateway/app.py``：独立网关进程（``uvicorn llm.gateway.app:app``）

改写点（相对 main.py 原文）：
1. ``@app.get/.post`` → ``@router.get/.post``（路由对象挂到本模块的 APIRouter）
2. ``@app.middleware("http")`` / ``@app.exception_handler(...)`` → 去掉装饰器，
   由 ``register_on(app)`` 显式注册，保证挂载顺序与拆分前一致
3. 网关进程状态（近期日志 / token 统计）从 ``llm.gateway.recent_log`` import
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

# 与 main.py 同款：把 server/ 注入 sys.path，让平铺 import（config/db/rate_limiter…）可用。
_ROOT = _Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_ROOT))
_SERVER = _ROOT / "server"
if str(_SERVER) not in _sys.path:
    _sys.path.insert(0, str(_SERVER))

from dotenv_loader import load_project_env  # noqa: E402

load_project_env()

from request_reservations import ApiKeyReservation, CandidateReservation
from request_state import RequestContext, AttemptContext, CandidateKey
from providers.base import (
    IncompleteStreamError,
    EmptyNonStreamResponseError,
    is_output_intercepted_error,
    normalize_upstream_error_message,
    ChannelError,
    QuotaExhausted,
)
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import Response, StreamingResponse, JSONResponse, FileResponse, PlainTextResponse
from rate_limiter import (
    RateLimiter,
    ModelClientPool,
    NoAvailableAccountError,
    begin_routing_timing,
    end_routing_timing,
    begin_routing_request_ctx,
    end_routing_request_ctx,
)
from typing import Any, Optional
from db import PostgresClient
from fastapi.exceptions import RequestValidationError
from llm.gateway.recent_log import (  # noqa: E402
    add_recent_log as _add_recent_log,
    recent_logs as _recent_logs_impl,
    update_token_stats,
)
from llm.gateway._helpers import (  # noqa: E402
    _apply_global_request_defaults,
    _apply_request_defaults,
    _build_channel_session_context,
    _catalog_call,
    _merge_default_request_params,
    _request_defaults_from_metadata,
    _unsupported_snapshot_keyword,
)
import aiohttp
from message_utils import anthropic_to_openai_messages, openai_to_anthropic_response, convert_stream_to_anthropic, responses_to_openai_messages, openai_to_responses_response, iter_sse_payloads
import asyncio
import attempt_builder
import base64
from limits.manager import LimitManager, begin_routing_redis_scope, end_routing_redis_scope, routing_redis_state
import compaction_detect
import config
from usage_utils import normalize_usage, usage_value, estimate_usage, fill_usage_with_estimate, set_tokenizer_rules_getter, estimate_request_part_tokens, estimate_request_part_tokens as _estimate_request_part_tokens, estimate_input_tokens, estimate_input_token_parts, request_input_parts, estimate_request_tokens, _estimate_input_tokens_tiered
import hashlib
import json
from loguru import logger
import model_catalog
import model_metadata
from request_log_writer import request_log_writer
from providers.proxy_manager import (
    get_proxy_manager,
    reset_outbound_proxy,
    take_outbound_proxy,
)
from providers import outbound_log
import retry_policy
import time
import uuid
from llm.gateway._helpers import (
    _apply_request_defaults,
    _catalog_call,
    _request_defaults_from_metadata,
)
from fastapi import APIRouter  # noqa: E402

router = APIRouter()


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
    # 顶级 Key（无 parent_id、非 editor）自身的 expires_at 由 _enforce_parent_constraints 兜底校验时
    # 早返回跳过，必须在这里补查，否则顶级 Key 过期了仍可用。
    if apikey.get("expires_at") and float(apikey["expires_at"]) <= time.time():
        raise HTTPException(
            status_code=403,
            detail={"message": "API key has expired.", "code": "api_key_expired"},
        )
    # 子 Key 兜底校验父 Key 的动态状态（停用/过期/累计配额）。editor 路径由
    # _validate_editor_request_context 单独处理，这里对其早返回。
    await _enforce_parent_constraints(apikey)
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
    # 请求级预占只执行一次。幂等句柄统一管理并发释放，内部渠道重试不会重复占用 API Key。
    reservation = await ApiKeyReservation.acquire(
        api_key,
        enabled=bool(api_key and config.Config.api_keys_enabled()),
    )
    request.state.api_key_limit_reservation = reservation


async def _release_api_key_limit(request: Request) -> None:
    reservation = getattr(request.state, "api_key_limit_reservation", None)
    if reservation is None:
        return
    request.state.api_key_limit_reservation = None
    await reservation.release()


async def _recheck_api_key_state(api_key: str | None, is_test: bool = False) -> HTTPException | None:
    """重试期 API-Key 级状态复检：纯内存 + 请求级 ContextVar 快照，零额外 DB。

    API-Key 并发/RPM/RPD 已由请求级 ApiKeyReservation 预占并持有；这里仅复检
    blocked（内存 pubsub 实时）与 disabled/expires_at（入口快照）。usage_limit 属 DB
    聚合型，仅入口检查，不在每个 attempt 重查。

    ``is_test``：管理端测试/探测链路（手动测试 is_test、定时检测 is_probe）的鉴权边界是
    admin session（入口 _require_admin 已校验），传入的 api_key 是 admin-test / admin-check
    这类占位值、本就不在 api_keys 表里。再走一遍面向外部调用方的 Key 校验属于口径错配，
    会在选账号前直接 401「Invalid API key.」且早于日志写入 —— 与「测试只跳过筛选层」一致，
    这里直接放行；两者的差异只在失败后是否记健康度/冻结。
    """
    if is_test:
        return None
    if not api_key or not config.Config.api_keys_enabled():
        return None
    try:
        from rate_limiter import RateLimiter
        subject = RateLimiter._subject(api_key)
        if RateLimiter._is_blocked(subject, time.time()):
            return HTTPException(
                status_code=429,
                detail={
                    "message": TERMINAL_ERROR_MESSAGES["api_key_rate_limit_exceeded"],
                    "code": "api_key_rate_limit_exceeded",
                    "kind": "api_key_rate_limit_exceeded",
                    "retry_after": _retry_after_for_code("api_key_rate_limit_exceeded"),
                },
            )
    except Exception:
        # 复检失败不得把正常请求误伤；入口 acquire 已做硬校验。
        pass
    apikey = await config.Config.get_api_key_config(api_key, include_disabled=True)
    if not apikey:
        return HTTPException(status_code=401, detail={"message": TERMINAL_ERROR_MESSAGES["api_key_invalid"], "code": "api_key_invalid", "kind": "api_key_invalid"})
    if apikey.get("disabled"):
        return HTTPException(status_code=403, detail={"message": TERMINAL_ERROR_MESSAGES["api_key_disabled"], "code": "api_key_disabled", "kind": "api_key_disabled"})
    if apikey.get("expires_at") and float(apikey["expires_at"]) <= time.time():
        return HTTPException(status_code=403, detail={"message": TERMINAL_ERROR_MESSAGES["api_key_expired"], "code": "api_key_expired", "kind": "api_key_expired"})
    return None


def _openai_error(message: str, error_type: str = "invalid_request_error", code: str | None = None, param: str | None = None) -> dict:
    error = {"message": normalize_upstream_error_message(message), "type": error_type, "code": code}
    if param is not None:
        error["param"] = param
    return {"error": error}


# ── API 文档闸门（/docs /redoc /openapi.json）────────────────────────────────
# FastAPI 默认把这三个端点挂在根路径且不带鉴权；公网部署时等于整份接口面公开。
# 开关在管理端「系统设置 → 基础配置 → API 文档」（config.Config.api_docs_enabled），
# 关闭时统一返回 OpenAI 错误信封（走全局 handler 同一形状，code=api_docs_disabled）。
# 离线导出（scripts/export_openapi.py）走 app.openapi() 进程内生成，不受此闸门影响。
_API_DOC_PATHS = ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect", "/redoc/standalone")


def _is_api_doc_path(path: str) -> bool:
    return path in _API_DOC_PATHS or any(path.startswith(p + "/") for p in _API_DOC_PATHS)


async def _api_docs_gate(request, call_next):
    if _is_api_doc_path(request.url.path):
        try:
            enabled = config.Config.api_docs_enabled()
        except Exception:
            enabled = False  # 配置读取失败按关处理：不暴露文档比误暴露安全
        if not enabled:
            return JSONResponse(
                _openai_error(
                    "API 文档未开启：请在管理端「系统设置 → 基础配置 → API 文档」开启后访问。",
                    "permission_error",
                    "api_docs_disabled",
                ),
                status_code=404,
            )
    return await call_next(request)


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


async def openai_http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    # 内部选路错误（NoAvailableAccountError）自带显式业务 code 与 400/429 分流，是内部
    # 事实源——绝不能拿它的中文 detail 文案去撞上游超限特征表（否则「冷却 9 + 窗口 1」
    # 这类混合原因会被 detail 里的窗口字样误判成超限 400）。其余错误走硬编码超限识别：
    # 只有命中时再读开关（普通错误不增加 config store IO）；开关关掉则不归一、原样透传。
    if not isinstance(exc, NoAvailableAccountError):
        canonical = retry_policy.canonicalize_upstream_error(exc.status_code, detail)
        if canonical is not None and config.Config.context_overflow_not_retryable_enabled():
            # 超限统一出口：status=400、type=invalid_request_error、code/message 由分类查表固定，
            # 不来自上游、不加前缀。上游原文只进日志（detail 里保留）。compact/suggested_action
            # 是给第一方客户端（agent 面板/CDP）的机器可读信号：命中即触发/提示压缩。
            if request.url.path in ("/v1/messages", "/messages"):
                body = {"type": "error", "error": {
                    "type": canonical.type, "message": canonical.display_message, "code": canonical.code,
                    "compact": True, "suggested_action": "compact",
                }}
                if canonical.window:
                    body["error"]["context_window"] = canonical.window
                return JSONResponse(body, status_code=canonical.status_code, headers=exc.headers)
            body = _openai_error(canonical.display_message, canonical.type, canonical.code)
            body["error"].update({"compact": True, "suggested_action": "compact"})
            if canonical.window:
                body["error"]["context_window"] = canonical.window
            return JSONResponse(body, status_code=canonical.status_code, headers=exc.headers)
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        normalized_detail = dict(detail)
        normalized_error = dict(normalized_detail["error"])
        if normalized_error.get("message") is not None:
            normalized_error["message"] = normalize_upstream_error_message(str(normalized_error.get("message")))
        normalized_detail["error"] = normalized_error
        return JSONResponse(normalized_detail, status_code=exc.status_code, headers=exc.headers)
    # 渠道额度/积分耗尽（QuotaExhausted）的客户端出口：内部语义不动（403 不重试、
    # 写「额度耗尽」条件态），但客户端一律收 429 + insufficient_quota——403 会被各家
    # 客户端渲染成「令牌失效/无权限」，把「积分用尽」的真因盖掉（2026-11-23 千问 402
    # 实网：上游 402 → 平台 403 → 客户端报令牌失效）。上游原文只进日志/账号原因。
    if isinstance(exc, QuotaExhausted):
        message = TERMINAL_ERROR_MESSAGES.get("quota_exhausted", "Upstream quota exhausted.")
        headers = dict(exc.headers or {}) or None
        if request.url.path in ("/v1/messages", "/messages"):
            # Anthropic 协议没有 insufficient_quota 类型，429 归 rate_limit_error，
            # 语义靠 message + code 传达。
            body = {"type": "error", "error": {
                "type": "rate_limit_error", "message": message, "code": "insufficient_quota",
                "kind": "quota_exhausted",
            }}
        else:
            body = _openai_error(message, "insufficient_quota", "insufficient_quota")
            body["error"]["kind"] = "quota_exhausted"
        return JSONResponse(body, status_code=429, headers=headers)
    message = _error_message_from_detail(detail)
    extra = {}
    response_status = exc.status_code
    if isinstance(exc, NoAvailableAccountError):
        code = getattr(exc, "code", None) or "no_available_account"
        message = TERMINAL_ERROR_MESSAGES.get(code, TERMINAL_ERROR_MESSAGES["no_available_account"])
        extra = {"kind": code, "code": _public_terminal_code(code)}
        # 窗口超限是载荷/配置类问题，重试无意义：收口成 400 + context_too_large
        # （与入口预检 _validate_context_budget 同码），客户端据此压缩/调整输入，
        # 而不是按 429 退避重试空耗。
        if code == "context_too_large":
            response_status = 400
            extra["retries"] = 0
            extra["compact"] = True
            extra["suggested_action"] = "compact"
            message = TERMINAL_ERROR_MESSAGES.get("context_too_large") or (
                "Your input exceeds the context window of the model. Please compact the conversation or adjust your input."
            )
        retry_after = _retry_after_for_code(code)
        if retry_after:
            extra["retry_after"] = retry_after
    if isinstance(detail, dict) and (detail.get("kind") or detail.get("code")):
        if detail.get("kind") is None and detail.get("code") is not None:
            extra["kind"] = detail["code"]
        for field in ("kind", "code", "retries", "upstream_status", "retry_after"):
            if detail.get(field) is not None:
                extra[field] = detail[field]
    headers = dict(exc.headers or {})
    retry_after = extra.get("retry_after")
    if exc.status_code == 429 and retry_after:
        try:
            headers["Retry-After"] = str(int(retry_after))
        except (TypeError, ValueError):
            pass
    if request.url.path in ("/v1/messages", "/messages"):
        body = {"type": "error", "error": {"type": _anthropic_error_type_for_status(response_status), "message": message}}
        if extra:
            body["error"].update(extra)
        return JSONResponse(body, status_code=response_status, headers=headers or None)
    body = _openai_error(message, _openai_error_type_for_status(response_status), extra.get("code") or extra.get("kind"))
    if extra:
        body["error"].update(extra)
    return JSONResponse(body, status_code=response_status, headers=headers or None)


async def openai_validation_exception_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(
        _openai_error(str(exc), "invalid_request_error", "validation_error"),
        status_code=422,
    )


# 各协议的输入字段口径统一收敛到 usage_utils.request_input_parts：
# 上下文超限拦截与渠道 token 预占必须用同一份字段与同一个模型感知估算器，
# 否则两处对同一请求算出的输入量不一致（历史上预占丢了模型名，拿不到模型级 tokenizer 规则）。
def _context_parts(body: dict, endpoint: str = "chat") -> list[tuple[str, object]]:
    return request_input_parts(body, endpoint)


def _build_reservation_body(messages: list | None, kwargs: dict) -> dict:
    """构造 token 预占估算用的请求体。

    anthropic 客户端路径下 system 会被 anthropic_to_openai_messages 展开成 messages[0]，
    而 _build_protocol_kwargs(source_protocol="anthropic") 又把原始 system 放进 kwargs。
    两处都收会把 system 算两遍——长系统提示下预占虚高约一倍。messages 里已有 system
    时就不再从 kwargs 叠加。
    """
    body: dict = {"messages": messages}
    messages_have_system = any(
        isinstance(message, dict) and message.get("role") == "system"
        for message in (messages or [])
    )
    for key in ("system", "tools"):
        if kwargs.get(key) is None:
            continue
        if key == "system" and messages_have_system:
            continue
        body[key] = kwargs[key]
    return body


def _requested_output_tokens(body: dict, model_info: dict | None = None) -> int:
    # model_info 入参保留以兼容旧调用；实际只读 body（见 usage_utils._requested_output_tokens）。
    from usage_utils import _requested_output_tokens as _impl
    return _impl(body)


async def _maybe_await(value):
    if hasattr(value, "__await__"):
        return await value
    return value


async def _get_model_info(model: str) -> dict:
    return await _maybe_await(ModelClientPool.get_model_info(model)) or {}


async def _validate_context_budget(model: str, body: dict, endpoint: str = "chat") -> None:
    model_info = await _get_model_info(model)
    _validate_context_budget_for_parts(model, body, model_info, endpoint)


def validate_upstream_context_budget(model: str, payload: dict, model_info: dict | None = None) -> None:
    _validate_context_budget_for_parts(model, payload, model_info or {}, "upstream")


def _validate_context_budget_for_parts(model: str, body: dict, model_info: dict, endpoint: str = "chat") -> None:

    try:
        context_limit = int(model_info.get("max_context_tokens") or 0)
    except (TypeError, ValueError):
        context_limit = 0
    if context_limit <= 0:
        return
    if not config.Config.context_token_detection_enabled():
        return

    # 压缩请求**必须跳过本地窗口预检**：它的 body 就是「即将超限的整段历史」，本地
    # 估算拦在门口 = 压缩永远发不出去 = 超限死循环（客户端只会拿 400 反复尝试压缩再
    # 被 400 拦下）。压缩链路的口径与选路层一致：关掉一切本地窗口判定，让**上游真实
    # 窗口**裁决（见 _resolve_compress_candidates / rate_limiter 的 input_token_estimate=0）。
    # 上游真报了超限，仍由 canonicalize 归一成 400 超限码，语义不变。
    if compaction_detect.detect_compaction(body) is not None:
        return

    # 输出上限是客户端显式声明的，不需要分词。
    output_tokens = _requested_output_tokens(body)

    # 分级估算：先用字节数算 token 的上下界，只有落进灰区才真分词。
    # 长上下文下 tiktoken 要 20~70ms，而字节统计是 0.01ms 级——安全区/超限区
    # 直接省掉整段分词（见 usage_utils._estimate_input_tokens_tiered 的口径说明）。
    input_tokens, estimate_mode, part_tokens = _estimate_input_tokens_tiered(
        model, body, endpoint, None, window=context_limit - output_tokens,
    )
    total_tokens = input_tokens + output_tokens
    if total_tokens <= context_limit:
        return

    # 走到这里说明超限。coarse_over 档用的是**下界**，必然已超窗口，可直接拒；
    # exact 档是真分词结果。两者都足以支撑 400，只是报错文案里的字段明细只有
    # exact 档才有（coarse 档不付那次分词，就不假装知道各字段占比）。
    largest_parts = ", ".join(
        name for name, _ in sorted(part_tokens.items(), key=lambda item: item[1], reverse=True)[:3]
    ) or "request"
    logger.warning(
        f"请求上下文超限: model={model}, endpoint={endpoint}, input≈{input_tokens}, "
        f"output={output_tokens}, limit={context_limit}, fields={largest_parts}"
    )
    # 文案必须保留客户端压缩触发锚点（"context window"），并在其后回显具体窗口大小与本次
    # 估算输入量——客户端据此知道该压到多少，而不是只知道「超了」。
    message = "Your input exceeds the context window of this model. Please adjust your input and try again."
    sizes = []
    if context_limit > 0:
        sizes.append(f"context window: {context_limit} tokens")
    if input_tokens > 0:
        sizes.append(f"estimated input: {input_tokens} tokens")
    if sizes:
        message = f"{message} ({'; '.join(sizes)})"
    detail = _openai_error(
        message,
        "invalid_request_error",
        "context_too_large",
        largest_parts,
    )
    # 结构化窗口字段（无歧义）——全局异常处理器会用 canonicalize_upstream_error 重新归一，
    # 只靠文案正则抽窗口会被「estimated input: N tokens」这类相邻数字干扰；显式字段才是
    # 稳健路径（retry_policy._explicit_context_window 优先读它）。
    if context_limit > 0:
        detail["error"]["context_window"] = context_limit
    raise HTTPException(status_code=400, detail=detail)


async def _record_api_key_usage(api_key: str | None, usage: dict) -> None:
    if api_key:
        await RateLimiter.record_usage(api_key, usage.get("total_tokens", 0))


async def _finalize_request_success_stats(
    *,
    api_key: str | None,
    requested_model: str,
    endpoint: str,
    usage: dict,
    last_route_info: dict | None,
) -> None:
    """成功请求统计的单一入口，stream / non-stream 共用。"""
    await _record_api_key_usage(api_key, usage)
    if not api_key:
        return
    update_token_stats(
        api_key,
        usage.get("prompt_tokens", 0),
        usage.get("completion_tokens", 0),
        usage.get("cached_tokens", 0),
        usage.get("cache_creation_tokens", 0),
        usage.get("total_tokens", 0),
    )
    routed_model = _last_route_field(last_route_info, "routed_model", requested_model)
    # 新候选 reservation 已在 _chat_with_retry_for_model 成功/已服务收口处用真实 usage
    # reconcile；这里保留 API Key 计量与业务统计，但不能再把渠道 token 二次 INCR。
    # 未迁移的兼容调用没有该标记，仍走旧响应后写路径。
    if not (last_route_info or {}).get("channel_usage_reconciled"):
        await ModelClientPool.record_token_usage(
            routed_model,
            _last_route_field(last_route_info, "provider"),
            _last_route_field(last_route_info, "account"),
            usage.get("total_tokens", 0),
        )
    _add_recent_log(
        api_key, requested_model, endpoint, "ok",
        usage.get("prompt_tokens", 0),
        usage.get("completion_tokens", 0),
        usage.get("cached_tokens", 0),
        usage.get("cache_creation_tokens", 0),
        usage.get("total_tokens", 0),
    )


def _outputs_text(model_info: dict) -> bool:
    """模型是否产出文本。缺失/非法 output_modalities 按文本处理（与 metadata 默认一致）。"""
    modalities = model_info.get("output_modalities")
    if isinstance(modalities, str):
        modalities = [modalities]
    if not isinstance(modalities, (list, tuple)) or not modalities:
        return True
    return "text" in [str(item).lower() for item in modalities if item]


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


async def _validate_chat_request(body: dict, api_key: str | None = None, *, is_test: bool = False):
    """校验 chat 请求的 model、messages、max_tokens 参数，返回 (model, messages)

    ``is_test``（管理端测试/定时探测）：模型存在性检查放宽到 ``include_disabled=True``
    ——停用（enabled=False）的行也算「存在」，让测试能命中该渠道本身。
    否则停用行的模型在测试入口就 404，但测试本来就是该渠道的连通性验证，不该被供给
    门禁拦在门外（与选路层 ``include_disabled=is_test`` 对齐）。
    """
    catalog_snapshot = model_catalog.current_snapshot()
    model = body.get("model")
    if not model:
        logger.warning("缺少 model 参数")
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    # 诊断日志：请求体里写死的 model 值——这是用户说的"一进入请求方法就写死"
    # 的那层。任何"模型跑错"的线上问题，拿这条日志和 runtime 侧 [claude-query]
    # 对值，就能定位是 runtime 发过来的就是这个值，还是网关路由阶段改了。
    # 不含密钥：只记录 model 名、api_key 前缀、stream 标记。
    _key_prefix = (api_key[:12] + "...") if api_key else "<none>"
    logger.info(
        "[gateway] chat-validate model='{}' api_key_prefix='{}' stream={} "
        "is_model_group={} has_routes={}",
        model, _key_prefix, bool(body.get("stream")),
        await _catalog_call(config.Config.is_model_group, model, snapshot=catalog_snapshot),
        bool(ModelClientPool.get_model_routes(model, include_disabled=is_test)),
    )

    messages = body.get("messages")
    if not messages:
        logger.warning("缺少 messages 参数")
        raise HTTPException(status_code=400, detail="缺少 messages 参数")

    # 访问控制按请求名（组主名/别名/真实模型名）匹配 API Key 的模型白/黑名单。
    if not await config.Config.api_key_allows_model(api_key, model):
        raise HTTPException(status_code=403, detail=f"API Key 无权使用模型 '{model}'")
    # 元数据是可选增强：有则用于能力识别与 token/context 限制，无则不做任何限制。
    # 可用性只看是否有渠道路由，不再要求显式元数据。
    if await _catalog_call(config.Config.is_model_group, model, snapshot=catalog_snapshot):
        if not await ModelClientPool.get_model_group_available_members(model, snapshot=catalog_snapshot):
            raise HTTPException(status_code=429, detail=f"模型组 '{model}' 没有可用渠道成员")
    else:
        # 测试/探测：停用行也算「存在」（测试要能命中该渠道本身，不被供给门禁拦）；
        # 正常请求仍只认启用行。
        if not ModelClientPool.get_model_routes(model, include_disabled=is_test):
            raise HTTPException(status_code=404, detail=f"模型 '{model}' 不存在")

    requested_max_tokens = _request_max_tokens(body)
    model_info = await _get_model_info(model)
    # 生成类模型（图片/视频/语音）的输出不按 token 计量，元数据 max_tokens 对它们没有
    # 约束意义；客户端顺带传来的 max_tokens 不应该把这类请求拦在门口。已有 model_info
    # 时直接读它的 output_modalities，避免热路径上多一次元数据查找。
    if requested_max_tokens and model_info and _outputs_text(model_info):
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
    codex_session = _client_header(headers, "thread-id") or _client_header(headers, "session-id")
    opencode_session = _client_header(headers, "x-session-id") or _client_header(headers, "x-session-affinity")
    # WorkBuddy / CodeBuddy 的会话 id 落在 x-conversation-id。
    workbuddy_session = _client_header(headers, "x-conversation-id")
    # DeepSeek Harness（dsh）用 x-deepseek-harness-session-id 标识一次会话；
    # 不带这个头时平台取不到会话键，request_logs.session_id 会是空。
    dsh_session = _client_header(headers, "x-deepseek-harness-session-id")
    client_request_id = (
        _client_header(headers, "x-client-request-id")
        or _client_header(headers, "x-conversation-request-id")
        or _client_header(headers, "x-request-id")
    )
    context = {}
    session_id = claude_session or codex_session or opencode_session or workbuddy_session or dsh_session
    if session_id:
        source = (
            "x-claude-code-session-id" if claude_session
            else "thread-id" if _client_header(headers, "thread-id")
            else "session-id" if _client_header(headers, "session-id")
            else "x-session-id" if _client_header(headers, "x-session-id")
            else "x-session-affinity" if _client_header(headers, "x-session-affinity")
            else "x-conversation-id" if workbuddy_session
            else "x-deepseek-harness-session-id"
        )
        context["client_session_id"] = session_id
        context["client_session_source"] = source
    if client_request_id:
        context["client_request_id"] = client_request_id
    return context


def _parse_codex_turn_metadata(headers) -> dict:
    raw = _client_header(headers, "x-codex-turn-metadata")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_provider_request_identity(headers) -> dict:
    claude_session = _client_header(headers, "x-claude-code-session-id")
    if claude_session:
        return {"provider": "claude", "provider_thread_id": claude_session}

    codex_thread = _client_header(headers, "thread-id")
    codex_session = _client_header(headers, "session-id")
    codex_meta = _parse_codex_turn_metadata(headers)
    meta_thread = str(codex_meta.get("thread_id") or "").strip()
    meta_session = str(codex_meta.get("session_id") or "").strip()
    codex_id = codex_thread or codex_session or meta_thread or meta_session
    if codex_id:
        for value in (codex_thread, codex_session, meta_thread, meta_session):
            if value and value != codex_id:
                raise HTTPException(status_code=400, detail="Codex session headers are inconsistent")
        window_id = _client_header(headers, "x-codex-window-id") or str(codex_meta.get("window_id") or "").strip()
        if window_id and not window_id.startswith(codex_id + ":"):
            raise HTTPException(status_code=400, detail="Codex window id does not match thread id")
        return {
            "provider": "codex",
            "provider_thread_id": codex_id,
            "client_id": str(codex_meta.get("installation_id") or "").strip(),
        }

    opencode_session = _client_header(headers, "x-session-id")
    opencode_affinity = _client_header(headers, "x-session-affinity")
    opencode_id = opencode_session or opencode_affinity
    if opencode_id:
        if opencode_session and opencode_affinity and opencode_session != opencode_affinity:
            raise HTTPException(status_code=400, detail="OpenCode session headers are inconsistent")
        return {"provider": "opencode", "provider_thread_id": opencode_id}

    return {}


def _first_user_content(body: dict | None) -> str:
    if not isinstance(body, dict):
        return ""
    items = body.get("messages")
    if not isinstance(items, list):
        input_value = body.get("input")
        if isinstance(input_value, str):
            return input_value.strip()
        items = input_value if isinstance(input_value, list) else []
    for message in items:
        if not isinstance(message, dict) or str(message.get("role") or "").lower() != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") in {"text", "input_text"}:
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            return "".join(parts).strip()
    return ""


async def _enforce_api_key_usage_limit(apikey: dict, *, include_children: bool, label: str = "API Key") -> None:
    limit = apikey.get("usage_limit") or {}
    if not isinstance(limit, dict) or not limit:
        return
    max_requests = int(limit.get("max_requests") or 0)
    max_total_tokens = int(limit.get("max_total_tokens") or 0)
    if not max_requests and not max_total_tokens:
        return
    totals = await PostgresClient.api_key_usage_totals(int(apikey["id"]), include_children)
    if max_requests and totals["requests"] >= max_requests:
        _notify_usage_threshold(apikey, "requests", totals["requests"], max_requests)
        raise HTTPException(status_code=403, detail=f"{label} 请求额度已用尽")
    if max_total_tokens and totals["total_tokens"] >= max_total_tokens:
        _notify_usage_threshold(apikey, "total_tokens", totals["total_tokens"], max_total_tokens)
        raise HTTPException(status_code=403, detail=f"{label} Token 额度已用尽")


def _notify_usage_threshold(apikey: dict, dimension: str, used: int, limit: int) -> None:
    """密钥用量达阈值 → 通知（best-effort）。dedupe 1h，避免额度打满后每次请求刷屏。"""
    try:
        from user_platform.notify_core import emit_notification_background
        key_id = str(apikey.get("id"))
        emit_notification_background(
            "api_key.usage_threshold",
            params={
                "api_key_id": key_id,
                "name": apikey.get("name") or "",
                "dimension": dimension,
                "used": used,
                "limit": limit,
            },
            owner_type="platform",
            severity="warn",
            message=f"密钥 {apikey.get('name') or key_id} 的 {dimension} 用量已达上限（{used}/{limit}）",
            dedupe_key=f"api_key.usage_threshold:{key_id}:{dimension}",
            dedupe_window_seconds=3600,
        )
    except Exception:  # noqa: BLE001
        logger.debug("[notify] usage threshold emit skipped")


async def _enforce_parent_constraints(apikey: dict) -> None:
    """子 Key 请求时兜底校验父 Key 的动态状态（停用/过期/累计配额）。

    创建/编辑时白/黑名单已被收窄为父的子集（见 db._narrow_child_config），子行自身
    的列即已足够做请求过滤；这里只需补齐会随时间变化、无法在创建时定死的三项：父被
    停用、父已过期、父累计配额（含所有子）打满。任一命中 → 403，子 Key 立即失效。

    scope='editor' 的 Key 由 _validate_editor_request_context 单独处理父级校验，这里
    不重复。父已被删（parent_id 置 NULL）时子降级为独立 Key，不进入本函数。
    """
    parent_id = apikey.get("parent_id")
    if not parent_id or apikey.get("scope") in ("editor", "task"):
        return
    parent = await config.Config.get_api_key_by_id(int(parent_id))
    if not parent:
        return
    if parent.get("disabled"):
        raise HTTPException(status_code=403, detail="父 API Key 已停用")
    if parent.get("expires_at") and float(parent["expires_at"]) <= time.time():
        raise HTTPException(status_code=403, detail="父 API Key 已过期")
    await _enforce_api_key_usage_limit(parent, include_children=True)


async def _task_id_for_editor_session(session: dict | None) -> str:
    """Resolve legacy editor-session attribution to the canonical Task ledger.

    This is compatibility metadata only: a missing/uninitialized Task table must
    not reject an otherwise valid legacy editor request.
    """
    session_id = str((session or {}).get("id") or "").strip()
    if not session_id:
        return ""
    try:
        from user_platform.models_task import Task

        task = await Task.filter(
            source_editor_session_id=session_id,
            deleted_at=None,
        ).only("id").first()
    except Exception as exc:  # noqa: BLE001 - compatibility lookup is non-blocking
        logger.debug("Task attribution lookup failed for editor session {}: {}", session_id, exc)
        return ""
    return str(task.id) if task is not None else ""


async def _validate_editor_request_context(api_key: str | None, headers, body: dict | None = None) -> dict:
    if not api_key:
        return {}
    apikey = await config.Config.get_api_key_config(api_key, include_disabled=True)
    if not apikey or apikey.get("scope") != "editor":
        return {}
    if apikey.get("disabled"):
        raise HTTPException(status_code=403, detail="Editor API Key 已停用")
    if apikey.get("expires_at") and float(apikey["expires_at"]) <= time.time():
        raise HTTPException(status_code=403, detail="Editor API Key 已过期")
    await _enforce_api_key_usage_limit(apikey, include_children=False, label="Editor API Key")
    parent_id = apikey.get("parent_id")
    if parent_id:
        parent = await config.Config.get_api_key_by_id(int(parent_id))
        if not parent or parent.get("disabled"):
            raise HTTPException(status_code=403, detail="Editor 父 API Key 不可用")
        if parent.get("expires_at") and float(parent["expires_at"]) <= time.time():
            raise HTTPException(status_code=403, detail="Editor 父 API Key 已过期")
        await _enforce_api_key_usage_limit(parent, include_children=True, label="Editor API Key")
    # 新模型：session 自持 key；老编辑器 key 继续走兼容回落。
    session_from_key = await PostgresClient.get_editor_by_session_api_key_id(int(apikey["id"]))
    editor = session_from_key or await PostgresClient.get_editor_by_api_key_id(int(apikey["id"]))
    if not editor:
        raise HTTPException(status_code=403, detail="Editor API Key 未绑定编辑器")
    identity = _extract_provider_request_identity(headers)
    provider = identity.get("provider")
    if not provider:
        raise HTTPException(status_code=400, detail="缺少编辑器会话标识")
    if provider != editor.get("provider"):
        raise HTTPException(status_code=403, detail="请求 provider 与编辑器不匹配")
    provider_thread_id = identity.get("provider_thread_id") or ""
    if not provider_thread_id:
        raise HTTPException(status_code=400, detail="缺少 provider 会话 ID")

    session = None
    if session_from_key:
        # session key 唯一标识一个 session，只能访问自己绑定的 session。
        session = await PostgresClient.get_editor_session(editor["id"], session_from_key["session_id"])
        if session and session.get("status") == "active" and session.get("provider_thread_id"):
            bound_thread = str(session.get("provider_thread_id") or "")
            if bound_thread != provider_thread_id:
                raise HTTPException(status_code=403, detail="Editor API Key 与 provider 会话不匹配")
            return {
                "editor": editor,
                "session": session,
                "provider_thread_id": session.get("provider_thread_id") or provider_thread_id,
                "task_id": await _task_id_for_editor_session(session),
                "first_request": False,
                "api_key_version": apikey.get("version"),
                "api_key_name_snapshot": apikey.get("name"),
                "api_key_id": apikey.get("id"),
                "api_key_parent_id": apikey.get("parent_id"),
                "task_id": await _task_id_for_editor_session(session),
            }
        if session and session.get("status") == "pending_first_request":
            # session key 已鉴权到具体 session：首请求为所有 provider 通用绑定线程。
            # Codex 仍额外校验预注册的 installation_id + 首条内容，防止实例串号。
            if editor.get("provider") == "codex":
                client_id = (identity.get("client_id") or "").strip()
                expected_client_id = (session.get("expected_client_id") or "").strip()
                if not expected_client_id or not client_id or expected_client_id != client_id:
                    raise HTTPException(status_code=403, detail="Codex 客户端实例不匹配")
                expected_content_hash = (session.get("bootstrap_content_hash") or "").strip()
                first_content = _first_user_content(body)
                if expected_content_hash:
                    actual = hashlib.sha256(first_content.encode("utf-8")).hexdigest() if first_content else ""
                    if actual != expected_content_hash:
                        raise HTTPException(status_code=403, detail="Codex 首条消息与预注册会话不匹配")
            return {
                "editor": editor,
                "session": session,
                "provider_thread_id": provider_thread_id,
                "first_request": True,
                "api_key_version": apikey.get("version"),
                "api_key_name_snapshot": apikey.get("name"),
                "api_key_id": apikey.get("id"),
                "api_key_parent_id": apikey.get("parent_id"),
                "task_id": await _task_id_for_editor_session(session),
            }

    session = await PostgresClient.get_editor_session_by_thread(editor["id"], provider_thread_id)
    if session:
        return {
            "editor": editor,
            "session": session,
            "provider_thread_id": provider_thread_id,
            "first_request": False,
            "api_key_version": apikey.get("version"),
            "api_key_name_snapshot": apikey.get("name"),
            "api_key_id": apikey.get("id"),
            "api_key_parent_id": apikey.get("parent_id"),
            "task_id": await _task_id_for_editor_session(session),
        }

    if provider != "codex":
        raise HTTPException(status_code=403, detail="Provider 会话未预注册")

    client_id = (identity.get("client_id") or "").strip()
    first_content = _first_user_content(body)
    actual_content_hash = hashlib.sha256(first_content.encode("utf-8")).hexdigest() if first_content else ""
    pending = await PostgresClient.get_pending_editor_session_for_first_request(
        editor["id"], client_id, actual_content_hash
    )
    if not pending or pending.get("status") != "pending_first_request":
        raise HTTPException(status_code=403, detail="Codex 首请求未命中预注册会话")
    expected_client_id = (pending.get("expected_client_id") or "").strip()
    if not expected_client_id or not client_id or expected_client_id != client_id:
        raise HTTPException(status_code=403, detail="Codex 客户端实例不匹配")
    expected_content_hash = (pending.get("bootstrap_content_hash") or "").strip()
    if not expected_content_hash or not first_content:
        raise HTTPException(status_code=403, detail="Codex 首请求缺少预注册首条内容")
    actual_content_hash = hashlib.sha256(first_content.encode("utf-8")).hexdigest()
    if actual_content_hash != expected_content_hash:
        raise HTTPException(status_code=403, detail="Codex 首条消息与预注册会话不匹配")
    return {
        "editor": editor,
        "session": pending,
        "provider_thread_id": provider_thread_id,
        "first_request": True,
        "api_key_version": apikey.get("version"),
        "api_key_name_snapshot": apikey.get("name"),
        "api_key_id": apikey.get("id"),
        "api_key_parent_id": apikey.get("parent_id"),
        "task_id": await _task_id_for_editor_session(pending),
    }


async def _validate_task_request_context(api_key: str | None, headers, body: dict | None = None) -> dict:
    """Validate a ``scope='task'`` child key and resolve its Task lineage.

    Mirrors ``_validate_editor_request_context`` for the canonical Task: child
    disabled/expiry/own-usage, parent disabled/expiry/aggregate-usage, provider
    identity, provider-thread match, and Codex installation/content bootstrap.
    Returns ``{}`` for non-task keys so the caller can fall back to editor or
    generic validation.
    """
    if not api_key:
        return {}
    apikey = await config.Config.get_api_key_config(api_key, include_disabled=True)
    if not apikey or apikey.get("scope") != "task":
        return {}
    if apikey.get("disabled"):
        raise HTTPException(status_code=403, detail="Task API Key 已停用")
    if apikey.get("expires_at") and float(apikey["expires_at"]) <= time.time():
        raise HTTPException(status_code=403, detail="Task API Key 已过期")
    await _enforce_api_key_usage_limit(apikey, include_children=False, label="Task API Key")
    parent_id = apikey.get("parent_id")
    if parent_id:
        parent = await config.Config.get_api_key_by_id(int(parent_id))
        if not parent or parent.get("disabled"):
            raise HTTPException(status_code=403, detail="Task 父 API Key 不可用")
        if parent.get("expires_at") and float(parent["expires_at"]) <= time.time():
            raise HTTPException(status_code=403, detail="Task 父 API Key 已过期")
        await _enforce_api_key_usage_limit(parent, include_children=True, label="Task API Key")
    task = await PostgresClient.get_task_by_api_key_id(int(apikey["id"]))
    if not task:
        raise HTTPException(status_code=403, detail="Task API Key 未绑定任务")
    identity = _extract_provider_request_identity(headers)
    provider = identity.get("provider")
    task_provider = (task.get("provider") or "").strip().lower()
    if not provider:
        if task_provider != "lubricant":
            raise HTTPException(status_code=400, detail="缺少任务会话标识")
        # 内置运行时（lubricant）的 HTTP 桥不发任何 CLI 会话标识头（它不是 CLI，
        # 没有会话 id 概念——thread 由节点持有，per-run 随 spec 透传）。身份直接
        # 从 Key 绑定的任务行反推：task Key 与任务一一对应，key 即身份。thread 用
        # 请求体里的 threadId（润滑 spec 协议自带），缺失回落任务行绑定值。
        provider = "lubricant"
        provider_thread_id = str((body or {}).get("threadId") or "").strip() or (
            task.get("provider_thread_id") or ""
        ).strip()
        logger.info(
            "[gateway] task-auth(lubricant) task_id='{}' thread='{}' (identity from task key)",
            str(task.get("id") or ""), provider_thread_id or "<unbound>",
        )
        return {
            "task_id": str(task["id"]),
            "task": task,
            "provider": "lubricant",
            "provider_thread_id": provider_thread_id,
            "first_request": False,
            "api_key_version": apikey.get("version"),
            "api_key_name_snapshot": apikey.get("name"),
            "api_key_id": apikey.get("id"),
            "api_key_parent_id": apikey.get("parent_id"),
        }
    if provider != task_provider:
        raise HTTPException(status_code=403, detail="请求 provider 与任务不匹配")
    provider_thread_id = identity.get("provider_thread_id") or ""
    if not provider_thread_id:
        raise HTTPException(status_code=400, detail="缺少 provider 会话 ID")
    bound_thread = (task.get("provider_thread_id") or "").strip()
    first_seen = bool(task.get("first_request_seen"))
    bootstrap_consumed = bool(task.get("bootstrap_consumed"))
    # 诊断日志：网关收到的 task 请求 thread 与 DB 绑定值。403 "Task API Key 与
    # provider 会话不匹配" 的根因在这里——两个值不一致就是 mismatch，一致就
    # 排除这条。也记录 bound 是否为空（首请求绑定前 vs 已绑定后的分叉点）。
    logger.info(
        "[gateway] task-auth task_id='{}' provider='{}' incoming_thread='{}' "
        "db_bound_thread='{}' first_seen={} bootstrap_consumed={}",
        str(task.get("id") or ""), provider, provider_thread_id,
        bound_thread or "<unbound>", first_seen, bootstrap_consumed,
    )
    if bound_thread:
        # Already bound: the request thread must match the Task's thread.
        if bound_thread != provider_thread_id:
            raise HTTPException(status_code=403, detail="Task API Key 与 provider 会话不匹配")
        return {
            "task_id": str(task["id"]),
            "task": task,
            "provider_thread_id": bound_thread,
            "first_request": False,
            "api_key_version": apikey.get("version"),
            "api_key_name_snapshot": apikey.get("name"),
            "api_key_id": apikey.get("id"),
            "api_key_parent_id": apikey.get("parent_id"),
        }
    # Pending first request: bind on dispatch. Codex additionally checks the
    # pre-registered installation id + first-content hash.
    if provider == "codex":
        client_id = (identity.get("client_id") or "").strip()
        expected_client_id = (task.get("expected_client_id") or "").strip()
        if not expected_client_id or not client_id or expected_client_id != client_id:
            raise HTTPException(status_code=403, detail="Codex 客户端实例不匹配")
        expected_content_hash = (task.get("bootstrap_content_hash") or "").strip()
        first_content = _first_user_content(body)
        if not expected_content_hash or not first_content:
            raise HTTPException(status_code=403, detail="Codex 首请求缺少预注册首条内容")
        actual = hashlib.sha256(first_content.encode("utf-8")).hexdigest()
        if actual != expected_content_hash:
            raise HTTPException(status_code=403, detail="Codex 首条消息与预注册任务不匹配")
    return {
        "task_id": str(task["id"]),
        "task": task,
        "provider_thread_id": provider_thread_id,
        "first_request": True,
        "api_key_version": apikey.get("version"),
        "api_key_name_snapshot": apikey.get("name"),
        "api_key_id": apikey.get("id"),
        "api_key_parent_id": apikey.get("parent_id"),
    }


async def _resolve_request_context(api_key: str | None, headers, body: dict | None = None) -> dict:
    """Resolve the scoped request context: task first, then editor fallback.

    A ``scope='task'`` key must be validated by the task path and may NOT fall
    through to editor; a ``scope='editor'`` key goes through the editor path.
    Ordinary/general keys get an empty context and ride the generic validator.
    """
    task_ctx = await _validate_task_request_context(api_key, headers, body)
    if task_ctx:
        return task_ctx
    return await _validate_editor_request_context(api_key, headers, body)


def _build_channel_attempt_log(
    *,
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
    router_request_body = route_info.get("router_request_body")
    router_request_headers = route_info.get("router_request_headers")
    router_request_path = route_info.get("router_request_path")
    router_request_source = route_info.get("router_request_source") or ("channel" if router_request_body else "")
    outbound_steps = route_info.get("router_request_steps") or []
    log_data = {
        "request_id": request_id,
        "attempt_key": route_info.get("attempt_key") or f"legacy:{uuid.uuid4().hex}",
        "attempt_no": int(route_info.get("attempt_no") or route_info.get("retry", 0) + 1),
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
        "subagent_id": route_info.get("subagent_id"),
        "editor_id": route_info.get("editor_id"),
        "editor_session_id": route_info.get("editor_session_id"),
        "task_id": route_info.get("task_id"),
        "api_key_version": route_info.get("api_key_version"),
        "api_key_name_snapshot": route_info.get("api_key_name_snapshot"),
        "api_key_id": route_info.get("api_key_id"),
        "api_key_parent_id": route_info.get("api_key_parent_id"),
        "success": success,
        "status": status,
        "stream": stream,
        "duration_ms": duration_ms,
        "estimated_prompt_tokens": int(route_info.get("estimated_prompt_tokens") or 0),
        "first_token_ms": route_info.get("ttft_ms"),
        "request_body": request_body,
        "router_request_body": router_request_body,
        "router_request_headers": router_request_headers,
        "router_request_path": router_request_path,
        # 一次 attempt 内的完整出站链路（method/path/status/头/body）。渠道多步出站
        # （刷新 token → 正文）时只看 router_request_body 会漏掉上游 401/403 那一步，
        # 详情页用这份 trace 展示真实调用顺序。
        "router_request_steps": outbound_steps,
        "router_response_body": route_info.get("router_response_body"),
        "response_body": response_body,
        "request_headers": request_headers,
        "response_headers": route_info.get("response_headers"),
        "upstream_status": route_info.get("upstream_status"),
        "route_duration_ms": int(route_info.get("route_duration_ms") or 0),
        "candidate_collect_ms": int(route_info.get("candidate_collect_ms") or 0),
        "strategy_select_ms": int(route_info.get("strategy_select_ms") or 0),
        "account_reserve_ms": int(route_info.get("account_reserve_ms") or 0),
        "routing_redis_degraded": bool(route_info.get("routing_redis_degraded")),
        "redis_timeout_stage": route_info.get("redis_timeout_stage") or "",
        "routing_detail": {
            "model_group_check_ms": int(route_info.get("model_group_check_ms") or 0),
            "strategy_config_ms": int(route_info.get("strategy_config_ms") or 0),
            "candidate_group_members_ms": int(route_info.get("candidate_group_members_ms") or 0),
            "candidate_metadata_ms": int(route_info.get("candidate_metadata_ms") or 0),
            "provider_filter_ms": int(route_info.get("provider_filter_ms") or 0),
            "candidate_tpm_check_ms": int(route_info.get("candidate_tpm_check_ms") or 0),
            "candidate_operation_check_ms": int(route_info.get("candidate_operation_check_ms") or 0),
            "candidate_volume_factor_ms": int(route_info.get("candidate_volume_factor_ms") or 0),
            "candidate_scan_ms": int(route_info.get("candidate_scan_ms") or 0),
            # 两层重试诊断：attempt_no 是全请求单调序号；这三个字段保留它在
            # 「第几个候选 / 该候选第几次同账号请求」中的位置，供详情页打标签。
            "outer_retry_index": int(route_info.get("outer_retry_index") or 0),
            "inner_retry_index": int(route_info.get("inner_retry_index") or 0),
            "inner_retry_limit": int(route_info.get("inner_retry_limit") or 1),
            # 客户端在上游已服务后断开（status=cancelled 但 200+token 已产出）：
            # 由 _finalize_failed_attempt 设置，让取消不再被误读为上游失败。
            "termination_reason": route_info.get("termination_reason") or "",
            # 供应商请求体的来源：channel=渠道自己 record 的（可信，含签名后报文）；
            # outbound=框架在真正出站处采集的（渠道没 record 时的兜底）；空=都没有。
            "router_request_source": router_request_source,
            # 命中「异常输出拦截」的规则名（status=output_intercepted 时非空），
            # 让详情页不必从 error 文案里抠规则名。
            "intercepted_by": route_info.get("intercepted_by") or "",
            # 压缩识别：命中即 true（请求日志列表/详情在客户端列后打「压」标签）。
            # compaction_client/compaction_source 记录是哪家客户端的哪种信号命中的
            # （explicit=第一方显式标记；fingerprint=第三方文本指纹；client=命中标签）。
            "is_compaction": bool(route_info.get("is_compaction")),
            "compaction_client": (route_info.get("is_compaction") or {}).get("client") or "",
            "compaction_source": (route_info.get("is_compaction") or {}).get("source") or "",
        },
        "channel_retry_attempts": list(route_info.get("channel_retry_attempts") or []),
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


async def _acquire_client_with_routing_timing(
    *, model, tried_accounts, messages, route, api_key, session_id,
    request_protocol, provider_whitelist, provider_blacklist,
    account_whitelist, is_test, is_probe: bool = False, catalog_snapshot,
    token_estimate: int = 0, input_token_estimate: int = 0,
    compression_candidates: list[str] | None = None,
    request_ctx: dict | None = None,
    session_route_model: str | None = None,
) -> tuple:
    routing_timing: dict = {}
    route_started = time.monotonic()
    timing_token = begin_routing_timing(routing_timing)
    redis_token = begin_routing_redis_scope(routing_timing, token_estimate=token_estimate)
    # 选路前把出站上下文（messages/tools/tool_choice——足够渠道在 check_message 里复现
    # 自己实际发供应商的请求体）塞进任务级 ContextVar；reserve 阶段的 check_message 按需读。
    # 作用域与 routing_timing 同（整个 acquire_client_with_provider 含 reserve），finally reset。
    request_ctx_token = begin_routing_request_ctx(request_ctx)
    try:
        result = await ModelClientPool.acquire_client_with_provider(
            model, tried_accounts, messages, route, api_key,
            session_id=session_id, request_protocol=request_protocol,
            provider_whitelist=provider_whitelist, provider_blacklist=provider_blacklist,
            account_whitelist=account_whitelist, is_test=is_test, is_probe=is_probe,
            snapshot=catalog_snapshot, input_token_estimate=input_token_estimate,
            compression_candidates=compression_candidates,
            request_body=(request_ctx or {}).get("body"),
            session_route_model=session_route_model,
        )
        routing_timing["route_duration_ms"] = max(0, int((time.monotonic() - route_started) * 1000))
        redis_state = routing_redis_state()
        if redis_state:
            routing_timing["routing_redis_degraded"] = bool(redis_state.get("degraded"))
            if redis_state.get("timeout_stage"):
                routing_timing["redis_timeout_stage"] = redis_state["timeout_stage"]
        return result, routing_timing
    finally:
        end_routing_request_ctx(request_ctx_token)
        end_routing_redis_scope(redis_token)
        end_routing_timing(timing_token)


def _enqueue_started_log(
    *, request_id: str, route_info: dict, pending_log: dict,
) -> None:
    """入队 started 事件。route_info["_is_save_log"]=False 时直接跳过——定时检测
    关闭保留日志后成功失败都不写，started 不入队就不会留下永久 requesting 行。
    """
    if not route_info.get("_is_save_log", True):
        return
    request_log_writer.enqueue_started(
        request_id=request_id,
        attempt_key=pending_log["attempt_key"],
        attempt_no=pending_log["attempt_no"],
        payload=pending_log,
    )


def _fill_router_request_from_outbound(route_info: dict) -> None:
    """用出站采集补上「渠道没自己 record」的供应商请求三件套。

    大量代码渠道（spec）自己出站，只有少数会调 record_router_request_body/headers/path，
    其余在请求日志详情里「供应商请求体」整块是空的。采集层在真正发请求处
    （ProxyManager.request）记下了本次 attempt 的全部出站请求，这里把它补进 route_info：

    - 渠道自己 record 过的值原样保留（它可能做了签名/编码加工，比原始 body 更可信）；
    - body/headers/path 三件套必须来自同一条出站请求——一次 attempt 里可能有刷新 token
      之类的辅助 POST，拿它当主请求体会误导排查；
    - router_request_steps 总是写入完整 trace（多步出站时才能看出上游在哪一步拒绝）。

    只改 route_info，不写库：取值时机由调用点决定（见 _finalize_channel_attempt_log）。
    """
    if route_info is None:
        return
    steps = outbound_log.compact_steps()
    if steps:
        route_info["router_request_steps"] = steps
    if route_info.get("router_request_body"):
        # 渠道自己记了正文：正文以它为准（可能已签名/编码），但路径与请求头仍可能
        # 没记，用同一条出站请求补齐。
        route_info.setdefault("router_request_source", "channel")
    if not steps:
        return
    # 主请求 = 最后一条真正带正文的出站（刷新 token 之类的辅助 POST 排在前面，
    # 没有正文时回落到最后一条）。三件套必须同源，不能各取一条。
    primary = next(
        (step for step in reversed(steps) if step.get("body") not in (None, "", {}, [])),
        steps[-1],
    )
    if not route_info.get("router_request_body") and primary.get("body") not in (None, "", {}, []):
        route_info["router_request_body"] = primary.get("body")
        route_info["router_request_source"] = "outbound"
    if not route_info.get("router_request_path") and primary.get("path"):
        route_info["router_request_path"] = primary.get("path")
    if not route_info.get("router_request_headers") and primary.get("request_headers"):
        route_info["router_request_headers"] = primary.get("request_headers")


async def _finalize_channel_attempt_log(
    *,
    request_id: str | None = None,
    route_info: dict,
    model: str,
    messages: list,
    stream: bool,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    attempt_start: float,
    duration_ms_override: int | None = None,
    success: bool,
    status: str,
    response_body: dict | None,
    error: str,
    usage: dict | None = None,
    client_request_path: str | None = None,
    client_request_body: dict | None = None,
) -> None:
    # 私有写入控制绝不能进入 route 诊断/admin 响应。
    # 定时检测关闭保留日志：is_save_log=False 时 started 都没写，finalized 也不写。
    if not route_info.get("_is_save_log", True):
        return
    if not request_id or not route_info.get("provider"):
        return
    # 所有 finalize 路径统一补供应商请求体：调用点有十几处（成功/各类失败分支/媒体/TTS），
    # 逐个补容易漏；在这里补能保证「每一个候选的每一条日志」都带上实际出站请求。
    _fill_router_request_from_outbound(route_info)
    log_data = _build_channel_attempt_log(
        request_id=request_id,
        route_info=route_info,
        model=model,
        messages=messages,
        stream=stream,
        api_key=api_key,
        api_key_name=api_key_name,
        request_headers=request_headers,
        start_time=attempt_start,
        duration_ms=(
            int(duration_ms_override)
            if duration_ms_override is not None
            else _duration_ms(attempt_start)
        ),
        success=success,
        status=status,
        response_body=response_body,
        error=error,
        usage=usage,
        client_request_path=client_request_path,
        client_request_body=client_request_body,
    )
    # 实际代理：由 ProxyManager 在真正出站处写入，只在 finalize 时读取——请求发出后
    # 才有真值，且这条日志对应的就是这次模型请求。
    proxy_info = take_outbound_proxy()
    if proxy_info:
        log_data["proxy_info"] = proxy_info
    request_log_writer.enqueue_finalized(
        request_id=request_id,
        attempt_key=log_data["attempt_key"],
        attempt_no=log_data["attempt_no"],
        payload=log_data,
    )
    # 本候选已收尾：停掉出站采集，别让后续非模型出站（管理端、DB 侧辅助请求）继续
    # 往一个已经写完的 attempt 里堆。下一轮 attempt 开头会重新 reset。
    outbound_log.clear_outbound_capture()


async def _finalize_failed_attempt(
    *,
    error: Exception,
    route_info: dict,
    provider_name: str | None,
    username: str | None,
    model: str,
    retry_count: int,
    request_id: str | None,
    messages: list,
    stream: bool,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    client_request_path: str | None,
    client_request_body: dict | None,
    attempt_start: float,
    attempt_stream_summary: dict | None = None,
    response_body: dict | None = None,
    status: str = "error",
    log_start: float | None = None,
) -> dict:
    """统一完成一次失败/取消 attempt 的路由信息与渠道日志。"""
    detail = error.detail if isinstance(error, HTTPException) else str(error)
    error_text = _error_message_from_detail(detail) if isinstance(error, HTTPException) else str(error)
    route_info.setdefault("provider", provider_name)
    route_info.setdefault("account", username)
    route_info.setdefault("requested_model", model)
    route_info.setdefault("routed_model", route_info.get("routed_model") or model)
    route_info.setdefault("retry", retry_count)
    route_info["status"] = status
    route_info["error"] = error_text
    # 客户端断开但上游已真实服务（有已产出流/响应体）：打上 termination_reason 标记
    # （由 _build_channel_attempt_log 带进 routing_detail JSONB，无需表迁移），让
    # 日志读者不把「200 + 已出 token」的取消误读为请求失败。仅在取消+已有实际内容
    # 时标记；未开始服务就断开保持纯 cancelled 语义。
    if (
        status == "cancelled"
        and (attempt_stream_summary is not None or response_body is not None)
        and not route_info.get("termination_reason")
    ):
        route_info["termination_reason"] = "client_disconnect_after_upstream_success"
    if isinstance(error, HTTPException):
        route_info["upstream_status"] = str(error.status_code)
    error_code = getattr(error, "code", None)
    if error_code:
        route_info["error_code"] = error_code
    usage_body = _stream_summary_to_openai_response(model, attempt_stream_summary) if attempt_stream_summary is not None else None
    if route_info.get("channel_retry_attempts") is not None:
        _append_channel_retry_attempt(
            route_info["channel_retry_attempts"],
            attempt_no=_next_attempt_no(route_info),
            started_at=attempt_start,
            success=False,
            error=error,
            upstream_status=route_info.get("upstream_status"),
            response_body=route_info.get("router_response_body") or response_body,
            response_headers=route_info.get("response_headers"),
            provider_name=route_info.get("provider"),
            account_username=route_info.get("account"),
            model=route_info.get("routed_model"),
        )
    await _finalize_channel_attempt_log(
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
        attempt_start=log_start if log_start is not None else attempt_start,
        duration_ms_override=(
            _channel_retry_total_duration(route_info["channel_retry_attempts"])
            if route_info.get("channel_retry_attempts") else None
        ),
        success=False,
        status=status,
        # 普通失败不保存合成/占位的响应体；客户端取消时保留已经实际下发的部分流，
        # 让 finalized payload 能覆盖 started 事件，详情页可看到断开前的真实内容。
        response_body=response_body,
        error=error_text,
        usage=_usage(
            usage_body,
            {"messages": messages, "tools": route_info.get("tools")},
            estimate=(status == "cancelled"),
        ) if usage_body else None,
    )
    return dict(route_info)


def _append_channel_retry_attempt(
    attempts: list[dict],
    *,
    attempt_no: int,
    started_at: float,
    success: bool,
    error: Exception | None = None,
    upstream_status: str | int | None = None,
    response_body=None,
    response_headers: dict | None = None,
    provider_name: str | None = None,
    account_username: str | None = None,
    model: str | None = None,
) -> None:
    """记录一次上游尝试（渠道内同账号重试、换候选/换账号重试）；不创建新的 request_logs 行。

    请求日志按「一个客户端请求 = 一条日志」收敛：每次重试的上游返回都落在这里，
    详情页不再单独列出一条「重试日志」。
    """
    finished_at = time.time()
    error_text = ""
    if error is not None:
        error_text = (
            _error_message_from_detail(error.detail)
            if isinstance(error, HTTPException)
            else str(error)
        )
    entry = {
        "attempt_no": int(attempt_no),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": max(1, int(round((finished_at - started_at) * 1000))),
        "status": "success" if success else "error",
        "provider_name": provider_name or "",
        "account_username": account_username or "",
        "model": model or "",
        "upstream_status": int(upstream_status) if str(upstream_status or "").isdigit() else upstream_status,
        "error": error_text,
    }
    # 本次上游请求实际发了什么（出站采集）。内层同账号重试每轮都会重新采集，
    # 这里在收尾时快照一次，详情页的「供应商请求明细」就能逐轮看到真实请求，
    # 而不是只有最后一条主日志的 body。
    steps = outbound_log.compact_steps()
    if steps:
        # 仍只留请求骨架，避免重复正文撑大 Postgres 主表。
        entry["request_steps"] = [
            {key: value for key, value in step.items() if key != "body"}
            for step in steps
        ]
    # 这一轮上游实际返回了什么：失败轮的正文在 route_info（错误响应体），成功轮由调用方传入。
    # 同样进 Postgres jsonb，因此限长截断；完整正文仍由主日志（ClickHouse）承载。
    _attach_attempt_response(entry, response_body, response_headers)
    if "response_body" not in entry and isinstance(error, HTTPException):
        _attach_attempt_response(entry, error.detail, response_headers)
    attempts.append(entry)


def _channel_retry_total_duration(attempts: list[dict]) -> int:
    return sum(int(item.get("duration_ms") or 0) for item in attempts)


# 请求明细里单轮返回正文的上限：明细进 Postgres 的 channel_retry_attempts JSONB，
# 一次客户端请求最多十几轮，必须限长；完整正文仍在主日志（ClickHouse）。
_RETRY_ATTEMPT_RESPONSE_MAX_CHARS = 8000


def _attach_attempt_response(entry: dict, response_body, response_headers: dict | None) -> None:
    """把这一轮上游返回写进明细条目（限长 + 标出截断，不静默丢）。"""
    # 请求明细直接进 Postgres JSONB，不经过 ClickHouse payload writer 的脱敏，
    # 所以在这里按同一口径遮一次凭据键（上游回显 token 的情况真实存在）。
    try:
        from request_payload_writer import payload_writer

        if isinstance(response_body, str):
            try:
                response_body = json.loads(response_body)
            except (ValueError, TypeError):
                pass
        response_body = _redact_retry_response(response_body)
        response_body = payload_writer._sanitize_value("response_body", response_body)
        response_body = payload_writer._coerce_json_safe(response_body)
    except Exception:  # noqa: BLE001 - 脱敏失败时宁可不存，也不裸存
        response_body = None
    if isinstance(response_headers, dict) and response_headers:
        entry["response_headers"] = _sanitize_headers(response_headers)
    if response_body in (None, "", {}, []):
        return
    if isinstance(response_body, str):
        if len(response_body) > _RETRY_ATTEMPT_RESPONSE_MAX_CHARS:
            entry["response_body"] = response_body[:_RETRY_ATTEMPT_RESPONSE_MAX_CHARS] + "...[truncated]"
            entry["response_truncated"] = True
            entry["response_chars"] = len(response_body)
        else:
            entry["response_body"] = response_body
        return
    try:
        size = len(json.dumps(response_body, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        size = 0
    if size > _RETRY_ATTEMPT_RESPONSE_MAX_CHARS:
        entry["response_truncated"] = True
        entry["response_chars"] = size
        entry["response_body"] = json.dumps(response_body, ensure_ascii=False, default=str)[:_RETRY_ATTEMPT_RESPONSE_MAX_CHARS] + "...[truncated]"
    else:
        entry["response_body"] = response_body


def _next_attempt_no(route_info: dict) -> int:
    """取消收尾的调用序号按此前已结束的明细顺延。"""
    attempts = route_info.get("channel_retry_attempts") or []
    return max((int(item.get("attempt_no") or 0) for item in attempts), default=0) + 1


class _RequestLogState:
    """一个客户端请求的单行日志身份与上游调用明细。

    组回退会重新进入渠道重试循环；若各层各自新建键/明细，一个客户端请求就会变成多条
    request_logs。由组编排层持有本对象并透传，重试（同账号/换候选/换组）都只往里追加。
    """

    __slots__ = ("attempt_key", "started_at", "attempts", "attempt_no", "started", "finalized")

    def __init__(self) -> None:
        self.attempt_key = uuid.uuid4().hex
        self.started_at = time.time()
        self.attempts: list[dict] = []
        self.attempt_no = 0
        self.started = False
        self.finalized = False


async def _finalize_open_retry_log(
    *, request_id, route_info: dict, model, messages, stream, api_key, api_key_name,
    request_headers, client_request_path, client_request_body, started_at: float,
    attempts: list[dict], status: str, error: str,
) -> None:
    """结束一条尚未收尾的单行日志，但不追加明细。

    用于「选路阶段」退出（客户端断开、API Key 失效、无可用候选）：这一轮没有真实
    上游调用，不能伪造一条明细；只用此前最后一次真实调用的 route + 已有明细收尾。
    """
    if not route_info.get("provider"):
        return
    route = dict(route_info)
    route["channel_retry_attempts"] = attempts
    await _finalize_channel_attempt_log(
        request_id=request_id, route_info=route, model=model, messages=messages,
        stream=stream, api_key=api_key, api_key_name=api_key_name,
        request_headers=request_headers, client_request_path=client_request_path,
        client_request_body=client_request_body, attempt_start=started_at,
        duration_ms_override=_channel_retry_total_duration(attempts),
        success=False, status=status, response_body=None, error=error, usage=None,
    )


def _redact_retry_response(value):
    """补齐返回里的常见凭据别名与 JSON 字符串，不误伤用量 token 字段。"""
    if isinstance(value, dict):
        secrets = {"accesstoken", "refreshtoken", "idtoken", "apikey", "clientsecret", "jwt"}
        return {
            str(key): "***" if str(key).lower().replace("_", "").replace("-", "") in secrets
            else _redact_retry_response(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_retry_response(item) for item in value]
    if isinstance(value, str):
        text = value.lstrip()
        # 上游回显的 JSON（含 SSE data: 帧）：解析后按键名遮蔽，解析不了就原样保留。
        candidate = text[5:].lstrip() if text.startswith("data:") else text
        if candidate.startswith(("{", "[")):
            try:
                return _redact_retry_response(json.loads(candidate))
            except (ValueError, TypeError):
                pass
    return value


def _is_transient_request_exception(error: Exception) -> bool:
    """只把明确的网络/传输/超时异常交给渠道重试。"""
    return isinstance(error, (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, ConnectionError))


def _inner_retry_limit(provider_name: str | None, *, is_test: bool = False, is_probe: bool = False) -> int:
    """单个候选上最多发几次上游请求（同账号原地重发，不重新选路）。

    管理端 ``retry_count`` 是「首次之外的额外重试次数」：配 1 → 首次失败后同账号再发
    1 次（本候选最多 2 次）；配 4 → 最多 5 次。内层次数**不消耗也不受外层全局预算
    截断**：本候选的这些请求全部失败后，才交 ``retry.max_retries`` 的外层选路换候选。
    测试/探测模式不放大上游请求（探测只发一次，避免对已知异常账号反复打）。
    """
    if is_test or is_probe or not provider_name:
        return 1
    try:
        return max(1, config.Config.get_provider_retry_count(provider_name) + 1)
    except Exception:
        return 1


def _inner_retry_extra_status_codes(provider_name: str | None) -> set[int]:
    """渠道配置的额外内层重试状态码；读不到时按空集合（只保留 429/5xx 默认口径）。"""
    if not provider_name:
        return set()
    try:
        return config.Config.get_provider_extra_retry_status_codes(provider_name) or set()
    except Exception:
        return set()


def _should_inner_retry(
    *,
    error: Exception,
    provider_name: str | None,
    stream: bool,
    downstream_started: bool,
    inner_index: int,
    inner_limit: int,
) -> bool:
    """内层同账号原地重试的最终判定：既要够资格，也要还有次数余额。

    资格判定收口在 ``retry_policy.classify_inner_retry``，这里只补两件调用方才知道的
    事：内层预算是否用完，以及渠道配置的额外状态码。
    """
    if inner_index >= inner_limit - 1:
        return False
    extra_retry_status_codes = _inner_retry_extra_status_codes(provider_name)
    non_retryable_override = None
    if isinstance(error, HTTPException):
        non_retryable_override = _is_non_retryable_upstream_error(error)
    return retry_policy.classify_inner_retry(retry_policy.FailureInput(
        is_http_exception=isinstance(error, HTTPException),
        status_code=error.status_code if isinstance(error, HTTPException) else None,
        detail=error.detail if isinstance(error, HTTPException) else str(error),
        downstream_started=bool(stream and downstream_started),
        stream=stream,
        cancelled=False,
        # 内层判定与外层候选余额无关：本次是否能原地重发只看错误性质 + 内层预算。
        candidates_remaining=True,
        upstream_started=True,
        non_retryable_override=non_retryable_override,
        transient_exception=_is_transient_request_exception(error),
        retryable_incomplete_response=isinstance(error, (IncompleteStreamError, EmptyNonStreamResponseError)),
        extra_retry_status_codes=extra_retry_status_codes,
    ))


def _freeze_match_body(error: Exception, raw_body=None) -> list:
    """拼出冻结规则 condition="body" 的匹配候选体（按优先级）。

    两处来源都要，同一份规则应能两种都写：
    - 上游原始响应体 raw_body：通道用 record_router_response_body 记下的原文（字符串
      分片列表 / 整段 JSON），字段名是上游自己的（如 code / msg）；
    - 异常 detail：可能已被渠道归一成 {"error": {...}} 信封——字段路径写成
      error.code 才能取到。

    返回 list 交给 match_freeze_rules 逐个尝试；空 list 时 body 规则一律不命中。
    """
    candidates: list = []
    raw = raw_body
    if isinstance(raw, list) and raw:
        # 流式响应体是「分片列表」，错误信封在尾部：只拼末尾若干片，别把整段历史流搬进内存。
        tail: list[str] = []
        size = 0
        for item in reversed(raw):
            piece = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            tail.append(piece)
            size += len(piece)
            if size >= 20000:
                break
        raw = "".join(reversed(tail))
    if isinstance(raw, (str, dict)) and raw:
        candidates.append(raw)
    detail = getattr(error, "detail", None) if isinstance(error, HTTPException) else None
    if isinstance(detail, (dict, list)):
        candidates.append(detail)
    elif isinstance(detail, str) and detail.strip():
        candidates.append(detail)
    return candidates


def _record_attempt_failure_to_pool(
    pool,
    username: str | None,
    error: Exception,
    *,
    error_text: str,
    retryable_status: bool,
    routed_model: str | None,
    response_headers=None,
    response_body=None,
) -> None:
    """把一次候选失败按错误类型落进 ProviderPool 的账号状态（唯一收口点）。

    分流优先级（docs/channel-error-semantics-design.md）：
    1. 渠道语义异常（ChannelError 家族）→ ``apply_channel_error``：spec 明说这是什么错
       （凭证失效/额度耗尽/临时冻结带时长），按 kind 写 category，不经状态码猜测。
       已落到账号（返回 freeze/no_freeze）后**到此为止**——绝不能再走兜底：
       ``mark_account_exception`` 按规则表/兜底冷却写入 category="" 的普通冻结，会把刚写的
       credential/quota 覆盖掉——「凭证失效·需重新授权」变成「永久冻结/冷却」，且无到期
       变成 300s 后又回可选（死 refresh_token 的账号每 5 分钟被重新选中再失败，
       实测 2026-10-21 两个账号 7 小时被重打 40+ 次）。同理 no_freeze 声明
       （UpstreamTransient/RateLimited/InvalidRequest）也会被兜底冷却违反。
    2. 裸 HTTPException → 渠道 freeze_policy（状态码/响应头/错误码/模型都是匹配上下文，
       如 403 当天不可用）。命中规则即冻结；未命中且可重试时才走 handle_response_error
       的全局 cooldown 兜底；未命中且不可重试（普通参数错）不冻结。
       语义异常但收口没落到账号（apply_channel_error 返回空，如账号不在池内）也回落
       这里，行为不变。
    3. 非 HTTP 异常（网络层等）→ mark_account_exception 按异常规则/兜底冷却。
    """
    from providers.base import ChannelError

    channel_error_handled = False
    if isinstance(error, ChannelError):
        handled = pool.apply_channel_error(username, error, model_id=routed_model)
        channel_error_handled = handled in ("freeze", "no_freeze")
    if channel_error_handled:
        return
    # condition="body" 的响应体规则要拿真响应体匹配：上游原文（record_router_response_body）
    # + 异常 detail 信封，两者一起给，规则写 code/msg 或 error.code 都能命中。
    freeze_body = _freeze_match_body(error, response_body)
    if isinstance(error, HTTPException):
        if not pool.apply_freeze_policy(
            username,
            status_code=error.status_code,
            headers=response_headers,
            model_id=routed_model,
            reason=error_text,
            error_code=getattr(error, "code", None),
            body=freeze_body,
        ) and retryable_status:
            pool.handle_response_error(username, error.status_code, error_text, model_id=routed_model)
    elif not isinstance(error, EmptyNonStreamResponseError):
        pool.mark_account_exception(
            username,
            reason=error_text,
            error_code=getattr(error, "code", None),
            model_id=routed_model,
            body=freeze_body,
        )


async def _handle_attempt_failure(
    *,
    error: Exception,
    route_info: dict,
    provider_name: str | None,
    username: str | None,
    model: str,
    retry_count: int,
    total_attempts: int,
    request_id: str | None,
    messages: list,
    stream: bool,
    downstream_started: bool,
    api_key: str | None,
    api_key_name: str | None,
    request_headers: dict | None,
    client_request_path: str | None,
    client_request_body: dict | None,
    attempt_start: float,
    attempt_stream_summary: dict | None,
    client,
    session_id: str | None,
    is_test: bool,
    is_probe: bool = False,
    tried_accounts: list[tuple[str, str]],
    inner_retry_pending: bool = False,
    finalize_log: bool = True,
    session_route_model: str | None = None,
) -> tuple[retry_policy.FailureDecision, dict]:
    """一次失败的统一收口：日志、健康度、冻结/排除和重试决策各只执行一处。

    ``inner_retry_pending=True`` 表示本次失败之后还要在**同一账号**上原地重发（渠道内层
    重试未耗尽）。此时只做「每次请求都该做」的部分——落一条独立日志行 + 记健康度——
    而跳过候选级收尾：不追加 ``tried_accounts``、不做冻结/cooldown。否则内层重试会把
    自己用的账号排除掉，导致内层耗尽后外层反而选不到它，也会让一次瞬时 429 被当成多次
    独立失败去冻结账号。

    失败收口口径随请求模式分流：
    - ``is_test``（手动测试）：不记健康度、不冻结——测试只验证连通性，不改账号态。
    - ``is_probe``（定时检测）：与正常请求完全一致地记健康度 + 冻结，不再有独立开关。
    - 默认（正常请求）：完整健康度 + 冻结。

    「失败刷新冻结周期」不再是请求级开关：已冻结对象是否按新周期重设 TTL，由失败对象
    所属渠道的 ``freeze_policy.refresh_freeze_on_failure`` 在 ProviderPool 冻结写入点判定，
    对正常请求、定时检测、响应头规则一视同仁。
    """
    error_text = _error_message_from_detail(error.detail) if isinstance(error, HTTPException) else str(error)
    # 失败收口前先补一次出站请求：管理端「账号测试」的诊断直接从 last_route_info 取
    # 渠道请求体/路径（finalize_log=False 的路径不会走到 _finalize_channel_attempt_log），
    # 不在这里补，测试失败时就只能看到空白的「供应商请求」。
    _fill_router_request_from_outbound(route_info)
    retryable_status = (
        not isinstance(error, HTTPException)
        or error.status_code == 429
        or error.status_code >= 500
    )
    # 是否执行健康度/冻结收口：手动测试永不执行；定时检测与正常请求一致执行。
    # 「已冻结是否刷新 TTL」下沉到渠道配置判定，不在此按请求模式分流。
    apply_failure_handling = not is_test

    if provider_name:
        if apply_failure_handling:
            ModelClientPool.record_channel_failure(provider_name, username, error_text)
            if retryable_status:
                ModelClientPool.record_account_failure(
                    provider_name, username, error_text, session_id=session_id
                )
            # 401 凭据死是条件态：这个账号不会自己恢复。若会话还钉在它身上，必须在同一处
            # 解钉，否则该对话在整个 SESSION_PIN_TTL 内都选不到任何账号（永远报
            # session_pinned_account_unavailable）。其它失败（429/5xx）是瞬态的，保留钉住。
            if isinstance(error, HTTPException) and error.status_code == 401:
                ModelClientPool.release_session_pin(session_id, provider_name)
            # 会话线路记忆：本次请求失败就退出该线路（用户口径：报错就清掉记忆）。
            # 只解「本次实际走的这条线路」，不影响同会话其它模型的记忆；
            # 本次内层重试还会在同账号重发时不清（inner_retry_pending），避免抖动即漂移。
            if not inner_retry_pending:
                ModelClientPool.release_session_route(
                    session_id, provider_name, model_id=session_route_model or model, username=username,
                )
        if finalize_log:
            route_info = await _finalize_failed_attempt(
                error=error,
                route_info=route_info,
                provider_name=provider_name,
                username=username,
                model=model,
                retry_count=retry_count,
                request_id=request_id,
                messages=messages,
                stream=stream,
                api_key=api_key,
                api_key_name=api_key_name,
                request_headers=request_headers,
                client_request_path=client_request_path,
                client_request_body=client_request_body,
                attempt_start=attempt_start,
                attempt_stream_summary=attempt_stream_summary,
                status=_attempt_failure_status(error),
            )
        else:
            route_info = dict(route_info)
            route_info["status"] = "error"
            route_info["error"] = error_text
            if isinstance(error, HTTPException):
                route_info["upstream_status"] = str(error.status_code)
        if client is not None and apply_failure_handling and not inner_retry_pending:
            tried_accounts.append((provider_name, username))
            pool = ModelClientPool.get_provider_pool(provider_name)
            if pool:
                _record_attempt_failure_to_pool(
                    pool, username, error,
                    error_text=error_text,
                    retryable_status=retryable_status,
                    routed_model=route_info.get("routed_model") or model,
                    response_headers=route_info.get("response_headers"),
                    response_body=route_info.get("router_response_body"),
                )
    else:
        route_info = {
            "provider": None,
            "account": None,
            "requested_model": model,
            "routed_model": model,
            "retry": retry_count,
            "status": "error",
            "error": error_text,
        }
        if isinstance(error, HTTPException):
            route_info["upstream_status"] = str(error.status_code)

    non_retryable_override = None
    if isinstance(error, HTTPException):
        non_retryable_override = _is_non_retryable_upstream_error(error)
    # 出口是否会把本错误归一成 400+固定 code（canonical 命中且开关开启）。与
    # _canonical_context_overflow_exception 同条件；仅此时 classify_failure 允许它
    # 绕过状态码白名单，避免开关关闭时把上游 500/502 原样吐给客户端。
    overflow_canonical_active = bool(
        isinstance(error, HTTPException)
        and retry_policy.canonicalize_upstream_error(error.status_code, error.detail) is not None
        and config.Config.context_overflow_not_retryable_enabled()
    )
    decision = retry_policy.classify_failure(retry_policy.FailureInput(
        is_http_exception=isinstance(error, HTTPException),
        status_code=error.status_code if isinstance(error, HTTPException) else None,
        detail=error.detail if isinstance(error, HTTPException) else str(error),
        downstream_started=bool(stream and downstream_started),
        stream=stream,
        cancelled=False,
        candidates_remaining=retry_count < total_attempts - 1,
        upstream_started=client is not None,
        non_retryable_override=non_retryable_override,
        overflow_canonical_active=overflow_canonical_active,
        transient_exception=_is_transient_request_exception(error),
        # 流式不完整响应（空流/零 completion，且尚未向客户端输出）与非流式空响应都视为
        # 候选渠道响应质量问题，允许切候选/同账号重试；已输出由 downstream_started 分支优先阻止。
        retryable_incomplete_response=isinstance(error, (IncompleteStreamError, EmptyNonStreamResponseError)),
        # 渠道额外重试码只在内层同账号判定里起作用（见 classify_inner_retry）；传给
        # classify_failure 是为了让外层决策拿到完整输入快照，不改变外层换候选口径。
        extra_retry_status_codes=_inner_retry_extra_status_codes(provider_name),
    ))
    return decision, route_info


async def _api_key_name(api_key: str | None) -> str:
    if not api_key:
        return ""
    cfg = await config.Config.get_api_key_config(api_key) or {}
    return cfg.get("name") or cfg.get("remark") or api_key[:12]


def _sanitize_headers(headers) -> dict:
    from security import sanitize_header_value

    result = {}
    for key, value in dict(headers or {}).items():
        result[str(key)] = sanitize_header_value(key, value)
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
    # Codex 客户端身份由 originator + UA 判定（两者都是 codex 专有，不与其它客户端冲突）：
    # - 终端版（codex-tui）：originator: codex-tui、UA codex-tui/<ver> ... (codex-tui; <ver>)；
    #   旧版 UA 形如 codex_cli_rs/...，也归 tui。
    # - 桌面版：originator / UA 含 Codex Desktop。
    originator = normalized.get("originator", "").lower()
    if originator == "codex-tui" or "codex-tui/" in user_agent or "codex_cli" in user_agent:
        return "codex-tui"
    if "codex desktop" in originator or "codex desktop" in user_agent:
        return "codex-cli"

    if "claude-cli/" in user_agent or user_agent == "claude-code":
        return "claude-code"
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
    # WorkBuddy（腾讯 CodeBuddy 桌面客户端）：user-agent 含 workbuddy/，或显式带
    # x-ide-name=WorkBuddy / x-codebuddy-request=1 兜底（CLI 版 CodeBuddy 也会带后者）。
    if "workbuddy/" in user_agent or normalized.get("x-ide-name", "").lower() == "workbuddy" or normalized.get("x-codebuddy-request") == "1":
        return "workbuddy"
    # DeepSeek Harness（dsh）桌面/CLI 客户端：UA 形如
    # deepseek-harness/0.2.2-rc.5 (+https://github.com/deepseek-ai/deepseek-harness) dsh-profile/desktop。
    # 其余具名规则都不命中它，需显式识别，否则日志里客户端类型会落到 unknown/协议兜底。
    if "deepseek-harness" in user_agent or "dsh-profile/" in user_agent:
        return "deepseek-harness"
    # 兜底放在所有具名 UA 之后：中间代理剥掉 UA/originator 时，x-codex-turn-metadata /
    # x-codex-window-id 仍是 codex 专属头，出现即按终端版处理（codex 流量的大头）。
    if normalized.get("x-codex-turn-metadata") or normalized.get("x-codex-window-id"):
        return "codex-tui"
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

    # Responses 协议的 Codex 请求没有 messages，身份声明放在 instructions；
    # 代理剥掉 headers 时仍可通过这个强特征识别。
    instructions = body.get("instructions")
    instruction_text = _content_text(instructions).strip().lower()
    if instruction_text.startswith("you are codex") or "coding agent based on gpt-5" in instruction_text:
        return "codex-tui"

    messages = body.get("messages")
    if isinstance(messages, list) and messages:
        first_message = messages[0]
        if isinstance(first_message, dict) and first_message.get("role") in ("system", "developer"):
            text = _content_text(first_message.get("content")).strip().lower()
            if text.startswith("you are claude code") or "anthropic's official cli for claude" in text:
                return "claude-code"
            if text.startswith("you are codex") or "coding agent based on gpt-5" in text:
                return "codex-tui"
            if text.startswith("you are a title generator") and "you output only a thread title" in text:
                return "opencode"

    # 某些客户端会把系统消息全部放入 Responses input（developer message）。
    input_items = body.get("input")
    if isinstance(input_items, list):
        for item in input_items[:4]:
            if not isinstance(item, dict) or item.get("role") not in ("system", "developer"):
                continue
            text = _content_text(item.get("content")).strip().lower()
            if "you are codex" in text or "coding agent based on gpt-5" in text:
                return "codex-tui"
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


# client_type → 管理端/日志展示用的中文标签。_client_label 据此回退。
# 之前引用了未定义的 CLIENT_PRESET_LABELS（运行即 NameError），此处一并补齐。
CLIENT_PRESET_LABELS = {
    "claude-code": "Claude Code",
    "codex-cli": "Codex CLI",
    "codex-tui": "Codex TUI",
    "codex-openai": "Codex OpenAI",
    "opencode": "OpenCode",
    "cursor": "Cursor",
    "cline": "Cline",
    "roo-code": "Roo Code",
    "gemini-cli": "Gemini CLI",
    "workbuddy": "WorkBuddy (Tencent)",
    "deepseek-harness": "DeepSeek Harness",
    "anthropic": "Anthropic",
    "responses": "Responses",
    "openai": "OpenAI",
}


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


async def _resolve_compress_candidates(body: dict, api_key: str | None) -> tuple[list[str] | None, dict | None]:
    """识别「上下文压缩」请求 → 返回 (压缩候选列表，识别命中信息)；非压缩/未配置返回 (None, None)。

    与早期"改写 body.model"的方案不同：这里**不改写 body**，只把候选列表透传给选路层
    （`_chat_with_retry_for_model` → `acquire_client_with_provider(compression_candidates=...)`），
    让选路层按"窗口从大到小 + 关掉本地窗口过滤"挑一个发上游——上游用其真实窗口裁决，
    不再因本地窗口估算把压缩打成 no_available_account。压缩模型配置从「被压缩的模型」
    （自定义模型/模型策略/真实模型，model_groups 同表）上读，与 selection_strategy /
    backup_group 同族，绝不写进模型元数据（避免污染 /v1/models）。

    - 命中识别后剥离第一方保留键 ``_purpose``（绝不下发上游）。
    - 压缩候选读 ``config.Config.get_model_group_compress_models``，空列表 = 未配置 = 当作非压缩走原模型。
    - 第二返回值是 ``compaction_detect.detect_compaction`` 的命中 dict（{"client","marker","source"}），
      与候选列表解耦——没配压缩模型也照常返回命中，供请求日志打「压缩」标记。
    """
    if not isinstance(body, dict):
        return None, None
    hit = compaction_detect.detect_compaction(body)
    if not hit:
        return None, None
    # 剥离保留键，避免下发上游（responses 的原样透传路径会把它带出去）。
    body.pop(compaction_detect.EXPLICIT_BODY_KEY, None)
    requested_model = body.get("model")
    if not requested_model:
        return None, hit
    candidates = await config.Config.get_model_group_compress_models(str(requested_model))
    if not candidates:
        return None, hit
    logger.info(
        "[compaction] armed compress route: client={} source={} model={} candidates={}",
        hit["client"], hit["source"], requested_model, candidates,
    )
    return candidates, hit


async def _prepare_client_request_body(body: dict, api_key: str | None, headers: dict | None, endpoint: str, protocol: str = "openai") -> tuple[dict, str]:
    if model_catalog.is_internal_model_id(body.get("model")):
        raise HTTPException(
            status_code=400,
            detail=_openai_error(
                "The requested model is not available.",
                "invalid_request_error",
                "model_not_found",
                "model",
            ),
        )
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
        if chunk.get("text") or chunk.get("content") or chunk.get("tool_calls") or chunk.get("function_call") or chunk.get("thinking") or chunk.get("reasoning_content") or chunk.get("reasoning"):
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


def _openai_stream_error_chunk(message: str, code: str = "rate_limit_exceeded", error_type: str = "rate_limit_error", status_code: int = 429, context_window: int | None = None) -> str:
    payload = {"error": {"message": normalize_upstream_error_message(message) or message, "type": error_type, "code": code, "status_code": status_code}}
    if context_window:
        payload["error"]["context_window"] = context_window
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class StreamStartedChannelError(Exception):
    def __init__(self, message: str, status_code: int = 429, code: str = "rate_limit_exceeded", error_type: str = "rate_limit_error", last_route_info: dict | None = None, upstream_status: int | None = None, context_window: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.error_type = error_type
        self.last_route_info = last_route_info or {}
        self.upstream_status = upstream_status
        self.context_window = context_window


def _stream_error_from_exception(error: Exception, last_route_info: dict | None = None) -> StreamStartedChannelError:
    upstream_status = error.status_code if isinstance(error, HTTPException) else None
    # 默认口径：绝不把上游/内部原始错误文案透传给客户端。流式失败（已开始输出后上游报错、
    # 或重试耗尽）与非流式最终 429 对齐——统一 429 + rate_limit + 英文业务 message。
    # 真实 upstream_status 仍随 last_route_info/日志保留，供内部排查。
    message = TERMINAL_ERROR_MESSAGES.get("rate_limit_exceeded", "Rate limit exceeded; please retry later.")
    code = "rate_limit_exceeded"
    error_type = "rate_limit_error"
    status_code = 429
    context_window = None
    if isinstance(error, HTTPException):
        # 额度/积分耗尽（流已开始后才撞上）：客户端要看到「积分用尽」而不是笼统限流。
        # 与 openai_http_exception_handler 的 QuotaExhausted 分支同口径：429 +
        # insufficient_quota，上游原文只进日志。
        if isinstance(error, QuotaExhausted):
            return StreamStartedChannelError(
                TERMINAL_ERROR_MESSAGES.get("quota_exhausted", "Upstream quota exhausted."),
                status_code=429,
                code="insufficient_quota",
                error_type="insufficient_quota",
                last_route_info=last_route_info or getattr(error, "_last_route_info", {}) or {},
                upstream_status=upstream_status,
            )
        # 唯一例外：上下文超限。零 IO 的硬编码超限识别先行，命中且开关开时才归一。
        canonical = retry_policy.canonicalize_upstream_error(upstream_status, error.detail)
        if canonical is not None and config.Config.context_overflow_not_retryable_enabled():
            # 超限统一出口：message/code 由分类查表固定，不来自上游；窗口大小若上游原文带出则回显。
            message = canonical.display_message
            code = canonical.code
            error_type = canonical.type
            status_code = canonical.status_code
            context_window = canonical.window
    return StreamStartedChannelError(
        message,
        status_code=status_code,
        code=code,
        error_type=error_type,
        last_route_info=last_route_info or getattr(error, "_last_route_info", {}) or {},
        upstream_status=upstream_status,
        context_window=context_window,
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


def _chunk_is_done_only(chunk) -> bool:
    """chunk 是否是一个只承载 [DONE] 标记的 SSE 字符串。

    含 usage 的 chunk、含 choices/delta 的内容 chunk、dict 形态的内部块
    都不算——这些要么顺序本就对，要么内部消费不外泄。
    """
    if not isinstance(chunk, str) or "[DONE]" not in chunk:
        return False
    seen = False
    for p in iter_sse_payloads(chunk):
        seen = True
        if p != "[DONE]":
            return False
    return seen


async def _normalize_usage_before_done(stream_iter):
    """SSE usage 顺序归一：把上游发在 ``[DONE]`` *之后* 的 usage chunk 提到 *之前*。

    部分 OpenAI 兼容上游在流末尾先发 ``data: [DONE]`` 再补一个 usage chunk
    （不合规范）。规范客户端（OpenAI SDK、dsh 等）读到 [DONE] 即结束，
    永远看不到 usage，导致客户端侧用量统计全丢。

    这里在转发层修正顺序：暂存 [DONE] 这一条 chunk，peek 下一个——

    - 是纯 usage chunk（_extract_usage_payload 能解出 usage 且无 choices/delta
      内容）→ 先发 usage 再发 [DONE]
    - 其它任何 chunk（含内部 dict 块、内容 chunk、又一个 [DONE]）→ 先发
      [DONE] 再透传该 chunk

    只暂存 [DONE] 一条，不缓冲整条流。上游若在 [DONE] 后挂起不开，由既有
    SSE 读超时兜底，与未归一时客户端等待连接关闭的行为等价。
    """
    buffered_done: str | None = None
    async for chunk in stream_iter:
        if buffered_done is None:
            if isinstance(chunk, str) and _chunk_is_done_only(chunk):
                buffered_done = chunk
                continue
            yield chunk
            continue
        # 暂存了 [DONE]，看这个 chunk
        if isinstance(chunk, str) and not _chunk_is_done_only(chunk):
            # 纯 usage chunk 判定：解析出 usage 且无 choices / delta 内容
            usage = _usage_from_stream_chunk(chunk)
            if usage:
                # 提前发 usage；[DONE] 继续暂存，好让后续连排的 usage 也能提前
                yield chunk
                continue
        # 其它任何情况：先 flush [DONE]，再透传当前 chunk
        yield buffered_done
        buffered_done = None
        if isinstance(chunk, str) and _chunk_is_done_only(chunk):
            buffered_done = chunk
        else:
            yield chunk
    # 流自然结束，flush 暂存的 [DONE]
    if buffered_done is not None:
        yield buffered_done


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



# tokenizer 规则由 usage_utils 内置模型族策略维护，不从用户主配置读取。
# set_tokenizer_rules_getter 仍保留给兼容测试/内部校准，不在生产启动时安装配置 getter。



def _normalize_usage(usage: dict | None) -> dict:
    return normalize_usage(usage)


def _usage_value(usage: dict, *keys: str) -> int:
    return usage_value(usage, *keys)


def _usage(result: dict, request_body: dict | None = None, estimate: bool = True, model: str = "", estimated_prompt_tokens: int = 0) -> dict:
    usage = result.get("usage") or {}
    normalized = normalize_usage(usage)
    # 逐分量兜底：任一必需分量为 0 就按内容估算补齐（真实值优先，估算只补 0）。
    # 不能用「各分量之和 <= 0」当闸门——只要另一个分量非零，为 0 的分量就永远补不上：
    # 典型是上游给了有效 prompt_tokens 却报 completion=0，prompt 单独为 0 也同理。
    if estimate and request_body is not None and (
        normalized["prompt_tokens"] <= 0 or normalized["completion_tokens"] <= 0
    ):
        return fill_usage_with_estimate(normalized, estimate_usage(request_body, result, model=model, estimated_prompt_tokens=estimated_prompt_tokens))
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
    # 内部封装对象（如 chat_anthropic 非流式返回的 {"_passthrough_anthropic": True, "body": {...}}）：
    # 真实内容在嵌套的 body 里，必须递归识别。
    body = data.get("body")
    if isinstance(body, dict) and _response_has_content(body):
        return True
    choices = data.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message") or choice.get("delta")
            if isinstance(msg, dict):
                # thinking 与 reasoning 同为真实模型输出：非流式响应只带思考、
                # 正文为空时不能判成空响应（口径与 _has_first_token_content 对齐）。
                if (msg.get("content") or msg.get("tool_calls") or msg.get("reasoning_content")
                        or msg.get("reasoning") or msg.get("thinking")):
                    return True
    if isinstance(data.get("content"), (list, str)) and data["content"]:
        return True
    if isinstance(data.get("events"), list) and data["events"]:
        return True
    return False


def _append_content_text(content, parts: list[str]) -> None:
    """把 OpenAI content（str 或多模态 parts 列表）里的文本片段追加到 parts。"""
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)


def _collect_response_content_text(data, parts: list[str]) -> None:
    """递归收集响应里的可见文本（content 字段），供正则匹配。

    覆盖 OpenAI choices[].message/delta.content、Responses API 的 output_text/
    output[].content[].text、Anthropic passthrough 嵌套 body，以及顶层 content/events。
    reasoning 不计入，避免 thinking 文本误命中拦截规则。
    """
    if not isinstance(data, dict):
        return
    body = data.get("body")
    if isinstance(body, dict):
        _collect_response_content_text(body, parts)
    response = data.get("response")
    if isinstance(response, dict):
        _collect_response_content_text(response, parts)
    output_text = data.get("output_text")
    if isinstance(output_text, str):
        parts.append(output_text)
    delta = data.get("delta")
    if isinstance(delta, dict):
        _append_content_text(delta.get("text") or delta.get("content"), parts)
    elif isinstance(delta, str) and data.get("type") == "response.output_text.delta":
        parts.append(delta)
    content_block = data.get("content_block")
    if isinstance(content_block, dict):
        _append_content_text(content_block.get("text") or content_block.get("content"), parts)
    choices = data.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("message") or choice.get("delta")
            if isinstance(msg, dict):
                _append_content_text(msg.get("content"), parts)
                _append_content_text(msg.get("text"), parts)
    candidates = data.get("candidates")
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            candidate_content = candidate.get("content")
            if not isinstance(candidate_content, dict):
                continue
            for part in candidate_content.get("parts") or []:
                if isinstance(part, dict):
                    _append_content_text(part.get("text"), parts)
    output = data.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            # 显式取 item.text；item.content（多模态 parts 列表）交给下方递归统一处理，避免重复。
            _append_content_text(item.get("text"), parts)
            _collect_response_content_text(item, parts)
    _append_content_text(data.get("content"), parts)
    events = data.get("events")
    if isinstance(events, list):
        for event in events:
            if isinstance(event, dict):
                _append_content_text(event.get("text") or event.get("content"), parts)
                _collect_response_content_text(event, parts)


def _extract_response_content_text(body) -> str:
    """从非流式响应体提取可见文本，拼成单段字符串供正则匹配。"""
    parts: list[str] = []
    _collect_response_content_text(body, parts)
    return "".join(parts)


def _intercepted_by_output_rule(content: str) -> str | None:
    """异常输出拦截：content 命中任一启用规则即返回规则名，否则 None。

    零 IO 判定（编译后的规则已缓存）；空 content 直接返回 None，让现有的
    空响应/零 completion 兜底先走。整体开关关闭时 get_compiled 返回空列表，本函数自然放行。
    """
    if not content:
        return None
    patterns = config.Config.get_compiled_output_interception_patterns()
    for name, match_type, matcher in patterns:
        if match_type == "text":
            if matcher in content:
                return name
        elif matcher.search(content):
            return name
    return None


def _attempt_failure_status(error: Exception) -> str:
    """一次 attempt 失败落到请求日志的 status：命中「异常输出拦截」时单列
    ``output_intercepted``，不再和真空响应（``empty_non_stream``）混为一谈。

    两者都走同一套换候选重试语义（同为 IncompleteStreamError/EmptyNonStreamResponseError），
    仅日志口径区分：拦截命中说明上游其实回了完整正文、只是命中了规则；空响应才是
    真的没有内容。
    """
    if is_output_intercepted_error(error):
        return "output_intercepted"
    return "empty_non_stream" if isinstance(error, EmptyNonStreamResponseError) else "error"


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
    # 但零的只是 completion 这一个分量：上游给的有效 prompt/cached 必须原样保留，
    # 下游 _usage(..., estimate=True) 会按内容逐分量把 completion 补回来。
    # 这里整包 del usage 会把有效 prompt 一起丢掉，估算口径一旦读不到输入键，
    # 有效 prompt 就被记成 0——见 usage-prompt-tokens-doubled.md 的姐妹问题。
    if payload_has_content:
        return

    _raise_zero_completion_usage(stream)


def _chunk_has_stream_content(chunk) -> bool:
    """协议无关的内容检测：判断原始 chunk 是否包含实际生成内容。

    覆盖 OpenAI / Gemini（经 base.py 转为 OpenAI 格式）、
    Anthropic（content_block_delta / content_block_start）、
    Responses API（response.output_text.delta / response.output_item.added）等格式。
    """
    if isinstance(chunk, dict):
        return _response_has_content(chunk) or _has_first_token_content(chunk)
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
            )):
                return True
            continue
        if not isinstance(obj, dict):
            continue
        for choice in obj.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta, dict):
                # thinking 系列与 reasoning 同属真实输出；口径与 _has_first_token_content 对齐，
                # 避免 reasoning-only 的 OpenAI 形态 delta 被判成空流。
                if (delta.get("content") or delta.get("tool_calls") or delta.get("reasoning_content")
                        or delta.get("reasoning") or delta.get("thinking")):
                    return True
        obj_type = obj.get("type", "")
        if not isinstance(obj_type, str):
            obj_type = ""
        if "content_block_delta" in obj_type:
            delta = obj.get("delta") or {}
            if isinstance(delta, dict):
                # thinking_delta 是真实模型输出：纯思考（正文为空）是合法响应，不能
                # 因为 content 为空就判成空流——否则 reasoning-only 报文会被误判
                # zero completion 空响应，并连带冻结账号。
                if delta.get("text") or delta.get("thinking") or delta.get("partial_json") is not None:
                    return True
        if "content_block_start" in obj_type:
            cb = obj.get("content_block") or {}
            if isinstance(cb, dict):
                if cb.get("type") == "tool_use":
                    return True
                if cb.get("type") == "text" and cb.get("text"):
                    return True
                # 少数上游把整段思考放在 start 块里；thinking 非空才算内容，空块不算，
                # 保持「纯结构帧不判有输出」的既有语义。
                if cb.get("type") == "thinking" and cb.get("thinking"):
                    return True
        if obj_type in ("response.output_text.delta", "response.output_item.added"):
            return True
        # Responses 协议的思考增量同理：reasoning-only 流也是真实输出。
        if obj_type in ("response.reasoning_text.delta", "response.reasoning_summary_text.delta") and obj.get("delta"):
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


def _collect_stream_response_content_text(chunk, parts: list[str]) -> None:
    """Parse every SSE payload through the protocol-agnostic response text extractor."""
    for payload in _stream_payloads(chunk):
        _collect_response_content_text(payload, parts)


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
    for choice in data.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        if isinstance(choice.get("usage"), dict):
            return choice["usage"]
        msg = choice.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
            return msg["usage"]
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
        usage_payload = _extract_usage_payload(data)
        if usage_payload:
            summary["usage"] = _merge_usage_dict(summary.get("usage"), usage_payload)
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


@router.get("/v1/models")
@router.get("/models")
async def list_models(request: Request, authorization: Optional[str] = Header(None)):
    """获取模型列表 —— 返回内存里聚合好的 _models 中该 Key 有权调用的部分。

    鉴权与 /v1/chat/completions、/v1/messages 同源：_extract_api_key 校验 Key
    （api_keys 启用时缺失/无效 401、禁用/过期 403）。目录再按这把 Key 的白/黑
    名单裁剪，列出来的每一个 id 都是它当下真能调通的模型，客户端不会先看到再
    被 403。
    """
    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    return await ModelClientPool.get_models_response(api_key=api_key)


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


async def _validate_responses_request(body: dict, api_key: str | None = None, *, is_test: bool = False):
    catalog_snapshot = model_catalog.current_snapshot()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    if "input" not in body:
        raise HTTPException(status_code=400, detail="缺少 input 参数")
    if api_key:
        api_key_name = await _api_key_name(api_key)
        if not await config.Config.api_key_allows_model(api_key, model):
            await _raise_responses_route_error(model, api_key, api_key_name, "api_key_not_allowed_for_model")
        if await _catalog_call(config.Config.is_model_group, model, snapshot=catalog_snapshot):
            if not await ModelClientPool.get_model_group_available_members(model, snapshot=catalog_snapshot):
                raise HTTPException(status_code=429, detail=f"模型组 '{model}' 没有可用渠道成员")
        else:
            if not ModelClientPool.get_model_routes(model, include_disabled=is_test):
                await _raise_responses_route_error(model, api_key, api_key_name, "model_not_found")
    openai_messages, kwargs = responses_to_openai_messages(body)
    if body.get("reasoning") is not None:
        kwargs["_thinking_explicit"] = True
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
    is_probe: bool = False,
    is_save_log: bool = True,
    request_protocol: str = "openai",
    chat_method: str = "chat",
    operation: str | None = None,
    client_type: str = "unknown",
    extra_kwargs: dict | None = None,
    editor_request_context: dict | None = None,
) -> dict:
    """统一入口：校验请求 → 组装 kwargs → 调对应 retry。

    正常请求由 HTTP 端点校验 api key、提取渠道白/黑名单后调用；测试额外传
    ``account_whitelist`` + ``is_test`` 直接调用。返回一个 dispatch 结果 dict：

    - 对话（``operation`` 为 None/"chat"）：``{"kind": "chat", "stream": bool,
      "generator": async-gen, "model": str,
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
    if editor_request_context:
        editor = editor_request_context.get("editor") or {}
        editor_session = editor_request_context.get("session") or {}
        extra_kwargs.update({
            "editor_id": editor.get("id"),
            "editor_session_id": editor_session.get("id"),
            "task_id": editor_request_context.get("task_id"),
            "api_key_version": editor_request_context.get("api_key_version"),
            "api_key_name_snapshot": editor_request_context.get("api_key_name_snapshot"),
            "api_key_id": editor_request_context.get("api_key_id"),
            "api_key_parent_id": editor_request_context.get("api_key_parent_id"),
        })
    elif api_key:
        # 通用/copy 路径也要把 api key 血缘快照写进日志，否则 request_logs 的
        # api_key_id/api_key_parent_id 为空，子 Key 用量无法按 parent_id 汇总回父，
        # 请求日志也关联不到父子关系。editor 路径已在上面单独填过。
        apikey_row = await config.Config.get_api_key_config(api_key, include_disabled=True)
        if apikey_row:
            extra_kwargs.setdefault("api_key_id", apikey_row.get("id"))
            extra_kwargs.setdefault("api_key_parent_id", apikey_row.get("parent_id"))
            extra_kwargs.setdefault("api_key_version", apikey_row.get("version"))
            extra_kwargs.setdefault("api_key_name_snapshot", apikey_row.get("name"))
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
            is_probe=is_probe,
            is_save_log=is_save_log,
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
            is_probe=is_probe,
            is_save_log=is_save_log,
        )
        return {"kind": "tts_generation", "result": result, "model": model, "start_time": start_time}

    if operation in ("embedding", "embeddings"):
        model = body.get("model")
        if not model:
            raise HTTPException(status_code=400, detail="缺少 model 参数")
        embed_input = body.get("input")
        if not embed_input:
            raise HTTPException(status_code=400, detail="缺少 input 参数")
        # 元数据闸（与媒体分支同构）：模型 output_modalities 必须含 embedding。
        output_modalities = await _model_output_modalities(model)
        if "embedding" not in output_modalities:
            raise HTTPException(status_code=400, detail=f"模型 {model} 不支持 embedding")
        result = await _embedding_with_retry(
            model=model,
            input=embed_input,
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
            is_probe=is_probe,
            is_save_log=is_save_log,
        )
        return {"kind": "embedding", "result": result, "model": model, "start_time": start_time}

    # ── 对话分支：chat / responses / anthropic ─────────────────
    proto = (request_protocol or "openai").lower()
    if proto == "responses":
        model, messages, full_kwargs = await _validate_responses_request(
            body, api_key, is_test=(is_test or is_probe))
        if body.get("reasoning") is not None:
            full_kwargs["_thinking_explicit"] = True
        full_kwargs["_raw_responses_body"] = body
        full_kwargs["_client_protocol"] = "responses"
    elif proto == "anthropic":
        model, _ = await _validate_chat_request(body, api_key, is_test=(is_test or is_probe))
        await _validate_context_budget(model, body, "anthropic")
        messages, conv_kwargs = anthropic_to_openai_messages(body)
        full_kwargs = _build_protocol_kwargs(body, "openai", "anthropic")
        full_kwargs.update(conv_kwargs)
        _post_process_anthropic_kwargs(full_kwargs, body)
        full_kwargs["_raw_anthropic_body"] = body
        full_kwargs["_client_protocol"] = "anthropic"
    else:
        model, messages = await _validate_chat_request(body, api_key, is_test=(is_test or is_probe))
        full_kwargs = _build_protocol_kwargs(body, "openai", "openai")

    # ── 上下文压缩 → 压缩选路 ──
    # 命中「上下文压缩」且被压缩的模型配了压缩候选列表时，把候选列表透传给选路层，
    # 让选路层「按窗口从大到小 + 关掉本地窗口过滤」挑一个压缩模型发上游（上游用真实窗口
    # 裁决），而不是本地窗口估算把压缩打成 no_available_account。识别在 model 校验之后、
    # orchestrator 之前：body 仍是客户端原协议（含识别锚点），改的是 full_kwargs 透传键。
    # compaction_hit（识别命中信息，无论是否配了压缩模型）也透传，落 request_logs 打「压缩」标记。
    compression_candidates, compaction_hit = await _resolve_compress_candidates(body, api_key)
    if compression_candidates:
        full_kwargs["compression_candidates"] = compression_candidates
    if compaction_hit:
        full_kwargs["_compaction_hit"] = compaction_hit

    stream = _request_stream_enabled(body)
    request_id = _new_request_id()
    if editor_request_context and editor_request_context.get("first_request"):
        session = editor_request_context.get("session") or {}
        if editor_request_context.get("task_id"):
            # Canonical Task: bind the provider thread to the Task itself.
            task = editor_request_context.get("task") or {}
            bound = await PostgresClient.bind_task_provider_thread(
                str(task.get("id") or editor_request_context["task_id"]),
                editor_request_context["provider_thread_id"],
                request_id,
            )
            if not bound:
                raise HTTPException(status_code=403, detail="Codex 首请求已被其他请求占用")
            editor_request_context = {**editor_request_context, "task": bound}
        else:
            bound = await PostgresClient.bind_provider_thread(
                session["id"], editor_request_context["provider_thread_id"], request_id
            )
            if not bound:
                raise HTTPException(status_code=403, detail="Codex 首请求已被其他请求占用")
            editor_request_context = {**editor_request_context, "session": bound}
    session_context = _extract_client_session_context(headers if headers is not None else {})
    full_kwargs.update(session_context)
    # 保留 dispatch 既有 kwargs 契约；orchestrator 会从 RequestContext 再写同值，避免调用方漂移。
    full_kwargs["request_id"] = request_id
    full_kwargs["request_headers"] = request_headers
    full_kwargs["client_request_path"] = endpoint
    full_kwargs["client_type"] = client_type
    full_kwargs["client_request_body"] = body
    full_kwargs["request_protocol"] = proto
    full_kwargs["provider_whitelist"] = provider_whitelist
    full_kwargs["provider_blacklist"] = provider_blacklist
    full_kwargs["account_whitelist"] = account_whitelist
    full_kwargs["is_test"] = is_test
    full_kwargs["is_probe"] = is_probe
    full_kwargs["is_save_log"] = is_save_log
    # 测试注入 client_preset / _endpoint_config 等
    for k, v in extra_kwargs.items():
        full_kwargs[k] = v

    context = RequestContext(
        request_id=request_id,
        original_body=attempt_builder.build_attempt_body(body),
        original_model=model,
        messages=messages,
        request_protocol=proto,
        chat_method=chat_method,
        stream=stream,
        api_key=api_key,
        api_key_name=api_key_name,
        provider_whitelist=set(provider_whitelist),
        provider_blacklist=set(provider_blacklist),
        account_whitelist=account_whitelist,
        client_type=client_type,
        session_id=session_context.get("session_id") or session_context.get("client_session_id"),
        request_headers=request_headers,
        client_request_path=endpoint,
        is_test=is_test,
        is_probe=is_probe,
        base_kwargs=full_kwargs,
    )
    generator = _run_request_orchestrator(context)
    return {
        "kind": "chat",
        "stream": stream,
        "generator": generator,
        "model": model,
        "messages": messages,
        "kwargs": full_kwargs,
        "context": context,
        "request_id": request_id,
        "start_time": start_time,
    }


@router.post("/v1/chat/completions")
@router.post("/chat/completions")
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

    editor_request_context = await _resolve_request_context(api_key, request_headers, body)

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
        extra_kwargs=(
            {"subagent_id": _client_header(request_headers, "x-agent-subagent-id")}
            if _client_header(request_headers, "x-agent-subagent-id")
            else None
        ),
        editor_request_context=editor_request_context,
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
        primed_stream = _normalize_usage_before_done(primed_stream)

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
                yield _openai_stream_error_chunk(error, e.code, e.error_type, e.status_code, e.context_window)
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
                yield _openai_stream_error_chunk(str(stream_error), stream_error.code, stream_error.error_type, stream_error.status_code, stream_error.context_window)
                yield "data: [DONE]\n\n"
            finally:
                if status == "ok":
                    usage_body = _stream_summary_to_openai_response(model, response_summary) or {}
                    # 请求级已算好的输入估算直接复用，避免为补 usage 再把整段 prompt
                    # 重新 json.dumps + 分词（长会话下这是收尾阶段的纯 CPU 大头）。
                    usage_for_stats = _usage(usage_body, body, estimated_prompt_tokens=_last_route_field(last_route_info, "estimated_prompt_tokens", 0))
                    await _finalize_request_success_stats(
                        api_key=api_key,
                        requested_model=model,
                        endpoint="/v1/chat/completions",
                        usage=usage_for_stats,
                        last_route_info=last_route_info,
                    )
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

    usage_for_stats = _usage(result, body, estimated_prompt_tokens=_last_route_field(last_route_info, "estimated_prompt_tokens", 0))
    await _finalize_request_success_stats(
        api_key=api_key,
        requested_model=model,
        endpoint="/v1/chat/completions",
        usage=usage_for_stats,
        last_route_info=last_route_info,
    )

    await _release_api_key_limit(request)
    return JSONResponse(result)


# 错误分类的单一事实源在 retry_policy（纯函数，规则参数注入）。这里保留同名薄封装
# 维持既有调用方/测试签名不变；配置读取（get_non_retryable_parameter_errors）留在此处。
def _parse_error_detail(detail) -> tuple[str, str, str, str]:
    return retry_policy.parse_error_detail(detail)


def _as_lower_str_list(value) -> list[str]:
    return retry_policy.as_lower_str_list(value)


def _as_int_set(value) -> set[int]:
    return retry_policy.as_int_set(value)


def _is_protocol_parameter_error(err_type: str, code: str, param: str, message: str) -> bool:
    return retry_policy.is_protocol_parameter_error(err_type, code, param, message)


def _canonical_context_overflow_exception(error: HTTPException) -> HTTPException | None:
    """Return the standard client error for a recognized context overflow.

    Retry classification and response serialization are separate concerns.  A
    channel 4xx can be stopped by ``RETURN_CLIENT_ERROR`` before it reaches
    FastAPI's exception handler, so normalize it at that boundary as well.
    """
    status_code = getattr(error, "status_code", None)
    detail = getattr(error, "detail", "")
    canonical = retry_policy.canonicalize_upstream_error(status_code, detail)
    if canonical is None or not config.Config.context_overflow_not_retryable_enabled():
        return None
    detail_body = _openai_error(
        canonical.display_message,
        canonical.type,
        canonical.code,
    )
    if canonical.window:
        detail_body["error"]["context_window"] = canonical.window
    return HTTPException(
        status_code=canonical.status_code,
        detail=detail_body,
        headers=getattr(error, "headers", None),
    )


def _is_non_retryable_upstream_error(error: HTTPException) -> bool:
    status_code = getattr(error, "status_code", None)
    detail = getattr(error, "detail", "")
    # 先做零 IO 的硬编码超限识别；只有确实命中超限时才读取开关，普通错误不增加
    # config store IO，也继续完全走原来的可配置不可重试逻辑。
    canonical = retry_policy.canonicalize_upstream_error(status_code, detail)
    if canonical is not None:
        # 开关同时决定是否判超限；关闭后整套超限策略不介入。
        if config.Config.context_overflow_not_retryable_enabled():
            return True
    # 其余不可重试错误：先做纯参数类短路，再按 config 规则判定。普通 401/403/404/5xx/
    # 纯文本 unsupported 不读取配置，与旧行为一致，也避免无关错误把 config store IO
    # 带进重试热路径。
    err_type, code, param, message = retry_policy.parse_error_detail(detail)
    if not retry_policy.is_protocol_parameter_error(err_type, code, param, message):
        return False
    rules = config.Config.get_non_retryable_parameter_errors()
    return retry_policy.is_non_retryable_upstream_error(
        status_code, detail, rules
    )


def _attach_last_route(error: Exception, last_route_info: dict | None = None):
    if last_route_info:
        setattr(error, "_last_route_info", last_route_info)
    return error


RETRYABLE_CLIENT_MESSAGE = "服务端异常，请重试"


# 对外错误码只在响应边界转换；内部仍以 no_available_account 归因/判断是否重试。
NO_AVAILABLE_ACCOUNT_PUBLIC_CODE = "40011"


def _public_terminal_code(code: str) -> str:
    return NO_AVAILABLE_ACCOUNT_PUBLIC_CODE if code == "no_available_account" else code


# 429 业务码 → message 映射（不做 503/402，统一 429）。客户端可按 code + Retry-After
# 决定是否重试；中文 skip 原因只进日志/admin（NoAvailableAccountError.detail）。
TERMINAL_ERROR_MESSAGES = {
    "rate_limit_exceeded":              "Rate limit exceeded; please retry later.",
    "concurrent_limit_exceeded":        "Concurrency limit exceeded; please retry later.",
    "quota_exhausted":                  "Upstream quota exhausted.",
    "no_available_account":              "系统异常，请稍后重试（错误码：40011）",
    "context_too_large":                "Your input exceeds the context window of the model. Please compact the conversation or adjust your input.",
    # 上游超限归一码（retry_policy.canonicalize_upstream_error 产出）。message 与归一表
    # 固定文案同源，且必须带客户端可识别的锚点：Claude Code 靠 "prompt is too long"
    # 触发自动压缩，OpenAI 系客户端靠 "context_length_exceeded"/"maximum context length"。
    "context_length_exceeded":          "Your input exceeds the context window of the model. Please compact the conversation or adjust your input.",
    "prompt_too_long":                  "prompt is too long: Please compact the conversation or adjust your input.",
    "input_too_long":                   "Your input exceeds the context window of the model. Please compact the conversation or adjust your input.",
    "model_context_limit":              "Your input exceeds the context window of the model. Please compact the conversation or adjust your input.",
    "max_tokens_exceeded":              "max_tokens exceeds the remaining context window. Please compact the conversation or lower max_tokens.",
    "service_busy":                     "Service temporarily busy; please retry.",
    "retry_exhausted":                  "Request failed after retries.",
    "api_key_expired":                  "API key has expired.",
    "api_key_disabled":                 "API key has been disabled.",
    "api_key_invalid":                  "Invalid API key.",
    "api_key_rate_limit_exceeded":      "API key rate limit exceeded; please retry later.",
    "api_key_concurrent_limit_exceeded": "API key concurrency limit exceeded; please retry.",
    "api_key_ip_limit_exceeded":         "API key IP limit exceeded.",
    "api_key_quota_exhausted":          "API key quota exhausted.",
}


def _retryable_client_error_detail(code: str, retries: int, upstream_status: int | None = None, retry_after: int | None = None) -> dict:
    """终端 429 detail：业务 code + 英文 message + 重试次数 + 可选 Retry-After 秒数。

    异常处理器会把 detail 字段合进 error.*，并把 retry_after（>0）挂到响应头 Retry-After。
    """
    return {
        "upstream_status": upstream_status,
        "message": TERMINAL_ERROR_MESSAGES.get(code, RETRYABLE_CLIENT_MESSAGE),
        "retries": retries,
        "kind": code,  # 保留内部分类供旧客户端识别；对外 code 用稳定错误码
        "code": _public_terminal_code(code),
        "retry_after": retry_after,
    }


def _terminal_429_from_last_error(last_error: Exception | None, max_retries: int) -> tuple[str, int | None]:
    """从最后一次失败推导 (code, upstream_status)。retry_after 由调用方按 code 决定。

    架构口径：对客户端只有两类终态——400（请求不可继续）与 429（可重试，分类型）。
    上游 5xx / 网络断 / 超时 / 空响应都是**内部事件**，只用于日志与冻结判定，耗尽后
    一律归 `retry_exhausted`（429 的一个类型），不再发明 `upstream_exception` 这种
    「其它」兜底码——它把性质完全不同的失败揉成一句，且诱导客户端重试永不成功的请求。

    唯一例外：上下文/输入超限。中继常把它降级成 500/502、丢 code、用自己方言写文案，
    attempt 级归一就可能漏接；走到耗尽说明重试已无意义，唯一有用的动作是让客户端压缩。
    所以这里对**所有**错误类型（含渠道 spec 抛的原生异常、不完整流挂的上游原因）再做一次
    零 IO 的超限识别，认出即归对应的超限 code，由调用方转 400——绝不落 429 让客户端空等。
    判定优先级与 attempt 级一致：显式业务 code > 超限文案 > 状态码。
    """
    if last_error is None:
        return "no_available_account", None
    # 改动 4 新增的 API-Key 级失败：detail dict 带 code，优先透传
    if isinstance(last_error, HTTPException):
        detail = last_error.detail
        if isinstance(detail, dict) and detail.get("code"):
            # 候选窗口过滤归因（context_too_large）与其它业务码都原样透传；调用方按
            # code 决定终态（超限码 → 400，其余 → 429）。
            return str(detail["code"]), last_error.status_code
    # 选号/资源级失败：按 reason 映射的业务码（no_available_account/concurrent/quota/
    # service_busy/rate_limit），重试无意义或按码决定，不在此改写。
    if isinstance(last_error, NoAvailableAccountError):
        return getattr(last_error, "code", None) or "no_available_account", None
    # 超限识别：HTTPException 看 detail、原生异常看 str(e)、不完整流看挂载的上游原因。
    # canonical_overflow_error 零 IO，只认超限类目（跳过 thinking_budget_invalid 这类
    # 同样归一但与超限无关的参数错）。
    status_hint = last_error.status_code if isinstance(last_error, HTTPException) else None
    detail_hint = last_error.detail if isinstance(last_error, HTTPException) else str(last_error)
    if isinstance(last_error, IncompleteStreamError) and getattr(last_error, "upstream_error", None):
        upstream = last_error.upstream_error
        if isinstance(upstream, HTTPException):
            status_hint, detail_hint = upstream.status_code, upstream.detail
        else:
            detail_hint = f"{detail_hint} {upstream}"
    canonical = retry_policy.canonical_overflow_error(status_hint, detail_hint)
    if canonical is not None and config.Config.context_overflow_not_retryable_enabled():
        return canonical.code, status_hint
    # 空响应/不完整流：内部事件（换候选常能解决），耗尽归 retry_exhausted，不作对外码。
    if isinstance(last_error, (EmptyNonStreamResponseError, IncompleteStreamError)):
        return "retry_exhausted", None
    if isinstance(last_error, HTTPException):
        sc = last_error.status_code
        if sc == 429:
            return "rate_limit_exceeded", sc
        # 401/403/404：账号失效/无权限/模型不存在——每个候选都返回它=没有可用账号，
        # 重试永不成功，归 no_available_account（不在可重试集合，不挂 Retry-After）。
        if sc in (401, 403, 404):
            return "no_available_account", sc
        # 5xx 及其它渠道 HTTP 错误：瞬时故障耗尽 → retry_exhausted。
        return "retry_exhausted", sc
    # 网络/传输/超时/停滞等原生异常：瞬时故障耗尽 → retry_exhausted。
    return "retry_exhausted", None


def _overflow_window_from_last_error(last_error: Exception | None) -> int | None:
    """从最后一次失败里抽出上游声称的上下文窗口大小（token），未知返回 None。

    与 ``_terminal_429_from_last_error`` 同源取值：HTTPException 看 detail、原生异常看
    str(e)、不完整流看挂载的上游原因。供终端把「具体窗口」回显给客户端（400 超限文案）。
    """
    if last_error is None:
        return None
    if isinstance(last_error, HTTPException):
        detail_hint = last_error.detail
    else:
        detail_hint = str(last_error)
    if isinstance(last_error, IncompleteStreamError) and getattr(last_error, "upstream_error", None):
        upstream = last_error.upstream_error
        detail_hint = upstream.detail if isinstance(upstream, HTTPException) else f"{detail_hint} {upstream}"
    return retry_policy.extract_context_window(detail_hint)


# 哪些业务码建议客户端短退避重试（挂 Retry-After: 1）。配额/失效类不挂——重试无意义。
# no_available_account 不在此：账号/模型不可用，重试永不成功。
# retry_exhausted 在此：上游 5xx/网络/超时/空响应等瞬时事件耗尽，短退避后再试有意义。
# 空响应不再单列 incomplete_response 对外码——它是内部事件，耗尽后归 retry_exhausted。
_RETRYABLE_CODES = {
    "rate_limit_exceeded", "concurrent_limit_exceeded", "service_busy",
    "retry_exhausted",
    "api_key_rate_limit_exceeded", "api_key_concurrent_limit_exceeded",
}


def _retry_after_for_code(code: str) -> int | None:
    return 1 if code in _RETRYABLE_CODES else None


def _terminal_client_error(code: str, retries: int, upstream_status: int | None, context_window: int | None = None) -> HTTPException:
    """重试耗尽后的终端 HTTPException：429（可重试，挂 Retry-After）或 400（请求不可继续）。

    超限类 code 一律转 400 + 压缩提示，绝不落进 429：429 会被 Claude Code / SDK 内部退避
    重试、并在耗尽后渲染成「API Error: Request rejected (429) · …」，客户端只会等不会压缩；
    而输入超限时重发必然再失败，唯一有用的动作是压缩。终端各调用点（对话/媒体/TTS）统一
    走本函数，避免「code 已归因成超限、状态码却还是 429」的分裂态。

    ``context_window``：上游声称的上下文窗口大小（token），已知时附到文案后并把
    ``context_window`` 字段一并回显，让客户端知道具体上限；未知则不显示。

    detail 用标准 error 信封（不是 429 的 kind/code 平铺形状）：400 由出口 handler 直接
    透传；超限开关开着时 handler 的 canonicalize 分支会把它再归一一次并补 compact 字段。
    """
    if retry_policy.overflow_code_of(code):
        message = TERMINAL_ERROR_MESSAGES.get(code) or TERMINAL_ERROR_MESSAGES["context_too_large"]
        detail = _openai_error(message, "invalid_request_error", code)
        detail["error"].update({
            "compact": True,
            "suggested_action": "compact",
            "retryable": False,
            "upstream_status": upstream_status,
            "retries": retries,
        })
        if context_window:
            detail["error"]["message"] = retry_policy.with_context_window(detail["error"]["message"], context_window)
            detail["error"]["context_window"] = context_window
        return HTTPException(status_code=400, detail=detail)
    return HTTPException(
        status_code=429,
        detail=_retryable_client_error_detail(code, retries, upstream_status, _retry_after_for_code(code)),
    )




def _retryable_client_status(is_rate_limit: bool, upstream_status: int | None = None) -> int:
    return 429


async def _run_group_fallback_pipeline(
    model, messages, stream,
    *, api_key: str | None, api_key_name: str | None, chat_method: str,
    base_kwargs: dict,
):
    """组回退单循环：当前组账号重试耗尽后，按 catalog snapshot 解析一个备选组继续，
    visited 防环；备选也耗尽则抛 NoAvailableAccountError / 429。

    这是请求编排的**单一事实源**——_chat_with_retry（兼容签名）与 _run_request_orchestrator
    （RequestContext 入口）都委托本 generator，避免组回退逻辑两处分叉。
    """
    initial_snapshot = model_catalog.current_snapshot()
    initial_group = await _catalog_call(config.Config.resolve_model_group, model, snapshot=initial_snapshot)
    stable_response_model = None
    if initial_group:
        stable_response_model = await _catalog_call(
            config.Config.get_model_group_response_model, model, snapshot=initial_snapshot
        ) or model

    current_model = model
    visited: set[str] = set()
    last_exc: NoAvailableAccountError | None = None
    log_state = _RequestLogState()
    last_route: dict = {}
    while current_model:
        selection_snapshot = model_catalog.current_snapshot()
        group = await _catalog_call(
            config.Config.resolve_model_group, current_model, snapshot=selection_snapshot
        )
        # 手动测试 / 定时探测（account_whitelist 已把渠道与账号锁死）绝不跨组换道：
        # ⁃ 本就是定向测试，换组会把「测这个渠道/这个账号」悄悄改成测别的模型；
        # ⁃ 换组的失败原因会覆盖真实原因，把「拿不到并发位」报成「模型组当前无可用成员」，
        #   再叠加白名单噪音，用户完全看不出是哪一步卡住（2026-12-14 实测）。
        canonical = str((group or {}).get("name") or current_model)
        if canonical in visited:
            break
        visited.add(canonical)

        attempt_kwargs = dict(base_kwargs)
        if stable_response_model is not None:
            attempt_kwargs["_stable_response_model"] = stable_response_model
        attempt_kwargs["_response_model_source"] = model
        attempt_kwargs["_group_request_identity"] = bool(initial_group)
        # 单行日志口径：日志键/明细/序号由本次客户端请求持有，跨组回退不重开一条日志。
        attempt_kwargs["_request_log_state"] = log_state
        attempt_kwargs["_defer_log_finalize"] = True
        # 注意：_chat_with_retry_for_model 会从 log_state.attempt_no 续号。
        generator = _chat_with_retry_for_model(
            current_model, messages, stream,
            api_key=api_key, api_key_name=api_key_name, chat_method=chat_method,
            **attempt_kwargs,
        )
        try:
            async for chunk in generator:
                yield chunk
            return
        except NoAvailableAccountError as exc:
            last_exc = exc
            if getattr(exc, "_request_log_state", None) is not None:
                log_state = exc._request_log_state
            last_route = getattr(exc, "_last_route_info", None) or last_route
            logger.warning(
                f"[模型组不可用] group='{canonical}', generation={selection_snapshot.generation}, "
                f"status={exc.status_code}, detail={exc.detail}"
            )
        finally:
            try:
                await generator.aclose()
            except Exception:
                pass

        # 手动测试 / 定时探测（account_whitelist 已把渠道与账号锁死）绝不跨组换道：
        # ⁃ 本就是定向测试，换组会把「测这个渠道/这个账号」悄悄改成测别的模型；
        # ⁃ 换组的失败原因会覆盖真实原因，把「拿不到并发位」报成「模型组当前无可用成员」，
        #   再叠加白名单噪音，用户完全看不出是哪一步卡住（2026-12-14 实测）。
        # 放在本组已跑完之后：测试仍要真实打到目标组，只是不再找备份组。
        if (base_kwargs.get("is_test") or base_kwargs.get("is_probe")) and initial_group:
            logger.info(
                f"[模型组不可用] group='{canonical}' 测试/探测请求不跨组回退，按本组结果收口"
            )
            break

        # Resolve exactly one next hop after this group is exhausted. A concurrent
        # catalog update may therefore change the next hop, but never this selection.
        fresh_snapshot = model_catalog.current_snapshot()
        fresh_group = await _catalog_call(
            config.Config.resolve_model_group, canonical, snapshot=fresh_snapshot
        )
        backup = str((fresh_group or {}).get("backup_group") or "").strip()
        if not backup:
            break
        backup_group = await _catalog_call(
            config.Config.resolve_model_group, backup, snapshot=fresh_snapshot
        )
        backup_canonical = str((backup_group or {}).get("name") or backup)
        if not backup_group or backup_canonical in visited:
            break
        logger.info(f"[备份组回退] 主组 '{canonical}' 全部不可用，切换到备份组 '{backup}'")
        current_model = backup

    if last_exc is not None:
        # 组链全部耗尽：在这里结束这一条日志；有真实上游调用才收尾（首轮选路失败不建行）。
        if log_state.attempts and not log_state.finalized:
            request_id = base_kwargs.get("request_id")
            route_info = dict(last_route or {})
            if route_info.get("provider"):
                route_info["channel_retry_attempts"] = log_state.attempts
                # NoAvailableAccountError.detail 是选路拒绝原因；真正的上游失败原因取最后一条明细，
                # 不能因为「这次没有可用账号」把「上次为什么失败」从单行日志里抹掉。
                last_attempt_error = str(log_state.attempts[-1].get("error") or "")
                route_info["error"] = last_attempt_error or (
                    _error_message_from_detail(getattr(last_exc, "detail", ""))
                    if isinstance(last_exc, HTTPException) else str(last_exc)
                )
                await _finalize_channel_attempt_log(
                    request_id=request_id, route_info=route_info, model=model, messages=messages,
                    stream=stream, api_key=api_key, api_key_name=api_key_name,
                    request_headers=base_kwargs.get("request_headers"),
                    client_request_path=base_kwargs.get("client_request_path"),
                    client_request_body=base_kwargs.get("client_request_body"),
                    attempt_start=log_state.started_at,
                    duration_ms_override=_channel_retry_total_duration(log_state.attempts),
                    success=False, status="error", response_body=None,
                    error=route_info["error"], usage=None,
                )
                log_state.finalized = True
        raise last_exc
    # 备份链未触发就走到这里（visited 命中等边界）：用统一业务码收口。
    raise HTTPException(
        status_code=429,
        detail=_retryable_client_error_detail(
            "no_available_account", 0, None, _retry_after_for_code("no_available_account"),
        ),
    )


async def _run_request_orchestrator(context: RequestContext):
    """统一请求编排入口（run_request_pipeline）。

    RequestContext 持请求级固定状态；模型组/备选组解析每次取最新 catalog snapshot。
    组回退单循环在 _run_group_fallback_pipeline，账号重试在 _chat_with_retry_for_model，
    AttemptContext 在每次 attempt 内承载候选身份/body/预占/lifecycle——三者合成真正单 pipeline，
    不再有"外层组回退 + 内层账号重试"两层裸堆叠。
    base_kwargs 已由 dispatch_entry 组装，这里做一次深拷贝隔离后整组透传。
    """
    kwargs = attempt_builder.build_attempt_body(context.base_kwargs)
    async for chunk in _run_group_fallback_pipeline(
        context.original_model,
        context.messages,
        context.stream,
        api_key=context.api_key,
        api_key_name=context.api_key_name,
        chat_method=context.chat_method,
        base_kwargs=kwargs,
    ):
        if isinstance(chunk, dict) and "_last_route_info" in chunk:
            context.last_route_info = chunk.get("_last_route_info") or context.last_route_info
        yield chunk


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
    # 诊断日志：进入选路重试编排前的模型值与请求归属（正对"请求日志里写死的
    # model"这一层——它在此函数的下游 route_info 组装前就已经定型）。任何
    # "跑错模型"先拿这条和 [gateway] chat-validate / runtime [claude-query] 对值。
    logger.info(
        "[gateway] chat-retry-enter model='{}' chat_method='{}' stream={} api_key_prefix='{}' "
        "task_id='{}' editor_id='{}' session_id='{}'",
        model, chat_method, stream,
        (api_key[:12] + "...") if api_key else "<none>",
        str(kwargs.get("task_id") or "") or "<none>",
        str(kwargs.get("editor_id") or "") or "<none>",
        str(kwargs.get("session_id") or "") or "<none>",
    )
    # 注意：account_whitelist 已在函数开头 pop 过，这里绝不能再 pop 一次——
    # 二次 pop 时 key 已被取走，返回值是 None，会把上面的白名单整个覆盖掉，
    # 账号测试/定时检测的「锁定账号 a」失效，选路按评分挑到渠道内任意账号 b
    # （2026-11-12 实测：测 user_19273417155_5530，实际派发 user_18668178362_5727）。
    is_test = bool(kwargs.pop("is_test", False))
    is_probe = bool(kwargs.pop("is_probe", False))
    # 定时检测保留日志开关：is_save_log 由 admin.py 按「is_probe 时取配置开关、
    # 手动测试/正常请求恒 True」算好透传；此处只读不判 is_probe，False 时两条闸口都不写。
    is_save_log = bool(kwargs.pop("is_save_log", True))
    stable_response_model = kwargs.pop("_stable_response_model", None)
    response_model_source = kwargs.pop("_response_model_source", None)
    group_request_identity = kwargs.pop("_group_request_identity", None)
    # 会话线路记忆按客户端原始请求模型记：组回退/方案降级时本函数的 model 会变成
    # 备份组名或「组名#scheme:N」，若直接用它会记到派生名上，下一次原始模型请求就找不到。
    session_route_model = response_model_source or model
    initial_catalog_snapshot = model_catalog.current_snapshot()
    initial_is_group = await _catalog_call(
        config.Config.is_model_group, model, snapshot=initial_catalog_snapshot
    )
    if group_request_identity is None:
        group_request_identity = initial_is_group
    if stable_response_model is None and initial_is_group:
        stable_response_model = await _catalog_call(
            config.Config.get_model_group_response_model, model, snapshot=initial_catalog_snapshot
        ) or model
    model_providers = ModelClientPool.get_model_providers(model)
    if not model_providers and initial_is_group:
        for group_model in await _catalog_call(
            config.Config.get_model_group_models, model, snapshot=initial_catalog_snapshot
        ):
            model_providers = ModelClientPool.get_model_providers(group_model)
            if model_providers:
                break
    # 两层次数相互独立：
    #   全局 retry.max_retries → 当前候选的内层次数耗尽后，最多再换几次候选。
    #   渠道 provider.retry_count → 每个候选首次失败后，同账号原地重发几次。
    # 只有内层全部失败才进入下一次外层选路，绝不能用全局预算提前截断渠道内层次数。
    defer_log_finalize = bool(kwargs.pop("_defer_log_finalize", False))
    max_retries = max(0, config.Config.get_global_retry_count())
    total_attempts = 1 if (is_test or is_probe) else max_retries + 1  # 测试/探测模式不重试
    tried_accounts = []
    last_error = None
    request_id = kwargs.get("request_id")
    last_route_info = {}
    request_headers = kwargs.pop("request_headers", None)
    client_request_path = kwargs.pop("client_request_path", None)
    client_type = kwargs.pop("client_type", "unknown")
    session_id = kwargs.pop("session_id", None) or kwargs.pop("client_session_id", None)
    subagent_id = kwargs.pop("subagent_id", None)
    editor_id = kwargs.pop("editor_id", None)
    editor_session_id = kwargs.pop("editor_session_id", None)
    task_id = kwargs.pop("task_id", None) or kwargs.pop("_task_id", None)
    api_key_version = kwargs.pop("api_key_version", None)
    api_key_name_snapshot = kwargs.pop("api_key_name_snapshot", None)
    api_key_id = kwargs.pop("api_key_id", None)
    api_key_parent_id = kwargs.pop("api_key_parent_id", None)
    client_request_body = kwargs.pop("client_request_body", None)
    request_protocol = kwargs.pop("request_protocol", None)
    # 压缩专用选路候选：非 None 时本次请求走「压缩候选列表 + 按窗口从大到小 + 关本地窗口过滤」。
    # 必须在深拷贝 kwargs 进 attempt_kwargs（见 build_attempt_body）之前取出，避免透传上游。
    compression_candidates = kwargs.pop("compression_candidates", None) or None
    # 压缩识别命中信息（{"client","marker","source"}）：与是否配了压缩模型无关，只要识别为
    # 压缩就带进来，落 routing_detail.is_compaction 让请求日志打「压」标签。同样必须在下发
    # 前弹出——虽然出站 body 走 payload_keys 白名单不会带它，但 attempt_kwargs 还会被
    # build_attempt_body 深拷贝进 request_body 落库/诊断，留着只会污染这两处。
    compaction_hit = kwargs.pop("_compaction_hit", None) or None
    # 网关内部选路重试（渠道内层同账号 / 换候选 / 组回退）是平台细节，绝不该冒泡到
    # 对话 UI——之前 agent 链路传 on_retry 回调把「切换候选 xxx/yyy」漏到面板是架构
    # 越界。GatewayLLMBridge 已不再传 on_retry；这里也不再 pop/调用，彻底切断这条线。
    # 网关重试不单独成行：每次请求与返回都在同一条日志的 channel_retry_attempts 里。

    client = None
    account_client = None
    candidate_reservation = None
    downstream_started = False
    # 两层重试：外层换候选（全局 retry.max_retries），内层同账号原地重发（渠道 retry_count）。
    # 本循环的每一轮 = 一次真实上游请求。reuse_candidate 为真时跳过选路与预占重建，
    # 直接复用上一轮的 client/account/预占，即「内层同账号原地重试」。
    reuse_candidate = False
    outer_index = 0        # 已用掉的外层候选序号（0 基），仅用于日志/诊断
    inner_index = 0        # 当前候选上已发出的请求序号（0 基）
    inner_limit = 1        # 当前候选的内层总次数，acquire 后按渠道配置确定
    # 单行日志身份/明细由本次客户端请求持有：组回退时由组编排层传入同一份，
    # 未传入（兼容测试/旧调用方）时新建，所有重试共用一条 request_logs。
    log_state = kwargs.pop("_request_log_state", None) or _RequestLogState()
    actual_attempt_no = log_state.attempt_no
    channel_attempts = log_state.attempts
    candidate_attempt_key = log_state.attempt_key
    candidate_started_at = log_state.started_at
    # 渠道账号 token 预占估算：输入 prompt + 有界预期输出。只算一次，重试复用，
    # 避免每个候选按不同默认值重复估算，也避免直接按超大的 max_tokens 虚占额度。
    reservation_body = _build_reservation_body(messages, kwargs)
    # 复用公共计算层：input_tokens 用于选路过滤（候选按 max_context_tokens 跳过），
    # total_tokens 用于 token 预占估算口径。只算一次，内层重试/换候选复用。
    _reservation_token_est = estimate_request_tokens(model, reservation_body)
    estimated_prompt_tokens = int(_reservation_token_est["input_tokens"] or 0)
    try:
        explicit_output_tokens = int(
            kwargs.get("max_completion_tokens", kwargs.get("max_tokens")) or 0
        )
    except (TypeError, ValueError):
        explicit_output_tokens = 0
    output_cap = 1024
    expected_output_tokens = max(128, min(output_cap, max(1, estimated_prompt_tokens // 4)))
    if explicit_output_tokens > 0:
        expected_output_tokens = min(expected_output_tokens, explicit_output_tokens)
    token_reservation_estimate = estimated_prompt_tokens + expected_output_tokens
    # 候选级快照：同账号重试复用，换候选时重算（见下方 reuse_candidate 分支）。
    candidate_identity = None        # (ModelIdentity, is_group_request)
    candidate_model_defaults = None  # 该候选 public_model_id 的模型默认参数
    # 循环边界是「外层候选次数」：内层同账号重发不消耗 outer_index；只有当前候选
    # 内层次数全部失败、决定重新选路时，才会把 outer_index 加一。
    while outer_index < total_attempts:
        catalog_snapshot = model_catalog.current_snapshot()
        # 内层重试沿用同一候选，因此保留上一轮的 provider/account，不清空。
        if not reuse_candidate:
            provider_name = None
            username = None
        # 每个 attempt 重建一次诊断槽。is_compaction 与候选无关，一并给到初始槽，
        # 让「选路就失败、尚未走到 last_route_info 重建」的行也不丢压缩标记。
        route_info = {"estimated_prompt_tokens": estimated_prompt_tokens, "is_compaction": compaction_hit}
        attempt_start = time.time()
        attempt_logged = False
        upstream_call_started = False  # 本轮是否真的把请求发给了上游（决定取消时要不要记一条明细）
        attempt_stream_summary = None
        accumulated_usage = {}
        attempt_kwargs: dict = {}
        # 供日志/诊断使用的兼容量：外层候选序号（旧 retry 字段语义不变）。
        retry_count = outer_index
        # 出站代理决策由 ProxyManager 在真正发请求处写入；每个 attempt 起点清空，
        # 避免上一 attempt 的残留被当成本次的实际代理。
        reset_outbound_proxy()
        # 同一生命周期重置出站请求采集：本 attempt 里渠道自己出站时由
        # ProxyManager 兜底记下实际发出的 method/path/头/body（供应商请求体缺失的根因）。
        outbound_log.reset_outbound_capture()
        try:
            key_error = await _recheck_api_key_state(api_key, is_test=(is_test or is_probe))
        except (asyncio.CancelledError, GeneratorExit) as e:
            # 单行日志跨轮存活：选路阶段取消也必须结束上一轮留下的 started 行。
            if channel_attempts and not log_state.finalized:
                await _finalize_open_retry_log(
                    request_id=request_id, route_info=last_route_info, model=model, messages=messages,
                    stream=stream, api_key=api_key, api_key_name=api_key_name,
                    request_headers=request_headers, client_request_path=client_request_path,
                    client_request_body=client_request_body, started_at=candidate_started_at,
                    attempts=channel_attempts, status="cancelled",
                    error="request cancelled before completion",
                )
                log_state.finalized = True
            raise
        if key_error is not None:
            if channel_attempts and not log_state.finalized:
                key_error_text = (
                    _error_message_from_detail(key_error.detail)
                    if isinstance(key_error, HTTPException) else str(key_error)
                )
                await _finalize_open_retry_log(
                    request_id=request_id, route_info=last_route_info, model=model, messages=messages,
                    stream=stream, api_key=api_key, api_key_name=api_key_name,
                    request_headers=request_headers, client_request_path=client_request_path,
                    client_request_body=client_request_body, started_at=candidate_started_at,
                    attempts=channel_attempts, status="error", error=key_error_text,
                )
                log_state.finalized = True
            raise _attach_last_route(key_error, last_route_info)
        try:
            if reuse_candidate:
                # 内层同账号原地重试：不选路、不重建预占，沿用同一 client/account/lease。
                # 选路耗时留空——本次没有选路，不该把上一轮的选路时间重复计入。
                routing_timing = {}
            else:
                (client, provider_name, account_client), routing_timing = await _acquire_client_with_routing_timing(
                    model=model,
                    tried_accounts=tried_accounts,
                    messages=messages,
                    route=route,
                    api_key=api_key,
                    session_id=session_id,
                    request_protocol=request_protocol,
                    provider_whitelist=provider_whitelist,
                    provider_blacklist=provider_blacklist,
                    account_whitelist=account_whitelist,
                    is_test=is_test,
                    is_probe=is_probe,
                    catalog_snapshot=catalog_snapshot,
                    token_estimate=token_reservation_estimate,
                    input_token_estimate=estimated_prompt_tokens,
                    compression_candidates=compression_candidates,
                    request_ctx={"messages": messages, "tools": kwargs.get("tools"),
                                 "tool_choice": kwargs.get("tool_choice"),
                                 "body": client_request_body},
                    session_route_model=session_route_model,
                )
                username = getattr(client, 'username', None)
                candidate_reservation = CandidateReservation(
                    provider_name=provider_name,
                    account_client=account_client,
                    provider=client,
                )
                # 新候选：按渠道 retry_count 决定这一候选上最多发几次请求，并丢弃上一个
                # 候选的身份/默认参数快照（不同候选的 routed_model 与元数据可能不同）。
                inner_limit = _inner_retry_limit(provider_name, is_test=is_test, is_probe=is_probe)
                inner_index = 0
                candidate_identity = None
                candidate_model_defaults = None
            # 本轮是否为内层重试（复用候选）。reuse_candidate 立刻复位，因为它只表达
            # 「下一轮要不要复用」——finally 靠它判断是否保留预占，换候选/收尾退出时必须
            # 是 False 才会释放。本轮自身的复用状态改用 is_inner_attempt 表达。
            is_inner_attempt = reuse_candidate
            reuse_candidate = False
            # attempt_no 仍是单行日志序号；请求明细中的 attempt_no 才是每次真实上游调用序号。
            actual_attempt_no += 1
            log_state.attempt_no = actual_attempt_no
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            # 每轮 request/response 快照（含出站采集补洞）都由本轮回调重新写入，不会继承上个候选。
            route_info.update(routing_timing)
            # 上一行从 account_client.last_route_info 重建 route_info，会丢掉循环外算好的
            # estimated_prompt_tokens（last_route_info / routing_timing 都不含它），这里补回；
            # 否则 request_logs.estimated_prompt_tokens 恒为 0，前端「预测入」永不显示。
            route_info["estimated_prompt_tokens"] = estimated_prompt_tokens
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info.setdefault("catalog_generation", catalog_snapshot.generation)
            route_info["_is_save_log"] = is_save_log
            route_info["client_type"] = client_type
            route_info["session_id"] = session_id
            route_info["subagent_id"] = subagent_id
            # 压缩识别命中（{"client","marker","source"}）：命中即落 routing_detail.is_compaction，
            # 请求日志列表与详情据此在客户端列后打「压」标签。未命中为 None，不打标。
            route_info["is_compaction"] = compaction_hit
            route_info["editor_id"] = editor_id
            route_info["editor_session_id"] = editor_session_id
            route_info["task_id"] = task_id
            route_info["api_key_version"] = api_key_version
            route_info["api_key_name_snapshot"] = api_key_name_snapshot
            route_info["api_key_id"] = api_key_id
            route_info["api_key_parent_id"] = api_key_parent_id
            route_info["retry"] = retry_count
            # 一个客户端请求 = 一条 request_logs；同账号重试与换候选重试都只追加到
            # channel_retry_attempts，不新增主表行。
            route_info["attempt_no"] = 1
            route_info["channel_retry_attempts"] = channel_attempts
            route_info["attempt_key"] = candidate_attempt_key
            route_info["outer_retry_index"] = outer_index
            route_info["inner_retry_index"] = inner_index
            route_info["inner_retry_limit"] = inner_limit
            # AttemptContext 真正驱动每次 attempt：载入 (provider,account,model) 身份、
            # 预占句柄、模型身份、route_info 与 lifecycle。后续 try 块读写它而非散装局部变量。
            attempt = AttemptContext(
                attempt_no=actual_attempt_no,
                candidate_key=CandidateKey(
                    provider=provider_name or "",
                    account=username or "",
                    model=route_info.get("routed_model") or model,
                ),
                reservation=candidate_reservation,
                route_info=route_info,
            )
            ttft_recorded = False
            upstream_headers = {}
            attempt_response_body = None
            attempt_usage_body = None
            attempt_intercept_text: list[str] = []
            output_interception_enabled = bool(config.Config.get_compiled_output_interception_patterns())
            buffered_stream_chunks: list = []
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

            # 选中具体 (渠道,账号,模型) 后才决定四种模型身份和模型默认参数。
            # 每次从请求级 kwargs 深拷贝重建，避免失败 attempt 的 raw body/thinking/max_tokens
            # 改写污染下一次重试。
            #
            # 内层同账号重试沿用首次选路时算好的身份快照（candidate_identity）：本次没有
            # 重新选路，routed_model / 模型组归属都不可能变，重算只会白跑一遍 catalog 调用，
            # 还会让重试期间的模型组改动把同一候选的响应模型改掉（同一候选内必须自洽）。
            if is_inner_attempt and candidate_identity is not None:
                model_identity, attempt_group_identity = candidate_identity
            else:
                resolved_upstream_id = ModelClientPool.resolve_upstream_id(
                    provider_name, route_info.get("routed_model") or model
                )
                # response_model 也按本次候选选择使用的 catalog snapshot 决定；下一次
                # 换候选会重新取 snapshot，因此重试期间的模型组配置修改可以生效。
                attempt_response_model = stable_response_model
                attempt_group_identity = bool(group_request_identity)
                if response_model_source:
                    current_group = await _catalog_call(
                        config.Config.resolve_model_group,
                        response_model_source,
                        snapshot=catalog_snapshot,
                    )
                    attempt_group_identity = bool(current_group)
                    if current_group:
                        attempt_response_model = await _catalog_call(
                            config.Config.get_model_group_response_model,
                            response_model_source,
                            snapshot=catalog_snapshot,
                        ) or response_model_source
                    else:
                        attempt_response_model = None
                model_identity = attempt_builder.resolve_model_identity(
                    requested_model=model,
                    route_info=route_info,
                    resolved_upstream_id=resolved_upstream_id,
                    stable_response_model=attempt_response_model,
                )
                candidate_identity = (model_identity, attempt_group_identity)
            attempt.public_model_id = model_identity.routed_model
            attempt.upstream_model_id = model_identity.upstream_model
            attempt.response_model = model_identity.response_model
            public_model_id = attempt.public_model_id
            upstream_model_id = attempt.upstream_model_id
            client_response_model = attempt.response_model
            route_info["public_model_id"] = public_model_id
            route_info["upstream_model_id"] = upstream_model_id
            route_info["response_model"] = client_response_model
            # 诊断日志：一次请求的四种模型身份与渠道映射结果。线上任何「任务选了模型
            # X 但实际跑的是 Y」「多个模型塌成一个」的报告，先用这条核对——
            # requested 是客户端要的、routed 是路由后的公开名、upstream 是真正发给
            # 上游的 id。upstream == routed 说明该渠道没有配这个模型的映射行
            # （Channel.resolve_upstream_id 找不到就原样返回），而不是映射写错了。
            logger.info(
                "[gateway] model-identity task_id={} provider={} requested='{}' routed='{}' "
                "upstream='{}' response='{}'",
                route_info.get("task_id") or "-", provider_name or "-",
                model, public_model_id, upstream_model_id, client_response_model or "-",
            )

            attempt_kwargs = attempt_builder.build_attempt_body(kwargs)
            attempt.request_body = attempt_kwargs
            attempt.upstream_started = True
            # 模型默认参数同理按候选缓存：内层重试用完全相同的出站参数重发，
            # 不重新读模型元数据（同一候选内的请求必须是同一份参数）。
            if is_inner_attempt and candidate_model_defaults is not None:
                _apply_request_defaults(attempt_kwargs, candidate_model_defaults)
            else:
                candidate_model_defaults = await _request_defaults_from_metadata(
                    public_model_id, snapshot=catalog_snapshot
                )
                _apply_request_defaults(attempt_kwargs, candidate_model_defaults)
            # extra_config 两段语义，顺序不能反：
            # 1) 默认值段（apply_extra_config_defaults）：max_tokens / reasoning_effort /
            #    thinking 只在客户端未传时用渠道配置兜底，客户端显式值永远优先。
            # 2) 强制覆盖段（apply_extra_config_overrides）：其余字段无条件改写出站请求。
            #    保留键（client_preset / enable_1m_context / output_modalities 及上面三个
            #    默认值键）由各自机制消费，不在此覆盖。
            extra_config = route_info.get("extra_config") or {}
            attempt_kwargs = attempt_builder.apply_extra_config_defaults(attempt_kwargs, extra_config)
            attempt_kwargs = attempt_builder.apply_extra_config_overrides(attempt_kwargs, extra_config)
            for _raw_key in ("_raw_responses_body", "_raw_anthropic_body"):
                _raw = attempt_kwargs.get(_raw_key)
                if isinstance(_raw, dict):
                    _raw = attempt_builder.apply_extra_config_defaults(dict(_raw), extra_config)
                    attempt_kwargs[_raw_key] = attempt_builder.apply_extra_config_overrides(_raw, extra_config)
            if route_info.get("enable_1m_context"):
                attempt_kwargs["enable_1m_context"] = True
            attempt_kwargs["response_headers_callback"] = response_headers_callback
            attempt_kwargs["router_request_headers_callback"] = router_request_headers_callback
            attempt_kwargs["router_request_body_callback"] = router_request_body_callback
            attempt_kwargs["router_request_path_callback"] = router_request_path_callback
            attempt_kwargs["router_response_body_callback"] = router_response_body_callback
            attempt_kwargs["stream_incomplete_error_enabled"] = config.Config.stream_incomplete_error_enabled()
            attempt_kwargs["client_type"] = client_type
            # 渠道内部会话身份：不影响选路/计量，不把原始 API Key 交给渠道。
            attempt_kwargs["_channel_session_context"] = _build_channel_session_context(
                session_id, api_key_id, api_key,
            )
            # 账号运行态注入：供 header 模板 {{account.username}} / {{account.metadata.*}} 取值。
            attempt_kwargs["account_client"] = account_client
            # 请求入口显式携带的协议行（账号测试选择）锁定本次 path；路由候选只在
            # 没有显式行时提供默认协议行。协议/preset 可改变 body/header/parser，不能覆盖 path。
            if route_info.get("endpoint_config") and not isinstance(attempt_kwargs.get("_endpoint_config"), dict):
                attempt_kwargs["_endpoint_config"] = route_info.get("endpoint_config")
            logger.info(
                f"[重试调度._chat_with_retry] >>调用渠道 model={model}, provider={provider_name}, "
                f"account={username}, 候选={outer_index + 1}/{total_attempts}, "
                f"渠道内={inner_index + 1}/{inner_limit}, 实际第{actual_attempt_no}次, chat_method={chat_method}"
            )
            chat_callable = getattr(client, chat_method)
            is_group_request = attempt_group_identity
            # 整个请求只创建一条主日志；所有后续重试都复用，不再 enqueue_started。
            if not log_state.started:
                pending_log = _build_channel_attempt_log(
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
                _enqueue_started_log(
                    request_id=request_id,
                    route_info=route_info,
                    pending_log=pending_log,
                )
                log_state.started = True
            attempt_kwargs["public_model_id"] = public_model_id
            # 请求级输入估算透传：anthropic 跨协议转换的 message_start.usage 兜底直接复用它，
            # 不再对整段 prompt 重新 json.dumps + 分词。下划线前缀 = 内部键，不会进出站 body。
            attempt_kwargs["_estimated_input_tokens"] = estimated_prompt_tokens
            accumulated_usage = {}
            stream_had_content = False
            nonstream_had_content = False
            downstream_started = False
            upstream_call_started = True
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
                        _collect_response_content_text(chunk, attempt_intercept_text)
                        if stream and attempt_stream_summary is not None:
                            # Some providers yield response dicts directly instead of SSE strings.
                            # Keep the summary content for usage estimation; interception uses the
                            # protocol-agnostic attempt_intercept_text accumulator below.
                            attempt_stream_summary["content"] += _extract_response_content_text(chunk)
                    if chunk.get("usage"):
                        attempt_usage_body = chunk
                else:
                    if attempt_stream_summary is not None:
                        _append_stream_summary(attempt_stream_summary, chunk)
                    if stream:
                        _collect_stream_response_content_text(chunk, attempt_intercept_text)
                if stream and not ttft_recorded and _has_first_token_content(chunk):
                    ttft_ms = _duration_ms(attempt_start)
                    if not is_test:  # 测试不改健康度/速度统计
                        ModelClientPool.record_channel_ttft(provider_name, username, public_model_id, ttft_ms)
                    route_info["ttft_ms"] = ttft_ms
                    ttft_recorded = True
                if attempt_client_response_body is not None and isinstance(chunk, str):
                    _append_stream_log_body(attempt_client_response_body, chunk)
                if stream and output_interception_enabled and not (isinstance(chunk, dict) and "_last_route_info" in chunk):
                    # 正则可能跨多个 delta，必须暂存当前候选的完整流；命中时一字节都不向客户端
                    # 下发，才能安全切换候选。整体开关关闭时仍沿用原来的即时流式透传。
                    buffered_stream_chunks.append(chunk)
                else:
                    if stream and not (isinstance(chunk, dict) and "_last_route_info" in chunk):
                        downstream_started = True
                        attempt.downstream_started = True
                        if attempt.first_byte_at is None:
                            attempt.first_byte_at = time.time()
                    yield chunk
            if stream and accumulated_usage:
                _validate_stream_completion(accumulated_usage, stream_had_content)
            if upstream_headers:
                route_info["response_headers"] = dict(upstream_headers)
            if attempt_stream_summary is not None and attempt_usage_body is None:
                attempt_usage_body = _stream_summary_to_openai_response(model, attempt_stream_summary)
            # 异常输出拦截：所有协议统一使用 attempt_intercept_text；流式 SSE 的每个
            # JSON payload 也经过同一个可见文本提取器，避免协议转换后绕过检测。
            intercept_content = "".join(attempt_intercept_text)
            hit_rule = _intercepted_by_output_rule(intercept_content)
            if hit_rule:
                route_info["intercepted_by"] = hit_rule
                if stream:
                    raise IncompleteStreamError(
                        f"output intercepted by rule: {hit_rule}", "output_intercepted"
                    )
                raise EmptyNonStreamResponseError(
                    f"output intercepted by rule: {hit_rule}", code="output_intercepted"
                )
            if stream and buffered_stream_chunks:
                for buffered_chunk in buffered_stream_chunks:
                    if not (isinstance(buffered_chunk, dict) and "_last_route_info" in buffered_chunk):
                        downstream_started = True
                        attempt.downstream_started = True
                        if attempt.first_byte_at is None:
                            attempt.first_byte_at = time.time()
                    yield buffered_chunk
            route_info["status"] = "success"
            _append_channel_retry_attempt(
                channel_attempts,
                attempt_no=actual_attempt_no,
                started_at=attempt_start,
                success=True,
                upstream_status=route_info.get("upstream_status") or 200,
                response_body=route_info.get("router_response_body") or attempt_response_body or attempt_client_response_body,
                response_headers=route_info.get("response_headers"),
                provider_name=provider_name,
                account_username=username,
                model=route_info.get("routed_model") or model,
            )
            route_info["channel_retry_attempts"] = channel_attempts
            if not is_test:  # 测试不改健康度
                ModelClientPool.record_account_success(
                    provider_name,
                    username,
                    model,
                    session_id=session_id,
                    upstream_model_id=route_info.get("upstream_model_id"),
                    duration_ms=_duration_ms(attempt_start),
                    session_route_model=session_route_model,
                    routed_model=route_info.get("routed_model") or model,
                )
            # 供应商请求体在 finalize 时补；快照先补一次，让 _last_route_info（测试诊断/
            # 客户端拿到的路由信息）也带得上实际出站请求。
            _fill_router_request_from_outbound(route_info)
            last_route_info = dict(route_info)
            attempt_logged = True
            # 非流式 + 上游不回 usage 的渠道（duckai 等）：_validate_upstream_usage_payload
            # 会把零 completion 的 usage 原地删掉，导致 attempt_usage_body 不被赋值；
            # 非流式又没有 attempt_stream_summary 兜底，finalize_usage_body 会变成 None，
            # _usage 拿不到 result 也就没法按内容估算 → usage 记 0。这里兜底用
            # attempt_response_body（持有带 content 的响应体），让 _usage(estimate=True)
            # 能按 content 估出非 0 usage。流式侧有 summary 兜底，不会走到这里。
            finalize_usage_body = (attempt_usage_body
                or (_stream_summary_to_openai_response(model, attempt_stream_summary) if attempt_stream_summary is not None else None)
                or attempt_response_body)
            await _finalize_channel_attempt_log(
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
                attempt_start=candidate_started_at,
                duration_ms_override=_channel_retry_total_duration(channel_attempts),
                success=True,
                status="ok",
                response_body=attempt_client_response_body or attempt_response_body or {},
                error="",
                usage=_usage(
                    finalize_usage_body,
                    {"messages": messages, "tools": attempt_kwargs.get("tools")},
                    model=model,
                    estimated_prompt_tokens=estimated_prompt_tokens,
                ) if finalize_usage_body else None,
            )
            # 与日志使用同一 usage 口径，供 reservation 成功补差；保留上面 source-slice 锚点，
            # 现有重试测试依赖该源码形态来防止空 summary 覆盖 provider usage 回归。
            final_usage = _usage(
                finalize_usage_body,
                {"messages": messages, "tools": attempt_kwargs.get("tools")},
                model=model,
                estimated_prompt_tokens=estimated_prompt_tokens,
            ) if finalize_usage_body else None
            if candidate_reservation is not None:
                # 成功：用真实 usage 结算 token 预占（多退少补）；请求计数保留 1。
                await candidate_reservation.commit(final_usage)
                attempt.reservation = candidate_reservation
                # 渠道计量已在候选级结算，endpoint 侧不要再写一次渠道 token（避免双计）。
                route_info["channel_usage_reconciled"] = True
                last_route_info = dict(route_info)
            attempt.finalized = True
            log_state.finalized = True
            yield {"_last_route_info": last_route_info}
            logger.info(f"[重试调度._chat_with_retry] <<渠道返回 model={model}, provider={provider_name}, completed successfully")
            return
        except NoAvailableAccountError as e:
            # 选择/预占阶段已经确认没有可用 (渠道,账号,模型)。不重复做相同 acquire；
            # 立即交给外层模型组编排切备选组，备选也耗尽后统一返回 429。
            # 前面已有真实上游调用时，仍须结束它唯一的 started 日志；本次选路失败不
            # 算一次上游调用，不追加虚构明细。使用上一轮的 route，不能用刚清空的槽。
            if channel_attempts and not defer_log_finalize:
                # 用最近一次真实上游调用的 route（provider/account/model）；本次选路失败本身
                # 不是上游调用，不写明细，也不把实付渠道改成「无」。
                tail_route = dict(last_route_info)
                if tail_route.get("provider"):
                    tail_route["channel_retry_attempts"] = channel_attempts
                    tail_route["error"] = _error_message_from_detail(getattr(e, "detail", "")) if isinstance(e, HTTPException) else str(e)
                    await _finalize_channel_attempt_log(
                        request_id=request_id, route_info=tail_route, model=model, messages=messages,
                        stream=stream, api_key=api_key, api_key_name=api_key_name,
                        request_headers=request_headers, client_request_path=client_request_path,
                        client_request_body=client_request_body, attempt_start=candidate_started_at,
                        duration_ms_override=_channel_retry_total_duration(channel_attempts),
                        success=False, status="error", response_body=None,
                        error=tail_route["error"], usage=None,
                    )
                    log_state.finalized = True
            if defer_log_finalize:
                # 组编排层接着换备份组；把当前真实调用进度交回给它，不能重开日志。
                e._request_log_state = log_state
                e._last_route_info = dict(last_route_info)
            raise
        except Exception as e:
            last_error = e
            # 先判「能不能在同一账号上原地重发」：够资格且内层还有次数，就不做候选级收尾
            # （不排除账号、不冻结），只落一条本次请求的日志行。
            inner_retry_pending = _should_inner_retry(
                error=e,
                provider_name=provider_name,
                stream=stream,
                downstream_started=downstream_started,
                inner_index=inner_index,
                inner_limit=inner_limit,
            )
            _append_channel_retry_attempt(
                channel_attempts,
                attempt_no=actual_attempt_no,
                started_at=attempt_start,
                success=False,
                error=e,
                upstream_status=(
                    e.status_code if isinstance(e, HTTPException)
                    else route_info.get("upstream_status")
                ),
                response_body=route_info.get("router_response_body") or (e.detail if isinstance(e, HTTPException) else str(e)),
                response_headers=route_info.get("response_headers"),
                provider_name=provider_name,
                account_username=username,
                model=route_info.get("routed_model") or model,
            )
            route_info["channel_retry_attempts"] = channel_attempts
            decision, last_route_info = await _handle_attempt_failure(
                error=e, route_info=route_info, provider_name=provider_name, username=username,
                model=model, retry_count=retry_count, total_attempts=total_attempts,
                request_id=request_id, messages=messages, stream=stream,
                downstream_started=downstream_started, api_key=api_key, api_key_name=api_key_name,
                request_headers=request_headers, client_request_path=client_request_path,
                client_request_body=client_request_body, attempt_start=attempt_start,
                attempt_stream_summary=attempt_stream_summary, client=client,
                session_id=session_id, is_test=is_test, is_probe=is_probe,
                tried_accounts=tried_accounts,
                inner_retry_pending=inner_retry_pending,
                finalize_log=False,
                session_route_model=session_route_model,
            )
            attempt_logged = True
            if isinstance(e, IncompleteStreamError):
                setattr(e, "_last_route_info", last_route_info)
            if isinstance(e, HTTPException) and e.status_code == 403 and config.Config.system_debug_enabled():
                logger.warning(
                    f"[重试调度._chat_with_retry] 上游 403: provider={provider_name}, account={username}, "
                    f"requested_model={model}, routed_model={route_info.get('routed_model')}, "
                    f"upstream_model={route_info.get('upstream_model_id')}, detail={e.detail}, "
                    f"headers={route_info.get('response_headers')}, body={route_info.get('router_response_body')}"
                )
            if decision.action == retry_policy.FailureAction.STREAM_ERROR_AND_STOP:
                # 已向客户端输出后绝不做内层/外层重试；把当前失败收进同一主日志后再收尾。
                route_info["channel_retry_attempts"] = channel_attempts
                # 已服务：保留请求计数，按已产出的 usage 结算 token 预占，绝不回滚。
                # usage 取上游已上报的累计值，缺失时按已输出内容估算，口径与 downstream_started 同源。
                if candidate_reservation is not None:
                    served_usage = _usage(
                        (_stream_summary_to_openai_response(model, attempt_stream_summary)
                         if attempt_stream_summary is not None else None) or {"usage": accumulated_usage},
                        {"messages": messages, "tools": attempt_kwargs.get("tools")},
                        estimated_prompt_tokens=estimated_prompt_tokens,
                    )
                    await candidate_reservation.keep_served_usage(served_usage)
                    route_info["channel_usage_reconciled"] = True
                await _finalize_channel_attempt_log(
                    request_id=request_id, route_info=route_info, model=model, messages=messages,
                    stream=stream, api_key=api_key, api_key_name=api_key_name,
                    request_headers=request_headers, client_request_path=client_request_path,
                    client_request_body=client_request_body, attempt_start=candidate_started_at,
                    duration_ms_override=_channel_retry_total_duration(channel_attempts),
                    success=False, status="error", response_body=None,
                    error=route_info.get("error") or str(e),
                    usage=None,
                )
                log_state.finalized = True
                raise _stream_error_from_exception(e, last_route_info)
            if decision.action == retry_policy.FailureAction.RETURN_CLIENT_ERROR:
                route_info["channel_retry_attempts"] = channel_attempts
                await _finalize_channel_attempt_log(
                    request_id=request_id, route_info=route_info, model=model, messages=messages,
                    stream=stream, api_key=api_key, api_key_name=api_key_name,
                    request_headers=request_headers, client_request_path=client_request_path,
                    client_request_body=client_request_body, attempt_start=candidate_started_at,
                    duration_ms_override=_channel_retry_total_duration(channel_attempts),
                    success=False, status="error", response_body=None,
                    error=route_info.get("error") or str(e), usage=None,
                )
                yield {"_last_route_info": last_route_info}
                client_error = e
                if isinstance(e, HTTPException):
                    client_error = _canonical_context_overflow_exception(e) or e
                log_state.finalized = True
                raise _attach_last_route(client_error, last_route_info)
            # 内层同账号原地重试：不动 outer_index、不释放预占，下一轮复用同一候选。
            # 放在 RETRY 判定之前——外层是否还有候选余额与内层能否原地重发无关，
            # 单候选场景下 candidates_remaining=False 也必须允许把渠道配的次数发完。
            if inner_retry_pending:
                if isinstance(e, IncompleteStreamError):
                    yield {"_last_route_info": last_route_info}
                inner_index += 1
                reuse_candidate = True
                logger.info(
                    f"[重试调度._chat_with_retry] 渠道内层同账号重试 provider={provider_name}, "
                    f"account={username}, 第{inner_index + 1}/{inner_limit}次: {e}"
                )
                continue
            if decision.action == retry_policy.FailureAction.RETRY:
                if isinstance(e, IncompleteStreamError):
                    yield {"_last_route_info": last_route_info}
                elif isinstance(e, EmptyNonStreamResponseError):
                    # 空非流响应通常是上游的瞬态异常，而不是账号已失效。
                    # 有其它账号时，tried_accounts 仍让下一次优先切换；单账号渠道
                    # 则不能因为候选排除把配置的重试次数变成“实际只请求一次”。
                    # 这里只在确认会继续重试时解除本次排除，次数仍由 total_attempts 控制。
                    if provider_name and username:
                        try:
                            tried_accounts.remove((provider_name, username))
                        except ValueError:
                            pass
                elif not isinstance(e, (HTTPException, EmptyNonStreamResponseError)):
                    logger.warning(
                        f"[重试调度._chat_with_retry] 账号 {username} 请求异常，切换候选重试 "
                        f"(候选={outer_index + 1}/{total_attempts}): {e}"
                    )
                # 外层换候选也不落独立 request_logs 行；只保留在同一请求的供应商请求明细，
                # 并在整个请求终止/成功时统一 finalize 一次。
                outer_index += 1
                reuse_candidate = False
                continue
            # _handle_attempt_failure deliberately skips finalization above so each
            # terminal branch can decide its own status.  The fall-through branch
            # is also terminal (for example an unclassified upstream exception),
            # therefore it must close the started log before the test-mode error is
            # re-raised below; otherwise the row remains permanently "requesting".
            route_info["channel_retry_attempts"] = channel_attempts
            await _finalize_channel_attempt_log(
                request_id=request_id, route_info=route_info, model=model, messages=messages,
                stream=stream, api_key=api_key, api_key_name=api_key_name,
                request_headers=request_headers, client_request_path=client_request_path,
                client_request_body=client_request_body, attempt_start=candidate_started_at,
                duration_ms_override=_channel_retry_total_duration(channel_attempts),
                success=False, status=_attempt_failure_status(e), response_body=None,
                error=route_info.get("error") or str(e), usage=None,
            )
            log_state.finalized = True
            break
        except (asyncio.CancelledError, GeneratorExit) as e:
            if not log_state.finalized:
                if upstream_call_started and route_info.get("provider"):
                    # 本轮请求已发给上游后被取消：这是真实调用，记一条明细并收尾。
                    try:
                        last_route_info = await _finalize_failed_attempt(
                            error=e, route_info=route_info, provider_name=provider_name, username=username,
                            model=model, retry_count=retry_count, request_id=request_id, messages=messages,
                            stream=stream, api_key=api_key, api_key_name=api_key_name,
                            request_headers=request_headers, client_request_path=client_request_path,
                            client_request_body=client_request_body, attempt_start=attempt_start,
                            attempt_stream_summary=attempt_stream_summary,
                            response_body=attempt_client_response_body,
                            status="cancelled",
                            log_start=candidate_started_at,
                        )
                        attempt_logged = True
                    except Exception:
                        # Logging must never mask cancellation/generator shutdown.
                        logger.exception("[request-log] failed to finalize cancelled attempt")
                    log_state.finalized = True
                else:
                    # 选路阶段/两次调用之间取消：没有新的上游调用，只结束已打开的行。
                    try:
                        if channel_attempts:
                            await _finalize_open_retry_log(
                                request_id=request_id, route_info=last_route_info, model=model, messages=messages,
                                stream=stream, api_key=api_key, api_key_name=api_key_name,
                                request_headers=request_headers, client_request_path=client_request_path,
                                client_request_body=client_request_body, started_at=candidate_started_at,
                                attempts=channel_attempts, status="cancelled",
                                error="request cancelled before completion",
                            )
                            log_state.finalized = True
                    except Exception:
                        logger.exception("[request-log] failed to finalize cancelled request")
            if candidate_reservation is not None and downstream_started:
                # 客户端在已收到流式内容后断开：上游已经真实服务，保留请求计数并按已产出量结算。
                served_usage = _usage(
                    (_stream_summary_to_openai_response(model, attempt_stream_summary)
                     if attempt_stream_summary is not None else None) or {"usage": accumulated_usage},
                    {"messages": messages, "tools": attempt_kwargs.get("tools")},
                    estimated_prompt_tokens=estimated_prompt_tokens,
                )
                await candidate_reservation.keep_served_usage(served_usage)
            raise
        finally:
            # 预占是**候选级**资源：内层同账号重试期间必须继续持有，否则下一次内层请求
            # 就没有并发 lease 了，而且 account_client.release() 会被多调一次。
            # 本候选结束时：已成功/已服务结算只释放并发；其它（4xx/5xx/网络异常/未产出取消）
            # 回滚本次 request+token ledger 后再释放。CandidateReservation 内部保证幂等。
            if candidate_reservation is not None and not reuse_candidate:
                if candidate_reservation.settled:
                    await candidate_reservation.release()
                else:
                    await candidate_reservation.rollback()
                candidate_reservation = None
                account_client = None
                client = None

    yield {"_last_route_info": last_route_info}
    # 测试/探测模式（管理员内部诊断）：绝不做「统一 429 + RETRYABLE_CLIENT_MESSAGE」归一。
    # 归一策略是给外部客户端隐藏上游错误的，测试 tab / 定时检测恰恰要看真实报错（认证失败/
    # 上游 5xx/超时原文）。此处原样抛出真实 last_error（HTTPException 保留其 status_code +
    # detail，其它异常转 HTTPException 但保留原始文案），并挂上 last_route_info 供诊断。
    if (is_test or is_probe) and last_error is not None:
        if isinstance(last_error, HTTPException):
            raise _attach_last_route(last_error, last_route_info)
        raise _attach_last_route(
            HTTPException(status_code=502, detail=str(last_error) or type(last_error).__name__),
            last_route_info,
        )
    # 所有不可重试客户端错误已在 attempt 内原样抛出；走到这里的都是资源/上游暂时失败，
    # 对客户端统一 429 + 英文业务码（真实 upstream_status 仍在 attempt 日志）。超限归因
    # （context_too_large 等）由 _terminal_client_error 转 400 + 压缩提示。
    code, upstream_status = _terminal_429_from_last_error(last_error, max_retries)
    raise _terminal_client_error(
        code, max_retries, upstream_status,
        context_window=_overflow_window_from_last_error(last_error),
    )


async def _chat_with_retry(model, messages, stream, api_key: str | None = None, api_key_name: str | None = None, chat_method: str = "chat", **kwargs):
    """Run one exhausted group at a time, resolving each backup from a fresh snapshot.

    兼容委托：组回退事实源在 _run_group_fallback_pipeline，本函数仅为保留旧调用方/测试签名。
    """
    async for chunk in _run_group_fallback_pipeline(
        model, messages, stream,
        api_key=api_key, api_key_name=api_key_name, chat_method=chat_method,
        base_kwargs=kwargs,
    ):
        yield chunk


@router.post("/v1/responses")
@router.post("/responses")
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

    editor_request_context = await _resolve_request_context(api_key, request_headers, body)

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
        editor_request_context=editor_request_context,
    )
    model = dispatch["model"]
    stream = dispatch["stream"]
    start_time = dispatch["start_time"]
    responses_stream = dispatch["generator"]
    try:
        await _acquire_api_key_limit(request, api_key)
    except HTTPException:
        raise

    if stream:
        response_headers = _stream_response_headers()
        try:
            first_chunk = await _prime_stream_before_response(responses_stream)
        except NoAvailableAccountError:
            await _release_api_key_limit(request)
            raise
        except Exception:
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
                    await _finalize_request_success_stats(
                        api_key=api_key,
                        requested_model=model,
                        endpoint="/v1/responses",
                        usage=usage_for_stats,
                        last_route_info=last_route_info,
                    )
                elif api_key:
                    _add_recent_log(api_key, model, "/v1/responses", status, duration_ms=_duration_ms(start_time), error=error)
                await _release_api_key_limit(request)

        return StreamingResponse(responses_stream_with_logging(), media_type="text/event-stream", headers=response_headers)

    try:
        result = await _collect_non_stream_result(responses_stream)
    except NoAvailableAccountError:
        await _release_api_key_limit(request)
        raise
    except Exception:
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
    await _finalize_request_success_stats(
        api_key=api_key,
        requested_model=model,
        endpoint="/v1/responses",
        usage=usage_for_stats,
        last_route_info=last_route_info,
    )

    await _release_api_key_limit(request)
    return JSONResponse(responses_result)


@router.post("/v1/messages")
@router.post("/messages")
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

    editor_request_context = await _resolve_request_context(api_key, request_headers, body)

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
        editor_request_context=editor_request_context,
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
                # 默认口径：绝不透传上游/内部原始错误文案，与非流式最终 429 对齐——
                # 统一 rate_limit + 英文业务 message（真实 upstream_status 仍在日志）。
                normalized_error_message = TERMINAL_ERROR_MESSAGES.get("rate_limit_exceeded", "Rate limit exceeded; please retry later.")
                error_type = "rate_limit_error"
                error_code = "rate_limit_exceeded"
                # 唯一例外：上下文超限。命中且开关开时按分类查表给固定 code/message，
                # 不透传上游原文（上游原文只在日志里）。
                err_status = getattr(e, "status_code", None)
                err_detail = getattr(e, "detail", None) if isinstance(e, HTTPException) else None
                canonical = retry_policy.canonicalize_upstream_error(err_status, err_detail if err_detail is not None else str(e))
                error_payload = {"type": error_type, "message": normalized_error_message, "code": error_code}
                if canonical is not None and config.Config.context_overflow_not_retryable_enabled():
                    error_payload["message"] = canonical.display_message
                    error_payload["type"] = canonical.type
                    error_payload["code"] = canonical.code
                    if canonical.window:
                        error_payload["context_window"] = canonical.window
                error_event = make_anthropic_sse_event("error", {
                    "type": "error",
                    "error": error_payload,
                })
                yield error_event
            finally:
                captured_normalized = normalize_usage(captured_usage or {})
                usage_holder = {"usage": captured_usage or {}}
                if captured_normalized["completion_tokens"] <= 0:
                    usage_holder = anthropic_log_body
                usage_for_stats = _usage(usage_holder, body, estimated_prompt_tokens=_last_route_field(last_route_info, "estimated_prompt_tokens", 0))
                if status == "ok":
                    await _finalize_request_success_stats(
                        api_key=api_key,
                        requested_model=model,
                        endpoint="/v1/messages",
                        usage=usage_for_stats,
                        last_route_info=last_route_info,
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
        # 兜底：未识别格式时按 openai 响应处理。client_type 用于严格客户端
        # （deepseek-harness）的出站工具参数校验；channel 此处不可知，留空。
        anthropic_result = openai_to_anthropic_response(result, model, client_type=client_type)
        usage_holder = anthropic_result
    usage_for_stats = _usage(usage_holder, body, estimated_prompt_tokens=_last_route_field(last_route_info, "estimated_prompt_tokens", 0))
    await _finalize_request_success_stats(
        api_key=api_key,
        requested_model=model,
        endpoint="/v1/messages",
        usage=usage_for_stats,
        last_route_info=last_route_info,
    )
    await _release_api_key_limit(request)
    return JSONResponse(anthropic_result)


@router.get("/v1/dashboard/billing/usage")
@router.get("/dashboard/billing/usage")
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


@router.post("/v1/token/count")
@router.post("/token/count")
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


# ── Web Search / Fetch API（DSH 网页搜索与抓取接入，见 docs/web-tools-api.md）──
# 契约对齐 @deepseek-ai/dsh-web-deepseek-api：POST <base>/search 与 <base>/fetch。
# 鉴权与其余 /v1 端点同源；不计 token、不写 request_logs——这不是模型请求，
# 写进去会把「请求数/用量」统计与模型调用混在一起。


def _web_tools_error(exc) -> HTTPException:
    """把 web_tools.WebToolsError 转成 OpenAI 错误信封。

    400 归 invalid_request_error，其余归 server_error——客户端（DSH）只读
    error.message 展示，code 保留机器可读语义。
    """
    error_type = "invalid_request_error" if exc.status_code < 500 else "server_error"
    return HTTPException(
        status_code=exc.status_code,
        detail=_openai_error(exc.message, error_type, exc.code),
    )


def _web_tools_bad_request(message: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail=_openai_error(message, "invalid_request_error", "web_tools_bad_request"),
    )


async def _web_tools_json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise _web_tools_bad_request("请求体不是合法 JSON") from None
    if not isinstance(body, dict):
        raise _web_tools_bad_request("请求体必须是 JSON 对象")
    return body


@router.post("/v1/tools/search")
@router.post("/tools/search")
async def web_tools_search(request: Request, authorization: Optional[str] = Header(None)):
    """DeepSeek Search API 兼容端点：一次搜索，无辅助模型轮次。

    入参 {query, count?, need_content?, ori_question?}，出参 {results:[...]}。
    后端由 WEB_TOOLS_SEARCH_BACKEND 选择（bing / searxng / deepseek）。
    need_content 目前只接受 false 语义（本端点不返回全文），传 true 也按 false 处理。
    """
    from llm.gateway import web_tools

    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    body = await _web_tools_json_body(request)

    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise _web_tools_bad_request("缺少 query（非空字符串）")

    count = body.get("count")
    if count is None:
        count = 10
    elif isinstance(count, bool) or not isinstance(count, int):
        raise _web_tools_bad_request("count 必须是整数")
    count = max(1, min(count, 50))

    ori_question = body.get("ori_question")
    if ori_question is not None and not isinstance(ori_question, str):
        ori_question = None

    await _acquire_api_key_limit(request, api_key)
    try:
        results = await web_tools.search(query.strip(), count, ori_question, api_key=api_key)
    except web_tools.WebToolsError as exc:
        raise _web_tools_error(exc) from exc
    finally:
        await _release_api_key_limit(request)

    return {"results": results}


@router.post("/v1/tools/fetch")
@router.post("/tools/fetch")
async def web_tools_fetch(request: Request, authorization: Optional[str] = Header(None)):
    """DeepSeek Fetch API 兼容端点：抓取一个公网页面并返回纯文本。

    入参 {url}，出参 {content}。只允许 http/https 公网地址；回环/私网/链路本地
    等目标在发出请求前即被拒绝（含每次重定向）。
    """
    from llm.gateway import web_tools

    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    body = await _web_tools_json_body(request)

    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        raise _web_tools_bad_request("缺少 url（非空字符串）")

    await _acquire_api_key_limit(request, api_key)
    try:
        result = await web_tools.fetch(url.strip(), api_key=api_key)
    except web_tools.WebToolsError as exc:
        raise _web_tools_error(exc) from exc
    finally:
        await _release_api_key_limit(request)

    return result


async def _model_output_modalities(model: str) -> list[str]:
    model_info = ModelClientPool.get_model_info(model) or {}
    modalities = model_info.get("output_modalities")
    if not modalities:
        metadata, _ = await model_metadata.get_model_metadata(model)
        modalities = metadata.get("output_modalities")
    if isinstance(modalities, str):
        modalities = [modalities]
    if not isinstance(modalities, (list, tuple)):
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
    is_probe: bool = False,
    is_save_log: bool = True,
) -> dict:
    operation = "image_generation" if kind == "image" else "video_generation"
    method_name = "generate_image" if kind == "image" else "generate_video"
    route = None
    provider_whitelist = provider_whitelist or set()
    provider_blacklist = provider_blacklist or set()
    model_providers = ModelClientPool.get_model_providers(model)
    max_retries = max(0, config.Config.get_global_retry_count())
    total_attempts = 1 if (is_test or is_probe) else max_retries + 1  # 测试/探测模式不重试
    tried_accounts = []
    last_error = None
    request_id = _new_request_id()
    media_kwargs = _media_generation_kwargs(body, kind)
    session_id = _extract_client_session_context(request_headers).get("session_id")

    # 与聊天主链路同构的两层重试：内层同账号原地重发（渠道 retry_count），
    # 外层换候选（全局 retry.max_retries 封顶总请求数）。详见 _chat_with_retry_for_model。
    reuse_candidate = False
    outer_index = 0
    inner_index = 0
    inner_limit = 1
    actual_attempt_no = 0
    provider_name = None
    username = None
    client = None
    account_client = None
    # 媒体生成没有 token usage（成功日志用 _zero_usage），因此只预占请求数（RPM/RPH/RPD），
    # token 预占量为 0；失败同样按 reservation 精确回退，不让失败请求占额度。
    candidate_reservation = None
    while outer_index < total_attempts:
        catalog_snapshot = model_catalog.current_snapshot()
        if not reuse_candidate:
            provider_name = None
            username = None
            client = None
            account_client = None
        route_info = {}
        attempt_start = time.time()
        retry_count = outer_index
        reset_outbound_proxy()
        outbound_log.reset_outbound_capture()
        key_error = await _recheck_api_key_state(api_key, is_test=(is_test or is_probe))
        if key_error is not None:
            raise key_error
        try:
            if not reuse_candidate:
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
                    is_probe=is_probe,
                    snapshot=catalog_snapshot,
                    request_body=body,
                )
                username = getattr(client, "username", None)
                candidate_reservation = CandidateReservation(
                    provider_name=provider_name,
                    account_client=account_client,
                    provider=client,
                )
                candidate_reservation._capture_lease()
                inner_limit = _inner_retry_limit(provider_name, is_test=is_test, is_probe=is_probe)
                inner_index = 0
            is_inner_attempt = reuse_candidate
            reuse_candidate = False
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info.setdefault("catalog_generation", catalog_snapshot.generation)
            route_info["_is_save_log"] = is_save_log
            route_info["client_type"] = client_type
            route_info["retry"] = retry_count
            # attempt_no = 同一 request_id 内真实上游请求的单调序号（含内层重试）。
            actual_attempt_no += 1
            route_info["attempt_no"] = actual_attempt_no
            route_info["attempt_key"] = uuid.uuid4().hex
            route_info["outer_retry_index"] = outer_index
            route_info["inner_retry_index"] = inner_index
            route_info["inner_retry_limit"] = inner_limit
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
            attempt_kwargs["account_client"] = account_client

            pending_log = _build_channel_attempt_log(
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
            _enqueue_started_log(
                request_id=request_id,
                route_info=route_info,
                pending_log=pending_log,
            )

            result = await getattr(client, method_name)(upstream_model_id, prompt, **attempt_kwargs)
            if not isinstance(result, dict):
                result = {"created": int(time.time()), "data": [{"url": result}]}
            route_info["status"] = "success"
            if not is_test:  # 测试不改健康度
                ModelClientPool.record_account_success(
                    provider_name, username, model, session_id=session_id,
                    routed_model=route_info.get("routed_model") or model,
                )
            await _finalize_channel_attempt_log(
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
            if candidate_reservation is not None:
                # 媒体成功：无 token usage，仅结算请求数预占（token amount 已为 0）。
                await candidate_reservation.commit(_zero_usage())
            return result
        except NoAvailableAccountError:
            # 选择/预占阶段已经确认没有可用 (渠道,账号,模型)，不写请求日志、不做失败收口，
            # 直接交给上层模型组编排切备选组，备选也耗尽后由外层统一返回 429。
            raise
        except asyncio.CancelledError as e:
            # 客户端断开/请求被取消：finalize 已入队的 started 行，避免永久 requesting。
            await _finalize_channel_attempt_log(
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
                status="cancelled",
                response_body=None,
                error="request cancelled before completion",
                usage=None,
            )
            raise
        except Exception as e:
            last_error = e
            # 先判内层同账号资格：够资格且内层有余额时，不做候选级收尾（不排除账号、不冻结）。
            inner_retry_pending = _should_inner_retry(
                error=e,
                provider_name=provider_name,
                stream=False,
                downstream_started=False,
                inner_index=inner_index,
                inner_limit=inner_limit,
            )
            # 与聊天主链路统一：失败日志、健康度、冻结策略、候选排除、重试决策都收口到
            # _handle_attempt_failure；媒体/TTS 无 stream/messages，传空即可。
            decision, last_route_info = await _handle_attempt_failure(
                error=e, route_info=route_info, provider_name=provider_name, username=username,
                model=model, retry_count=retry_count, total_attempts=total_attempts,
                request_id=request_id, messages=[], stream=False,
                downstream_started=False, api_key=api_key, api_key_name=api_key_name,
                request_headers=request_headers, client_request_path=client_request_path,
                client_request_body=body, attempt_start=attempt_start,
                attempt_stream_summary=None, client=client,
                session_id=session_id, is_test=is_test, is_probe=is_probe,
                tried_accounts=tried_accounts,
                inner_retry_pending=inner_retry_pending,
            )
            if isinstance(e, HTTPException):
                setattr(e, "_last_route_info", last_route_info)
            if decision.action == retry_policy.FailureAction.RETURN_CLIENT_ERROR:
                # 客户端请求本身不可继续（普通参数错等）：原样透传；可识别的上下文/输入/
                # prompt/max_tokens 超限先归一成统一 code/message/status 再抛。
                client_error = e
                if isinstance(e, HTTPException):
                    client_error = _canonical_context_overflow_exception(e) or e
                raise _attach_last_route(client_error, last_route_info)
            # 内层同账号原地重发：不换候选、不释放账号，下一轮复用同一 client/account。
            if inner_retry_pending:
                inner_index += 1
                reuse_candidate = True
                logger.info(
                    f"[媒体生成] 渠道内层同账号重试 provider={provider_name}, account={username}, "
                    f"第{inner_index + 1}/{inner_limit}次: {e}"
                )
                continue
            if decision.action == retry_policy.FailureAction.RETRY:
                outer_index += 1
                reuse_candidate = False
                continue
            break
        finally:
            # 账号并发 lease 是候选级资源：内层重试期间继续持有，只在本候选结束时释放。
            # 成功已结算 → 只释放并发；失败（4xx/5xx/网络异常/取消）→ 先按 reservation 精确
            # 回退请求数预占，再释放并发。CandidateReservation 内部幂等。
            if candidate_reservation is not None and not reuse_candidate:
                if candidate_reservation.settled:
                    await candidate_reservation.release()
                else:
                    await candidate_reservation.rollback()
                candidate_reservation = None
                account_client = None
            elif account_client is not None and not reuse_candidate:
                await account_client.release()

    code, upstream_status = _terminal_429_from_last_error(last_error, max_retries)
    raise _terminal_client_error(
        code, max_retries, upstream_status,
        context_window=_overflow_window_from_last_error(last_error),
    )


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
    is_probe: bool = False,
    is_save_log: bool = True,
) -> dict | bytes:
    operation = "tts_generation"
    route = None
    provider_whitelist = provider_whitelist or set()
    provider_blacklist = provider_blacklist or set()
    model_providers = ModelClientPool.get_model_providers(model)
    max_retries = max(0, config.Config.get_global_retry_count())
    total_attempts = 1 if (is_test or is_probe) else max_retries + 1  # 测试/探测模式不重试
    tried_accounts = []
    last_error = None
    request_id = _new_request_id()
    tts_kwargs = _tts_generation_kwargs(body)
    session_id = _extract_client_session_context(request_headers).get("session_id")

    # 与聊天主链路同构的两层重试：内层同账号原地重发（渠道 retry_count），
    # 外层换候选（全局 retry.max_retries 封顶总请求数）。
    reuse_candidate = False
    outer_index = 0
    inner_index = 0
    inner_limit = 1
    actual_attempt_no = 0
    provider_name = None
    username = None
    client = None
    account_client = None
    # TTS 无 token usage（成功用 _zero_usage）：只预占请求数，token 预占量为 0，失败精确回退。
    candidate_reservation = None
    while outer_index < total_attempts:
        catalog_snapshot = model_catalog.current_snapshot()
        if not reuse_candidate:
            provider_name = None
            username = None
            client = None
            account_client = None
        route_info = {}
        attempt_start = time.time()
        retry_count = outer_index
        reset_outbound_proxy()
        outbound_log.reset_outbound_capture()
        key_error = await _recheck_api_key_state(api_key, is_test=(is_test or is_probe))
        if key_error is not None:
            raise key_error
        try:
            if not reuse_candidate:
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
                    is_probe=is_probe,
                    snapshot=catalog_snapshot,
                    request_body=body,
                )
                username = getattr(client, "username", None)
                candidate_reservation = CandidateReservation(
                    provider_name=provider_name,
                    account_client=account_client,
                    provider=client,
                )
                candidate_reservation._capture_lease()
                inner_limit = _inner_retry_limit(provider_name, is_test=is_test, is_probe=is_probe)
                inner_index = 0
            is_inner_attempt = reuse_candidate
            reuse_candidate = False
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info.setdefault("catalog_generation", catalog_snapshot.generation)
            route_info["_is_save_log"] = is_save_log
            route_info["client_type"] = client_type
            route_info["retry"] = retry_count
            # attempt_no = 同一 request_id 内真实上游请求的单调序号（含内层重试）。
            actual_attempt_no += 1
            route_info["attempt_no"] = actual_attempt_no
            route_info["attempt_key"] = uuid.uuid4().hex
            route_info["outer_retry_index"] = outer_index
            route_info["inner_retry_index"] = inner_index
            route_info["inner_retry_limit"] = inner_limit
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
            attempt_kwargs["account_client"] = account_client

            pending_log = _build_channel_attempt_log(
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
            _enqueue_started_log(
                request_id=request_id,
                route_info=route_info,
                pending_log=pending_log,
            )

            result = await client.generate_speech(upstream_model_id, text, **attempt_kwargs)
            if not isinstance(result, (dict, bytes, bytearray)):
                result = {"created": int(time.time()), "data": [{"url": result}]}
            route_info["status"] = "success"
            if not is_test:  # 测试不改健康度
                ModelClientPool.record_account_success(
                    provider_name, username, model, session_id=session_id,
                    routed_model=route_info.get("routed_model") or model,
                )
            await _finalize_channel_attempt_log(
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
            if candidate_reservation is not None:
                # TTS 成功：无 token usage，仅结算请求数预占（token amount 已为 0）。
                await candidate_reservation.commit(_zero_usage())
            return result
        except NoAvailableAccountError:
            # 选择/预占阶段已经确认没有可用 (渠道,账号,模型)，不写请求日志、不做失败收口，
            # 直接交给上层模型组编排切备选组，备选也耗尽后由外层统一返回 429。
            raise
        except asyncio.CancelledError as e:
            # 客户端断开/请求被取消：finalize 已入队的 started 行，避免永久 requesting。
            await _finalize_channel_attempt_log(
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
                status="cancelled",
                response_body=None,
                error="request cancelled before completion",
                usage=None,
            )
            raise
        except Exception as e:
            last_error = e
            # 先判内层同账号资格：够资格且内层有余额时，不做候选级收尾（不排除账号、不冻结）。
            inner_retry_pending = _should_inner_retry(
                error=e,
                provider_name=provider_name,
                stream=False,
                downstream_started=False,
                inner_index=inner_index,
                inner_limit=inner_limit,
            )
            # 与聊天主链路统一：失败日志、健康度、冻结策略、候选排除、重试决策都收口到
            # _handle_attempt_failure；媒体/TTS 无 stream/messages，传空即可。
            decision, last_route_info = await _handle_attempt_failure(
                error=e, route_info=route_info, provider_name=provider_name, username=username,
                model=model, retry_count=retry_count, total_attempts=total_attempts,
                request_id=request_id, messages=[], stream=False,
                downstream_started=False, api_key=api_key, api_key_name=api_key_name,
                request_headers=request_headers, client_request_path=client_request_path,
                client_request_body=body, attempt_start=attempt_start,
                attempt_stream_summary=None, client=client,
                session_id=session_id, is_test=is_test, is_probe=is_probe,
                tried_accounts=tried_accounts,
                inner_retry_pending=inner_retry_pending,
            )
            if isinstance(e, HTTPException):
                setattr(e, "_last_route_info", last_route_info)
            if decision.action == retry_policy.FailureAction.RETURN_CLIENT_ERROR:
                # 客户端请求本身不可继续（普通参数错等）：原样透传；可识别的上下文/输入/
                # prompt/max_tokens 超限先归一成统一 code/message/status 再抛。
                client_error = e
                if isinstance(e, HTTPException):
                    client_error = _canonical_context_overflow_exception(e) or e
                raise _attach_last_route(client_error, last_route_info)
            # 内层同账号原地重发：不换候选、不释放账号。
            if inner_retry_pending:
                inner_index += 1
                reuse_candidate = True
                logger.info(
                    f"[语音合成] 渠道内层同账号重试 provider={provider_name}, account={username}, "
                    f"第{inner_index + 1}/{inner_limit}次: {e}"
                )
                continue
            if decision.action == retry_policy.FailureAction.RETRY:
                outer_index += 1
                reuse_candidate = False
                continue
            break
        finally:
            # 账号并发 lease 是候选级资源：内层重试期间继续持有，只在本候选结束时释放。
            # 成功已结算 → 只释放并发；失败（4xx/5xx/网络异常/取消）→ 先按 reservation 精确
            # 回退请求数预占，再释放并发。CandidateReservation 内部幂等。
            if candidate_reservation is not None and not reuse_candidate:
                if candidate_reservation.settled:
                    await candidate_reservation.release()
                else:
                    await candidate_reservation.rollback()
                candidate_reservation = None
                account_client = None
            elif account_client is not None and not reuse_candidate:
                await account_client.release()

    code, upstream_status = _terminal_429_from_last_error(last_error, max_retries)
    raise _terminal_client_error(
        code, max_retries, upstream_status,
        context_window=_overflow_window_from_last_error(last_error),
    )


def _embedding_generation_kwargs(body: dict) -> dict:
    keys = ["encoding_format", "dimensions", "user"]
    kwargs = {key: body[key] for key in keys if body.get(key) is not None}
    extra_body = body.get("extra_body")
    if isinstance(extra_body, dict):
        kwargs.update(extra_body)
    return kwargs


async def _embedding_with_retry(
    *,
    model: str,
    input: list[str] | str,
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
    is_probe: bool = False,
    is_save_log: bool = True,
) -> dict:
    """Embedding 生成的两层重试（内层同账号原地重发 + 外层换候选），照 TTS 同构。

    与 media/tts 的差异：出站方法 ``create_embedding``、入参 ``input``（str/list），
    成功时从响应提取真实 usage（embedding 有 prompt_tokens），不记零。
    """
    operation = "embedding"
    route = None
    provider_whitelist = provider_whitelist or set()
    provider_blacklist = provider_blacklist or set()
    model_providers = ModelClientPool.get_model_providers(model)
    max_retries = max(0, config.Config.get_global_retry_count())
    total_attempts = 1 if (is_test or is_probe) else max_retries + 1
    tried_accounts = []
    last_error = None
    request_id = _new_request_id()
    embed_kwargs = _embedding_generation_kwargs(body)
    session_id = _extract_client_session_context(request_headers).get("session_id")

    reuse_candidate = False
    outer_index = 0
    inner_index = 0
    inner_limit = 1
    actual_attempt_no = 0
    provider_name = None
    username = None
    client = None
    account_client = None
    candidate_reservation = None
    while outer_index < total_attempts:
        catalog_snapshot = model_catalog.current_snapshot()
        if not reuse_candidate:
            provider_name = None
            username = None
            client = None
            account_client = None
        route_info = {}
        attempt_start = time.time()
        retry_count = outer_index
        reset_outbound_proxy()
        outbound_log.reset_outbound_capture()
        key_error = await _recheck_api_key_state(api_key, is_test=(is_test or is_probe))
        if key_error is not None:
            raise key_error
        try:
            if not reuse_candidate:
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
                    is_probe=is_probe,
                    snapshot=catalog_snapshot,
                    request_body=body,
                )
                username = getattr(client, "username", None)
                candidate_reservation = CandidateReservation(
                    provider_name=provider_name,
                    account_client=account_client,
                    provider=client,
                )
                candidate_reservation._capture_lease()
                inner_limit = _inner_retry_limit(provider_name, is_test=is_test, is_probe=is_probe)
                inner_index = 0
            is_inner_attempt = reuse_candidate
            reuse_candidate = False
            route_info = dict(getattr(account_client, "last_route_info", {}) or {})
            route_info.setdefault("provider", provider_name)
            route_info.setdefault("account", username)
            route_info.setdefault("requested_model", model)
            route_info.setdefault("routed_model", model)
            route_info.setdefault("catalog_generation", catalog_snapshot.generation)
            route_info["_is_save_log"] = is_save_log
            route_info["client_type"] = client_type
            route_info["retry"] = retry_count
            actual_attempt_no += 1
            route_info["attempt_no"] = actual_attempt_no
            route_info["attempt_key"] = uuid.uuid4().hex
            route_info["outer_retry_index"] = outer_index
            route_info["inner_retry_index"] = inner_index
            route_info["inner_retry_limit"] = inner_limit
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

            attempt_kwargs = dict(embed_kwargs)
            attempt_kwargs["response_headers_callback"] = response_headers_callback
            attempt_kwargs["router_request_headers_callback"] = router_request_headers_callback
            attempt_kwargs["router_request_body_callback"] = router_request_body_callback
            attempt_kwargs["router_request_path_callback"] = router_request_path_callback
            attempt_kwargs["router_response_body_callback"] = router_response_body_callback
            attempt_kwargs["client_type"] = client_type
            attempt_kwargs["account_client"] = account_client

            pending_log = _build_channel_attempt_log(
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
            _enqueue_started_log(
                request_id=request_id,
                route_info=route_info,
                pending_log=pending_log,
            )

            result = await client.create_embedding(upstream_model_id, input, **attempt_kwargs)
            if not isinstance(result, dict):
                result = {"object": "list", "data": [], "model": model, "usage": {"prompt_tokens": 0, "total_tokens": 0}}
            route_info["status"] = "success"
            if not is_test:
                ModelClientPool.record_account_success(
                    provider_name, username, model, session_id=session_id,
                    routed_model=route_info.get("routed_model") or model,
                )
            usage = _extract_usage_payload(result) or _zero_usage()
            await _finalize_channel_attempt_log(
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
                usage=usage,
            )
            if candidate_reservation is not None:
                await candidate_reservation.commit(usage)
            return result
        except NoAvailableAccountError:
            raise
        except asyncio.CancelledError as e:
            await _finalize_channel_attempt_log(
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
                status="cancelled",
                response_body=None,
                error="request cancelled before completion",
                usage=None,
            )
            raise
        except Exception as e:
            last_error = e
            inner_retry_pending = _should_inner_retry(
                error=e,
                provider_name=provider_name,
                stream=False,
                downstream_started=False,
                inner_index=inner_index,
                inner_limit=inner_limit,
            )
            decision, last_route_info = await _handle_attempt_failure(
                error=e, route_info=route_info, provider_name=provider_name, username=username,
                model=model, retry_count=retry_count, total_attempts=total_attempts,
                request_id=request_id, messages=[], stream=False,
                downstream_started=False, api_key=api_key, api_key_name=api_key_name,
                request_headers=request_headers, client_request_path=client_request_path,
                client_request_body=body, attempt_start=attempt_start,
                attempt_stream_summary=None, client=client,
                session_id=session_id, is_test=is_test, is_probe=is_probe,
                tried_accounts=tried_accounts,
                inner_retry_pending=inner_retry_pending,
            )
            if isinstance(e, HTTPException):
                setattr(e, "_last_route_info", last_route_info)
            if decision.action == retry_policy.FailureAction.RETURN_CLIENT_ERROR:
                client_error = e
                if isinstance(e, HTTPException):
                    client_error = _canonical_context_overflow_exception(e) or e
                raise _attach_last_route(client_error, last_route_info)
            if inner_retry_pending:
                inner_index += 1
                reuse_candidate = True
                logger.info(
                    f"[embedding] 渠道内层同账号重试 provider={provider_name}, account={username}, "
                    f"第{inner_index + 1}/{inner_limit}次: {e}"
                )
                continue
            if decision.action == retry_policy.FailureAction.RETRY:
                outer_index += 1
                reuse_candidate = False
                continue
            break
        finally:
            if candidate_reservation is not None and not reuse_candidate:
                if candidate_reservation.settled:
                    await candidate_reservation.release()
                else:
                    await candidate_reservation.rollback()
                candidate_reservation = None
                account_client = None
            elif account_client is not None and not reuse_candidate:
                await account_client.release()

    code, upstream_status = _terminal_429_from_last_error(last_error, max_retries)
    raise _terminal_client_error(
        code, max_retries, upstream_status,
        context_window=_overflow_window_from_last_error(last_error),
    )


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


@router.post("/v1/images/generations")
@router.post("/images/generations")
async def images_generations(request: Request, authorization: Optional[str] = Header(None)):
    """图像生成（OpenAI 兼容 /v1/images/generations）。

    双路径注册：带 /v1 前缀与不带前缀等价，供不同客户端习惯调用。鉴权走
    Authorization 头，实际调度在 _media_generation_endpoint("image", …)。
    """
    return await _media_generation_endpoint("image", request, authorization)


@router.post("/v1/videos/generations")
@router.post("/videos/generations")
async def videos_generations(request: Request, authorization: Optional[str] = Header(None)):
    """视频生成（OpenAI 兼容 /v1/videos/generations）。

    双路径注册：带 /v1 前缀与不带前缀等价。鉴权走 Authorization 头，
    实际调度在 _media_generation_endpoint("video", …)。
    """
    return await _media_generation_endpoint("video", request, authorization)


@router.post("/v1/audio/speech")
@router.post("/audio/speech")
async def audio_speech(request: Request, authorization: Optional[str] = Header(None)):
    """语音合成 TTS（OpenAI 兼容 /v1/audio/speech）。

    双路径注册：带 /v1 前缀与不带前缀等价。鉴权走 Authorization 头，
    实际调度在 _tts_endpoint。
    """
    return await _tts_endpoint(request, authorization)


@router.post("/v1/embeddings")
@router.post("/embeddings")
async def embeddings_endpoint(request: Request, authorization: Optional[str] = Header(None)):
    """Embedding 生成（OpenAI 兼容 /v1/embeddings）。

    双路径注册：带 /v1 前缀与不带前缀等价。鉴权走 Authorization 头，
    实际调度在 _embeddings_endpoint。模型必须 ``output_modalities`` 含 ``embedding``。
    """
    return await _embeddings_endpoint(request, authorization)


async def _embeddings_endpoint(request: Request, authorization: Optional[str]) -> JSONResponse:
    api_key = await _extract_api_key(request, authorization, support_x_api_key=True)
    request_headers = _sanitize_headers(request.headers)
    body = await request.json()
    body, client_type = await _prepare_client_request_body(body, api_key, request_headers, request.url.path)

    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")
    embed_input = body.get("input")
    if not embed_input:
        raise HTTPException(status_code=400, detail="缺少 input 参数")

    # 检查模型是否支持 embedding
    output_modalities = await _model_output_modalities(model)
    if "embedding" not in output_modalities:
        raise HTTPException(status_code=400, detail=f"模型 {model} 不支持 embedding")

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
            operation="embedding",
            client_type="embeddings",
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

# ── 挂载入口 ──────────────────────────────────────────────────────────
# 中间件与异常处理器在拆分前是 @app 装饰器（import 期注册）。这里改成显式注册，
# 由调用方在 app 创建之后、与其原位置相同的顺序调用，保持中间件栈顺序不变。
def register_on(app) -> None:
    """把网关路由 + API 文档闸门中间件 + OpenAI 错误信封处理器挂到 app。"""
    app.middleware("http")(_api_docs_gate)
    app.add_exception_handler(HTTPException, openai_http_exception_handler)
    app.add_exception_handler(RequestValidationError, openai_validation_exception_handler)
    app.include_router(router)


def _add_forwarded_headers(headers: dict, request) -> None:
    """补 X-Forwarded-*：拆分后数据面在 main、网关/控制面在子进程，不补则上游看到的
    客户端 IP 恒为 127.0.0.1（请求日志/安全拦截/节点接入地址全失真）。"""
    client = request.client
    ip = getattr(client, "host", "") if client else ""
    if ip:
        prev = request.headers.get("x-forwarded-for", "")
        headers["X-Forwarded-For"] = f"{prev}, {ip}" if prev else ip
        headers.setdefault("X-Real-IP", ip)
    headers["X-Forwarded-Proto"] = request.url.scheme
    headers.setdefault("X-Forwarded-Host", request.headers.get("host", ""))


def register_forward_on(app, base_url: str) -> None:
    """拆分模式：main 不挂真实 /v1 路由（实现在独立网关进程），只挂转发路由。

    网关对每个端点**同时注册** ``/v1/x`` 与裸 ``/x``（见本模块各 @router.post("...")：
    /models、/chat/completions、/messages、/responses、/embeddings、/images/generations、
    /audio/speech、/token/count、/dashboard/billing/usage）。客户端 base_url 不带 /v1
    是项目刻意支持的形态，所以两条都要转发——否则裸路径落 SPA 兜底（POST → 405、
    GET → HTML）。

    为什么不做成本地 handler 内部转发：真实 handler 依赖账号/渠道内存态
    （providers_boot），main 进程拆分后不再初始化，本地跑必然错。转发必须
    流式透传（SSE 打字机），不能整段缓冲。
    """
    import aiohttp
    from fastapi import APIRouter, Request
    from fastapi.responses import Response, StreamingResponse
    from starlette.background import BackgroundTask

    fwd = APIRouter()
    # hop-by-hop 头不由转发方生成；content-encoding 必须剥——aiohttp 默认
    # auto_decompress 解压正文，但响应头仍留着 content-encoding: gzip，
    # 客户端会二次解压报错（指远端网关前置 nginx/CDN 时必现）。
    _SKIP_REQ_HEADERS = {"host", "content-length", "connection", "accept-encoding"}
    _SKIP_RESP_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}

    async def _proxy(request: Request, upstream_path: str):
        url = f"{base_url.rstrip('/')}{upstream_path}"
        if request.url.query:
            url += f"?{request.url.query}"
        headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in _SKIP_REQ_HEADERS
        }
        _add_forwarded_headers(headers, request)
        body = await request.body()
        # 每请求独立 session：转发面低频建连，简单可靠优先（与 _gateway_http_json 同策）。
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15)
        )
        try:
            resp = await session.request(request.method, url, headers=headers, data=body)
        except Exception:
            await session.close()
            raise
        # 用 raw_headers 保留重复键（多个 Set-Cookie 不能被 dict 折叠掉）。
        resp_headers = [
            (k, v) for k, v in resp.headers.items()
            if k.lower() not in _SKIP_RESP_HEADERS
        ]

        async def _release() -> None:
            resp.release()
            await session.close()

        content_type = resp.headers.get("content-type") or ""
        if "stream" in content_type or content_type.startswith("text/event-stream"):
            # SSE / 流式：逐块透传，连接在响应结束后由 background 关闭。
            return StreamingResponse(
                resp.content,
                status_code=resp.status,
                headers=resp_headers,
                background=BackgroundTask(_release),
            )
        data = await resp.read()
        await _release()
        return Response(data, status_code=resp.status, headers=resp_headers)

    _METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]

    # ① 带 /v1 前缀的全路径转发
    @fwd.api_route("/v1/{path:path}", methods=_METHODS, include_in_schema=False)
    async def _forward_v1(request: Request, path: str):  # noqa: ARG001
        return await _proxy(request, f"/v1/{path}")

    # ② 裸路由（逐条转发到网关同名路径，不用通配以免吞 admin 页面）
    for _p in ("models", "chat/completions", "messages", "responses", "embeddings",
               "images/generations", "audio/speech", "token/count",
               "tools/search", "tools/fetch",
               "dashboard/billing/usage"):
        async def _forward_bare(request: Request, _path: str = _p):
            return await _proxy(request, f"/{_path}")
        fwd.add_api_route(f"/{_p}", _forward_bare, methods=_METHODS, include_in_schema=False)

    app.include_router(fwd)


__all__ = ["router", "register_on", "register_forward_on"]
