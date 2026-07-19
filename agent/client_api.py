"""Token-scoped agent endpoints for the cdp-bridge webpage chat panel.

These endpoints are called only by mcp_runtime (via X-Internal-Token), not by browsers.
The MCP/CDP identity is injected by the authenticated runtime connection; chat frames
never carry credentials. Endpoints enforce:
- user exists / enabled / chat_enabled
- requested agent is bound to that user (agents.mcp_user_id)
- client/session identity is coherent and conversations remain page-owned

Conversation system_prompt is injected with cdp context (client, tab, url) so the
agent knows which browser session it is operating.
"""
from __future__ import annotations

import asyncio
import json
import os
import traceback
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent.api import _build_tool_registry, _CONV_TASKS, _stream_headers
from agent.config import AgentConfig


router = APIRouter(prefix="/agent/client", tags=["agent-client"])


def _require_internal(authorization: str | None, internal_token: str | None) -> None:
    expected = os.environ.get("AGENT_INTERNAL_TOKEN", "")
    if not expected or not internal_token or internal_token != expected:
        raise HTTPException(status_code=401, detail="invalid internal token")


async def _require_chat_user(user_id: str | int | None) -> dict:
    import mcp_plugin_store

    try:
        parsed_user_id = int(user_id) if user_id is not None else None
    except (TypeError, ValueError):
        parsed_user_id = None
    if parsed_user_id is None:
        raise HTTPException(status_code=401, detail="missing cdp user identity")
    user = await mcp_plugin_store.get_mcp_user(parsed_user_id, mask_token=False)
    if not user or not user.get("enabled"):
        raise HTTPException(status_code=401, detail="invalid cdp user identity")
    if not user.get("chat_enabled"):
        raise HTTPException(status_code=403, detail="chat is disabled for this client")
    return user


async def _require_bound_agent(user_id: int, agent_id: int) -> dict:
    from db import PostgresClient

    agent = await PostgresClient.get_agent(agent_id)
    if not agent or not agent.get("enabled"):
        raise HTTPException(status_code=404, detail="agent not found")
    if agent.get("mcp_user_id") != user_id:
        raise HTTPException(status_code=403, detail="agent is not bound to this client")
    return agent


def _build_cdp_system_prompt(agent: dict, *, client_alias: str, session_key: str, url: str, title: str) -> str:
    base = (agent.get("system_prompt") or "").strip()
    cdp = (
        "你正通过 cdp-bridge 插件操作用户浏览器。"
        f"当前客户端={client_alias or 'unknown'}；"
        f"会话 key={session_key or 'unknown'} "
        f"打开的页面 url={url or 'unknown'} title={title or ''}。"
        "请使用 browser_* 工具操作该浏览器会话；优先操作当前标签页，不要切换到其它用户的会话。"
    )
    return f"{base}\n\n{cdp}".strip() if base else cdp


class ClientSendMessageRequest(BaseModel):
    agent_id: int
    content: str = Field(..., min_length=1)
    tab_id: int | str | None = None
    url: str = ""
    title: str = ""
    conversation_id: str = ""
    max_turns: int | None = Field(default=None, ge=1)


@router.get("/agents")
async def client_list_agents(
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
    x_cdp_user_id: str | None = Header(None, alias="X-Cdp-User-Id"),
    authorization: str | None = Header(None),
) -> dict:
    _require_internal(authorization, x_internal_token)
    user = await _require_chat_user(x_cdp_user_id)
    import mcp_plugin_store

    agents = await mcp_plugin_store.list_agents_for_mcp_user(int(user["id"]))
    return {"agents": agents, "user": {"id": user["id"], "name": user.get("name")}}


@router.post("/messages")
async def client_send_message(
    request: ClientSendMessageRequest,
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
    x_cdp_user_id: str | None = Header(None, alias="X-Cdp-User-Id"),
    x_cdp_client_id: str | None = Header(None, alias="X-Cdp-Client-Id"),
    x_cdp_client_alias: str | None = Header(None, alias="X-Cdp-Client-Alias"),
    x_cdp_session_key: str | None = Header(None, alias="X-Cdp-Session-Key"),
    authorization: str | None = Header(None),
):
    """Create (or continue) a conversation and stream agent events as SSE.

    Each event is `data: <json>\\n\\n`. The first event may be
    `{"type":"conversation","conversation_id":...}` so the extension can
    keep the conversation for subsequent turns / abort.
    """
    from db import PostgresClient

    _require_internal(authorization, x_internal_token)
    user = await _require_chat_user(x_cdp_user_id)
    client_id = (x_cdp_client_id or "").strip()
    client_alias = (x_cdp_client_alias or "").strip()
    session_key = (x_cdp_session_key or "").strip()
    if not client_id or not session_key or not session_key.startswith(f"{client_id}:"):
        raise HTTPException(status_code=403, detail="invalid cdp client/session identity")
    agent = await _require_bound_agent(int(user["id"]), int(request.agent_id))

    system_prompt = _build_cdp_system_prompt(
        agent,
        client_alias=client_alias or client_id,
        session_key=session_key,
        url=request.url,
        title=request.title,
    )

    conv_id = (request.conversation_id or "").strip()
    if conv_id:
        conv = await PostgresClient.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="conversation not found")
        if conv.get("agent_id") != request.agent_id:
            raise HTTPException(status_code=403, detail="conversation agent mismatch")
        ownership = conv.get("chat_settings") or {}
        if isinstance(ownership, str):
            try:
                ownership = json.loads(ownership)
            except (TypeError, ValueError, json.JSONDecodeError):
                ownership = {}
        if (
            ownership.get("cdp_user_id") != int(user["id"])
            or ownership.get("cdp_client_id") != client_id
            or ownership.get("cdp_session_key") != session_key
        ):
            raise HTTPException(status_code=403, detail="conversation does not belong to this page")
        # 每轮刷新 system_prompt，使当前 URL 保持最新。
        await PostgresClient.update_conversation(conv_id, system_prompt=system_prompt)
    else:
        conv = await PostgresClient.create_conversation(
            title=f"CDP:{request.title or request.url or '网页对话'}"[:60],
            system_prompt=system_prompt,
            model=agent.get("model") or "",
            agent_id=request.agent_id,
            chat_settings={
                "cdp_user_id": int(user["id"]),
                "cdp_client_id": client_id,
                "cdp_client_alias": client_alias or client_id,
                "cdp_session_key": session_key,
            },
        )
        conv_id = conv["id"]

    existing = _CONV_TASKS.get(conv_id)
    if existing and not existing.done():
        raise HTTPException(status_code=409, detail="a task is already running for this conversation")

    # 每轮把当前页面上下文前置进用户消息，保证 URL 实时。
    page_prefix = f"[当前页面] tab={request.tab_id} url={request.url} title={request.title}\n\n"
    user_content = page_prefix + request.content

    user_msg = await PostgresClient.add_message(conv_id, "user", user_content)
    assistant_msg = await PostgresClient.add_message(conv_id, "assistant", "", status="streaming")
    assistant_msg_id = assistant_msg["id"]
    await PostgresClient.touch_conversation(conv_id)

    queue: asyncio.Queue = asyncio.Queue()
    collected_tool_calls: list[dict[str, Any]] = []
    collected_tool_results: list[Any] = []

    # 先把 conversation_id 发给扩展，便于后续 abort / 多轮。
    await queue.put({"type": "conversation", "conversation_id": conv_id})

    async def on_event(event: dict):
        etype = event.get("type")
        if etype == "tool_call":
            collected_tool_calls.append({
                "name": event.get("name"),
                "args": event.get("args"),
                "status": "running",
            })
        elif etype == "tool_result":
            idx = event.get("index")
            result = event.get("data")
            if isinstance(idx, int):
                while len(collected_tool_results) <= idx:
                    collected_tool_results.append(None)
                collected_tool_results[idx] = result
                if 0 <= idx < len(collected_tool_calls):
                    collected_tool_calls[idx]["status"] = "done"
            else:
                collected_tool_results.append(result)
        await queue.put(event)

    async def run_agent():
        try:
            from agent.agent_main import GenericAgent
            from agent.agent_loop import agent_runner_loop, BaseHandler as _BH

            config = AgentConfig()
            agent_system_prompt = agent.get("system_prompt") or ""
            if agent.get("api_key"):
                config.api_key = agent["api_key"]
            if agent.get("model"):
                config.model = agent["model"]
            if agent.get("llm_config_id"):
                config.llm_config_id = agent["llm_config_id"]
            if agent.get("max_turns"):
                config.max_turns = agent["max_turns"]
            config.thinking_enabled = bool(agent.get("thinking_enabled", False))
            config.reasoning_effort = agent.get("reasoning_effort") or ""
            config.mcp_user_id = agent.get("mcp_user_id")

            effective_system_prompt = system_prompt or agent_system_prompt or ""

            history = await PostgresClient.get_messages(conv_id)
            initial_messages: list[dict] = []
            if effective_system_prompt:
                initial_messages.append({"role": "system", "content": effective_system_prompt})
            for msg in history:
                if msg["id"] == assistant_msg_id:
                    continue
                entry: dict[str, Any] = {"role": msg["role"], "content": msg.get("content", "")}
                if msg.get("tool_calls"):
                    entry["tool_calls"] = msg["tool_calls"]
                if msg.get("tool_results"):
                    entry["tool_results"] = msg["tool_results"]
                initial_messages.append(entry)

            ga = GenericAgent(config, agent_id=request.agent_id, tools=_build_tool_registry())
            ga.set_event_sink(on_event)
            llm = await ga._ensure_llm()
            tools = await ga._ensure_tools()
            handler = _BH(tools_registry=tools, max_turns=request.max_turns or config.max_turns)

            final_content = ""
            async for item in agent_runner_loop(
                llm,
                system_prompt=effective_system_prompt,
                user_input=user_content,
                handler=handler,
                tools_schema=tools.get_schema(),
                max_turns=request.max_turns or config.max_turns,
                on_event=on_event,
                initial_messages=initial_messages if initial_messages else None,
            ):
                final_content = item.get("data", final_content)

            await PostgresClient.update_message(
                assistant_msg_id,
                content=final_content,
                tool_calls=collected_tool_calls or None,
                tool_results=collected_tool_results or None,
                status="done",
            )
            await queue.put({"type": "end"})
        except asyncio.CancelledError:
            await PostgresClient.update_message(assistant_msg_id, status="error", error="已中止")
            await queue.put({"type": "end"})
        except Exception as e:
            error_text = "".join(traceback.format_exception_only(type(e), e)).strip()
            await PostgresClient.update_message(assistant_msg_id, status="error", error=error_text)
            await queue.put({"type": "error", "message": error_text})
            await queue.put({"type": "end"})

    task = asyncio.create_task(run_agent())
    _CONV_TASKS[conv_id] = task

    async def event_generator():
        try:
            while True:
                event = await queue.get()
                if event.get("type") == "end":
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            _CONV_TASKS.pop(conv_id, None)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=_stream_headers())


@router.post("/conversations/{conv_id}/abort")
async def client_abort_conversation(
    conv_id: str,
    x_internal_token: str | None = Header(None, alias="X-Internal-Token"),
    x_cdp_user_id: str | None = Header(None, alias="X-Cdp-User-Id"),
    x_cdp_client_id: str | None = Header(None, alias="X-Cdp-Client-Id"),
    x_cdp_session_key: str | None = Header(None, alias="X-Cdp-Session-Key"),
    authorization: str | None = Header(None),
) -> dict:
    from db import PostgresClient

    _require_internal(authorization, x_internal_token)
    user = await _require_chat_user(x_cdp_user_id)
    conv = await PostgresClient.get_conversation(conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="conversation not found")
    ownership = conv.get("chat_settings") or {}
    if isinstance(ownership, str):
        try:
            ownership = json.loads(ownership)
        except (TypeError, ValueError, json.JSONDecodeError):
            ownership = {}
    if (
        ownership.get("cdp_user_id") != int(user["id"])
        or ownership.get("cdp_client_id") != (x_cdp_client_id or "").strip()
        or ownership.get("cdp_session_key") != (x_cdp_session_key or "").strip()
    ):
        raise HTTPException(status_code=403, detail="conversation does not belong to this page")
    task = _CONV_TASKS.get(conv_id)
    if task and not task.done():
        task.cancel()
        return {"aborted": True}
    return {"aborted": False, "detail": "no running task"}
