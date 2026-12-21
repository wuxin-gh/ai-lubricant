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
- LLM：两种模式。配置了网关地址（spec.llm.baseUrl 或 env LUBRICANT_GATEWAY_URL）时走
  GatewayHttpLLMBridge，HTTP 调 `{网关}/v1/chat/completions`——因此本服务可以脱离
  主服务进程、单独跑在节点上；未配置网关地址时保留原 GatewayLLMBridge 同进程
  dispatch_entry（现网主服务内行为不变）。env LLM_API_KEY / LLM_MODEL 由节点
  plantLlmEnv 种入；模型优先 spec.model。测试可用 LUBRICANT_FAKE_LLM=1 注入桩桥。
- 取消：取消接口置位 stop_event（复用 ToolContext.stop_event 的协作式停止）。
"""
from __future__ import annotations

import asyncio
import itertools
import json
import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from loguru import logger

from agent_service_v2.agent_loop import BaseHandler, agent_runner_loop
from agent_service_v2.config import AgentConfig
from agent_service_v2.llm_bridge import GatewayHttpLLMBridge, GatewayLLMBridge
from agent_service_v2.tools import ToolContext, ToolRegistry, _ASK_USER_SCHEMA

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


class _AllowAllCodeRunApproval:
    """code_run 审批门 allow-all：decision_for(args) → ("allow", None)。

    签名对齐 tools.py 的协调器调用点（`self._code_run_approval.decision_for(args)`）。
    """

    def decision_for(self, args: dict):
        return "allow", None


class _AllowAllFileWriteApproval:
    """file_write/file_patch 审批门 allow-all：decision_for(tool_name, args) → (None, None)。

    (None, cid) 语义 = 本次放行执行（见 tools.py _file_write_gate 的注释）。
    """

    def decision_for(self, tool_name: str, args: dict):
        return None, None


def _llm_settings(spec: dict) -> dict:
    """解析本次 run 的 LLM 凭据：请求体 spec.llm → 环境变量。

    每次 run 都重新解析（_build_llm 在 _drive 里每轮调用），同一服务进程可以连续
    跑不同网关/不同 key/不同模型的 run，不存在「启动时一次定死」。
    模型按任务约定优先 spec.model（run 级模型字段），其次 spec.llm.model；这与
    「凭据字段先请求后环境」是同一条优先级链，只是模型多了一个请求内来源。
    """
    req = spec.get("llm")
    req = req if isinstance(req, dict) else {}
    gateway_url = (
        str(req.get("baseUrl") or req.get("base_url") or "").strip()
        or _env("LUBRICANT_GATEWAY_URL")
    )
    api_key = (
        str(req.get("apiKey") or req.get("api_key") or "").strip()
        or _env("LLM_API_KEY")
    )
    model = (
        str(spec.get("model") or "").strip()
        or str(req.get("model") or "").strip()
        or _env("LLM_MODEL")
        or _env("LLM_API_MODEL")
    )
    return {"gateway_url": gateway_url, "api_key": api_key, "model": model}


def _build_llm(config: AgentConfig, settings: dict):
    """构造 LLM 桥：有网关地址走 HTTP，无网关地址回落同进程 dispatch。

    HTTP 模式的启用条件只有一个：网关地址非空（spec.llm.baseUrl 或
    LUBRICANT_GATEWAY_URL）。地址缺失时保持旧路径，现网主服务内的行为不变；
    两种模式都要求 key 与模型齐全，缺失时给出同时覆盖两条链路的清晰错误。

    统一智能体后 AgentConfig 不再有 api_key/model 列；节点（lubricant runner）
    在 run 前经 plantLlmEnv 种入 LLM_API_KEY / LLM_MODEL，服务端桥只读这俩 env，
    不依赖 agent 行的旧列（旧列已随 D6 收敛退役）。
    """
    key = settings["api_key"]
    model = settings["model"]
    gateway_url = settings["gateway_url"]
    if _env("LUBRICANT_FAKE_LLM") == "1":
        return _FakeLLMBridge(model or "lubricant-fake")
    # llm_retry_429 收在 metadata（部分编辑器专属属性），缺失回落默认 2。
    # HTTP 模式下它是 LLMBridge 的网络重试次数，同时也是 agent_loop 的 429 轮级
    # 重试上限——与网关内部选路重试互不叠加。
    _meta = config.metadata or {}
    retries = int(_meta.get("llm_retry_429") or 2)
    if gateway_url:
        if not key or not model:
            raise RuntimeError(
                "lubricant HTTP gateway mode requires apiKey and model: pass "
                "spec.llm={baseUrl, apiKey, model} or set LLM_API_KEY / LLM_MODEL"
            )
        return GatewayHttpLLMBridge(
            gateway_url=gateway_url,
            api_key=key,
            model=model,
            max_retries=retries,
        )
    if not key or not model:
        raise RuntimeError(
            "lubricant service requires LLM credentials: pass spec.llm="
            "{baseUrl, apiKey, model} or set LUBRICANT_GATEWAY_URL (HTTP gateway mode), "
            "or set LLM_API_KEY and LLM_MODEL (in-process gateway mode; node plants "
            "them via plantLlmEnv before run)"
        )
    return GatewayLLMBridge(api_key=key, model=model, max_retries=retries)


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
        # 流式增量的合并 id：content / reasoning 按 token 逐帧下发，若每个增量
        # 都领一个新 id，每帧就各落一行（append-only 存储）→ 回放一条回复拆成
        # 几百条单字气泡（2026-11-15 实测）。同一"逻辑块"（一段连续正文 / 连续
        # 思考）共用一个 id：第一个增量发射 opening 帧，后续增量只发 text 增量帧
        # ——落库侧按 logical_event_id 合并（node_server/task_event_log append +
        # 读侧 merge_frames last-wins），回放自然聚成一块。工具调用会终结当前
        # 逻辑块（下一个 content 增量属于新块，领新 id）。
        self._chunk_id: str | None = None
        self._chunk_kind: str = ""  # "content" | "reasoning"

    def _id(self) -> str:
        self._seq += 1
        return f"lub-{self._seq}"

    def _chunk_frame(self, kind: str, text: str) -> dict:
        """一个流式增量 → item 帧。首个增量带完整字段（opening），后续只带增量。"""
        if self._chunk_kind != kind or self._chunk_id is None:
            self._chunk_id = self._id()
            self._chunk_kind = kind
        return {
            "type": "agent_event",
            "item": {
                "id": self._chunk_id,
                "type": kind,
                "logical_event_id": self._chunk_id,
                "event_kind": "message" if kind == "agent_message" else "reasoning",
                "phase": "complete",
                "status": "done",
                "text": text,
            },
        }

    async def __call__(self, event: dict) -> None:
        t = event.get("type")
        # 增量文本绝不能 strip，也不能跳过纯空白帧：上游按 token 逐帧下发，纯空白
        # 帧（"\n" / "\n\n" / 空格）恰恰是 Markdown 结构（段落分隔、列表项、标题
        # 换行）的唯一来源。2026-11-13 实测：只跳过空白帧会让落库正文的段落间空行
        # 全丢，标题与加粗粘在上一行（"##关于我" / "**加粗**" 连着正文）。
        # 非空即透传（text 为空串才是真正的空帧，直接跳）。
        if t == "reasoning":
            text = str(event.get("text") or "")
            if text:
                await self.out(self._chunk_frame("reasoning", text))
            return
        if t == "content":
            text = str(event.get("text") or "")
            if text:
                await self.out(self._chunk_frame("agent_message", text))
            return
        if t == "tool_call":
            # 工具调用终结当前文本块：下一个 content 增量是新块，必须领新 id。
            self._chunk_id = None
            self._chunk_kind = ""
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
            # 与 tool_call 同：终结当前文本块（工具结果之后是新一轮输出）。
            self._chunk_id = None
            self._chunk_kind = ""
            data = event.get("data")
            # 失败判定认三种口径：code_run 等自研工具回 {"error":...}；MCP/平台方法
            # 的结果信封是 {"status":"error"} 或 {"isError":true}（网关 tools/call 错误
            # 信封）。只认 "error" 会让平台方法报错时卡片仍显示绿色对勾（2026-11-19 审计）。
            is_err = (
                (isinstance(data, dict) and bool(data.get("error")))
                or (isinstance(data, dict) and str(data.get("status") or "").lower() == "error")
                or (isinstance(data, dict) and data.get("isError") is True)
            )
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
        # 非 item 帧：claude.ts 的 out-of-band 帧同款映射（compact_status / llm_call_retry）。
        # 用户最需要看到"卡住"的两种情况：SDK 在做上下文压缩、在重试被限流的调用。
        # 缺这两帧时，外部看到的停顿与"挂死"不可区分（claude.ts 顶部注释同款理由）。
        if t == "compact_status":
            await self.out({
                "type": "compact_status",
                "status": str(event.get("status") or ""),
                "trigger": str(event.get("trigger") or "auto"),
                "pre_tokens": int(event.get("pre_tokens") or 0),
                "post_tokens": int(event.get("post_tokens") or 0),
            })
            return
        if t == "retry":
            await self.out({
                "type": "llm_call_retry",
                "attempt": int(event.get("attempt") or 0),
                "max_retries": int(event.get("max") or 0),
                "retry_delay_ms": int(event.get("delay_ms") or 0),
                "error_status": None,
                "message": str(event.get("reason") or "模型调用失败"),
            })
            return
        # done / error / question / turn_start / turn_end 等由上层 on_event 收口
        # 直接消费（见下面 mapper 之外的 on_event 收口）。


def _capability_index_from_spec(spec: dict) -> str:
    """spec 里的环境能力清单 → system prompt 的能力索引段。

    skills：SOP 名列表（节点 RunnerOptions.skills / 派发方按环境资源集物化）。
    mcpConfig：MCP 服务映射（claude 系 runner 的 mcpServers 同形状，这里只播报名字）。
    播报文本告知模型「本次 run 有哪些能力可用」；工具级真挂载（MCP 方法经
    capability_call 调用）属 D1 协议改造范围，见模块尾 TODO。
    """
    lines: list[str] = []
    skills = spec.get("skills")
    if isinstance(skills, list) and skills:
        names: list[str] = []
        for s in skills:
            if isinstance(s, dict):
                name = str(s.get("name") or s.get("display_name") or "").strip()
            else:
                name = str(s or "").strip()
            if name:
                names.append(name)
        if names:
            lines.append("本次可用的技能（Skills）：" + "、".join(names))
    mcp_cfg = spec.get("mcpConfig")
    if isinstance(mcp_cfg, dict) and mcp_cfg:
        svc_names = [str(k) for k in mcp_cfg.keys() if str(k).strip()]
        if svc_names:
            lines.append("本次可用的 MCP 服务：" + "、".join(sorted(svc_names)))
    return "\n\n".join(lines)


def _os_version_label(system: str) -> str:
    """OS 版本的人类可读标签（各平台取「用户嘴里的版本」而不是裸内核号）。

    - macOS：``platform.mac_ver()[0]`` = 15.3.1（而非 Darwin 25.0.0 内核号）
    - Windows：``win32_ver()[1]`` = 10.0.26200（release 恒为 10，build 才区分）
    - Linux：/etc/os-release 的 PRETTY_NAME（如 Ubuntu 24.04.1 LTS），读不到回落内核版本
    其它平台回落 ``platform.release()``；取不到返回空串，调用方直接省略这一行。
    """
    import platform

    try:
        if system == "Darwin":
            return platform.mac_ver()[0]
        if system == "Windows":
            ver = platform.win32_ver()
            return ver[1] or ver[0]
        if system == "Linux":
            reader = getattr(platform, "freedesktop_os_release", None)
            if reader is not None:
                pretty = str(reader().get("PRETTY_NAME") or "").strip()
                if pretty:
                    return pretty
            return platform.release()
    except Exception:  # noqa: BLE001 — 版本号是锦上添花，取不到不影响本段
        return ""
    return platform.release()


def _runtime_environment_segment() -> str:
    """节点宿主的稳定运行时事实：OS / 架构 / 版本 / Python / code_run 默认 shell。

    标题与 ``tools.py`` 里 code_run 描述引用的 ``[Runtime Environment]`` 对齐——
    模型被明确告知「host OS 在这段里，读它而不是探测」，所以这段必须真的存在。
    事实一次 run 内不变，进 system prompt 即可，不进每轮消息。

    只能节点侧生成：宿主是节点的 OS（Mac 上是 Darwin），服务端是另一台机器，
    替节点写会直接写错（下发「Windows / cmd.exe」比缺这段更糟）。
    """
    import platform

    system = platform.system() or ""
    os_label = {
        "Windows": "Windows",
        "Linux": "Linux",
        "Darwin": "macOS",
    }.get(system, system or "unknown")
    shell = "cmd.exe" if system == "Windows" else "/bin/sh"
    machine = platform.machine() or ""
    bits = [f"OS: {os_label}" + (f" {machine}" if machine else "")]
    version = _os_version_label(system)
    if version:
        bits.append(f"OS version: {version}")
    bits.append(f"Python: {platform.python_version()}")
    bits.append(f"code_run default shell: {shell}")
    return "[Runtime Environment]\n" + "\n".join(f"- {b}" for b in bits)


# ── 子 agent（spawn_subagent）────────────────────────────────────────────
# 对齐 GenericAgent._spawn_subagent_tool 的语义：把一段自成体系的任务交给一个
# 空会话的子 agent 跑完拿结论。节点版差异：
# - 子 agent = 同进程并发一个 agent_runner_loop（独立 handler + registry），不
#   再注册 spawn_subagent（防套娃）；
# - 模型/key 跟随主桥（本服务没有子 key/映射这套——历史遗留代码路径全部落空）；
# - role 只注入人格（agent_main._ROLE_PERSONAS 的副本，节点闭包纪律：本目录
#   自持，不 import 部署清单外的模块）；
# - 子事件走 subagent_* 前缀帧（带 subagent_id），conversation_node 映射回对话
#   的 subagent_* 事件；子 agent 的用量走网关 request_logs.subagent_id 归因。
_SUBAGENT_ROLE_PERSONAS: dict[str, str] = {
    "explore": (
        "You are an explorer. Search, locate and read only — do not modify anything. "
        "Report findings as evidence: file paths, file:line, exact quoted values. "
        "Be fast; do not over-scope beyond the task you were handed."
    ),
    "verify": (
        "You are an independent reviewer. Assume nothing you were told is correct — "
        "re-derive it from evidence. Output a verdict PASS / FAIL / PARTIAL with the "
        "specific checks behind it (files read, commands run, values confirmed). "
        "Call out anything that would make the claimer wrong."
    ),
    "build": (
        "You are an implementer. Make the smallest correct change that satisfies the "
        "task, verify it (run it, check output), and report what you changed with "
        "paths. Stay inside the task's blast radius."
    ),
    "general": "",
}

_SPAWN_SUBAGENT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "spawn_subagent",
        "description": (
            "Delegate a self-contained piece of work to a fresh sub-agent and wait "
            "for its final answer. The child shares your tools and workspace rules, "
            "but starts with an EMPTY conversation — it does not see this "
            "conversation, so pass a self-contained task (goal + constraints + "
            "absolute file paths). Use it when: (a) a search or scan would dump a "
            "lot of noise into THIS conversation (you keep the conclusion, not the "
            "file dumps); (b) an independent verification is needed (the child has "
            "no anchoring bias — better than checking your own work); (c) a "
            "sub-task genuinely cannot see this conversation. Pass `role` to say "
            "what the child is for (explore/verify/build/general) — it picks the "
            "child's persona. Never split one coherent task into sub-checks; if "
            "you could do it faster with one file_read, do it yourself. Returns "
            "the child's final text as the tool result."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": (
                        "The self-contained task for the child: the goal in one or two "
                        "sentences, the constraints it must respect, and absolute paths "
                        "for any files it must read/write. It cannot see this conversation."
                    ),
                },
                "role": {
                    "type": "string",
                    "enum": ["explore", "verify", "build", "general"],
                    "description": (
                        "What the child is for. explore = search/locate/read only, bring "
                        "back findings with file:line. verify = independent adversarial "
                        "review, output PASS/FAIL/PARTIAL with evidence. build = implement "
                        "the change and verify it. general = no specialization. Omit only "
                        "when none fits."
                    ),
                },
            },
            "required": ["task"],
        },
    },
}

# 子 agent 轮数上限：父轮的探索/验证通常几轮就收敛；硬顶防失控。
_SUBAGENT_MAX_TURNS = 40


def _register_spawn_subagent_tool(
    tools: ToolRegistry,
    *,
    llm,
    context: ToolContext,
    state: RunState,
    out: "asyncio.Queue",
    parent_system_prompt: str,
    child_max_turns: int = _SUBAGENT_MAX_TURNS,
) -> None:
    """把 spawn_subagent 注册进父 registry。子事件帧直接进 out 队列。"""
    seq = itertools.count(1)

    async def _emit_subagent(subagent_id: str, subagent_name: str, event: dict) -> None:
        """子 agent 事件 → agent_event 帧（item.type = subagent_*）。

        与进程内 _run_subagent_task 的 forward 同形状：事件加 subagent_ 前缀，
        带 subagent_id/subagent_name；stream_parser 把 item.subagent_id 提到
        NodeSessionEventStructured.SubagentId，conversation_node 据此映射回
        对话的 subagent_* 事件。
        """
        base = str(event.get("type") or "")
        etype = f"subagent_{base}" if base else "subagent_event"
        item = {
            "id": f"{subagent_id}-{next(seq)}",
            "type": etype,
            "subagent_id": subagent_id,
            "subagent_name": subagent_name,
        }
        for k, v in event.items():
            if k not in ("type", "id"):
                item[k] = v
        item.setdefault("logical_event_id", item["id"])
        await out.put({"type": "agent_event", "item": item})

    async def _spawn(args: dict) -> dict:
        task = str(args.get("task") or "").strip()
        if not task:
            return {"status": "error", "msg": "task is required for spawn_subagent"}
        role = str(args.get("role") or "general").strip().lower()
        if role not in _SUBAGENT_ROLE_PERSONAS:
            role = "general"
        n = next(seq)
        subagent_id = f"sub-{state.run_id[:8]}-{n}"
        subagent_name = f"子 Agent {n}"

        # 子 LLM：跟随主桥（HTTP 桥 fork 带 subagent_id → 网关按它归因用量）。
        # _FakeLLMBridge 等测试桩没有 fork 时复用主桥。
        child_llm = llm
        if hasattr(llm, "fork") and not getattr(llm, "subagent_id", None):
            try:
                child_llm = llm.fork(subagent_id=subagent_id)
            except TypeError:
                child_llm = llm

        persona = _SUBAGENT_ROLE_PERSONAS.get(role, "")
        child_system_prompt = (
            f"{parent_system_prompt}\n\n{persona}".strip()
            if (persona and parent_system_prompt)
            else (persona or parent_system_prompt)
        )

        # 独立 registry：共享父的 ToolContext（stop_event/工作目录/取消传播），
        # 独立 jobs/current_turn；不注册 spawn_subagent（防套娃）。
        child_tools = ToolRegistry(context)
        child_tools.set_code_run_approval(_AllowAllCodeRunApproval())
        child_tools.set_file_write_approval(_AllowAllFileWriteApproval())
        child_handler = BaseHandler(child_tools, child_max_turns)

        async def child_on_event(event: dict) -> None:
            base = str(event.get("type") or "")
            if base in ("content", "reasoning", "tool_call", "tool_result", "done", "error"):
                await _emit_subagent(subagent_id, subagent_name, event)

        await _emit_subagent(subagent_id, subagent_name, {
            "type": "start", "task": task,
        })
        final_text = ""
        asked = False
        try:
            async for item in agent_runner_loop(
                child_llm,
                child_system_prompt,
                task,
                child_handler,
                child_tools.get_schema(),
                max_turns=child_max_turns,
                verbose=False,
                on_event=child_on_event,
                auto_compact=True,
            ):
                if isinstance(item, dict) and item.get("data"):
                    final_text = item["data"]
                    data = item["data"]
                    asked = isinstance(data, dict) and data.get("status") == "question"
        except asyncio.CancelledError:
            await _emit_subagent(subagent_id, subagent_name, {
                "type": "end", "summary": "cancelled",
            })
            raise
        except Exception as exc:  # noqa: BLE001 — 子失败不能拖死父轮
            await _emit_subagent(subagent_id, subagent_name, {
                "type": "error", "message": str(exc),
            })
            await _emit_subagent(subagent_id, subagent_name, {
                "type": "end", "summary": "",
            })
            return {"status": "error", "msg": f"子 agent 执行失败：{type(exc).__name__}: {exc}"}
        await _emit_subagent(subagent_id, subagent_name, {
            "type": "end", "summary": str(final_text)[:500],
        })
        # 与进程内 _spawn_subagent_tool 同形：子以提问收尾（ask_user 是 should_exit
        # 工具）时状态为 needs_input，父自行答复或转给用户。
        result: dict = {"status": "ok", "subagent_id": subagent_id, "result": final_text}
        if asked:
            result["status"] = "needs_input"
            result["msg"] = "子 agent 提出了问题需要回答（见 result）。自行解答后继续，或转给用户。"
        return result

    tools.register("spawn_subagent", _spawn, _SPAWN_SUBAGENT_SCHEMA)


def _gateway_origin(spec: dict) -> str:
    """数据面网关 origin：MCP 相对 url 的拼装基座。

    优先节点环境（AGENT_COMPOSE_GATEWAY_ORIGIN——编辑器会话进程会注入，润滑
    服务常驻进程通常没有）；回落 spec.llm.baseUrl（runner 的 nodeOrigin 口径
    = origin + /v1，去尾 /v1 还原 origin）。数据面 LLM 与 MCP 网关同 origin
    （hello 帧通告的唯一数据面地址），所以这个回落是可靠的。
    """
    env_origin = _env("AGENT_COMPOSE_GATEWAY_ORIGIN").strip().rstrip("/")
    if env_origin:
        return env_origin
    base = _llm_settings(spec)["gateway_url"].strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")].rstrip("/")
    return base


async def _mount_mcp_from_spec(spec: dict) -> tuple[Any | None, list[dict]]:
    """spec.mcpConfig → (RemoteMCPManager, capability index)；无可挂服务返回 (None, [])。

    mcpConfig 形状（节点 writeRuntimeMCPConfig 落盘、runner 原样透传）：
    ``{name: {type: local|remote, transport: sse|http, url, headers: {k:{value}},
    command, args, env: {k:{value}}}}``。headers/env 拍平成 {k: v} 后交给
    RemoteMCPManager（节点侧 HTTP/SSE 客户端，见 mcp_http_client.py——主仓
    MCPManager 是进程内直调网关的实现，节点上没有 mcp_runtime，用不了）。单
    服务发现失败只跳过该服务——能力缺失不该炸整轮 run。
    """
    mcp_cfg = spec.get("mcpConfig")
    if not isinstance(mcp_cfg, dict) or not mcp_cfg:
        return None, []

    from agent_service_v2.mcp_http_client import RemoteMCPManager

    def _flatten(spec_map: Any) -> dict[str, str]:
        """节点 wire 形状 {k: {value}} → 扁平 {k: v}；已是扁平形状原样保留。"""
        out: dict[str, str] = {}
        if not isinstance(spec_map, dict):
            return out
        for k, v in spec_map.items():
            if isinstance(v, dict) and "value" in v:
                out[str(k)] = str(v.get("value") or "")
            else:
                out[str(k)] = str(v or "")
        return out

    configs: list[dict] = []
    for name, entry in mcp_cfg.items():
        if not isinstance(entry, dict):
            continue
        cname = str(name).strip()
        if not cname:
            continue
        try:
            configs.append({
                "name": cname,
                "transport": entry.get("transport") or ("stdio" if entry.get("type") == "local" else "sse"),
                "command": entry.get("command"),
                "args": entry.get("args") or [],
                "env": _flatten(entry.get("env")),
                "url": entry.get("url"),
                "headers": _flatten(entry.get("headers")),
            })
        except Exception as exc:  # noqa: BLE001 — 单条配置坏不拖垮其余服务
            logger.warning("[lubricant] mcp config invalid service={}: {}", cname, exc)

    if not configs:
        return None, []

    # 平台业务域集合（与 agent_main._PLATFORM_DOMAIN_SERVICES 同源——方法会由
    # 调用方升一级工具，提示词索引不重复列；SYNC POINT 注释见 mcp_plugin_store）。
    platform_domains = {"squad", "worktask", "version", "automation", "kb", "defect", "testing", "memory"}
    browser_primitives = {
        "evaluate_script", "navigate", "capture_screenshot", "capturescreenshot",
        "click", "get_url", "set_url", "list_tabs", "get_tabs", "screenshot",
        "browser_execute_js", "browser_navigate", "browser_scan",
        "browser_get_tabs", "browser_screenshot", "browser_switch_tab",
    }

    def _build_token_refresher() -> Any:
        """403 自愈回调工厂：带任务子 Key 回服务端取现签的新 wire spec。

        服务端端点 POST /agent/task-mcp-refresh（鉴权=本 run 的 LLM 网关子 Key，
        即 spec.llm.apiKey；每任务派发时复制独享子 Key，key→task 唯一对应，
        服务端据此定位任务）。runner 的 runId 是随机 UUID 不是任务 id，不能用来
        定位——所以不传 body，只带 Key。返回与派发同形状的 wire spec 列表，url
        里的 identity token 是现签的；相对 url 由 RemoteMCPManager 按
        gateway_origin 自拼。任何失败返回 None（调用方按「不可重签」收口）——
        重签失败绝不能炸 run。
        """
        api_key = _llm_settings(spec)["api_key"].strip()
        origin = _gateway_origin(spec)
        if not api_key or not origin:
            return None

        async def refresh(cfg: dict) -> dict | None:
            # aiohttp 是节点闭包必装依赖（mcp_http_client 同款），不引 httpx——
            # 节点 requirements 对第三方导入有闸门（test_lubricant_runtime_deploy）。
            import aiohttp

            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15.0)
            ) as http:
                async with http.post(
                    f"{origin}/agent/task-mcp-refresh",
                    headers={"Authorization": f"Bearer {api_key}"},
                ) as resp:
                    status = resp.status
                    payload = await resp.json(content_type=None)
            if status != 200:
                logger.warning("[lubricant] mcp token refresh http={}", status)
                return None
            mcps = payload.get("mcps") if isinstance(payload, dict) else None
            if not isinstance(mcps, list):
                return None
            name = str(cfg.get("name") or "")
            for entry in mcps:
                if not isinstance(entry, dict) or str(entry.get("name") or "") != name:
                    continue
                # stdio 服务不在 RemoteMCPManager 范围（discover 时已跳过），
                # 只会有 remote/sse 出现在这里；url 是现签 token 的新地址，
                # 相对路径交给 manager 的 gateway_origin 拼装。
                new_cfg = dict(cfg)
                if entry.get("url"):
                    new_cfg["url"] = str(entry["url"])
                return new_cfg
            logger.warning(
                "[lubricant] mcp token refresh: service {} not in refreshed set",
                name,
            )
            return None

        return refresh

    mgr = RemoteMCPManager(
        configs,
        gateway_origin=_gateway_origin(spec),
        token_refresher=_build_token_refresher(),
    )
    try:
        per_service = await mgr.discover_all_tools()
    except Exception as exc:  # noqa: BLE001 — 发现失败 = 全部服务不可调，但不炸 run
        logger.warning("[lubricant] mcp discover failed: {}", exc)
        return mgr, []

    # discover_all_tools 返回 {service_name: [tool_dict]}，按服务组 capability
    # index——method_names/methods 给 capability_call 做真路由。
    capability_index: list[dict] = []
    for cfg in mgr.configs:
        tool_list = per_service.get(cfg["name"]) or []
        method_names: list[str] = []
        method_meta: list[dict] = []
        is_browser = False
        for tool in tool_list:
            method_names.append(str(tool.get("name") or ""))
            method_meta.append({
                "name": tool.get("name"),
                "description": tool.get("description") or "",
                "input_schema": tool.get("inputSchema") or tool.get("input_schema") or {},
            })
            if str(tool.get("name") or "").lower() in browser_primitives:
                is_browser = True
        capability_index.append({
            "service": cfg["name"],
            "method_names": method_names,
            "methods": method_meta,
            "browser": is_browser,
            "first_class": (not is_browser) and cfg["name"] in platform_domains,
            "sop_ref": f"memory/sop/mcp/{cfg['name']}_sop.md" if method_names else "",
        })
    return mgr, capability_index


async def _drive_stream(state: RunState, spec: dict, out: "asyncio.Queue") -> None:
    """执行一轮，**逐帧实时推进 out 队列**——思考/正文/工具调用边跑边出。

    协议帧（与 claude.ts 的 out-of-band 帧同口径）：agent_event（agent_message/
    reasoning/tool_call）、usage_update、question、error；结束哨兵 None。
    调用方 _run_stream 从队列取帧即 yield，节点 runner 逐帧转发上游——这是
    「自定义服务每轮动作都上报」的落点：整轮跑完再回退会让使用方在 20 秒的
    LLM+工具调用里只看到转圈。
    """
    # 必须在 try 之外初始化：finally 无条件引用它。凭据缺失时 _build_llm 在建桥
    # 阶段就抛错（早于原定义位置），若这里没先绑定，finally 自己会再抛
    # UnboundLocalError，None 收口哨兵永远发不出去——流不结束，节点 runner 只能
    # 等到超时，前端表现为「一直转圈」（2026-11-12 复现）。
    reply_text: list[str] = []
    try:
        # 先解析凭据再建 config：运行时模型要在 config 与 LLM 桥之间保持一致；HTTP
        # 模式下模型可能来自 spec.llm 或 env（spec.model 为空），统一用解析后的值。
        settings = _llm_settings(spec)
        config = AgentConfig(
            # D6 收敛后运行时模型列叫 main_model（旧 model 列已退役，传 model= 会 TypeError）。
            main_model=settings["model"],
            workspace_root=spec.get("workspace") or "agent/workspace",
            # allowed_roots 必须跟 workspace_root 同源（2026-11-19 修）：不传时
            # AgentConfig 默认 ["agent/workspace"]，而节点上的 workspace 是真实绝对
            # 路径（/Users/.../tasks/<id>）——工具结果的 spill 文件写在 workspace/spill/
            # 下，file_read 却按 "agent/workspace" 判越界，报
            # "Path ... is outside allowed roots"（TASK-007/008 实证）。
            allowed_roots=[spec.get("workspace") or "agent/workspace"],
            max_turns=int(spec.get("max_turns") or 200),
        )
        llm = _build_llm(config, settings)
        context = ToolContext(config)
        context.stop_event = state.stop_event
        # 缺参自动补的会话上下文：会话 id 取 run spec 的 sessionScope（节点会话 id
        # = 平台 mc_tasks.id，任务会话即 task_id）；project/task/user 若 spec 带了
        # 对应键就直接用。节点侧没有 PG 池时反查自然落空，不影响主路径。
        context.conversation_id = str(spec.get("sessionScope") or spec.get("sessionId") or "").strip() or None
        tools = ToolRegistry(context)
        try:
            _spec_ctx = {
                "session_task_id": str(spec.get("taskId") or spec.get("sessionId") or "").strip(),
            }
            _issue = {
                key: str(spec.get(src) or "").strip()
                for key, src in (
                    ("id", "issueId"),
                    ("project_id", "projectId"),
                    ("user_id", "userId"),
                )
                if str(spec.get(src) or "").strip()
            }
            if _issue:
                _spec_ctx["session_issue"] = _issue
            tools.set_capability_autofill_context(**_spec_ctx)
        except Exception as exc:  # noqa: BLE001 — 上下文注入失败不影响 run
            logger.warning("[lubricant] capability autofill context skipped: {}", exc)
        # 审批协调器：allow-all。服务端交互链路的 auto 模式由审批批次预扫放行；本服务
        # 跑在节点上、没有批次注入——不挂协调器 code_run/越界 file_write 是 fail closed
        # （tools.py 直接拒绝），聊天页「固定自动、不弹卡」的语义在这里等价于 allow-all。
        # code_run 与 file_write 的 decision_for 签名不同（(args) vs (tool_name, args)），
        # 分别挂各自形状的放行对象。
        tools.set_code_run_approval(_AllowAllCodeRunApproval())
        tools.set_file_write_approval(_AllowAllFileWriteApproval())
        # MCP 真挂载（2026-11-15 收口原 D1 TODO）：spec.mcpConfig 由节点 runner 原样
        # 透传（writeRuntimeMCPConfig 形状：{name: {type, transport, url, headers,
        # command, args, env}}，headers/env 是 {k:{value}}）——构造 MCPManager 做
        # tools/list 建真路由 + capability index，capability_call 从"播报名字"变
        # 成"真调用"。单服务失败跳过不阻断 run（与 agent_main._attach_mcp_tools
        # 同口径）。此前只播报名字不挂载，模型调 capability_call 必然
        # capability_not_found——小队队长的任务会话因此全线卡死（2026-11-15 实测）。
        mcp_mgr, mcp_capability_index = await _mount_mcp_from_spec(spec)
        if mcp_mgr is not None:
            browser_service = next(
                (e.get("service") for e in mcp_capability_index if e.get("browser")), None
            )
            tools.set_mcp_runtime(
                mcp_mgr, capability_index=mcp_capability_index, browser_service=browser_service
            )
        # ask_user 注册（2026-11-15 恢复）：11-01 误删注册但方法/schema/question
        # 帧转发/前端表单全链路都在，agent_loop 的 DANGER 提示还引导模型调它——
        # 调一个不存在的工具只能写成散文问句。任务=会话，提问以 question 帧出、
        # 答案走同会话续跑（multica 的 reply-question 语义）。只在润滑服务注册，
        # 聊天页 agent 的注册面不动。
        if "ask_user" not in tools.tools:
            tools.register("ask_user", tools._ask_user, _ASK_USER_SCHEMA)
        handler = BaseHandler(tools, config.max_turns)
        state.thread_id = str(spec.get("threadId") or "")

        system_prompt = str(spec.get("systemPrompt") or spec.get("systemContext") or "").strip()
        user_input = str(spec.get("prompt") or "").strip()

        # 对话历史通道：spec.messages（OpenAI 线形状，可选）。任务派发不传（旧行为，
        # 每轮独立）；对话派发传全量历史，让连续对话在节点侧有上下文。
        # agent_runner_loop 的 initial_messages 语义：给了就不自动追加 user_input，
        # 所以末条 user 必须在这里显式补上。
        spec_messages = spec.get("messages")
        initial_messages: list[dict] | None = None
        if isinstance(spec_messages, list) and spec_messages:
            cleaned = [
                {"role": str(m.get("role") or "user"), "content": m.get("content") or ""}
                for m in spec_messages
                if isinstance(m, dict) and str(m.get("role") or "") in ("system", "user", "assistant", "tool")
            ]
            if cleaned:
                cleaned.append({"role": "user", "content": user_input})
                initial_messages = cleaned

        # 能力来自环境：spec.skills（SOP 名）/ spec.mcpConfig（MCP 服务）由派发方按环境的
        # 资源集物化后放进 spec（user_platform.environment_service.resolve_lubricant_capabilities）。
        # 编辑器只消费、不自持能力——关掉环境里某个 skill/mcp 的勾选，下一次 run 这段就
        # 不含它，模型也就看不到（"能力=环境"的直接体现）。
        capability_index = _capability_index_from_spec(spec)
        if capability_index:
            system_prompt = f"{system_prompt}\n\n{capability_index}".strip()

        # 宿主运行时事实（OS/架构/Python/默认 shell）：code_run 的工具描述明确
        # 让模型读 system prompt 里的 [Runtime Environment]，shell 解释器也按宿主
        # OS 选（/bin/sh vs cmd）。这段**只能由节点自产**——服务端跑在另一个 OS
        # 上，替节点算出来的只会写错（2026-11-12：节点 Mac 上的智能体被指向一个
        # 不存在的段，只能盲猜/盲探）。
        runtime_env = _runtime_environment_segment()
        system_prompt = f"{system_prompt}\n\n{runtime_env}".strip()

        # 方法目录速查段（治「盲猜 MCP 方法名/参数」）：数据源是 capability_call
        # 背后的真路由（_mount_mcp_from_spec 的 methods/input_schema），动态生成。
        # 本服务不做一级工具升级，include_first_class=True 全列；无可列方法返回
        # ""，不占提示词；生成失败不阻断 run。
        if mcp_capability_index:
            try:
                from agent_service_v2.tools import capability_method_catalog

                catalog = capability_method_catalog(mcp_capability_index)
                if catalog:
                    system_prompt = f"{system_prompt}\n\n{catalog}".strip()
            except Exception as exc:  # noqa: BLE001 — 目录注入失败不影响正常调用路径
                logger.warning("[lubricant] capability catalog skipped: {}", exc)

        async def sink(ev) -> None:
            # ev 已是协议帧 dict（agent_event）；顺带累积 final_text（推理只思考
            # 无正文时也要有可回放的最终文本）。
            if ev.get("type") == "agent_event":
                item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                if item.get("type") == "agent_message":
                    reply_text.append(str(item.get("text") or ""))
            await out.put(ev)

        # mapper 全程一个实例：它的 _seq 是 logical_event_id 的发号器，每事件 new
        # 会把 id 重新从 1 开始，导致下游按 id 合并时把不同事件叠成一条。
        mapper = _FrameMapper(sink)

        # 子 agent：注册 spawn_subagent（共享父的 context/stop_event，子事件经
        # out 队列走同一条协议流）。子 agent 的 LLM 调用带 X-Agent-Subagent-Id
        # 头，网关按 request_logs.subagent_id 分开归因用量。
        _register_spawn_subagent_tool(
            tools, llm=llm, context=context, state=state, out=out,
            parent_system_prompt=system_prompt,
        )

        async def on_event(event: dict) -> None:
            t = event.get("type")
            if t == "done":
                # 收口 usage 随 done 帧实时下发（前端 token 卡的数据源）。
                usage = event.get("usage") or {}
                if isinstance(usage, dict) and usage:
                    await out.put({"type": "usage_update", "usage": dict(usage)})
                return
            if t == "error":
                state.stop_reason = "failed"
                await out.put({
                    "type": "error",
                    "message": str(event.get("message") or event.get("data") or "agent error"),
                })
                return
            if t == "question":
                # ask_user：实时帧（前端渲染提问表单），终态由 stopReason 表达。
                state.stop_reason = "question"
                await out.put({"type": "question", "data": event.get("data")})
                return
            await mapper(event)

        async for _item in agent_runner_loop(
            llm,
            system_prompt,
            user_input,
            handler,
            tools.get_schema(),
            max_turns=config.max_turns,
            verbose=False,
            on_event=on_event,
            initial_messages=initial_messages,
            auto_compact=True,
        ):
            pass
    except asyncio.CancelledError:
        state.stop_reason = "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001
        # 凭据/配置错误发生在建桥阶段（早于 agent_loop 的异常收口），必须在这里
        # 兜住成 error 帧：协议约定流一定以 result 帧收口，否则节点端只能看到
        # "流意外结束"。
        state.stop_reason = "failed"
        await out.put({"type": "error", "message": str(exc)})
    finally:
        state.final_text = "".join(reply_text)
        await out.put(None)


async def _run_stream(state: RunState, spec: dict):
    """按 NDJSON 实时下发：每帧到达即 yield，末行 result 收口。"""
    out: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(_drive_stream(state, spec, out))
    try:
        while True:
            frame = await out.get()
            if frame is None:
                break
            yield json.dumps(frame, ensure_ascii=False) + "\n"
    finally:
        if not task.done():
            task.cancel()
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

# ── TODO（D1 协议改造后接） ────────────────────────────────────────────
# MCP 工具级真挂载：当前 _drive 只把 spec.skills / spec.mcpConfig 播报进 system
# prompt（能力索引段）；MCP 方法经 capability_call 的真调用需要 mcp_manager（
# GenericAgent._attach_mcp_tools 那条链，依赖 agent_id 从 agents 表读 principal）。
# D1 节点协议切 WS 后，这里按 spec.mcp_config 直接构造 MCPManager 挂载，不再绕
# agents 表。能力清单的"关掉即不可见"已生效；"关掉即不可调"到 D1 收口。
