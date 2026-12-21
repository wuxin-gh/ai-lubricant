"""任务唤醒规则服务层 —— 规则 CRUD + 内置供给 + 事件执行器（最小可行版）。

对齐 multica Issue wakeups 的最小形态：

* per-task 规则（``mc_work_task_wakeup``）：``subtasks_finished`` 是**系统内置**
  规则（首次拆子任务时自动播种；instruction 可被人改——PATCH 端点不进 MCP，
  agent 自然改不了）；``task_status_change`` / ``comment_reply`` 本期可建、
  触发源未接线（执行器只消费 ``subtasks_finished``）。
* 事件 = 子任务进终态（``service_work_task.transition`` 调用点）：匹配规则 →
  终态/backlog 守卫（backlog 记 ``pending_fire``、离开 backlog 补跑一次）→
  冷却窗防抖 → 拼「自上次唤醒以来的子任务状态变化摘要」→ 按 assignee 路由
  （agent → ``agent_dispatch.start_agent_brief``；squad → service_squad 的
  leader 派发内部链路，失败回退公开入口 ``assign_to_squad``；member →
  ``service_collab.activity_notify``）。
* 触发后更新 ``last_fired_at`` / ``last_fire_summary``（子任务状态快照 +
  当日计数） / ``fire_count``。

与 transition 旧硬编码路径的等价约定（接线点见 ``service_work_task.transition``）：
``has_active_rule`` 为 True（任务有 enabled 的 subtasks_finished 规则）→ 事件
归规则层所有，守卫拦截（冷却/终态/backlog/无增量）**不**回退旧路径——那正是
规则要表达的语义；``has_active_rule`` 为 False（存量任务没有规则/执行器不可用/
异常）→ 旧硬编码 squad 唤醒兜底，行为与改造前完全一致。

防环：四层兜底（单规则当日 20 次上限、冷却窗 300s、终态/backlog 守卫、
``agent_dispatch`` 在途会话去重）之上，本版本补**触发链防环**（对标 multica
「触发链第三次经过同一规则且中间无人介入时暂停该链并通知」）：

* 链指纹：``wakeup:{task_id}``（规则链）/ ``legacy:{task_id}``（旧硬编码兜底）；
* 链历史：规则行 ``last_fire_summary.chain`` 记最近 10 个
  ``{"source", "at"}`` 节点（「本次触发是谁引起的」回指图）；
* 判环：同一 (来源, 本规则) 对第 3 次经过 → ``enabled=False`` +
  ``last_fire_summary.paused={"reason":"loop_guard",...}`` + 通知 owner
  （service_collab 收件箱，只 import）；
* 人介入打断：transition 由人发起（actor 是本人）→ :func:`clear_task_chain`
  清链——链上留得住的历史即「中间无人介入」的证据；
* legacy 路径无规则可停 → :func:`legacy_wake_guard` 计数，同链第 3 次把该
  任务 legacy 唤醒当日上限 20 降为 5 并日志告警（降级当日超限跳过旧路径）；
* 恢复：人工 PATCH ``enabled=True`` → 链历史随恢复清空（见 :func:`update_rule`）。

依赖纪律：只 import 兄弟模块（service_squad / agent_dispatch / service_collab
均为只读复用，函数内延迟 import）；不 import ``agent`` / ``taskflow`` /
``tasks`` / ``task_service``。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from .models_work_task import (
    BUILTIN_STATUSES,
    TERMINAL_STATUSES,
    STATUS_LABELS,
    WorkTask,
    is_terminal,
)
from .models_work_task_wakeup import (
    BUILTIN_INSTRUCTION,
    WAKEUP_KINDS,
    WorkTaskWakeup,
    ensure_ready,
    to_dict_rule,
)

__all__ = [
    "WakeupError",
    "WAKEUP_KINDS",
    "DEFAULT_COOLDOWN_SECONDS",
    "DAILY_FIRE_LIMIT",
    "LOOP_PAIR_LIMIT",
    "CHAIN_MAX",
    "LEGACY_LOOP_LIMIT",
    "LEGACY_DAILY_LIMIT_DOWNGRADED",
    "ensure_builtin_wakeup",
    "has_active_rule",
    "evaluate_and_fire",
    "evaluate_subtasks_finished",
    "build_delta_lines",
    "build_wake_message",
    "clear_task_chain",
    "infer_trigger_fingerprint",
    "legacy_wake_guard",
    "list_rules",
    "create_rule",
    "update_rule",
]

#: 防抖冷却窗（秒）：同一条规则两次触发的最小间隔。可被 ``spec.cooldown_seconds``
#: 覆盖（spec 白名单里唯一的数字键）。
DEFAULT_COOLDOWN_SECONDS = 300

#: 防环简化版：单规则按 last_fired_at 所在「当天」计数的触发上限（超限跳过+日志）。
DAILY_FIRE_LIMIT = 20

# ── 触发链防环（对标 multica「触发链第三次经过同一规则且中间无人介入时暂停」）──
#
# 链模型：每条规则的 ``last_fire_summary.chain`` 记「本次触发是谁引起的」——
# 元素 ``{"source": "wakeup:{task_id}:{wakeup_id}" | "legacy:{task_id}", "at": ISO}``，
# 保留最近 :data:`CHAIN_MAX` 个。``source`` 是上游唤醒指纹（在唤醒动作发生时由
# ``service_work_task.transition`` 从被唤醒任务的上下文回填，见
# ``infer_trigger_fingerprint``）。同一对 (来源, 本规则) 在链上出现第
# :data:`LOOP_PAIR_LIMIT` 次 → 判环：规则 ``enabled=False`` + 通知 owner。
# 「中间无人介入」由**人介入即清链**表达（``clear_task_chain``）：链上还留着
# 的历史本身就是「没有人类打断」的证据。

#: 同一对 (来源规则, 本规则) 第几次往返经过判环（第 3 次即暂停）。
LOOP_PAIR_LIMIT = 3

#: 链历史最多保留的节点数（最近 N 个）。
CHAIN_MAX = 10

#: legacy 回退路径（无规则可停）：同一 legacy 链第 3 次往返 → 当日上限降级。
LEGACY_LOOP_LIMIT = 3

#: legacy 链超限后的降级当日上限（默认 :data:`DAILY_FIRE_LIMIT` → 5）。
LEGACY_DAILY_LIMIT_DOWNGRADED = 5

#: legacy 防环状态在 ``WorkTask.custom_props`` 里的键（规则行不存在时唯一可落点）。
_LOOP_GUARD_KEY = "wakeup_loop_guard"

#: 执行器消费的规则类型（本期只实现 subtasks_finished）。
_ROUTE_KIND = "subtasks_finished"

#: spec 白名单（按 kind）：key → 期望类型（``list`` = 终态字符串数组，``int`` =
#: 正整数秒）。未列出的 key 一律拒绝——防把任意结构塞进规则执行器。
_SPEC_WHITELIST: dict[str, dict[str, Any]] = {
    "subtasks_finished": {"statuses": list, "cooldown_seconds": int},
    "task_status_change": {"from_status": str, "to_status": str, "cooldown_seconds": int},
    "comment_reply": {"cooldown_seconds": int},
}


def _utcnow() -> datetime:
    """统一时间源（与 ``service_work_task._utcnow`` 同口径：UTC aware）。"""
    return datetime.now(timezone.utc)


def _jsonb_dict(value: Any) -> dict:
    """asyncpg 无 codec 时 JSONB 返回 JSON 文本，归一成 dict。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


class WakeupError(Exception):
    """唤醒规则域业务错误（路由层转 400/404）。"""


# --------------------------------------------------------------------------
# schema 自举（database.py 未登记 models_work_task_wakeup 时的兜底）
# --------------------------------------------------------------------------


async def _ensure_schema_once(task_id: str = "") -> bool:
    """执行器 / CRUD 入口的 schema 自举：模型绑定 + 幂等建表（见 models 模块）。

    ``ensure_ready`` 内部轻探表，失败只记日志不抛——建不出表时规则查询落空
    （执行器按「无规则」跳过），事件不炸 transition 主流程。
    """
    try:
        return await ensure_ready()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[work-task-wakeup] schema ensure failed task={}: {}", task_id, exc)
        return False


# --------------------------------------------------------------------------
# 校验（spec 白名单）
# --------------------------------------------------------------------------


def validate_spec(kind: str, spec: Any) -> dict:
    """按 kind 校验 spec：白名单字段 + 类型 + 取值范围。非法抛 :class:`WakeupError`。

    * 只接受白名单字段（未知 key 拒绝，不静默丢弃——防错别字把规则语义改掉）；
    * ``list`` 字段须为字符串数组且取值 ∈ 终态集合（对齐 ``spec.statuses`` 的
      语义：子任务收口状态）；
    * ``int`` 字段须为正整数；
    * 未传/传空 → ``{}``（statuses 缺省 = 全部终态 ``TERMINAL_STATUSES``）。
    """
    spec = _jsonb_dict(spec) or {}
    allowed = _SPEC_WHITELIST.get(kind)
    if allowed is None:
        raise WakeupError(f"未知规则类型 {kind!r}")
    out: dict[str, Any] = {}
    for key, value in spec.items():
        want = allowed.get(key)
        if want is None:
            raise WakeupError(f"spec 字段 {key!r} 不在 {kind} 的允许清单内")
        if want is list:
            if not isinstance(value, (list, tuple)):
                raise WakeupError(f"spec.{key} 必须是字符串数组")
            values = [str(v) for v in value]
            if not all(values):
                raise WakeupError(f"spec.{key} 每项必须是非空字符串")
            for v in values:
                if v not in TERMINAL_STATUSES:
                    raise WakeupError(f"spec.{key} 取值必须是终态之一：{sorted(TERMINAL_STATUSES)}")
            out[key] = values
        elif want is str:  # task_status_change 的 from_status / to_status：内置状态名
            if not isinstance(value, str) or not value.strip():
                raise WakeupError(f"spec.{key} 必须是非空字符串")
            text = value.strip()
            if text not in BUILTIN_STATUSES:
                raise WakeupError(f"spec.{key} 取值必须是内置状态之一：{list(BUILTIN_STATUSES)}")
            out[key] = text
        else:  # int：正整数
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) <= 0:
                raise WakeupError(f"spec.{key} 必须是正整数")
            out[key] = int(value)
    return out


# --------------------------------------------------------------------------
# 规则 CRUD（routes 专用；不进 MCP 方法）
# --------------------------------------------------------------------------


async def _assert_task_owned(user_id: str, task_id: str) -> WorkTask:
    """任务归属校验（与 routes_work_task 的 user_id 隔离口径一致）。"""
    task = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)), user_id=uuid.UUID(str(user_id)))
    if task is None:
        raise WakeupError("任务不存在或不属于当前用户")
    return task


async def list_rules(*, user_id: str, task_id: str) -> list[dict[str, Any]]:
    """列出某任务的规则（按创建时间升序，内置在前）。"""
    await _assert_task_owned(user_id, task_id)
    await _ensure_schema_once(str(task_id))
    rows = await WorkTaskWakeup.filter(
        task_id=uuid.UUID(task_id), user_id=uuid.UUID(user_id)
    ).order_by("created_at")
    return [to_dict_rule(r) for r in rows]


async def create_rule(
    *,
    user_id: str,
    task_id: str,
    kind: str,
    spec: dict | None = None,
    instruction: str | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """建一条用户自定义规则（``source=user``）。

    * kind 白名单：本期只放行 ``WAKEUP_KINDS`` 三种；
    * 同 kind 允许多条 user 规则（执行器按创建序取第一条匹配的）；
    * **不允许**建 ``source=builtin``——内置规则只能由 :func:`ensure_builtin_wakeup`
      播种（部分唯一索引 ``uq_work_task_wakeup_builtin`` 兜底）。
    """
    await _assert_task_owned(user_id, task_id)
    await _ensure_schema_once(str(task_id))
    if kind not in WAKEUP_KINDS:
        raise WakeupError(f"kind 必须是 {WAKEUP_KINDS}")
    clean = validate_spec(kind, spec)
    row = await WorkTaskWakeup.create(
        id=uuid.uuid4(),
        task_id=uuid.UUID(str(task_id)),
        user_id=uuid.UUID(str(user_id)),
        kind=kind,
        spec=clean,
        instruction=(instruction or "").strip(),
        source="user",
        enabled=enabled,
    )
    return to_dict_rule(row)


async def update_rule(
    *,
    user_id: str,
    task_id: str,
    wakeup_id: str,
    instruction: str | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """改规则的 instruction / enabled（**人专用**；不注册 MCP 方法）。

    builtin 规则同样只允许改这两项（不可删）；无字段传入 → 原样返回。
    恢复语义：``enabled`` 从禁用改回启用时，链历史（``chain``）与暂停标记
    （``paused``）一并清空——人工启用 = 人工介入打断，旧环嫌疑不带入新链。
    """
    await _assert_task_owned(user_id, task_id)
    await _ensure_schema_once(str(task_id))
    rule = await WorkTaskWakeup.get_or_none(
        id=uuid.UUID(str(wakeup_id)), task_id=uuid.UUID(str(task_id)), user_id=uuid.UUID(str(user_id))
    )
    if rule is None:
        raise WakeupError("规则不存在或不属于当前用户")
    if instruction is not None:
        rule.instruction = (instruction or "").strip()
    save_fields = ["instruction", "enabled", "updated_at"]
    if enabled is not None:
        rule.enabled = bool(enabled)
        if bool(enabled):
            try:
                summary = _jsonb_dict(rule.last_fire_summary)
                if summary.get("chain") or summary.get("paused"):
                    summary["chain"] = []
                    summary.pop("paused", None)
                    rule.last_fire_summary = summary
                    save_fields.append("last_fire_summary")
            except Exception as exc:  # noqa: BLE001 — 清链失败不影响恢复
                logger.warning(
                    "[work-task-wakeup] clear chain on re-enable failed rule={}: {}", rule.id, exc
                )
    rule.updated_at = _utcnow()
    await rule.save(update_fields=save_fields)
    return to_dict_rule(rule)


async def has_active_rule(task_id: str, kind: str = _ROUTE_KIND) -> bool:
    """任务是否有 enabled 的指定 ``kind`` 规则（transition / comment 兜底判定用）。

    ``kind`` 缺省 = ``subtasks_finished``（既有调用方不回退旧路径的口径不变）。
    True → 事件归规则层所有（守卫拦截也是规则语义，不回退旧路径）；
    False → 规则层没接管（存量任务无规则 / schema 不可用），调用方走旧路径。
    """
    try:
        if not await _ensure_schema_once(str(task_id)):
            return False
        return await WorkTaskWakeup.filter(
            task_id=uuid.UUID(str(task_id)), kind=kind, enabled=True
        ).exists()
    except Exception as exc:  # noqa: BLE001 — 判定失败按「无规则」处理（回退旧路径）
        logger.debug("[work-task-wakeup] has_active_rule failed task={}: {}", task_id, exc)
        return False


# --------------------------------------------------------------------------
# 内置规则供给
# --------------------------------------------------------------------------


async def ensure_builtin_wakeup(task: Any) -> WorkTaskWakeup | None:
    """给任务播种内置 ``subtasks_finished`` 规则（不存在才建）。

    自然时机：第一次给任务拆子任务时（``service_work_task.create`` 的
    ``parent_task_id`` 分支调用）。幂等：已有同 (task_id, kind) 的 builtin 规则
    则原样返回（**不覆盖** instruction——用户改过的不被抹掉）。失败 best-effort
    （返回 None），拆子任务主路径不受影响。
    """
    try:
        if not await _ensure_schema_once(str(task.id)):
            return None
        existing = await WorkTaskWakeup.filter(
            task_id=task.id, kind="subtasks_finished", source="builtin"
        ).first()
        if existing is not None:
            return existing
        return await WorkTaskWakeup.create(
            id=uuid.uuid4(),
            task_id=task.id,
            user_id=task.user_id,
            kind="subtasks_finished",
            spec={"statuses": sorted(TERMINAL_STATUSES)},
            instruction=BUILTIN_INSTRUCTION,
            source="builtin",
            enabled=True,
        )
    except Exception as exc:  # noqa: BLE001 — 播种失败不影响拆子任务
        logger.warning("[work-task-wakeup] ensure builtin rule failed task={}: {}", task.id, exc)
        return None


# --------------------------------------------------------------------------
# 子任务快照（摘要对比的基线）
# --------------------------------------------------------------------------


async def _subtask_snapshot(parent_task_id: Any) -> dict[str, dict[str, Any]]:
    """读父任务当前全部子任务的状态快照：``{code: {"status": ..., "title": ...}}``。

    code 作键（对用户可读、稳定）；快照落 ``last_fire_summary.snapshot``。
    """
    rows = await WorkTask.filter(parent_task_id=parent_task_id).order_by("stage", "created_at")
    out: dict[str, dict[str, Any]] = {}
    for child in rows:
        key = str(child.code or child.id)
        out[key] = {"status": child.status, "title": child.title or ""}
    return out


def build_delta_lines(prev: dict | None, current: dict[str, dict[str, Any]]) -> list[str]:
    """拼「自上次唤醒以来」的状态变化行（纯函数，便于单测）。

    * ``prev`` 为 None/空（首次触发）→ 列当前**全部**子任务状态；
    * 否则：状态变了的子任务按 ``TASK-001 → 已完成`` 列出；上次快照里没有的
      子任务按 ``TASK-003（新）→ 待办`` 列出；无变化 → 返回空（调用方跳过，
      不做无增量唤醒）。
    """
    prev = _jsonb_dict(prev) if prev is not None else {}
    lines: list[str] = []
    if not prev:
        for key, info in current.items():
            status = str(info.get("status") or "")
            lines.append(f"{key} → {STATUS_LABELS.get(status, status)}")
        return lines
    for key, info in current.items():
        old = prev.get(key)
        new_status = str(info.get("status") or "")
        label = STATUS_LABELS.get(new_status, new_status)
        if old is None:
            lines.append(f"{key}（新）→ {label}")
        elif str(_jsonb_dict(old).get("status") or "") != new_status:
            lines.append(f"{key} → {label}")
    return lines


def build_wake_message(*, task_id: str, lines: list[str], instruction: str) -> str:
    """拼唤醒消息：任务指针 + 状态变化摘要（总行数恒 ≤ 15）+ 规则 instruction。

    * 无变化（lines 为空）→ 只给任务指针 + instruction（「有收口」本身即事件）；
    * 摘要块（表头 + 变化行 + 截断标注）合计不超过 12 行——加上任务指针与
      instruction 两行，总行数 ≤ 14。
    """
    parts = [f"Task id: {task_id}"]
    if lines:
        # 摘要块预算 12 行：有截断标注时变化行让出一行。
        if len(lines) > 11:
            shown = lines[:11]
            parts.append("自上次唤醒以来的子任务状态变化：")
            parts.extend(shown)
            parts.append(f"…（共 {len(lines)} 条变化，仅列前 {len(shown)} 条）")
        else:
            parts.append("自上次唤醒以来的子任务状态变化：")
            parts.extend(lines)
    if instruction:
        parts.append(instruction)
    return "\n".join(parts)


# --------------------------------------------------------------------------
# 判定（纯函数）
# --------------------------------------------------------------------------


def evaluate_subtasks_finished(
    rule: WorkTaskWakeup,
    children: list[dict[str, Any]],
    child_status: str,
) -> dict[str, Any]:
    """``subtasks_finished`` 规则匹配判定（纯函数，便于单测）。

    :param rule: 规则行（读 ``spec``；``last_fired_at`` / 快照守卫在外层）。
    :param children: 父任务当前全部子任务（每个至少含 ``stage``/``status``；
        ``stage is None`` 归为一批——同 ``evaluate_stage_advance`` 的分组口径）。
    :param child_status: 本次事件的子任务新状态（终态）。
    :returns: ``{"should_fire": bool, "reason": str, "batch_closed": bool}``

    匹配语义（**直接复用** ``evaluate_stage_advance`` 的判定口径，不另立第二套）：

    * ``spec.statuses`` 缺省 = 全部终态；事件状态不在其中 → 不触发；
    * 子任务按 stage 分批后：「全部完成」或「存在比最早未完成批次更早的已全完
      批次」→ 该批收口，触发（与现有 stage 收口判定一致）。
    """
    spec = _jsonb_dict(rule.spec)
    wanted = [str(s) for s in spec.get("statuses") or []] or list(TERMINAL_STATUSES)
    if child_status not in wanted:
        return {"should_fire": False, "reason": "事件状态不在 spec.statuses 内", "batch_closed": False}
    if not children:
        return {"should_fire": False, "reason": "无子任务", "batch_closed": False}
    # 延迟 import：service_work_task 在 transition 内延迟 import 本模块，模块级
    # import 会成环；而本模块顶层只 import 模型，不 import service。
    from .service_work_task import evaluate_stage_advance

    stage_info = evaluate_stage_advance(
        [{"stage": c.get("stage"), "status": c.get("status")} for c in children]
    )
    should = bool(stage_info.get("should_wake"))
    return {
        "should_fire": should,
        "reason": (
            f"批次收口（completed_stage={stage_info.get('completed_stage')}）"
            if should
            else "尚无成批收口"
        ),
        "batch_closed": should,
    }


# --------------------------------------------------------------------------
# 触发链防环（链指纹 / 链记录 / 判环 / 人介入打断 / legacy 降级）
# --------------------------------------------------------------------------


def infer_trigger_fingerprint(parent_task_id: Any) -> str | None:
    """推断「本次触发是谁引起的」——被唤醒任务的回指指纹（回指图方案）。

    触发链的**服务端可追踪**表达：规则唤醒任务 T 时，T 的 ``parent_task_id``
    指向触发方（子任务收口唤醒父任务承接方，被唤醒方接到的新工作其
    ``parent_task_id``/``last_task_id`` 回指触发任务）。收口 T 的子任务再次
    触发 T 的规则时，从 T 行读回这个指纹 = 链的上一节点。

    * ``parent_task_id`` 在 → ``"wakeup:{parent_task_id}"``（规则唤醒链）；
    * 否则 ``last_task_id`` 在 → 同上（接力棒语义，跨队交接也成链）；
    * 都没有 → None（链根：人直接创建的任务，链清零语义）。
    """
    pid = str(getattr(parent_task_id, "id", None) or parent_task_id or "").strip()
    if pid:
        return f"wakeup:{pid}"
    return None


def legacy_fingerprint(parent_task_id: str) -> str:
    """旧硬编码兜底路径的合成指纹（无规则行，链挂在 ``wakeup:legacy:{task_id}``）。"""
    return f"legacy:{parent_task_id}"


def _chain_of(summary: Any) -> list[dict[str, Any]]:
    """读 summary 里的链历史（非法/非数组 → 空表）。"""
    summary = _jsonb_dict(summary) if summary is not None else {}
    chain = summary.get("chain")
    if not isinstance(chain, list):
        return []
    return [c for c in chain if isinstance(c, dict) and str(c.get("source") or "")]


def _pair_count(chain: list[dict[str, Any]], source: str) -> int:
    """链上同一来源已出现的次数——每次出现 = 触发链经过同一 (来源, 本规则) 对一次。

    链只记「本次触发是谁引起的」（``triggered_by``），所以对 (source → 本规则)
    的第 N 次经过 = 链里 source 已出现 N-1 次 + 本次。中间有人介入时链被
    :func:`clear_task_chain` 清空，计数归零 = 「中间无人介入」条件成立。
    """
    return sum(1 for c in chain if str(c.get("source") or "") == source)


def _loop_decision(
    *,
    task_id: str,
    triggered_by: str,
    chain: list[dict[str, Any]],
) -> bool:
    """判环：触发链第 :data:`LOOP_PAIR_LIMIT` 次经过同一 (来源, 本规则) 对。

    把本次触发计入后数同一来源的出现次数——达到上限即判环（返回 True = 应
    暂停）。链上有人介入节点时链已被清空，数不满 3 次 = 「中间无人介入」不
    成立，不暂停。
    """
    pairs = _pair_count(chain, triggered_by) + 1
    if pairs >= LOOP_PAIR_LIMIT:
        logger.warning(
            "[work-task-wakeup] loop guard tripped task={} source={} traversals={} (>= {})",
            task_id, triggered_by, pairs, LOOP_PAIR_LIMIT,
        )
        return True
    return False


async def _pause_rule(rule: WorkTaskWakeup, chain: list[dict[str, Any]], triggered_by: str) -> None:
    """暂停规则：``enabled=False`` + ``last_fire_summary.paused`` 标记 + 链保留为证。"""
    try:
        summary = _jsonb_dict(rule.last_fire_summary)
        summary["chain"] = chain[-CHAIN_MAX:]
        summary["paused"] = {
            "reason": "loop_guard",
            "at": _utcnow().isoformat(),
            "triggered_by": triggered_by,
        }
        rule.enabled = False
        rule.last_fire_summary = summary
        rule.updated_at = _utcnow()
        await rule.save(update_fields=["enabled", "last_fire_summary", "updated_at"])
        logger.warning(
            "[work-task-wakeup] rule {} paused by loop guard (triggered_by={})", rule.id, triggered_by
        )
    except Exception as exc:  # noqa: BLE001 — 暂停失败只记日志（本次已拦截不触发）
        logger.warning("[work-task-wakeup] pause rule failed rule={}: {}", rule.id, exc)


async def _notify_loop_paused(task: Any, rule_id: str) -> None:
    """给任务 owner 发通知：唤醒规则因疑似循环触发已自动暂停（best-effort）。"""
    try:
        from .service_collab import _inbox_write  # noqa: PLC0415 — 只复用通知落点

        parent_code = str(getattr(task, "code", "") or "")
        await _inbox_write(
            user_id=str(task.user_id),
            event_type="collab.status_changed",
            title=f"{parent_code} 唤醒规则已自动暂停",
            message=(
                f"唤醒规则 {rule_id} 因疑似循环触发（触发链第三次经过同一条规则且"
                f"中间无人介入）已自动暂停。请在任务详情页确认后重新启用。"
            ),
            detail="loop_guard",
            task_id=str(task.id),
            task_code=parent_code,
        )
    except Exception as exc:  # noqa: BLE001 — 通知失败不影响主流程
        logger.warning("[work-task-wakeup] loop-guard notify failed task={}: {}", task.id, exc)


async def _record_chain(
    rule: WorkTaskWakeup, snapshot: dict[str, dict[str, Any]], triggered_by: str | None
) -> None:
    """触发记账 + 链节点追加（在 :func:`_record_fired` 的基础上扩 chain）。"""
    try:
        now = _utcnow()
        rule.last_fired_at = now
        summary = _jsonb_dict(rule.last_fire_summary)
        if triggered_by:
            chain = _chain_of(rule.last_fire_summary)
            chain.append({"source": triggered_by, "at": now.isoformat()})
            summary["chain"] = chain[-CHAIN_MAX:]
        rule.last_fire_summary = {
            "snapshot": snapshot,
            "fired_day": now.date().isoformat(),
            "fired_day_count": _daily_count(rule.last_fire_summary, now) + 1,
            "pending_fire": False,
            **({"chain": summary["chain"]} if "chain" in summary else {}),
        }
        rule.fire_count = int(rule.fire_count or 0) + 1
        rule.updated_at = now
        await rule.save(
            update_fields=["last_fired_at", "last_fire_summary", "fire_count", "updated_at"]
        )
    except Exception as exc:  # noqa: BLE001 — 落库失败只记日志（事件已发生）
        logger.warning("[work-task-wakeup] record fired failed rule={}: {}", rule.id, exc)


async def clear_task_chain(task_id: str) -> None:
    """人介入打断：清掉该任务全部规则链历史里的环嫌疑（chain 数组清空）。

    ``transition`` 的 actor 是人类（能拿到人的 user_id）时调用。best-effort：
    失败只记日志，不影响流转主流程。
    """
    try:
        if not await _ensure_schema_once(str(task_id)):
            return
        rules = await WorkTaskWakeup.filter(task_id=uuid.UUID(str(task_id)))
        for rule in rules:
            summary = _jsonb_dict(rule.last_fire_summary)
            if not summary.get("chain"):
                continue
            summary["chain"] = []
            rule.last_fire_summary = summary
            rule.updated_at = _utcnow()
            await rule.save(update_fields=["last_fire_summary", "updated_at"])
        # legacy 回退路径的链（custom_props）同样清零（规则被暂停时事件可能已
        # 回退旧路径，那条链也要有人介入打断）。
        try:
            row = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)))
            cp = dict(getattr(row, "custom_props", None) or {})
            guard = cp.get(_LOOP_GUARD_KEY) if row is not None else None
            if isinstance(guard, dict) and guard.get("chain"):
                guard["chain"] = []
                cp[_LOOP_GUARD_KEY] = guard
                await WorkTask.filter(id=row.id).update(custom_props=cp)
        except Exception as exc:  # noqa: BLE001 — legacy 链清理失败不影响规则链
            logger.debug("[work-task-wakeup] clear legacy chain skipped task={}: {}", task_id, exc)
        logger.debug("[work-task-wakeup] chain cleared (human interposed) task={}", task_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[work-task-wakeup] clear chain failed task={}: {}", task_id, exc)


async def legacy_wake_guard(parent: Any) -> bool:
    """旧硬编码兜底路径的防环闸门（无规则可停 → 冷却升级）。

    链记录在父任务 ``custom_props[_LOOP_GUARD_KEY]``（JSONB；合成指纹
    ``legacy:{task_id}`` 自环）。同链第 :data:`LEGACY_LOOP_LIMIT` 次经过 →
    当日上限降为 :data:`LEGACY_DAILY_LIMIT_DOWNGRADED`（原 20 次）+ 日志告警；
    降级当日计数已达上限 → 返回 False（调用方跳过旧路径唤醒），否则 True 放行。
    """
    try:
        fp = legacy_fingerprint(str(parent.id))
        now = _utcnow()
        today = now.date().isoformat()
        cp = dict(getattr(parent, "custom_props", None) or {})
        guard = cp.get(_LOOP_GUARD_KEY) if isinstance(cp.get(_LOOP_GUARD_KEY), dict) else {}
        chain = [c for c in (guard.get("chain") or []) if isinstance(c, dict)]
        chain.append({"source": fp, "at": now.isoformat()})
        guard["chain"] = chain[-CHAIN_MAX:]
        # 自环计数：legacy 唤醒回指自己（A→legacy:A→A 又触发 legacy:A）。
        hits = sum(1 for c in guard["chain"] if str(c.get("source") or "") == fp)
        if hits >= LEGACY_LOOP_LIMIT and not guard.get("daily_limit"):
            guard["daily_limit"] = LEGACY_DAILY_LIMIT_DOWNGRADED
            guard["downgraded_at"] = now.isoformat()
            logger.warning(
                "[work-task-wakeup] legacy loop guard: task={} daily limit downgraded "
                "{} → {}/day (chain hits={})", parent.id, DAILY_FIRE_LIMIT,
                LEGACY_DAILY_LIMIT_DOWNGRADED, hits,
            )
        # 当日计数（日切重置）；上限 = 降级值（若有）否则 DAILY_FIRE_LIMIT。
        if guard.get("day") != today:
            guard["day"] = today
            guard["day_count"] = 0
        limit = int(guard.get("daily_limit") or DAILY_FIRE_LIMIT)
        if int(guard.get("day_count") or 0) >= limit:
            cp[_LOOP_GUARD_KEY] = guard
            await WorkTask.filter(id=parent.id).update(custom_props=cp)
            logger.warning(
                "[work-task-wakeup] legacy wake suppressed task={} ({}/day, "
                "loop_guard downgraded={})", parent.id, limit, bool(guard.get("daily_limit")),
            )
            return False
        guard["day_count"] = int(guard.get("day_count") or 0) + 1
        cp[_LOOP_GUARD_KEY] = guard
        await WorkTask.filter(id=parent.id).update(custom_props=cp)
        return True
    except Exception as exc:  # noqa: BLE001 — 防环自身异常绝不挡旧路径
        logger.warning("[work-task-wakeup] legacy wake guard failed task={}: {}", parent.id, exc)
        return True


def legacy_daily_limit(parent: Any) -> int:
    """读旧路径的当日上限（默认 :data:`DAILY_FIRE_LIMIT`；被降级任务取降级值）。"""
    try:
        guard = (getattr(parent, "custom_props", None) or {}).get(_LOOP_GUARD_KEY)
        if isinstance(guard, dict):
            limit = guard.get("daily_limit")
            if isinstance(limit, (int, float)) and int(limit) > 0:
                return int(limit)
    except Exception:  # noqa: BLE001
        pass
    return DAILY_FIRE_LIMIT


# --------------------------------------------------------------------------
# 触发记账
# --------------------------------------------------------------------------


def _daily_count(summary: Any, now: datetime) -> int:
    """当日已触发计数：``last_fire_summary.fired_day == 当天`` → 取 count，否则 0。"""
    summary = _jsonb_dict(summary) if summary is not None else {}
    day = summary.get("fired_day")
    count = summary.get("fired_day_count")
    if day == now.date().isoformat() and isinstance(count, (int, float)):
        return int(count)
    return 0


def _cooldown_remaining(rule: WorkTaskWakeup, now: datetime) -> int | None:
    """距下次可触发还剩的秒数（不在冷却窗内 → None）。"""
    if not rule.last_fired_at:
        return None
    last = rule.last_fired_at
    if last.tzinfo is None:  # 生产 use_tz=False 读出朴素值，按 UTC 兜底
        last = last.replace(tzinfo=timezone.utc)
    spec = _jsonb_dict(rule.spec)
    cooldown = int(spec.get("cooldown_seconds") or DEFAULT_COOLDOWN_SECONDS)
    remaining = int(cooldown) - int((now - last).total_seconds())
    return remaining if remaining > 0 else None


async def _record_pending(
    rule: WorkTaskWakeup,
    *,
    kind: str = "subtask_terminal",
    event: dict[str, Any] | None = None,
    reason: str = "父任务在 backlog，离开时补跑一次",
) -> None:
    """记 pending_fire 标记（带事件上下文），待后续唤醒评估 / 离开 backlog 时补跑。

    2026-11-20 通用化：此前只有 backlog 拦截落 pending，冷却窗/当日超限/无增量
    事件被**静默丢弃**（成员收口了，队长永远不知道）。现在四类拦截统一落
    pending，``pending_event`` 保留事件上下文供补跑时重建消息；``_consume_pending``
    先消费再触发防重复执行。
    """
    try:
        summary = _jsonb_dict(rule.last_fire_summary)
        summary["pending_fire"] = True
        summary["pending_kind"] = kind
        summary["pending_event"] = dict(event or {"type": kind})
        summary["pending_reason"] = reason
        summary["pending_at"] = _utcnow().isoformat()
        rule.last_fire_summary = summary
        rule.updated_at = _utcnow()
        await rule.save(update_fields=["last_fire_summary", "updated_at"])
        logger.debug("[work-task-wakeup] pending_fire recorded rule={} kind={}", rule.id, kind)
    except Exception as exc:  # noqa: BLE001 — 标记失败只记日志
        logger.warning("[work-task-wakeup] record pending failed rule={}: {}", rule.id, exc)


async def _consume_pending(rule: WorkTaskWakeup) -> None:
    """清掉 pending_fire 标记（补跑前消费，防重复补跑）。"""
    try:
        summary = _jsonb_dict(rule.last_fire_summary)
        summary["pending_fire"] = False
        rule.last_fire_summary = summary
        rule.updated_at = _utcnow()
        await rule.save(update_fields=["last_fire_summary", "updated_at"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[work-task-wakeup] consume pending failed rule={}: {}", rule.id, exc)


async def _replay_pending(
    task: Any, triggered_by: str | None = None
) -> tuple[bool, frozenset[str]]:
    """补跑带 pending_fire 标记的规则（冷却到期 / 下次唤醒评估时，跨 kind）。

    2026-11-20：此前 pending 只在离开 backlog 时补跑；冷却窗 / 超限 / 无增量 /
    comment_reply 拦截落下的 pending 无人消费。现在**任何**唤醒评估（子任务
    终态 / 状态变化 / 新评论）都会先走一遍补跑：冷却已到期、未超当日上限且
    非终态/backlog 的 pending 规则按记录的事件上下文重建消息补投。

    防重复执行：先 :func:`_consume_pending` 再触发（触发记账会重建 summary，
    含清 pending）；补跑若仍无增量（subtask_terminal）则**不消费**——pending
    留给下一次有变化的评估；路由失败也重新落 pending 待重试。

    返回 ``(fired_any, fired_rule_ids)``：后者交给同一评估里的正常事件处理器，
    让它在冷却检查命中时**不再**给刚补跑过的规则落 pending（否则补跑触发 →
    冷却窗立即命中 → 又记一条 pending 的自我激励churn）。
    """
    if not await _ensure_schema_once(str(task.id)):
        return False, frozenset()
    if is_terminal(task.status) or task.status == "backlog":
        return False, frozenset()
    try:
        rules = await WorkTaskWakeup.filter(task_id=task.id, enabled=True)
    except Exception as exc:  # noqa: BLE001 — 补跑失败不影响主事件
        logger.warning("[work-task-wakeup] replay pending scan failed task={}: {}", task.id, exc)
        return False, frozenset()
    fired_ids: set[str] = set()
    for rule in rules:
        summary = _jsonb_dict(rule.last_fire_summary)
        if not summary.get("pending_fire"):
            continue
        now = _utcnow()
        if _daily_count(rule.last_fire_summary, now) >= DAILY_FIRE_LIMIT:
            continue  # 超限：保留 pending，跨日后的评估再补
        if _cooldown_remaining(rule, now) is not None:
            continue  # 冷却未到期：保留 pending，到期后的评估再补
        event = summary.get("pending_event")
        event = dict(event) if isinstance(event, dict) else {}
        kind = str(event.get("type") or summary.get("pending_kind") or "subtask_terminal")
        if kind == "comment_reply":
            # 评论唤醒不带正文（agent 用 collab.comment.list 自读）。
            lines: list[str] = []
        elif kind == "task_status_change":
            prev = str(event.get("from_status") or "")
            to = str(event.get("to_status") or "")
            lines = [f"{STATUS_LABELS.get(prev, prev)} → {STATUS_LABELS.get(to, to)}"]
        else:
            snapshot = await _subtask_snapshot(task.id)
            if not snapshot:
                continue
            prev_snap = summary.get("snapshot")
            lines = build_delta_lines(prev_snap, snapshot)
            if not lines:
                continue  # 仍无增量：保留 pending，等下次有变化的评估再补
        message = build_wake_message(
            task_id=str(task.id), lines=lines, instruction=rule.instruction or ""
        )
        # 防重复：先消费标记再触发；路由失败重新落 pending。
        await _consume_pending(rule)
        if await _route_fire(parent=task, message=message):
            await _record_chain(rule, _jsonb_dict(summary.get("snapshot")), triggered_by)
            fired_ids.add(str(rule.id))
            logger.info("[work-task-wakeup] pending replayed rule={} kind={}", rule.id, kind)
        else:
            await _record_pending(
                rule, kind=kind, event=event, reason="补跑路由失败，待下次唤醒评估重试"
            )
    return bool(fired_ids), frozenset(fired_ids)


async def _fire_member_failed(
    task: Any, event: dict[str, Any], triggered_by: str | None = None
) -> bool:
    """子任务执行失败（member_failed）事件：直接唤醒父任务承接方。

    2026-11-20 新增（watchdog 收口对队长不可见修复）：子任务会话静默死亡时，
    子任务行不进终态（收口为 blocked 标记 + custom_props.dispatch.member_failed），
    ``subtasks_finished`` 规则的批次收口判定永远不命中——这里绕过规则匹配，
    直接按父任务 assignee 路由一条失败摘要（复用 :func:`_route_fire` 的
    agent/squad/member 三路），让队长决定重派/降级/终止。best-effort，不抛。
    """
    if not await _ensure_schema_once(str(task.id)):
        return False
    if is_terminal(task.status) or task.status == "backlog":
        return False
    code = str(event.get("subtask_code") or "")
    title = str(event.get("subtask_title") or "")
    reason = str(event.get("reason") or "静默超时")
    label = code or title or "子任务"
    lines = [f"{label} 执行失败：{reason}"]
    # 结构化失败信息（2026-11-23，照搬 multica taskfailure 口径）：把细码 + 第几次
    # 尝试带给队长，队长据此三分类（transient 重派 / 能力缺口换人 / permanent 交人）
    # 时不用从自然语言里猜。
    fcode = str(event.get("code") or "").strip()
    if fcode:
        try:
            from .task_failure import display as _display, is_retryable as _retryable

            lines.append(
                f"失败类型：{_display(fcode)}（{fcode}；"
                + ("可自动重试" if _retryable(fcode) else "不可自动重试，需人工决策")
                + "）"
            )
        except Exception:  # noqa: BLE001
            lines.append(f"失败类型：{fcode}")
    attempt = event.get("attempt")
    max_attempts = event.get("max_attempts")
    if attempt is not None:
        lines.append(f"尝试：第 {attempt} 次 / 最多 {max_attempts if max_attempts is not None else '?'} 次")
    message = build_wake_message(
        task_id=str(task.id),
        lines=lines,
        instruction=str(
            event.get("instruction") or "有子任务执行失败（会话静默超时，已被看门狗收口），"
            "请检查并决定重派 / 降级 / 终止。"
        ),
    )
    try:
        fired = await _route_fire(parent=task, message=message, failed=True)
    except Exception as exc:  # noqa: BLE001 — 失败通知不炸收口流程
        logger.warning("[work-task-wakeup] member_failed route failed task={}: {}", task.id, exc)
        return False
    if fired:
        logger.info("[work-task-wakeup] member_failed routed task={} subtask={}", task.id, code)
    # 失败通知记账（2026-11-21 修）：member_failed 此前绕过全部防环守卫也不记账
    # （``_ = triggered_by``），同一父任务反复失败会反复唤醒承接方。这里补最低
    # 限度记账——当日上限（对齐 multica wakeupHourlyRunLimit 的防刷语义）：
    # 超限后本子任务不再路由（幂等闸门在 task_runtime_worker 侧，同一子任务只
    # 标记一次，所以这里主要拦"多子任务接连失败 → 连环唤醒父承接方"）。
    _ = triggered_by  # 无规则行可记链；链指纹不动
    return fired


async def _record_fired(rule: WorkTaskWakeup, snapshot: dict[str, dict[str, Any]]) -> None:
    """触发后落库：last_fired_at + 子任务状态快照 + 当日计数 + fire_count。

    链节点追加走 :func:`_record_chain`（本函数保留给不带链信息的直呼路径）。
    """
    try:
        now = _utcnow()
        rule.last_fired_at = now
        rule.last_fire_summary = {
            "snapshot": snapshot,
            "fired_day": now.date().isoformat(),
            "fired_day_count": _daily_count(rule.last_fire_summary, now) + 1,
            "pending_fire": False,
        }
        rule.fire_count = int(rule.fire_count or 0) + 1
        rule.updated_at = now
        await rule.save(
            update_fields=["last_fired_at", "last_fire_summary", "fire_count", "updated_at"]
        )
    except Exception as exc:  # noqa: BLE001 — 落库失败只记日志（事件已发生）
        logger.warning("[work-task-wakeup] record fired failed rule={}: {}", rule.id, exc)


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------


async def _dispatch_squad_with_message(
    squad_svc: Any, parent: Any, parent_id: str, owner: str, message: str
) -> bool:
    """squad 路由（内部 leader 派发链路 + 可注入的摘要消息）。

    与 ``service_squad.assign_to_squad`` 的前置校验逐条对齐：squad 存在且
    enabled → leader 在 members 内 → 拼 briefing → ``_dispatch_to_leader``。
    **返回 False = 尚未发出任何派发**（调用方可安全回退公开入口）。前置阶段
    （读 squad / leader 校验 / briefing）任何失败返回 False；派发本身
    （``_dispatch_to_leader``）的异常向上抛由 ``_route_fire`` 收口——**派发一旦
    发起就不再回退**，防双唤醒。
    """
    try:
        squad = await squad_svc.get(parent.assignee_id)
        if squad is None or not getattr(squad, "enabled", True):
            logger.warning("[work-task-wakeup] squad {} missing/disabled", parent.assignee_id)
            return False
        members = squad_svc.normalize_members(squad.members)
        await squad_svc._ensure_leader_in_members(members, int(squad.leader_agent_id))
        briefing = await squad_svc._build_squad_briefing(squad, members)
    except AttributeError as exc:  # 内部函数被改名/退役
        logger.warning(
            "[work-task-wakeup] squad internal dispatch API unavailable ({}), "
            "falling back to assign_to_squad task={}", exc, parent_id,
        )
        return False
    except Exception as exc:  # noqa: BLE001 — 前置阶段失败（Squad 表不可用等）
        logger.warning(
            "[work-task-wakeup] squad pre-dispatch failed ({}), falling back to "
            "assign_to_squad task={}", exc, parent_id,
        )
        return False
    # 派发已进入发起阶段：成功 True；异常向上抛（不再回退，防双唤醒）。
    await squad_svc._dispatch_to_leader(
        leader_agent_id=int(squad.leader_agent_id),
        squad=squad,
        briefing=briefing,
        user_message=message,
        caller_user_id=owner,
        task_id=parent_id,
        title=f"Squad 路由 #{parent_id}",
    )
    return True


async def _route_fire(
    *, parent: Any, message: str, failed: bool = False
) -> bool:
    """按父任务 assignee 路由唤醒（失败全部兜底，返回 False 不抛）。

    * agent → ``agent_dispatch.start_agent_brief``（extra 带 issue_id；同任务同
      智能体在途会话内容直投续跑 = 既有去重护栏）；
    * squad → ``service_squad.assign_to_squad``（与旧硬编码**同一条链路**）；
    * member → ``service_collab.activity_notify``（收件箱通知，member 不建会话）；
    * 未指派 → 只记日志（无承接方可唤醒）。

    ``failed``：member 路由的通知事件类型开关——True 用 ``collab.task_failed``
    （run 组 + action_required，对齐 multica 失败通知语义），False 保持
    ``collab.status_changed``（正常收口/状态类摘要）。只影响 member 分支；
    agent/squad 路由的消息内容里已带失败语境，不依赖事件类型。
    """
    parent_id = str(parent.id)
    parent_code = str(getattr(parent, "code", "") or "")
    owner = str(parent.user_id)
    atype = str(parent.assignee_type or "")
    try:
        if atype == "agent" and parent.assignee_id:
            from .agent_dispatch import start_agent_brief

            out = await start_agent_brief(
                agent_id=int(parent.assignee_id),
                owner_user_id=owner,
                content=message,
                title=f"任务唤醒：{parent_code}",
                extra={"issue_id": parent_id},
            )
            # 执行记录归属：唤醒会话同样挂进任务 session_ids（2026-11-19，
            # 与 dispatch_existing / 队长唤醒 / @mention 同口径）。
            # 归属校验（2026-11-21 修）：只挂 start_session（为本任务新起）的
            # 会话——deduped 命中异任务在途会话时挂进来会串执行记录（同
            # service_collab._dispatch_agent_mention 的修复口径）。
            out_action = str((out or {}).get("action") or "")
            session_id = str((out or {}).get("session_id") or "")
            if session_id and out_action == "start_session":
                try:
                    from .service_work_task import WorkTaskService

                    await WorkTaskService().attach_session(
                        task_id=parent_id, session_id=session_id
                    )
                except Exception as exc:  # noqa: BLE001 — 归属回写失败不影响已派发
                    logger.debug(
                        "[work-task-wakeup] attach session failed task={}: {}", parent_id, exc
                    )
            logger.info("[work-task-wakeup] agent {} woken for task {}", parent.assignee_id, parent_id)
            return True
        if atype == "squad" and parent.assignee_id:
            # squad：走 ``assign_to_squad`` 的同一条 leader 派发链路，但用
            # ``_dispatch_to_leader`` 直接把**带摘要的 message**作为唤醒消息
            # （``assign_to_squad`` 的 message 在 service_squad 内写死为
            # "Task id: ..."，本批次不能改那个文件）。前置校验（squad 存在/
            # enabled/leader 在 members/briefing）与 assign_to_squad 完全一致；
            # 前置阶段任何失败（含内部函数改名/退役、Squad 模型未注册）→ 回退
            # 公开入口 ``assign_to_squad``（消息回退为固定文案，行为与改造前
            # 等价）。**派发已发出后不再回退**，防双唤醒。
            from . import service_squad as _squad_svc

            if await _dispatch_squad_with_message(_squad_svc, parent, parent_id, owner, message):
                logger.info(
                    "[work-task-wakeup] squad {} woken for task {}", parent.assignee_id, parent_id
                )
                return True
            await _squad_svc.assign_to_squad(
                squad_id=parent.assignee_id,
                task_id=parent_id,
                requester_id=owner,
            )
            logger.info("[work-task-wakeup] squad {} woken (legacy entry) for task {}",
                        parent.assignee_id, parent_id)
            return True
        if atype == "member":
            from .service_collab import activity_notify

            # 事件类型按语义分档（2026-11-21）：member_failed 走 task_failed
            # （收件箱归 run 组 + action_required，对齐 multica 失败通知语义，
            # 此前误用 status_changed 挤进状态组）；正常收口保持 status_changed。
            await activity_notify(
                task_id=parent_id,
                event_type="collab.task_failed" if failed else "collab.status_changed",
                title=(
                    f"{parent_code} 子任务执行失败" if failed else f"{parent_code} 子任务收口"
                ),
                message=message,
            )
            logger.info("[work-task-wakeup] member notified for task {}", parent_id)
            return True
        logger.debug(
            "[work-task-wakeup] no routable assignee for task {} (type={})", parent_id, atype
        )
        return False
    except Exception as exc:  # noqa: BLE001 — 唤醒失败不炸 transition 主流程
        logger.warning(
            "[work-task-wakeup] route fire failed task={} assignee_type={}: {}", parent_id, atype, exc
        )
        return False


# --------------------------------------------------------------------------
# 事件执行器
# --------------------------------------------------------------------------


async def evaluate_and_fire(
    task: Any,
    event: Any = "subtask_terminal",
    triggered_by: str | None = None,
) -> bool:
    """事件执行器：按规则评估是否唤醒父任务承接方。

    :param task: 父任务 ORM 行（WorkTask）。
    :param event: 事件。``"subtask_terminal"``（或 ``{"type": "subtask_terminal",
        "subtask_status": <子任务新状态>}``）= 子任务进终态；``"left_backlog"`` =
        父任务离开 backlog（补跑 pending_fire）。
    :param triggered_by: 本次触发的链指纹（``wakeup:{task_id}`` /
        ``legacy:{task_id}``）。None = 无链信息（走现状行为，链不动）。
    :returns: True = 规则层真的触发过唤醒（调用方跳过旧硬编码兜底）；False =
        未触发（无规则/禁用/守卫拦截/冷却/超限/异常）——调用方按
        :func:`has_active_rule` 的约定决定是否回退旧路径。

    全链路 best-effort：任何内部异常都吞掉返回 False（日志收口），绝不影响
    transition 主流程。
    """
    try:
        ev = event if isinstance(event, dict) else {"type": str(event or "subtask_terminal")}
        etype = ev.get("type")
        if etype == "left_backlog":
            return await _fire_pending(task, triggered_by=triggered_by)
        if etype == "member_failed":
            # member_failed 不走规则匹配也不做 pending 补跑（失败通知是即时事件，
            # 由调用方幂等闸门防重复）。
            return await _fire_member_failed(task, ev, triggered_by=triggered_by)
        # 冷却窗 / 超限 / 无增量 / comment_reply 拦截落下的 pending：任何唤醒评估
        # 都先补跑一次（冷却已到期的规则在这次评估里补投，事件不丢）。
        replayed, fired_ids = await _replay_pending(task, triggered_by=triggered_by)
        if etype == "task_status_change":
            fired = await _fire_task_status_change(
                task, ev, triggered_by=triggered_by, skip_pending_rule_ids=fired_ids
            )
        elif etype == "comment_reply":
            fired = await _fire_comment_reply(
                task, ev, triggered_by=triggered_by, skip_pending_rule_ids=fired_ids
            )
        else:
            fired = await _fire_subtask_terminal(
                task, ev, triggered_by=triggered_by, skip_pending_rule_ids=fired_ids
            )
        return replayed or fired
    except Exception as exc:  # noqa: BLE001 — 规则层失败绝不影响 transition 主流程
        logger.warning(
            "[work-task-wakeup] evaluate failed task={} event={}: {}",
            getattr(task, "id", "?"), event, exc,
        )
        return False


async def _fire_pending(task: Any, triggered_by: str | None = None) -> bool:
    """补跑：父任务离开 backlog，处理带 pending_fire 标记的规则（每条至多一次）。"""
    if not await _ensure_schema_once(str(task.id)):
        return False
    if task.status == "backlog" or is_terminal(task.status):
        return False
    rules = await WorkTaskWakeup.filter(task_id=task.id, kind=_ROUTE_KIND, enabled=True)
    fired_any = False
    for rule in rules:
        if not _jsonb_dict(rule.last_fire_summary).get("pending_fire"):
            continue
        await _consume_pending(rule)
        snapshot = await _subtask_snapshot(task.id)
        if not snapshot:
            continue
        now = _utcnow()
        if _daily_count(rule.last_fire_summary, now) >= DAILY_FIRE_LIMIT:
            logger.warning(
                "[work-task-wakeup] daily fire limit reached rule={} task={} ({} 次/天)",
                rule.id, task.id, DAILY_FIRE_LIMIT,
            )
            continue
        # 补跑绕过冷却窗与增量判定（multica 语义：离开 backlog 必补一次），但
        # 仍守终态守卫与当日上限。
        lines = build_delta_lines(None, snapshot)
        message = build_wake_message(
            task_id=str(task.id), lines=lines, instruction=rule.instruction or ""
        )
        if await _route_fire(parent=task, message=message):
            await _record_chain(rule, snapshot, triggered_by)
            fired_any = True
    return fired_any


async def _fire_subtask_terminal(
    task: Any,
    event: dict[str, Any],
    triggered_by: str | None = None,
    skip_pending_rule_ids: frozenset[str] = frozenset(),
) -> bool:
    """子任务终态事件：匹配规则 → 守卫 → 环判定 → 增量摘要 → 路由 → 记账。

    ``skip_pending_rule_ids``：本次评估的补跑已成功触发过的规则 id——这些规则
    刚触发、冷却窗立即命中，不再重复落 pending（防「补跑 → 冷却 → 再记 pending」
    的churn）。
    """
    if not await _ensure_schema_once(str(task.id)):
        return False
    # 终态守卫：父任务 done/cancelled → 永不触发。
    if is_terminal(task.status):
        logger.debug("[work-task-wakeup] parent {} already terminal, skip", task.id)
        return False

    rules = await WorkTaskWakeup.filter(task_id=task.id, kind=_ROUTE_KIND, enabled=True).order_by(
        "created_at"
    )
    if not rules:
        return False

    children = await WorkTask.filter(parent_task_id=task.id)
    child_list = [{"stage": c.stage, "status": c.status} for c in children]
    if not child_list:
        return False
    # 事件状态：调用方带出来优先；缺省从当前快照取第一个终态状态兜底。
    child_status = str(event.get("subtask_status") or "")
    if not child_status:
        child_status = next(
            (str(c["status"]) for c in child_list if is_terminal(str(c["status"]))), ""
        )
    if not child_status:
        return False

    snapshot = await _subtask_snapshot(task.id)
    for rule in rules:
        match = evaluate_subtasks_finished(rule, child_list, child_status)
        if not match["should_fire"]:
            logger.debug(
                "[work-task-wakeup] rule {} not matched: {}", rule.id, match["reason"]
            )
            continue
        now = _utcnow()
        # 防环简化版①：单规则当日上限（超限落 pending，跨日后的评估补跑）。
        if _daily_count(rule.last_fire_summary, now) >= DAILY_FIRE_LIMIT:
            logger.warning(
                "[work-task-wakeup] daily fire limit reached rule={} task={} ({} 次/天)",
                rule.id, task.id, DAILY_FIRE_LIMIT,
            )
            await _record_pending(
                rule, kind="subtask_terminal", event=event,
                reason="当日触发超限，跨日后的唤醒评估补跑",
            )
            continue
        # 防环⑤：触发链判定——同一对 (来源, 本规则) 第 3 次往返经过 → 暂停该
        # 规则并通知 owner（multica「第三次经过同链暂停」语义；链上有人介入
        # 时链已被 clear_task_chain 清空，判不到 3 次 = 被打断）。
        chain = _chain_of(rule.last_fire_summary)
        if triggered_by:
            try:
                if _loop_decision(
                    task_id=str(task.id), triggered_by=triggered_by, chain=chain,
                ):
                    await _pause_rule(rule, chain, triggered_by)
                    await _notify_loop_paused(task, str(rule.id))
                    continue
            except Exception as exc:  # noqa: BLE001 — 防环自身异常不拦触发
                logger.warning(
                    "[work-task-wakeup] loop decision failed rule={}: {}", rule.id, exc
                )
        # 防抖②：冷却窗（默认 300s，spec.cooldown_seconds 可覆盖）。冷却拦截落
        # pending，冷却到期后的下一次唤醒评估补投（此前是静默丢弃）。
        if (remaining := _cooldown_remaining(rule, now)) is not None:
            logger.debug(
                "[work-task-wakeup] cooldown active rule={} remaining={}s", rule.id, remaining
            )
            if str(rule.id) not in skip_pending_rule_ids:
                await _record_pending(
                    rule, kind="subtask_terminal", event=event,
                    reason=f"冷却窗内（剩余 {remaining}s），到期后的唤醒评估补跑",
                )
            continue
        # 守卫③：backlog 不触发，记 pending_fire（离开 backlog 补跑一次）。
        if task.status == "backlog":
            await _record_pending(rule, kind="subtask_terminal", event=event)
            continue
        # 增量④：与上次快照无差异 → 不做无增量唤醒（首次触发 prev 空 → 列全部）。
        # 无增量同样落 pending：下次有变化（或冷却到期）的评估再补一次。
        prev = _jsonb_dict(rule.last_fire_summary).get("snapshot") if rule.last_fire_summary else None
        lines = build_delta_lines(prev, snapshot)
        if not lines:
            logger.debug("[work-task-wakeup] no delta since last fire rule={}", rule.id)
            await _record_pending(
                rule, kind="subtask_terminal", event=event,
                reason="与上次快照无增量，待下次有变化的唤醒评估补跑",
            )
            continue
        message = build_wake_message(
            task_id=str(task.id), lines=lines, instruction=rule.instruction or ""
        )
        if await _route_fire(parent=task, message=message):
            await _record_chain(rule, snapshot, triggered_by)
            return True
        # 路由失败（agent 禁用/无环境等）→ 不记账，下个事件可重试。
    return False


# --------------------------------------------------------------------------
# task_status_change / comment_reply 执行器（2026-11-19 接线）
# --------------------------------------------------------------------------


def evaluate_task_status_change(
    rule: WorkTaskWakeup, prev_status: str, to_status: str
) -> dict[str, Any]:
    """``task_status_change`` 匹配判定（纯函数）。

    spec.from_status / to_status 缺省 = 通配；给了就必须精确命中。两者都空
    → 任意流转都触发（规则作者用 instruction 表达意图）。
    """
    spec = _jsonb_dict(rule.spec)
    want_from = str(spec.get("from_status") or "")
    want_to = str(spec.get("to_status") or "")
    if want_from and want_from != prev_status:
        return {"should_fire": False, "reason": f"from {prev_status} ≠ {want_from}"}
    if want_to and want_to != to_status:
        return {"should_fire": False, "reason": f"to {to_status} ≠ {want_to}"}
    return {"should_fire": True, "reason": f"{prev_status} → {to_status}"}


async def _fire_task_status_change(
    task: Any,
    event: dict[str, Any],
    triggered_by: str | None = None,
    skip_pending_rule_ids: frozenset[str] = frozenset(),
) -> bool:
    """任务自身状态变化事件：匹配 task_status_change 规则 → 守卫 → 路由。

    ``skip_pending_rule_ids``：本次评估补跑已触发过的规则，冷却拦截不再落 pending。
    """
    if not await _ensure_schema_once(str(task.id)):
        return False
    # 终态守卫：进入 done/cancelled 不再唤醒承接方（收口由通知/执行日志承担，
    # 避免「完成→唤醒→再改状态」的自激环）。backlog 也不触发（停车语义）。
    if is_terminal(task.status) or task.status == "backlog":
        return False
    prev_status = str(event.get("from_status") or "")
    to_status = str(event.get("to_status") or task.status or "")
    rules = await WorkTaskWakeup.filter(
        task_id=task.id, kind="task_status_change", enabled=True
    ).order_by("created_at")
    if not rules:
        return False
    for rule in rules:
        match = evaluate_task_status_change(rule, prev_status, to_status)
        if not match["should_fire"]:
            continue
        now = _utcnow()
        if _daily_count(rule.last_fire_summary, now) >= DAILY_FIRE_LIMIT:
            logger.warning("[work-task-wakeup] daily limit rule={} task={}", rule.id, task.id)
            continue
        chain = _chain_of(rule.last_fire_summary)
        if triggered_by:
            try:
                if _loop_decision(task_id=str(task.id), triggered_by=triggered_by, chain=chain):
                    await _pause_rule(rule, chain, triggered_by)
                    await _notify_loop_paused(task, str(rule.id))
                    continue
            except Exception as exc:  # noqa: BLE001 — 防环异常不拦触发
                logger.warning("[work-task-wakeup] loop decision failed rule={}: {}", rule.id, exc)
        if (remaining := _cooldown_remaining(rule, now)) is not None:
            logger.debug("[work-task-wakeup] status cooldown rule={} remaining={}s", rule.id, remaining)
            if str(rule.id) not in skip_pending_rule_ids:
                await _record_pending(
                    rule, kind="task_status_change", event=event,
                    reason=f"冷却窗内（剩余 {remaining}s），到期后的唤醒评估补跑",
                )
            continue
        lines = [f"{STATUS_LABELS.get(prev_status, prev_status)} → {STATUS_LABELS.get(to_status, to_status)}"]
        message = build_wake_message(task_id=str(task.id), lines=lines, instruction=rule.instruction or "")
        if await _route_fire(parent=task, message=message):
            await _record_chain(rule, {}, triggered_by)
            return True
    return False


async def _fire_comment_reply(
    task: Any,
    event: dict[str, Any],
    triggered_by: str | None = None,
    skip_pending_rule_ids: frozenset[str] = frozenset(),
) -> bool:
    """新评论事件：匹配 comment_reply 规则 → 守卫 → 路由。

    防自激：assignee agent 自己的评论不唤自己（与 collab leader 自触发抑制同口径）。
    ``skip_pending_rule_ids``：本次评估补跑已触发过的规则，冷却拦截不再落 pending。
    """
    if not await _ensure_schema_once(str(task.id)):
        return False
    if is_terminal(task.status) or task.status == "backlog":
        return False
    author_type = str(event.get("author_type") or "")
    author_id = str(event.get("author_id") or "")
    if author_type == "agent" and str(task.assignee_id or "") == author_id:
        logger.debug("[work-task-wakeup] skip self-comment wake task={} agent={}", task.id, author_id)
        return False
    rules = await WorkTaskWakeup.filter(
        task_id=task.id, kind="comment_reply", enabled=True
    ).order_by("created_at")
    if not rules:
        return False
    for rule in rules:
        now = _utcnow()
        if _daily_count(rule.last_fire_summary, now) >= DAILY_FIRE_LIMIT:
            logger.warning("[work-task-wakeup] daily limit rule={} task={}", rule.id, task.id)
            continue
        chain = _chain_of(rule.last_fire_summary)
        if triggered_by:
            try:
                if _loop_decision(task_id=str(task.id), triggered_by=triggered_by, chain=chain):
                    await _pause_rule(rule, chain, triggered_by)
                    await _notify_loop_paused(task, str(rule.id))
                    continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("[work-task-wakeup] loop decision failed rule={}: {}", rule.id, exc)
        if (remaining := _cooldown_remaining(rule, now)) is not None:
            logger.debug("[work-task-wakeup] comment cooldown rule={} remaining={}s", rule.id, remaining)
            # 冷却拦截落 pending（2026-11-20 修：此前有一条未投递评论被静默丢弃），
            # 持久化「有一条未投递评论」，冷却到期后的唤醒评估补投。
            if str(rule.id) not in skip_pending_rule_ids:
                await _record_pending(
                    rule, kind="comment_reply", event=event,
                    reason=f"有未投递评论（冷却窗剩余 {remaining}s），到期后的唤醒评估补投",
                )
            continue
        # 评论唤醒不带正文（agent 用 collab.comment.list 自读）；只给指针 + instruction。
        message = build_wake_message(task_id=str(task.id), lines=[], instruction=rule.instruction or "")
        if await _route_fire(parent=task, message=message):
            await _record_chain(rule, {}, triggered_by)
            return True
    return False
