"""Service layer for the work-task (Issue) domain.

落库实现（Tortoise）。状态机/派发判定用纯函数（``can_transition`` /
``decide_dispatch`` / ``evaluate_stage_advance``，见模块底部）；本层只做
DB 读写 + 状态推进 + 子任务 stage 检测，**不建会话**——派发决定
:class:`DispatchDecision` 由系统工作流（``agent.system_workflows`` 的
``system:work-task-lifecycle`` def）的 ``dispatch_task`` 节点执行（见
``try_start_lifecycle`` / ``wake_lifecycle`` / ``try_retire_lifecycle`` 三个
best-effort 接线点）。

依赖纪律
--------
* 不 import ``agent`` / ``taskflow`` / ``tasks`` / ``task_service``（并发热区）。
  会话派发由 route 层做（它住在 user_platform 内，可 import 兄弟模块）。
* 不 import ``models_task``（会话域）。会话只以 ``session_ids`` 的 UUID 字符串
  形式出现。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from loguru import logger
from tortoise.exceptions import IntegrityError

from .models_work_task import (
    ASSIGNEE_TYPES,
    BUILTIN_STATUSES,
    CANCEL_EDGES,
    STATUS_TO_CATEGORY,
    STAGES,
    TASK_PRIORITIES,
    TASK_TRANSITIONS,
    TERMINAL_STATUSES,
    WorkTask,
    can_transition,
    category_of,
    is_terminal,
)
from .models_work_task import STATUS_LABELS  # noqa: F401  (re-export for routes)

__all__ = [
    "TaskError",
    "InvalidTransition",
    "VersionConflict",
    "DispatchDecision",
    "WorkTaskService",
    "work_task_service",
    "evaluate_stage_advance",
    "decide_dispatch",
]


class TaskError(Exception):
    """任务域基础异常。"""


class InvalidTransition(TaskError):
    """非法的状态流转。"""


class VersionConflict(InvalidTransition):
    """乐观锁冲突：读到的 ``version`` 在写回前已被别人推进。

    继承 :class:`InvalidTransition`（``isinstance`` 判定不变，老代码照常兜住），
    但 route 层单独映射 **409 Conflict**——它与「状态机不允许这条边」（400）
    是两类错误：一个要刷新重试，一个要改请求。
    """


@dataclass(frozen=True)
class DispatchDecision:
    """派发决定：由 service 产出，调用方（route / worker）据此建会话。

    ``action`` 取值：

    * ``noop``           —— 不需要派发（assignee 是 member，或状态是 backlog）。
    * ``start_session``  —— 应为 ``assignee`` 建一个会话（Run）。
    * ``route_to_squad`` —— assignee 是 squad，交由 leader 决定（squad 落地前
      调用方自行处理或降级为 noop）。
    """

    action: str
    assignee_type: str | None = None
    assignee_id: str | None = None
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


# ──────────────────────────────────────────────────────────────────────────
# 序列化 / 发号
# ──────────────────────────────────────────────────────────────────────────


def _utcnow() -> datetime:
    """统一时间源（与 transition 里 ``datetime.now(timezone.utc)`` 一致）。

    ``QuerySet.update()`` 不触发 ``auto_now``，所以凡走 ``filter().update()``
    的写路径都必须显式带 ``updated_at=_utcnow()``。
    """
    return datetime.now(timezone.utc)


def _maybe_uuid(value: str | None) -> uuid.UUID | None:
    """列表查询参数宽松解析：空串 / 非法 UUID → None（当没传），不抛 400/500。

    仅用于 ``list`` 的可选 UUID 过滤参数（project_id / team_id / parent_task_id /
    created_by / version_id）——``transition`` / ``update`` / ``get`` 路径参数保持
    严格（直接 ``uuid.UUID(...)``），路径参数本就该有 422 兜底。"""
    if not value:
        return None
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        return None


#: 验收标准约束（对齐 multica 的轻量口径：条数与单项长度都有上限，防误贴大段文本）。
ACCEPTANCE_MAX_ITEMS = 50
ACCEPTANCE_MAX_ITEM_LEN = 2000


def _normalize_acceptance_criteria(value: Any) -> list[str]:
    """校验并归一验收标准数组：``list[str]``，每项非空、≤2000 字符、最多 50 条。

    先只支持纯字符串数组（对齐 multica ``issue.acceptance_criteria`` 的最小形态）；
    非法形态一律抛 :class:`TaskError`（create/update 由调用方转 400）。"""
    if not isinstance(value, (list, tuple)):
        raise TaskError("acceptance_criteria 必须是字符串数组")
    if len(value) > ACCEPTANCE_MAX_ITEMS:
        raise TaskError(f"acceptance_criteria 最多 {ACCEPTANCE_MAX_ITEMS} 条")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise TaskError("acceptance_criteria 每项必须是非空字符串")
        text = item.strip()
        if len(text) > ACCEPTANCE_MAX_ITEM_LEN:
            raise TaskError(f"acceptance_criteria 单项长度不能超过 {ACCEPTANCE_MAX_ITEM_LEN}")
        out.append(text)
    return out


def _parse_due_date(value: Any) -> datetime:
    """ISO 字符串 / datetime → datetime（naive 按 UTC）；无效格式抛 TaskError。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise TaskError(f"due_date 不是合法的 ISO 时间：{value!r}") from exc
    else:
        raise TaskError("due_date 必须是 ISO 时间字符串（如 2026-12-31 或 2026-12-31T18:00:00+08:00）")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso_utc(value: Any) -> str | None:
    """naive datetime（use_tz=False 读回的 UTC）→ 带 Z 的 ISO 字符串。

    原样 ``isoformat()`` 输出无时区标记，前端 ``new Date(...)`` 按**本地时区**
    解析，详情页创建时间差 8 小时。补 ``Z`` 显式标注 UTC（与
    conversation_store._iso_utc 同款口径）。None / 非 datetime 原样返回。
    """
    if isinstance(value, datetime):
        return value.isoformat() + "Z" if value.tzinfo is None else value.isoformat()
    return value


def _to_dict(task: WorkTask) -> dict[str, Any]:
    """WorkTask → 前端契约 dict。时间字段 ISO 字符串。"""
    return {
        "id": str(task.id),
        "code": task.code,
        "user_id": str(task.user_id),
        "team_id": str(task.team_id) if task.team_id else None,
        "project_id": str(task.project_id) if task.project_id else None,
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "status_category": task.status_category,
        "priority": task.priority,
        "assignee_type": task.assignee_type,
        "assignee_id": task.assignee_id,
        "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
        # 流程链：上一棒任务（与 parent 分离，见 models_work_task 字段注释）。
        "last_task_id": str(task.last_task_id) if task.last_task_id else None,
        "stage": task.stage,
        "labels": list(task.labels or []),
        "custom_props": dict(task.custom_props or {}),
        # 验收标准数组（对齐 multica issue.acceptance_criteria；当前为纯字符串数组）。
        "acceptance_criteria": list(task.acceptance_criteria or []),
        # 截止日期（ISO 字符串，未设置为 None）。
        "due_date": _iso_utc(task.due_date),
        # 流程环节取值（custom_props.attrs 的平铺视图）：前端创建弹框/详情/列表
        # 与「我的任务」直接读这个，不用再挖 custom_props。
        "attrs": dict((task.custom_props or {}).get("attrs") or {}),
        "session_ids": [str(s) for s in (task.session_ids or [])],
        "duplicate_of_id": str(task.duplicate_of_id) if task.duplicate_of_id else None,
        # D8 版本容器（裸 UUID）：详情页「关联版本」据此反查版本名。
        "version_id": str(task.version_id) if task.version_id else None,
        "created_by": str(task.created_by),
        "confirmed_by": str(task.confirmed_by) if task.confirmed_by else None,
        "confirmed_at": _iso_utc(task.confirmed_at),
        "created_at": _iso_utc(task.created_at),
        "updated_at": _iso_utc(task.updated_at),
        "finished_at": _iso_utc(task.finished_at),
        # 软删除（归档）时间；非空 = 已归档（列表默认过滤，get 仍可读）。
        "deleted_at": _iso_utc(task.deleted_at),
        "archived": bool(task.deleted_at),
        "version": task.version,
    }


def _jsonb_dict(value: Any) -> dict:
    """asyncpg 无 codec 时 JSONB 返回 JSON 文本，归一成 dict。"""
    import json

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


async def _load_project_attrs_def(project_id: str | None) -> list[dict[str, Any]]:
    """取项目自定义属性定义（custom_attrs）。项目为空/不存在 → []。"""
    if not project_id:
        return []
    try:
        pid = uuid.UUID(str(project_id))
    except (ValueError, AttributeError, TypeError):
        return []
    from .models_project import Project

    row = await Project.get_or_none(id=pid)
    return list(row.custom_attrs or []) if row else []


async def _validate_task_attrs(project_id: str | None, attrs_in: dict[str, Any]) -> dict[str, Any]:
    """按项目属性定义校验任务属性取值，返回干净 dict（供 custom_props.attrs）。

    * key 不在定义里 → 丢弃（读侧以项目定义为准，防止定义删了值残留）；
    * type 缺省 = ``select``（存量定义零迁移）：
      - select：单值，必须命中 enum；
      - multiselect：字符串数组，逐项命中 enum（去重保序）；
      - text：字符串原样；number：尝试转 int/float；
      - date / datetime：字符串原样（格式由前端 datetime-local/date 输入保证）。
    * select/multiselect 的选项可带颜色（``option_colors: {选项: 色值}``），仅展示用，不校验。
    """
    defs = await _load_project_attrs_def(project_id)
    if not defs and not attrs_in:
        return {}
    by_key = {str(d.get("key") or ""): d for d in defs if d.get("key")}
    out: dict[str, Any] = {}
    for key, value in (attrs_in or {}).items():
        d = by_key.get(str(key))
        if not d:
            continue
        attr_type = str(d.get("type") or "select")
        options = [str(o) for o in (d.get("enum") or [])]
        if attr_type in ("select", "multiselect"):
            if not options:
                continue  # 定义没选项 = 未定义，取值丢弃
            if attr_type == "select":
                if str(value) not in options:
                    raise TaskError(f"属性 {key} 取值必须是 {options} 之一（当前 {value!r}）")
                out[str(key)] = str(value)
            else:
                # multiselect：接受单值（旧数据/前端漏包）自动包成数组
                values = value if isinstance(value, list) else [value]
                picked: list[str] = []
                for v in values:
                    sv = str(v)
                    if sv not in options:
                        raise TaskError(f"属性 {key} 取值必须是 {options} 之一（当前 {sv!r}）")
                    if sv not in picked:
                        picked.append(sv)
                out[str(key)] = picked
        elif attr_type == "number":
            if value is None or value == "":
                continue
            try:
                out[str(key)] = int(value) if not isinstance(value, float) else value
            except (ValueError, TypeError):
                raise TaskError(f"属性 {key} 必须是数字（当前 {value!r}）") from None
        else:  # text / date / datetime：字符串原样
            if value is None or value == "":
                continue
            out[str(key)] = str(value)
    return out


async def _resolve_agent_runtime(agent_id: int) -> dict[str, Any] | None:
    """读 ``agents`` 行拿运行时三件套 + 模型配置：环境、指令、网关 Key、模型。

    agents 行即环境行（``TaskEnvironment`` 映射同一张表，pk=``env_id``），所以
    「派给某智能体」必须用它**自己的** env_id，而不是猜用户名下最近一个环境——
    后者会把活跑进别的智能体的目录/凭据里。metadata 取出来是为了 keyless 例外
    （``use_editor_credentials``：编辑器用它自带登录态跑）；model_mapping 取出来
    是为了编辑器型智能体的模型映射（见 ``_agent_model_fields``）。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, name, display_name, enabled, provider, main_model, main_api_key_id, env_id, "
            "       instructions, metadata, model_mapping, thinking FROM agents WHERE id=$1",
            int(agent_id),
        )
    if not row:
        return None
    result = dict(row)
    result["model_mapping"] = _jsonb_dict(result.get("model_mapping"))
    return result


def _agent_model_fields(row: dict[str, Any]) -> dict[str, Any]:
    """从智能体运行时行派生 ``create_task`` 的模型字段。

    编辑器型智能体（claude/codex/opencode/dsh/gemini/cursor）的模型配置是**映射**
    （``agents.model_mapping``，{main, slots}），描述的是编辑器侧模型菜单/角色，
    不是单一平台模型——把 ``main_model`` 当 models/model_id 传会把 claude 的档名
    别名（opus）当场拒掉、也会漏掉每个角色的翻译表。

    内置（lubricant）没有映射概念（LLM 就是一个平台模型），只走 ``main_model``；
    给它下发 model_mapping 反而会被 ``_normalize_model_mapping`` 按平台模型必填拦下。
    """
    provider = str(row.get("provider") or "lubricant").strip().lower() or "lubricant"
    mapping = row.get("model_mapping")
    if provider != "lubricant" and isinstance(mapping, dict) and mapping:
        return {"model_mapping": mapping}
    model = str(row.get("main_model") or "").strip()
    if model:
        return {"model_id": model, "models": [model]}
    return {}


async def _bind_session_issue(session_id: str, issue_id: str) -> None:
    """把会话行（mc_tasks）的 issue_id 回写成任务 id（最小闭环：会话终态不改
    任务状态，但任务详情页要能按 issue_id 反查执行记录）。

    ``task_service.create_task`` 只把 ``extra.issue_id`` 落到 mc_project_tasks；本
    回写补上 mc_tasks.issue_id（task_service 只读，故在这里用 ORM 直写）。best-effort：
    失败只记日志，不影响派发主路径。"""
    try:
        from .models_task import Task as _Session

        await _Session.filter(id=uuid.UUID(str(session_id))).update(issue_id=uuid.UUID(str(issue_id)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[work-task] session issue_id bind skipped: {}", exc)


async def _agent_session_trigger_context() -> tuple[bool, str | None]:
    """识别「本次流转是否来自 agent 会话（MCP 身份令牌上下文）」。

    返回 ``(via_agent_session, trigger_fingerprint)``：

    * ``via_agent_session=True``：当前调用栈里挂着 MCP 身份令牌（kind=identity，
      即 agent 任务会话 / 编辑器会话的调用）——此时 transition 里调用方自报的
      ``actor_id`` **不再被采信为 human**（防 agent 传 owner UUID 冒充人，
      把唤醒防环链清掉）。HTTP/REST 人路径没有该上下文，行为不变。
    * ``trigger_fingerprint``：会话绑定的任务 id（mc_tasks.issue_id → 工作任务
      id）合成的**真实触发源**指纹 ``wakeup:{task_id}``——防环链据此判定
      「同一来源第 N 次经过」，顶层任务不再是恒 None。会话未绑任务时退回
      ``wakeup:session:{session_id}``（同一会话跨重启仍稳定，配合
      agent_dispatch 的单在途会话去重，同一触发链落在同一指纹上）。

    best-effort：token 缺失 / 解析失败 / 模块不可用 → ``(False, None)``，调用方
    走原有推断路径。解析只对 MCP 调用发生（HTTP 路径早退，无额外查询）。
    """
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
    except Exception:  # noqa: BLE001 — 非 MCP 调用栈
        return False, None
    if not token:
        return False, None
    try:
        import builtin_tool_store

        resolved = await builtin_tool_store.resolve_token(token)
    except Exception:  # noqa: BLE001 — 解析失败按非 agent 会话处理
        return False, None
    if not resolved or resolved.get("kind") != "identity":
        return False, None
    target_id = str((resolved.get("token") or {}).get("target_id") or "").strip()
    if not target_id:
        return True, None
    try:
        target_uuid = uuid.UUID(target_id)
    except (ValueError, TypeError):
        return True, None
    try:
        from .models_task import Task as _Session

        rows = await _Session.filter(id=target_uuid).values_list("issue_id", flat=True)
        issue_id = rows[0] if rows else None
    except Exception:  # noqa: BLE001 — 会话行查不到退回 session 指纹
        issue_id = None
    if issue_id:
        return True, f"wakeup:{issue_id}"
    return True, f"wakeup:session:{target_id}"


def _allowed_transitions(current_status: str) -> list[str]:
    """从 current_status 可合法进入的内置状态列表（供前端状态选择器）。"""
    if current_status in TERMINAL_STATUSES:
        return []
    out: list[str] = []
    for candidate in BUILTIN_STATUSES:
        if candidate == current_status:
            continue
        if can_transition(current_status, candidate):
            out.append(candidate)
    return out


# 项目内自增编号：``TASK-001``（补零到 3 位；超过 999 自然进 4 位）。
CODE_PREFIX = "TASK"
# 编号形态：``{prefix}-{纯数字}``（如 TASK-001）。prefix 保留参数以便项目侧
# 后续换前缀；解析时按传入 prefix 精确匹配。
_CODE_SEQ_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]*)-(\d+)$")


async def _gen_legacy_code(user_id: uuid.UUID) -> str:
    """旧口径：user 内 ``WT-xxxx``（count+1，撞号靠 exists 探测顺延）。

    仅用于 **project_id 为空** 的任务（无法按项目分组时）。保留它与 TASK- 序列
    并存：无项目任务是历史形态，换号会让存量引用（截图/工单里的 WT-xxxx）
    更难对照；实现上也最简单（无需引入全局游标表）。"""
    base = await WorkTask.filter(user_id=user_id).count()
    for _ in range(8):
        code = f"WT-{base + 1:04d}"
        exists = await WorkTask.filter(user_id=user_id, code=code).exists()
        if not exists:
            return code
        base += 1
    # 兜底：用 hex 后缀，避免死循环
    return f"WT-{uuid.uuid4().hex[:6].upper()}"


async def _gen_code(
    user_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
    prefix: str = CODE_PREFIX,
) -> str:
    """按项目发号：``{prefix}-{nnn}``（项目内自增，补零到 3 位，如 ``TASK-001``）。

    * 有 project_id → 取该项目下已有 ``TASK-<数字>`` 码的最大数字后缀 +1。
    * project_id 为空 → 回退旧口径（``WT-xxxx``，见 :func:`_gen_legacy_code`）。

    **跨项目撞号的取舍**：``(user_id, code)`` 唯一索引是 user 维度，而序号是项目
    内自增——同一用户的两个项目都会从 001 起，必然撞号。这里先按项目 max+1 取号，
    再用 exists 顺延到该 user 下未占用的号（第二个项目因此可能得到 TASK-002 起）。
    同项目并发撞号仍由 ``create`` 的 IntegrityError 重试兜底（重试会重算 max）。
    """
    if project_id is None:
        return await _gen_legacy_code(user_id)

    codes = await WorkTask.filter(project_id=project_id).values_list("code", flat=True)
    n = 1
    for code in codes:
        m = _CODE_SEQ_RE.match(str(code or ""))
        if m and m.group(1) == prefix:
            n = max(n, int(m.group(2)) + 1)
    # (user_id, code) 唯一索引兜底：跳过该 user 下已被其它项目占用的号。
    while await WorkTask.filter(user_id=user_id, code=f"{prefix}-{n:03d}").exists():
        n += 1
    return f"{prefix}-{n:03d}"


# ──────────────────────────────────────────────────────────────────────────
# 系统工作流接线（issue 的派发/流转/收口由平台自持 def 的 run 驱动）
#
# 三处触发点（create / transition / 改派）都 best-effort：起 run 失败只记日志，
# 任务主路径永不因工作流不可用而失败（与 wake 的既有口径一致）。
# 唤醒语义：transition 用 **同一个 parked run** 的定向唤醒（wake_runs_for_task），
# 不再起第二条 run——两条 run 同时等一张图会重复派发。
# ──────────────────────────────────────────────────────────────────────────


async def try_start_lifecycle(task_id: str, event: str) -> int | None:
    """起一条系统工作流 run（best-effort）。"""
    try:
        from agent_service_v2.system_workflows import start_lifecycle_run

        return await start_lifecycle_run(str(task_id), event)
    except Exception:  # noqa: BLE001
        logger.warning("[work-task] system lifecycle run start failed task={}", task_id, exc_info=True)
        return None


async def try_retire_lifecycle(task_id: str) -> int:
    """收口：终态化该 issue 在途的系统 run（best-effort）。"""
    try:
        from agent_service_v2.system_workflows import retire_runs_for_task

        return await retire_runs_for_task(str(task_id))
    except Exception:  # noqa: BLE001
        logger.warning("[work-task] system lifecycle retire failed task={}", task_id, exc_info=True)
        return 0


async def wake_lifecycle(task_id: str) -> int:
    """定向唤醒：状态刚落库 → 续跑在等它的系统 run（best-effort）。"""
    try:
        from agent_service_v2 import workflow_service

        return await workflow_service.wake_runs_for_task(str(task_id))
    except Exception:  # noqa: BLE001
        logger.warning("[work-task] system lifecycle wake failed task={}", task_id, exc_info=True)
        return 0


class WorkTaskService:
    """任务域服务。落库 + 状态推进 + stage 检测。不建会话。"""

    # ── CRUD ──────────────────────────────────────────────────────────

    async def create(
        self,
        *,
        user_id: str,
        title: str,
        description: str | None = None,
        project_id: str | None = None,
        team_id: str | None = None,
        priority: int = 2,
        assignee_type: str | None = None,
        assignee_id: str | None = None,
        parent_task_id: str | None = None,
        last_task_id: str | None = None,
        stage: int | None = None,
        labels: Iterable[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        due_date: str | None = None,
        custom_props: dict[str, Any] | None = None,
        created_by: str | None = None,
        status: str = "todo",
        version: int = 1,
        start_lifecycle: bool = True,
    ) -> dict[str, Any]:
        """创建一个任务。默认 status='todo'（要「先别动」显式传 status='backlog'）。

        ``start_lifecycle``：落库成功后起系统工作流 run（created 事件 → 派发 + 停车
        等状态变化）。系统 def 自身（``run_task`` 节点）建的任务传 False——那条任务
        由创建它的图负责，不该再挂一条生命周期 run。
        """
        if not title or not title.strip():
            raise TaskError("标题不能为空")
        if priority not in TASK_PRIORITIES:
            raise TaskError(f"priority 必须是 {TASK_PRIORITIES}")
        if assignee_type and assignee_type not in ASSIGNEE_TYPES:
            raise TaskError(f"assignee_type 必须是 {ASSIGNEE_TYPES}")
        if stage is not None and stage not in STAGES:
            raise TaskError(f"stage 必须是 {STAGES} 或留空")
        if status not in BUILTIN_STATUSES:
            raise TaskError(f"status 必须是内置状态之一：{BUILTIN_STATUSES}")

        uid = uuid.UUID(user_id)
        creator = uuid.UUID(created_by) if created_by else uid

        # 自定义属性取值（交付流程「当前环节」等）：按项目属性定义校验并落
        # custom_props.attrs。select 限定枚举值；text/number 直接存。非法 key 静默
        # 丢弃（读侧以项目定义为准），value 非法抛 TaskError 由调用方转 400。
        attrs_in = dict((custom_props or {}).get("attrs") or {})
        attrs_out = await _validate_task_attrs(project_id, attrs_in)

        # 验收标准 / 截止日期：create 即校验（非法直接 400，不留脏数据）。
        criteria_out = _normalize_acceptance_criteria(acceptance_criteria) if acceptance_criteria else []
        due_out = _parse_due_date(due_date) if due_date else None

        # 父任务校验：存在 + 未终态 + stage 合法
        parent_uuid: uuid.UUID | None = None
        parent_task: WorkTask | None = None
        if parent_task_id:
            parent_uuid = uuid.UUID(parent_task_id)
            parent_task = await WorkTask.get_or_none(id=parent_uuid, user_id=uid)
            if parent_task is None:
                raise TaskError("父任务不存在或不属于当前用户")
            if is_terminal(parent_task.status):
                raise TaskError("父任务已处于终态，不能再拆子任务")
            # 子任务继承父的 project / team（未传则取父的）
            if project_id is None:
                project_id = str(parent_task.project_id) if parent_task.project_id else None
            if team_id is None:
                team_id = str(parent_task.team_id) if parent_task.team_id else None

        # 流程链：last_task_id = 本任务承接自哪一棒。显式给了就校验；没给但拆的是
        # 子任务 → 默认接在父任务后面（链路自动串起来，调用方不必每次传）。
        last_uuid: uuid.UUID | None = None
        if last_task_id:
            last_uuid = uuid.UUID(last_task_id)
            last_row = await WorkTask.get_or_none(id=last_uuid, user_id=uid)
            if last_row is None:
                raise TaskError("last_task_id 指向的任务不存在或不属于当前用户")
        elif parent_uuid is not None:
            last_uuid = parent_uuid

        # (user_id, code) 唯一索引兜底：_gen_code 的项目内 max+1 在并发下会撞号，
        # 捕获 IntegrityError 换号重试（最多 3 次），仍失败抛 TaskError。
        project_uuid = uuid.UUID(project_id) if project_id else None
        last_exc: Exception | None = None
        for attempt in range(3):
            code = await _gen_code(uid, project_uuid)
            try:
                row = await WorkTask.create(
                    id=uuid.uuid4(),
                    code=code,
                    user_id=uid,
                    team_id=uuid.UUID(team_id) if team_id else None,
                    project_id=project_uuid,
                    title=title.strip(),
                    description=description,
                    status=status,
                    status_category=category_of(status),
                    priority=priority,
                    assignee_type=assignee_type,
                    assignee_id=str(assignee_id) if assignee_id else None,
                    parent_task_id=parent_uuid,
                    last_task_id=last_uuid,
                    stage=stage,
                    labels=list(labels) if labels else [],
                    acceptance_criteria=criteria_out,
                    due_date=due_out,
                    custom_props={**(dict(custom_props) if custom_props else {}), "attrs": attrs_out},
                    session_ids=[],
                    created_by=creator,
                    version=version,
                )
                out = _to_dict(row)
                # 创建事实落 activity（2026-11-23）：动态流以此开头「谁创建了任务」。
                # actor=创建人（member=users.id；agent 创建时由 current_agent_id 反查）。
                # created_at 用 DB 行值（TIMESTAMPTZ 读回 naive UTC → helper 补时区）。
                try:
                    from .agent_identity import current_agent_id as _cur
                    from .service_task_activity import record_activity as _record_activity

                    agent_actor = await _cur()
                    await _record_activity(
                        task_id=row.id,
                        action="created",
                        actor_type="agent" if agent_actor else ("member" if creator else "system"),
                        actor_id=str(agent_actor) if agent_actor else (str(creator) if creator else ""),
                        details={
                            "status": status,
                            "assignee_type": assignee_type,
                            "assignee_id": str(assignee_id) if assignee_id else None,
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[work-task] record created activity failed: {}", exc)
                if parent_uuid is not None:
                    # 首次给任务拆子任务 → 播种内置唤醒规则（subtasks_finished），
                    # 规则挂在**父任务**上（子任务收口事件按它聚合）。幂等（已有
                    # 则不覆盖用户改过的 instruction）；失败 best-effort。
                    try:
                        from .service_work_task_wakeup import ensure_builtin_wakeup

                        await ensure_builtin_wakeup(parent_task)
                    except Exception:  # noqa: BLE001
                        logger.debug("[work-task] builtin wakeup rule seed failed (non-fatal)")
                if start_lifecycle:
                    # created 事件 → 系统工作流 run 负责派发并在下一步停车等状态变化。
                    # 先把 creator/成员承接人挂成订阅者：notify 节点（collab.*）按
                    # 订阅者投递收件箱，没订阅者时通知发不出去。
                    try:
                        from .service_collab import ensure_core_subscribers

                        await ensure_core_subscribers(out)
                    except Exception:  # noqa: BLE001
                        logger.debug("[work-task] core subscribers seed failed (non-fatal)")
                    await try_start_lifecycle(out["id"], "created")
                return out
            except IntegrityError as exc:
                last_exc = exc
                logger.warning(
                    "[work-task] code {} collided for user {} (attempt {}/3), retrying",
                    code, uid, attempt + 1,
                )
        raise TaskError(f"任务编号生成冲突（已重试 3 次）：{last_exc}")

    async def list(
        self,
        *,
        user_id: str,
        project_id: str | None = None,
        team_id: str | None = None,
        status: str | None = None,
        status_category: str | None = None,
        assignee_type: str | None = None,
        assignee_id: str | None = None,
        parent_task_id: str | None = None,
        last_task_id: str | None = None,
        created_by: str | None = None,
        version_id: str | None = None,
        priority: int | None = None,
        assigned: bool | None = None,
        include_subtasks: bool = True,
        order_by: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """列出任务（分页）。默认只返回顶层任务，include_subtasks 时含子任务。

        筛选维度（对齐 Multica issue 列表）：
        - ``assigned=True`` 只看已指派（assignee_type 非空）；``False`` 只看未指派。
        - ``created_by`` 按 creator 过滤（「我创建的」视图）。
        - ``version_id`` 按版本容器过滤。
        - ``priority`` 按优先级过滤。

        排序：默认 ``-created_at``；``order_by`` 只接受 ``due_date`` / ``-due_date``
        （白名单，避免任意列名拼进 ORDER BY），其余取值静默回落默认排序。
        """
        uid = uuid.UUID(user_id)
        # 软删除（2026-11-23）：归档任务默认不出现在列表/看板。
        qs = WorkTask.filter(user_id=uid, deleted_at__isnull=True)
        if project_uuid := _maybe_uuid(project_id):
            qs = qs.filter(project_id=project_uuid)
        if team_uuid := _maybe_uuid(team_id):
            qs = qs.filter(team_id=team_uuid)
        if status:
            qs = qs.filter(status=status)
        if status_category:
            qs = qs.filter(status_category=status_category)
        if assignee_type:
            qs = qs.filter(assignee_type=assignee_type)
        if assignee_id:
            # 文本过滤（agent 指派 id 是 int 字符串 "42"，不是 UUID 列）——不走 _maybe_uuid。
            qs = qs.filter(assignee_id=str(assignee_id))
        if parent_uuid := _maybe_uuid(parent_task_id):
            qs = qs.filter(parent_task_id=parent_uuid)
        elif not include_subtasks:
            qs = qs.filter(parent_task_id__isnull=True)
        if last_uuid := _maybe_uuid(last_task_id):
            qs = qs.filter(last_task_id=last_uuid)
        if created_uuid := _maybe_uuid(created_by):
            qs = qs.filter(created_by=created_uuid)
        if version_uuid := _maybe_uuid(version_id):
            qs = qs.filter(version_id=version_uuid)
        if priority is not None:
            qs = qs.filter(priority=priority)
        if assigned is True:
            qs = qs.filter(assignee_type__isnull=False)
        elif assigned is False:
            qs = qs.filter(assignee_type__isnull=True)

        total = await qs.count()
        if order_by in ("due_date", "-due_date"):
            # 主排序 due_date，尾部用 -created_at 保证同日期内稳定。
            rows = await qs.order_by(order_by, "-created_at").limit(limit).offset(offset)
        else:
            rows = await qs.order_by("-created_at").limit(limit).offset(offset)
        items = [_to_dict(r) for r in rows]

        # 顶层任务 + 子任务合一张表（前端按 parent_task_id 自行成树）
        if include_subtasks and parent_uuid is None:
            top_ids = [r.id for r in rows if not r.parent_task_id]
            if top_ids:
                children = await WorkTask.filter(parent_task_id__in=top_ids, deleted_at__isnull=True)
                items.extend(_to_dict(c) for c in children)

        return {"items": items, "total": total}

    async def get(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """取单个任务详情（含子任务、可流转状态列表）。"""
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        out = _to_dict(task)
        out["allowed_transitions"] = _allowed_transitions(task.status)
        children = await WorkTask.filter(parent_task_id=task.id, deleted_at__isnull=True).order_by("stage", "created_at")
        out["subtasks"] = [_to_dict(c) for c in children]
        return out

    async def flow(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """一条任务的完整流转图（供前端画图 + 点节点跳转）。

        从**当前任务**出发，沿 ``parent_task_id`` / ``last_task_id`` 无向连通，
        取整个连通分量——因此从中段打开也能看到前后的全部节点。节点取同一项目
        （项目为空时取该用户全部任务，上限 2000 防爆）。返回:

        ``{nodes: [...], edges: [{source,target,kind}], root_id, current_id}``

        ``kind``: ``parent`` = 派活关系，``flow`` = 流程链上一棒（跨队交接）。
        同一对节点两种关系都有时只留 parent（避免重边）。

        节点进度契约：每个 node 经 ``_to_dict`` 带全量字段，其中前端画图直接
        读 ``status`` / ``updated_at`` / ``due_date``；nodes 与 edges 共用**同一次
        筛选查询**（上面的 ``rows``），不产生额外 N+1。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")

        qs = WorkTask.filter(user_id=uid, deleted_at__isnull=True)
        if task.project_id:
            qs = qs.filter(project_id=task.project_id)
        rows = await qs.limit(2000).all()
        by_id = {r.id: r for r in rows}
        if task.id not in by_id:
            rows.append(task)
            by_id[task.id] = task

        # 无向邻接：parent 与 last 都算边（链路连通分量）。
        adj: dict[uuid.UUID, set[uuid.UUID]] = {}
        for r in rows:
            for link in (r.parent_task_id, r.last_task_id):
                if link and link in by_id:
                    adj.setdefault(r.id, set()).add(link)
                    adj.setdefault(link, set()).add(r.id)

        comp: set[uuid.UUID] = set()
        stack = [task.id]
        while stack:
            n = stack.pop()
            if n in comp:
                continue
            comp.add(n)
            stack.extend(adj.get(n, ()))

        nodes = [_to_dict(r) for r in rows if r.id in comp]
        edges: list[dict[str, str]] = []
        for r in rows:
            if r.id not in comp:
                continue
            if r.parent_task_id and r.parent_task_id in comp:
                edges.append({"source": str(r.parent_task_id), "target": str(r.id), "kind": "parent"})
            if (
                r.last_task_id
                and r.last_task_id in comp
                and r.last_task_id != r.parent_task_id
            ):
                edges.append({"source": str(r.last_task_id), "target": str(r.id), "kind": "flow"})

        root = next(
            (
                r
                for r in rows
                if r.id in comp and (not r.parent_task_id or r.parent_task_id not in comp)
            ),
            task,
        )
        return {
            "nodes": nodes,
            "edges": edges,
            "root_id": str(root.id),
            "current_id": str(task.id),
        }

    async def update(self, *, user_id: str, task_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """更新任务设置（覆盖传入的字段；未传的不动）。

        可编辑字段：title / description / priority / assignee_type / assignee_id /
        stage / labels / acceptance_criteria / due_date / project_id / version_id /
        confirmed_by……

        状态不在这里改——走 ``transition``（有状态机校验 + 流转记录 + 派发）。
        归属/编号不可改。空串视为清空。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")

        update_fields: dict[str, Any] = {}

        if "title" in fields:
            title = (fields.get("title") or "").strip()
            if not title:
                raise TaskError("标题不能为空")
            update_fields["title"] = title
        if "description" in fields:
            desc = fields.get("description")
            update_fields["description"] = (desc or None) if desc in (None, "") else str(desc)

        if "priority" in fields:
            priority = fields.get("priority")
            if priority not in TASK_PRIORITIES:
                raise TaskError(f"priority 必须是 {TASK_PRIORITIES}")
            update_fields["priority"] = int(priority)

        if "assignee_type" in fields or "assignee_id" in fields:
            new_type = fields.get("assignee_type", task.assignee_type)
            new_id = fields.get("assignee_id", task.assignee_id)
            if new_type and new_type not in ASSIGNEE_TYPES:
                raise TaskError(f"assignee_type 必须是 {ASSIGNEE_TYPES}")
            # 清空指派：type 为空即整体清空（id 一并落空，避免悬空 id）
            if not new_type:
                update_fields["assignee_type"] = None
                update_fields["assignee_id"] = None
            else:
                update_fields["assignee_type"] = new_type
                update_fields["assignee_id"] = str(new_id) if new_id else None
            # 记下改派前后（下面落 assignee_changed activity 用）
            _assignee_before = (task.assignee_type, task.assignee_id)
            _assignee_after = (
                update_fields.get("assignee_type"),
                update_fields.get("assignee_id"),
            )

        if "stage" in fields:
            stage = fields.get("stage")
            if stage is not None and stage not in STAGES:
                raise TaskError(f"stage 必须是 {STAGES} 或留空")
            update_fields["stage"] = int(stage) if stage else None

        if "labels" in fields:
            raw = fields.get("labels") or []
            if not isinstance(raw, (list, tuple)):
                raise TaskError("labels 必须是字符串数组")
            update_fields["labels"] = [str(x) for x in raw if str(x).strip()]

        # 验收标准 / 截止日期：与 attrs 同一增量口径——None/缺省 = 不动。
        # 清空语义：acceptance_criteria 传 []，due_date 传空串 ""（沿用本方法
        # 「空串视为清空」的惯例）。
        if "acceptance_criteria" in fields:
            raw = fields.get("acceptance_criteria")
            if raw is not None:
                update_fields["acceptance_criteria"] = _normalize_acceptance_criteria(raw)
        if "due_date" in fields:
            raw = fields.get("due_date")
            if raw == "":
                update_fields["due_date"] = None
            elif raw is not None:
                update_fields["due_date"] = _parse_due_date(raw)

        if "project_id" in fields:
            raw = fields.get("project_id")
            update_fields["project_id"] = uuid.UUID(str(raw)) if raw else None
        if "version_id" in fields:
            raw = fields.get("version_id")
            update_fields["version_id"] = uuid.UUID(str(raw)) if raw else None

        # 自定义属性（attrs）：按 key 增量更新（传 None/缺省的 key 不动）；
        # 传 `attrs` 整体时未出现的 key 视为清空——由调用方选择形态：
        #   fields["attrs"] = {...}            → 整体替换
        #   fields["attrs_patch"] = {...}      → 按 key 合并
        if "attrs" in fields or "attrs_patch" in fields:
            current = dict((task.custom_props or {}).get("attrs") or {})
            if "attrs" in fields:
                merged = dict(fields.get("attrs") or {})
            else:
                merged = {**current, **(fields.get("attrs_patch") or {})}
            pid = update_fields.get("project_id", task.project_id)
            validated = await _validate_task_attrs(str(pid) if pid else None, merged)
            cp = dict(task.custom_props or {})
            cp["attrs"] = validated
            update_fields["custom_props"] = cp

        if not update_fields:
            return _to_dict(task)

        update_fields["version"] = task.version + 1
        update_fields["updated_at"] = _utcnow()
        # 乐观锁：version 作为条件，并发下只有一个赢家；输家重读现版本后报冲突。
        updated = await WorkTask.filter(id=task.id, version=task.version).update(**update_fields)
        if updated == 0:
            current = await WorkTask.get(id=task.id)
            raise VersionConflict(
                f"任务已被并发修改（期望 version={task.version}，当前 version={current.version}），请刷新后重试"
            )
        task = await WorkTask.get(id=task.id)
        out = _to_dict(task)
        out["allowed_transitions"] = _allowed_transitions(task.status)

        # 改派事实落 activity（2026-11-23）：只记真正变化的（前后不同）。
        if "assignee_type" in fields or "assignee_id" in fields:
            _before = locals().get("_assignee_before")
            _after = locals().get("_assignee_after")
            if _before is not None and _after is not None and _before != _after:
                try:
                    from .agent_identity import current_agent_id as _cur
                    from .service_task_activity import record_activity as _record_activity

                    _agent_actor = await _cur()
                    await _record_activity(
                        task_id=task.id,
                        action="assignee_changed",
                        actor_type="agent" if _agent_actor else "member",
                        actor_id=str(_agent_actor) if _agent_actor else user_id,
                        details={
                            "from_type": _before[0],
                            "from_id": _before[1],
                            "to_type": _after[0],
                            "to_id": _after[1],
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[work-task] record assignee activity failed: {}", exc)

        # 改派（assignee 变更）触发派发（Multica 语义）：收口旧的 parked run，起
        # 一条 assigned 事件的新 run，从 dispatch 节点重新比较 assignee 指纹并派发。
        if "assignee_type" in fields or "assignee_id" in fields:
            await try_retire_lifecycle(str(task.id))
            out["lifecycle_run"] = await try_start_lifecycle(str(task.id), "assigned")
        return out

    async def delete(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """归档任务（软删除，2026-11-23 定案）：``deleted_at`` 落时间戳。

        删除纪律（对齐会话域 ``delete_task`` 的「删任务不删会话」，2026-11-23
        从硬删改为软删——用户要求「删除做成归档」）：

        * 只软删任务（Issue）行：``deleted_at = now()``，读侧（列表/看板/流程/
          进度）默认过滤；``get`` 仍可按 id 读取，供归档后查看/恢复。
        * 子任务级联归档（父任务没了，拆出来的工作单元不单独存在）。
        * 会话（mc_tasks）不删。
        * 动态（activity）与评论保留（归档不等于丢历史）。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        now = _utcnow()
        subtask_ids = await WorkTask.filter(parent_task_id=task.id).values_list("id", flat=True)
        subtask_count = len(subtask_ids)
        await WorkTask.filter(id__in=[task.id, *subtask_ids]).update(deleted_at=now)
        return {"deleted": True, "archived": True, "subtasks_deleted": subtask_count}

    # ── 状态流转 ──────────────────────────────────────────────────────

    async def transition(
        self,
        *,
        user_id: str,
        task_id: str,
        to_status: str,
        actor_id: str | None = None,
        reason: str | None = None,
        trigger_task_id: str | None = None,
    ) -> dict[str, Any]:
        """改变任务状态。返回 {task, dispatch} —— dispatch 由调用方据此建会话。

        :param trigger_task_id: 内部调用方可透传**真实触发源**任务 id（哪一棒的
            会话/流程推动了这次流转）。防环链指纹据此生成 ``wakeup:{id}``，优先于
            从被唤醒行反推（顶层任务反推恒 None）。MCP agent 会话调用无需传——
            身份令牌上下文会自动解析出触发源。
        """
        if to_status not in BUILTIN_STATUSES:
            raise TaskError(f"to_status 必须是内置状态之一：{BUILTIN_STATUSES}")
        # 带因流转（2026-11-22 定案）：待验收/阻塞必须携带原因——验收不带原因，
        # 审核人不知道要验什么；阻塞不带原因，看板挂着等人却不知道缺什么。
        # 校验收口在 service 层（MCP 面 2026-11-21 已做，REST 面此前裸奔）。
        if to_status in ("in_review", "blocked") and not str(reason or "").strip():
            label = {"in_review": "待验收", "blocked": "阻塞"}.get(to_status)
            raise TaskError(
                f"转 {label} 必须携带 reason："
                + ("说明交付了什么、验收要点/证据位置" if to_status == "in_review"
                   else "说明缺什么、需要谁提供")
            )
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        # no-op 同状态流转（2026-11-23 定案，对齐 multica）：目标=当前状态时
        # **静默接受、什么都不做**——不改状态、不写动态、不唤醒任何人、不报错。
        # agent 重复设一次状态不会拿到 400（不用写异常处理），语义是「它已经是
        # 这个状态了」。返回当前任务快照供调用方继续用。
        if str(task.status) == str(to_status):
            logger.debug("[work-task] no-op transition {} → {} ignored", task.id, to_status)
            out = _to_dict(task)
            out["allowed_transitions"] = _allowed_transitions(task.status)
            out["dispatch"] = {
                "action": "noop",
                "assignee_type": task.assignee_type,
                "assignee_id": task.assignee_id,
                "reason": "already_in_status",
            }
            out["noop"] = True
            return out
        if not can_transition(task.status, to_status):
            raise InvalidTransition(
                f"不允许 {task.status} → {to_status}（合法：{_allowed_transitions(task.status)}）"
            )
        # 流转前状态（backlog 补跑唤醒判定用；下面 task 会被重读覆盖）。
        prev_status = task.status

        # actor 身份归一（2026-11-20）：MCP 身份令牌上下文（agent 任务会话 /
        # 编辑器会话）里调用方自报的 actor_id 不可信——agent 能照抄 owner UUID
        # 冒充人，一旦被当作 human_actor 就会清掉唤醒防环链。这里**只算一次**：
        # agent 会话里 actor 强制交回任务属主（= 机器流转，不算人介入），
        # 后续 confirmed_by/reviews 记录与唤醒判定同用这一归一值。HTTP/REST
        # 人路径没有该上下文，取值不变。
        via_agent_session, agent_trigger_fp = await _agent_session_trigger_context()
        if not agent_trigger_fp and trigger_task_id:
            agent_trigger_fp = f"wakeup:{str(trigger_task_id).strip()}"
        if via_agent_session and actor_id:
            actor_id = user_id
        # 真实 agent 身份（2026-11-23）：上一步把 actor 归一成属主（防冒充），但
        # activity 要署真实 agent——principal 票也能反查（见 agent_identity）。
        from .agent_identity import current_agent_id as _current_agent_id

        try:
            agent_actor_id = await _current_agent_id()
        except Exception:  # noqa: BLE001 — 身份解析失败按无 agent 处理
            agent_actor_id = None

        # 进 in_review 时记录审核人（actor）；进 done 时记录确认人 + confirmed_at
        now = _utcnow()
        update_fields: dict[str, Any] = {
            "status": to_status,
            "status_category": category_of(to_status),
            "version": task.version + 1,
            "updated_at": now,
        }
        if is_terminal(to_status):
            update_fields["finished_at"] = now
        if to_status == "in_review" and actor_id:
            update_fields["confirmed_by"] = uuid.UUID(actor_id)
            update_fields["confirmed_at"] = now
        if to_status == "done" and actor_id:
            update_fields["confirmed_by"] = uuid.UUID(actor_id)
            update_fields["confirmed_at"] = now
        # reviews 轨迹已于 2026-11-23 退役：状态事实统一落 mc_work_task_activity
        # （见下方 record_activity）。旧数据交给 database._migrate_work_task_activity
        # 回填，custom_props.reviews 里的存量不动（审计保留）。

        # 乐观锁：version 作为条件。并发下后到的那个影响行数为 0 → 冲突。
        updated = await WorkTask.filter(id=task.id, version=task.version).update(**update_fields)
        if updated == 0:
            current = await WorkTask.get(id=task.id)
            raise VersionConflict(
                f"任务已被并发修改（期望 version={task.version}，当前 version={current.version}），请刷新后重试"
            )
        task = await WorkTask.get(id=task.id)

        # 状态事实落 activity（2026-11-23）：**无论有无 reason 都写**——此前
        # reviews 只在带 reason 时落，backlog→todo→in_progress 这类流转在动态流
        # 完全不可见。actor 优先署真实 agent（principal 票可反查），否则人/系统。
        try:
            from .service_task_activity import record_activity as _record_activity

            if agent_actor_id:
                _ra_type, _ra_id = "agent", str(agent_actor_id)
            elif actor_id:
                _ra_type, _ra_id = "member", str(actor_id)
            else:
                _ra_type, _ra_id = "system", ""
            await _record_activity(
                task_id=task.id,
                action="status_changed",
                actor_type=_ra_type,
                actor_id=_ra_id,
                details={"from": prev_status, "to": to_status, "reason": reason or None},
                created_at=now,
            )
        except Exception as exc:  # noqa: BLE001 — 动态是增值路径
            logger.debug("[work-task] record status activity failed: {}", exc)

        # 派发决定：进 in_progress 且 assignee 是 agent → start_session
        decision = decide_dispatch(
            assignee_type=task.assignee_type,
            assignee_id=task.assignee_id,
            status=task.status,
        )

        result = _to_dict(task)
        result["dispatch"] = {
            "action": decision.action,
            "assignee_type": decision.assignee_type,
            "assignee_id": decision.assignee_id,
            "reason": decision.reason,
        }
        result["allowed_transitions"] = _allowed_transitions(task.status)

        # 若是子任务进入终态 → 触发父任务 stage 检查（返回是否该唤醒父）
        if task.parent_task_id and is_terminal(to_status):
            stage_info = await self.advance_stage(
                user_id=user_id, parent_task_id=str(task.parent_task_id)
            )
            result["stage_advance"] = stage_info
            # 唤醒父任务承接方：**规则层优先，旧硬编码兜底**。
            #
            # * 父任务有 enabled 的 subtasks_finished 规则 → 事件归规则层所有
            #   （守卫拦截 = 冷却/终态/backlog/无增量，是规则要表达的语义，不回退）；
            # * 父任务没有规则（存量任务/规则层不可用/判定失败）→ 按旧路径兜底
            #   （squad → assign_to_squad 重新整轮唤醒），行为与改造前完全一致。
            # 事件结构：{"type": ..., "subtask_status": ...}——子任务新状态由
            # 规则层的 spec.statuses 命中判定用。best-effort：规则层任何异常都在
            # 其内部收口（返回 False），这里再兜一层，唤醒失败不影响流转本身。
            #
            # 触发链防环接线（multica「第三次经过同链暂停」）：
            # * 人类介入（无 agent 会话上下文且 actor_id 是本次流转发起人本人，
            #   REST 路由恒传）→ 链清零；
            # * 机器触发 → 带回指指纹。**优先信任真实触发源**（agent 会话绑定的
            #   任务 id；内部调用方可用 trigger_task_id 透传），而不是从被唤醒
            #   行的 parent_task_id/last_task_id 反推——顶层任务反推恒 None 会让
            #   防环指纹彻底失效（2026-11-20 修）。
            # * 旧兜底路径无规则可停 → legacy_wake_guard 计数，同链第 3 次降级
            #   当日上限并告警。防环自身异常全部在 wakeup 层吞掉，不炸流转。
            try:
                parent = await WorkTask.get_or_none(id=task.parent_task_id)
                if parent is not None:
                    from .service_work_task_wakeup import (
                        clear_task_chain,
                        evaluate_and_fire,
                        has_active_rule,
                        infer_trigger_fingerprint,
                        legacy_wake_guard,
                    )

                    # actor 冒充防线（2026-11-20）：human_actor 只在 **无 agent
                    # 会话上下文** 且 actor 标记为本人时才成立。agent 会话上下
                    # 文里的 actor 已在入口归一到属主（见 transition 顶部），这里
                    # 的 via_agent_session 是第二道否决——即使将来有路径绕过入口
                    # 归一，冒充也不可能被当成「人介入」去清防环链。
                    human_actor = bool(
                        not via_agent_session
                        and actor_id
                        and str(actor_id) == str(user_id)
                    )
                    triggered_by = None if human_actor else (
                        agent_trigger_fp
                        or infer_trigger_fingerprint(
                            parent.parent_task_id or parent.last_task_id
                        )
                    )
                    if human_actor:
                        try:
                            await clear_task_chain(str(parent.id))
                        except Exception as exc:  # noqa: BLE001 — 清链失败不影响唤醒
                            logger.debug("[work-task] clear wakeup chain failed: {}", exc)
                    if await has_active_rule(str(parent.id)):
                        result["wakeup_fired"] = await evaluate_and_fire(
                            parent,
                            {"type": "subtask_terminal", "subtask_status": to_status},
                            triggered_by=triggered_by,
                        )
                    elif parent.assignee_type == "squad" and parent.assignee_id:
                        # 旧路径兜底：小队承接的父任务，子任务收口 → 唤醒该队 leader
                        # 复盘/推进（multica 语义：member 汇报 → leader 再评估）。
                        # 防环：legacy 链同指紋第 3 次 → 降级当日上限，超限跳过。
                        if await legacy_wake_guard(parent):
                            from . import service_squad as _squad_svc

                            await _squad_svc.assign_to_squad(
                                squad_id=parent.assignee_id,
                                task_id=str(parent.id),
                                requester_id=str(parent.user_id),
                            )
                        else:
                            result["wakeup_legacy_skipped"] = "loop_guard"
            except Exception as exc:  # noqa: BLE001
                logger.debug("[work-task] parent wake (rule/legacy) failed: {}", exc)

        # 父任务离开 backlog → 补跑挂起的唤醒规则（pending_fire，multica 语义：
        # backlog 期间事件不丢，只推迟）。best-effort，失败不影响流转。
        # 人发起的流转顺带清链（人介入打断环嫌疑），与子任务收口同口径。
        if prev_status == "backlog" and to_status != "backlog":
            try:
                from .service_work_task_wakeup import clear_task_chain, evaluate_and_fire, has_active_rule

                if not via_agent_session and actor_id and str(actor_id) == str(user_id):
                    try:
                        await clear_task_chain(str(task.id))
                    except Exception as exc:  # noqa: BLE001 — 清链失败不影响补跑
                        logger.debug("[work-task] clear wakeup chain failed: {}", exc)
                if await has_active_rule(str(task.id)):
                    result["wakeup_pending_fired"] = await evaluate_and_fire(
                        task, "left_backlog", triggered_by=agent_trigger_fp
                    )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[work-task] pending wakeup replay failed: {}", exc)

        # 系统工作流接线：终态 → 收口在途 run（图不必再跑，避免留一条等到超时的
        # 僵尸 run）；非终态 → 定向唤醒在等它的 run（省一条 run，续跑到 gate 再按
        # 新状态分流）。
        if is_terminal(to_status):
            result["lifecycle_retired"] = await try_retire_lifecycle(str(task.id))
        else:
            await wake_lifecycle(str(task.id))

        # blocked / in_review 必达通知（2026-11-21 修，对齐 multica handoff 判定
        # ——started 且 ≠in_progress 即交接给人）：此前 blocked 的通知完全依赖
        # lifecycle run 存活（parked run 被 wake 后走 notify_blocked 节点），run
        # 缺失/已超时收口后 blocked **静默**——订阅者不知情、无人处理（TASK-010
        # 实证）。这里 transition 内直调一次：订阅者收件箱 + 外发通道。与
        # notify_blocked 节点共用同一 dedupe_key（event_type:task_id:user_id，
        # 5 分钟窗），双路径并发也不刷屏。子任务闸门在 _notify_subscribers 内
        # （子任务流转不进人的收件箱），无需在此区分。
        if to_status in ("blocked", "in_review"):
            try:
                from .service_collab import activity_notify

                await activity_notify(
                    task_id=str(task.id),
                    event_type="collab.status_changed",
                    title=f"{task.code} 状态流转 → {to_status}",
                    message=reason or f"{prev_status} → {to_status}",
                    actor_user_id=str(actor_id) if actor_id and not via_agent_session else None,
                    to_status=to_status,
                )
            except Exception as exc:  # noqa: BLE001 — 通知失败不影响流转
                logger.debug("[work-task] direct status notify failed: {}", exc)

        # （2026-11-23 移除）此前的 blocked 自动系统评论已退役：它与状态流转同事实，
        # 与 activity 的 status_changed 行重复展示（「一次 blocked 三条动态」的元凶
        # 之一）。blocked 的可读原因现在由 activity 行承载（前端渲染 from→to + reason），
        # 富文本说明仍由 agent 自己的评论或 task_service 运行期失败评论提供。

        # 唤醒规则层：task_status_change 规则（2026-11-19 接线，此前可建不触发）。
        # 终态/backlog 规则层内部守卫拦截；best-effort，不炸流转。链指纹与子任务
        # 收口同口径：人介入（actor==本人）不产生链指纹（人介入即打断）。
        try:
            from .service_work_task_wakeup import (
                evaluate_and_fire,
                has_active_rule,
                infer_trigger_fingerprint,
            )

            if await has_active_rule(str(task.id), kind="task_status_change"):
                human_actor = bool(
                    not via_agent_session and actor_id and str(actor_id) == str(user_id)
                )
                result["status_wakeup_fired"] = await evaluate_and_fire(
                    task,
                    {
                        "type": "task_status_change",
                        "from_status": prev_status,
                        "to_status": to_status,
                    },
                    triggered_by=None if human_actor else (
                        agent_trigger_fp
                        or infer_trigger_fingerprint(
                            task.parent_task_id or task.last_task_id
                        )
                    ),
                )
        except Exception as exc:  # noqa: BLE001 — 规则层失败不影响流转
            logger.debug("[work-task] status-change wakeup failed: {}", exc)

        return result

    def allowed_transitions(self, current_status: str) -> list[str]:
        """从 current_status 可合法进入的内置状态列表（供前端状态选择器）。"""
        return _allowed_transitions(current_status)

    # ── 子任务 ────────────────────────────────────────────────────────

    async def dispatch_subtask(
        self,
        *,
        user_id: str,
        parent_task_id: str,
        title: str,
        description: str | None = None,
        assignee_type: str | None = None,
        assignee_id: str | None = None,
        stage: int | None = None,
        last_task_id: str | None = None,
        priority: int = 2,
    ) -> dict[str, Any]:
        """在父任务下建一个子任务，继承父的 project/team。子任务独立推进。"""
        return await self.create(
            user_id=user_id,
            title=title,
            description=description,
            priority=priority,
            assignee_type=assignee_type,
            assignee_id=assignee_id,
            parent_task_id=parent_task_id,
            last_task_id=last_task_id,
            stage=stage,
            created_by=user_id,
        )

    async def advance_stage(
        self,
        *,
        user_id: str,
        parent_task_id: str,
    ) -> dict[str, Any]:
        """检查父任务子任务分批推进，返回是否该唤醒父任务。

        本方法不真正唤醒（那是会话/通知域的事），只给结论。
        """
        parent = await WorkTask.get_or_none(id=uuid.UUID(parent_task_id))
        if parent is None:
            raise TaskError("父任务不存在")
        children = await WorkTask.filter(parent_task_id=parent.id, deleted_at__isnull=True)
        child_dicts = [
            {"stage": c.stage, "status": c.status, "id": str(c.id), "title": c.title}
            for c in children
        ]
        result = evaluate_stage_advance(child_dicts)
        # 若该唤醒父任务且父 assignee 是 agent → 在 result 里带出派发决定，
        # 由调用方（route / worker）据此起 leader 会话决定下一批
        if result["should_wake"] and parent.assignee_type == "agent" and parent.assignee_id:
            result["wake_dispatch"] = {
                "action": "start_session",
                "assignee_type": "agent",
                "assignee_id": parent.assignee_id,
                "reason": f"stage {result.get('completed_stage')} 收口，唤醒父任务 leader 决定下一批",
            }
        elif result["should_wake"] and parent.assignee_type == "squad" and parent.assignee_id:
            # 小队承接的父任务：本方法只表达「该唤醒 squad」，**不真正唤醒**
            # （真实唤醒动作在 transition 的子任务收口路径——assign_to_squad
            # 重唤 leader）。两处不会叠加：transition 调用本方法后只取
            # stage_info 落 result["stage_advance"]，不消费 wake_dispatch；
            # 它对 squad 只走 assign_to_squad 一条路。本字段供 route / 其他
            # 调用方按需路由（action 与 decide_dispatch 的 squad 口径一致）。
            result["wake_dispatch"] = {
                "action": "route_to_squad",
                "assignee_type": "squad",
                "assignee_id": parent.assignee_id,
                "reason": f"stage {result.get('completed_stage')} 收口，唤醒小队 leader 决定下一批",
            }
        else:
            result["wake_dispatch"] = None
        return result

    # ── 其他 ──────────────────────────────────────────────────────────

    async def mark_duplicate(
        self,
        *,
        user_id: str,
        task_id: str,
        original_task_id: str,
    ) -> dict[str, Any]:
        """把任务标记为重复：指向原任务并置为 cancelled。关系只有一层。"""
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")
        if task.duplicate_of_id is not None:
            raise TaskError("本任务已是重复标记，不能再次标记")
        orig_uuid = uuid.UUID(original_task_id)
        original = await WorkTask.get_or_none(id=orig_uuid)
        if original is None:
            raise TaskError("原任务不存在")
        if original.duplicate_of_id is not None:
            raise TaskError("原任务本身也是重复标记，关系只允许一层")
        if orig_uuid == task.id:
            raise TaskError("不能标记自己为重复")
        # 已终态/已取消的任务不再改状态（2026-11-23：此前绕过 can_transition，
        # done/cancelled 也会被照写 cancelled 并标 duplicate，语义错误）。
        if is_terminal(task.status):
            raise TaskError(f"任务已处于终态（{task.status}），不能标记为重复")

        prev_status = task.status
        update_fields: dict[str, Any] = {
            "duplicate_of_id": orig_uuid,
            "status": "cancelled",
            "status_category": "closed",
            "finished_at": _utcnow(),
            "version": task.version + 1,
            "updated_at": _utcnow(),
        }
        updated = await WorkTask.filter(id=task.id, version=task.version).update(**update_fields)
        if updated == 0:
            current = await WorkTask.get(id=task.id)
            raise TaskError(
                f"任务已被并发修改（期望 version={task.version}，当前 version={current.version}），请刷新后重试"
            )
        task = await WorkTask.get(id=task.id)

        # 动态：本任务 status_changed + duplicate_marked（双向各一条，对齐 multica
        # duplicate_marked/duplicate_added 双端记录）。
        try:
            from .service_task_activity import record_activity as _record_activity

            await _record_activity(
                task_id=task.id,
                action="status_changed",
                actor_type="member",
                actor_id=user_id,
                details={"from": prev_status, "to": "cancelled", "reason": "标记为重复"},
            )
            await _record_activity(
                task_id=task.id,
                action="duplicate_marked",
                actor_type="member",
                actor_id=user_id,
                details={
                    "original_id": str(orig_uuid),
                    "direction": "marked",
                },
            )
            await _record_activity(
                task_id=original.id,
                action="duplicate_marked",
                actor_type="member",
                actor_id=user_id,
                details={
                    "original_id": str(task.id),
                    "direction": "added",
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[work-task] record duplicate activity failed: {}", exc)
        # 取消是终态：收口生命周期 run（对齐 transition 的 terminal 收口）。
        try:
            await try_retire_lifecycle(str(task.id))
        except Exception:  # noqa: BLE001
            logger.debug("[work-task] retire lifecycle after duplicate failed")
        return _to_dict(task)

    async def list_duplicates(self, *, user_id: str, original_task_id: str) -> list[dict[str, Any]]:
        """列出标记为某任务重复的任务。"""
        uid = uuid.UUID(user_id)
        rows = await WorkTask.filter(
            user_id=uid, duplicate_of_id=uuid.UUID(original_task_id), deleted_at__isnull=True
        )
        return [_to_dict(r) for r in rows]

    # ── 会话回写 hook（由会话域调用，service 不 import 会话域） ────────

    async def attach_session(
        self,
        *,
        task_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        """会话域创建会话后回写：把 session_id 追加到任务的 session_ids。

        由系统工作流的 dispatch 节点（经 ``dispatch_existing``）在建会话成功后调用。
        本方法不校验 user（会话域已校验），只做幂等追加。

        并发语义：version 条件更新；撞车（影响行数 0）时重读最新行再试——
        追加是幂等集合操作，重读后合并即可，不对外报冲突。
        """
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id))
        if task is None:
            raise TaskError("任务不存在")
        for _ in range(3):
            sids = [str(s) for s in (task.session_ids or [])]
            if session_id in sids:
                return _to_dict(task)
            sids.append(session_id)
            updated = await WorkTask.filter(id=task.id, version=task.version).update(
                session_ids=sids,
                version=task.version + 1,
                updated_at=_utcnow(),
            )
            if updated:
                break
            # 并发撞车：重读最新行（可能已被别人追加过同一个 session）。
            task = await WorkTask.get(id=task.id)
        else:
            # 3 次都撞车（极端争用）：不再重试，返回最后一次读到的行。
            return _to_dict(task)
        task = await WorkTask.get(id=task.id)
        return _to_dict(task)

    async def get_unscoped(self, task_id: str) -> dict[str, Any]:
        """按 id 读任务（**不校验归属**）。仅供系统工作流的 dispatch 节点使用：
        系统 def 的 run owner 是平台哨兵，节点要先用 task_id 反查真实主人再按
        主人身份调 ``dispatch_existing``。"""
        task = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)))
        if task is None:
            raise TaskError("任务不存在")
        return _to_dict(task)

    async def record_dispatch(
        self,
        *,
        task_id: str,
        assignee_type: str | None,
        assignee_id: str | None,
        session_id: str | None = None,
        routed: bool = False,
        notified: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        """记录「上次派发的 assignee 指纹」（``custom_props.system_dispatch``）。

        dispatch_task 节点执行前用它与当前 assignee 比较，不同才重新分派（幂等再入，
        即「改派触发派发」的判定源）。``session_id``/``routed``/``notified`` 都是
        「这个指纹已经真正处理过」的证据（缺一即视为没派过）。并发语义与
        ``attach_session`` 同：version 条件更新，撞车重读合并，不对外报冲突。
        """
        task = await WorkTask.get_or_none(id=uuid.UUID(str(task_id)))
        if task is None:
            raise TaskError("任务不存在")
        fingerprint = f"{assignee_type}:{assignee_id}" if assignee_type and assignee_id else ""
        for _ in range(3):
            cp = dict(task.custom_props or {})
            prev = dict(cp.get("system_dispatch") or {})
            cp["system_dispatch"] = {
                "assignee": fingerprint,
                "session_id": session_id or prev.get("session_id") or "",
                "routed": bool(routed or prev.get("routed")),
                "notified": bool(notified or prev.get("notified")),
                "note": note,
                "at": _utcnow().isoformat(),
            }
            updated = await WorkTask.filter(id=task.id, version=task.version).update(
                custom_props=cp, version=task.version + 1, updated_at=_utcnow(),
            )
            if updated:
                break
            task = await WorkTask.get(id=task.id)  # 并发撞车：重读再试
        return await self.get_unscoped(str(task_id))

    # ── 派发已有任务（工作流 run_task 调用点） ─────────────────────────

    async def _mark_dispatch_started_in_progress(self, task: "WorkTask") -> bool:
        """单 agent 派发成功：行级推进 ``todo`` → ``in_progress``（2026-11-21）。

        小队路径有 ``service_squad._mark_accepted_in_progress`` 做这件事，直接
        指派 agent 的派发没有——TASK-020 实证：会话在跑、消息 completed，任务
        页却挂在「待办」，用户完全看不出已经开工。与 squad 同款只做行级更新：
        不走 ``transition``（会触发 lifecycle wake + dispatch 决定，派发路径上
        成环），带 version CAS + reviews 审计，幂等（仅 todo 才动）。
        """
        if (task.status or "") != "todo":
            return False
        now = _utcnow()
        from .models_work_task import category_of

        # reviews 轨迹已退役（2026-11-23）：状态事实统一落 activity 表。
        updated = await WorkTask.filter(id=task.id, version=task.version).update(
            status="in_progress",
            status_category=category_of("in_progress"),
            version=task.version + 1,
            updated_at=now,
        )
        if updated:
            logger.info("[work-task] {} 派发自动流转 todo→in_progress", task.code)
            try:
                from .service_task_activity import record_activity as _record_activity

                await _record_activity(
                    task_id=task.id,
                    action="status_changed",
                    actor_type="system",
                    actor_id="",
                    details={"from": "todo", "to": "in_progress", "reason": "派发成功自动流转"},
                    created_at=now,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[work-task] record dispatch activity failed: {}", exc)
        return bool(updated)

    async def mark_dispatch_failed(
        self,
        *,
        task_id: str,
        message: str,
    ) -> bool:
        """派发异常的统一收口：**绝不吞掉、直接把任务转 ``blocked`` 并把原因显示在页面上**。

        基本准则：派发一旦异常，不能让任务停在「无声的待办」里空转（TASK-009 实证：
        dispatch 节点把 SquadError 塞进 ``squad_error`` 字段后没人再看，run 停在 wait
        死等 30 天，页面毫无异常可见）。这里做三件事：

        1. 原因写 ``custom_props.system_dispatch.last_error``（进度页 collect_blockers
           / ``_last_error_text`` 直接可读）；
        2. 行级把 ``todo``/``in_progress`` 推进到 ``blocked``——任务从「待办」变成页面
           上可见的「受阻」，并写一条 ``dispatch_failed`` 动态（前端已渲染「派发失败：
           原因」），再发一条收件箱通知；
        3. 与 ``_mark_dispatch_started_in_progress`` 同款**行级** CAS 更新，不走
           ``transition``（派发图内部走 transition 会触发 lifecycle wake 成环）。

        幂等：当前不在 todo/in_progress 时不重挪状态（只补 last_error/activity）。
        返回是否把状态挪到了 ``blocked``。全部 best-effort，异常只记日志——**绝不
        再向上抛**，失败落盘是兜底，不能反过来炸派发调用方。
        """
        try:
            from .models_work_task import WorkTask as _WT, category_of
            from .service_task_activity import record_activity as _record_activity

            task = await _WT.get_or_none(id=uuid.UUID(str(task_id)))
            if task is None:
                return False
            msg = (str(message) or "派发失败")[:500]
            now = _utcnow()
            moved = False
            for _ in range(3):
                cp = dict(task.custom_props or {})
                sd = dict(cp.get("system_dispatch") or {})
                # 与 task_service._writeback_issue_dispatch_error 同口径 dict 形状，
                # progress 的 collect_blockers / _last_error_text 直接可读。
                sd["last_error"] = {
                    "status": "blocked",
                    "reason": "dispatch_failed",
                    "code": "",
                    "error": msg,
                    "at": now.isoformat(),
                }
                cp["system_dispatch"] = sd
                fields: dict[str, Any] = {
                    "custom_props": cp,
                    "version": task.version + 1,
                    "updated_at": now,
                }
                if (task.status or "") in ("todo", "in_progress"):
                    fields["status"] = "blocked"
                    fields["status_category"] = category_of("blocked")
                    moved = True
                updated = await _WT.filter(id=task.id, version=task.version).update(**fields)
                if updated:
                    break
                task = await _WT.get(id=task.id)  # 并发撞车：重读再试
            logger.warning("[work-task] {} 派发失败→blocked：{}", task.code, msg)
            try:
                await _record_activity(
                    task_id=task.id,
                    action="dispatch_failed",
                    actor_type="system",
                    actor_id="",
                    details={"reason": msg},
                    created_at=now,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[work-task] record dispatch-failed activity failed: {}", exc)
            try:
                from .service_collab import activity_notify

                await activity_notify(
                    task_id=str(task.id),
                    event_type="collab.status_changed",
                    title="任务派发受阻",
                    message=f"任务派发失败，需要人工处理：{msg[:200]}",
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("[work-task] dispatch-failed notify skipped: {}", exc)
            return moved
        except Exception:  # noqa: BLE001 — 兜底落盘失败也不能反噬调用方
            logger.warning("[work-task] mark_dispatch_failed failed task={}: {}", task_id, exc_info=True)
            return False

    async def dispatch_existing(self, *, user_id: str, task_id: str) -> dict[str, Any]:
        """为已存在的任务解析环境并建会话（派发）。

        语义对齐系统工作流的 dispatch 分支：环境解析是
        best-effort（解析不到建存储态草稿），会话建好后回写 ``attach_session`` 并把
        会话的 ``issue_id`` 反向落库（任务详情页按 issue_id 反查执行记录）。

        :param user_id: 任务归属用户（工作流 run 的 owner）。
        :param task_id: 已创建的任务 id。
        :returns: ``{"action": "start_session", "session_id": ..., "env_id": ...}``
                  或 ``{"action": "noop"|"route_to_squad", "reason": ...}``。

        :raises TaskError: 任务不存在/不属于该用户，或会话创建失败。
        """
        uid = uuid.UUID(user_id)
        task = await WorkTask.get_or_none(id=uuid.UUID(task_id), user_id=uid)
        if task is None:
            raise TaskError("任务不存在或不属于当前用户")

        decision = decide_dispatch(
            assignee_type=task.assignee_type,
            assignee_id=task.assignee_id,
            status=task.status,
        )
        if decision.action != "start_session":
            return {
                "action": decision.action,
                "assignee_type": decision.assignee_type,
                "assignee_id": decision.assignee_id,
                "reason": decision.reason,
            }

        # 会话级去重（2026-11-21 修，对齐 multica issue_trigger 的 hasPendingRun
        # 位置）：同任务同智能体已有在途会话（含同 agent 异任务放宽段）→ 内容
        # 已由 _find_active_issue_session 的投递口径处理，这里不再新建第二个
        # 会话——此前该路径裸奔，改派/重派同一 agent 会造出双会话并发跑，
        # 每个新会话轮换 identity token，先会话随即 MCP 403（TASK-002 实证），
        # 且执行记录多出一条"新的"（用户复盘 TASK-010 问题 1）。指纹幂等
        # （_already_dispatched）只防"同 assignee 二次派发"，防不住改派回同一
        # agent / 重派后又被 mention 的组合。
        if task.assignee_type == "agent" and task.assignee_id:
            try:
                from .agent_dispatch import _find_active_issue_session, _deliver_to_active_session

                existing, _existing_issue = await _find_active_issue_session(
                    str(task.id), int(task.assignee_id)
                )
                if existing:
                    delivered = await _deliver_to_active_session(
                        session_id=existing,
                        owner_user_id=str(uid),
                        content=(
                            f"Task id: {task.id}\n\n任务已重新指派给你（状态 "
                            f"{task.status}）。Start by reading the task (title, "
                            "description, comments, custom attributes, acceptance "
                            "criteria) with the worktask tools (`worktask.get` takes "
                            "this id as `task_id`), then complete it."
                        ),
                    )
                    logger.info(
                        "[work-task] {} dispatch deduped to active session {} (delivered={})",
                        task.code, existing, delivered,
                    )
                    if delivered:
                        # deduped 也 attach（2026-11-22）：同任务去重命中的就是
                        # 本任务会话，attach 幂等（已在 session_ids 里则 no-op）。
                        # 2026-11-22 定案后不存在跨任务投递（单会话限制已删），
                        # deduped 必然命中本任务会话，attach 保证页面绑定完备。
                        try:
                            await self.attach_session(
                                task_id=str(task.id), session_id=existing
                            )
                        except Exception:  # noqa: BLE001 — 页面可见性是观感修复
                            logger.debug(
                                "[work-task] {} deduped attach failed", task.code,
                                exc_info=True,
                            )
                        return {
                            "action": "deduped",
                            "assignee_type": "agent",
                            "assignee_id": str(task.assignee_id),
                            "session_id": existing,
                        }
                    # 投递失败（runtime 不可用等）→ 放行新建，与 start_agent_brief
                    # 的降级口径一致：宁可多派一轮也不吞掉唤醒。
            except (TypeError, ValueError):
                pass

        # 环境解析 + 建会话：与 route 层同一套 best-effort 逻辑（本模块不 import
        # 会话域的顶层，函数内延迟 import，失败抛 TaskError 由调用方落
        # dispatch_failed——任务本体已创建，人可手动推进）。
        try:
            # 注意：create_task 挂在 **实例** 上（``task_service.task_service``），
            # 不是模块级函数——``from . import task_service`` 拿到的是模块。
            from .task_service import task_service as _task_service

            # 被指派智能体的运行时 = 它自己那一行（agents 行即环境行）：env_id 取它的
            # env_id、system_prompt 取它的 instructions、父 Key 取它的 main_api_key_id。
            # 旧逻辑按「用户最近一个环境」猜，会把活跑进别的智能体的环境里（2026-11-05 修）。
            agent_row: dict[str, Any] | None = None
            if task.assignee_type == "agent" and task.assignee_id:
                try:
                    agent_row = await _resolve_agent_runtime(int(task.assignee_id))
                except (TypeError, ValueError):
                    agent_row = None
            if agent_row and not agent_row.get("enabled", True):
                raise TaskError(f"被指派的智能体 agent#{task.assignee_id} 已禁用")

            env_id: str | None = str(agent_row.get("env_id") or "") if agent_row else None
            system_prompt = str((agent_row or {}).get("instructions") or "")
            # 协作规约恒追加（2026-11-23 修 bug）：此前只有队长/唤醒/mention 三路
            # 拿到 _TASK_COLLAB_PROTOCOL，**直接把任务指派给单 agent** 的这条路径
            # 拿不到「评论汇报 / 禁 ask_user / never done」——与其它路径口径不一致。
            try:
                from .agent_dispatch import _TASK_COLLAB_PROTOCOL as _PROTO

                system_prompt = (system_prompt + _PROTO).strip()
            except Exception:  # noqa: BLE001 — 规约拼接失败不阻断派发
                logger.debug("[work-task] collab protocol append failed")
            parent_key_id = int(agent_row["main_api_key_id"]) if (agent_row or {}).get("main_api_key_id") else None
            meta = (agent_row or {}).get("metadata")
            keyless = bool(isinstance(meta, dict) and meta.get("use_editor_credentials"))

            if env_id is None:
                # 兜底（指派的是人 / 智能体行缺环境）：沿用旧口径取用户自己的环境。
                try:
                    from .models_environment import TaskEnvironment

                    qs = TaskEnvironment.filter(user_id=str(uid), enabled=True)
                    if task.project_id:
                        try:
                            row = await qs.filter(project_id=task.project_id).first()
                            if row:
                                env_id = str(row.id)
                        except Exception:  # noqa: BLE001
                            pass
                    if env_id is None:
                        row = await qs.order_by("-updated_at").first()
                        env_id = str(row.id) if row else None
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[work-task] env resolve failed: {}", exc)

            # 首条 message 只给任务指针（对齐 multica BuildPrompt 的 assignment
            # 分支：「Your assigned issue ID is: X」+ 自读指引，不内嵌 title/
            # description/AC——任务本体一律由 agent 用 worktask.get 自读；派发
            # 消息保持稳定，不随任务编辑漂移）。与队长路径（service_squad）同构。
            content = (
                f"Task id: {task.id}" + "\n\n"
                + "Start by reading the task (title, description, comments, "
                "custom attributes, acceptance criteria) with the worktask tools "
                "(`worktask.get` takes this id as `task_id`), then complete it."
            )
            req: dict[str, Any] = {
                "task_type": "develop",
                "content": content,
                "env_id": env_id,
                # 会话侧按 issue_id 反查（mc_tasks / mc_project_tasks 均落该列）。
                "extra": {"issue_id": str(task.id)},
            }
            # 派发去重指纹（2026-11-19 修）：agent 承接的任务必须写上 agent_id，
            # 否则 @mention 唤醒的 dedup（按 config_snapshot->>'agent_id' + issue
            # 匹配在途会话）命不中本会话 → 同一成员被建出两个会话并发跑，
            # 每建一个都会轮换该 agent 的唯一 identity token，先生效的那个会话
            # 随即全部 MCP 403（TASK-002 三成员全灭实证）。
            if task.assignee_type == "agent" and task.assignee_id:
                try:
                    req["agent_id"] = int(task.assignee_id)
                except (TypeError, ValueError):
                    pass
            if system_prompt:
                req["system_prompt"] = system_prompt
            # 模型：编辑器型智能体把整份 model_mapping 透传给 create_task（任务侧
            # _normalize_model_mapping 校验 + _apply_model_mapping 翻译成 llm.extra）；
            # 内置（lubricant）才回落单模型 main_model。keyless 不发（编辑器自带凭据）。
            if not keyless:
                req.update(_agent_model_fields(agent_row or {}))
            # 思考档位：智能体行有值才下发（low/medium/high/xhigh），作为任务会话的
            # 初始 reasoning_effort（会话菜单仍可临时改；空 = 任务默认 medium）。
            _agent_eff = str((agent_row or {}).get("thinking") or "").strip().lower()
            if _agent_eff in ("low", "medium", "high", "xhigh"):
                req["reasoning_effort"] = _agent_eff
            if parent_key_id:
                req["parent_api_key_id"] = parent_key_id
            elif keyless:
                req["_allow_keyless_dispatch"] = True
            session = await _task_service.create_task(str(uid), req, defer_dispatch=True)
            session_id = str(session.get("id") or "")
            if not session_id:
                raise TaskError("会话创建未返回 id")
            await self.attach_session(task_id=str(task.id), session_id=session_id)
            await _bind_session_issue(session_id, str(task.id))
            # 开工自动推进（2026-11-21，TASK-020 实证缺口）：直接指派给 agent 的
            # 任务派发成功即开工，但任务行还停在 todo（待办）——小队路径有
            # _mark_accepted_in_progress 兜这个，单 agent 派发没有，页面显示
            # 「待办」而会话其实已在跑（用户看不出区别）。这里行级推进
            # todo→in_progress，与 squad 受理同款：不调 transition（会触发
            # lifecycle wake + dispatch 决定，派发路径上成环），只做行级更新
            # + reviews 审计，幂等（仅 todo 才动）。
            try:
                await self._mark_dispatch_started_in_progress(task)
            except Exception:  # noqa: BLE001 — 观感推进失败不影响派发
                logger.debug("[work-task] {} auto in_progress failed", task.code, exc_info=True)
            logger.info(
                "[work-task] {} 派发会话 {} (env={})",
                task.code, session_id, env_id or "<none>",
            )
            return {
                "action": "start_session",
                "assignee_type": "agent",
                "assignee_id": str(task.assignee_id),
                "session_id": session_id,
                "env_id": env_id,
            }
        except TaskError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[work-task] {} 派发会话失败: {}", task.code, exc)
            raise TaskError(f"派发会话失败：{exc}") from exc


# ──────────────────────────────────────────────────────────────────────────
# 纯函数：判定逻辑（可单测，不碰库）
# ──────────────────────────────────────────────────────────────────────────


def evaluate_stage_advance(children: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """子任务分阶段推进的判定（纯函数，便于单测）。

    :param children: 每个元素至少含 ``stage``（int|None）与 ``status``（str）。
    :returns: ``{"should_wake": bool, "all_done": bool,
                "earliest_open_stage": int|None, "completed_stage": int|None,
                "batch": [...]}``

    语义（对照 Multica「每个最早未完成批次的子任务都 done/cancelled 时父任务
    收通知」）：

    * 把 ``stage is None`` 的子任务归为一组（key 用 ``0`` 表示「不分批」）。
    * ``open_stages`` = 组内仍有非终态子任务的 stage 集合。
    * 若为空 → 全部完成：``all_done=True``、``should_wake=True``。
    * 否则 ``earliest_open_stage`` = 最小 open stage。
    * **唤醒条件** = 存在**比 ``earliest_open_stage`` 更早的已全完成批次**。
      这代表「上一批刚刚收口、该决定是否启动下一批了」，是这个函数被调用时
      应该告诉父任务的信号。`completed_stage` 是那个刚收口的批次；
      `batch` 返回 ``earliest_open_stage`` 那一批（= 下一批候选）。
    * 若最早已完成批次之前没有更早的完成批次（即第一批还没跑完）→ 不唤醒。
    """
    groups: dict[int, list[dict[str, Any]]] = {}
    for child in children:
        stage = child.get("stage")
        key = int(stage) if stage else 0
        groups.setdefault(key, []).append(child)

    if not groups:
        return {
            "should_wake": False,
            "all_done": True,
            "earliest_open_stage": None,
            "completed_stage": None,
            "batch": [],
        }

    open_stages = sorted(
        stage
        for stage, items in groups.items()
        if any(not is_terminal(str(i.get("status") or "")) for i in items)
    )

    if not open_stages:
        return {
            "should_wake": True,
            "all_done": True,
            "earliest_open_stage": None,
            "completed_stage": max(groups) if groups else None,
            "batch": [],
        }

    earliest_open = open_stages[0]
    completed_before = sorted(s for s in groups if s < earliest_open)
    should_wake = bool(completed_before)
    completed_stage = completed_before[-1] if completed_before else None
    return {
        "should_wake": should_wake,
        "all_done": False,
        "earliest_open_stage": earliest_open,
        "completed_stage": completed_stage,
        "batch": groups[earliest_open],
    }


def decide_dispatch(
    *,
    assignee_type: str | None,
    assignee_id: str | None,
    status: str,
) -> DispatchDecision:
    """根据 assignee 与状态给出派发决定（纯函数）。

    规则（对齐 Multica「Assign issues to agents」）：

    * ``backlog`` 状态下**永不**触发执行（agent 也只是挂着）。
    * ``member`` → ``noop``（不建会话）。
    * ``agent`` → ``start_session``。
    * ``squad`` → ``route_to_squad``。
    * 未指派 → ``noop``。
    """
    if status == "backlog":
        return DispatchDecision(action="noop", reason="backlog 不触发执行")
    if not assignee_type or not assignee_id:
        return DispatchDecision(action="noop", reason="未指派")
    if assignee_type not in ASSIGNEE_TYPES:
        return DispatchDecision(
            action="noop",
            assignee_type=assignee_type,
            assignee_id=assignee_id,
            reason=f"未知 assignee_type={assignee_type!r}",
        )
    if assignee_type == "member":
        return DispatchDecision(
            action="noop",
            assignee_type="member",
            assignee_id=assignee_id,
            reason="成员承接，不产生会话",
        )
    if assignee_type == "agent":
        return DispatchDecision(
            action="start_session",
            assignee_type="agent",
            assignee_id=assignee_id,
            reason="指派给 agent，应建会话",
        )
    return DispatchDecision(
        action="route_to_squad",
        assignee_type="squad",
        assignee_id=assignee_id,
        reason="指派给小队，由 leader 路由",
    )


work_task_service = WorkTaskService()
