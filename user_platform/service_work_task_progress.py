"""任务树进度聚合读接口 —— 一次读齐「谁在跑、谁卡了、卡在哪」。

证据原本散在四处，本模块只做**聚合读**，不写任何表：

============================  =============================================
来源                          取什么
============================  =============================================
``mc_work_task``（A2 任务层）  根任务 + 递归子任务树（status / dispatch 指纹 /
                              acceptance_criteria / due_date / session_ids）
``mc_tasks``（会话层）        ``session_ids`` 对应的会话摘要（执行态）
``mc_work_task_comment``      该子树最近的评论/系统动态（``[squad-activity]``
                              也是这张表里 ``author_type='system'`` 的行）
``custom_props.system_dispatch``  派发指纹 + ``last_error``（派发失败回写）
============================  =============================================

表名/列名核实（**以代码为准，不凭猜**）：

* ``mc_tasks``（``user_platform/models_task.py::Task``）存在 ``status`` 列
  （pending / processing / finished / error），但**没有** ``run_status`` /
  ``run_status_info`` 列——那两个是 ClickHouse ``agent_conversations``（网页
  agent 会话面，``agent_service_v2/conversation_store.py``）的列，与任务挂的
  编码会话不是同一张表。因此会话摘要用 ``mc_tasks`` 真实的执行态字段：
  ``status``、``workspace_state``、``runtime_stage``、``runtime_stage_ok``
  （「跑到哪一步 / 卡在哪一步」），不返回一个恒为空的 ``run_status``。
* 评论表是 ``mc_work_task_comment``，关联列叫 ``task_id``（不是 issue_id）；
  ``TaskComment`` 见 ``user_platform/models_collab.py``。
* ``system_dispatch`` 由 ``service_work_task.record_dispatch``（assignee /
  session_id / routed / notified / note / at）与
  ``task_service._writeback_issue_dispatch_error``（``last_error`` =
  ``{status, reason, error, at}``）两处写入。

N+1 规避：根任务 1 条；子树**一次**取该用户全部任务后内存成树（与
``service_work_task.flow`` 同口径，上限 :data:`MAX_SUBTREE`）；会话按
``session_ids`` 集合**一次** ``id__in`` 查；评论按子树 id 集合**一次**查。

可见性口径与 ``WorkTaskService.get`` 相同：任务属于该 ``user_id``，否则抛
:class:`TaskError`（route 层映射 404）。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from .models_collab import TaskActivity, TaskComment
from .models_task import Task as Session
from .models_work_task import TERMINAL_STATUSES, WorkTask
from .service_work_task import TaskError

__all__ = [
    "MAX_SUBTREE",
    "MAX_COMMENTS",
    "RECENT_ACTIVITY_LIMIT",
    "CATEGORY_TERMINAL",
    "build_progress",
    "compute_stats",
    "collect_blockers",
    "assemble_tree",
    "is_terminal_node",
]

#: 子树节点上限（与 ``service_work_task.flow`` 的 2000 同口径，防爆）。
MAX_SUBTREE = 2000

#: 一次拉取评论的上限（按 created_at 倒序，保留最新的一批；用于
#: last_activity_at 与 recent_activity 两个用途）。
MAX_COMMENTS = 2000

#: ``recent_activity`` 返回条数上限。
RECENT_ACTIVITY_LIMIT = 20

#: 终态类别（自定义状态可能不在内置 TERMINAL_STATUSES 里，按类别兜底）。
CATEGORY_TERMINAL: frozenset[str] = frozenset({"done", "closed"})


# --------------------------------------------------------------------------
# 纯函数（无 IO，单测直接调）
# --------------------------------------------------------------------------


def is_terminal_node(node: dict[str, Any]) -> bool:
    """节点是否终态：内置状态表命中，或类别是 done/closed（自定义状态）。"""
    return (
        str(node.get("status") or "") in TERMINAL_STATUSES
        or str(node.get("status_category") or "") in CATEGORY_TERMINAL
    )


def _parse_dt(value: Any) -> datetime | None:
    """``datetime`` / ISO 字符串 → 带时区 datetime（naive 按 UTC）；非法 → None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _last_error_text(last_error: Any) -> str:
    """``system_dispatch.last_error``（dict / 字符串）→ 一句可读原因。"""
    if not last_error:
        return ""
    if isinstance(last_error, dict):
        for key in ("error", "reason", "status"):
            text = str(last_error.get(key) or "").strip()
            if text:
                return text
        try:
            return json.dumps(last_error, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(last_error)
    return str(last_error).strip()


def _is_overdue(node: dict[str, Any], now: datetime) -> bool:
    """``due_date < now`` 且未终态（终态任务过期不算 overdue）。"""
    if is_terminal_node(node):
        return False
    due = _parse_dt(node.get("due_date"))
    return due is not None and due < now


def compute_stats(nodes: Iterable[dict[str, Any]], *, now: datetime) -> dict[str, Any]:
    """统计：``{total, by_status: {status: n}, overdue}``（纯函数）。

    :param nodes: 子树全部节点（含根）。每个节点至少需 ``status`` /
        ``status_category`` / ``due_date``。
    :param now: 判定 overdue 的「当前时间」（带时区；naive 按 UTC 解释）。
    """
    now_aware = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    by_status: dict[str, int] = {}
    total = 0
    overdue = 0
    for node in nodes:
        total += 1
        status = str(node.get("status") or "")
        by_status[status] = by_status.get(status, 0) + 1
        if _is_overdue(node, now_aware):
            overdue += 1
    return {"total": total, "by_status": by_status, "overdue": overdue}


def collect_blockers(nodes: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """阻塞摘要：status=blocked 或 ``dispatch.last_error`` 非空的节点各收一条。

    返回 ``[{task_id, code, reason}]``；同一节点两个条件都命中只收一条
    （blocked 状态优先，原因里附带派发错误文本）。
    """
    out: list[dict[str, str]] = []
    for node in nodes:
        task_id = str(node.get("id") or "")
        code = str(node.get("code") or "")
        status = str(node.get("status") or "")
        dispatch = node.get("dispatch") or {}
        err_text = _last_error_text(dispatch.get("last_error"))
        if status == "blocked":
            reason = "任务状态为 blocked"
            if err_text:
                reason = f"{reason}；最近派发错误：{err_text}"
            out.append({"task_id": task_id, "code": code, "reason": reason})
        elif err_text:
            out.append({"task_id": task_id, "code": code, "reason": f"派发错误：{err_text}"})
    return out


def _tree_sort_key(node: dict[str, Any]) -> tuple[int, int, str]:
    """子节点排序：先按 stage（无 stage 排最后），再按 code。"""
    stage = node.get("stage")
    has_stage = isinstance(stage, int) and not isinstance(stage, bool)
    return (0 if has_stage else 1, int(stage) if has_stage else 0, str(node.get("code") or ""))


def assemble_tree(nodes: Iterable[dict[str, Any]], root_id: str) -> dict[str, Any] | None:
    """内存成树（纯函数）：``nodes`` 每个节点带 ``parent_task_id``。

    只保留从 ``root_id`` 沿 ``parent_task_id`` **可达**的节点（父子指针若成环，
    环上节点从根不可达，自然被丢弃，不会递归爆栈）。每个节点补 ``children``
    列表，子节点按 (stage, code) 排序。``root_id`` 不在集合里返回 ``None``。
    """
    by_id: dict[str, dict[str, Any]] = {
        str(node.get("id")): {**node, "children": []} for node in nodes
    }
    children_of: dict[str, list[str]] = {}
    for nid, node in by_id.items():
        pid = node.get("parent_task_id")
        pid = str(pid) if pid else None
        if pid and pid in by_id:
            children_of.setdefault(pid, []).append(nid)
    for child_ids in children_of.values():
        child_ids.sort(key=lambda cid: _tree_sort_key(by_id[cid]))

    root = by_id.get(str(root_id))
    if root is None:
        return None

    seen: set[str] = {str(root_id)}
    stack: list[dict[str, Any]] = [root]
    while stack:
        current = stack.pop()
        for child_id in children_of.get(str(current.get("id")), ()):
            if child_id in seen:
                continue
            seen.add(child_id)
            child = by_id[child_id]
            current["children"].append(child)
            stack.append(child)
    return root


# --------------------------------------------------------------------------
# 序列化小工具
# --------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    """datetime → 带时区后缀的 ISO（use_tz=False 读回 naive UTC → 补 +00:00）。"""
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


_ACTIVITY_TEXT: dict[str, str] = {
    "created": "创建了任务",
    "status_changed": "状态变更",
    "assignee_changed": "改派",
    "deliverable_added": "上传了产物",
    "dispatch_failed": "派发失败",
    "run_failed": "执行异常",
    "stage_advanced": "批次推进",
    "squad_evaluated": "队长评估",
    "duplicate_marked": "标记重复",
    "node_wait": "任务挂起等待",
    "node_recovered": "节点已恢复",
}


def _activity_summary(row: dict[str, Any]) -> str:
    """activity 行 → 一句人话摘要（progress 页 recent_activity 用）。"""
    action = str(row.get("action") or "")
    details = row.get("details")
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except (ValueError, TypeError):
            details = {}
    details = details if isinstance(details, dict) else {}
    head = _ACTIVITY_TEXT.get(action, action or "动态")
    if action == "status_changed":
        return f"状态：{details.get('from') or '?'} → {details.get('to') or '?'}" + (
            f"（{details.get('reason')}）" if details.get("reason") else ""
        )
    if action == "assignee_changed":
        return f"改派：{details.get('from_type') or '无'} → {details.get('to_type') or '无'}"
    if action == "squad_evaluated":
        return f"队长评估：{details.get('outcome') or ''} {details.get('reason') or ''}".strip()
    reason = details.get("reason")
    return f"{head}：{reason}" if reason else head


def _core(task: WorkTask) -> dict[str, Any]:
    """任务核心字段（树节点与根 ``task`` 共用；字段集固定，给前端画图）。"""
    return {
        "id": str(task.id),
        "code": task.code,
        "title": task.title,
        "status": task.status,
        "status_category": task.status_category,
        "assignee_type": task.assignee_type,
        "assignee_id": task.assignee_id,
        "priority": task.priority,
        "due_date": _iso(task.due_date),
        "acceptance_criteria": list(task.acceptance_criteria or []),
        "stage": task.stage,
    }


def _dispatch_of(task: WorkTask) -> dict[str, Any]:
    """``custom_props.system_dispatch`` → 固定形状的派发摘要。"""
    sd = dict((task.custom_props or {}).get("system_dispatch") or {})
    return {
        "assignee": sd.get("assignee"),
        "session_id": sd.get("session_id"),
        "last_error": sd.get("last_error"),
        "routed": bool(sd.get("routed")),
        "notified": bool(sd.get("notified")),
        "note": sd.get("note") or "",
        "at": sd.get("at"),
    }


def _session_summary(session: Session) -> dict[str, Any]:
    """mc_tasks 行 → 会话摘要。

    注意：``mc_tasks`` **没有** ``run_status`` 列（那是 ClickHouse
    ``agent_conversations`` 的列）。这里给出真实的执行态三件套：
    ``status`` / ``workspace_state`` / ``runtime_stage``（+ ``runtime_stage_ok``）。
    """
    return {
        "id": str(session.id),
        "status": session.status,
        "workspace_state": session.workspace_state,
        "runtime_stage": session.runtime_stage or "",
        "runtime_stage_ok": bool(session.runtime_stage_ok),
        "runtime_stage_detail": session.runtime_stage_detail,
        "created_at": _iso(session.created_at),
        "updated_at": _iso(session.updated_at),
        "completed_at": _iso(session.completed_at),
    }


# --------------------------------------------------------------------------
# 异步聚合入口
# --------------------------------------------------------------------------


def _as_uuid(value: Any, *, field: str = "task_id") -> uuid.UUID:
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError) as exc:
        raise TaskError(f"任务不存在或不属于当前用户（{field} 非法）") from exc


def _select_subtree(rows: Iterable[WorkTask], root: WorkTask) -> list[WorkTask]:
    """从该用户任务行里挑出以 ``root`` 为根的子树（内存 DFS，一次查询的产物）。

    从 ``root`` 出发，根恒在结果里（即使行集合被 ``MAX_SUBTREE`` 截断）；
    子节点按 (stage, code) 排序，输出顺序与 :func:`assemble_tree` 的树序一致。
    """
    children_of: dict[uuid.UUID, list[WorkTask]] = {}
    for row in rows:
        if row.parent_task_id:
            children_of.setdefault(row.parent_task_id, []).append(row)

    def _order(row: WorkTask) -> tuple[int, int, str]:
        stage = row.stage
        return (stage is None, int(stage) if stage else 0, row.code or "")

    for sibling in children_of.values():
        sibling.sort(key=_order)

    out: list[WorkTask] = []
    seen: set[uuid.UUID] = set()
    stack: list[WorkTask] = [root]
    while stack:
        current = stack.pop()
        if current.id in seen:
            continue
        seen.add(current.id)
        out.append(current)
        for child in reversed(children_of.get(current.id, ())):
            if child.id not in seen:
                stack.append(child)
    return out


async def build_progress(*, user_id: str, task_id: str) -> dict[str, Any]:
    """聚合一棵任务树的进度视图（只读）。

    返回::

        {
          "task":           根任务核心字段,
          "tree":           根节点（核心字段 + agent_sessions + dispatch +
                            last_activity_at + parent_task_id + children 递归）,
          "recent_activity": [最近 20 条评论/系统动态，倒序],
          "blockers":       [{task_id, code, reason}],
          "stats":          {total, by_status, overdue},
        }

    :raises TaskError: 任务不存在 / 不属于该用户（route 层映射 404）。
    """
    uid = _as_uuid(user_id, field="user_id")
    tid = _as_uuid(task_id)
    root = await WorkTask.get_or_none(id=tid, user_id=uid)
    if root is None:
        raise TaskError("任务不存在或不属于当前用户")

    # 1) 子树：一次取该用户任务，内存成树（避免按节点逐层/逐条查询）。
    rows = await WorkTask.filter(user_id=uid, deleted_at__isnull=True).limit(MAX_SUBTREE).all()
    subtree = _select_subtree(rows, root)
    node_ids = [task.id for task in subtree]

    # 2) 会话：session_ids 集合一次批量查 mc_tasks。
    wanted_session_ids: list[str] = []
    for task in subtree:
        for sid in task.session_ids or []:
            sid_text = str(sid).strip()
            if sid_text:
                wanted_session_ids.append(sid_text)
    session_by_id: dict[str, Session] = {}
    if wanted_session_ids:
        try:
            session_uuids = [uuid.UUID(s) for s in set(wanted_session_ids)]
        except (ValueError, AttributeError, TypeError):
            session_uuids = []
        if session_uuids:
            sessions = await Session.filter(id__in=session_uuids).all()
            session_by_id = {str(s.id): s for s in sessions}

    # 3) 评论 + 动态事实：两源各查一次（倒序 + 上限），**合并**后按时间取最新
    #    （2026-11-23：squad_evaluated 从评论表挪到 activity 表后，只查评论会
    #    丢失状态变更/队长评估；两源合一才不缺行）。
    comments = await (
        TaskComment.filter(task_id__in=node_ids)
        .order_by("-created_at")
        .limit(MAX_COMMENTS)
        .values("id", "task_id", "author_type", "author_id", "body", "created_at")
    )
    try:
        activities = await (
            TaskActivity.filter(task_id__in=node_ids)
            .order_by("-created_at")
            .limit(MAX_COMMENTS)
            .values("id", "task_id", "actor_type", "actor_id", "action", "details", "created_at")
        )
    except Exception:  # noqa: BLE001 — 动态表不可用（旧库未迁移）时退回只查评论
        activities = []

    # 4) 组装节点（核心字段 + 会话摘要 + 派发摘要 + 最近动态时间）。
    code_by_id = {str(task.id): task.code for task in subtree}
    last_activity: dict[str, datetime] = {}
    for comment in comments:  # 倒序：每个 task 首次出现即最新
        c_tid = str(comment.get("task_id"))
        c_at = comment.get("created_at")
        if isinstance(c_at, datetime) and c_tid not in last_activity:
            last_activity[c_tid] = c_at
    for act in activities:  # 动态事实同样参与「最近动态时间」（取两源更晚的）
        a_tid = str(act.get("task_id"))
        a_at = act.get("created_at")
        if isinstance(a_at, datetime):
            prev = last_activity.get(a_tid)
            if prev is None or a_at > prev:
                last_activity[a_tid] = a_at

    node_dicts: list[dict[str, Any]] = []
    for task in subtree:
        node = _core(task)
        node["parent_task_id"] = str(task.parent_task_id) if task.parent_task_id else None
        summaries: list[dict[str, Any]] = []
        for sid in task.session_ids or []:
            session = session_by_id.get(str(sid).strip())
            if session is not None:
                summaries.append(_session_summary(session))
        summaries.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
        node["agent_sessions"] = summaries
        node["dispatch"] = _dispatch_of(task)
        activity_at = last_activity.get(str(task.id))
        node["last_activity_at"] = _iso(activity_at)
        node_dicts.append(node)

    # 5) 最近动态（全子树合并，倒序，截断 200 字）。
    #    **两源合并**（2026-11-23）：评论 + activity 事实行按时间倒序统一取
    #    RECENT_ACTIVITY_LIMIT 条；activity 行 body 用可读摘要合成（action→文案）。
    recent_activity: list[dict[str, Any]] = []
    merged_rows: list[tuple[datetime, str, dict[str, Any]]] = []
    for comment in comments:
        c_at = comment.get("created_at")
        if isinstance(c_at, datetime):
            merged_rows.append((c_at, "comment", comment))
    for act in activities:
        a_at = act.get("created_at")
        if isinstance(a_at, datetime):
            merged_rows.append((a_at, "activity", act))
    merged_rows.sort(key=lambda r: r[0], reverse=True)
    for _at, kind, row in merged_rows[:RECENT_ACTIVITY_LIMIT]:
        if kind == "comment":
            body = str(row.get("body") or "")
            recent_activity.append(
                {
                    "id": str(row.get("id")),
                    "task_id": str(row.get("task_id")),
                    "task_code": code_by_id.get(str(row.get("task_id"))),
                    "author_type": row.get("author_type"),
                    "author_id": row.get("author_id"),
                    "body": body[:200],
                    "truncated": len(body) > 200,
                    "created_at": _iso(row.get("created_at")),
                }
            )
        else:
            body = _activity_summary(row)
            recent_activity.append(
                {
                    "id": str(row.get("id")),
                    "task_id": str(row.get("task_id")),
                    "task_code": code_by_id.get(str(row.get("task_id"))),
                    "author_type": row.get("actor_type") or "system",
                    "author_id": row.get("actor_id"),
                    "body": body[:200],
                    "truncated": len(body) > 200,
                    "created_at": _iso(row.get("created_at")),
                    "kind": "activity",
                    "action": row.get("action"),
                }
            )

    now = datetime.now(timezone.utc)
    root_node = assemble_tree(node_dicts, str(root.id)) or {**_core(root), "children": []}
    return {
        "task": _core(root),
        "tree": root_node,
        "recent_activity": recent_activity,
        "blockers": collect_blockers(node_dicts),
        "stats": compute_stats(node_dicts, now=now),
    }