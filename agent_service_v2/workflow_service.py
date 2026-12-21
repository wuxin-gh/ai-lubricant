"""Workflow service: glue between the engine (agent/graph_workflow.py),
persistence (agent/workflow_store.py), and the step executors
(agent/workflow_exec.py).

One public entry point, :func:`start_and_run`:

1. resolve the def (versioned), validate it (again — defense in depth),
2. resolve the declared ``inputs`` (custom values overridable per-run via
   ``args``; ``account_list`` → the credential account list matching a URL —
   metadata only, never passwords; ``multiple=true`` fans the whole graph out
   into one run per account),
3. **enqueue** a ``workflow_runs`` row (``status='queued'``) carrying the whole
   execution context in its ``dispatch`` column,
4. a worker (:func:`run_worker_loop` — embedded in the main process, or a
   standalone ``python -m agent.workflow_worker``) claims it
   (``FOR UPDATE SKIP LOCKED``), marks it running, runs the graph (LangGraph),
   persisting each node's result (+ the variable snapshot) as it finishes, then
   marks the run terminal.

There is a single engine now — the LangGraph runtime. The retired in-house DAG
engine and its ``foreach`` node are gone; data iteration is the outer fan-out
(one run per account / input element), which is why this layer, not the graph,
owns "run the whole graph N times".

**Why a queue instead of one asyncio task per run.** A task-per-run design ties
every run's lifetime to the enqueuing process: a restart orphans it, and there
is no concurrency ceiling or crash recovery. The queue makes runs durable rows,
gives a single concurrency gate per worker, lets any process take over after a
crash (heartbeat reaper), and decouples "who asked" from "who runs".
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
from contextlib import suppress
from typing import Any, Optional

from loguru import logger

from agent_service_v2 import workflow_store
from agent_service_v2 import graph_workflow
from agent_service_v2.workflow_schema import (
    WorkflowContext,
    WorkflowDefError,
    node_params,
    validate_def,
    validate_inputs,
)

# run_id → running asyncio.Task (kept strongly referenced until done).
_TASKS: dict[int, asyncio.Task] = {}

# 数据准备扇出的硬上限：一次 prepare 最多铺出这么多条独立 run。超了直接拒并给
# 明确错误——宁可让用户改取数逻辑，也不让一个失控的 prepare 数组把整张图的
# N 份 run 灌满调度器（每条 run 都是一个后台 asyncio.Task + checkpoint 线程）。
MAX_PREPARE_FANOUT_ROWS = 1000


def _loads(value: Any) -> Any:
    """asyncpg returns JSONB as str unless a codec is installed — accept both."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


async def _build_executors(def_row: dict, caller: str | None):
    """Wire WorkflowStepExecutors for one run.

    A workflow is agent-independent: the executors resolve from the run's owner
    identity, not from an agent binding. ``owner`` = the def's user_id (None =
    admin). Every run gets its own workspace dir (data/workflows/<run>/) so
    code_run/file_write land outside any agent's tree.
    """
    from agent_service_v2.workflow_exec import WorkflowStepExecutors

    owner = def_row.get("user_id")
    return WorkflowStepExecutors(
        owner=str(owner) if owner else None,
        workspace_root=f"data/workflows/{def_row.get('id')}",
    )


async def _resolve_accounts(owner: str | None, url: str) -> list[dict]:
    """Credential account list for a site URL — metadata only, never passwords.

    Site-domain match against ``browser_passwords`` (owner-scoped). This is the
    single resolution path for ``account_list`` triggers.
    """
    from db import PostgresClient
    from urllib.parse import urlparse

    host = urlparse(url or "").hostname or ""
    if not owner or not host or PostgresClient.pool is None:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, domain, username, url FROM browser_passwords "
            "WHERE owner_user_id=$1 AND domain = $2 ORDER BY updated_at DESC",
            str(owner), host,
        )
    return [{"id": int(r["id"]), "domain": r["domain"],
             "username": r["username"], "url": r["url"] or ""} for r in rows]


async def _resolve_accounts_for(owner: str | None, url: str) -> list[dict]:
    """账号列表解析（唯一入口，供 _resolve_inputs 与扇出路径共用）。"""
    return await _resolve_accounts(owner, url)


def _account_site_url(declared_spec: dict, params: dict) -> str:
    """账号入参的站点 url：优先入参声明（site_url），回落启动方式（旧 account_list）。"""
    return str(declared_spec.get("site_url") or params.get("url") or "").strip()


async def _resolve_inputs(definition: dict, trigger: dict | None, owner: str | None,
                          caller: str | None, args: dict, single_account: dict | None = None,
                          accounts_override: list | None = None,
                          prepare_item: Any = None, prepare_as: str = "item") -> dict:
    """Build the run's ``$input.*`` scope from the launch method's params.

    Iteration lives **outside the graph** (the outer fan-out: one run per
    account), not in a ``foreach`` node. The launch method only seeds static
    values:

    - no trigger (manual / implicit agent) → declared inputs seeded from
      ``args`` key by key, so the run panel's typed form still populates
      ``$input.*`` even without a launch method selected;
    - a trigger with ``params.value`` (custom/agent) → that object as the
      base, overridden key by key by explicit ``args``;
    - a trigger with ``params.source=account_list`` (+ ``url``/``multiple``) →
      the account list resolved into every ``account``-typed input
      (``multiple=true`` fans out into N independent runs, one per account —
      each run's value = a single username; ``multiple=false`` supplies the
      whole username list once). Legacy ``accounts`` shapes are kept for
      backward compatibility with saved graphs.

    Engine-supplied account values are exempt from type coercion (they are
    already the right shape); everything the caller supplies is coerced.

    ``prepare_item`` is the data-preparation fanout element for the current run
    (mode=fanout): injected under ``prepare_as`` (default ``item``) and
    **skips coercion** (a dict element can't be coerced as a declared scalar).
    The graph state's ``vars`` channel (see ``graph_workflow``) carries it as
    ``$<as>.<field>``.
    """
    from agent_service_v2.workflow_schema import (
        validate_triggers, validate_inputs, coerce_inputs, apply_input_defaults,
    )

    resolved: dict[str, Any] = {}
    declared = validate_inputs(definition)
    trigger_id = trigger.get("id") if trigger else None
    spec = next((t for t in validate_triggers(definition) if t["id"] == trigger_id), None) if trigger_id else None

    # account 类入参的「显式白名单/单账号」（运行弹框）：调用方已解析好，直接用它。
    accounts_override_list = list(accounts_override) if accounts_override is not None else None
    # 只挑了一个（或扇出的当遍）= 单账号语义：username 标量，而不是单元素列表。
    _single = single_account if single_account is not None else (
        accounts_override_list[0] if accounts_override_list is not None and len(accounts_override_list) == 1 else None
    )
    # 引擎自己灌的键（account 类/旧复数 accounts/prepare 注入）：跳过类型矫正——值
    # 已是引擎给的正确形状（扇出单跑的 accounts 是单对象，声明成 array 会被 _coerce_one
    # 误拒；prepare 元素是任意 dict/标量，更不该被标量矫正）。
    engine_supplied: set[str] = set()

    def _finish() -> dict:
        # 扇出/弹框挑账号的当次运行：把当前账号（username 标量）灌进所有未被
        # 显式供值的 account 类声明入参——图里声明 account 就能直接用，
        # 不必为扇出再配一遍供值方式（用户口径：开始的入参是 account）。
        if _single is not None:
            for k, dspec in declared.items():
                if dspec.get("type") == "account" and k not in resolved and k not in args:
                    resolved[k] = str(_single.get("username") or "")
                    engine_supplied.add(k)
        # prepare 元素注入：放 $input.<as>（同时引擎的 vars 通道也带一份供 $<as> 用）。
        if prepare_item is not None and prepare_as and prepare_as not in resolved and prepare_as not in args:
            resolved[prepare_as] = prepare_item
            engine_supplied.add(prepare_as)
        coerced = {k: v for k, v in resolved.items() if k not in engine_supplied}
        out = coerce_inputs(definition, coerced)
        out.update({k: v for k, v in resolved.items() if k in engine_supplied})
        return apply_input_defaults(definition, out)

    if spec is None:
        # 未选启动方式（手动/Agent 隐式启动）：声明入参直接由 args 按键填充，
        # 这样运行面板按入参表填的值会落到 $input.*（而不只停在 $args）。
        for k in declared:
            if k in args:
                resolved[k] = args[k]
        # account 类：args 没带且声明了 site_url 时按 all 解析兜底（定时扇出的
        # 单跑形态由 single_account 给，走不到这里）。
        for k, dspec in declared.items():
            if k in resolved or dspec.get("type") != "account":
                continue
            if accounts_override_list is not None:
                resolved[k] = _account_value_for(accounts_override_list, single=_single)
                engine_supplied.add(k)
            elif dspec.get("site_url"):
                accounts = await _resolve_accounts(owner, dspec["site_url"])
                if accounts:
                    resolved[k] = _account_value_for(accounts, single=single_account)
                    engine_supplied.add(k)
        return _finish()

    params = spec.get("params") or {}

    source = params.get("source") or "custom"
    if source in ("custom", "agent"):
        # custom 与 agent 运行时同构（value 打底、args 逐键覆盖）；区别是语义——
        # agent 来源时 args 来自启动方 Agent，value 只是定时触发的兜底。
        value = params.get("value") or {}
        if isinstance(value, dict):
            resolved.update(value)
        for k in declared:
            if k in args:
                resolved[k] = args[k]
        return _finish()

    # ── account_list 形状 ──────────────────────────────────────────────────
    # 站点优先取声明侧 site_url，回落 trigger 的 url（旧定义 url 在 trigger 上）。
    # account_list 按**声明的键名**灌值：声明成 ``accounts``（array）→ 原始账号
    # 对象/对象数组（历史 fixture 依赖）；声明成 ``account`` 类型 → username
    # 形态。两者都由 mode 决定单跑 vs 整体。
    def _site(dspec: dict) -> str:
        return str(dspec.get("site_url") or params.get("url") or "").strip()

    for k, dspec in declared.items():
        if k in args:
            resolved[k] = args[k]
        vtype = dspec.get("type")
        if vtype == "account":
            if accounts_override_list is not None:
                resolved[k] = _account_value_for(accounts_override_list, single=_single)
            elif params.get("multiple"):
                accounts = await _resolve_accounts(owner, _site(dspec))
                resolved[k] = _account_value_for(accounts, single=single_account)
            else:
                accounts = await _resolve_accounts(owner, _site(dspec))
                resolved[k] = _account_value_for(accounts)
            engine_supplied.add(k)
        elif k == "accounts":
            # 引擎固定的复数键（旧 fixture 的写法）：值就是解析出的账号本身。
            if accounts_override_list is not None:
                resolved[k] = (accounts_override_list[0] if _single is not None
                               else accounts_override_list)
            else:
                accounts = await _resolve_accounts(owner, _site(dspec))
                resolved[k] = (single_account if single_account is not None else accounts)
            engine_supplied.add(k)
    # account_list 的隐式契约：即便没声明 accounts，引擎也发一个 $input.accounts
    # （历史图有直接引用它的）。
    if "accounts" not in resolved:
        if accounts_override_list is not None:
            resolved["accounts"] = (accounts_override_list[0] if _single is not None
                                    else accounts_override_list)
        else:
            accounts = await _resolve_accounts(owner, params.get("url") or "")
            resolved["accounts"] = (single_account if single_account is not None else accounts)
        engine_supplied.add("accounts")
    return _finish()


def _account_value_for(
    accounts: list, *, single: dict | None = None,
) -> Any:
    """把解析出的账号列表转成 account 类入参的值（username 形态）。

    - ``single``（扇出的当遍/调用方只挑了一个）→ 那个 username（标量）；
    - 其余（整体一次）→ 全部 username 列表。
    列表解析为空 → 返回 None（当作「没给值」，让 default/required 校验接手，
    不假装有一个空选择）。
    """
    names = [str(a.get("username") or "") for a in accounts if isinstance(a, dict) and a.get("username")]
    if single is not None:
        return str(single.get("username") or "")
    return names if names else None


def _normalize_prepare_output(kind: str, out: Any) -> list:
    """把 prepare.source 的产出收成「可遍历数组」。

    规则（明确报错，不静默兜底）：

    - ``list`` → 原样（空数组 = 没有可遍历的数据，抛错）；
    - ``http`` 步的响应是 ``{status, body, ...}`` 信封 → ``body`` 能解成 JSON 数组就取它；
    - 标量（str/int/float/bool）→ 当单元素数组；
    - 其余形态（dict/None）→ 抛错，提示「source 必须产出数组」。
    """
    if isinstance(out, list):
        if not out:
            raise WorkflowDefError("prepare.source 产出了空数组：没有可遍历的数据")
        return out
    if kind == "http" and isinstance(out, dict):
        body = out.get("body")
        if isinstance(body, str):
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            if isinstance(parsed, list) and parsed:
                return parsed
            if isinstance(parsed, dict):
                # 常见信封 {data: [...]} / {items: [...]}：只在**恰好一个**数组值时取，避免猜。
                arrays = [v for v in parsed.values() if isinstance(v, list) and v]
                if len(arrays) == 1:
                    return arrays[0]
        raise WorkflowDefError(
            "prepare.source kind=http 的响应体不是一个 JSON 数组（body 需直接是数组，"
            "或对象里恰好一个数组字段）"
        )
    if isinstance(out, (str, int, float, bool)):
        return [out]
    raise WorkflowDefError(
        f"prepare.source 必须产出数组（list），实际是 {type(out).__name__}；"
        f"{'python 步骤请给 result 赋一个列表' if kind == 'code_run' else '请检查取数步骤的返回形态'}"
    )


async def _run_prepare(def_row: dict, defn: dict, owner: str | None, caller: str | None,
                       args: dict, *, executors: Any = None,
                       inputs: dict | None = None) -> list:
    """跑一次 ``prepare.source`` 取数步骤，返回要遍历的数据数组。

    fanout（service 扇出前跑一次）与 iterate（在 ``_execute`` 里跑一次，传入
    已建好的 ``executors`` / ``inputs``）共用这一条取数路径。与图内节点同一套
    执行器（``WorkflowStepExecutors``）：``code_run`` / ``http`` / ``run_mcp``
    直接复用节点执行器（源对象当作一个匿名节点），``account_list`` 复用触发器
    那条账号解析路径（只回元数据，永不含密码）。

    抛 :class:`WorkflowDefError`：产出不是数组、是空数组、或 kind 不可执行。
    """
    prepare = defn.get("prepare") or {}
    source = prepare.get("source") or {}
    kind = str(source.get("kind") or "").strip().lower()
    if not kind:
        raise WorkflowDefError("prepare.source.kind is required")

    if kind == "account_list":
        accounts = await _resolve_accounts(owner, str(source.get("url") or ""))
        if not accounts:
            raise WorkflowDefError("prepare.source kind=account_list 未解析到任何账号（站点 url 无匹配账号）")
        return accounts

    method = graph_workflow._EXECUTOR_METHODS.get(kind)
    if method is None:
        raise WorkflowDefError(f"prepare.source.kind {kind!r} 不可执行")

    ex = executors if executors is not None else await _build_executors(def_row, caller)
    node = {"id": "__prepare__", "name": "数据准备", **source}
    resolved_inputs = inputs if inputs is not None else await _resolve_inputs(defn, None, owner, caller, args)
    ctx = WorkflowContext(inputs=resolved_inputs, args=args, nodes={})
    try:
        out = await getattr(ex, method)(node, ctx, node_params(node))
    except WorkflowDefError:
        raise
    except Exception as exc:  # noqa: BLE001 - 取数失败是明确的准备阶段错误
        raise WorkflowDefError(f"prepare.source 执行失败：{type(exc).__name__}: {exc}") from exc
    return _normalize_prepare_output(kind, out)


async def start_and_run(
    def_id: int,
    *,
    args: dict[str, Any],
    version: Optional[int] = None,
    trigger: str = "manual",
    caller: str | None = None,
    cron: str = "",
    trigger_id: str | None = None,
) -> int:
    """Validate, record, and launch a workflow run. Returns the (first) run_id.

    ``trigger_id`` names one of the def's declared launch methods (cron); its
    ``params`` resolve into ``$input.*`` — and an ``account_list`` trigger with
    ``multiple=true`` fans the **whole graph out** into one run per account
    (each run's account input = a single username). The return is the first
    run's id; :func:`start_and_run_multi` reports all of them.
    """
    run_ids = await start_and_run_multi(
        def_id, args=args, version=version, trigger=trigger,
        caller=caller, cron=cron, trigger_id=trigger_id,
    )
    return run_ids[0] if run_ids else 0


async def start_and_run_multi(
    def_id: int,
    *,
    args: dict[str, Any],
    version: Optional[int] = None,
    trigger: str = "manual",
    caller: str | None = None,
    cron: str = "",
    trigger_id: str | None = None,
    single_account_only: bool = False,
    pick_accounts: Optional[list[str]] = None,
) -> list[int]:
    """:func:`start_and_run` but returns **every** launched run id (fan-out aware).

    ``single_account_only``（运行弹框「只跑一个账号测试」用）：account_list 扇出
    路径只跑**第一个**账号——$input.<account> = 单个 username，与逐账号扇出单跑的
    格式完全一致（测的就是定时实际会喂的形状）。

    ``pick_accounts``（运行弹框「选具体账号」用）：按 username 白名单过滤解析出的
    账号列表——扇出只跑选中的这几个（一个选中项 = 一条运行），整体一次则
    account 入参 = 选中账号的数组。与 ``single_account_only`` 同时给时先取
    白名单再截首个。"""
    def_row = await workflow_store.get_def(def_id, version=version)
    if def_row is None:
        raise ValueError(f"workflow {def_id} (version={version}) not found")
    definition = _loads(def_row.get("definition"))
    validate_def(definition)

    if not isinstance(args, dict):
        raise ValueError("args must be an object")

    # 归属校验：非 owner 的 caller 走不到这里（API 层已校验），这里防御性再拦一次。
    owner = def_row.get("user_id")
    if owner is not None and caller is not None and str(owner) != str(caller):
        raise ValueError("workflow belongs to another user")
    owner_str = str(owner) if owner else (str(caller) if caller else None)

    # 解析选中的启动方式（只有 cron 是声明式的）。
    spec = None
    if trigger_id:
        from agent_service_v2.workflow_schema import validate_triggers

        spec = next((t for t in validate_triggers(definition or {}) if t["id"] == trigger_id), None)
        if spec is None:
            raise ValueError(f"workflow {def_id} has no launch method {trigger_id!r}")
        if not spec["enabled"]:
            raise ValueError(f"启动方式 {trigger_id!r} 已停用")
        if not cron:
            cron = spec.get("cron") or ""

    params = (spec or {}).get("params") or {}
    want = {str(u).strip() for u in (pick_accounts or []) if str(u).strip()}
    declared = validate_inputs(definition)

    # ── 数据准备（prepare）扇出：先跑 source 得数组，每元素一次独立 run ──────
    # 泛化 account_list 扇出：source 可以是 code_run/http/run_mcp（产出数组）
    # 或 account_list（账号列表）。mode=fanout 在这里拆成 N 条 run（每条独立
    # run_id/thread_id/checkpoint）；mode=iterate 落到底部单次 _start_single，
    # 由 _execute 在**一次 run 内**按元素串跑整图。
    prepare = definition.get("prepare") or {}
    if prepare.get("mode") == "fanout":
        prepare_as = str(prepare.get("as") or "item")
        data_array = await _run_prepare(def_row, definition, owner_str, caller, args)
        if len(data_array) > MAX_PREPARE_FANOUT_ROWS:
            raise WorkflowDefError(
                f"prepare 扇出 {len(data_array)} 条超出上限 {MAX_PREPARE_FANOUT_ROWS}——"
                "请在 source 里先收敛数据量，或改用 iterate（一次 run 内遍历）"
            )
        if want:
            # 账号白名单（运行弹框「选具体账号」）：只对带 username 的 dict 元素生效。
            named = [it for it in data_array if isinstance(it, dict) and str(it.get("username") or "") in want]
            if not named:
                raise ValueError("所选账号不在数据准备产出的列表里（可能已被删除）")
            data_array = named
        if single_account_only:
            # 「只跑一条测试」：取第一个元素，格式与扇出单跑一致。
            data_array = data_array[:1]
        run_ids: list[int] = []
        for item in data_array:
            rid = await _start_single(
                def_row, definition, args, trigger=trigger, caller=caller, cron=cron,
                trigger_id=trigger_id, single_account=None, accounts_override=None,
                prepare_item=item, prepare_as=prepare_as,
            )
            run_ids.append(rid)
        return run_ids

    # 既有 account_list 扇出（无 prepare 段时的老路径，行为零变化）。
    fanout = params.get("source") == "account_list" and params.get("multiple")

    if fanout:
        fanout_site = ""
        for dspec in declared.values():
            if dspec.get("type") == "account" and dspec.get("site_url"):
                fanout_site = dspec["site_url"]
                break
        accounts = await _resolve_accounts(owner_str, fanout_site or params.get("url") or "")
        if not accounts:
            raise ValueError("密钥账号列表未解析到任何账号（站点 url 无匹配账号）")
        if want:
            # 弹框选了具体账号：只跑这些（白名单顺序按账号列表原序）。
            accounts = [a for a in accounts if str(a.get("username") or "") in want]
            if not accounts:
                raise ValueError("所选账号不在该站点的账号列表里（可能已被删除）")
        # 「只跑一个账号测试」：拿第一个，格式与扇出单跑一致（单 username）。
        if single_account_only:
            accounts = accounts[:1]
        run_ids: list[int] = []
        for account in accounts:
            rid = await _start_single(
                def_row, definition, args, trigger=trigger, caller=caller, cron=cron,
                trigger_id=trigger_id, single_account=account,
            )
            run_ids.append(rid)
        return run_ids
    # 运行弹框指定了账号白名单 / 「只跑一个」但非扇出：整体一次，只灌选中数组。
    if want or single_account_only:
        site = ""
        for dspec in declared.values():
            if dspec.get("type") == "account":
                site = _account_site_url(dspec, params)
                break
        accounts = await _resolve_accounts(owner_str, site or params.get("url") or "")
        if not accounts:
            raise ValueError("密钥账号列表未解析到任何账号（站点 url 无匹配账号）")
        if want:
            accounts = [a for a in accounts if str(a.get("username") or "") in want]
            if not accounts:
                raise ValueError("所选账号不在该站点的账号列表里（可能已被删除）")
        if single_account_only:
            accounts = accounts[:1]
        return [await _start_single(
            def_row, definition, args, trigger=trigger, caller=caller, cron=cron,
            trigger_id=trigger_id, single_account=None, accounts_override=accounts,
        )]

    return [await _start_single(
        def_row, definition, args, trigger=trigger, caller=caller, cron=cron,
        trigger_id=trigger_id, single_account=None,
    )]


def requires_main_runtime(definition: dict) -> bool:
    """这个 def 是否只能由主进程（内嵌 worker，runtime_target='main'）执行。

    判定依据（worker 进程补不了的运行时单例）：

    - ``run_session``：GenericAgent → GatewayLLMBridge → ``import main`` →
      ``dispatch_entry`` 读 ``ModelClientPool.get_model_routes``——该内存路由只在
      主进程 lifespan 的 add_accounts/initialize 填充，独立 worker 里即使 import
      main 成功也是空池 → 404 模型不存在。**补不齐，只能路由回主进程。**
    - ``run_mcp``：MCP registry（mcp_runtime/registry._plugins 内存单例）。worker
      bootstrap 补 restore_active_plugins 能恢复非浏览器服务，但 cdp-bridge 类
      浏览器插件的 Chrome 扩展 WS 连接挂在主进程上——保守起见整节点路由 main。
    - ``web`` 浏览器分支：与 run_mcp 同根因（_browser_entry 走 MCP registry +
      扩展连接）。纯 read_page 无 tab 走 aiohttp 直连（workflow_exec._http_scan），
      不需要 MCP，不打 target。
    """
    for node in (definition.get("nodes") or []):
        if not isinstance(node, dict):
            continue
        node_kind = str(node.get("kind") or node.get("type") or "").strip().lower()
        if node_kind in ("run_session", "run_mcp"):
            return True
        if node_kind == "web":
            params = node.get("params") if isinstance(node.get("params"), dict) else {}
            operation = str(params.get("operation") or "read_page").strip().lower()
            has_tab = bool(str(params.get("tab") or "").strip())
            # read_page/scan 无 tab = 纯 HTTP 直连（_http_scan），worker 能跑；
            # 其余操作（或带了 tab）都走浏览器 MCP → 主进程。
            if not (operation in ("read_page", "scan") and not has_tab):
                return True
    return False


async def _start_single(
    def_row: dict, definition: dict, args: dict[str, Any], *,
    trigger: str, caller: str | None, cron: str,
    trigger_id: str | None, single_account: dict | None,
    accounts_override: list | None = None,
    prepare_item: Any = None,
    prepare_as: str = 'item',
) -> int:
    """Enqueue one ``workflow_runs`` row (``status='queued'``) and return its id.

    方案 B：主进程**只入队**，不跑图。真正执行这条 run 的是声明到它的工作进程
    （``agent.workflow_worker``）或主进程内嵌的调度器。所有执行上下文（caller /
    trigger_id / 扇出账号 / prepare 元素）写进 ``dispatch`` JSONB——旧实现这些只在
    内存里传给 asyncio task，跨进程根本拿不到，这里落库才算解耦。

    def 含主进程专属节点（run_session / run_mcp / web 浏览器分支）→ 打
    ``runtime_target='main'``：独立 worker（无 ModelClientPool / 扩展连接）不声明
    这类行，由内嵌 worker（target_runtime='main'）消费。
    """
    dispatch = {
        "caller": caller,
        "trigger": trigger,
        "cron": cron,
        "trigger_id": trigger_id,
        "single_account": single_account,
        "accounts_override": accounts_override,
        "prepare_item": prepare_item,
        "prepare_as": prepare_as,
    }
    runtime_target = "main" if requires_main_runtime(definition) else None
    return await workflow_store.enqueue_run(
        def_row["id"], int(def_row["version"]), trigger, args, dispatch,
        runtime_target=runtime_target,
    )


def _dispatch_from_run_row(row: dict) -> dict[str, Any]:
    """把 ``workflow_runs.dispatch`` JSONB 还原成 :func:`_execute` 的调用 kwargs。

    入队时写进去的键一一对应；缺键用与 ``_execute`` 默认值一致的安全缺省，使
    老数据（dispatch 为空对象）也能跑（caller=None = 管理员身份）。
    """
    d = row.get("dispatch") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            d = {}
    return {
        "trigger": str(d.get("trigger") or row.get("trigger") or "manual"),
        "caller": d.get("caller"),
        "cron": str(d.get("cron") or ""),
        "trigger_id": d.get("trigger_id"),
        "single_account": d.get("single_account") if isinstance(d.get("single_account"), dict) else None,
        "accounts_override": d.get("accounts_override") if isinstance(d.get("accounts_override"), list) else None,
        "prepare_item": d.get("prepare_item"),
        "prepare_as": str(d.get("prepare_as") or "item"),
    }


async def execute_run_from_row(run_row: dict, *, worker_id: str | None = None) -> bool:
    """执行一条已声明的 run（工作进程 ``claim_next_run`` 后调；也供主进程内嵌调度器用）。

    两条路径，由 ``dispatch.resume_value`` 是否存在区分：

    - **首跑**（无 resume_value）：``_execute`` 从头跑整图（终态/waiting 由它落库）。
    - **唤醒续跑**（有 resume_value，由 ``enqueue_resume`` 写进 dispatch）：
      ``resume_workflow_run(has_resume_value=True)`` 从检查点续，用
      ``Command(resume=…)`` 把载荷喂回 ``interrupt()``。

    ``worker_id`` 非空时先 ``dispatched → running`` 打点、并把 task 挂进 ``_TASKS``
    （同进程 ``cancel_run`` 据此打断；跨进程取消走 cancel_requested 信号）。返回
    True=跑了，False=跳过（def 已删除 / 状态已被回收）。
    """
    run_id = int(run_row["id"])
    def_id = int(run_row["def_id"])
    dispatch = run_row.get("dispatch")
    if isinstance(dispatch, str):
        try:
            dispatch = json.loads(dispatch)
        except ValueError:
            dispatch = {}
    is_resume = isinstance(dispatch, dict) and "resume_value" in dispatch

    def_row = await workflow_store.get_def(def_id)
    if def_row is None:
        await workflow_store.finish_run(run_id, "failed", error="workflow definition not found")
        return False
    if worker_id is not None:
        if not await workflow_store.mark_run_running(run_id, worker_id):
            logger.info("[workflow] run %s no longer claimable (reaped/terminal), skip", run_id)
            return False

    if is_resume:
        # 唤醒续跑：从检查点继续，喂回中断值。park/终态由 resume_workflow_run 落。
        task = asyncio.create_task(
            resume_workflow_run(
                def_id, run_id, finish=True,
                resume_value=dispatch["resume_value"], has_resume_value=True,
            ),
            name=f"workflow-resume-claim-{run_id}",
        )
    else:
        definition = _loads(def_row.get("definition"))
        args = _loads(run_row.get("args")) or {}
        kwargs = _dispatch_from_run_row(run_row)
        task = asyncio.create_task(
            _execute(def_row, definition, run_id, args, **kwargs),
            name=f"workflow-exec-{run_id}",
        )
    # 挂进 _TASKS（与 schedule_resume 同一注册表）：同进程 cancel_run 据此打断；
    # 跨进程取消走 cancel_requested 信号（心跳轮询），见 workflow_worker。
    _TASKS[run_id] = task
    task.add_done_callback(lambda _t, rid=run_id: _TASKS.pop(rid, None))
    try:
        await task
    except asyncio.CancelledError:
        # 取消（cancel_run 打断 / 工作进程停机）：_execute 已把 run 置成 cancelled
        # 终态，这里吞掉不让它杀死调用方的循环/停机 gather。
        pass
    return True


async def _execute(
    def_row: dict,
    definition: dict,
    run_id: int,
    args: dict[str, Any],
    *,
    trigger: str,
    caller: str | None,
    cron: str,
    trigger_id: str | None = None,
    single_account: dict | None = None,
    accounts_override: list | None = None,
    prepare_item: Any = None,
    prepare_as: str = 'item',
) -> None:
    """Run the graph, record everything, then fire the 结束/失败 终态钩子."""
    owner = def_row.get("user_id")
    owner_str = str(owner) if owner else (str(caller) if caller else None)
    executors = await _build_executors(def_row, caller)
    inputs = await _resolve_inputs(definition, {"id": trigger_id} if trigger_id else None,
                                   owner_str, caller, args, single_account=single_account,
                                   accounts_override=accounts_override,
                                   prepare_item=prepare_item, prepare_as=prepare_as)

    # Build vars for the graph state (prepare element bound to $<as>).
    # 名字别叫 vars——这函数里不碰内置 vars()，但遮蔽内置始终是坑。
    run_vars: dict[str, Any] = {}
    if prepare_item is not None and prepare_as:
        run_vars[prepare_as] = prepare_item

    seen: dict[str, dict] = {}

    async def on_node_done(res) -> None:
        # 渐进落库：每节点完成就把 {status,output} 记进本地快照，随节点一起
        # 写进 run 的 context 列（与旧引擎的渐进快照同一行为——崩溃最多丢在跑
        # 的那个节点）。
        seen[res.node_id] = {"status": res.status, "output": res.output}
        payload = {
            "status": res.status,
            "output": res.output,
            "error": res.error,
            "decision": res.decision,
            "duration_ms": res.duration_ms,
            "_context": {"inputs": inputs, "args": args, "nodes": dict(seen)},
        }
        try:
            await workflow_store.record_node(run_id, res.node_id, payload)
        except Exception:  # noqa: BLE001 - persistence must not kill the run
            logger.warning("[workflow] record_node failed run=%s node=%s",
                           run_id, res.node_id, exc_info=True)

    result: dict[str, Any]
    try:
        prepare = definition.get("prepare") or {}
        prepare_items: list | None = None
        iterate_as = str(prepare.get("as") or "item")
        if prepare.get("mode") == "iterate":
            # iterate：一次 run 内把整图对每条数据各跑一遍（prepare 是顶层段、
            # 不是图内节点，所以「下游」= 整张图）。数据在这里取一次。
            prepare_items = await _run_prepare(
                def_row, definition, owner_str, caller, args,
                executors=executors, inputs=inputs,
            )
        result = await graph_workflow._run_graph_engine(
            definition,
            run_id=run_id,
            args=args,
            inputs=inputs,
            executors=executors,
            on_node_done=on_node_done,
            vars=run_vars,
            prepare_items=prepare_items,
            prepare_as=iterate_as,
            recursion_limit=40,
        )
        if result.get("status") == "waiting":
            # 唤醒点：图停在 interrupt，检查点已存。落 waiting 态（不终态、不触发
            # 结束/失败钩子——run 还没结束），等工作循环/扫描器续跑。占的并发槽随
            # 本 task 返回自然释放——**长等待不占槽**，这正是唤醒相对轮询的价值。
            wait_spec = result.get("wait_payload")
            await workflow_store.park_run(
                run_id, wait_spec if isinstance(wait_spec, dict) else None,
                reason=str((wait_spec or {}).get("kind") or "wait") if isinstance(wait_spec, dict) else "wait",
            )
            logger.info("[workflow] run %s parked (waiting): %s", run_id, wait_spec)
            return
        await workflow_store.finish_run(run_id, result["status"], error="")
        logger.info("[workflow] run %s finished: %s", run_id, result["status"])
    except asyncio.CancelledError:
        # cancel_run() / shutdown() cancel this task; the CancelledError
        # propagates through graph.ainvoke. Mark the run terminal so it never
        # stays ``running``, then re-raise so asyncio records the task cancelled.
        logger.info("[workflow] run %s cancelled", run_id)
        try:
            await workflow_store.finish_run(run_id, "cancelled", error="cancelled by user")
        except Exception:  # noqa: BLE001 - persistence must not swallow the cancel
            logger.warning("[workflow] finish_run(cancelled) failed run=%s", run_id, exc_info=True)
        raise
    except Exception as exc:  # noqa: BLE001 - engine bug / validation drift
        logger.exception("[workflow] run %s crashed", run_id)
        await workflow_store.finish_run(run_id, "failed", error=f"{type(exc).__name__}: {exc}")
        result = {"status": "failed", "nodes": {}, "error": str(exc)}

    try:
        await _fire_terminal(def_row, definition, run_id, result, owner_str,
                             trigger=str(trigger or ""))
    except Exception:  # noqa: BLE001 — terminal side effects must never fail a finished run
        logger.exception("[workflow] terminal hook failed run=%s", run_id)


async def resume_workflow_run(
    def_id: int, run_id: int, *, finish: bool = True, resume_value: Any = None,
    has_resume_value: bool = False,
) -> dict:
    """从 LangGraph checkpoint 续跑一个 run（同 ``thread_id=run_id``）。

    run_id 就是 thread_id，所以续跑复用**原 run**（不断线、不新建行）。

    ``has_resume_value`` 为真 = **唤醒续跑**：``resume_value`` 用
    ``Command(resume=…)`` 喂回 ``interrupt()`` 调用点（wait_review 的人审批结果 /
    wait_condition 的达成信号）。为假 = 普通续跑（重启恢复，无中断值）。

    ``finish``=True 时把结果写回 ``workflow_runs``：终态 → ``finish_run`` + 触发
    终态钩子；**又停在下一个唤醒点 → ``park_run``**（wait 节点串联时一次唤醒只推进
    到下一个中断，run 继续 waiting，不触发终态钩子）。
    """
    def_row = await workflow_store.get_def(def_id)
    if def_row is None:
        raise ValueError(f"workflow {def_id} not found")
    definition = _loads(def_row.get("definition") or {})
    # iterate run 的检查点在 ``<run_id>:<i>`` 线程，resume 固定 ``str(run_id)``
    # 会冷启动整图重跑（子任务等副作用重复创建）。续跑入口统一拒绝。
    if isinstance(definition, dict) and (definition.get("prepare") or {}).get("mode") == "iterate":
        if finish:
            await workflow_store.finish_run(
                run_id, "failed", error="iterate 循环中的中断暂不支持续跑",
            )
        return {"status": "failed", "nodes": {}, "error": "iterate 循环中的中断暂不支持续跑"}

    owner = def_row.get("user_id")
    owner_str = str(owner) if owner else None
    executors = await _build_executors(def_row, None)

    async def on_node_done(res) -> None:
        payload = {
            "status": res.status,
            "output": res.output,
            "error": res.error,
            "decision": res.decision,
            "duration_ms": res.duration_ms,
            # 不传 _context：原实现写死 {}，每续跑一个节点就把 workflow_runs.context
            # 的全量快照清空。record_node 的「无 context 分支」只合并 nodes，保留
            # 首跑写入的变量快照。
        }
        try:
            await workflow_store.record_node(run_id, res.node_id, payload)
        except Exception:  # noqa: BLE001
            logger.warning("[workflow] record_node failed resume=%s node=%s",
                           run_id, res.node_id, exc_info=True)

    async def _adapted(res: dict) -> None:
        await on_node_done(graph_workflow._NodeResultAdapter(res))

    terminal = await graph_workflow.resume_run(
        definition,
        run_id=run_id,
        executors=executors,
        recursion_limit=40,
        on_node_done=_adapted,
        resume_value=resume_value if has_resume_value else graph_workflow._NO_RESUME,
    )
    nodes = terminal.get("nodes") or {}

    # 又停在唤醒点（wait 节点串联）：续跑不动终态，落回 waiting 等下一次唤醒。
    if graph_workflow.is_waiting_result(terminal):
        wait_spec = terminal.get("wait_payload")
        result = {"status": "waiting", "nodes": nodes, "wait_payload": wait_spec}
        if finish:
            await workflow_store.park_run(
                run_id, wait_spec if isinstance(wait_spec, dict) else None,
                reason=str((wait_spec or {}).get("kind") or "wait") if isinstance(wait_spec, dict) else "wait",
            )
        return result

    status = graph_workflow._graph_status(terminal)
    result = {"status": status, "nodes": nodes}
    if finish:
        try:
            await workflow_store.finish_run(run_id, status, error="")
        except Exception:  # noqa: BLE001
            logger.warning("[workflow] finish_run after resume failed run=%s", run_id, exc_info=True)
        try:
            await _fire_terminal(def_row, definition, run_id, result, owner_str)
        except Exception:  # noqa: BLE001
            logger.exception("[workflow] terminal hook failed on resume run=%s", run_id)
    return result


def schedule_resume(
    def_id: int, run_id: int, *, finish: bool = True,
    resume_value: Any = None, has_resume_value: bool = False,
) -> bool:
    """后台续跑一个 run（同 run_id），不阻塞调用方。

    与 :func:`_start_single` 同样的强引用约定（``_TASKS`` + done_callback），
    重启恢复用它——旧引擎的重跑路径本来就是后台 task，续跑不该把启动流程挂死。
    返回 False = 该 run 已有在跑的 task（幂等，不重复续）。

    ``has_resume_value``/``resume_value``：唤醒载荷透传。原实现固定不传——
    ``dispatch.resume_value`` 里存着的「任务已到态/审批结果」在 reaper/重启恢复
    路径被丢掉，续跑拿不到中断值（wait 节点只能等超时）。调用方从
    ``run_row["dispatch"]["resume_value"]`` 取。
    """
    existing = _TASKS.get(run_id)
    if existing is not None and not existing.done():
        return False
    task = asyncio.create_task(
        resume_workflow_run(
            def_id, run_id, finish=finish,
            resume_value=resume_value, has_resume_value=has_resume_value,
        ),
        name=f"workflow-resume-{run_id}",
    )
    _TASKS[run_id] = task
    task.add_done_callback(lambda _t, rid=run_id: _TASKS.pop(rid, None))
    return True


def _resume_kwargs_from_row(run_row: dict) -> dict:
    """从 run 行的 dispatch 里取续跑载荷（schedule_resume 的 kwargs）。

    ``enqueue_resume`` 把唤醒载荷写进 ``dispatch.resume_value``；reaper/重启
    恢复读它续跑，别把中断值丢掉。
    """
    dispatch = run_row.get("dispatch")
    if isinstance(dispatch, str):
        try:
            dispatch = json.loads(dispatch)
        except ValueError:
            dispatch = {}
    if isinstance(dispatch, dict) and "resume_value" in dispatch:
        return {"resume_value": dispatch["resume_value"], "has_resume_value": True}
    return {}


async def _fire_terminal(
    def_row: dict, definition: dict, run_id: int, result: dict, owner_str: str | None,
    trigger: str = "",
) -> None:
    """End notification / failure retry after a run reaches a terminal state.

    The merged 结束 config decides both: ``notify_when`` (success/failed/always)
    gates the notification, and ``failure.agent_id`` (when set) hands the failure
    context to an agent on a failed run. Everything here is best-effort: a dead
    webhook or a crashed agent must not surface.
    """
    from agent_service_v2.workflow_schema import validate_end_failure

    end, failure = validate_end_failure(definition or {})
    status = result.get("status")
    failed_node, failed_error = _first_failure(result)
    template = end.get("notify_template") or ""
    is_failed = status == "failed"
    is_success = status in ("ok", "partial")  # cancelled/interrupted 不是真正的完成/失败，任何时机都不报

    when = end.get("notify_when") or "always"
    should_notify = bool(
        template
        and (end.get("notify_channels") or [])
        and ((when == "success" and is_success) or (when == "failed" and is_failed) or when == "always")
    )
    if should_notify:
        text = _render_notify(template, def_row, run_id, status, failed_node, failed_error)
        await _dispatch_notify(owner_str, end["notify_channels"], text, run_id,
                               status, failed_node, failed_error,
                               extra_params=end.get("notify_params") or {})

    # 平台级兜底：**定时触发**的 run 失败必须可见。
    # def 自己没配 notify（如 duanyan 续票的 end 为空）时，定时空转 / 引擎崩溃
    # 只能翻 workflow_runs 才知道——duanyan 续票静默失败 6 天、票全过期就是这么发生的
    # （2026-11-02 复盘）。手动运行用户本来就在 UI 前看着结果，不打扰。
    # 扇出（一个 trigger 拆多条 run）同时失败时按 def 去重，5 分钟内只发一条。
    if is_failed and str(trigger or "").startswith("cron"):
        try:
            from user_platform.notify_core import emit_notification_background

            name = str(def_row.get("label") or def_row.get("name") or def_row.get("id") or "")
            emit_notification_background(
                "workflow.run_failed",
                params={
                    "workflow_name": str(def_row.get("name") or ""),
                    "workflow_label": name,
                    "run_id": int(run_id),
                    "trigger": str(trigger),
                    "failed_node": failed_node,
                    "error": str(failed_error or "")[:600],
                    "severity": "error",
                },
                owner_type="user" if owner_str else "platform",
                owner_id=owner_str if owner_str else None,
                severity="error",
                kind="workflow",
                source="workflow_scheduler",
                title=f"定时工作流「{name}」运行失败",
                message=(f"run #{run_id}（{trigger}）失败"
                         f"{f'，节点 {failed_node}' if failed_node else ''}："
                         f"{str(failed_error or '未知错误')[:300]}"),
                detail=str(failed_error or "")[:2000],
                dedupe_key=f"workflow_run_failed:{def_row.get('id')}",
                dedupe_window_seconds=300,
            )
        except Exception:  # noqa: BLE001 — 通知永远不能影响 run 的终态落库
            logger.warning("[workflow] run_failed 通知发送失败 run=%s", run_id, exc_info=True)

    # Agent 重试：失败 + 配了重试 Agent → 把失败上下文交给它自行判断是否重跑。
    if is_failed and failure.get("agent_id"):
        await _retry_with_agent(failure["agent_id"], def_row, run_id, failed_node, failed_error)


def _first_failure(result: dict) -> tuple[str, str]:
    """First failed node (id, error) in a run result, for the notify/retry text."""
    for nid, res in (result.get("nodes") or {}).items():
        if isinstance(res, dict) and res.get("status") == "failed":
            return nid, str(res.get("error") or "")
    return "", str(result.get("error") or "")


def _render_notify(template: str, def_row: dict, run_id: int, status: str,
                   failed_node: str, failed_error: str) -> str:
    """Substitute the fixed placeholder set into the notification template.

    Deliberately a tiny literal-replace (not the graph's ``$ref`` resolver):
    the template addresses run metadata, not graph variables, and must never
    blow up on an unknown placeholder.
    """
    subs = {
        "{$workflow.name}": str(def_row.get("name") or ""),
        "{$workflow.label}": str(def_row.get("label") or ""),
        "{$run.id}": str(run_id),
        "{$run.status}": str(status or ""),
        "{$run.trigger}": "",  # trigger is on the run row; not carried into the hook
        "{$run.error}": failed_error,
        "{$failed.node}": failed_node,
        "{$failed.error}": failed_error,
    }
    out = template
    for k, v in subs.items():
        out = out.replace(k, v)
    return out


async def _dispatch_notify(
    owner_str: str | None, channels: list[str], text: str, run_id: int,
    status: str, failed_node: str, failed_error: str,
    extra_params: dict | None = None,
) -> None:
    """Fan a terminal notification out to the workflow owner's selected channels.

    The payload always carries run_id/status/failed_node/failed_error; a legacy
    definition's ``notify_params`` is merged in when present (new definitions no
    longer expose that field in the editor).
    """
    if not owner_str:
        return  # 无归属（管理员建的流）→ 没有渠道可归属，跳过
    from user_platform.notify_dispatch import dispatch_to_channels

    payload = dict(extra_params or {})
    payload.setdefault("run_id", run_id)
    payload.setdefault("status", status)
    if failed_node:
        payload.setdefault("failed_node", failed_node)
        payload.setdefault("failed_error", failed_error)
    await dispatch_to_channels(
        owner_str, channels,
        event_type="workflow.run.finished",
        text=text,
        payload=payload,
        event_ref_id=str(run_id),
    )


async def _retry_with_agent(
    agent_id: Any, def_row: dict, run_id: int, failed_node: str, failed_error: str,
) -> None:
    """Hand the failure to an agent to investigate and decide whether to re-run."""
    if not agent_id:
        return
    try:
        from agent_service_v2.agent_main import GenericAgent

        sop = (
            f"工作流「{def_row.get('label') or def_row.get('name')}」的 run #{run_id} 失败。\n"
            f"失败步骤={failed_node or '未知'}；错误={failed_error or '无'}。\n"
            "请排查原因；确认可以修复时，用 capability_call(name=\"workflow.run\", "
            f"args={{\"def_id\": {def_row.get('id')}}}) 重跑。不要盲目重试。"
        )
        agent = GenericAgent(agent_id=int(agent_id))
        await agent.run_task(sop)
    except Exception:  # noqa: BLE001 — retry agent is best-effort, never breaks the run
        logger.exception("[workflow] failure-retry agent run failed (def=%s)", def_row.get("id"))


def cancel_run(run_id: int) -> bool:
    """Cancel a run executing **in this process**. Returns False when nothing
    local is running it.

    :func:`_execute` catches the resulting ``asyncio.CancelledError`` (propagated
    out of ``graph.ainvoke``) and marks the run ``cancelled`` before re-raising.
    Runs executing in another process (or still queued) are untouched here —
    use :func:`cancel_run_async`, which sets the DB ``cancel_requested`` flag the
    worker polls on its heartbeat.
    """
    task = _TASKS.get(run_id)
    if task is None or task.done():
        return False
    task.cancel()
    return True


async def cancel_run_async(run_id: int) -> bool:
    """API/工具层用：本地 task 打断（若有）+ DB 取消信号（跨进程/排队中）。

    返回是否**命中**：本地在跑、或该行还处在 queued/dispatched/running 之一。
    已终态的 run 两头都不命中 → False（前端据此提示「已结束，无需取消」）。
    """
    local = cancel_run(run_id)
    try:
        remote = await workflow_store.request_cancel(run_id)
    except Exception:  # noqa: BLE001 — DB 不可用时本地取消仍然生效
        logger.warning("[workflow] request_cancel(%s) failed", run_id, exc_info=True)
        remote = False
    return local or remote


# ──────────────────────────────────────────────────────────────────────────────
# 调度循环（方案 B 的「工作进程」本体）
#
# 内嵌模式（主进程 lifespan 起，默认开，单容器部署零额外进程）与独立进程模式
# （``python -m agent.workflow_worker``，横向扩容用）跑的是**同一段循环**：
# 都从 PG 队列 ``claim_next_run``（FOR UPDATE SKIP LOCKED）拿活，本地信号量闸
# 并发，心跳续命，取消信号打断。谁声明到谁跑——两种模式混部也绝不双跑。
# ──────────────────────────────────────────────────────────────────────────────

# 并发闸：单工作循环同时在跑的 run 上限（env WORKFLOW_WORKER_CONCURRENCY 可调）。
WORKER_CONCURRENCY = int(os.environ.get("WORKFLOW_WORKER_CONCURRENCY") or 4)
# 心跳间隔：在跑的 run 每隔这么久刷一次 last_heartbeat_at（回收阈值见 worker）。
WORKER_HEARTBEAT_INTERVAL = float(os.environ.get("WORKFLOW_WORKER_HEARTBEAT_INTERVAL") or 30)
# 心跳停摆多少秒视为僵尸（reaper 据此回收；必须显著大于心跳间隔）。
WORKER_STALE_SECONDS = int(os.environ.get("WORKFLOW_WORKER_STALE_SECONDS") or 180)
# 队列轮询间隔（无活可干时的 sleep）。
WORKER_POLL_INTERVAL = float(os.environ.get("WORKFLOW_WORKER_POLL_INTERVAL") or 0.5)


async def _heartbeat_loop(run_id: int, worker_id: str, run_task: asyncio.Task) -> None:
    """在跑 run 的心跳：定时刷 last_heartbeat_at，轮询跨进程取消信号。

    ``heartbeat_run`` 返回 None = 行已不属于本 worker（被回收/终态）→ 心跳该停；
    返回 True（cancel_requested）→ 打断 run task，由 ``_execute`` 的
    CancelledError 分支把 run 收口成 cancelled。
    """
    while True:
        await asyncio.sleep(WORKER_HEARTBEAT_INTERVAL)
        try:
            state = await workflow_store.heartbeat_run(run_id, worker_id)
        except Exception:  # noqa: BLE001 — 一次心跳失败不该杀死 run
            logger.warning("[workflow-worker] heartbeat failed run=%s", run_id, exc_info=True)
            continue
        if state is None:
            logger.warning("[workflow-worker] run %s lost claim (reaped?), stop heartbeat", run_id)
            return
        if state:
            logger.info("[workflow-worker] cancel requested run=%s, interrupting", run_id)
            run_task.cancel()
            return


async def _run_claimed(run_row: dict, worker_id: str, slots: asyncio.Semaphore) -> None:
    """单条已声明 run 的执行壳：起跑打点 + 心跳伴随 + 释放并发槽。"""
    run_id = int(run_row["id"])
    try:
        # 声明后立刻查取消：排队期间被 cancel 的 run 直接终态化，不白跑。
        if run_row.get("cancel_requested"):
            await workflow_store.finish_run(run_id, "cancelled", error="cancelled before dispatch")
            return
        task = asyncio.create_task(
            execute_run_from_row(run_row, worker_id=worker_id),
            name=f"workflow-claimed-{run_id}",
        )
        hb = asyncio.create_task(_heartbeat_loop(run_id, worker_id, task),
                                 name=f"workflow-hb-{run_id}")
        try:
            await task
        finally:
            hb.cancel()
            try:
                await hb
            except asyncio.CancelledError:
                pass
    except Exception as exc:  # noqa: BLE001 — 单条 run 的意外不得杀死调度循环
        logger.exception("[workflow-worker] claimed run %s crashed", run_id)
        # 续跑（resume）异常必须把 run 判 failed 终态：否则行停在 running，
        # 心跳停摆后被 reaper 再接管 → 重复接管/重复副作用。终态写入 best-effort。
        try:
            cur = await workflow_store.get_run(run_id)
            status = str((cur or {}).get("status") or "")
            if status in ("running", "dispatched", "queued", "waiting"):
                await workflow_store.finish_run(
                    run_id, "failed", error=f"resume crashed: {type(exc).__name__}: {exc}"[:500],
                )
        except Exception:  # noqa: BLE001
            logger.warning("[workflow-worker] finish_run(failed) after crash failed run=%s",
                           run_id, exc_info=True)
    finally:
        slots.release()


async def run_worker_loop(
    worker_id: str,
    *,
    concurrency: int | None = None,
    stop_event: asyncio.Event | None = None,
    target_runtime: Optional[str] = "main",
) -> None:
    """工作进程主循环：声明 → 执行，直到 stop_event 置位。

    并发闸用 ``asyncio.Semaphore``：先占槽再声明——声明到却没槽跑会让行卡在
    dispatched 等被回收，纯浪费；反过来「有槽才拿活」永不超卖。无活可干时
    轮询 sleep。停机时等所有在跑 run 收尾（不半途抛弃——``_execute`` 的取消
    分支会把它们写成 cancelled 终态）。

    ``target_runtime``：本循环能吃哪些定向行（透传 ``claim_next_run``）。默认
    ``'main'`` = 全能力执行进程（主进程内嵌循环——ModelClientPool / MCP registry
    / 浏览器扩展连接都在它身上），既吃无目标行也吃 ``runtime_target='main'`` 行。
    独立 worker 传 ``None`` 显式降级：只吃无目标行，绝不声明自己跑不了的
    run_session / run_mcp / web 浏览器 run（见 :func:`requires_main_runtime`）。
    """
    sem = asyncio.Semaphore(max(1, concurrency or WORKER_CONCURRENCY))
    in_flight: set[asyncio.Task] = set()
    logger.info("[workflow-worker] loop started worker=%s concurrency=%d",
                worker_id, max(1, concurrency or WORKER_CONCURRENCY))
    try:
        while not (stop_event is not None and stop_event.is_set()):
            await sem.acquire()
            if stop_event is not None and stop_event.is_set():
                sem.release()
                break
            try:
                row = await workflow_store.claim_next_run(worker_id, target_runtime=target_runtime)
            except Exception:  # noqa: BLE001 — DB 抖动按「无活」处理，下轮重试
                logger.warning("[workflow-worker] claim failed, retrying", exc_info=True)
                row = None
            if row is None:
                sem.release()
                # 有界等待：stop_event 置位立刻醒，不等满一个 poll 周期。
                if stop_event is not None:
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=WORKER_POLL_INTERVAL)
                else:
                    await asyncio.sleep(WORKER_POLL_INTERVAL)
                continue
            task = asyncio.create_task(_run_claimed(row, worker_id, sem),
                                       name=f"workflow-slot-{row['id']}")
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
    finally:
        if in_flight:
            logger.info("[workflow-worker] draining %d in-flight run(s)", len(in_flight))
            await asyncio.gather(*in_flight, return_exceptions=True)
        logger.info("[workflow-worker] loop stopped worker=%s", worker_id)


async def reap_stale_runs_once(
    *, stale_seconds: int | None = None, target_runtime: Optional[str] = "main",
) -> int:
    """周期收割：心跳停摆的 run（worker 崩溃/OOM）交还活着的进程接管。

    候选由 ``reap_stale_runs``（只读扫描）给出；**真正的抢占** 在这里带守卫做
    （``claim_stale_run``，只动心跳确实过期的行——活跃 worker 的新鲜心跳绝不打扰，
    这是防「收割者误杀在跑的 run」的关键闸）。接管后：

    - 有 checkpoint → 原地续跑（``schedule_resume``，thread 不断线，节点状态不丢）；
    - 无 checkpoint → 判 ``interrupted``（执行中崩溃的 run 已经由 claim 接管，
      终态与独立 ``wf<id>`` 两条路一致）。

    ``target_runtime`` 与 ``claim_next_run`` 同义：默认 ``'main'``（主进程/内嵌
    reaper 收「无目标或 main」的行）；独立 worker 传 ``None`` 只收无目标行——
    不把 ``runtime_target='main'`` 的 run 抢回能力不足的进程里续跑。
    返回处理的行数。best-effort：任何失败只记日志。
    """
    from agent_service_v2 import graph_workflow

    try:
        rows = await workflow_store.reap_stale_runs(
            stale_seconds or WORKER_STALE_SECONDS, target_runtime=target_runtime)
    except Exception:  # noqa: BLE001
        logger.warning("[workflow-worker] stale scan failed", exc_info=True)
        return 0
    handled = 0
    stale = stale_seconds or WORKER_STALE_SECONDS
    for row in rows:
        run_id = int(row["id"])
        # 原子接管：只动心跳确实停摆的行（reap_stale_runs 只读扫描返回的候选，
        # 真正的抢占在这里带守卫做）。抢不到 = 有活 worker 心跳还新鲜 / 已终态 →
        # 绝不打扰（这是防「收割者误杀在跑的 run」的关键闸）。收割者自己就是
        # worker（拿 worker_id），接管后直接续跑或重排。
        worker_id = f"reaper:{socket.gethostname()}:{os.getpid()}"
        try:
            if not await workflow_store.claim_stale_run(
                    run_id, worker_id, stale_seconds=stale, target_runtime=target_runtime):
                continue
        except Exception:  # noqa: BLE001
            logger.warning("[workflow-worker] reap claim %s failed", run_id, exc_info=True)
            continue
        try:
            # iterate 模式的 run（prepare.mode='iterate'）各遍 checkpoint 在
            # ``<run_id>:<i>`` 线程，主线程无 checkpoint（has_checkpoint=False）。
            # 原实现会把它们误标 interrupted；iterate 的中断已明确不支持续跑
            # （见 graph_workflow._run_graph_engine），判 failed 更诚实。
            is_iterate = False
            try:
                _def_row = await workflow_store.get_def(int(row["def_id"]))
                _prep = (_loads(_def_row.get("definition")) or {}).get("prepare") or {} \
                    if _def_row else {}
                is_iterate = isinstance(_prep, dict) and _prep.get("mode") == "iterate"
            except Exception:  # noqa: BLE001 — def 读不到按非 iterate 处理
                is_iterate = False
            if not is_iterate and await graph_workflow.has_checkpoint(run_id):
                # 原地续跑：thread 不断线，节点状态不丢。起本地 task（主进程/
                # 工作进程自己就是执行进程，软管在盘上，续跑 session 可重建）。
                def_id = int(row["def_id"])
                if schedule_resume(def_id, run_id, **_resume_kwargs_from_row(row)):
                    handled += 1
                    continue
            # 无 checkpoint：判中断（主进程重启语义）。执行中崩溃的 run 已经
            # 由上面 claim 接管；判中断后它与独立 wf<id> 两条路的终态一致。
            # iterate run（上面已排除续跑）判 failed——错误文案与引擎口径一致。
            await workflow_store.finish_run(
                run_id, "failed" if is_iterate else "interrupted",
                error="iterate 循环中的中断暂不支持续跑（worker heartbeat lost）"
                if is_iterate else "worker heartbeat lost",
            )
            handled += 1
        except Exception:  # noqa: BLE001 — 一条坏行不拖垮整轮收割
            logger.warning("[workflow-worker] reap run %s failed", run_id, exc_info=True)
    if rows:
        logger.info("[workflow-worker] reaped %d stale run(s)", len(rows))
    return handled


# ──────────────────────────────────────────────────────────────────────────────
# 唤醒扫描器（waiting run 的条件评估）
#
# waiting 的 run 不占并发槽、不归任何 worker。扫描器周期拉出它们，按 ``wait_spec``
# 里的纯数据条件判定「该唤醒了吗」，达成即 ``enqueue_resume`` 重新入队——工作循环
# 声明到它就走 Command(resume=…) 续跑。任务转换也可走 ``wake_runs_for_task`` 定向
# 触发，不必等扫描周期。超时（wait_spec.timeout_s）到的 run 判失败——不能让一条等
# 不到的 run 永远挂着。
# ──────────────────────────────────────────────────────────────────────────────

# 唤醒扫描周期（env 可调）。比 reaper 短：唤醒延迟直接影响任务流转的体感。
WAKER_POLL_INTERVAL = float(os.environ.get("WORKFLOW_WAKER_POLL_INTERVAL") or 5.0)


async def _eval_wait_spec(spec: dict) -> dict | None:
    """判定一个 wait_spec 是否该唤醒。返回 resume 载荷（喂回 interrupt）或 None（未达）。

    条件解析是**纯读**（查任务状态），不产生副作用。超时判定也在这里：到期未达 →
    返回一个 ``{"__timeout__": True}`` 载荷，调用方据此把 run 判失败而非续跑。
    ``deadline``（epoch 秒）由建单时的 wait 节点写入，所有条件统一用它判超时。
    """
    import time as _time

    if not isinstance(spec, dict):
        return None
    kind = str(spec.get("kind") or "")
    now = _time.time()
    deadline = float(spec.get("deadline") or 0)
    timed_out = bool(deadline) and now >= deadline

    if kind == "time":
        wake_at = float(spec.get("wake_at") or 0)
        if wake_at and now >= wake_at:
            return {"kind": "time", "waited": True}
        if timed_out:
            return {"__timeout__": True, "kind": "time"}
        return None

    if kind in ("task_status", "task_review_reach", "task_review_leave"):
        from user_platform.service_work_task import WorkTaskService

        task_id = str(spec.get("task_id") or "")
        if not task_id:
            return {"__timeout__": True, "reason": "wait_spec missing task_id"}
        svc = WorkTaskService()
        st = await _task_status_for_spec(svc, spec, task_id)
        pending = str(spec.get("pending_status") or "in_review").lower()

        if kind == "task_status":
            target = str(spec.get("target_status") or "").lower()
            if st == target:
                return {"kind": "task_status", "task_id": task_id, "status": st}
            if timed_out:
                return {"__timeout__": True, "kind": "task_status",
                        "reason": f"task {task_id} 未在超时内到 {target!r}"}
            return None

        # task_review_reach：等任务**进入** pending（agent 交出待审）。
        if kind == "task_review_reach":
            if st == pending:
                return {"kind": "task_review_reach", "task_id": task_id, "status": st}
            if timed_out:
                return {"__timeout__": True, "kind": "task_review_reach",
                        "reason": f"task {task_id} 未在超时内进入 {pending!r}"}
            return None

        # task_review_leave：等任务**离开** pending（人做了动作：批准/打回）。只在
        # 任务当前非空**且已离开 pending** 时唤醒——空状态（读失败/未建）不当作离开。
        if kind == "task_review_leave":
            if st and st != pending:
                return {"kind": "task_review_leave", "task_id": task_id, "to": st}
            if timed_out:
                return {"__timeout__": True, "kind": "task_review_leave",
                        "reason": f"task {task_id} 在 {pending!r} 停留超时"}
            return None

    if kind == "all_subtasks_done":
        from user_platform.service_work_task import WorkTaskService

        parent = str(spec.get("parent_task_id") or "")
        owner = str(spec.get("__owner__") or "")
        svc = WorkTaskService()
        try:
            listed = await svc.list(user_id=owner, parent_task_id=parent, limit=500) if owner else {"items": []}
        except Exception:  # noqa: BLE001
            listed = {"items": []}
        subs = listed.get("items") or []
        if subs and all(str(s.get("status") or "").lower() in ("done", "cancelled") for s in subs):
            return {"kind": "all_subtasks_done", "parent_task_id": parent, "count": len(subs)}
        if timed_out:
            return {"__timeout__": True, "kind": "all_subtasks_done"}
        return None

    # 未知 kind：不唤醒也不超时（等了也无从判定）→ 触超时判失败更诚实。
    if timed_out:
        return {"__timeout__": True, "kind": kind or "unknown"}
    return None


async def _task_status_for_spec(svc, spec: dict, task_id: str) -> str:
    """读 wait_spec 所指任务的当前状态（owner 依次从 spec 显式值/空 owner 试）。"""
    owner = str(spec.get("__owner__") or "")
    if not owner:
        return ""
    try:
        task = await svc.get(user_id=owner, task_id=task_id)
    except Exception:  # noqa: BLE001
        return ""
    return str(task.get("status") or "").lower() if task else ""


async def _notify_system_timeout_if_system(row: dict) -> None:
    """系统 def 的 run 因 wait 超时判 failed 时，best-effort 喊一声人。

    30 天护栏超时只说明「这条图不打算再自动等下去了」，任务状态不动（multica
    语义：图不改任务状态），但没人看着的挂单就此静默消失不合适——对 run args
    里的 task_id 对应 issue 发一条 collab 活动通知。仅系统 def（is_system 列，
    判定收口 workflow_store.is_system_def）；任何失败只记日志。"""
    try:
        def_row = await workflow_store.get_def(int(row.get("def_id") or 0))
        if not workflow_store.is_system_def(def_row):
            return
        task_id = str(((row.get("args") or {}) or {}).get("task_id") or "")
        if not task_id:
            return
        from user_platform.service_collab import activity_notify

        await activity_notify(
            task_id=task_id,
            event_type="collab.status_changed",
            title="任务超过 30 天无状态推进",
            message="该任务的工作流等待已超时（30 天护栏），请人工跟进处理。",
        )
    except Exception:  # noqa: BLE001
        logger.warning("[workflow-waker] system timeout notify failed", exc_info=True)


async def wake_scan_once(*, limit: int = 200) -> int:
    """扫一轮 waiting run：条件达成的重新入队续跑，超时的判失败。返回处理的条数。

    best-effort：单条失败只记日志，不拖垮整轮。
    """
    try:
        rows = await workflow_store.list_waiting_runs(limit=limit)
    except Exception:  # noqa: BLE001
        logger.warning("[workflow-waker] scan failed", exc_info=True)
        return 0
    handled = 0
    for row in rows:
        run_id = int(row["id"])
        spec = row.get("wait_spec") or {}
        # owner 注入：wait_spec 是 interrupt 载荷的镜像，未必带 owner；从 def 归属补。
        if isinstance(spec, dict) and not spec.get("__owner__"):
            try:
                def_row = await workflow_store.get_def(int(row["def_id"]))
                owner = (def_row or {}).get("user_id")
                if owner:
                    spec = {**spec, "__owner__": str(owner)}
            except Exception:  # noqa: BLE001
                pass
        try:
            verdict = await _eval_wait_spec(spec)
        except Exception:  # noqa: BLE001
            logger.warning("[workflow-waker] eval run %s failed", run_id, exc_info=True)
            continue
        if verdict is None:
            continue
        if verdict.get("__timeout__"):
            await workflow_store.finish_run(
                run_id, "failed", error=f"wait timeout: {verdict.get('reason') or verdict.get('kind')}")
            await _notify_system_timeout_if_system(row)
            handled += 1
            logger.info("[workflow-waker] run %s wait timed out", run_id)
            continue
        if await workflow_store.enqueue_resume(run_id, verdict):
            handled += 1
            logger.info("[workflow-waker] run %s woken: %s", run_id, verdict)
    if rows:
        logger.debug("[workflow-waker] scanned %d waiting run(s), woke %d", len(rows), handled)
    return handled


async def wake_runs_for_task(task_id: str) -> int:
    """定向唤醒：某任务状态刚变 → 立刻续跑等它的 waiting run（不等扫描周期）。

    由任务转换路径调用（``service_work_task.transition`` 之后）。best-effort。"""
    if not task_id:
        return 0
    try:
        rows = await workflow_store.find_waiting_for_task(str(task_id))
    except Exception:  # noqa: BLE001
        logger.warning("[workflow-waker] find_waiting_for_task failed", exc_info=True)
        return 0
    handled = 0
    for row in rows:
        spec = row.get("wait_spec") or {}
        if isinstance(spec, dict) and not spec.get("__owner__"):
            try:
                def_row = await workflow_store.get_def(int(row["def_id"]))
                owner = (def_row or {}).get("user_id")
                if owner:
                    spec = {**spec, "__owner__": str(owner)}
            except Exception:  # noqa: BLE001
                pass
        try:
            verdict = await _eval_wait_spec(spec)
        except Exception:  # noqa: BLE001
            continue
        if verdict and not verdict.get("__timeout__"):
            if await workflow_store.enqueue_resume(int(row["id"]), verdict):
                handled += 1
    if handled:
        logger.info("[workflow-waker] task %s woke %d run(s)", task_id, handled)
    return handled


async def shutdown() -> None:
    """Cancel every in-flight run (process shutdown)."""
    for task in list(_TASKS.values()):
        task.cancel()
    _TASKS.clear()


__all__ = ["start_and_run", "start_and_run_multi", "cancel_run", "cancel_run_async",
           "shutdown", "resume_workflow_run", "schedule_resume", "_resolve_inputs",
           "execute_run_from_row", "run_worker_loop", "reap_stale_runs_once",
           "wake_scan_once", "wake_runs_for_task"]