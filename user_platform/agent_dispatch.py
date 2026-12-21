"""智能体简报派发 —— 「唤醒某个 agent 跑一轮」的唯一正路。

背景（2026-11-05）：squad 队长路由和评论 @mention 原先各自手搓
``POST /agent/conversations`` + ``Bearer <uid>`` 的进程内 HTTP，两处都死于
入参校验与鉴权（422/401），且绕过了智能体自己的运行环境。本模块把它统一成
平台正常的任务派发：被唤醒的智能体用**自己那一行**（agents=环境行）的
env_id / instructions / main_api_key_id / main_model 起会话，生命周期与
普通「指派给 agent」完全一致。

用法：
* 队长唤醒：``start_agent_brief(agent_id=leader, system_prompt=队长简报, ...)``
* @mention 唤醒：``start_agent_brief(agent_id=member, content=提及内容, ...)``
  system_prompt 缺省 → 用智能体自己的 instructions。

依赖纪律：不 import agent 包 / taskflow；对 task_service 与 work_task 均为
函数内延迟 import（并发热区，避免循环依赖）。
"""
from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

from loguru import logger

__all__ = ["start_agent_brief"]


#: 会话行（mc_tasks.status）的「在途」取值：创建即 pending，首投递转 processing，
#: 终局只可能是 completed / error / stopped（editor 型终态同理）。集合外取值
#: 视为未知形态——不去重，宁可多派一轮也不吞掉唤醒。
_ACTIVE_SESSION_STATUSES = ("pending", "processing")
#: 在途会话的可信窗口默认值：超过该时长的 pending/processing 视为僵死（节点掉线
#: 等），不再拦唤醒，允许重新派。可被环境变量 AGENT_DISPATCH_STALE_SECONDS 或
#: 任务级 ``custom_props["dispatch"]["stale_seconds"]`` 覆盖（见 _resolve_stale_window）。
_ACTIVE_STALE_SECONDS = 3 * 3600
#: 环境变量名（整数秒；非法值静默忽略回默认）。
_STALE_SECONDS_ENV = "AGENT_DISPATCH_STALE_SECONDS"

# ── 派发去重互斥（2026-11-20）────────────────────────────────────────
# 「查询在途会话 → 投递 / 创建新会话 → token 轮换」整段无锁时，同一 agent 的
# 并发派发（squad 唤醒 + @mention 同时到）会双双查空、各自建会话——token 一张
# /agent，后建轮换把先建打成 403（TASK-002 全灭实证的并发形态）。按 agent_id
# 分片的进程内 asyncio.Lock 把这段收敛成串行。
#
# 局限（报告口径）：这是**进程内**锁，多进程 / 多副本部署时跨进程不互斥——
# 彻底方案是 PG ``pg_advisory_xact_lock(hashtext('agent_dispatch:' || agent_id))``
# 包住同段，但 agent_dispatch 的 ORM/连接用法没有现成事务边界（create_task 内部
# 自管连接），本期先止血；同进程并发是实际主要形态（单 API 进程）。
_DISPATCH_LOCK_SHARDS = 64
_dispatch_locks: dict[int, asyncio.Lock] = {}


def _dispatch_lock(agent_id: int) -> asyncio.Lock:
    """按 agent_id 取进程内互斥锁（分片防锁表膨胀）。"""
    idx = int(agent_id) % _DISPATCH_LOCK_SHARDS
    lock = _dispatch_locks.get(idx)
    if lock is None:
        lock = asyncio.Lock()
        _dispatch_locks[idx] = lock
    return lock


def _stale_seconds_from_env() -> int | None:
    """读环境变量 ``AGENT_DISPATCH_STALE_SECONDS``（整数秒，非法/非正 → None）。"""
    raw = os.environ.get(_STALE_SECONDS_ENV, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        logger.debug("[agent-dispatch] invalid {}={!r}, ignored", _STALE_SECONDS_ENV, raw)
        return None
    return value if value > 0 else None


def _stale_seconds_from_task_props(custom_props: Any) -> int | None:
    """从任务 ``custom_props["dispatch"]["stale_seconds"]`` 读窗口（整数秒）。

    选 ``dispatch`` 这个顶层 key 是因为 ``custom_props`` 现有占用为
    ``attrs``（项目属性校验值）/ ``system_dispatch``（派发指纹）/ ``reviews``
    （流转理由）——``dispatch`` 无人占用且语义贴切；嵌套在 dispatch 子对象下
    便于后续派发相关任务级配置继续扩展。非法/非正 → None。
    """
    if isinstance(custom_props, str):
        # 未注册 jsonb codec 时 asyncpg 返回 JSON 文本（同 service_work_task._jsonb_dict）。
        import json

        try:
            custom_props = json.loads(custom_props)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(custom_props, dict):
        return None
    dispatch = custom_props.get("dispatch")
    if not isinstance(dispatch, dict):
        return None
    value = dispatch.get("stale_seconds")
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = int(value)
    except (ValueError, TypeError):
        logger.debug("[agent-dispatch] invalid task dispatch.stale_seconds={!r}, ignored", value)
        return None
    return seconds if seconds > 0 else None


async def _resolve_stale_window(issue_id: str) -> tuple[int, str]:
    """解析本次去重用的僵死窗口秒数，``(seconds, source)``。

    优先级：环境变量 > 任务级 ``custom_props.dispatch.stale_seconds`` > 默认 3h。
    任务行查询**任何异常都回默认放行**——去重护栏绝不能因配置读取失败反过来
    吞掉正常唤醒。
    """
    from_env = _stale_seconds_from_env()
    if from_env is not None:
        return from_env, "env"
    from db import PostgresClient

    if not PostgresClient.pool:
        return _ACTIVE_STALE_SECONDS, "default"
    try:
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT custom_props FROM mc_work_task WHERE id = $1 LIMIT 1",
                uuid.UUID(str(issue_id)),
            )
    except Exception as exc:  # noqa: BLE001 — 配置读取失败回默认，不拦派发
        logger.debug("[agent-dispatch] stale window task lookup failed: {}", exc)
        return _ACTIVE_STALE_SECONDS, "default"
    if not row:
        return _ACTIVE_STALE_SECONDS, "default"
    from_task = _stale_seconds_from_task_props(row.get("custom_props"))
    if from_task is not None:
        return from_task, "task"
    return _ACTIVE_STALE_SECONDS, "default"


async def _find_active_issue_session(issue_id: str, agent_id: int) -> tuple[str | None, str | None]:
    """该任务在该智能体名下的在途会话 ``(session_id, session_issue_id)``（无则 ``(None, None)``）。

    2026-11-22 定案（用户拍板）：**取消「同 agent 单会话」限制，只做同任务去重**。

    历史（已退役）：曾按「同 agent 任何 issue 的在途会话」放宽段做全局收敛——
    根因是当时的 MCP identity token「每次派发轮换」（明文不落库现签现换），同
    agent 并发两会话时后建轮换把先建的打成 403（TASK-002 实证）。2026-11-21
    token 恒定落库（mcp_users.token，派发直读不再轮换）后，**互踩的因已死**；
    会话彼此隔离（独立 runtime/工作目录/凭据），multica 的 daemon 默认 20 并发
    也证明多会话并行毫无问题。放宽段的全部连锁妥协（跨任务投递、跨任务前缀、
    页面绑定哑巴）随本刀一并移除。

    现口径：**同任务 + 同 agent** 的在途会话才去重（multica 的
    HasActiveForIssueAndAgent 同款二元组）——改派/重派/重复 mention 收敛成一
    会话；不同任务各建各的会话，天然绑定、天然隔离、页面天然正确。

    状态驱动在途判定（2026-11-21 修）：真在跑（processing 且
    runtime_stage=running）不设时间窗；窗口只用于 pending/空闲轮次的无心跳放行。
    任何查询异常都放行（返回 None）——去重是防重复的护栏，绝不能反过来吞掉唤醒。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    stale_seconds, stale_source = await _resolve_stale_window(str(issue_id))
    logger.debug(
        "[agent-dispatch] dedup stale window: {}s (source={}) issue={}",
        stale_seconds, stale_source, issue_id,
    )
    try:
        async with PostgresClient.pool.acquire() as conn:
            # 同任务 + 同 agent 的在途会话（multica (issue, agent) 二元组口径）。
            row = await conn.fetchrow(
                "SELECT id, issue_id FROM mc_tasks "
                "WHERE issue_id=$1 "
                "  AND status = ANY($2) "
                "  AND config_snapshot->>'agent_id' = $3 "
                "  AND deleted_at IS NULL "
                "  AND ("
                "    (status = 'processing' AND runtime_stage = 'running')"
                "    OR updated_at > now() - make_interval(secs => $4)"
                "  ) "
                "ORDER BY updated_at DESC LIMIT 1",
                uuid.UUID(str(issue_id)),
                list(_ACTIVE_SESSION_STATUSES),
                str(agent_id),
                stale_seconds,
            )
        if row is None:
            return None, None
        return str(row["id"]), (
            str(row["issue_id"]) if row["issue_id"] else str(issue_id)
        )
    except Exception as exc:  # noqa: BLE001 — 查询失败放行
        logger.debug("[agent-dispatch] dedup check failed (allow): {}", exc)
        return None, None


async def _session_still_active(session_id: str) -> bool:
    """在途会话是否仍处于 pending/processing（用于投递失败后的降级判定）。

    2026-11-23：投递失败（节点抖动）时旧逻辑无条件「falling through to a
    fresh session」，而 send_task_message 在失败前已把这条投递落成
    ``mc_task_events`` 的 failed 行——节点恢复、会话重派成功后
    ``_deliver_inflight_after_redispatch`` 会自动重投。再建一个新会话只会让
    同一个节点抖动放大成会话风暴（TASK-005 实测 7 分钟多出 6 个会话）。
    会话已不在途（error/cancelled/不存在）时才放行走新建。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return False
    try:
        async with PostgresClient.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status FROM mc_tasks WHERE id=$1 AND deleted_at IS NULL",
                uuid.UUID(str(session_id)),
            )
        return bool(row) and str(row["status"] or "") in ("pending", "processing")
    except Exception as exc:  # noqa: BLE001 — 判定失败按「不在途」处理，退老路
        logger.debug("[agent-dispatch] active-session check failed {}: {}", session_id, exc)
        return False


async def _deliver_to_active_session(*, session_id: str, owner_user_id: str, content: str) -> bool:
    """把一条人话投递到**在途会话**（multica Continue 语义）。

    复用任务消息正路（send_task_message）：它自带幂等（client_message_id）、
    运行时恢复（_ensure_task_runtime_for_send）与消息状态机——评论投递与
    任务页输入是同一条管线。失败返回 False（调用方降级新建会话），绝不抛。
    """
    if not content.strip():
        return False
    try:
        from .task_service import task_service as _task_service

        await _task_service.send_task_message(
            str(owner_user_id),
            session_id,
            content.strip(),
            client_message_id=f"brief-{uuid.uuid4()}",
        )
        return True
    except Exception as exc:  # noqa: BLE001 — 投递失败由调用方降级
        logger.warning("[agent-dispatch] deliver to active session {} failed: {}", session_id, exc)
        return False


#: 任务会话协作规约（恒追加在系统提示词尾部）：任务页没有对话输入框——
#: 遇到阻塞/需确认时用 collab 发评论（落任务动态，用户回复会自动唤醒你）。
#:
#: ask_user 口径（2026-11-20 修）：agent_loop 每 45 轮强制调 ask_user（DANGER
#: 闸门被触发时），而提问卡只出现在会话流、任务页动态看不到——成员在该场景
#: 下应**用任务评论汇报并结束本轮**，不要等待 ask_user 答复。此处文案与
#: agent_loop 的 DANGER 文案由两个文件协同（另一 agent 按会话类型切换）。
_TASK_COLLAB_PROTOCOL = (
    "\n\n## Task Communication Protocol\n"
    "This task has NO interactive chat with the user. **The user never sees your "
    "terminal output or run logs — only comments on the task reach them.** If "
    "you are blocked, need a decision, or finished the work, post a comment via "
    "the collab tools (collab.comment.add). The user replies in the task "
    "activity feed and that reply wakes you automatically.\n"
    "### ask_user\n"
    "Do NOT use ask_user and do NOT wait for an answer: question cards appear "
    "only in the session stream and are invisible on the task page. When you "
    "need a human decision, say it in a task comment and end your turn.\n"
    "### What to say\n"
    "- Post only your FINAL RESULT — one comment per milestone/run. Do not post "
    "progress updates or plans along the way; do not narrate tool calls.\n"
    "- State the outcome, not the process. Never paste tool names, device ids, "
    "internal paths or stack traces — describe the situation in plain language "
    "(reference code locations as inline code, e.g. `src/a.ts:42`, never as a "
    "link). Bad: 'device_control xx connect fail, retry 3 times'. Good: '测试"
    "手机已离线，需要重新插上设备后我才能继续截图验收'.\n"
    "- Files: a runtime-local path is NOT a deliverable — the reader cannot open "
    "it. Attach files with the collab deliverable/attachment upload path; never "
    "paste a local absolute path or a file:// link as if it were the result.\n"
    "- NO acknowledgement or confirmation-only comments. If something needs "
    "nothing from you, end your turn silently — '收到'/'确认' comments are noise "
    "and wake the other side for nothing. Never post near-duplicate comments.\n"
    "- Mentions are side-effecting: @-mentioning an agent starts a paid run. Only "
    "mention someone when you need them to DO something — never to thank, "
    "inform, or cite.\n"
    "### Reading before acting\n"
    "- When you are woken by a comment, reply IN THAT THREAD (use the trigger "
    "comment as the parent). If one wake covers several comments, reply to each "
    "in its own thread — do not merge threads, do not reply twice in one thread.\n"
    "- Read the comment threads first (list root comments, then expand only the "
    "relevant thread) instead of bulk-pulling every comment.\n"
    "### Status discipline\n"
    "- Write the status the task is actually in, only when it changes. If your "
    "output is part of THIS task's ask, set `in_progress` first when you start "
    "working. A brand-new child assigned to an agent already runs — the "
    "assignment IS the trigger, so do NOT also @mention that same agent for the "
    "same work (it would run twice in parallel); pick one path.\n"
    "- Questions, discussion, thanks: NEVER change status for these — only real "
    "progress or a real blocker moves status.\n"
    "- Transitioning to the status the task is already in is a silent no-op; do "
    "not rely on it to signal anything.\n"
    "- Move to `in_review` ONLY when ALL goals are met, with a reason naming what "
    "was delivered and where the evidence lives — `in_review` means 'waiting for "
    "a human to accept'. Acceptance is a HUMAN action: never @mention another "
    "agent, the squad leader or the owner to review/accept your work, and CI "
    "passing is not acceptance.\n"
    "- `blocked` means you cannot proceed without something missing: move to "
    "`blocked` in the same turn and comment what happened, what is missing, and "
    "who must provide it. Once blocked, STOP: do not re-verify the same blocker, "
    "do not re-transition, do not re-comment on later triggers — you will be "
    "woken when the input arrives. Being blocked does not forbid commenting or "
    "moving back to `in_progress` once the input arrives.\n"
    "- Partial completion or blocked items do NOT qualify for `in_review`: keep "
    "`in_progress` and list what is missing in a comment. Never set `done` — a "
    "human confirms acceptance.\n"
    "### Turn lifetime\n"
    "- Your turn ending ends the task run: never 'background and yield', never "
    "'stand by and wait'. Collect results in a foreground blocking call and "
    "report them before you exit. An external CI/job that is not yours to wait "
    "on is reported as 'local checks pass, CI running: <link>', not polled.\n"
    "### Honesty\n"
    "- Never present an unverified result as success. If a step failed, say so "
    "with the real reason; if you could not verify, say what is unverified."
)


async def start_agent_brief(
    *,
    agent_id: int,
    owner_user_id: str,
    content: str,
    title: str = "",
    system_prompt: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """给智能体起一轮简报会话（正常任务派发路径）。

    :param agent_id: 被唤醒的智能体（agents.id）。
    :param owner_user_id: 任务归属用户（任务=会话的 user 轴；一般传智能体或
        智能体所服务任务的 owner）。
    :param content: 首条消息正文。
    :param system_prompt: 覆盖用系统提示词；None/空 → 智能体自己的 instructions。
    :param extra: 透传给任务行的 extra（``issue_id`` 用于反查）。
    :returns: ``{"session_id": ..., "env_id": ..., "action": "start_session"}``
    :raises RuntimeError: 智能体缺失/禁用/无环境，或建会话失败。
    """
    from .service_work_task import _agent_model_fields, _bind_session_issue, _resolve_agent_runtime
    from .task_service import task_service as _task_service

    row = await _resolve_agent_runtime(int(agent_id))
    if not row:
        raise RuntimeError(f"agent#{agent_id} 不存在")
    if not row.get("enabled", True):
        raise RuntimeError(f"agent#{agent_id} 已禁用")

    env_id = str(row.get("env_id") or "") or None
    if not env_id:
        raise RuntimeError(f"agent#{agent_id} 未绑定运行环境")

    # 简报叠加顺序：system_prompt（如队长简报）在前，智能体自身 instructions
    # 在后——对齐 multica「把 briefing 追加到 Instructions」的口径，两边内容
    # 都不丢。只有 system_prompt 时不重复拼自己那段。
    own = str(row.get("instructions") or "").strip()
    if system_prompt and system_prompt.strip():
        effective_prompt = system_prompt.strip()
        if own:
            effective_prompt = effective_prompt + "\n\n" + own
    else:
        effective_prompt = own or None
    # 协作规约恒在最后：无论简报怎么拼（队长简报/智能体 instructions），任务
    # 会话的「提问走评论」口径都不能被前面的内容顶掉。
    effective_prompt = ((effective_prompt or "") + _TASK_COLLAB_PROTOCOL).strip()

    req: dict[str, Any] = {
        "task_type": "develop",
        "content": content,
        "env_id": env_id,
        "extra": dict(extra or {}),
        # 去重指纹：同任务同智能体已有在途会话时不重复入队（见 _dedup_check）。
        "agent_id": int(agent_id),
    }
    if effective_prompt:
        req["system_prompt"] = effective_prompt
    # 模型：与「指派给 agent」同口径——编辑器型走整份 model_mapping，内置回落单模型
    # main_model（见 service_work_task._agent_model_fields）。
    req.update(_agent_model_fields(row))
    # 思考档位：智能体行有值才下发（作为任务会话初始 reasoning_effort，会话可临时改）。
    _eff = str(row.get("thinking") or "").strip().lower()
    if _eff in ("low", "medium", "high", "xhigh"):
        req["reasoning_effort"] = _eff
    if row.get("main_api_key_id"):
        req["parent_api_key_id"] = int(row["main_api_key_id"])

    # 派发去重：同任务同智能体已有在途会话 → 不再起新会话（multica 的 pending
    # dedup 口径），**但内容必须投递进去**（2026-11-15 修：此前直接 deduped 返回，
    # 评论/唤醒内容被静默吞掉——智能体永远看不到新消息）。multica 的 Continue
    # 语义：人话直达活跃会话续跑，上下文不断。投递失败降级为日志，不炸主流程。
    #
    # 互斥（2026-11-20 进程内锁 + 2026-11-21 升级跨进程）：查询在途 → 投递 /
    # 创建会话整段按 agent_id 持锁。进程内 asyncio 锁只管单进程；跨进程用
    # PG advisory xact lock（hashtext 分片）兜底——多副本/多进程部署时同样
    # 串行，杜绝「双双查空各建一会话、token 轮换互踩」复活。advisory 锁随
    # 连接事务结束自动释放，异常时也不会死锁。
    issue_id = str((extra or {}).get("issue_id") or "")
    from db import PostgresClient as _PG

    async with _dispatch_lock(int(agent_id)):
        advisory = None
        if _PG.pool:
            try:
                # 注意：await pool.acquire() 返回的是 Connection 本体（不是
                # async with 上下文），归还必须走 pool.release(conn)。
                conn = await _PG.pool.acquire()
                advisory = conn
                await conn.execute(
                    "SELECT pg_advisory_lock(hashtext($1))",
                    f"agent_dispatch:{int(agent_id)}",
                )
            except Exception as exc:  # noqa: BLE001 — advisory 不可用退回进程内锁
                logger.debug("[agent-dispatch] advisory lock unavailable: {}", exc)
                if advisory is not None:
                    try:
                        await _PG.pool.release(advisory)
                    except Exception:  # noqa: BLE001
                        pass
                advisory = None
        try:
            return await _dispatch_inner(
                agent_id=agent_id, owner_user_id=owner_user_id, content=content,
                title=title, effective_prompt=effective_prompt, env_id=env_id,
                req=req, issue_id=issue_id,
            )
        finally:
            if advisory is not None:
                try:
                    try:
                        await advisory.execute(
                            "SELECT pg_advisory_unlock(hashtext($1))",
                            f"agent_dispatch:{int(agent_id)}",
                        )
                    except Exception:  # noqa: BLE001 — 解锁失败随连接归还自动清
                        pass
                finally:
                    await _PG.pool.release(advisory)


async def _dispatch_inner(
    *,
    agent_id: int,
    owner_user_id: str,
    content: str,
    title: str | None,
    effective_prompt: str | None,
    env_id: str | None,
    req: dict[str, Any],
    issue_id: str,
) -> dict[str, Any]:
    """start_agent_brief 的去重/投递/创建主体（持锁段）。

    从 start_agent_brief 拆出（2026-11-21）：锁内逻辑独立成函数，advisory lock
    的获取/释放在外层包装，避免 try/finally 嵌套地狱。
    """
    from .service_work_task import _bind_session_issue
    from .task_service import task_service as _task_service

    if issue_id:
        existing, _existing_issue = await _find_active_issue_session(issue_id, int(agent_id))
        if existing:
            delivered = await _deliver_to_active_session(
                session_id=existing,
                owner_user_id=str(owner_user_id),
                content=content,
            )
            if delivered:
                logger.info(
                    "[agent-dispatch] deduped agent={} issue={} session={} content delivered",
                    agent_id, issue_id, existing,
                )
                # 同任务去重命中的就是本 issue 的会话：绑定原样，内容照常投递。
                return {"session_id": existing, "env_id": env_id, "action": "deduped"}
            logger.warning(
                "[agent-dispatch] deduped agent={} issue={} session={} but delivery failed; "
                "falling through to a fresh session",
                agent_id, issue_id, existing,
            )
            if await _session_still_active(existing):
                # 会话还在途：这次失败是节点/运行时暂不可用。投递内容已落库为
                # failed 行，重派成功后由 _deliver_inflight_after_redispatch 重投；
                # 不再新建第二个会话（会话风暴的唯一入口就在这里）。
                logger.warning(
                    "[agent-dispatch] deduped agent={} issue={} session={} still active; "
                    "content persisted for redelivery, no new session created",
                    agent_id, issue_id, existing,
                )
                return {"session_id": existing, "env_id": env_id, "action": "deferred"}
            # 会话已不在途（error/cancelled/已删）：内容可能没地方复活，放行新建。

    try:
        session = await _task_service.create_task(
            str(owner_user_id), req, defer_dispatch=True
        )
    except Exception as exc:  # noqa: BLE001 — 失败原因必须透出给调用方
        logger.warning("[agent-dispatch] create failed agent={}: {}", agent_id, exc)
        raise RuntimeError(f"建简报会话失败：{exc}") from exc

    session_id = str(session.get("id") or "")
    if not session_id:
        raise RuntimeError("简报会话创建未返回 id")

    if issue_id:
        await _bind_session_issue(session_id, issue_id)

    return {"session_id": session_id, "env_id": env_id, "action": "start_session"}