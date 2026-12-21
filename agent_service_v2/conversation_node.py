"""节点派发的内置智能体对话轮（provider=lubricant + node_id 非空）。

把一轮 agent 对话经节点控制面派发到节点上运行的 lubricant 服务执行（与任务
派发同一条链路：dispatch_session → send_session_input → follow_session_events），
事件映射回现有 AgentStreamEvent 形状后走 ConversationTurnWriter + conversation_hub，
前端零改动。服务端进程内的 GenericAgent 路径保留为 node_id 为空时的回退（灰度期
双轨并存，确认节点链路稳定后删除进程内分支）。

关键口径：
- 工作目录：dispatch 带 tags.editor_workdir="agents/<agent_id>"，节点侧解析成
  `<work_root>/agents/<agent_id>`（nodes/execution/session.go editor_workdir 分支，
  workspaceOwned=false 不随会话回收）——与 agent 记忆目录语义对齐，多对话共享。
- LLM 凭据：每轮经 session llm 快照下发（endpoint=节点可达的网关基址、apiKey=
  调用者有权使用的网关 Key 明文、model=会话覆盖 or 智能体主模型）。
- mode：一律不透传（_node_mode_satisfies_spec 对非空 mode 要求 EditorCapability，
  lubricant 没有）；auto_approve 语义在服务端会话状态保留，节点侧审批协调器是
  allow-all（聊天固定自动、不弹卡）。
- 节点离线：派发/发送失败直接把占位消息置 error，不回退进程内路径——静默回退
  会产生两份漂移的工作区（服务端 vs 节点），比显式报错更糟。
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# conv_id → 节点会话句柄。进程内簿记（节点侧按 sessionId 幂等 adopt），与
# _CONV_STOPS 同生命周期；重启后靠 dispatch 的 already-exists 收敛重新接管。
_CONV_NODE_SESSIONS: dict[str, str] = {}


async def _llm_payload(
    agent_row: dict,
    conv: dict,
    caller: str | None,
) -> dict:
    """节点 llm 快照：endpoint / apiKey / model。

    endpoint **不再由服务端替节点猜**（旧的 gateway_base_url_for_nodes 启发式
    在跨网段/防火墙部署下必然错配：本次实测把局域网 IP 塞给 Mac，节点 100%
    丢包、模型请求全部静默挂起）。只显式配置（AI_LUBRICANT_GATEWAY_PUBLIC_URL，
    平台对外数据面 origin，与 hello 帧 announce 同源）时下发；为空则由节点侧
    用 hello 帧拿到的自身 gateway origin 兜底（AGENT_COMPOSE_GATEWAY_ORIGIN）。

    apiKey 复用 `_resolve_caller_api_key`（含调用者权限校验，与进程内链路同口径）；
    model = 会话覆盖 > 智能体主模型（与进程内 model_override fork 同源）。
    """
    from user_platform.config import _explicit_gateway_origin

    origin = _explicit_gateway_origin().rstrip("/")
    endpoint = f"{origin}/v1" if origin else ""

    from agent_service_v2.api import _resolve_caller_api_key

    key_id = agent_row.get("main_api_key_id")
    key_row = await _resolve_caller_api_key(int(key_id), caller) if key_id else None
    api_key = str((key_row or {}).get("key") or "")

    model = str(conv.get("model") or "").strip() or str(agent_row.get("main_model") or "").strip()
    return {
        "endpoint": endpoint,
        "apiKey": api_key,
        "model": model,
        "protocol": "chat",
    }


def _node_session_id(conv_id: str) -> str:
    # 节点 sessionId 要可作文件名（session.go sanitizeSessionDir 会再兜一道，但
    # 派发侧就保持干净：conv_id 是 UUID / 数字，截断到字母数字与连字符）。
    safe = "".join(c for c in str(conv_id or "") if c.isalnum() or c == "-").strip("-")
    return f"conv-{safe or 'unknown'}"


async def _ensure_node_session(
    client,
    node_id: str,
    conv_id: str,
    agent_row: dict,
    system_prompt: str,
    llm: dict,
) -> str:
    """派发（或幂等接管）这个对话的节点会话，返回 sessionId。"""
    session_id = _node_session_id(conv_id)
    session: dict[str, Any] = {
        "sessionId": session_id,
        "taskId": "",
        "projectId": str(agent_row.get("project_id") or ""),
        "provider": "lubricant",
        "interactive": True,
        # editor_workdir：工作目录固定到 agents/<agent_id>（不随会话回收）。
        "tags": {"editor_workdir": f"agents/{agent_row.get('id')}"},
        "systemPrompt": str(system_prompt or ""),
        # mode 留空：lubricant 无 EditorCapability，非空 mode 被门禁拒绝。
        "llm": dict(llm),
    }
    resp = await client.dispatch_session(node_id, session)
    if resp.get("accepted") is not True:
        raise RuntimeError(str(resp.get("error") or "node rejected conversation session"))
    got = str(resp.get("sessionId") or resp.get("session_id") or "").strip()
    if not got:
        raise RuntimeError("node did not return a session id")
    _CONV_NODE_SESSIONS[conv_id] = got
    return got


def _map_structured_event(event: dict) -> dict | None:
    """节点 structured 事件（payload=原始帧）→ 对话 AgentStreamEvent。

    payload_json 已由 stream_follow_json 解析成原始帧 dict。帧形状有两层：
    lubricant 服务的 agent_event 帧是 ``{"type":"agent_event","item":{...}}``；
    out-of-band 帧（usage_update/llm_call_retry/compact_status/error）字段直接
    在帧顶层。
    """
    event_type = str(event.get("event_type") or "")
    frame = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    item = frame.get("item") if isinstance(frame.get("item"), dict) else frame
    if event_type == "agent_event" and item:
        it = str(item.get("type") or "")
        if it == "agent_message":
            text = str(item.get("text") or "")
            return {"type": "content", "text": text} if text else None
        if it == "reasoning":
            text = str(item.get("text") or "")
            return {"type": "reasoning", "text": text} if text else None
        if it == "tool_call":
            eid = str(item.get("logical_event_id") or item.get("id") or "")
            name = str(item.get("tool_name") or item.get("title") or "tool")
            phase = str(item.get("phase") or "")
            if phase == "start":
                return {"type": "tool_call", "id": eid, "name": name, "args": item.get("input") or {}}
            # complete / error / 其他终态 → tool_result（data 进工具卡展开区）。
            return {
                "type": "tool_result",
                "id": eid,
                "name": name,
                "data": item.get("output") if item.get("output") is not None else "",
            }
        if it.startswith("subagent_"):
            # 子 agent 事件（lubricant 服务的 spawn_subagent）：原样转成对话的
            # subagent_* 事件，turn_writer.apply_frame 按 subagent_id 归到卡片。
            # 字段与进程内 _run_subagent_task 的 forward 同形。
            out = {
                "type": it,
                "subagent_id": str(item.get("subagent_id") or event.get("subagent_id") or ""),
                "subagent_name": str(item.get("subagent_name") or ""),
            }
            for key in ("task", "text", "name", "args", "data", "summary", "message", "usage"):
                if item.get(key) is not None:
                    out[key] = item[key]
            return out
        return None
    if event_type == "usage_update" and isinstance(item, dict):
        usage = item.get("usage") if isinstance(item.get("usage"), dict) else item
        return {"type": "done", "usage": dict(usage)}
    if event_type == "question" and item:
        # ask_user：节点侧实时提问帧（runner 透传），前端渲染提问表单。
        return {"type": "question", "data": item.get("data")}
    if event_type == "llm_call_retry" and item:
        return {
            "type": "retry",
            "attempt": int(item.get("attempt") or 0),
            "max": int(item.get("max_retries") or 0),
            "reason": str(item.get("message") or ""),
            "delay_ms": int(item.get("retry_delay_ms") or 0),
        }
    if event_type == "compact_status":
        # 压缩状态：第一期透传成 reasoning 提示，不做 UI 级卡片。
        status = str((item or {}).get("status") or "")
        if status == "started":
            return {"type": "reasoning", "text": "[上下文压缩中…]"}
        return None
    if event_type == "error" and item:
        return {"type": "error", "message": str(item.get("message") or "节点执行错误")}
    return None


def _meta_dict(raw: Any) -> dict:
    """agents.metadata JSONB 归一成 dict（asyncpg 无 codec 时可能是 JSON 文本）。"""
    if isinstance(raw, str):
        try:
            import json as _json
            raw = _json.loads(raw)
        except Exception:  # noqa: BLE001 — 坏 JSON 当空，绝不阻断派发
            return {}
    return raw if isinstance(raw, dict) else {}


def _exploratory_agent(agent_row: dict, activated_skills: list) -> bool:
    """判定这是不是探索类任务（单工具可能长时间无帧）。

    判据（任一命中即算）：
    - 智能体名/显示名/描述带「explor/探索」——bootstrap_delivery_squads 的
      explorer-web/android/ios、exploration-leader 都落在这些字段；
    - 智能体 metadata 显式声明角色（task_type/task_kind/role 含 explor/探索）；
    - 本轮激活的技能名含 exploratory（/exploratory-android-session 等斜杠命中）。
    """
    meta = _meta_dict(agent_row.get("metadata"))
    name_blob = " ".join(
        str(agent_row.get(k) or "") for k in ("name", "display_name", "description")
    ).lower()
    if "explor" in name_blob or "探索" in name_blob:
        return True
    role_blob = " ".join(
        str(meta.get(k) or "") for k in ("task_type", "task_kind", "role", "agent_role")
    ).lower()
    if "explor" in role_blob or "探索" in role_blob:
        return True
    for item in activated_skills or []:
        name = getattr(item, "name", None)
        if name is None and isinstance(item, dict):
            name = item.get("name")
        if "exploratory" in str(name or "").lower():
            return True
    return False


def _resolve_turn_silence_timeout(
    conv: dict,
    agent_row: dict,
    activated_skills: list,
) -> tuple[float, str]:
    """轮次静默超时：环境变量 > 任务级配置 > 按任务类型默认（探索 1800 / 普通 900）。

    任务级配置：conv.chat_settings 或 agent metadata 的 ``turn_silence_timeout``
    （秒，正数；异常值忽略）。普通任务一律 900s，行为与旧实现一致。
    """
    env_raw = os.environ.get("LUBRICANT_TURN_SILENCE_TIMEOUT")
    if env_raw:
        try:
            return float(env_raw), f"env LUBRICANT_TURN_SILENCE_TIMEOUT={env_raw}"
        except ValueError:
            logger.warning("[conv-node] invalid %s=%r, ignored", "LUBRICANT_TURN_SILENCE_TIMEOUT", env_raw)

    meta = _meta_dict(agent_row.get("metadata"))
    chat = conv.get("chat_settings") if isinstance(conv.get("chat_settings"), dict) else {}
    for src, raw in (
        ("chat_settings.turn_silence_timeout", (chat or {}).get("turn_silence_timeout")),
        ("agent metadata.turn_silence_timeout", meta.get("turn_silence_timeout")),
    ):
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val, src

    if _exploratory_agent(agent_row, activated_skills):
        return 1800.0, "exploratory task default"
    return 900.0, "default"


async def run_node_conversation_turn(
    *,
    conv: dict,
    conv_id: str,
    assistant_msg_id: int,
    user_input: str,
    caller: str | None,
    agent_row: dict,
    effective_system_prompt: str,
    initial_messages: list[dict],
    mode: str | None,
    on_event: Callable[[dict], Awaitable[None]],
    max_turns: int | None,
) -> None:
    """跑一轮节点派发的对话。异常一律向上抛（调用方负责终态落库与 end 事件）。"""
    from user_platform.node_client import get_local_node_client

    node_id = str(agent_row.get("node_id") or "").strip()
    if not node_id:
        raise RuntimeError("agent has no node_id; node conversation path not applicable")

    llm = await _llm_payload(agent_row, conv, caller)
    if not llm["apiKey"] or not llm["model"]:
        raise RuntimeError(
            "Agent 未绑定可用的网关 API Key/模型，无法在节点上执行（请检查智能体的秘钥与模型配置）"
        )

    client = get_local_node_client()

    # 技能激活：/名字 命中的条目以「名字+说明」文本拼进本轮最后一条 user 消息。
    # 节点工作区没有服务端的 memory/skill 物化文件，正文 file_read 不可用——
    # mode="node" 让注入文案改写成「正文在服务端，此环境不可读；按描述执行」，
    # 而不是给一个必然 404 的 file_read 指引。
    agent_id = agent_row.get("id")
    activated: list = []
    try:
        from agent_service_v2.skill_slash import (
            append_to_last_user,
            build_skill_message_suffix,
            collect_activated_skills,
        )

        activated = await collect_activated_skills(
            agent_id=int(agent_id) if agent_id else None,
            mcp_user_id=agent_row.get("mcp_user_id"),
            current_text=user_input,
        )
        append_to_last_user(
            initial_messages,
            build_skill_message_suffix(activated, mode="node"),
        )
    except Exception as exc:  # noqa: BLE001 — 技能推导失败不影响本轮发送
        logger.warning("[skill] activation failed agent=%s: %s", agent_id, exc)

    # mode 字段：仅保留会话状态语义（服务端已写 conversation_state），不透传节点。
    _ = mode

    session_id = await _ensure_node_session(client, node_id, conv_id, agent_row, effective_system_prompt, llm)

    # 事件回流：**先建订阅再投递**——follow 的 sink 从绑定时刻开始收，先 send 后
    # bind 会丢掉本轮开头的事件（甚至终帧）。消费跑在独立 task 里，投递延后一拍。
    #
    # 对齐 GA 进程内路径的防丢/收口语义（2026-11-12）：
    # * 静默超时：轮次静默 N 秒（默认 15 分钟）无任何事件 → error 收口，绝不
    #   无限等待一个永远不来的终态帧；
    # * 断流重订阅：follow 流结束但没收到终态（WS 抖动/节点重连）→ 重订阅
    #   最多 2 次继续消费（轮次若仍在跑能续上）；仍无终态 → error 收口；
    # * 逐帧隔离：单帧处理异常只记日志，绝不打断消费循环（坏帧不能吃掉终态）；
    # * 成功收口显式发 done（GA 语义：done 是 run_status 的终态收敛点，end 不
    #   映射状态——缺 done 会让底部状态条停在「思考中」）。
    consume_started = asyncio.Event()
    # 帧闸门：订阅已建、但 turn_start 还没抛出时先扣住到达的帧，保证前端流里
    # turn_start 恒为首帧（快节点/本地桩可能在投递前就有积压帧）。
    turn_ready = asyncio.Event()
    turn_error: list[str] = []
    # 节点每次模型调用后会有一帧 usage_update（agent_loop 的 done 帧映射而来），
    # 它已经承担了「本轮 done」的语义（带 usage/model）。进程内路径一轮只发一个
    # done，这里同样只发一个：收到过 usage_update 就不再补裸 done。
    done_emitted = False
    # 静默超时：环境变量 > 任务级配置（chat_settings / agent metadata 的
    # turn_silence_timeout）> 探索类任务 1800s > 普通任务 900s。探索/测试任务
    # 单个长工具（装 APK、等 WDA、深链冷启动）可能十几分钟无帧，15 分钟会被误判。
    silence_timeout, silence_source = _resolve_turn_silence_timeout(conv, agent_row, activated)
    logger.info(
        "[conv-node] silence timeout %.0fs (%s) conv=%s agent=%s",
        silence_timeout, silence_source, conv_id, agent_row.get("id"),
    )
    max_reattach = 2

    async def _safe_emit(ev: dict) -> None:
        """终态帧的 on_event：广播/落库失败不能把终态判断一起吃掉。

        普通帧由 _consume_once 的逐帧隔离兜住；但终态分支必须在 on_event 抛错时
        仍然返回 True——否则消费循环以为自己还在等，重新订阅后等不到任何帧，
        一路挂到静默超时（前端那条气泡就卡在「思考中」）。
        """
        try:
            await on_event(ev)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[conv-node] terminal on_event failed %s: %s", session_id, exc)

    async def _handle_event(event: dict) -> bool:
        """处理一帧；返回 True = 轮次终态已到（可收口）。"""
        nonlocal done_emitted
        kind = str(event.get("kind") or "")
        if kind == "structured":
            event_type = str(event.get("event_type") or "")
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            # stream 会话每轮的终态是 agent_turn_completed（runtime 的 result
            # 帧；pb 层 result 只在 runtime 进程退出时才发——等它 = 永远挂起）。
            if event_type == "agent_turn_completed":
                stop_reason = str(payload.get("status") or "")
                if stop_reason not in ("completed", ""):
                    turn_error.append(f"节点执行未完成：{stop_reason}")
                    await _safe_emit({"type": "error", "message": turn_error[-1]})
                return True
            if event_type == "error":
                turn_error.append(str(payload.get("message") or "节点执行错误"))
                await _safe_emit({"type": "error", "message": turn_error[-1]})
                return True
            mapped = _map_structured_event(event)
            if mapped is not None:
                # done 帧带 model：ConversationTurnWriter 用它补 context_window
                #（否则 token 详情显示「上限未知」），与进程内 done 帧同形状。
                if mapped.get("type") == "done" and not mapped.get("model"):
                    mapped["model"] = llm.get("model") or ""
                if mapped.get("type") == "done":
                    done_emitted = True
                await on_event(mapped)
            return False
        if kind == "output":
            # stderr/stdout 原始流：runtime 诊断输出，不进对话流，落日志留痕。
            text = str(event.get("text") or "").strip()
            if text:
                logger.debug("[conv-node] runtime output %s: %s", session_id, text[-300:])
            return False
        if kind == "result":
            # runtime 进程退出（异常场景兜底）。
            if event.get("success") is False:
                turn_error.append(str(event.get("error") or "节点执行失败"))
                await _safe_emit({"type": "error", "message": turn_error[-1]})
            return True
        return False

    async def _consume_once() -> bool:
        """消费一段订阅，直到终态（True）或流结束/静默超时（False）。"""
        agen = client.follow_session_events(session_id)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(agen.__anext__(), timeout=silence_timeout)
                except StopAsyncIteration:
                    return False
                except asyncio.TimeoutError:
                    turn_error.append(f"节点轮次静默超时（{int(silence_timeout)}s 无事件）")
                    await _safe_emit({"type": "error", "message": turn_error[-1]})
                    return True
                await turn_ready.wait()  # turn_start 未抛出前不开闸
                try:
                    if await _handle_event(event):
                        return True
                except Exception as exc:  # noqa: BLE001 — 坏帧不能中断消费
                    logger.warning("[conv-node] event handling failed %s: %s", session_id, exc)
        finally:
            try:
                await agen.aclose()
            except Exception:  # noqa: BLE001
                pass

    async def _consume():
        consume_started.set()
        for attempt in range(1 + max_reattach):
            if await _consume_once():
                return
            if attempt < max_reattach:
                logger.warning(
                    "[conv-node] follow stream ended without terminal (attempt %s), resubscribing %s",
                    attempt + 1, session_id,
                )
                await asyncio.sleep(1.0)
        turn_error.append("节点事件流中断（未收到轮次结束信号）")
        await _safe_emit({"type": "error", "message": turn_error[-1]})

    consume = asyncio.create_task(_consume())
    try:
        await asyncio.wait_for(consume_started.wait(), timeout=2.0)
        await asyncio.sleep(0.3)  # 给 bind_sink 完成的余量
        await on_event({"type": "turn_start"})
        turn_ready.set()

        # 本轮输入：节点 human_message 的 text 是唯一 prompt 通道（stream_executor 的
        # turn 帧只有 message/model/mode/llm，没有 messages 字段）。历史以文本块内联，
        # 末条 user（可能已带技能后缀）单独放块外，避免块内重复出现。
        # 注：lubricant_service 已支持 spec.messages 协议扩展，但 runtime 的 turn 帧
        # 不透传它（nodes/execution/stream_executor.go deliver 只带 text/model/mode/llm），
        # 所以实时路径走的是这里的内联渲染；协议扩展留给 runner 升级后的直通。
        history_block = _render_history_block(initial_messages[:-1] if initial_messages else [])
        turn_text = f"{history_block}\n\n{user_input}" if history_block else user_input

        # 幂等键：断线重投时节点按 (messageId, attempt) 去重，同一轮绝不执行两次
        # （GA 任务链路 task_message 的同一协议）。
        resp = await client.send_session_input(
            session_id,
            "human_message",
            turn_text,
            model=llm["model"],
            llm=dict(llm),
            client_message_id=f"conv-{conv_id}-{assistant_msg_id}",
            delivery_attempt=1,
        )
        if resp.get("accepted") is not True:
            raise RuntimeError(str(resp.get("error") or "node rejected conversation turn"))
        await consume
    except asyncio.CancelledError:
        consume.cancel()
        raise
    finally:
        if not consume.done():
            consume.cancel()

    # 成功收口：显式 done 事件把 run_status 收敛到「等待输入」（GA 语义：end 帧
    # 不映射状态，done 才是终态收敛点——缺它状态条会停在「思考中/处理中」）。
    #
    # end 帧**不在这里发**：调用方先落终态（update_message status=done/error）再
    # publish end，与进程内路径同序。先 end 后落库会让订阅端收到收口就重拉消息，
    # 读到的还是 streaming 旧行——前端那条气泡于是永远停在「思考中」。
    if not turn_error and not done_emitted:
        await _safe_emit({"type": "done"})
    return turn_error[0] if turn_error else None


def _render_history_block(messages: list[dict]) -> str:
    """把 OpenAI 线历史渲染成 prompt 内联块（runner 不透传 messages 时的兜底）。

    system/tool 消息对节点侧没有独立通道，统一压成带角色前缀的文本；末条 user
    由调用方拼在块后。长度失控由 auto_compact（节点侧）兜底——第一期内联足够。
    """
    lines: list[str] = []
    for m in messages or []:
        role = str(m.get("role") or "")
        content = m.get("content")
        if isinstance(content, list):
            content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        content = str(content or "").strip()
        if not content:
            continue
        if role == "system":
            lines.append(f"[系统] {content}")
        elif role == "user":
            lines.append(f"[用户] {content}")
        elif role == "assistant":
            lines.append(f"[助手] {content}")
        elif role == "tool":
            lines.append(f"[工具结果] {content}")
    if not lines:
        return ""
    return "[对话历史（时间序）]\n" + "\n".join(lines)


async def abort_node_conversation(conv_id: str) -> bool:
    """停止节点路径的对话轮：发 cancel 帧（节点 → runner abort → /lubricant/cancel）。

    会话句柄缺失（重启后）返回 False，调用方走对账兜底。
    """
    session_id = _CONV_NODE_SESSIONS.get(conv_id)
    if not session_id:
        return False
    try:
        from user_platform.node_client import get_local_node_client

        client = get_local_node_client()
        resp = await client.send_session_input(session_id, "cancel")
        return resp.get("accepted") is True
    except Exception:  # noqa: BLE001 — 停止尽力而为
        return False
