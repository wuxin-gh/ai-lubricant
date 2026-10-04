"""测试平台对话后端 — dsh 驱动 + SSE（plans/10-dsh-integration.md §五 待做 3）。

路由（挂进 ``surface/api.py`` 的 ``router`` 前缀 ``/api/v1/testing`` 下）：

* ``POST /api/v1/testing/chat/send`` — 一轮对话，SSE 流式回事件
* ``GET  /api/v1/testing/chat/health`` — dsh 运行时探活（SDK 是否装好）

鉴权口径照 ``agent/api.py``：C 端用户走 session cookie、管理员走 Bearer，
两者皆无 → 401。密钥解析走平台 ``api_key_id``（前端**不碰明文 key**）。

SSE 形态与平台 ``/v1/chat/completions`` 兼容——每行 ``data: <json>``：
* 事件（``{"type": "assistant/message"|"tool/..."|"turn/end"|"session/status"}``）
  来自 dsh 的 ``on_notification``（经 ``notification_to_event`` 归一）；
* 终态 ``{"type": "done", "data": {"session_id", "final_response", ...}}``；
* ``{"type": "error", "data": {"error": ...}}``；
* ``data: [DONE]`` 收尾。
"""
from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .. import agent_runtime
from ..agent_runtime import DshRuntimeError

logger = logging.getLogger(__name__)

#: 子路由：相对前缀 ``/chat``，由 :mod:`surface.api` 的 ``router``（前缀
#: ``/api/v1/testing``）include —— 最终挂在 ``/api/v1/testing/chat/*``。
router = APIRouter(prefix="/chat", tags=["testing-chat"])

# ── 鉴权（照 agent/api.py：用户 session cookie / 管理员 Bearer）─────────
async def _resolve_caller(authorization: Optional[str]) -> str:
    """返回 user_id（C 端）或 None（管理员）；皆无 → 401。"""
    try:
        from admin import _current_user_cookie, _get_admin_session
        from user_platform.session import USER_SESSION_COOKIE, session_store

        cookie = _current_user_cookie.get(None)
        if cookie:
            data = await session_store.get(USER_SESSION_COOKIE, cookie)
            if data and data.uid:
                return data.uid
        if authorization and authorization.startswith("Bearer "):
            import time as _time

            admin = await _get_admin_session(authorization[7:].strip())
            if admin is not None and _time.time() - admin.get("ts", 0) < 3600:
                return ""  # admin = 空 user_id（平台级，看全平台 Key）
    except Exception:  # noqa: BLE001 — 鉴权路径不吞异常但也不误伤
        logger.debug("[testing-chat] caller resolve failed", exc_info=True)
    raise HTTPException(status_code=401, detail="未登录")


async def _resolve_api_key(api_key_id: int, caller: str) -> tuple[str, str]:
    """api_key_id → (明文 key, key 名)。用户只看得到自己的（+分组根 Key）。

    平台管理员（caller=""）放宽到全平台任意 key。解析逻辑复用 agent 的
    ``_resolve_caller_api_key``（同一份 user-platform session 语义）。
    """
    try:
        from agent.api import _resolve_caller_api_key

        row = await _resolve_caller_api_key(api_key_id, caller or None)
    except ImportError:
        from db import PostgresClient

        row = await PostgresClient.get_api_key_by_id(api_key_id)
    if not row:
        raise HTTPException(status_code=403, detail="无权使用该 API Key 或 Key 不存在")
    return str(row.get("key") or ""), str(row.get("name") or "")


# ── 请求体 ────────────────────────────────────────────────────────────────
class ChatSendRequest(BaseModel):
    api_key_id: int = Field(..., description="平台 API Key id（前端不碰明文 key）")
    model: Optional[str] = Field(None, description="推理模型；缺省 agent_runtime.DEFAULT_MODEL")
    messages: list[dict[str, Any]] = Field(
        default_factory=list,
        description="对话历史（可空；dsh 用 session_id 维持跨轮上下文）",
    )
    message: Optional[str] = Field(None, description="本轮用户消息（与 messages 二选一）")
    session_id: Optional[str] = Field(
        None,
        description="dsh session id；空则后端起新 session 并在 done 事件里回传",
    )
    project_id: Optional[str] = Field(
        None,
        description="当前测试项目 UUID —— 给 dsh 做上下文，工具调用时它就是 project_id",
    )
    stream: bool = Field(True, description="恒 true（SSE）；false 保留但同样走 SSE 形态")


def _build_prompt(
    messages: list[dict[str, Any]],
    message: Optional[str],
    *,
    project_id: Optional[str] = None,
) -> str:
    """把 OpenAI 形态的历史 + 当前消息压成一段 prompt。

    dsh 用 session_id 记上下文，历史消息主要用于跨 session 的首轮 warm-up
    （首轮时带上最近若干轮）。不做角色 token 拼接 —— dsh 自己处理 system。

    ``project_id`` 前置成一行上下文：能力面的写类方法几乎都收 project_id，
    dsh 拿着它才能把工具调对目标项目。
    """
    parts: list[str] = []
    if project_id:
        parts.append(f"[上下文] 当前测试项目 project_id={project_id}（调用测试平台工具时用这个值）")
    for msg in messages[-6:]:
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, str) and content:
            parts.append(f"[{role}] {content}")
    if message:
        parts.append(message)
    return "\n".join(parts).strip()


@router.post("/send")
async def chat_send(request: ChatSendRequest, authorization: Optional[str] = Header(None)):
    """一轮对话：dsh 驱动 + on_notification → SSE 流。"""
    caller = await _resolve_caller(authorization)
    api_key, _key_name = await _resolve_api_key(request.api_key_id, caller)

    prompt = _build_prompt(request.messages, request.message, project_id=request.project_id)
    if not prompt:
        raise HTTPException(status_code=422, detail="message 或 messages 不能为空")

    config = agent_runtime.build_config(api_key=api_key, model=request.model)

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for event in agent_runtime.stream_chat(
                prompt=prompt,
                config=config,
                session_id=request.session_id,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
            yield "data: [DONE]\n\n"
        except DshRuntimeError as exc:
            err = {"type": "error", "data": {"error": str(exc)}}
            yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as exc:  # noqa: BLE001 — SSE 兜底，不 500 掉整条流
            logger.exception("[testing-chat] stream failed")
            err = {"type": "error", "data": {"error": f"{type(exc).__name__}: {exc}"}}
            yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

    headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)


@router.get("/health")
async def chat_health() -> dict[str, Any]:
    """探活：SDK 是否装好 + MCP patch 可否生成（不真起 dsh 子进程）。"""
    try:
        import deepseek_harness  # noqa: F401

        sdk_ok, sdk_err = True, None
    except Exception as exc:  # noqa: BLE001
        sdk_ok, sdk_err = False, f"{type(exc).__name__}: {exc}"
    return {
        "sdk_installed": sdk_ok,
        "sdk_error": sdk_err,
        "default_model": agent_runtime.DEFAULT_MODEL,
        "base_url": agent_runtime.DEFAULT_BASE_URL,
        "mcp_url": agent_runtime.DEFAULT_MCP_URL,
        "mcp_endpoint": "/api/v1/testing/mcp (POST JSON-RPC)",
        "dsh_home": agent_runtime.DEFAULT_DSH_HOME,
        "profile": agent_runtime.DEFAULT_PROFILE,
    }


__all__ = ["router", "chat_send", "chat_health"]
