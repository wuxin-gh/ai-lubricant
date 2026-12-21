"""lubricant 服务的 HTTP 网关模式测试。

验证三件事：
1. GatewayHttpLLMBridge 把请求打到 `{网关}/v1/chat/completions`，带正确的 Bearer
   头与 OpenAI body（模型/messages/stream/tools）；
2. 网关的 SSE 响应被 LLMBridge 的解析链还原成 LLMResponse（content/reasoning/
   tool_calls/finish_reason/usage）；
3. 给 /lubricant/run 传 spec.llm 时服务确实走 HTTP 桥，并以合法 NDJSON 帧收口。

网关用本地 aiohttp 假服务器，全程不出网。
"""
import asyncio
import json
import os
import sys

import httpx
from aiohttp import web

# 与 test_llm_bridge.py 同款：确保 worktree 根在 sys.path 上（agent_service_v2 可导入）。
_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent_service_v2.config import AgentConfig  # noqa: E402
from agent_service_v2.llm_bridge import (  # noqa: E402
    GatewayHttpLLMBridge,
    GatewayLLMBridge,
)
from agent_service_v2 import lubricant_service  # noqa: E402


_ENV_KEYS = (
    "LUBRICANT_GATEWAY_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_API_MODEL",
    "LUBRICANT_FAKE_LLM",
)


def _clear_llm_env(monkeypatch) -> None:
    """清掉开发机可能残留的 LLM 环境变量，保证用例只受自身输入影响。"""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class _FakeGateway:
    """本地 OpenAI 兼容假网关：记录请求，按配置回 SSE 或整段 JSON。"""

    def __init__(self):
        self.requests: list[dict] = []
        # dict → `data: <json>`；str → 原样（用于 [DONE]）。
        self.sse_events: list[dict | str] = []
        self.non_stream_payload: dict = {}
        self.status = 200

    def make_app(self) -> web.Application:
        async def chat(request: web.Request):
            body = await request.json()
            self.requests.append({
                "path": request.path,
                "auth": request.headers.get("Authorization", ""),
                "body": body,
            })
            if not body.get("stream"):
                return web.json_response(self.non_stream_payload, status=self.status)
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for event in self.sse_events:
                raw = event if isinstance(event, str) else json.dumps(event)
                await resp.write(f"data: {raw}\n\n".encode("utf-8"))
            await resp.write_eof()
            return resp

        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        return app


async def _serve(gateway: _FakeGateway) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(gateway.make_app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", runner


def test_gateway_http_bridge_hits_path_with_bearer_and_body(monkeypatch):
    """(a) 路径、Bearer 头、body 全对齐 OpenAI 网关契约。"""
    _clear_llm_env(monkeypatch)
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    gw = _FakeGateway()
    gw.non_stream_payload = {
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }

    async def scenario():
        base, runner = await _serve(gw)
        try:
            # 故意带 /v1 尾巴：归一化后不能拼出 /v1/v1/chat/completions。
            bridge = GatewayHttpLLMBridge(
                gateway_url=f"{base}/v1", api_key="sk-gw-1", model="m-x",
            )
            return await bridge.chat(
                [{"role": "user", "content": "hi"}], tools=tools,
            )
        finally:
            await runner.cleanup()

    resp = asyncio.run(scenario())

    assert resp.content == "ok"
    assert resp.usage == {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}
    assert len(gw.requests) == 1
    seen = gw.requests[0]
    assert seen["path"] == "/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-gw-1"
    assert seen["body"]["model"] == "m-x"
    assert seen["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert seen["body"]["stream"] is False
    assert seen["body"]["tools"] == tools


def test_gateway_http_bridge_parses_sse_stream(monkeypatch):
    """(b) SSE 增量被解析成 LLMResponse：正文/思考/工具调用/usage/收尾原因。"""
    _clear_llm_env(monkeypatch)
    gw = _FakeGateway()
    gw.sse_events = [
        {"choices": [{"delta": {"reasoning_content": "plan"}}]},
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": "c1", "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":'},
        }]}}]},
        {"choices": [{"delta": {"tool_calls": [{
            "index": 0, "function": {"arguments": '"x"}'},
        }]}}]},
        {"choices": [{"delta": {"content": "lo"}, "finish_reason": "tool_calls"}]},
        {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
        "[DONE]",
    ]

    async def scenario():
        base, runner = await _serve(gw)
        try:
            bridge = GatewayHttpLLMBridge(
                gateway_url=base, api_key="sk-gw-2", model="m-stream",
            )
            chunks = []
            async for chunk in bridge.stream_chat(
                [{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "lookup"}}],
            ):
                chunks.append(chunk)
            return chunks
        finally:
            await runner.cleanup()

    chunks = asyncio.run(scenario())

    assert "".join(c.content for c in chunks) == "Hello"
    assert "".join(c.reasoning for c in chunks) == "plan"
    # 思考不得混进正文（会污染回灌给上游的 assistant content）。
    assert "plan" not in "".join(c.content for c in chunks)
    tool_calls = [tc for c in chunks for tc in (c.tool_calls or [])]
    assert tool_calls
    last = tool_calls[-1]
    assert last["function"]["name"] == "lookup"
    assert json.loads(last["function"]["arguments"]) == {"q": "x"}
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["tool_calls"]
    usage = next((c.usage for c in chunks if c.usage), None)
    assert usage and usage["total_tokens"] == 5
    # 请求体是流式，且走的是同一个网关入口。
    assert gw.requests[0]["path"] == "/v1/chat/completions"
    assert gw.requests[0]["body"]["stream"] is True


def test_run_endpoint_uses_http_bridge_and_streams_valid_ndjson(monkeypatch, tmp_path):
    """(c) spec.llm 生效：服务经 HTTP 调网关，输出合法 NDJSON 至 result 帧。"""
    _clear_llm_env(monkeypatch)
    gw = _FakeGateway()
    # 单个正文增量。帧 mapper 已改为逐 delta 原文透传（不得 strip，见下方
    # test_run_endpoint_preserves_delta_whitespace 回归）；本用例仍用整段文本，
    # 断言不依赖分帧方式。
    gw.sse_events = [
        {"choices": [{"delta": {"content": "hello from gateway"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}},
        "[DONE]",
    ]

    async def scenario():
        base, runner = await _serve(gw)
        try:
            app = lubricant_service.create_app()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://lubricant.test",
            ) as client:
                spec = {
                    "runId": "run-http-1",
                    "threadId": "thread-http-1",
                    "prompt": "hi",
                    "model": "m-run",
                    "workspace": str(tmp_path),
                    "llm": {"baseUrl": base, "apiKey": "sk-run"},
                }
                async with client.stream("POST", "/lubricant/run", json=spec) as resp:
                    assert resp.status_code == 200
                    return [
                        line async for line in resp.aiter_lines() if line.strip()
                    ]
        finally:
            await runner.cleanup()

    lines = asyncio.run(scenario())
    frames = [json.loads(line) for line in lines]

    # 请求确实打到网关，凭据/模型/流式开关全部来自 spec.llm + spec.model。
    assert gw.requests, "lubricant 服务没有发出任何上游请求"
    upstream = gw.requests[0]
    assert upstream["path"] == "/v1/chat/completions"
    assert upstream["auth"] == "Bearer sk-run"
    assert upstream["body"]["model"] == "m-run"
    assert upstream["body"]["stream"] is True

    # 帧协议合法：每行一个 JSON；最后一行必须是 result。
    assert frames[-1]["type"] == "result"
    assert frames[-1]["stopReason"] == "completed"
    assert frames[-1]["finalText"] == "hello from gateway"
    messages = [
        f["item"]["text"] for f in frames
        if f.get("type") == "agent_event" and f["item"].get("type") == "agent_message"
    ]
    assert "".join(messages) == "hello from gateway"
    usage_frames = [f for f in frames if f.get("type") == "usage_update"]
    assert usage_frames and usage_frames[-1]["usage"]["total_tokens"] == 6


def test_run_endpoint_preserves_delta_whitespace(monkeypatch, tmp_path):
    """逐 token delta 的前导空格必须原样透传（2026-11-13 实锤回归）。

    上游按 token 下发（"The" / " user" / " is"），帧 mapper 曾对每个 delta
    做 strip() 再拼接，思考/正文英文词全部粘连（"Theuserisasking"）。
    这里多段增量拼回必须与整段文本逐字节一致。
    """
    _clear_llm_env(monkeypatch)
    gw = _FakeGateway()
    gw.sse_events = [
        {"choices": [{"delta": {"reasoning_content": "The"}}]},
        {"choices": [{"delta": {"reasoning_content": " user"}}]},
        {"choices": [{"delta": {"reasoning_content": " is asking"}}]},
        {"choices": [{"delta": {"content": "hello"}}]},
        {"choices": [{"delta": {"content": " from"}}]},
        {"choices": [{"delta": {"content": " gateway"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}},
        "[DONE]",
    ]

    async def scenario():
        base, runner = await _serve(gw)
        try:
            app = lubricant_service.create_app()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://lubricant.test",
            ) as client:
                spec = {
                    "runId": "run-ws-1",
                    "threadId": "thread-ws-1",
                    "prompt": "hi",
                    "model": "m-run",
                    "workspace": str(tmp_path),
                    "llm": {"baseUrl": base, "apiKey": "sk-run"},
                }
                async with client.stream("POST", "/lubricant/run", json=spec) as resp:
                    assert resp.status_code == 200
                    return [
                        json.loads(line) async for line in resp.aiter_lines() if line.strip()
                    ]
        finally:
            await runner.cleanup()

    frames = asyncio.run(scenario())

    reasoning = [
        f["item"]["text"] for f in frames
        if f.get("type") == "agent_event" and f["item"].get("type") == "reasoning"
    ]
    assert "".join(reasoning) == "The user is asking"
    messages = [
        f["item"]["text"] for f in frames
        if f.get("type") == "agent_event" and f["item"].get("type") == "agent_message"
    ]
    assert "".join(messages) == "hello from gateway"
    assert frames[-1]["type"] == "result"
    assert frames[-1]["finalText"] == "hello from gateway"


def test_run_endpoint_reports_missing_credentials(monkeypatch, tmp_path):
    """凭据全缺时给清晰错误，且流仍以 result 帧收口（节点不会看到"流意外结束"）。"""
    _clear_llm_env(monkeypatch)

    async def scenario():
        app = lubricant_service.create_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://lubricant.test",
        ) as client:
            spec = {
                "runId": "run-no-cred",
                "prompt": "hi",
                "workspace": str(tmp_path),
            }
            async with client.stream("POST", "/lubricant/run", json=spec) as resp:
                return [
                    json.loads(line) async for line in resp.aiter_lines() if line.strip()
                ]

    frames = asyncio.run(scenario())

    assert frames[0]["type"] == "error"
    message = frames[0]["message"]
    assert "LLM credentials" in message
    assert "LUBRICANT_GATEWAY_URL" in message
    assert "LLM_API_KEY" in message
    assert frames[-1]["type"] == "result"
    assert frames[-1]["stopReason"] == "failed"


def test_llm_settings_priority(monkeypatch):
    """凭据字段先请求后环境；模型优先 spec.model（其次 spec.llm.model、env）。"""
    monkeypatch.setenv("LUBRICANT_GATEWAY_URL", "http://env-gw:8001")
    monkeypatch.setenv("LLM_API_KEY", "sk-env")
    monkeypatch.setenv("LLM_MODEL", "m-env")

    spec = {
        "model": "m-spec",
        "llm": {"baseUrl": "http://req-gw", "apiKey": "sk-req", "model": "m-llm"},
    }
    assert lubricant_service._llm_settings(spec) == {
        "gateway_url": "http://req-gw",
        "api_key": "sk-req",
        "model": "m-spec",
    }
    # spec.model 缺省时才轮到 spec.llm.model。
    assert lubricant_service._llm_settings(
        {"llm": {"model": "m-llm-only"}}
    )["model"] == "m-llm-only"
    # 请求体没有 llm 时整体回落环境变量。
    assert lubricant_service._llm_settings({}) == {
        "gateway_url": "http://env-gw:8001",
        "api_key": "sk-env",
        "model": "m-env",
    }


def test_build_llm_selects_http_when_gateway_configured(monkeypatch):
    """有网关地址 → HTTP 桥；地址归一后端点拼装正确。"""
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LUBRICANT_GATEWAY_URL", "http://env-gw:8001/v1/")
    monkeypatch.setenv("LLM_API_KEY", "sk-env")
    monkeypatch.setenv("LLM_MODEL", "m-env")

    bridge = lubricant_service._build_llm(
        AgentConfig(), lubricant_service._llm_settings({}),
    )
    assert isinstance(bridge, GatewayHttpLLMBridge)
    assert bridge._endpoint() == "http://env-gw:8001/v1/chat/completions"
    assert bridge._headers()["Authorization"] == "Bearer sk-env"


def test_build_llm_keeps_in_process_when_gateway_url_absent(monkeypatch):
    """无网关地址 → 原进程内 dispatch 桥，现网主服务内行为不变。"""
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("LLM_API_KEY", "sk-env")
    monkeypatch.setenv("LLM_MODEL", "m-env")

    bridge = lubricant_service._build_llm(
        AgentConfig(), lubricant_service._llm_settings({}),
    )
    assert isinstance(bridge, GatewayLLMBridge)
    assert not isinstance(bridge, GatewayHttpLLMBridge)
    assert bridge.api_key == "sk-env"
    assert bridge.model == "m-env"


def test_gateway_url_normalization_accepts_variants():
    from agent_service_v2.llm_bridge import normalize_gateway_base_url

    assert normalize_gateway_base_url("http://h:8001") == "http://h:8001"
    assert normalize_gateway_base_url("http://h:8001/") == "http://h:8001"
    assert normalize_gateway_base_url("http://h:8001/v1") == "http://h:8001"
    assert normalize_gateway_base_url("http://h:8001/v1/") == "http://h:8001"
    assert (
        normalize_gateway_base_url("http://h:8001/v1/chat/completions")
        == "http://h:8001"
    )
    # 反代挂载的自定义前缀要保留。
    assert normalize_gateway_base_url("http://h:8001/api/v1") == "http://h:8001/api"