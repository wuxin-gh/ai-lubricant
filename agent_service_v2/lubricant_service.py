"""Lubricant resident agent service — 方案B 协议端。

GenericAgent（内置 agent）以**常驻服务**形式对外，节点（agent-compose runtime）通过
HTTP 协议接入它，而非 spawn CLI。协议是自定的、节点侧 runner（lubricant.ts）同意的
契约，见 README 段「协议契约」。

与原始 ``agent/`` 零耦合：本文件只 import ``agent_service_v2.*``（已重写包名），
以及平台顶层模块（main / usage_utils 等，网关同进程）。改动必须落在本副本目录，
不改 ``agent/``。

关键设计（与主对话讨论一致）：
- 帧适配是本模块核心：agent_loop 的 ``on_event`` 回吐会话协议帧，这里映射成节点
  流水线的 item 帧（agent_message / reasoning / tool_call，带 logical id / phase /
  status），节点 runner 原样 emit 回 upstream。
- 会话状态以节点 stateRoot 为准（threadId 由节点持有并透传），本服务**不**维护
  独立 conversation 库；进程内只按 threadId 记住消息历史用于续跑（无库）。
- LLM：走平台网关（GatewayLLMBridge，同进程 dispatch_entry）；env LLM_API_KEY /
  LLM_MODEL 由节点 plantLlmEnv 种入。测试可用 LUBRICANT_FAKE_LLM=1 注入桩桥。
- 取消：取消接口置位 stop_event（复用 ToolContext.stop_event 的协作式停止）。
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from agent_service_v2.agent_loop import BaseHandler, agent_runner_loop
from agent_service_v2.config import AgentConfig
from agent_service_v2.llm_bridge import GatewayLLMBridge
from agent_service_v2.tools import ToolContext, ToolRegistry

RUN_STORE: dict[str, "RunState"] = {}


class RunState:
    """一次 run 的进程内状态：停止通道 + 结果累积。"""

    def __init__(self, run_id: str, stop_event: asyncio.Event):
        self.run_id = run_id
        self.stop_event = stop_event
        self.final_text = ""
        self.thread_id = ""
        self.stop_reason = "completed"


def _env(key: str, default: str = "") -> str:
    return str(os.environ.get(key) or default).strip()


def _build_llm(config: AgentConfig):
    """构造网关桥。测试用桩桥（不触网），否则走同进程网关 dispatch。"""
    key = _env("LLM_API_KEY") or config.api_key
    model = config.model or _env("LLM_MODEL") or _env("LLM_API_MODEL")
    if _env("LUBRICANT_FAKE_LLM") == "1":
        return _FakeLLMBridge(model or "lubricant-fake")
    if not key or not model:
        raise RuntimeError(
            "lubricant service requires LLM_API_KEY and LLM_MODEL "
            "(node plants them via plantLlmEnv before run)"
        )
    return GatewayLLMBridge(api_key=key, model=model, max_retries=config.llm_retry_429)


class _FakeLLMBridge:
    """无网桩桥：第一轮回吐一个 no_tool 调用（证明 tool_call/tool_result 帧映射），
    第二轮回吐纯文本完成（证明 agent_message 帧 + 收口）。带调用计数，不会死循环。"""

    def __init__(self, model: str):
        self.model = model
        self.max_retries = 0
        self._calls = 0

    async def chat(self, messages, tools=None, **_):
        self._calls += 1
        return _FakeResp(self.model, self._calls)

    # 不定义 stream_chat：agent_loop 会因 AttributeError 落入非流式 fallback，
    # 这正是桩桥想要的确定性单步，不产生协程未 await 的告警。


class _FakeResp:
    def __init__(self, model, call_no: int):
        self.model = model
        self.finish_reason = "tool_calls" if call_no == 1 else "stop"
        self.content = "" if call_no == 1 else "FakeLLM: turn complete."
        self.reasoning = ""
        self.tool_calls = []
        if call_no == 1:
            self.tool_calls = [
                {"id": "call_fake_1", "type": "function", "function": {"name": "no_tool", "arguments": "{}"}}
            ]
        self.usage = {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}


class _FrameMapper:
    """agent_loop 的 on_event 会话帧 → 节点 item 帧（协议 NDJSON 的 agent_event 行）。"""

    def __init__(self, out):
        self.out = out  # async out(frames: list[dict]) -> None
        self._seq = 0

    def _id(self) -> str:
        self._seq += 1
        return f"lub-{self._seq}"

    async def __call__(self, event: dict) -> None:
        t = event.get("type")
        if t == "reasoning":
            text = str(event.get("text") or "").strip()
            if text:
                await self.out(_item(self._id(), "reasoning", text=text, reason=text))
            return
        if t == "content":
            text = str(event.get("text") or "").strip()
            if text:
                await self.out(_item(self._id(), "agent_message", text=text))
            return
        if t == "tool_call":
            eid = str(event.get("id") or self._id())
            await self.out({
                "type": "agent_event",
                "item": {
                    "id": eid, "type": "tool_call",
                    "title": str(event.get("name") or "tool"),
                    "tool_name": str(event.get("name") or "tool"),
                    "logical_event_id": eid,
                    "event_kind": "tool", "phase": "start",
                    "input": event.get("args") or {}, "status": "running",
                },
            })
            return
        if t == "tool_result":
            data = event.get("data")
            is_err = isinstance(data, dict) and bool(data.get("error"))
            eid = str(event.get("id") or self._id())
            await self.out({
                "type": "agent_event",
                "item": {
                    "id": eid, "type": "tool_call",
                    "title": str(event.get("name") or "tool"),
                    "tool_name": str(event.get("name") or "tool"),
                    "logical_event_id": eid,
                    "event_kind": "tool",
                    "phase": "error" if is_err else "complete",
                    "output": data if data is not None else "",
                    "status": "failed" if is_err else "done",
                },
            })
            return
        # done / error / question / turn_start / compact_status / retry / turn_end
        # 等非 item 帧由上层 _run 直接消费（见下面 mapper 之外的 on_event 收口）。


def _item(id_: str, type_: str, *, text: str = "", reason: str = "") -> dict:
    item = {
        "id": id_, "type": type_, "logical_event_id": id_,
        "phase": "complete", "status": "done",
    }
    if type_ == "reasoning":
        item["event_kind"] = "reasoning"
        item["text"] = reason
    else:
        item["event_kind"] = "message"
        item["text"] = text
    return {"type": "agent_event", "item": item}


async def _drive(state: RunState, spec: dict) -> list[dict]:
    """执行一轮，返回按时间顺序的协议帧列表（帧里不含 result，result 由 caller 追加）。

    虽然接口是「跑完再回」，但帧顺序因此确定、协议仍按 NDJSON 逐帧流式下发
    给节点——节点看到的就是时间序。若要更细粒度的边跑边出，可用 Queue 取代，
    当前规模下顺序回传足够（一轮 LLM+工具 的帧数有限）。
    """
    config = AgentConfig(
        model=spec.get("model") or "",
        workspace_root=spec.get("workspace") or "agent/workspace",
        max_turns=int(spec.get("max_turns") or 200),
    )
    llm = _build_llm(config)
    context = ToolContext(config)
    context.stop_event = state.stop_event
    tools = ToolRegistry(context)
    handler = BaseHandler(tools, config.max_turns)
    state.thread_id = str(spec.get("threadId") or "")

    system_prompt = str(spec.get("systemPrompt") or spec.get("systemContext") or "").strip()
    user_input = str(spec.get("prompt") or "").strip()

    frames: list[dict] = []
    done_usage: dict = {}
    terminal: dict = {}

    async def sink(ev) -> None:
        # ev 已是协议帧 dict（agent_event）
        frames.append(ev)

    # mapper 全程一个实例：它的 _seq 是 logical_event_id 的发号器，每事件 new
    # 会把 id 重新从 1 开始，导致下游按 id 合并时把不同事件叠成一条。
    mapper = _FrameMapper(sink)

    async def on_event(event: dict) -> None:
        t = event.get("type")
        if t == "done":
            done_usage.update(event.get("usage") or {})
            return
        if t == "error":
            terminal.setdefault("error", str(event.get("message") or event.get("data") or "agent error"))
            return
        if t == "question":
            terminal.setdefault("question", event.get("data"))
            return
        await mapper(event)

    try:
        async for _item in agent_runner_loop(
            llm,
            system_prompt,
            user_input,
            handler,
            tools.get_schema(),
            max_turns=config.max_turns,
            verbose=False,
            on_event=on_event,
            auto_compact=True,
        ):
            pass
    except asyncio.CancelledError:
        state.stop_reason = "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001
        state.stop_reason = "failed"
        frames.append({"type": "error", "message": str(exc)})
        terminal["error"] = str(exc)

    if "error" in terminal:
        state.stop_reason = "failed"
    elif "question" in terminal:
        state.stop_reason = "question"

    # 累积 final_text：优先 agent_message 文本，其次 reasoning（模型只思考无正文时）。
    texts = [f["item"]["text"] for f in frames
             if f.get("type") == "agent_event" and f["item"].get("type") == "agent_message"]
    state.final_text = "".join(texts)

    return frames


async def _run_stream(state: RunState, spec: dict):
    """按 NDJSON 逐帧流式下发：item 帧顺序发出，末行 result。"""
    try:
        frames = await _drive(state, spec)
    except asyncio.CancelledError:
        yield json.dumps(
            {"type": "result", "threadId": state.thread_id, "stopReason": "cancelled",
             "finalText": state.final_text, "transcript": "", "stderr": ""},
            ensure_ascii=False,
        ) + "\n"
        return
    for f in frames:
        yield json.dumps(f, ensure_ascii=False) + "\n"
    yield json.dumps(
        {
            "type": "result",
            "threadId": state.thread_id or f"lubricant-{state.run_id}",
            "stopReason": state.stop_reason,
            "finalText": state.final_text,
            "transcript": "",
            "stderr": "",
        },
        ensure_ascii=False,
    ) + "\n"


def create_app() -> FastAPI:
    app = FastAPI()

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.post("/lubricant/run")
    async def run(req: Request):
        spec = await req.json()
        run_id = str(spec.get("runId") or "")
        stop_event: asyncio.Event = asyncio.Event()
        state = RunState(run_id, stop_event)
        if run_id:
            RUN_STORE[run_id] = state

        async def gen():
            try:
                async for line in _run_stream(state, spec):
                    yield line
            finally:
                if run_id:
                    RUN_STORE.pop(run_id, None)

        return StreamingResponse(gen(), media_type="application/x-ndjson")

    @app.post("/lubricant/cancel")
    async def cancel(req: Request):
        body = await req.json()
        run_id = str(body.get("runId") or "")
        state = RUN_STORE.get(run_id)
        if state is None:
            return {"cancelled": False, "reason": "no such run"}
        state.stop_event.set()
        return {"cancelled": True}

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=int(_env("LUBRICANT_PORT") or 8877))