"""Workflow definitions + runs persistence (Postgres).

A workflow belongs to a **user** (not an agent): it is an independent artifact
the user builds, imports/exports as JSON, and starts from an agent — the agent
only *triggers* a run, it is not the run host.

Two tables:

- ``workflow_defs`` — versioned graph definitions owned by ``user_id``. Every
  save inserts a NEW version row (old versions stay); runs point at
  ``(def_id, version)`` so a template edit never rewrites history. ``name`` is
  unique per owner, not globally.
- ``workflow_runs`` — one row per execution, with per-node structured state
  (status/output/error/decision/duration) written as each node finishes, so a
  crash never loses more than the in-flight node.

Large payloads are bounded here (:data:`agent.workflow_schema.MAX_NODE_OUTPUT_CHARS`)
rather than trusted to callers.

**Restart recovery.** A run whose process died mid-flight stays ``running``
forever (no one writes its terminal state). On startup :func:`recover_interrupted_runs`
asks the LangGraph engine whether that run still has a checkpoint: if it does,
the **same run id is resumed in place** (``thread_id = run_id`` keeps its
variable state); only when there is no checkpoint does the run get marked
``interrupted`` and — for defs opting in via ``retry_on_reboot`` (default true) —
re-launched from the top with the same args as a fresh run.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from loguru import logger

from db import PostgresClient


def _loads(value: Any) -> Any:
    """asyncpg returns JSONB as str unless a codec is registered — accept both."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


# ── 家族寻址（family addressing）──────────────────────────────────────────────
#
# ``workflow_defs.id`` 是**版本行**主键：每次保存 INSERT 一行新 version（新 id），
# 同一个工作流 = (user_id, name) 的一串版本行。但 def_id 对外是「这个工作流」
# 的稳定把手（列表给最新行 id，详情页保存后行 id 又变了）。所以所有按 def_id 的
# 读写都先解析家族再取最新版本——否则 GET /workflows/{old_id} 读回旧版本行
# = 用户看到的「一点保存又回去了」。显式传 version（导出/跑指定版本）才落某行。
#
# 锚点行若已被删除，子查询返回空集，对应读返回 None / 空列表（404）。

def _family_ids_sql(anchor_ph: str) -> str:
    """同家族（user_id + name 一致）所有版本行的 id 子查询；
    ``anchor_ph`` 是取锚点行的占位符（如 ``$1``）。"""
    return (
        "SELECT d.id FROM workflow_defs d "
        "JOIN (SELECT user_id, name FROM workflow_defs WHERE id=" + anchor_ph + ") f "
        "ON d.user_id IS NOT DISTINCT FROM f.user_id AND d.name = f.name"
    )


def _latest_family_sql(anchor_ph: str) -> str:
    """同家族里**最新版本**那一行的 id 子查询；anchor_ph 是占位符。"""
    return (
        "SELECT d.id FROM workflow_defs d "
        "JOIN (SELECT user_id, name FROM workflow_defs WHERE id=" + anchor_ph + ") f "
        "ON d.user_id IS NOT DISTINCT FROM f.user_id AND d.name = f.name "
        "ORDER BY d.version DESC LIMIT 1"
    )


# ──────────────────────────────────────────────────────────────────────────────
# Definitions
# ──────────────────────────────────────────────────────────────────────────────

def is_system_def(def_row: Optional[dict]) -> bool:
    """一行 workflow_defs 是否是平台自持的系统 def。

    判定**只看数据列** ``is_system``（历史 owner 哨兵 ``'__system__'`` 兼容：
    存量行在启动迁移里被置 NULL + is_system=true，若迁移没跑到，这里兜底识别，
    避免判定断档）。列表/详情/写路径的所有系统 def 判定都收口到这里。
    """
    if not def_row:
        return False
    if def_row.get("is_system"):
        return True
    return str(def_row.get("user_id") or "") == "__system__"


async def create_def(
    name: str,
    description: str,
    definition: dict,
    user_id: Optional[str],
    label: str = "",
    retry_on_reboot: bool = True,
    project_id: Optional[str] = None,
    is_system: bool = False,
    category: Optional[str] = None,
) -> dict:
    """Insert version 1 of a workflow owned by ``user_id``.

    Name uniqueness is scoped to the owner: two users may each own a workflow
    named the same. ``label`` is the Chinese display name (required by callers;
    stored as given). ``is_system``/``category`` 标记平台自持 def（系统 def
    user_id=NULL，靠列而非 owner 哨兵字符串判定）。
    """
    from agent_service_v2.workflow_schema import validate_def
    # create 允许空壳（{nodes: []}）：新建表单只收名称，节点图进详情页再填。
    # 保存新版本（update_def）与运行仍全量校验，空壳跑不起来。
    validate_def(definition, allow_empty=True)
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    async with PostgresClient.pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM workflow_defs WHERE user_id IS NOT DISTINCT FROM $1 AND name=$2",
            user_id, name,
        )
        if exists:
            raise ValueError(f"workflow name already taken for this owner: {name!r}")
        row = await conn.fetchrow(
            "INSERT INTO workflow_defs(name, label, description, user_id, version, definition, "
            "retry_on_reboot, project_id, is_system, category) "
            "VALUES($1,$2,$3,$4,1,$5::jsonb,$6,$7,$8,$9) RETURNING *",
            name, label, description, user_id,
            json.dumps(definition, ensure_ascii=False), bool(retry_on_reboot), project_id,
            bool(is_system), category,
        )
    return dict(row)


async def update_def(
    def_id: int,
    definition: dict,
    description: Optional[str] = None,
    label: Optional[str] = None,
    retry_on_reboot: Optional[bool] = None,
    project_id: Optional[str] = None,
) -> dict:
    """Save a new version (old rows stay; runs keep pointing at their version).

    新版本号按**唯一索引分组** ``MAX(version)+1``（子查询算），不能用「传入行的
    version+1」——每个版本是独立 id 的行，若前端拿着旧版本行的 id 连续点保存，会
    各自算出同一个 ``version`` 撞唯一索引。并发同理，冲突即重试一次。

    ``project_id``：非空时**换绑**到该项目（家族派生不再取旧值）；None = 保持原
    归属（``COALESCE``）。项目归属校验在调用方（api.py），store 只搬运。
    """
    from agent_service_v2.workflow_schema import validate_def
    validate_def(definition)
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    payload = json.dumps(definition, ensure_ascii=False)
    # 新版本基于**家族最新行**派生（不基于可能已过期的传入行）：取到的 name/label/
    # description/user_id/retry_on_reboot 才是当前真相，历史版本行只留档不改。
    _SQL = (
        "INSERT INTO workflow_defs(name, label, description, user_id, version, definition, "
        "retry_on_reboot, project_id, is_system, category, customized) "
        "SELECT name, COALESCE($2, label), COALESCE($3, description), user_id, "
        "       (SELECT MAX(version) FROM workflow_defs WHERE name = t.name "
        "         AND user_id IS NOT DISTINCT FROM t.user_id) + 1, $4::jsonb, "
        "       COALESCE($5, t.retry_on_reboot), COALESCE($6::uuid, t.project_id), "
        "       t.is_system, t.category, t.customized "
        "FROM (SELECT * FROM workflow_defs WHERE id = (" + _latest_family_sql("$1") + ")) t "
        "RETURNING *"
    )
    last_exc: Exception | None = None
    for _attempt in range(3):
        try:
            async with PostgresClient.pool.acquire() as conn:
                exists = await conn.fetchval("SELECT 1 FROM workflow_defs WHERE id=$1", def_id)
                if not exists:
                    raise ValueError(f"workflow not found: {def_id}")
                row = await conn.fetchrow(_SQL, def_id, label, description, payload, retry_on_reboot, project_id)
            return dict(row)
        except Exception as exc:  # noqa: BLE001 - 只对唯一冲突重试，其余照抛
            from asyncpg.exceptions import UniqueViolationError
            if not isinstance(exc, UniqueViolationError):
                raise
            last_exc = exc
            await asyncio.sleep(0.05)
    raise ValueError(f"保存冲突，请重试：{last_exc}")


async def get_def(def_id: int, version: Optional[int] = None) -> Optional[dict]:
    """读一个工作流的定义——**家族寻址**。

    默认（``version=None``）返回 def_id 所属工作流的**最新版本**行：保存会 INSERT
    新行新 id，页面/调度器手里的旧 id 必须仍能读到刚存进去的定义，否则
    「保存成功但界面回退到旧数据」。显式传 ``version`` 才落到那一个版本
    （导出历史版本、跑指定版本）。
    """
    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        if version is None:
            row = await conn.fetchrow(
                "SELECT * FROM workflow_defs WHERE id IN (" + _family_ids_sql("$1") + ") "
                "ORDER BY version DESC LIMIT 1",
                def_id,
            )
        else:
            row = await conn.fetchrow(
                "SELECT d.* FROM workflow_defs d WHERE d.id IN (" + _family_ids_sql("$1") + ") AND d.version = $2",
                def_id, version,
            )
    if not row:
        return None
    d = dict(row)
    d["definition"] = _loads(d.get("definition"))
    return d


async def list_defs(
    user_id: Optional[str], limit: int = 100, project_id: Optional[str] = None,
    *, include_system: bool = False,
) -> list[dict]:
    """Latest version of every workflow **owned by one user** (optionally one project).

    A workflow is a project asset owned by the user; the agent only
    triggers runs. The list is scoped by ``user_id`` and the "latest version per
    workflow" grouping is by ``(user_id, name)`` — two users may each own a
    workflow of the same name. When ``project_id`` is given, only workflows
    belonging to that project are returned.

    系统 def（``is_system=true``，user_id=NULL）默认不在任何 user_id 口径的
    列表里；要列它们用 :func:`list_system_defs`。
    """
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        if project_id:
            rows = await conn.fetch(
                """
                SELECT d.* FROM workflow_defs d
                JOIN (
                    SELECT user_id, name, MAX(version) AS version
                    FROM workflow_defs WHERE user_id IS NOT DISTINCT FROM $1 GROUP BY user_id, name
                ) m ON m.user_id IS NOT DISTINCT FROM d.user_id AND m.name = d.name AND m.version = d.version
                WHERE d.user_id IS NOT DISTINCT FROM $1 AND d.project_id = $2::uuid
                ORDER BY d.updated_at DESC LIMIT $3
                """,
                user_id, project_id, limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT d.* FROM workflow_defs d
                JOIN (
                    SELECT user_id, name, MAX(version) AS version
                    FROM workflow_defs WHERE user_id IS NOT DISTINCT FROM $1 GROUP BY user_id, name
                ) m ON m.user_id IS NOT DISTINCT FROM d.user_id AND m.name = d.name AND m.version = d.version
                WHERE d.user_id IS NOT DISTINCT FROM $1
                ORDER BY d.updated_at DESC LIMIT $2
                """,
                user_id, limit,
            )
    out = []
    for r in rows:
        d = dict(r)
        d["definition"] = _loads(d.get("definition"))
        if include_system or not d.get("is_system"):
            out.append(d)
    return out


async def list_project_defs(project_id: str, limit: int = 100) -> list[dict]:
    """列出某项目下全部工作流（任何 owner 的最新版本）。

    项目是工作流的归属域（用户拍板 2026-11-13）：项目成员在读权限内能看到
    项目里所有人的工作流（只读），改/删按角色（read_write+）。
    """
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT d.* FROM workflow_defs d
            JOIN (
                SELECT user_id, name, MAX(version) AS version
                FROM workflow_defs WHERE project_id = $1::uuid GROUP BY user_id, name
            ) m ON m.user_id IS NOT DISTINCT FROM d.user_id AND m.name = d.name AND m.version = d.version
            WHERE d.project_id = $1::uuid AND COALESCE(d.is_system, FALSE) = FALSE
            ORDER BY d.updated_at DESC LIMIT $2
            """,
            project_id, limit,
        )
    out = []
    for r in rows:
        d = dict(r)
        d["definition"] = _loads(d.get("definition"))
        out.append(d)
    return out


async def list_system_defs(limit: int = 100) -> list[dict]:
    """所有系统 def（``is_system=true``）的最新版本行——管理员临时只读列表用。"""
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT d.* FROM workflow_defs d
            JOIN (
                SELECT name, MAX(version) AS version
                FROM workflow_defs WHERE is_system = TRUE GROUP BY name
            ) m ON m.name = d.name AND m.version = d.version
            WHERE d.is_system = TRUE
            ORDER BY d.updated_at DESC LIMIT $1
            """,
            limit,
        )
    out = []
    for r in rows:
        d = dict(r)
        d["definition"] = _loads(d.get("definition"))
        out.append(d)
    return out


async def delete_def(def_id: int) -> bool:
    """Delete ALL versions of a workflow (runs cascade with it).

    家族寻址：传任何一个版本行 id 都要删干净整串版本——旧实现只删 ``id=$1``
    那一行，其余版本仍被 list_defs（按家族取最新）列出来，表现为「删了又回来」。
    workflow_runs.def_id 是 FK ON DELETE CASCADE，整串版本行删掉即历史一起走。
    """
    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM workflow_defs WHERE id IN (" + _family_ids_sql("$1") + ")", def_id)
    return not result.endswith(" 0")


# ──────────────────────────────────────────────────────────────────────────────
# Runs
# ──────────────────────────────────────────────────────────────────────────────

async def start_run(def_id: int, version: int, trigger: str, args: dict) -> int:
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    async with PostgresClient.pool.acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO workflow_runs(def_id, version, trigger, args) "
            "VALUES($1,$2,$3,$4::jsonb) RETURNING id",
            def_id, version, trigger, json.dumps(args, ensure_ascii=False),
        )


async def record_node(run_id: int, node_id: str, result: dict) -> None:
    """Merge one finished node into the run's nodes JSONB (node-level logging).

    ``result`` is the engine's per-node dict; the engine also passes a
    ``_context`` key carrying the whole-run variable snapshot, which we lift
    into the run's ``context`` column (not into the node entry).
    """
    if not PostgresClient.pool:
        return
    payload = dict(result)
    context = payload.pop("_context", None)
    async with PostgresClient.pool.acquire() as conn:
        if context is not None:
            await conn.execute(
                "UPDATE workflow_runs SET nodes = nodes || $2::jsonb, context = $3::jsonb WHERE id=$1",
                run_id,
                json.dumps({node_id: payload}, ensure_ascii=False, default=str),
                json.dumps(context, ensure_ascii=False, default=str),
            )
        else:
            await conn.execute(
                "UPDATE workflow_runs SET nodes = nodes || $2::jsonb WHERE id=$1",
                run_id,
                json.dumps({node_id: payload}, ensure_ascii=False, default=str),
            )


async def finish_run(run_id: int, status: str, error: str = "") -> None:
    if not PostgresClient.pool:
        return
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE workflow_runs SET status=$2, error=$3, finished_at=now() WHERE id=$1",
            run_id, status, error,
        )


async def get_run(run_id: int, family_of: Optional[int] = None) -> Optional[dict]:
    """一条运行记录全字段。

    ``family_of`` 给了 = 额外校验该 run 属于这个工作流——**家族口径**（run 落库
    时记的是当时最新版本行的 id，而调用方手里的 def_id 可能是旧版本行，逐行
    相等会误判 404）。
    """
    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        if family_of is None:
            row = await conn.fetchrow("SELECT * FROM workflow_runs WHERE id=$1", run_id)
        else:
            row = await conn.fetchrow(
                "SELECT r.* FROM workflow_runs r WHERE r.id=$1 AND r.def_id IN (" + _family_ids_sql("$2") + ")",
                run_id, family_of,
            )
    if not row:
        return None
    d = dict(row)
    for key in ("args", "context", "nodes"):
        d[key] = _loads(d.get(key))
    return d


async def list_runs(def_id: int, limit: int = 50) -> list[dict]:
    """一个工作流的运行历史——**家族寻址**。

    保存会 INSERT 新版本行（新 id）；旧版本行的 id 也要能查到它这个工作流的
    历史，否则详情页保存后运行历史「清零」。runs 按 (家族内所有版本行 id) 聚合。
    """
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, def_id, version, trigger, status, error, started_at, finished_at "
            "FROM workflow_runs WHERE def_id IN (" + _family_ids_sql("$1") + ") "
            "ORDER BY started_at DESC LIMIT $2",
            def_id, limit,
        )
    return [dict(r) for r in rows]


# ──────────────────────────────────────────────────────────────────────────────
# 队列化调度（方案 B：主进程只入队，独立工作进程声明并执行）
#
# 一条 run 的生命周期从「立即起 task」改为「落队列 → 工作进程声明 → 跑」：
#
#   queued ──claim──▶ dispatched ──mark_running──▶ running ──▶ 终态
#      ▲                                                  │
#      └────────────── release / reap（心跳失效回收） ◀───┘
#
# 声明用 ``FOR UPDATE SKIP LOCKED``：多个工作进程并发 claim 时互不阻塞、互不
# 抢同一行（PG 行锁 + 跳过已锁行 = 天然的任务分发，无需 Redis 队列）。
# ``worker_id`` 记录谁在跑，``last_heartbeat_at`` 是存活证据——心跳停摆的行
# 由 :func:`reap_stale_runs` 回收（重排或判中断），这就是「僵尸进程收割」。
# ``dispatch`` JSONB 携带重建 ``_execute`` 入参所需的全部上下文（caller /
# trigger_id / 扇出账号 / prepare 元素），使执行进程与入队进程**彻底解耦**——
# 旧实现这些只在内存里传，跨进程根本拿不到。
# ──────────────────────────────────────────────────────────────────────────────

# run 状态机（status 列是自由 TEXT，这里只是口径常量）。
RUN_QUEUED = "queued"
RUN_DISPATCHED = "dispatched"
RUN_RUNNING = "running"

_QUEUE_COLUMNS_SQL = (
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS dispatch JSONB NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS worker_id TEXT",
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS last_heartbeat_at TIMESTAMPTZ",
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS wait_reason TEXT",
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS wait_spec JSONB",
    "ALTER TABLE workflow_runs ADD COLUMN IF NOT EXISTS runtime_target TEXT",
    # 部分索引只覆盖排队中的行：claim 的热路径（status='queued' ORDER BY id）
    # 走它，避免大表全扫 + 锁放大。
    "CREATE INDEX IF NOT EXISTS ix_workflow_runs_queued ON workflow_runs(id) WHERE status = 'queued'",
    # 心跳回收扫描（status IN dispatched/running AND last_heartbeat_at 过期）走它。
    "CREATE INDEX IF NOT EXISTS ix_workflow_runs_alive ON workflow_runs(last_heartbeat_at) "
    "WHERE status IN ('dispatched', 'running')",
    # 唤醒扫描（status='waiting'）与任务转换驱动的定向唤醒都走这个窄索引。
    "CREATE INDEX IF NOT EXISTS ix_workflow_runs_waiting ON workflow_runs(id) WHERE status = 'waiting'",
)


async def ensure_queue_columns() -> None:
    """幂等补齐 workflow_runs 的队列列（主进程与工作进程启动都调）。

    全新库首次启动也靠这里补列（db.py 的 CREATE TABLE 不含队列列，避免把方案 B
    的契约塞进核心建表；这里集中维护）。全部 IF NOT EXISTS，重复调用零副作用。
    """
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    async with PostgresClient.pool.acquire() as conn:
        for sql in _QUEUE_COLUMNS_SQL:
            await conn.execute(sql)


async def enqueue_run(
    def_id: int, version: int, trigger: str, args: dict, dispatch: dict,
    *, runtime_target: Optional[str] = None,
) -> int:
    """落一条 ``status='queued'`` 的 run 行，返回 run_id（**不执行**）。

    ``dispatch`` 是工作进程重建执行上下文所需的信封（见模块头注释）。入队进程
    （主服务）到此为止——真正跑图的是声明到这行的工作进程。
    """
    if not PostgresClient.pool:
        raise RuntimeError("Database not available")
    async with PostgresClient.pool.acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO workflow_runs(def_id, version, trigger, args, status, dispatch, runtime_target) "
            "VALUES($1,$2,$3,$4::jsonb,'queued',$5::jsonb,$6) RETURNING id",
            def_id, version, trigger,
            json.dumps(args, ensure_ascii=False, default=str),
            json.dumps(dispatch, ensure_ascii=False, default=str),
            runtime_target,
        )


async def claim_next_run(worker_id: str, *, target_runtime: Optional[str] = None) -> Optional[dict]:
    """原子声明一条排队 run：``queued → dispatched``，写 worker_id + 心跳。

    ``FOR UPDATE SKIP LOCKED``：并发工作进程各取各行，绝不重复声明。取不到返回
    None（队列空）。``target_runtime`` 给了 → 只声明「无目标」或「目标匹配」的
    行（为将来按 runtime 分派预留；不传 = 只吃无目标行，避免抢走定向 run）。
    """
    if not PostgresClient.pool:
        return None
    runtime_clause = (
        "AND (runtime_target IS NULL OR runtime_target = $2)" if target_runtime else "AND runtime_target IS NULL"
    )
    params = [worker_id] + ([target_runtime] if target_runtime else [])
    sql = (
        "WITH cte AS ("
        "  SELECT id FROM workflow_runs WHERE status = 'queued' " + runtime_clause + " ORDER BY id "
        "  FOR UPDATE SKIP LOCKED LIMIT 1"
        ") "
        "UPDATE workflow_runs w "
        "SET status = 'dispatched', worker_id = $1, last_heartbeat_at = now() "
        "FROM cte WHERE w.id = cte.id "
        "RETURNING w.*"
    )
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
    if not row:
        return None
    d = dict(row)
    for key in ("args", "dispatch"):
        d[key] = _loads(d.get(key))
    return d


async def mark_run_running(run_id: int, worker_id: str) -> bool:
    """``dispatched → running``：图真正开始跑时打点（恢复据此区分「已声明未起跑」
    与「在跑」）。返回 False = 行已被回收/取消（worker_id 不匹配或状态已变）。"""
    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE workflow_runs SET status='running', last_heartbeat_at=now() "
            "WHERE id=$1 AND worker_id=$2 AND status='dispatched'",
            run_id, worker_id,
        )
    return not result.endswith(" 0")


async def heartbeat_run(run_id: int, worker_id: str) -> Optional[bool]:
    """刷心跳；返回该 run 的 ``cancel_requested``（None = 行已不属于本 worker，
    调用方应停止心跳并放弃——多半被回收或终态化了）。"""
    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE workflow_runs SET last_heartbeat_at=now() "
            "WHERE id=$1 AND worker_id=$2 AND status IN ('dispatched','running') "
            "RETURNING cancel_requested",
            run_id, worker_id,
        )
    return None if row is None else bool(row["cancel_requested"])


async def release_run(run_id: int, worker_id: str) -> None:
    """优雅停机：把本 worker 声明但尚未起跑/可重跑的 run 退回 ``queued``（清
    worker_id），让别的进程重新声明。只动 dispatched/running 且属于本 worker 的行。"""
    if not PostgresClient.pool:
        return
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE workflow_runs SET status='queued', worker_id=NULL, last_heartbeat_at=NULL "
            "WHERE id=$1 AND worker_id=$2 AND status IN ('dispatched','running')",
            run_id, worker_id,
        )


async def request_cancel(run_id: int) -> bool:
    """跨进程取消信号：置 ``cancel_requested``。工作进程心跳轮询到它即打断在跑的
    task。返回 True = 命中一行 queued/dispatched/running（终态行改不动）。"""
    if not PostgresClient.pool:
        return False
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE workflow_runs SET cancel_requested=TRUE "
            "WHERE id=$1 AND status IN ('queued','dispatched','running')",
            run_id,
        )
    return not result.endswith(" 0")


async def reap_stale_runs(stale_seconds: int, *, target_runtime: Optional[str] = "main") -> list[dict]:
    """收割心跳停摆的 run（worker 崩溃/被 OOM kill，行卡在 dispatched/running）。

    只读不改：返回这些行（含 def_id/args/dispatch），由调用方（恢复逻辑/周期
    reaper）决定续跑还是重排——续跑需要问 LangGraph checkpoint，store 层不碰引擎。
    ``status='queued'`` 的行永不回收（没人认领是正常态，不是僵尸）。

    ``target_runtime`` 与 ``claim_next_run`` 同义：默认 ``'main'``（主进程/内嵌
    reaper，全能力）收「无目标或主进程目标」的行；独立 worker 的 reaper 传 ``None``
    只收无目标行——绝不把 ``runtime_target='main'`` 的 run（run_session / run_mcp /
    web 浏览器）抢回来在能力不足的进程里续跑。
    """
    if not PostgresClient.pool:
        return []
    runtime_clause = (
        "AND (runtime_target IS NULL OR runtime_target = $2)" if target_runtime else "AND runtime_target IS NULL"
    )
    params = [int(stale_seconds)] + ([target_runtime] if target_runtime else [])
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, def_id, version, trigger, args, dispatch, status "
            "FROM workflow_runs "
            "WHERE status IN ('dispatched','running') "
            "  AND (last_heartbeat_at IS NULL OR last_heartbeat_at < now() - make_interval(secs => $1)) "
            + runtime_clause +
            " ORDER BY id",
            *params,
        )
    out = []
    for r in rows:
        d = dict(r)
        for key in ("args", "dispatch"):
            d[key] = _loads(d.get(key))
        out.append(d)
    return out


async def claim_stale_run(
    run_id: int, worker_id: str, *, stale_seconds: int, target_runtime: Optional[str] = "main",
) -> bool:
    """原子接管一条心跳停摆的 run：``running/dispatched`` 且（无心跳或已过期）→
    ``dispatched`` + 本 worker。返回 False = 行已被别的进程接管/已终态/心跳仍新鲜
    （有活 worker 在跑，绝不能抢）。恢复与收割都先过这道闸，杜绝双跑。

    ``target_runtime`` 门：与 ``reap_stale_runs`` 一致——独立 worker 传 ``None``
    时绝不接管 ``runtime_target='main'`` 的行（双保险，即便候选列表被别的路径串扰）。
    """
    if not PostgresClient.pool:
        return False
    runtime_clause = (
        "AND (runtime_target IS NULL OR runtime_target = $4)" if target_runtime else "AND runtime_target IS NULL"
    )
    params = [run_id, worker_id, int(stale_seconds)] + ([target_runtime] if target_runtime else [])
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE workflow_runs SET status='dispatched', worker_id=$2, last_heartbeat_at=now() "
            "WHERE id=$1 AND status IN ('running','dispatched') "
            "  AND (last_heartbeat_at IS NULL OR last_heartbeat_at < now() - make_interval(secs => $3)) "
            + runtime_clause +
            " RETURNING 1",
            *params,
        )
    return row is not None


# ──────────────────────────────────────────────────────────────────────────────
# 唤醒（waiting 态）：run 停在 LangGraph 中断点，不占并发槽
#
# wait_condition / wait_review 默认走 interrupt：图停在检查点，run 落 ``waiting``，
# 把「等什么」的纯数据载荷写进 ``wait_spec``。唤醒扫描器据此判定条件，达成时把 run
# 重新入队（``enqueue_resume``），工作循环声明后用 ``Command(resume=…)`` 续跑——值
# 回到 ``interrupt()`` 调用点，节点继续。这比轮询好：长等待不占并发槽，唤醒是事件
# 驱动（扫描器主动查/任务转换定向触发），无需每 5s 查一遍。
# ──────────────────────────────────────────────────────────────────────────────

RUN_WAITING = "waiting"


async def park_run(run_id: int, wait_spec: dict | None, reason: str = "") -> None:
    """把一条 run 停到唤醒点：``running/dispatched → waiting``，落 ``wait_spec``。

    ``wait_spec`` 是 interrupt 载荷的纯数据镜像（扫描器据此判定何时唤醒，不反序列化
    LangGraph 状态）。清 ``worker_id``/``last_heartbeat_at``：waiting 的 run 不归任何
    worker，reaper 不该回收它（心跳停摆是运行中的事，等待是预期态）。
    """
    if not PostgresClient.pool:
        return
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE workflow_runs SET status='waiting', wait_reason=$2, wait_spec=$3::jsonb, "
            "worker_id=NULL, last_heartbeat_at=NULL WHERE id=$1",
            run_id, reason or None,
            json.dumps(wait_spec, ensure_ascii=False, default=str) if wait_spec is not None else None,
        )


async def list_waiting_runs(limit: int = 200) -> list[dict]:
    """所有停在唤醒点的 run（扫描器周期调用）：返回 id/def_id/dispatch/wait_spec。"""
    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, def_id, version, trigger, args, dispatch, wait_spec, wait_reason "
            "FROM workflow_runs WHERE status='waiting' ORDER BY id LIMIT $1",
            int(limit),
        )
    out = []
    for r in rows:
        d = dict(r)
        for key in ("args", "dispatch", "wait_spec"):
            d[key] = _loads(d.get(key))
        out.append(d)
    return out


async def find_waiting_for_task(task_id: str) -> list[dict]:
    """定向唤醒：找出正在等某个任务状态/审批的 waiting run（任务转换时调一次，
    精准续跑相关 run，不必等扫描周期）。``wait_spec`` 里的 ``task_id`` 匹配即命中。"""
    if not PostgresClient.pool or not task_id:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, def_id, version, trigger, args, dispatch, wait_spec, wait_reason "
            "FROM workflow_runs WHERE status='waiting' "
            "AND wait_spec @> $1::jsonb ORDER BY id",
            json.dumps({"task_id": str(task_id)}),
        )
    out = []
    for r in rows:
        d = dict(r)
        for key in ("args", "dispatch", "wait_spec"):
            d[key] = _loads(d.get(key))
        out.append(d)
    return out


async def enqueue_resume(run_id: int, resume_value: dict | None) -> bool:
    """把一条 waiting run 重新入队续跑：``waiting → queued``，把唤醒载荷写进
    ``dispatch.resume_value``（工作循环声明后用 ``Command(resume=…)`` 喂回 interrupt）。

    带状态守卫：只动仍是 waiting 的行（可能已被别处续跑/取消）。返回 False = 没续成
    （状态已变）。``resume_value`` 是扫描器/任务转换给的解析结论（如任务实际到态、
    审批结果），喂回 ``interrupt()`` 后节点据此收口。
    """
    if not PostgresClient.pool:
        return False
    dispatch_patch = json.dumps({"resume_value": resume_value}, ensure_ascii=False, default=str)
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE workflow_runs SET status='queued', wait_reason=NULL, wait_spec=NULL, "
            "last_heartbeat_at=NULL, worker_id=NULL, "
            "dispatch = dispatch || $2::jsonb WHERE id=$1 AND status='waiting'",
            run_id, dispatch_patch,
        )
    return not result.endswith(" 0")


# ──────────────────────────────────────────────────────────────────────────────
# Restart recovery
# ──────────────────────────────────────────────────────────────────────────────

async def recover_interrupted_runs() -> int:
    """Resume or re-launch every run left ``running`` by a process restart.

    Called once at startup. A run still ``running`` (or ``dispatched`` — claimed
    by a worker that died before/while the graph ran) means the owning process
    died mid-flight; nothing will ever finish it. For each such run we ask the
    LangGraph engine whether ``thread_id = run_id`` still has a checkpoint:

    - **checkpoint present** → resume the same run in place (``thread_id`` keeps
      its variable state; no new row, no lost history). The run's terminal state
      is written by the resume path itself.
    - **no checkpoint** → mark the run ``interrupted`` and, for defs opting in
      via ``retry_on_reboot`` (default true), re-launch from the top with the
      same args as a fresh run.

    Returns the number of runs relaunched from scratch. Resumptions are logged
    but not counted — they reuse the run id, so "relaunches" is what an operator
    wants to see. Best-effort: any failure is logged, never raised — startup
    must not be held hostage by a wedged workflow row.
    """
    if not PostgresClient.pool:
        return 0
    try:
        async with PostgresClient.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT r.id, r.def_id, r.args, r.status, r.dispatch, d.retry_on_reboot
                FROM workflow_runs r
                JOIN workflow_defs d ON d.id = r.def_id
                WHERE r.status IN ('running', 'dispatched')
                ORDER BY r.id
                """
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[workflow] recover: scan failed: %s", exc)
        return 0

    from agent_service_v2 import graph_workflow, workflow_service

    resumed = 0
    relaunched = 0
    for row in rows:
        run_id = int(row["id"])
        def_id = int(row["def_id"])
        # 有 checkpoint → 原 run_id 续跑（thread 不断线）。后台 task，
        # 不阻塞启动流程；返回 False = 已有在跑 task（幂等跳过）。
        # 注意：主进程只负责「有 checkpoint 的原地续跑」（它自己就是执行进程）；
        # 无 checkpoint 的 queued/dispatched 行保持原样——独立工作进程会重新
        # 声明执行，主进程不能抢（抢了就破坏「谁声明谁执行」的契约）。
        if await graph_workflow.has_checkpoint(run_id):
            # 唤醒载荷透传：dispatch.resume_value 是 enqueue_resume 写进去的中断值，
            # 重启恢复别再丢（否则 wait 节点拿不到审批结果只能等超时）。
            dispatch = _loads(row.get("dispatch"))
            resume_kwargs = (
                {"resume_value": dispatch["resume_value"], "has_resume_value": True}
                if isinstance(dispatch, dict) and "resume_value" in dispatch else {}
            )
            if workflow_service.schedule_resume(def_id, run_id, **resume_kwargs):
                resumed += 1
                continue
            logger.info("[workflow] recover: run %s already has an active task, skip", run_id)
            continue
        if row["status"] == "dispatched":
            # 声明了但没起跑到图（无 checkpoint）：退回队列，工作进程重声明。
            # 带状态守卫：只动仍是 dispatched 的行（别的工作进程可能已抢走并推进）。
            try:
                async with PostgresClient.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE workflow_runs SET status='queued', worker_id=NULL, "
                        "last_heartbeat_at=NULL WHERE id=$1 AND status='dispatched'",
                        run_id,
                    )
            except Exception:  # noqa: BLE001
                logger.warning("[workflow] recover: could not requeue dispatched run %s", run_id, exc_info=True)
            continue
        try:
            await finish_run(run_id, "interrupted", error="process restarted mid-run")
        except Exception:  # noqa: BLE001
            logger.warning("[workflow] recover: could not interrupt run %s", run_id, exc_info=True)
            continue
        if not row["retry_on_reboot"]:
            continue
        try:
            await workflow_service.start_and_run(
                def_id,
                args=_loads(row["args"]) or {},
                trigger="reboot",
                caller=None,
            )
            relaunched += 1
        except Exception:  # noqa: BLE001 — one bad def must not stop recovery
            logger.warning("[workflow] recover: relaunch run for def %s failed", def_id, exc_info=True)
    if rows:
        logger.info("[workflow] restart recovery: %d resumed in place, %d relaunched",
                    resumed, relaunched)
    return relaunched


__all__ = [
    "create_def", "update_def", "get_def", "list_defs", "list_system_defs", "delete_def",
    "is_system_def",
    "start_run", "record_node", "finish_run", "get_run", "list_runs",
    "recover_interrupted_runs",
    "ensure_queue_columns", "enqueue_run", "claim_next_run", "mark_run_running",
    "heartbeat_run", "release_run", "request_cancel", "reap_stale_runs", "claim_stale_run",
    "park_run", "list_waiting_runs", "find_waiting_for_task", "enqueue_resume",
]
