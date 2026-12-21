"""LangGraph-based workflow runtime —— the **only** workflow engine.

A workflow definition (the JSON edited in the UI) is compiled into a LangGraph
``StateGraph`` and executed. The former in-house DAG engine (``agent/workflow.py``)
has been retired; this module now owns both the graph runtime and the small
service-facing adapters that used to live in :mod:`agent.workflow_service`.

Load-bearing design (mirrors the retired engine's semantics):

* **Reuse, don't rewrite.** ``WorkflowContext`` / ``node_params`` /
  ``resolve_value`` / ``eval_predicate`` / ``validate_output`` come from
  :mod:`agent.workflow_schema`; executors reuse
  :class:`agent.workflow_exec.WorkflowStepExecutors`; persistence reuses
  :mod:`agent.workflow_store`.

* **Node wrapper**:
  1. Gate-1 incoming-edge activation (OR-join): at least one incoming edge whose
     source is ``ok`` and whose ``when`` predicate holds → run; none → ``skipped``
     (decision records why). An unevaluable predicate is simply not taken.
  2. Resolve params + run the executor + validate ``output_schema``.
  3. Success/failure both write into ``node_outputs`` and call ``on_node_done``
     so the service can double-write a run record.

* **Edges → conditional routers**: when a source node finishes, evaluate each
  outgoing edge's ``when`` (only if the source is ok) and return the target set
  to activate. A failed source → empty set (failure isolation).

* **Cycles**: SCCs (Tarjan) mark the nodes inside a loop. Nodes inside a cycle
  re-run on update and read the **previous iteration snapshot** from
  ``node_outputs``. Nodes outside a cycle are idempotent (already-ok → skip).
  ``recursion_limit`` is the guardrail. ``foreach`` nodes are gone: iteration is
  the outer fan-out (one run per account / input element).

* **checkpointer**: ``langgraph-checkpoint-postgres``'s **sync** ``PostgresSaver``,
  DSN from ``user_platform.config.settings.database_url``, ``thread_id = run_id``.
  ``resume_run`` continues a thread; ``has_checkpoint`` tells restart recovery
  whether it may resume in place. When langgraph is not installed the import /
  compile raises a readable error without breaking other module imports.

  为什么用同步版而不是 AsyncPostgresSaver：psycopg 异步连接只在 Selector
  event loop 上可用，而 Windows + uvicorn 默认是 Proactor loop（服务里 14 处
  ``create_subprocess_exec`` 也依赖 Proactor，两边的约束顶死，换 policy 不可行）。
  langgraph 的 ``BaseCheckpointSaver`` 对同步 checkpointer 提供默认适配——
  ``aget_tuple``/``aput`` 等 async 方法把同步方法丢进线程池执行，所以图照常用
  ``ainvoke``/异步编译，checkpoint 读写走线程池，与 loop 类型无关。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from loguru import logger

from agent_service_v2.workflow_schema import (
    NODE_KINDS,
    WorkflowContext,
    WorkflowDefError,
    bound_output,
    eval_predicate,
    node_params,
    resolve_value,
    validate_def,
    validate_output,
)
from agent_service_v2.workflow_exec import WorkflowStepExecutors

# LangGraph 的「可冒泡暂停」异常族（``GraphInterrupt`` 等）。``interrupt()`` 在
# 节点内抛出它、一路冒泡到 ``ainvoke`` 让图停在检查点。**它继承 Exception**，
# 所以节点包装器的 ``except Exception`` 会把它当节点失败吞掉——那样图永远不会
# 暂停。必须在通用兜底前显式重抛。langgraph 未装时退化成 BaseException 子类
# （永不匹配 ``except Exception``，无需实装——没 langgraph 就没有 interrupt）。
try:  # pragma: no cover - 依赖可选，行为在真实环境验证
    from langgraph.errors import GraphBubbleUp as _GraphBubbleUp
    from langgraph.checkpoint.base import BaseCheckpointSaver
except ImportError:  # langgraph 未安装：设一个永不匹配的占位
    class _GraphBubbleUp(BaseException):  # type: ignore[no-redef]
        pass

    class BaseCheckpointSaver:  # type: ignore[no-redef]
        """占位：没 langgraph 时 adapter 基类退化为普通类（构造必先过包闸，到不了这里）。"""
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

# ``resume_value`` 缺省哨兵：区分「续跑（从检查点继续，无中断值）」与「唤醒续跑
# （把 wake 载荷喂回 ``interrupt()``）」。用模块级单例，避免 None 歧义（None 可能
# 是合法的 resume 值）。
_NO_RESUME = object()

# 环外节点幂等标记：node_outputs 里本节点已 ok 则 skip（OR-join 语义：跑一次）。
_NODE_STATUS_OK = "ok"

# kind → 执行器方法名。多数是 ``run_<kind>``，但 ``run_mcp``/``run_session``
# 的 kind 本身已带 ``run_`` 前缀，方法名就叫 ``run_mcp``/``run_session``——
# 拼成 ``run_run_mcp`` 会在真实执行器上 AttributeError（旧引擎 _dispatch 是
# 显式 if/elif，没这个坑）。
_EXECUTOR_METHODS: dict[str, str] = {
    "code_run": "run_code_run",
    "file_read": "run_file_read",
    "file_write": "run_file_write",
    "web": "run_web",
    "run_mcp": "run_mcp",
    "run_session": "run_session",
    "cache": "run_cache",
    "http": "run_http",
    "select": "run_select",
    "task": "run_task",
    # 平台级节点（docs/refactor/03-workflow.md）
    "assign_agent": "run_assign_agent",
    "publish_wiki": "run_publish_wiki",
    "search_kb": "run_search_kb",
    "notify": "run_notify",
    "create_subtask": "run_create_subtask",
    "transition_task": "run_transition_task",
    "wait_condition": "run_wait_condition",
    "wait_review": "run_wait_review",
    "dispatch_task": "run_dispatch_task",
}


# ---------------------------------------------------------------------------
# 编译（校验 + 邻接 + SCC）
# ---------------------------------------------------------------------------
def compile_definition(defn: dict, *, allow_cycles: bool = True) -> "CompiledWorkflow":
    """把 JSON 定义校验并编译成可跑的图描述。

    ``allow_cycles`` 保留为签名兼容参数：引擎**始终**支持环（重试循环靠 SCC
    与上一迭代快照承载），不再有 acyclic 检查。定义先过
    :func:`agent.workflow_schema.validate_def`（唯一 id / kind / 边端点 /
    ``$ref`` 可见性等），再算邻接与环内节点。
    """
    validate_def(defn)
    by_id = {str(n["id"]): dict(n) for n in defn["nodes"]}
    edges = defn.get("edges") or []

    # 边引用有效性 + 邻接（validate_def 已验，这里再建结构；保持轻量）。
    incoming: dict[str, list[dict]] = {nid: [] for nid in by_id}
    outgoing: dict[str, list[dict]] = {nid: [] for nid in by_id}
    for e in edges:
        src, dst = str(e["source"]), str(e["target"])
        rec = {"source": src, "target": dst, "when": e.get("when")}
        outgoing[src].append(rec)
        incoming[dst].append(rec)

    cyclic = _find_cyclic_nodes(by_id, outgoing)
    return CompiledWorkflow(
        defn=defn,
        by_id=by_id,
        incoming=incoming,
        outgoing=outgoing,
        cyclic_nodes=cyclic,
    )


def _find_cyclic_nodes(by_id: dict[str, dict], outgoing: dict[str, list[dict]]) -> set[str]:
    """Tarjan 强连通分量：返回所有位于回环上的节点（SCC 大小>1 或自环）。"""

    import sys

    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    counter = 0
    cyclic: set[str] = set()

    def strongconnect(v: str) -> None:
        nonlocal counter
        index[v] = counter
        lowlink[v] = counter
        counter += 1
        stack.append(v)
        on_stack.add(v)
        for e in outgoing.get(v, ()):
            w = e["target"]
            if w not in index:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], index[w])
        if lowlink[v] == index[v]:
            scc: list[str] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                scc.append(w)
                if w == v:
                    break
            if len(scc) > 1:
                cyclic.update(scc)
            else:
                # 自环：v -> v
                if any(e["target"] == v for e in outgoing.get(v, ())):
                    cyclic.add(v)

    # 环检测的递归深度与节点数同阶；先抬上限再跑。
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 2000))
    for nid in by_id:
        if nid not in index:
            strongconnect(nid)
    return cyclic


@dataclass
class CompiledWorkflow:
    defn: dict
    by_id: dict[str, dict]
    incoming: dict[str, list[dict]]
    outgoing: dict[str, list[dict]]
    cyclic_nodes: set[str]


# ---------------------------------------------------------------------------
# state schema —— nodes 必须走合并 reducer！
# StateGraph(dict) 会让每节点返回的 {"nodes": {nid: ...}} 整键覆盖（LangGraph
# 默认 last-write-wins），后跑的节点抹掉先跑的——a→b 跑完只剩 b。正确做法是
# TypedDict + Annotated reducer：nodes 通道合并 dict、其余通道 last-write-wins。
# ---------------------------------------------------------------------------
from typing_extensions import Annotated, TypedDict


def _merge_nodes(left: dict | None, right: dict | None) -> dict:
    """nodes 通道 reducer：浅合并（每节点只写自己那条）。"""
    merged = dict(left or {})
    merged.update(right or {})
    return merged


class WorkflowState(TypedDict):
    """LangGraph state。inputs/args/vars 各跑只写一次（last-write-wins 即可），
    nodes 走 :func:`_merge_nodes` 合并。

    ``vars`` 承载引擎注入的具名值——数据准备（prepare）当遍的数据元素
    （``prepare.as``，缺省 ``item`` → ``$item.field``）。它和 inputs 一样是
    一次运行内固定的常量，不随节点推进变化。
    """

    inputs: dict
    args: dict
    vars: dict
    nodes: Annotated[dict, _merge_nodes]


# ---------------------------------------------------------------------------
# 节点包装器 / 边 router / 图构建
# ---------------------------------------------------------------------------
def _make_node_fn(
    compiled: CompiledWorkflow,
    nid: str,
    executors: WorkflowStepExecutors,
    on_node_done: Callable[[dict], Any] | None,
    is_entry: bool = False,
) -> Callable[[dict], dict]:
    """返回一个 LangGraph 节点函数（state -> state 更新片段）。

    state 契约：``{inputs, args, nodes(node_outputs)}``。返回仅含 ``nodes`` 的
    增量（reducer 会用 _merge_nodes 合并）。
    """
    node = compiled.by_id[nid]
    incoming = compiled.incoming[nid]
    in_cycle = nid in compiled.cyclic_nodes

    async def fn(state: dict) -> dict:
        import time

        # 幂等（环外）：跑过 ok 就跳过（OR-join 跑一次语义）。
        if not in_cycle:
            prev = (state.get("nodes") or {}).get(nid) or {}
            if prev.get("status") == _NODE_STATUS_OK:
                return {"nodes": {}}
        ctx = WorkflowContext(
            inputs=state.get("inputs") or {},
            args=state.get("args") or {},
            nodes=state.get("nodes") or {},
            vars=state.get("vars") or {},
        )
        started = time.monotonic()
        result: dict = {"node_id": nid, "status": "skipped", "output": None,
                        "error": None, "decision": "", "duration_ms": 0}

        # Gate-1：入边激活（OR-join）。入口节点（START 直达）是循环种子——首跑
        # 时其入边源尚未执行，若照老引擎 Gate-1 会被误跳；入口节点跳过该闸，
        # 后续经边重入时正常走闸。
        if incoming and not is_entry:
            active = False
            reasons: list[str] = []
            for e in incoming:
                dep = (state.get("nodes") or {}).get(e["source"]) or {}
                if dep.get("status") != _NODE_STATUS_OK:
                    reasons.append(f"{e['source']} not ok")
                    continue
                if e.get("when"):
                    try:
                        taken = eval_predicate(e["when"], ctx)
                    except WorkflowDefError as exc:
                        logger.warning("[graph-workflow] edge {}->{} when {!r} not evaluable: {}",
                                       e["source"], nid, e["when"], exc)
                        taken = False
                    if not taken:
                        reasons.append(f"when {e['when']!r} = false")
                        continue
                active = True
                break
            if not active:
                result["decision"] = "; ".join(reasons) or "no active edge"
                result["duration_ms"] = int((time.monotonic() - started) * 1000)
                if on_node_done:
                    await on_node_done(result)
                return {"nodes": {nid: {k: result[k] for k in ("status", "output", "error", "decision", "duration_ms")}}}

        # dispatch（解析参数 + 跑 executor + output_schema 校验）
        kind = str(node.get("kind") or "").lower()
        scoped = WorkflowContext(inputs=ctx.inputs, args=ctx.args, nodes=ctx.nodes, vars=ctx.vars)
        try:
            params = resolve_value(node_params(node), scoped)
            ex = executors
            out = await getattr(ex, _EXECUTOR_METHODS[kind])(node, scoped, params)
            schema = node.get("output_schema")
            if schema:
                errs = validate_output(out, schema)
                if errs:
                    raise WorkflowDefError(f"output_schema violated: {'; '.join(errs)}")
            result["status"] = _NODE_STATUS_OK
            result["output"] = bound_output(out)
        except _GraphBubbleUp:
            # interrupt() 的可冒泡暂停：**绝不能**当节点失败——重抛让图停在检查点
            # （唤醒续跑由 resume_run 的 Command(resume=…) 喂值回来）。
            raise
        except Exception as exc:  # noqa: BLE001 - node failure is data
            logger.warning("[graph-workflow] node {} failed: {}", nid, exc)
            result["status"] = "failed"
            result["error"] = f"{type(exc).__name__}: {exc}"
        result["duration_ms"] = int((time.monotonic() - started) * 1000)
        if on_node_done:
            await on_node_done(result)
        return {"nodes": {nid: {k: result[k] for k in ("status", "output", "error", "decision", "duration_ms")}}}

    return fn


def _make_router(
    compiled: CompiledWorkflow,
    nid: str,
) -> Callable[[dict], list[str]]:
    """源节点跑完后决定激活哪些出边（LangGraph 条件边 router）。

    源失败 → 空集（失败隔离）。when 谓词不可评估 → 该边不取（永不炸图）。
    """
    outgoing = compiled.outgoing[nid]

    def router(state: dict) -> list[str]:
        nodes = state.get("nodes") or {}
        src = nodes.get(nid) or {}
        if src.get("status") != _NODE_STATUS_OK:
            return []
        ctx = WorkflowContext(
            inputs=state.get("inputs") or {},
            args=state.get("args") or {},
            nodes=nodes,
            vars=state.get("vars") or {},
        )
        targets: list[str] = []
        for e in outgoing:
            when = e.get("when")
            if when:
                try:
                    if not eval_predicate(when, ctx):
                        continue
                except WorkflowDefError as exc:
                    logger.warning("[graph-workflow] router {}->{} when {!r} not evaluable: {}",
                                   nid, e["target"], when, exc)
                    continue
            targets.append(e["target"])
        return targets

    return router


# ---------------------------------------------------------------------------
# checkpointer 懒加载
# ---------------------------------------------------------------------------
_checkpointer: Any = None  # _SyncPostgresSaverAdapter | None（懒初始化单例）
_checkpointer_cm: Any = None  # 持有 from_conn_string 的 context manager，防 GC 关闭连接


class _SyncPostgresSaverAdapter(BaseCheckpointSaver):
    """把**同步** ``PostgresSaver`` 适配成图的异步路径可用的 checkpointer。

    动机：``AsyncPostgresSaver`` 底层 psycopg 异步连接只支持 Selector loop，而
    uvicorn 在 Windows 上默认 Proactor loop（服务内 ``create_subprocess_exec``
    又要求 Proactor，换 policy 两边互相顶死）。langgraph 的 ``BaseCheckpointSaver``
    对同步 checkpointer **没有**默认异步适配——``aget_tuple`` 等直接 raise
    ``NotImplementedError``（实测踩过）——所以这里自己把异步接口 ``to_thread``
    委托给同步实现。属性/其余方法透传。

    **必须继承 ``BaseCheckpointSaver``**（2026-11-03 run 449 的教训）：langgraph
    在 ``StateGraph.compile(checkpointer=...)`` 里做类型检查，非 ``BaseCheckpointSaver``
    实例直接 ``TypeError: Invalid checkpointer provided``——run 连 read 节点都进不去。
    """

    def __init__(self, saver: Any) -> None:
        super().__init__()
        self._saver = saver

    def __getattr__(self, name: str) -> Any:  # 未覆写的方法/属性透传
        if name == "_saver":  # super().__init__() 完成前被查到（反序列化等）——防递归
            raise AttributeError(name)
        return getattr(self._saver, name)

    # ── 异步接口 → to_thread(同步实现) ────────────────────────────────────

    async def aget_tuple(self, config: dict) -> Any:
        import asyncio

        return await asyncio.to_thread(self._saver.get_tuple, config)

    async def alist(self, config: dict, *, filter: Any = None, before: Any = None,
                    limit: int | None = None) -> Any:
        import asyncio

        items = await asyncio.to_thread(
            lambda: list(self._saver.list(config, filter=filter, before=before, limit=limit))
        )
        async def _gen():
            for it in items:
                yield it
        return _gen()

    async def aput(self, config: dict, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        import asyncio

        return await asyncio.to_thread(
            self._saver.put, config, checkpoint, metadata, new_versions
        )

    async def aput_writes(self, config: dict, writes: Any, task_id: str) -> None:
        import asyncio

        await asyncio.to_thread(self._saver.put_writes, config, writes, task_id)


async def _get_checkpointer() -> Any:
    """懒加载 PG checkpointer（langgraph-checkpoint-postgres 同步版）。

    未装时抛可读错误。**用同步 ``PostgresSaver`` 而非 ``AsyncPostgresSaver``**：
    后者底层 psycopg 异步连接只支持 Selector loop，而 uvicorn 在 Windows 上跑
    Proactor loop（服务内 ``create_subprocess_exec`` 又要求 Proactor）——换 policy
    两边会互相顶死。langgraph 的 ``BaseCheckpointSaver`` 对同步 checkpointer 有
    默认线程池适配（``aget_tuple``/``aput`` 把同步调用丢 executor），异步图照常
    ``ainvoke``，checkpoint 读写与 loop 类型无关。

    连接与 ``setup()`` 本身是阻塞调用，放进线程池，不卡事件循环。
    """
    global _checkpointer, _checkpointer_cm
    if _checkpointer is not None:
        return _checkpointer
    try:
        from langgraph.checkpoint.postgres import PostgresSaver
        from user_platform.config import settings
    except ImportError as exc:
        # 别只报「包未安装」——真实常见原因是 psycopg 找不到 libpq 实现
        # （Windows 上只装纯 Python psycopg 就会 "no pq wrapper available"），
        # 把原始异常带上，否则会像 2026-10-27 那样把依赖问题误诊成包缺失、
        # 定时工作流连挂 6 天没人定位到。
        raise RuntimeError(
            "PostgresSaver 不可用（langgraph-checkpoint-postgres / psycopg）："
            f"{type(exc).__name__}: {exc}。修复：pip install langgraph==1.2.17 "
            "langgraph-checkpoint-postgres==3.2.0 'psycopg[binary]==3.3.6'（见 requirements.txt）"
        ) from exc
    dsn = settings.database_url

    def _connect_and_setup() -> tuple[Any, Any]:
        # 阻塞：psycopg 同步连接 + 建 checkpoint 表（幂等 CREATE TABLE IF NOT EXISTS）。
        # ``settings.database_url`` 是 asyncpg 方言（scheme=asyncpg + maxsize/minsize
        # 等池参数），psycopg 只认标准 postgres URL —— 换 scheme 并丢掉 asyncpg 专有参数。
        from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

        parsed = urlparse(dsn)
        _ASYNCPG_ONLY = {"maxsize", "minsize", "max_cached_statement_lifetime",
                         "max_inactive_connection_lifetime", "statement_cache_size",
                         "max_queries", "max_lifetime", "command_timeout", "timeout"}
        query = [(k, v) for k, v in parse_qsl(parsed.query) if k not in _ASYNCPG_ONLY]
        pgurl = urlunparse(parsed._replace(scheme="postgresql", query=urlencode(query)))
        # from_conn_string 返回 context manager；进入后得到 saver，但必须保留
        # 对 CM 本身的引用——否则它被 GC 回收时 __del__ 会关闭底层连接。
        cm = PostgresSaver.from_conn_string(pgurl)
        saver = cm.__enter__()
        saver.setup()
        return saver, cm

    import asyncio

    raw_saver, _checkpointer_cm = await asyncio.to_thread(_connect_and_setup)
    _checkpointer = _SyncPostgresSaverAdapter(raw_saver)
    return _checkpointer


async def has_checkpoint(run_id: int) -> bool:
    """是否已有 ``thread_id=run_id`` 的 checkpoint（重启恢复据此决定续跑 vs 重跑）。

    Best-effort：checkpointer 不可用/未装 langgraph → False（调用方回落成「重跑」）。
    """
    try:
        saver = await _get_checkpointer()
        tuple_ = await saver.aget_tuple({"configurable": {"thread_id": str(run_id)}})
    except Exception as exc:  # noqa: BLE001 - recovery must not crash startup
        logger.warning("[graph-workflow] has_checkpoint({}) failed: {}", run_id, exc)
        return False
    return tuple_ is not None


# ---------------------------------------------------------------------------
# 运行入口
# ---------------------------------------------------------------------------
def _build_graph(
    compiled: CompiledWorkflow,
    executors: WorkflowStepExecutors,
    on_node_done: Callable[[dict], Any] | None,
):
    """编译定义 → LangGraph 图（节点 + 条件边 + 入口）。入口 = 无入边根；无根
    （纯环图）取首个节点作种子，并对其豁免 Gate-1（否则循环入口会被误跳）。"""
    from langgraph.graph import END, START, StateGraph

    builder = StateGraph(WorkflowState)
    roots = [nid for nid in compiled.by_id if not compiled.incoming[nid]]
    entry = roots[0] if roots else next(iter(compiled.by_id))
    for nid in compiled.by_id:
        builder.add_node(
            nid, _make_node_fn(compiled, nid, executors, on_node_done, is_entry=(nid == entry and not roots))
        )
    builder.set_entry_point(entry)
    for r in roots[1:]:
        builder.add_edge(START, r)
    for nid, es in compiled.outgoing.items():
        if es:
            builder.add_conditional_edges(nid, _make_router(compiled, nid))
        else:
            builder.add_edge(nid, END)
    return builder


async def _invoke(
    defn: dict,
    *,
    run_id: int,
    args: dict | None,
    inputs: dict | None,
    vars: dict | None,
    executors: WorkflowStepExecutors | None,
    recursion_limit: int,
    on_node_done: Callable[[dict], Any] | None,
    resume: bool,
    thread_id: str | None = None,
    resume_value: Any = _NO_RESUME,
) -> dict:
    """编译并跑（或续跑）一张定义。GraphRecursionError（recursion_limit 触顶）
    被捕获并返回 checkpoint 里的累积 state —— 护栏生效 = 可用的部分结果 +
    ``__recursion_limited__`` 标记，不是崩溃。

    ``thread_id`` 覆写 checkpoint 线程（缺省 ``str(run_id)``）。iterate 模式在
    service 层按元素串行重跑整图时用它（``<run_id>:<i>``），让每一遍都是干净的
    节点状态——同线程重入会被环外幂等闸跳掉。

    **唤醒（interrupt）**：节点内 ``interrupt()`` 让图停在检查点，``ainvoke`` 正常
    返回且终态带 ``__interrupt__``（不是异常）。检测到即返回 ``status='waiting'``
    ——**不补 skipped**（那些节点只是还没跑到，不是被跳过）。``resume_value`` 非
    哨兵时用 ``Command(resume=…)`` 续跑，把值喂回 ``interrupt()`` 的调用点。
    """
    compiled = compile_definition(defn)
    if executors is None:
        # 无主体兜底：MCP 服务面按「无 owner」收紧（workflow_exec._ensure_mcp 拒绝），
        # 沙箱/缓存等非 MCP 步骤仍可跑。非系统 def 出现这种情况说明构造点丢了
        # owner，打 warning 让它可见。
        logger.warning(
            "[graph-workflow] run {} 没有 executors，回落无主体执行器（owner=None）", run_id,
        )
        executors = WorkflowStepExecutors(owner=None)
    ex = executors
    from langgraph.errors import GraphRecursionError

    builder = _build_graph(compiled, ex, on_node_done)
    saver = await _get_checkpointer()
    graph = builder.compile(checkpointer=saver)
    config = {"configurable": {"thread_id": thread_id or str(run_id)},
              "recursion_limit": recursion_limit}
    if resume_value is not _NO_RESUME:
        from langgraph.types import Command

        payload: Any = Command(resume=resume_value)
    elif resume:
        payload = None  # 空输入 → 从 checkpoint 续（无中断值，继续到底/下一个中断）
    else:
        payload = {"inputs": inputs or {}, "args": args or {}, "vars": vars or {}, "nodes": {}}
    try:
        values = await graph.ainvoke(payload, config=config)
    except GraphRecursionError:
        logger.warning("[graph-workflow] recursion_limit={} reached (thread={})", recursion_limit, run_id)
        snapshot = await graph.aget_state(config)
        values = dict((snapshot.values or {}) if snapshot else {})
        values["__recursion_limited__"] = True

    # 中断（唤醒）：图停在检查点等人/等条件。此时**不能**补 skipped——未跑的节点
    # 只是待续，不是被跳过；补了会污染节点时间线，且续跑时那些「skipped」记录会
    # 被环外幂等闸误判。直接把 interrupt 载荷透出，交给 service 落 waiting 态。
    interrupts = values.get("__interrupt__")
    if interrupts:
        payloads = [getattr(i, "value", None) for i in interrupts]
        return {
            "status": "waiting",
            "nodes": values.get("nodes") or {},
            "__interrupt__": payloads,
            "wait_payload": payloads[0] if payloads else None,
        }

    return await _fill_skipped(values, compiled, on_node_done)


async def _fill_skipped(
    values: dict,
    compiled: "CompiledWorkflow",
    on_node_done: Callable[[dict], Any] | None,
) -> dict:
    """把**从未被访问**的节点补成 ``skipped`` 记录。

    LangGraph 只走被条件边激活的路径：某条边不取/源节点失败时，下游节点根本
    不会被调用，终态里也就没有它。旧 DAG 引擎按拓扑层跑、每个节点都有状态，
    运行记录/节点时间线依赖这一点。这里在终态上补齐：缺失节点 = 没有任何激活
    入边可达 → ``skipped``（decision 说明原因），并照常触发 ``on_node_done``
    落库。
    """
    nodes = dict(values.get("nodes") or {})
    missing = [nid for nid in compiled.by_id if nid not in nodes]
    for nid in missing:
        rec = {
            "node_id": nid,
            "status": "skipped",
            "output": None,
            "error": None,
            "decision": "not reached: no active incoming edge",
            "duration_ms": 0,
        }
        nodes[nid] = {k: rec[k] for k in ("status", "output", "error", "decision", "duration_ms")}
        if on_node_done:
            await on_node_done(rec)
    if missing:
        values = {**values, "nodes": nodes}
    return values


async def run_definition(
    defn: dict,
    *,
    run_id: int,
    args: dict | None = None,
    inputs: dict | None = None,
    vars: dict | None = None,
    executors: WorkflowStepExecutors | None = None,
    recursion_limit: int = 40,
    on_node_done: Callable[[dict], Any] | None = None,
    thread_id: str | None = None,
) -> dict:
    """编译并跑一张定义，返回 LangGraph 终态 dict（``nodes`` 为各节点输出）。

    ``on_node_done`` 收到一个 dict（``node_id/status/output/error/decision/
    duration_ms``），调用方据此双写 ``workflow_store.record_node``。
    checkpointer 用 ``thread_id=run_id``（断点续跑由此而来）。
    ``vars`` 是引擎注入的具名值（数据准备当遍的数据元素）。
    ``recursion_limit`` 触顶返回 ``__recursion_limited__``。
    """
    return await _invoke(
        defn, run_id=run_id, args=args, inputs=inputs, vars=vars, executors=executors,
        recursion_limit=recursion_limit, on_node_done=on_node_done, resume=False,
        thread_id=thread_id,
    )


async def resume_run(
    defn: dict,
    *,
    run_id: int,
    args: dict | None = None,
    inputs: dict | None = None,
    vars: dict | None = None,
    executors: WorkflowStepExecutors | None = None,
    recursion_limit: int = 40,
    on_node_done: Callable[[dict], Any] | None = None,
    resume_value: Any = _NO_RESUME,
) -> dict:
    """从 checkpoint 续跑（同 thread_id=run_id）。

    ``resume_value`` 非 :data:`_NO_RESUME` 时 = **唤醒续跑**：用
    ``Command(resume=resume_value)`` 把值喂回 ``interrupt()`` 调用点（wait_review
    的人审批结果 / wait_condition 的达成信号）。返回值可能是又一个 ``waiting``
    （wait 节点串联时一次唤醒只推进到下一个中断）。
    """
    return await _invoke(
        defn, run_id=run_id, args=args, inputs=inputs, vars=vars, executors=executors,
        recursion_limit=recursion_limit, on_node_done=on_node_done, resume=True,
        resume_value=resume_value,
    )


def is_waiting_result(terminal: dict) -> bool:
    """该终态是否「停在唤醒点」（status='waiting' 且带 __interrupt__ 载荷）。"""
    return terminal.get("status") == "waiting" and bool(terminal.get("__interrupt__"))


# ---------------------------------------------------------------------------
# service 适配（原先住在 workflow_service；引擎自己的东西归引擎）
# ---------------------------------------------------------------------------
class _NodeResultAdapter:
    """把引擎 ``on_node_done`` 的 dict 包成属性对象
    （``.node_id/.status/.output/.error/.decision/.duration_ms``），
    让 service 的落库回调保持旧 NodeResult 形状的读取方式。"""

    __slots__ = ("node_id", "status", "output", "error", "decision", "duration_ms")

    def __init__(self, res: dict) -> None:
        self.node_id = res.get("node_id")
        self.status = res.get("status")
        self.output = res.get("output")
        # ok 节点的 error 统一是 ""（引擎 dict 给 None）。
        self.error = res.get("error") or ""
        self.decision = res.get("decision") or ""
        self.duration_ms = int(res.get("duration_ms") or 0)


def _graph_status(terminal: dict) -> str:
    """把 LangGraph 终态的 ``nodes`` 映射成 run 级 status（ok / partial / failed）。"""
    nodes = terminal.get("nodes") or {}
    statuses = {
        (v.get("status") if isinstance(v, dict) else None)
        for v in nodes.values()
    }
    statuses.discard(None)
    if not nodes:
        return "ok"
    if statuses <= {"ok"}:
        overall = "ok"
    elif statuses and statuses <= {"failed", "skipped"}:
        overall = "failed"
    else:
        overall = "partial"
    # recursion_limit 触顶：有部分结果但未干净完成 —— 退成 partial，不当 ok。
    if terminal.get("__recursion_limited__") and overall == "ok":
        overall = "partial"
    return overall


def _aggregate_iterate_nodes(per_pass: list[dict]) -> dict:
    """iterate 各遍的 ``nodes`` 合并成「体内节点输出 = 数组」形态。

    每个节点：``output`` = 各遍输出的**列表**（按元素顺序）；``status`` = 全 ok →
    ok，全 failed → failed，全 skipped → skipped，其余 → partial；``error`` 取
    第一条非空；``decision`` 注明遍历口径；``duration_ms`` 求和。
    """
    by_id: dict[str, list[dict]] = {}
    for nodes in per_pass:
        for nid, rec in (nodes or {}).items():
            by_id.setdefault(nid, []).append(rec if isinstance(rec, dict) else {})
    out: dict[str, dict] = {}
    for nid, recs in by_id.items():
        statuses = [str(r.get("status") or "skipped") for r in recs]
        if all(s == "ok" for s in statuses):
            status = "ok"
        elif all(s == "failed" for s in statuses):
            status = "failed"
        elif all(s == "skipped" for s in statuses):
            status = "skipped"
        else:
            status = "partial"
        error = next((str(r.get("error") or "") for r in recs if r.get("error")), "")
        out[nid] = {
            "status": status,
            "output": [r.get("output") for r in recs],
            "error": error or None,
            "decision": f"iterate ×{len(recs)}",
            "duration_ms": sum(int(r.get("duration_ms") or 0) for r in recs),
        }
    return out


async def _run_graph_engine(
    definition: dict,
    *,
    run_id: int,
    args: dict,
    inputs: dict,
    executors,
    on_node_done,
    vars: dict | None = None,
    prepare_items: list | None = None,
    prepare_as: str = "item",
    recursion_limit: int = 40,
) -> dict:
    """跑一张定义的 LangGraph 形态，返回旧 service 期望的形状：
    ``{status, nodes, context, error}``（``_fire_terminal`` / ``_first_failure``
    直接复用）。

    * on_node_done 适配：引擎回调传 dict，service 回调读属性 —— 包成
      :class:`_NodeResultAdapter`。

    iterate 模式（``prepare_items`` 给了即启用）：**一次 run 内**把整图对每个
    元素各跑一遍——每遍独立 checkpoint 线程（``<run_id>:<i>``，环外幂等闸不会把
    第二遍当「已跑过」跳掉），``$<as>`` 绑当前元素；跑完把每个体内节点的输出按
    元素序收成**数组**（旧 foreach 的 ``$bodynode``→列表语义），终态一次性上报。
    prepare 是 definition 顶层段而非图内节点，所以「下游」= 整张图。
    """
    callback = None
    if on_node_done is not None:
        async def callback(res: dict) -> None:
            await on_node_done(_NodeResultAdapter(res))

    if prepare_items is not None:
        per_pass_nodes: list[dict] = []
        any_limited = False
        for i, element in enumerate(prepare_items):
            terminal = await run_definition(
                definition,
                run_id=run_id,
                args=args,
                inputs=inputs,
                vars={**(vars or {}), prepare_as: element},
                executors=executors,
                recursion_limit=recursion_limit,
                on_node_done=None,  # 各遍不落库；聚合后统一上报
                thread_id=f"{run_id}:{i}",
            )
            if is_waiting_result(terminal):
                # iterate 每遍的 checkpoint 线程是 ``<run_id>:<i>``，而 resume_run
                # 固定 ``thread_id=str(run_id)``——跨线程续跑会冷启动整图重跑，
                # 子任务等副作用重复创建。iterate 中断一律判 failed，明确不支持。
                interrupted_node = (terminal.get("wait_payload") or {}).get("node_id") \
                    if isinstance(terminal.get("wait_payload"), dict) else ""
                err = (
                    "iterate 循环中的中断暂不支持续跑"
                    + (f"（第 {i + 1} 遍、节点 {interrupted_node}）" if interrupted_node else f"（第 {i + 1} 遍）")
                )
                logger.warning("[graph-workflow] run {} {}", run_id, err)
                return {
                    "status": "failed",
                    "nodes": _aggregate_iterate_nodes(per_pass_nodes),
                    "context": {"inputs": inputs, "args": args},
                    "error": err,
                }
            per_pass_nodes.append(terminal.get("nodes") or {})
            if terminal.get("__recursion_limited__"):
                any_limited = True
        nodes = _aggregate_iterate_nodes(per_pass_nodes)
        if on_node_done is not None:
            for nid, rec in nodes.items():
                await callback({"node_id": nid, **rec})
        err = next((str(r.get("error") or "") for r in nodes.values() if r.get("error")), "")
        statuses = {r.get("status") for r in nodes.values()} or {"ok"}
        if statuses <= {"ok"}:
            status = "ok"
        elif statuses and statuses <= {"failed", "skipped"}:
            status = "failed"
        else:
            status = "partial"
        # 某一遍触了 recursion_limit：同单图口径，有部分结果但未干净完成 → partial。
        if any_limited and status == "ok":
            status = "partial"
        return {
            "status": status,
            "nodes": nodes,
            "context": {"inputs": inputs, "args": args},
            "error": err,
        }

    terminal = await run_definition(
        definition,
        run_id=run_id,
        args=args,
        inputs=inputs,
        vars=vars,
        executors=executors,
        recursion_limit=recursion_limit,
        on_node_done=callback,
    )
    # 唤醒点直通：_invoke 已把 interrupt 编成 status='waiting' + 载荷。不能再过
    # _graph_status——那会按「节点状态」把 waiting 误映射成 ok/failed，park 语义
    # 就丢了。
    if is_waiting_result(terminal):
        return {
            "status": "waiting",
            "nodes": terminal.get("nodes") or {},
            "context": {"inputs": inputs, "args": args},
            "error": "",
            "wait_payload": terminal.get("wait_payload"),
        }
    nodes = terminal.get("nodes") or {}
    err = ""
    for v in nodes.values():
        if isinstance(v, dict) and v.get("status") == "failed":
            err = str(v.get("error") or "")
            break
    return {
        "status": _graph_status(terminal),
        "nodes": nodes,
        "context": {"inputs": inputs, "args": args},
        "error": err,
    }


__all__ = [
    "CompiledWorkflow",
    "compile_definition",
    "run_definition",
    "resume_run",
    "has_checkpoint",
    "NODE_KINDS",
    "_NodeResultAdapter",
    "_graph_status",
    "_run_graph_engine",
]