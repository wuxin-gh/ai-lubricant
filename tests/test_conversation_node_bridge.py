"""节点派发对话轮（conversation_node）的契约测试。

锁三件事：
1. 分支条件：provider=lubricant + node_id 非空才走节点路径（api.py 源码断言）；
2. 事件映射表：节点 structured 帧两类形状（agent_event 嵌套 item / out-of-band
   顶层字段）→ 对话 AgentStreamEvent；
3. turn 文本：历史内联 + 末条 user 块外不重复（stream_executor turn 帧没有
   messages 字段，prompt 内联是实时路径）。
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import os

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

import pytest

from agent_service_v2 import conversation_node as cn


def _structured(event_type: str, payload: dict) -> dict:
    return {"kind": "structured", "event_type": event_type, "payload": payload}


def test_agent_event_nested_item_maps_to_content():
    ev = cn._map_structured_event(_structured(
        "agent_event",
        {"type": "agent_event", "item": {"id": "a", "type": "agent_message", "text": "hi"}},
    ))
    assert ev == {"type": "content", "text": "hi"}


def test_tool_call_start_and_complete_map():
    start = cn._map_structured_event(_structured(
        "agent_event",
        {"type": "agent_event", "item": {"id": "t", "type": "tool_call", "tool_name": "code_run",
                                          "logical_event_id": "t", "phase": "start", "input": {"code": "1"}}},
    ))
    assert start["type"] == "tool_call" and start["name"] == "code_run" and start["id"] == "t"

    done = cn._map_structured_event(_structured(
        "agent_event",
        {"type": "agent_event", "item": {"id": "t", "type": "tool_call", "tool_name": "code_run",
                                          "phase": "complete", "output": "2"}},
    ))
    assert done["type"] == "tool_result" and done["data"] == "2" and done["id"] == "t"


def test_usage_update_maps_to_done():
    ev = cn._map_structured_event(_structured(
        "usage_update",
        {"type": "usage_update", "usage": {"prompt_tokens": 10, "completion_tokens": 3}},
    ))
    assert ev["type"] == "done" and ev["usage"]["prompt_tokens"] == 10


def test_question_maps_through():
    """ask_user 实时帧：runner 转发 question（含 data），桥接原样透传给前端表单。"""
    ev = cn._map_structured_event(_structured(
        "question",
        {"type": "question", "data": {"question": "需要哪个目录？"}},
    ))
    assert ev["type"] == "question" and ev["data"]["question"] == "需要哪个目录？"


def test_subagent_frames_map_to_conversation_events():
    """节点子 agent 帧（item.type=subagent_*，带 subagent_id）→ 对话 subagent_* 事件。"""
    for item_type, expected in (
        ("subagent_start", "subagent_start"),
        ("subagent_content", "subagent_content"),
        ("subagent_tool_call", "subagent_tool_call"),
        ("subagent_end", "subagent_end"),
    ):
        ev = cn._map_structured_event(_structured(
            "agent_event",
            {"type": "agent_event", "item": {
                "id": "f1", "type": item_type,
                "subagent_id": "sub-run-1", "subagent_name": "子 Agent 1",
                "task": "侦察入口", "text": "发现", "summary": "结论",
            }},
        ))
        assert ev is not None and ev["type"] == expected, (item_type, ev)
        assert ev["subagent_id"] == "sub-run-1"
        assert ev["subagent_name"] == "子 Agent 1"
    # start 带 task、end 带 summary
    ev = cn._map_structured_event(_structured(
        "agent_event",
        {"type": "agent_event", "item": {
            "id": "f1", "type": "subagent_start", "subagent_id": "s1", "task": "t",
        }},
    ))
    assert ev["task"] == "t"
    ev = cn._map_structured_event(_structured(
        "agent_event",
        {"type": "agent_event", "item": {
            "id": "f1", "type": "subagent_end", "subagent_id": "s1", "summary": "结论",
        }},
    ))
    assert ev["summary"] == "结论"


def test_retry_maps():
    ev = cn._map_structured_event(_structured(
        "llm_call_retry",
        {"type": "llm_call_retry", "attempt": 2, "max_retries": 4, "message": "429"},
    ))
    assert ev["type"] == "retry" and ev["attempt"] == 2 and ev["max"] == 4


def test_unknown_event_type_returns_none():
    assert cn._map_structured_event(_structured("something_new", {"type": "whatever"})) is None


def test_history_block_roles_prefixed_and_last_user_excluded():
    block = cn._render_history_block([
        {"role": "system", "content": "s"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
    ])
    assert "[用户] q1" in block and "[助手] a1" in block and "[系统] s" in block
    # 末条 user 由调用方拼在块外；渲染器本身对传入列表全量渲染
    assert block.count("q1") == 1


def test_turn_text_inline_history_no_duplicate_last_user():
    """末条 user 只出现在块外：历史块取 initial_messages[:-1]。"""
    messages = [
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "第一答"},
        {"role": "user", "content": "继续"},
    ]
    user_input = "继续"
    block = cn._render_history_block(messages[:-1])
    turn_text = f"{block}\n\n{user_input}" if block else user_input
    assert turn_text.count("继续") == 1
    assert "第一答" in turn_text


def test_session_id_is_filename_safe():
    assert cn._node_session_id("f8f3f3dc-7b68-46ab-be9b-fe3734e70410").startswith("conv-")
    assert "/" not in cn._node_session_id("x/y")


def test_api_branch_unconditional_before_inprocess_path():
    """节点派发无判断接管全部对话轮：不按 provider/node_id/mode 过滤。

    分支必须在 GenericAgent 构造之前，进程内路径保留在 return 之后（灰度双轨）；
    abort 端点接了节点取消。
    """
    src = Path(__file__).resolve().parents[1].joinpath("agent_service_v2/api.py").read_text(encoding="utf-8")
    branch = src.find("run_node_conversation_turn(")
    inproc = src.find("agent = GenericAgent(")
    assert 0 < branch < inproc, "节点派发必须先于进程内路径"
    # 无判断：分支条件里不出现 provider/node_id/mode 过滤
    branch_block = src[branch:src.find("return", branch)]
    assert "_agent_provider" not in branch_block and "_mode_eff_early" not in branch_block
    # 终态落库先于 end：订阅端收到 end 会重拉消息，顺序反了就读到 streaming 旧行
    persist = branch_block.find("update_message(")
    end_pub = branch_block.find('{"type": "end"}')
    assert 0 < persist < end_pub, "节点分支必须先 update_message 再 publish end"
    assert "abort_node_conversation" in src
    # 进程内路径保留（不可达但不删除）
    assert inproc > branch


def test_bridge_has_ga_loss_guardrails():
    """对齐 GA 防丢/收口语义：静默超时、断流重订阅、逐帧隔离、显式 done 收口、
    幂等键（防断线重投重复执行一轮）。"""
    src = Path(__file__).resolve().parents[1].joinpath("agent_service_v2/conversation_node.py").read_text(encoding="utf-8")
    assert "LUBRICANT_TURN_SILENCE_TIMEOUT" in src
    assert "max_reattach" in src and "resubscribing" in src
    assert "event handling failed" in src          # 逐帧隔离
    assert "terminal on_event failed" in src       # 终态帧广播失败也不能吃掉终态判断
    assert 'await _safe_emit({"type": "done"})' in src  # 成功收口状态收敛
    assert "client_message_id=f\"conv-{conv_id}-{assistant_msg_id}\"" in src
    assert "delivery_attempt=1" in src
    # end 由调用方在终态落库之后发（先 end 后落库 = 订阅端重拉读到 streaming 旧行）
    assert '{"type": "end"}' not in src


def test_bridge_resubscribes_on_stream_end_without_terminal(monkeypatch):
    """follow 流无终态结束 → 重订阅继续消费；第二次拿到终态即正常收口。"""
    calls = {"n": 0}

    class ReattachClient:
        async def dispatch_session(self, node_id, session):
            return {"accepted": True, "sessionId": session["sessionId"]}

        async def send_session_input(self, sid, kind, text, **kw):
            assert kw.get("client_message_id", "").startswith("conv-")
            return {"accepted": True}

        async def follow_session_events(self, sid):
            calls["n"] += 1
            if calls["n"] == 1:
                yield _structured(
                    "agent_event",
                    {"type": "agent_event", "item": {"id": "a", "type": "agent_message", "text": "部分"}},
                )
                return  # 无终态，流结束
            yield _structured(
                "agent_event",
                {"type": "agent_event", "item": {"id": "b", "type": "agent_message", "text": "完成"}},
            )
            yield _structured("agent_turn_completed", {"type": "agent_turn_completed", "status": "completed"})

    _install_fakes(monkeypatch, ReattachClient)
    events = asyncio.run(_run_turn())
    types = [e["type"] for e in events]
    assert calls["n"] == 2, types
    # end 由调用方落库后再发（api.py 分支），桥接只负责 done 收口状态。
    assert types == ["turn_start", "content", "content", "done"], types


def test_bridge_silence_timeout_closes_as_error(monkeypatch):
    """follow 静默超时（无任何事件）→ error 收口，绝不无限等待。"""
    monkeypatch.setenv("LUBRICANT_TURN_SILENCE_TIMEOUT", "1")

    class SilentClient:
        async def dispatch_session(self, node_id, session):
            return {"accepted": True, "sessionId": session["sessionId"]}

        async def send_session_input(self, sid, kind, text, **kw):
            return {"accepted": True}

        async def follow_session_events(self, sid):
            await asyncio.sleep(30)
            if False:  # pragma: no cover — 只为把函数声明为 async generator
                yield {}

    _install_fakes(monkeypatch, SilentClient)
    events = asyncio.run(_run_turn())
    types = [e["type"] for e in events]
    assert types == ["turn_start", "error"], types
    assert "超时" in events[1]["message"]


def test_terminal_frame_emit_failure_still_closes(monkeypatch):
    """终态帧的广播抛错不能把「轮次已结束」的判断一起吃掉（否则重订阅后
    永远等不到帧，挂到静默超时——前端气泡卡「思考中」）。"""
    calls = {"follow": 0}

    class ErrClient:
        async def dispatch_session(self, node_id, session):
            return {"accepted": True, "sessionId": session["sessionId"]}

        async def send_session_input(self, sid, kind, text, **kw):
            return {"accepted": True}

        async def follow_session_events(self, sid):
            calls["follow"] += 1
            yield _structured("error", {"type": "error", "message": "boom"})

    _install_fakes(monkeypatch, ErrClient)

    async def run():
        async def on_event(e):
            if e["type"] == "error":
                raise RuntimeError("hub down")
        err = await cn.run_node_conversation_turn(
            conv={"model": "opus"}, conv_id="t-err", assistant_msg_id=8,
            user_input="hi", caller=None,
            agent_row={"id": 4, "node_id": "node-x", "provider": "lubricant",
                       "main_api_key_id": 121, "main_model": "opus", "mcp_user_id": None,
                       "project_id": "p"},
            effective_system_prompt="sys", initial_messages=[{"role": "user", "content": "hi"}],
            mode="auto", on_event=on_event, max_turns=None,
        )
        return err

    err = asyncio.run(run())
    assert err == "boom"
    assert calls["follow"] == 1, "终态已判出，不应重订阅"


def _install_fakes(monkeypatch, client_cls):
    import agent_service_v2.api as api

    async def fake_resolve(key_id, caller):
        return {"key": "sk-test", "id": key_id}

    monkeypatch.setattr(api, "_resolve_caller_api_key", fake_resolve)

    import user_platform.node_client.client as cl
    import user_platform.node_client as nc
    monkeypatch.setattr(cl, "get_local_node_client", lambda: client_cls())
    monkeypatch.setattr(nc, "get_local_node_client", lambda: client_cls())


async def _run_turn():
    events = []

    async def on_event(e):
        events.append(e)

    await cn.run_node_conversation_turn(
        conv={"model": "opus"}, conv_id="t-edge", assistant_msg_id=7,
        user_input="hi", caller=None,
        agent_row={"id": 4, "node_id": "node-b2c8f7ab", "provider": "lubricant",
                   "main_api_key_id": 121, "main_model": "opus", "mcp_user_id": None,
                   "project_id": "p"},
        effective_system_prompt="sys", initial_messages=[{"role": "user", "content": "hi"}],
        mode="auto", on_event=on_event, max_turns=None,
    )
    return events


def test_lubricant_service_messages_channel_and_allow_all():
    """节点侧服务：messages 协议扩展 + allow-all 审批协调器已挂。"""
    src = Path(__file__).resolve().parents[1].joinpath("agent_service_v2/lubricant_service.py").read_text(encoding="utf-8")
    assert "spec.get(\"messages\")" in src
    assert "initial_messages=initial_messages" in src
    assert "set_code_run_approval(_AllowAllCodeRunApproval())" in src
    assert "set_file_write_approval(_AllowAllFileWriteApproval())" in src


@pytest.mark.asyncio
async def _run_full_flow(monkeypatch, agent_row_extra=None):
    events = []

    async def on_event(e):
        events.append(e)

    # 桩掉 DB key 解析与节点客户端
    import agent_service_v2.api as api

    async def fake_resolve(key_id, caller):
        return {"key": "sk-test", "id": key_id}

    monkeypatch.setattr(api, "_resolve_caller_api_key", fake_resolve)

    class FakeClient:
        async def dispatch_session(self, node_id, session):
            assert session["provider"] == "lubricant"
            assert session["tags"]["editor_workdir"] == "agents/4"
            return {"accepted": True, "sessionId": session["sessionId"]}

        async def send_session_input(self, sid, kind, text, **kw):
            assert kind == "human_message"
            FakeClient.last_text = text
            return {"accepted": True}

        async def follow_session_events(self, sid):
            yield _structured("agent_event",
                              {"type": "agent_event", "item": {"id": "a", "type": "agent_message", "text": "答案"}})
            yield _structured("usage_update",
                              {"type": "usage_update", "usage": {"prompt_tokens": 5, "completion_tokens": 1}})
            yield {"kind": "result", "success": True, "exit_code": 0}

    import user_platform.node_client.client as cl
    import user_platform.node_client as nc
    monkeypatch.setattr(cl, "get_local_node_client", lambda: FakeClient())
    monkeypatch.setattr(nc, "get_local_node_client", lambda: FakeClient())

    await cn.run_node_conversation_turn(
        conv={"model": "opus"}, conv_id="t1", assistant_msg_id=1,
        user_input="列出文件", caller=None,
        agent_row={"id": 4, "node_id": "node-b2c8f7ab", "provider": "lubricant",
                   "main_api_key_id": 121, "main_model": "opus", "mcp_user_id": None,
                   "project_id": "p"},
        effective_system_prompt="sys",
        initial_messages=[{"role": "user", "content": "列出文件"}],
        mode="auto", on_event=on_event, max_turns=None,
    )
    return events


def test_full_flow_event_sequence(monkeypatch):
    pytest.importorskip("user_platform")
    events = asyncio.run(_run_full_flow(monkeypatch))
    types = [e["type"] for e in events]
    # done 由桥接收口（带 usage + model 供 writer 补 context_window），
    # end 由调用方落库之后再发。
    assert types == ["turn_start", "content", "done"], types
    assert events[-1]["usage"]["prompt_tokens"] == 5
    assert events[-1]["model"] == "opus"
