"""Workflow definition schema: variables, predicates, static validation.

This module is the **only** home for a workflow definition's shape — everything
that does not depend on *how* the graph is executed:

- step kinds / input types / trigger kinds (the enums the editor reads);
- the reference grammar (``$args.x`` / ``$input.x`` / ``$node.field``) and its
  deep resolver;
- the edge predicate grammar (a small closed set, never ``eval``);
- static validation (``validate_def`` + inputs/triggers/end/failure);
- the executor protocol the engine delegates to.

Execution lives in :mod:`agent.graph_workflow` (LangGraph). The old in-house
DAG engine (``agent/workflow.py``) and its ``foreach`` node were retired: data
iteration is now the **outer fan-out** (``triggers[].params.multiple = true``
on an ``account_list`` source → one run per account), so a workflow graph no
longer carries a per-element loop node and ``$item`` no longer exists.

Design commitments retained from the old engine:

- **Agent-independent.** A workflow is owned by ``user_id``; nothing is
  inherited from an agent binding. Every step names its own resources.
- **Standard workflow graph.** ``nodes`` + ``edges``. An edge may carry a
  ``when`` predicate; a node runs when **at least one** incoming edge is active
  (its source succeeded and the predicate holds).
- **Declarative, statically validated.** Unique ids, declared inputs, and every
  ``$ref`` resolving to a declared input or an ancestor node's declared
  ``output_schema`` field. Cycles are allowed (the LangGraph engine supports
  retry loops via SCC / previous-iteration snapshots).
- **Typed steps.** ``code_run`` / ``file_read`` / ``file_write`` / ``web`` /
  ``run_mcp`` / ``run_session`` / ``cache`` / ``http`` / ``select`` / ``task``.
  The engine treats each node's extra fields as opaque params (deep-resolved
  against the context) and delegates to an executor. ``task`` creates and
  dispatches a WorkTask (platform work unit) and can wait for it to reach a
  target status — the connection point between the workflow layer and the
  task layer (docs/refactor/04-task.md).
- **Variables are validated outputs.** ``$node.field`` is legal only because
  ``node`` declared ``output_schema`` containing ``field``.
- **Failures localize.** A failed node deactivates its outgoing edges; an
  unrelated branch keeps running; an unevaluable ``when`` is simply not taken.

Inputs have **sources** configured on launch methods (``triggers[].params``):
``custom`` is a static value (overridable per run via ``args``),
``account_list`` resolves at run start to the credential account list matching
a URL — metadata only, never passwords. ``multiple=true`` fans the whole graph
out into one run per account.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

# Step kinds. Each kind maps to one executor; the engine only knows the
# minimum required params (for static validation) and treats the rest as an
# opaque, context-resolved param bag.
NODE_KINDS = (
    "code_run", "file_read", "file_write", "web", "run_mcp", "run_session", "cache", "http", "select",
    # 基础操作（上） / 平台级节点（下，docs/refactor/03-workflow.md）：
    "task",
    "assign_agent",     # 选 agent/环境 + 建会话派活
    "publish_wiki",     # 上游产出发布成知识库页面
    "search_kb",        # 检索知识库，命中片段供下游用
    "notify",           # 发通知 / 进收件箱
    "create_subtask",   # 建子任务 fan-out
    "transition_task",  # 推进关联任务状态
    "wait_condition",   # 等条件（子任务全完成 / 任务到某状态 / 时间到）——唤醒底层
    "wait_review",      # 人工审批门（等任务进 in_review 等人确认）
    "dispatch_task",    # 系统工作流专用：为已存在的 WorkTask 分派（agent/squad/member）
)
# The only cache keys a workflow may touch start with this prefix (the remark
# in the editor states it; the store layer enforces it again at run time).
CACHE_KEY_PREFIX = "wf:"
# Input declaration types (入参类型): how the run panel renders the field and
# how the typed value round-trips. The last four carry **resource semantics** —
# the value is not free-form data but a pick from a platform-managed list:
# ``model`` = a gateway model name; ``account`` = credential username(s) for the
# declared ``site_url``; ``cdp_client`` = a connected browser's client_id;
# ``proxy`` = a proxy-pool entry id (outbound routing for an ``http`` step).
INPUT_TYPES = ("string", "number", "boolean", "json", "array",
               "model", "account", "cdp_client", "proxy")
# Resource-typed inputs (type carries what the value selects, not its JSON shape).
_RESOURCE_INPUT_TYPES = ("model", "account", "cdp_client", "proxy")
# Launch-method kinds (启动方式): ``cron/once/event`` 是用户声明的定时触发器；
# ``manual`` (UI 运行按钮) 和 ``agent`` (workflow.run) 是隐式的，始终可用。
TRIGGER_KINDS = ("cron", "once", "event")
# TRIGGER_KINDS 扩了 once/event，但 build_trigger 只认 cron——once 用 DateTrigger、
# event 用无触发（手动/事件驱动）实现，校验层不再强制 cron 字段。
# Trigger param sources: how a trigger supplies the run's inputs.
# ``agent`` = the launching agent passes them (``value`` is a fallback for the
# unattended cron fire); ``custom`` = a static JSON value merged into $args;
# ``account_list`` = resolve the credential account list matching a URL
# (metadata only, never passwords).
TRIGGER_PARAM_SOURCES = ("agent", "custom", "account_list")
# 数据准备（prepare）：跑图之前先造出 N 条数据，并选遍历方式。
# ``fanout`` = 每条数据一次完整 run（独立 run_id / thread_id / checkpoint）；
# ``iterate`` = 一次 run 内下游对每条各跑一遍，体内节点输出收集为数组。
# ``source`` 是一次执行、产出**数组**的取数步骤；``as`` 是下游引用该元素的变量名
# （缺省 ``item``，即 ``$item.xxx``）。
PREPARE_MODES = ("fanout", "iterate")
# prepare.source.kind 白名单：与 NODE_KINDS 取数子集 + account_list 一致。
PREPARE_SOURCE_KINDS = ("code_run", "http", "run_mcp", "account_list")
# When the 结束 notification fires (通知时机). Failure retry is configured
# separately (failure.agent_id), so notification timing lives only here now.
NOTIFY_WHEN = ("success", "failed", "always")
# Autopilot mode: run-only（不建 issue，定时跑 standup/审计/报告，不自动重试）
# vs create-issue（定时触发 → 建任务走正常流，走工作流重试规则）。
AUTOPILOT_MODES = ("run-only", "create-issue")
# Cap on a notification template (chars) — a runaway template is a bug, not data.
MAX_NOTIFY_TEMPLATE_CHARS = 2000
# Node fields the engine owns; everything else on a node is that kind's params.
_ENGINE_FIELDS = frozenset({"id", "name", "kind", "output_schema", "position", "note", "description"})
# Bounded output size per node stored in the run record (chars); large payloads
# are the caller's job to spill, the engine only bounds what it persists.
MAX_NODE_OUTPUT_CHARS = 20000


class WorkflowDefError(ValueError):
    """A workflow definition failed static validation."""


# ──────────────────────────────────────────────────────────────────────────────
# Reference grammar: $args.x | $input.x | $node.field | $node
# ──────────────────────────────────────────────────────────────────────────────

_REF_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z0-9_]+)*)")
# Template interpolation: {...} where ... is a $ref (allows a bare ref in a
# string, e.g. "account {$input.account}").
_TEMPLATE_RE = re.compile(r"\{(\$[^{}]+)\}")

# Reference roots that are not node ids. ``item`` is deliberately gone from the
# fixed roots: the foreach node was retired, and the per-element name now comes
# from ``prepare.as`` (any identifier), resolved through
# :attr:`WorkflowContext.vars` instead of a hard-coded root.
_VAR_ROOTS = ("args", "input")


@dataclass
class RefPath:
    """A parsed ``$root.a.b`` reference."""
    root: str
    path: list[str]

    @property
    def text(self) -> str:
        return "$" + self.root + "".join(f".{p}" for p in self.path)


def parse_ref(expr: str) -> RefPath:
    m = _REF_RE.fullmatch(expr.strip())
    if not m:
        raise WorkflowDefError(f"not a reference: {expr!r}")
    path = [p for p in m.group(2).split(".") if p]
    return RefPath(root=m.group(1), path=path)


def find_refs(text: str) -> list[RefPath]:
    """Every ``$ref`` appearing in ``text`` (bare refs and template slots)."""
    out: list[RefPath] = []
    if not isinstance(text, str):
        return out
    for m in _REF_RE.finditer(text):
        path = [p for p in m.group(2).split(".") if p]
        out.append(RefPath(root=m.group(1), path=path))
    return out


@dataclass
class WorkflowContext:
    """Run-time variable scope: declared inputs, launch overrides, and each
    finished node's output.

    ``vars`` carries engine-injected named values — the data-preparation item
    (``prepare.as``, default ``item``) and, in ``iterate`` mode, the per-element
    collected body outputs (``$<node>.xxx`` → list). A ``vars`` root takes
    precedence over a node id of the same name; the validator rejects that
    collision up front.
    """
    inputs: dict[str, Any] = field(default_factory=dict)
    args: dict[str, Any] = field(default_factory=dict)
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    vars: dict[str, Any] = field(default_factory=dict)

    def resolve(self, ref: RefPath) -> Any:
        """Resolve a reference, raising :class:`WorkflowDefError` on a bad path."""
        if ref.root == "args":
            cur: Any = self.args
        elif ref.root == "input":
            cur = self.inputs
        elif ref.root in self.vars:
            cur = self.vars[ref.root]
        else:
            entry = self.nodes.get(ref.root)
            if entry is None:
                raise WorkflowDefError(f"unknown node in reference: {ref.text}")
            if entry.get("status") != "ok":
                raise WorkflowDefError(f"node {ref.root!r} did not succeed ({entry.get('status')})")
            cur = entry.get("output")
        for seg in ref.path:
            if isinstance(cur, dict):
                if seg not in cur:
                    raise WorkflowDefError(f"{ref.text}: missing field {seg!r}")
                cur = cur[seg]
            elif isinstance(cur, list):
                try:
                    cur = cur[int(seg)]
                except (ValueError, IndexError):
                    raise WorkflowDefError(f"{ref.text}: bad list index {seg!r}") from None
            else:
                raise WorkflowDefError(f"{ref.text}: cannot descend into {type(cur).__name__}")
        return cur

    def resolve_str(self, expr: str) -> Any:
        """Resolve a value that is either a bare ``$ref`` or a template string."""
        expr = expr.strip()
        m = _REF_RE.fullmatch(expr)
        if m:
            return self.resolve(parse_ref(expr))
        return interpolate(expr, self)

    def snapshot(self) -> dict[str, Any]:
        return {"inputs": self.inputs, "args": self.args, "nodes": self.nodes, "vars": self.vars}


def interpolate(template: str, ctx: WorkflowContext) -> str:
    """Substitute ``{$ref}`` slots in a string; a non-string passes through."""
    if not isinstance(template, str):
        return template

    def sub(m: re.Match) -> str:
        value = ctx.resolve(parse_ref(m.group(1)))
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return "" if value is None else str(value)

    return _TEMPLATE_RE.sub(sub, template)


def resolve_value(value: Any, ctx: WorkflowContext) -> Any:
    """Deeply resolve a node's parameter value (dicts/lists/strings with refs)."""
    if isinstance(value, dict):
        return {k: resolve_value(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_value(v, ctx) for v in value]
    if isinstance(value, str) and ("$" in value):
        return ctx.resolve_str(value)
    return value


# ──────────────────────────────────────────────────────────────────────────────
# Predicate grammar: a small closed set — no arbitrary expressions.
#   $x == 'ok' | $x != 1 | $x in ['a','b'] | $x >= 3 | exists($x)
#   not <pred> | <pred> and <pred> | <pred> or <pred>
# ──────────────────────────────────────────────────────────────────────────────

# Longest-first so ">=" is tried before ">" (a bare ">" would split ">=" wrongly).
_OPS = ("==", "!=", ">=", "<=", ">", "<")


def _split_top(expr: str, sep: str) -> list[str]:
    """Split on ``sep`` at the top level (not inside quotes/brackets)."""
    out: list[str] = []
    depth = 0
    quote: str | None = None
    i = 0
    start = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif depth == 0 and expr.startswith(sep, i):
            out.append(expr[start:i])
            i += len(sep)
            start = i
            continue
        i += 1
    out.append(expr[start:])  # remainder after the last separator
    return out


def _eval_operand(token: str, ctx: WorkflowContext) -> Any:
    s = token.strip()
    if not s:
        raise WorkflowDefError("empty operand in predicate")
    if len(s) >= 2 and s[0] in "'\"" and s[-1] == s[0]:
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_eval_operand(part, ctx) for part in _split_top(inner, ",")]
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "none"):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    if s.startswith("$"):
        return ctx.resolve(parse_ref(s))
    return s  # bare word → string


def eval_predicate(expr: str, ctx: WorkflowContext) -> bool:
    """Evaluate an edge ``when`` predicate. Raises :class:`WorkflowDefError` on a
    malformed predicate or an unresolvable reference — the CALLER decides how to
    treat that (the engine treats it as "not taken", never fatal)."""
    if not isinstance(expr, str) or not expr.strip():
        return True
    e = expr.strip()

    for sep in (" or ", " and "):
        parts = _split_top(e, sep)
        if len(parts) > 1:
            results = [eval_predicate(p, ctx) for p in parts]
            return any(results) if sep == " or " else all(results)

    if e.lower().startswith("not "):
        return not eval_predicate(e[4:], ctx)

    if e.lower().startswith("exists(") and e.endswith(")"):
        try:
            ctx.resolve(parse_ref(e[len("exists("):-1].strip()))
            return True
        except WorkflowDefError:
            return False

    for op in _OPS:
        parts = _split_top(e, op)
        if len(parts) == 2:
            left = _eval_operand(parts[0], ctx)
            right = _eval_operand(parts[1], ctx)
            if op == "==":
                return left == right
            if op == "!=":
                return left != right
            try:
                if op == ">=":
                    return left >= right
                if op == "<=":
                    return left <= right
                if op == ">":
                    return left > right
                if op == "<":
                    return left < right
            except TypeError as exc:
                raise WorkflowDefError(f"predicate type error in {e!r}: {exc}") from None

    parts = _split_top(e, " in ")
    if len(parts) == 2:
        left = _eval_operand(parts[0], ctx)
        right = _eval_operand(parts[1], ctx)
        try:
            return left in right
        except TypeError as exc:
            raise WorkflowDefError(f"predicate type error in {e!r}: {exc}") from None

    raise WorkflowDefError(f"unsupported predicate: {e!r}")


# ──────────────────────────────────────────────────────────────────────────────
# Static validation
# ──────────────────────────────────────────────────────────────────────────────

_KIND_MIN_PARAMS: dict[str, tuple[str, ...]] = {
    "code_run": ("code",),
    "file_read": ("path",),
    "file_write": ("path", "content"),
    "web": ("operation",),
    "run_mcp": ("service", "method"),
    "run_session": ("sop",),
    "cache": ("action", "key"),
    "http": ("url",),
    "select": (),
    "task": ("title", "assignee_type", "assignee_id"),  # WorkTask 建单三要素；type 列待任务层补齐后再入必填
    # 平台级节点（docs/refactor/03-workflow.md）：最小参数，其余可选。
    "assign_agent": ("content",),
    "publish_wiki": ("project_id", "title", "text"),
    "search_kb": ("project_id", "query"),
    "notify": ("title",),
    "create_subtask": ("parent_task_id", "title"),
    "transition_task": ("task_id", "to_status"),
    "wait_condition": ("condition",),
    "wait_review": ("task_id",),
    "dispatch_task": ("task_id",),
}

# A web step driving `fill_credential` names its credential kind via
# `credential_kind` — the natural field name `kind` is owned by the engine
# (node type) and is stripped from the param bag, so it can never reach the
# MCP call. Validated here so a misnamed step fails at save time, not mid-run.
_CREDENTIAL_KIND_FIELD = "credential_kind"

_CACHE_ACTIONS = ("get", "set", "delete")
# task 节点取值域（docs/refactor/04-task.md 四类七态）。人工 gate = in_review。
_TASK_ASSIGNEE_TYPES = ("member", "agent", "squad")
_TASK_WAIT_STATUSES = ("in_progress", "in_review", "done", "cancelled")
# http 步骤允许的方法（大写）。
_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
# 平台级节点（assign_agent / wait_condition 等）的取值域。
_TASK_ALL_STATUSES = ("backlog", "todo", "in_progress", "in_review", "blocked", "done", "cancelled")
_WAIT_CONDITIONS = ("task_status", "all_subtasks_done", "time",
                    # 等任务**离开当前状态**（system 工作流的「任意状态变化」等待；
                    # interrupt 载荷用扫描器已支持的 task_review_leave 判据）
                    "task_state_change")


def _param_text(node: dict) -> str:
    """The node's param bag as JSON text — every string field may carry refs."""
    body = {k: v for k, v in node.items() if k not in ("position",)}
    return json.dumps(body, ensure_ascii=False)


def _schema_path_ok(schema: Any, path: list[str]) -> bool:
    """Whether ``path`` is addressable in a (JSON-schema subset) output_schema."""
    cur = schema
    for seg in path:
        if not isinstance(cur, dict):
            return False
        if cur.get("type") == "array" or "items" in cur:
            cur = cur.get("items") or {}
        props = cur.get("properties")
        if not isinstance(props, dict) or seg not in props:
            # additionalProperties true → we cannot disprove; accept.
            if cur.get("additionalProperties") is True or cur.get("type") not in ("object", None):
                return True
            return False
        cur = props[seg]
    return True


def validate_inputs(defn: dict) -> dict[str, dict]:
    """Validate the declared inputs table; return it keyed by input key.

    ``inputs`` is optional (absent/empty = no declared inputs, ``$input.*`` is
    then illegal). Each entry is ``{key, type?, note?, options?, default?,
    required?}`` — a **declaration** of what the workflow expects (the 入参说明
    the 开始 node edits). ``type`` drives how the run panel renders the field and
    how the value round-trips.

    How an input is *supplied* lives on the trigger (``triggers[].params``),
    not here: the same workflow can take its accounts from a cron sweep or a
    manual override without duplicating the declaration.
    """
    raw = defn.get("inputs")
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise WorkflowDefError("inputs must be an array")
    out: dict[str, dict] = {}
    for spec in raw:
        if not isinstance(spec, dict):
            raise WorkflowDefError("each input must be an object")
        key = str(spec.get("key") or "").strip()
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise WorkflowDefError(f"input key must be an identifier: {key!r}")
        if key in out:
            raise WorkflowDefError(f"duplicate input key: {key}")
        if key in _VAR_ROOTS:
            raise WorkflowDefError(f"input key {key!r} collides with a reserved reference root")
        if spec.get("source") is not None:
            raise WorkflowDefError(
                f"input {key!r}: 'source' no longer exists here; how an input is supplied "
                f"is configured on each 启动方式 (triggers[].params)"
            )
        type_ = str(spec.get("type") or "string").strip().lower()
        if type_ not in INPUT_TYPES:
            raise WorkflowDefError(f"input {key!r}: unknown type {type_!r} (expected one of {INPUT_TYPES})")

        # options（可选项）：给了就必须是非空的标量列表（下拉用）。json/array
        # 不适合做下拉，直接拒——避免把对象塞进 option value。
        options = spec.get("options")
        norm_options: list[Any] = []
        if options is not None:
            if not isinstance(options, list) or not options:
                raise WorkflowDefError(f"input {key!r}: 'options' must be a non-empty array")
            if type_ in ("json", "array"):
                raise WorkflowDefError(f"input {key!r}: 'options' cannot be used with type {type_!r}")
            for o in options:
                if o is None or isinstance(o, (dict, list)):
                    raise WorkflowDefError(f"input {key!r}: each option must be a scalar (string/number/boolean)")
                norm_options.append(o)
            # 去重（按字符串化口径，1 与 "1" 视为同一项）
            seen: set[str] = set()
            deduped: list[Any] = []
            for o in norm_options:
                k = str(o)
                if k in seen:
                    continue
                seen.add(k)
                deduped.append(o)
            norm_options = deduped

        entry: dict[str, Any] = {"key": key, "type": type_, "note": str(spec.get("note") or "")}

        # account 类型绑站点：账号列表按这个 url 的域名解析（同一图两个账号入参可各指不同站点）。
        if type_ == "account":
            site = str(spec.get("site_url") or "").strip()
            if site:
                entry["site_url"] = site

        # default（默认值）：按声明类型矫正；有 options 时必须命中其一。
        # 资源型（model/account/cdp_client）的 options 由平台在运行时提供，声明里
        # 一般不给；给了（人工钉选的子集）才做命中校验。
        if "default" in spec and spec.get("default") is not None:
            try:
                dv = _coerce_one(key, type_, spec.get("default"))
            except WorkflowDefError:
                raise
            if norm_options and type_ not in _RESOURCE_INPUT_TYPES \
                    and not any(_same_scalar(dv, o) for o in norm_options):
                raise WorkflowDefError(
                    f"input {key!r}: default {spec.get('default')!r} is not one of options {norm_options}"
                )
            entry["default"] = dv

        if norm_options:
            entry["options"] = norm_options
        if spec.get("required") is not None:
            entry["required"] = bool(spec.get("required"))

        out[key] = entry
    return out


def _same_scalar(a: Any, b: Any) -> bool:
    """两个标量是否同一项（1 == "1"、True == "true" 视为同一，供 options 比对）。"""
    if a == b:
        return True
    if isinstance(a, bool) or isinstance(b, bool):
        return str(a).strip().lower() == str(b).strip().lower()
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def _coerce_one(key: str, type_: str, raw: Any) -> Any:
    """按声明类型矫正单个值（default 校验与 coerce_inputs 共用同一套规则）。"""
    if raw is None:
        return None
    if type_ == "string":
        return raw if isinstance(raw, str) else str(raw)
    if type_ == "number":
        if isinstance(raw, bool):
            raise WorkflowDefError(f"input {key!r}: expected a number, got a boolean")
        if isinstance(raw, (int, float)):
            return raw
        try:
            s = str(raw).strip()
            return int(s) if re.fullmatch(r"[+-]?\d+", s) else float(s)
        except ValueError:
            raise WorkflowDefError(f"input {key!r}: expected a number, got {raw!r}") from None
    if type_ == "boolean":
        if isinstance(raw, bool):
            return raw
        low = str(raw).strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise WorkflowDefError(f"input {key!r}: expected a boolean, got {raw!r}")
    if type_ == "json":
        return raw
    if type_ == "array":
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except ValueError:
                raise WorkflowDefError(f"input {key!r}: expected a JSON array") from None
            if not isinstance(parsed, list):
                raise WorkflowDefError(f"input {key!r}: expected a JSON array")
            return parsed
        raise WorkflowDefError(f"input {key!r}: expected a JSON array, got {type(raw).__name__}")
    # 资源型入参：值是「从平台列表里挑的东西」，落到标量/标量列表形态。
    if type_ in ("model", "cdp_client", "proxy"):
        # 模型名 / client_id / proxy_config_id 都是字符串；dict 形态（options 项）取其 id/name。
        if isinstance(raw, dict):
            return str(raw.get("id") or raw.get("model_name") or raw.get("client_id")
                       or raw.get("name") or "")
        return raw if isinstance(raw, str) else str(raw)
    if type_ == "account":
        # 单值（fixed/random/扇出每遍）= username 字符串；all = username 列表。
        # 账号对象形态（{username,...}）就地取 username，与运行弹框传的结构兼容。
        def _name_of(item: Any) -> str:
            if isinstance(item, dict):
                return str(item.get("username") or item.get("name") or "")
            return item if isinstance(item, str) else str(item)
        if isinstance(raw, list):
            return [_name_of(x) for x in raw]
        if isinstance(raw, str):
            # 运行弹框可能把整张列表塞成一个 JSON 串——能解成数组就解。
            stripped = raw.strip()
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    return raw
                if isinstance(parsed, list):
                    return [_name_of(x) for x in parsed]
            return raw
        return _name_of(raw)
    return raw


def coerce_inputs(defn: dict, values: dict) -> dict:
    """Coerce ``values`` against the declared inputs table, key by key.

    The declaration's ``type`` is the contract: a ``number`` reaching the engine
    as a string (cron JSON, an Agent passing ``"7"``) becomes an int/float, a
    ``boolean`` becomes a real bool. Undeclared keys pass through untouched —
    ``$args`` carries extra args — and missing keys are simply absent so the
    launch method's own default still applies.

    Raises :class:`WorkflowDefError` when a value genuinely can't be read as its
    declared type (``"abc"`` for a number); that is a caller error, not a
    default-worthy blank.
    """
    table = validate_inputs(defn)
    out: dict[str, Any] = {}
    for key, raw in values.items():
        spec = table.get(key)
        if spec is None:
            out[key] = raw
            continue
        t = spec.get("type") or "string"
        if raw is None:
            # 显式 null 就是调用方给的值，原样保留（丢掉会让 $input.<key> 变成
            # "missing field"，那是引用错误而不是意图）。
            out[key] = None
            continue
        coerced = _coerce_one(key, t, raw)
        opts = spec.get("options")
        if opts and not any(_same_scalar(coerced, o) for o in opts):
            raise WorkflowDefError(
                f"input {key!r}: value {raw!r} is not one of options {opts}"
            )
        out[key] = coerced
    return out


def apply_input_defaults(defn: dict, values: dict) -> dict:
    """Fill declared ``default`` values for keys the caller left out, then enforce
    ``required``. Returns a new dict (the caller's ``values`` is not mutated).

    Runs after :func:`coerce_inputs` at run-start: a blank optional input with a
    default becomes that default; a blank ``required`` input with no default
    raises so the run fails up front with a clear message.
    """
    table = validate_inputs(defn)
    out = dict(values)
    missing_required: list[str] = []
    for key, spec in table.items():
        if key in out and out[key] is not None:
            continue
        if "default" in spec:
            out[key] = spec["default"]
        elif spec.get("required"):
            missing_required.append(key)
    if missing_required:
        raise WorkflowDefError(
            f"missing required input(s): {', '.join(missing_required)}"
        )
    return out


def validate_triggers(defn: dict) -> list[dict]:
    """Validate the launch-method (启动方式) declarations; return them normalized.

    Only **cron** triggers are declared — ``manual`` (UI 运行按钮) and ``agent``
    (workflow.run) are implicit and always available. Each cron trigger carries
    its own ``params``: how the run's inputs are supplied.

    Each entry: ``{id, kind: "cron", label?, cron, enabled?, params?}``
    - ``cron`` required
    - ``params``: ``{source: "agent"|"custom"|"account_list", ...}``
      - ``account_list`` → ``url`` (whose site's accounts are resolved at fire
        time; metadata only, never passwords) + ``multiple`` (true = 整张图按账号
        扇出 N 遍，每条 run 的 ``$input.<account-key>`` = 单个 username；false =
        一条 run，值是 username 列表)
      - ``custom`` → ``value`` (a JSON object merged into ``$args``; an
        explicitly-passed args still overrides them key by key)
    """
    raw = defn.get("triggers")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise WorkflowDefError("triggers must be an array")
    out: list[dict] = []
    seen: set[str] = set()
    for i, spec in enumerate(raw):
        if not isinstance(spec, dict):
            raise WorkflowDefError(f"trigger #{i} must be an object")
        tid = str(spec.get("id") or "").strip()
        if not tid or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tid):
            raise WorkflowDefError(f"trigger id must be an identifier: {tid!r}")
        if tid in seen:
            raise WorkflowDefError(f"duplicate trigger id: {tid}")
        seen.add(tid)
        kind = str(spec.get("kind") or "cron").strip().lower()
        if kind not in TRIGGER_KINDS:
            raise WorkflowDefError(
                f"trigger {tid!r}: unknown kind {kind!r} (declared: {TRIGGER_KINDS} — "
                f"manual/agent 启动是隐式的，不用配置)"
            )
        # cron 表达式：kind=cron 必填；once/event 不需要（event 由外部事件驱动，
        # once 在保存后由 scheduler 立即挂一次性 job）。
        cron = str(spec.get("cron") or "").strip()
        if kind == "cron" and not cron:
            raise WorkflowDefError(f"trigger {tid!r}: needs a cron expression")
        # params：该启动方式怎么供入参。
        params = spec.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise WorkflowDefError(f"trigger {tid!r}: params must be an object")
        source = str(params.get("source") or "custom").strip().lower()
        if source not in TRIGGER_PARAM_SOURCES:
            raise WorkflowDefError(
                f"trigger {tid!r}: params.source must be one of {TRIGGER_PARAM_SOURCES}"
            )
        norm_params: dict[str, Any] = {"source": source}
        if source == "account_list":
            url = str(params.get("url") or "").strip()
            if not url:
                raise WorkflowDefError(f"trigger {tid!r}: params.source=account_list needs a url")
            norm_params["url"] = url
            norm_params["multiple"] = bool(params.get("multiple"))
        else:
            # custom / agent：静态值（object）。agent 来源时它只是定时触发（无 agent）
            # 的兜底——真被 Agent 启动时 Agent 传的 args 覆盖。
            value = params.get("value")
            if value is None:
                value = {}
            if not isinstance(value, dict):
                raise WorkflowDefError(f"trigger {tid!r}: params.value must be an object")
            norm_params["value"] = value
        out.append({
            "id": tid,
            "kind": kind,
            "label": str(spec.get("label") or ""),
            "cron": cron,
            "enabled": spec.get("enabled") is not False,
            "params": norm_params,
        })
    return out


def _validate_autopilot(defn: dict) -> None:
    """Validate the optional ``autopilot`` block (D14).

    Shape: ``{mode: "run-only"|"create-issue", task?: {...}}``.
    - ``run-only``（默认）：定时只跑图，不建任务，失败不自动重试。
    - ``create-issue``：定时触发时按 ``task`` 模板建一条 WorkTask（走正常任务流）。

    Absent block = ``run-only`` (backwards compatible: existing workflows are
    plain graph runs). ``task`` is required for create-issue — otherwise the
    mode has nothing to create.
    """
    block = defn.get("autopilot")
    if block is None:
        return
    if not isinstance(block, dict):
        raise WorkflowDefError("autopilot must be an object")
    mode = str(block.get("mode") or "run-only").strip().lower()
    if mode not in AUTOPILOT_MODES:
        raise WorkflowDefError(
            f"autopilot.mode must be one of {AUTOPILOT_MODES}, got {mode!r}"
        )
    if mode == "create-issue":
        task = block.get("task")
        if not isinstance(task, dict) or not task:
            raise WorkflowDefError(
                "autopilot.mode=create-issue requires a non-empty 'task' template"
            )


def validate_end_failure(defn: dict) -> tuple[dict, dict]:
    """Validate the 结束 (end) terminal config — success/failure handling merged.

    ``end`` — the notification: ``{notify_template?, notify_channels?,
    notify_when?, notify_params?}``. Notification reuses the platform's channels
    (``mc_notify_channels``); ``notify_when`` decides when it fires —
    ``success`` (ok/partial only) | ``failed`` (failed only) | ``always``.

    ``failure`` — the failure handling, merged into the end panel: only
    ``{agent_id?}``. A non-null ``agent_id`` = hand the failure context to that
    agent, which investigates and decides whether to re-run.
    """
    end = defn.get("end")
    if end is None:
        end = {}
    if not isinstance(end, dict):
        raise WorkflowDefError("end must be an object")
    channels = end.get("notify_channels")
    if channels is None:
        channels = []
    if not isinstance(channels, list) or any(not isinstance(c, str) or not c.strip() for c in channels):
        raise WorkflowDefError("end.notify_channels must be an array of channel ids (strings)")
    params = end.get("notify_params")
    if params is not None and not isinstance(params, dict):
        raise WorkflowDefError("end.notify_params must be an object")
    template = str(end.get("notify_template") or "")
    if len(template) > MAX_NOTIFY_TEMPLATE_CHARS:
        raise WorkflowDefError(f"end.notify_template too long (max {MAX_NOTIFY_TEMPLATE_CHARS} chars)")
    notify_when = str(end.get("notify_when") or "always").strip().lower()
    if notify_when not in NOTIFY_WHEN:
        raise WorkflowDefError(f"end.notify_when must be one of {NOTIFY_WHEN}")
    end_norm = {
        "notify_template": template,
        "notify_channels": [str(c).strip() for c in channels if str(c).strip()],
        "notify_when": notify_when,
        "notify_params": params if isinstance(params, dict) else {},
    }

    failure = defn.get("failure")
    if failure is None:
        failure = {}
    if not isinstance(failure, dict):
        raise WorkflowDefError("failure must be an object")
    if failure.get("action") is not None:
        raise WorkflowDefError(
            "failure.action no longer exists: whether to notify is decided by "
            "end.notify_when (成功/失败/都通知), and the failure panel only configures "
            "the retry agent (failure.agent_id)"
        )
    agent_id = failure.get("agent_id")
    if agent_id is not None:
        try:
            agent_id = int(agent_id)
        except (TypeError, ValueError):
            raise WorkflowDefError("failure.agent_id must be a number (or null = 不重试)") from None
    failure_norm = {"agent_id": agent_id}
    return end_norm, failure_norm


def _edges_of(defn: dict, by_id: dict[str, dict]) -> list[dict]:
    """Normalized edge list: ``[{source, target, when}]`` with defaults filled."""
    raw = defn.get("edges")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise WorkflowDefError("edges must be an array")
    edges: list[dict] = []
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            raise WorkflowDefError(f"edge #{i} must be an object")
        source = str(e.get("source") or "").strip()
        target = str(e.get("target") or "").strip()
        if source not in by_id:
            raise WorkflowDefError(f"edge #{i}: source {source!r} is not a node")
        if target not in by_id:
            raise WorkflowDefError(f"edge #{i}: target {target!r} is not a node")
        if source == target:
            raise WorkflowDefError(f"edge #{i}: cannot point a node at itself ({source})")
        when = str(e.get("when") or "").strip() or ""
        edges.append({"source": source, "target": target, "when": when})
    return edges


def _ancestors(node_id: str, incoming: dict[str, list[str]]) -> set[str]:
    """Transitive source closure of ``node_id`` along incoming edges.

    Terminates on cycles (``seen``), and may include ``node_id`` itself when it
    is part of a cycle — which is exactly what a retry loop needs: a node inside
    an SCC may reference a peer's previous-iteration output.
    """
    seen: set[str] = set()
    stack = list(incoming.get(node_id, []))
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        stack.extend(incoming.get(nid, []))
    return seen


def validate_prepare(defn: dict) -> None:
    """Validate the optional ``prepare`` (数据准备) section; normalize in place.

    ``prepare`` = run the graph **after** first producing N data rows:
    ``{mode, source, as}``:

    - ``mode``: ``fanout`` (each row = one full independent run) | ``iterate``
      (one run; the downstream body re-runs per row, body outputs collected as
      lists).
    - ``source``: one execution that produces the array — a node-shaped step
      (``kind`` + that kind's params, ``code_run`` / ``http`` / ``run_mcp``) or
      ``account_list`` (``{kind, url}`` = the credential account list for the
      URL — same resolution the account_list trigger uses, metadata only).
    - ``as``: the downstream variable name for the current element (default
      ``item`` → ``$item.field``). Must be an identifier and must not collide
      with a node id, a declared input, or the reserved roots.

    Absent ``prepare`` → no-op (existing definitions behave exactly as before).
    """
    prepare = defn.get("prepare")
    if prepare is None:
        return
    if not isinstance(prepare, dict):
        raise WorkflowDefError("prepare must be an object")
    mode = str(prepare.get("mode") or "").strip().lower()
    if mode not in PREPARE_MODES:
        raise WorkflowDefError(f"prepare.mode must be one of {PREPARE_MODES}, got {mode!r}")
    source = prepare.get("source")
    if not isinstance(source, dict):
        raise WorkflowDefError("prepare.source must be an object")
    kind = str(source.get("kind") or "").strip().lower()
    if kind not in PREPARE_SOURCE_KINDS:
        raise WorkflowDefError(
            f"prepare.source.kind must be one of {PREPARE_SOURCE_KINDS}, got {kind!r}"
        )
    if kind == "code_run" and not str(source.get("code") or "").strip():
        raise WorkflowDefError("prepare.source kind=code_run needs non-empty 'code'")
    if kind == "http" and not str(source.get("url") or "").strip():
        raise WorkflowDefError("prepare.source kind=http needs non-empty 'url'")
    if kind == "run_mcp" and (not str(source.get("service") or "").strip()
                              or not str(source.get("method") or "").strip()):
        raise WorkflowDefError("prepare.source kind=run_mcp needs non-empty 'service' and 'method'")
    if kind == "account_list" and not str(source.get("url") or "").strip():
        raise WorkflowDefError("prepare.source kind=account_list needs non-empty 'url'")
    as_name = str(prepare.get("as") or "item").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", as_name):
        raise WorkflowDefError(f"prepare.as must be a valid identifier, got {as_name!r}")
    if as_name in _VAR_ROOTS:
        raise WorkflowDefError(f"prepare.as {as_name!r} collides with a reserved reference root")
    # 与节点 id / 入参键的碰撞在这里拦下（运行时 vars 根优先于节点，撞了语义会反转）。
    nodes_raw = defn.get("nodes")
    if isinstance(nodes_raw, list):
        for node in nodes_raw:
            if isinstance(node, dict) and str(node.get("id") or "").strip() == as_name:
                raise WorkflowDefError(f"prepare.as {as_name!r} collides with node id {as_name!r}")
    inputs_raw = defn.get("inputs")
    if isinstance(inputs_raw, list):
        for spec in inputs_raw:
            if isinstance(spec, dict) and str(spec.get("key") or "").strip() == as_name:
                raise WorkflowDefError(f"prepare.as {as_name!r} collides with input key {as_name!r}")
    # 归一化：kind 小写、as 缺省补 item —— 引擎与前端读到的都是规范形。
    prepare["mode"] = mode
    prepare["source"]["kind"] = kind
    prepare["as"] = as_name
    return


def validate_def(defn: dict, *, allow_empty: bool = False) -> None:
    """Full static validation of a workflow definition. Raises WorkflowDefError.

    ``allow_empty=True`` lets a node-less shell through — the create-form path
    ("先建壳、再进详情页填节点图") saves ``{nodes: []}`` before any node exists.

    Cycles are **allowed**: the LangGraph engine supports retry loops (SCC
    detection + previous-iteration snapshots). There is no acyclic check here.
    """
    if not isinstance(defn, dict):
        raise WorkflowDefError("definition must be an object")
    inputs = validate_inputs(defn)
    validate_triggers(defn)
    validate_end_failure(defn)
    validate_prepare(defn)
    _validate_autopilot(defn)

    nodes = defn.get("nodes")
    if not isinstance(nodes, list):
        raise WorkflowDefError("definition must have a 'nodes' array")
    if not nodes:
        if allow_empty:
            return
        raise WorkflowDefError("definition must have a non-empty 'nodes' array")

    by_id: dict[str, dict] = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise WorkflowDefError("each node must be an object")
        nid = str(node.get("id") or "").strip()
        if not nid:
            raise WorkflowDefError("every node needs a non-empty 'id'")
        if nid in by_id:
            raise WorkflowDefError(f"duplicate node id: {nid}")
        if nid in _VAR_ROOTS:
            raise WorkflowDefError(f"node id {nid!r} collides with a reserved reference root")
        # 步骤名（中文，必填）：流程图与节点一览都靠它给人看；id 只是机器键。
        if not str(node.get("name") or "").strip():
            raise WorkflowDefError(f"node {nid}: needs a non-empty 'name' (步骤中文名)")
        kind = str(node.get("kind") or "").strip().lower()
        if kind == "foreach":
            raise WorkflowDefError(
                f"node {nid}: kind 'foreach' was removed — use the outer fan-out instead "
                "(triggers[].params.source=account_list + multiple=true, or one run per "
                "input array element)"
            )
        if kind not in NODE_KINDS:
            raise WorkflowDefError(f"node {nid}: unknown kind {kind!r} (expected one of {NODE_KINDS})")
        # Routing moved to edges — a node carrying the old fields is a stale graph.
        if node.get("depends_on") is not None:
            raise WorkflowDefError(f"node {nid}: 'depends_on' no longer exists; routing lives on edges")
        if node.get("when") is not None:
            raise WorkflowDefError(f"node {nid}: 'when' no longer exists; put the condition on the edge")
        by_id[nid] = node

    edges = _edges_of(defn, by_id)
    incoming: dict[str, list[str]] = {}
    for e in edges:
        incoming.setdefault(e["target"], []).append(e["source"])

    # Kind-specific minimum params.
    for nid, node in by_id.items():
        kind = node["kind"]
        for name in _KIND_MIN_PARAMS[kind]:
            if not str(node.get(name) or "").strip():
                raise WorkflowDefError(f"node {nid}: kind={kind} needs a non-empty {name!r}")
        if kind == "cache":
            action = str(node.get("action") or "").strip().lower()
            if action not in _CACHE_ACTIONS:
                raise WorkflowDefError(f"node {nid}: cache action must be one of {_CACHE_ACTIONS}")
            key = str(node.get("key") or "").strip()
            if not key.startswith(CACHE_KEY_PREFIX):
                raise WorkflowDefError(
                    f"node {nid}: cache key must start with the fixed prefix {CACHE_KEY_PREFIX!r} "
                    f"(got {key!r})"
                )
        if kind == "run_session":
            agent = node.get("agent_id")
            if agent not in (None, "", "any") and not str(agent).strip().lstrip("-").isdigit():
                raise WorkflowDefError(f"node {nid}: run_session agent_id must be a number, 'any', or empty")
        if kind == "http":
            method = str(node.get("method") or "GET").strip().upper()
            if method not in _HTTP_METHODS:
                raise WorkflowDefError(f"node {nid}: http method must be one of {list(_HTTP_METHODS)}")
        if kind == "select":
            cases = node.get("cases")
            if cases is None:
                cases = []
            if not isinstance(cases, list):
                raise WorkflowDefError(f"node {nid}: select 'cases' must be an array")
            for i, case in enumerate(cases):
                if not isinstance(case, dict):
                    raise WorkflowDefError(f"node {nid}: select case #{i} must be an object")
                when = case.get("when")
                if when is not None and not isinstance(when, str):
                    raise WorkflowDefError(f"node {nid}: select case #{i} 'when' must be a string")
                if not isinstance(case.get("set"), dict) or not case.get("set"):
                    raise WorkflowDefError(f"node {nid}: select case #{i} needs a non-empty 'set' object")
            if cases and node.get("default") is None:
                raise WorkflowDefError(
                    f"node {nid}: select with cases needs a 'default' "
                    "(no case matched would otherwise yield nothing downstream)"
                )
            if node.get("default") is not None and not isinstance(node.get("default"), dict):
                raise WorkflowDefError(f"node {nid}: select 'default' must be an object")
        if kind == "web":
            op = str(node.get("operation") or "").strip().lower()
            # `fill_credential` needs a credential kind, but its natural field
            # name ``kind`` is the engine's own node-type field (stripped from
            # the param bag), so a workflow uses ``credential_kind`` instead.
            if op == "fill_credential":
                ck = str(node.get(_CREDENTIAL_KIND_FIELD) or "").strip().lower()
                if ck not in ("otp", "password"):
                    raise WorkflowDefError(
                        f"node {nid}: web operation {op!r} needs "
                        f"{_CREDENTIAL_KIND_FIELD!r} = 'otp' | 'password' "
                        "(the field name 'kind' is the node type and cannot carry it)"
                    )
        if kind == "task":
            # WorkTask 节点（docs/refactor/04-task.md）：建任务 → 派会话 → 可选等状态 → 人工门。
            assignee = str(node.get("assignee_type") or "").strip().lower()
            if assignee not in _TASK_ASSIGNEE_TYPES:
                raise WorkflowDefError(
                    f"node {nid}: task assignee_type must be one of {list(_TASK_ASSIGNEE_TYPES)}"
                )
            # wait_for 可选；给了就必须是合法任务状态（人工 gate = in_review）。
            wait_for = str(node.get("wait_for") or "").strip().lower()
            if wait_for and wait_for not in _TASK_WAIT_STATUSES:
                raise WorkflowDefError(
                    f"node {nid}: task wait_for must be one of {list(_TASK_WAIT_STATUSES)} (or empty)"
                )
        if kind == "assign_agent":
            # 平台级：选 agent/环境建会话派活（assignee_type 同 task 口径）。
            at = str(node.get("assignee_type") or "").strip().lower()
            if at and at not in _TASK_ASSIGNEE_TYPES:
                raise WorkflowDefError(
                    f"node {nid}: assign_agent assignee_type must be one of {list(_TASK_ASSIGNEE_TYPES)} (or empty)"
                )
        if kind == "transition_task":
            to_status = str(node.get("to_status") or "").strip().lower()
            if to_status not in _TASK_ALL_STATUSES:
                raise WorkflowDefError(
                    f"node {nid}: transition_task to_status must be one of {list(_TASK_ALL_STATUSES)}"
                )
        if kind == "wait_condition":
            cond = str(node.get("condition") or "").strip().lower()
            if cond not in _WAIT_CONDITIONS:
                raise WorkflowDefError(
                    f"node {nid}: wait_condition condition must be one of {list(_WAIT_CONDITIONS)}"
                )
            # task_status 条件必须带目标状态；time 条件必须带 seconds。
            if cond == "task_status":
                target = str(node.get("target_status") or "").strip().lower()
                if target not in _TASK_ALL_STATUSES:
                    raise WorkflowDefError(
                        f"node {nid}: wait_condition task_status needs target_status in {list(_TASK_ALL_STATUSES)}"
                    )
            if cond == "time" and not node.get("seconds"):
                raise WorkflowDefError(f"node {nid}: wait_condition time needs seconds")
            # task_state_change：等任务离开当前状态（系统工作流的通用等待），
            # 必须带 task_id（与 task_status 同口径）。
            if cond == "task_state_change" and not str(node.get("task_id") or "").strip():
                raise WorkflowDefError(f"node {nid}: wait_condition task_state_change needs task_id")

    # 数据准备元素根名（$<as>）：有 prepare 段时它是合法引用根——fanout/iterate
    # 每遍把该名字绑到当前元素（engine 的 vars 通道），引用校验放行。
    prepare = defn.get("prepare") or {}
    item_root = str(prepare.get("as") or "item") if prepare else None

    # Reference validation: every ref must resolve to a declared input, an
    # ancestor node, or args.
    for nid, node in by_id.items():
        anc = _ancestors(nid, incoming)
        for ref in find_refs(_param_text(node)):
            if ref.root == "args":
                continue
            if ref.root == "input":
                if ref.path and ref.path[0] not in inputs:
                    raise WorkflowDefError(f"node {nid}: reference {ref.text} names an undeclared input")
                continue
            if item_root and ref.root == item_root:
                continue
            if ref.root not in by_id:
                raise WorkflowDefError(f"node {nid}: reference {ref.text} names unknown node {ref.root!r}")
            if ref.root not in anc:
                raise WorkflowDefError(
                    f"node {nid}: reference {ref.text} is not an ancestor "
                    f"(no edge path leads from {ref.root!r})"
                )
            # Schema-path check where the target declared a schema.
            target_schema = by_id[ref.root].get("output_schema")
            if target_schema and ref.path and not _schema_path_ok(target_schema, ref.path):
                raise WorkflowDefError(
                    f"node {nid}: reference {ref.text} — field not in {ref.root!r}.output_schema"
                )

    # Edge ``when`` predicates: refs must resolve against the source's world.
    for i, e in enumerate(edges):
        if not e["when"]:
            continue
        anc = _ancestors(e["source"], incoming) | {e["source"]}
        for ref in find_refs(e["when"]):
            if ref.root in ("args", "input"):
                if ref.root == "input" and ref.path and ref.path[0] not in inputs:
                    raise WorkflowDefError(f"edge #{i}: reference {ref.text} names an undeclared input")
                continue
            if item_root and ref.root == item_root:
                continue
            if ref.root not in by_id:
                raise WorkflowDefError(f"edge #{i}: reference {ref.text} names unknown node {ref.root!r}")
            if ref.root not in anc:
                raise WorkflowDefError(
                    f"edge #{i}: condition may only reference {e['source']!r} or its ancestors"
                )


def node_params(node: dict) -> dict[str, Any]:
    """A node's executor param bag: everything the engine does not own.

    ``select``'s ``when`` predicates are stripped here: they carry bare ``$ref``
    refs in *predicate* grammar, which ``resolve_value`` would try to resolve as
    a string template and choke on. ``run_select`` reads them from the raw node
    instead; only the ``set``/``default`` values are interpolated.
    """
    params = {k: v for k, v in node.items() if k not in _ENGINE_FIELDS}
    if str(node.get("kind") or "") == "select" and isinstance(params.get("cases"), list):
        params["cases"] = [
            {k: v for k, v in (c or {}).items() if k != "when"} for c in params["cases"]
        ]
    return params


# ──────────────────────────────────────────────────────────────────────────────
# Executor protocol / per-node result shape
# ──────────────────────────────────────────────────────────────────────────────

class NodeExecutors(Protocol):
    """The heavy steps the engine delegates. One method per step kind.
    Implementations must be best-effort about their own transport and raise on
    genuine failure."""

    async def run_code_run(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_file_read(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_file_write(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_web(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_mcp(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_session(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_cache(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_http(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_select(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_task(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    # 平台级节点（docs/refactor/03-workflow.md）
    async def run_assign_agent(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_publish_wiki(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_search_kb(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_notify(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_create_subtask(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_transition_task(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_wait_condition(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_wait_review(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...
    async def run_dispatch_task(self, node: dict, ctx: WorkflowContext, params: dict) -> Any: ...


@dataclass
class NodeResult:
    node_id: str
    status: str  # ok | failed | skipped
    output: Any = None
    error: str = ""
    decision: str = ""  # why the node ran/skipped, for replay
    duration_ms: int = 0


def bound_output(value: Any) -> Any:
    """Bound what a node persists: drop oversized blobs to a size note."""
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) <= MAX_NODE_OUTPUT_CHARS:
        return value
    return {
        "_truncated": True,
        "_chars": len(text),
        "preview": text[:MAX_NODE_OUTPUT_CHARS],
    }


# ──────────────────────────────────────────────────────────────────────────────
# Output schema validation (JSON-schema subset — the variable's birth check)
# ──────────────────────────────────────────────────────────────────────────────

def _type_ok(value: Any, declared: Any) -> bool:
    if isinstance(declared, list):
        return any(_type_ok(value, d) for d in declared)
    if declared == "string":
        return isinstance(value, str)
    if declared == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if declared == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if declared == "boolean":
        return isinstance(value, bool)
    if declared == "object":
        return isinstance(value, dict)
    if declared == "array":
        return isinstance(value, list)
    if declared == "null":
        return value is None
    return True


def validate_output(value: Any, schema: dict) -> list[str]:
    """Validate ``value`` against a JSON-schema subset; return error strings."""
    errs: list[str] = []
    _validate_into(value, schema, "$", errs)
    return errs


def _validate_into(value: Any, schema: Any, path: str, errs: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    declared = schema.get("type")
    if declared is not None and not _type_ok(value, declared):
        errs.append(f"{path}: expected {declared}, got {type(value).__name__}")
        return
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: {value!r} not in enum {schema['enum']}")
    if isinstance(value, dict):
        for req in schema.get("required", []) or []:
            if req not in value:
                errs.append(f"{path}: missing required {req!r}")
        props = schema.get("properties") or {}
        for key, sub in props.items():
            if key in value:
                _validate_into(value[key], sub, f"{path}.{key}", errs)
    if isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, el in enumerate(value):
                _validate_into(el, items, f"{path}[{i}]", errs)


__all__ = [
    "NODE_KINDS",
    "CACHE_KEY_PREFIX",
    "INPUT_TYPES",
    "TRIGGER_KINDS",
    "TRIGGER_PARAM_SOURCES",
    "PREPARE_MODES",
    "PREPARE_SOURCE_KINDS",
    "NOTIFY_WHEN",
    "AUTOPILOT_MODES",
    "MAX_NODE_OUTPUT_CHARS",
    "WorkflowDefError",
    "WorkflowContext",
    "NodeExecutors",
    "NodeResult",
    "RefPath",
    "parse_ref",
    "find_refs",
    "interpolate",
    "resolve_value",
    "eval_predicate",
    "validate_def",
    "validate_inputs",
    "coerce_inputs",
    "apply_input_defaults",
    "validate_triggers",
    "validate_end_failure",
    "validate_prepare",
    "validate_output",
    "node_params",
    "bound_output",
]