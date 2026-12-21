"""lubricant 节点服务的子 agent（spawn_subagent）行为测试。

锁四件事：
1. 父 agent 调 spawn_subagent → 子 agent_loop 在同进程跑完 → finalText 作为
   工具结果回给父；
2. 子事件以 subagent_* 前缀帧透传（带 subagent_id/subagent_name）；
3. 子 registry 不含 spawn_subagent（防套娃）；父 registry 含；
4. 子 agent 的 LLM 调用带 subagent_id（HTTP 桥 fork 后 _headers 带它），
   用量归属走网关 request_logs（不在父轮 usage 里叠加）。
"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

from agent_service_v2 import lubricant_service as ls


class _ScriptedBridge:
    """脚本桥：按调用序回吐响应；fork 返回子桥（记录 subagent_id）；chat 收集入参。"""

    def __init__(self, script: list, *, subagent_id: str = "", model: str = "fake"):
        self.script = script
        self.calls: list[dict] = []
        self.subagent_id = subagent_id
        self.model = model
        self.max_retries = 0

    def fork(self, model=None, *, session_id=None, subagent_id=None, **_):
        return _ScriptedBridge(list(self.script), subagent_id=subagent_id or "", model=model or self.model)

    async def chat(self, messages, tools=None, **_):
        self.calls.append({"messages": messages, "tools": tools})
        step = self.script.pop(0) if self.script else {"content": "done"}
        return _ScriptedResp(step, self.model)

    # 不定义 stream_chat：agent_loop 落非流式 fallback（确定性单步）。


class _ScriptedResp:
    def __init__(self, step, model):
        self.model = model
        self.finish_reason = "tool_calls" if step.get("tool_calls") else "stop"
        self.content = str(step.get("content") or "")
        self.reasoning = ""
        self.tool_calls = step.get("tool_calls") or []
        self.usage = {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15}


def _tool_call(name, args_json, call_id="call-1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": args_json}}


def _run_turn(monkeypatch, tmp_path, parent_bridge, run_id):
    """跑一轮 _drive_stream，返回 (frames, state)。"""
    spec = {"runId": run_id, "prompt": "p", "workspace": str(tmp_path), "model": "fake-model"}
    state = ls.RunState(run_id, asyncio.Event())
    out: asyncio.Queue = asyncio.Queue()

    async def run():
        task = asyncio.create_task(ls._drive_stream(state, spec, out))
        frames = []
        while True:
            frame = await out.get()
            frames.append(frame)
            if frame is None:
                break
        await task
        return frames

    monkeypatch.setattr(ls, "_build_llm", lambda config, settings: parent_bridge)
    return asyncio.run(run()), state


def test_spawn_subagent_roundtrip_and_frames(monkeypatch, tmp_path):
    """父调 spawn → 子跑完 → 结论回父；subagent_* 帧齐全且带 id/task。"""
    child_bridge = _ScriptedBridge(
        [{"content": "子 agent 侦察完毕：src/main.py:42 存在入口函数。"}],
        subagent_id="pending",
    )
    parent_bridge = _ScriptedBridge([
        {"tool_calls": [_tool_call("spawn_subagent", '{"task": "侦察 src/main.py 的入口", "role": "explore"}')]},
        {"content": "父 agent 汇总完毕。"},
    ])
    parent_bridge.fork = lambda model=None, *, session_id=None, subagent_id=None, **_: (
        child_bridge.__class__(list(child_bridge.script), subagent_id=subagent_id or "", model=model or "fake")
    )

    frames, state = _run_turn(monkeypatch, tmp_path, parent_bridge, "run-sub-1")
    items = [f.get("item") or {} for f in frames if isinstance(f, dict) and f.get("type") == "agent_event"]
    types = [str(i.get("type")) for i in items]

    sub_items = [i for i in items if str(i.get("type", "")).startswith("subagent_")]
    assert sub_items, types
    assert all(str(i.get("subagent_id") or "").startswith("sub-") for i in sub_items), types
    assert "subagent_start" in types and "subagent_content" in types and "subagent_end" in types
    start = next(i for i in items if i.get("type") == "subagent_start")
    assert start.get("task") == "侦察 src/main.py 的入口"
    content = next(i for i in items if i.get("type") == "subagent_content")
    assert "src/main.py:42" in str(content.get("text") or "")

    # 父的工具卡 complete 帧里 output = 子的 finalText（作为工具结果回给父）
    done_tool = [i for i in items if i.get("type") == "tool_call" and i.get("phase") != "start"]
    assert done_tool, types
    payload = json.dumps(done_tool[-1].get("output"), ensure_ascii=False)
    assert "src/main.py:42" in payload

    # 子 agent 有自己的 usage（subagent_done 帧）；父轮 usage_update 是父 loop 自己的
    sub_done = [i for i in items if i.get("type") == "subagent_done"]
    assert sub_done and isinstance(sub_done[-1].get("usage"), dict)
    usage_updates = [f for f in frames if isinstance(f, dict) and f.get("type") == "usage_update"]
    assert usage_updates, "父轮 usage_update 缺失"
    # 父 loop 最后一轮的 usage 只含父自己的调用（15 total），不把子 agent 用量叠加进来
    # （子用量走 subagent_done + 网关 request_logs.subagent_id 归因）
    assert usage_updates[-1]["usage"]["total_tokens"] == 15

    assert state.final_text == "父 agent 汇总完毕。"
    assert state.stop_reason == "completed"


def test_child_registry_has_no_spawn_tool(monkeypatch, tmp_path):
    """子 registry 不注册 spawn_subagent（防套娃）：子桥收到的 schema 里没有它。"""
    child_tools_seen: list = []

    class RecordingBridge(_ScriptedBridge):
        async def chat(self, messages, tools=None, **_):
            if self.subagent_id:
                child_tools_seen.append([t["function"]["name"] for t in (tools or [])])
            return await super().chat(messages, tools=tools, **_)

    parent = RecordingBridge([
        {"tool_calls": [_tool_call("spawn_subagent", '{"task": "查一下", "role": "verify"}')]},
        {"content": "ok"},
    ])
    parent.fork = lambda model=None, *, session_id=None, subagent_id=None, **_: RecordingBridge(
        [{"content": "verify 结论 PASS"}], subagent_id=subagent_id or "", model=model or "fake")

    _run_turn(monkeypatch, tmp_path, parent, "run-sub-2")
    assert child_tools_seen, "子桥没有被调用"
    for names in child_tools_seen:
        assert "spawn_subagent" not in names, "子 registry 泄漏了 spawn_subagent"
        assert "code_run" in names and "file_read" in names


def test_parent_registry_has_spawn_tool():
    """父 registry 注册 spawn_subagent，且 schema 只有 task + role（无 category）。"""
    from agent_service_v2.config import AgentConfig
    from agent_service_v2.tools import ToolContext, ToolRegistry

    context = ToolContext(AgentConfig(workspace_root="."))
    tools = ToolRegistry(context)
    state = ls.RunState("run-x", asyncio.Event())
    out: asyncio.Queue = asyncio.Queue()

    class _NoopBridge:
        subagent_id = ""
        model = "m"
        max_retries = 0

    ls._register_spawn_subagent_tool(
        tools, llm=_NoopBridge(), context=context, state=state, out=out,
        parent_system_prompt="sys",
    )
    assert "spawn_subagent" in tools.tools
    schema = next(s for s in tools.get_schema() if s["function"]["name"] == "spawn_subagent")
    assert set(schema["function"]["parameters"]["properties"].keys()) == {"task", "role"}
    assert schema["function"]["parameters"]["required"] == ["task"]


def test_http_bridge_fork_carries_subagent_header():
    """HTTP 桥 fork 带 subagent_id 后，请求头带 X-Agent-Subagent-Id（网关归因）。"""
    from agent_service_v2.llm_bridge import GatewayHttpLLMBridge

    bridge = GatewayHttpLLMBridge(gateway_url="http://gw:8001", api_key="sk", model="m")
    assert "X-Agent-Subagent-Id" not in bridge._headers()
    child = bridge.fork(subagent_id="sub-run-1")
    assert child.subagent_id == "sub-run-1"
    assert child._headers()["X-Agent-Subagent-Id"] == "sub-run-1"
    assert "X-Agent-Subagent-Id" not in bridge._headers()
