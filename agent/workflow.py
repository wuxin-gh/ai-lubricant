"""Workflow engine: definition validation, variable resolution, DAG execution.

A workflow is a **saved, versioned, agent-independent graph**: it belongs to a
user (not an agent), declares its own inputs with typed sources, and draws a
standard workflow graph — typed steps connected by edges, with conditional
routing living on the **edges** (gateway semantics), not on the nodes.

Design commitments, each load-bearing:

- **Agent-independent.** A workflow is owned by ``user_id``; nothing is
  inherited from an agent binding. Every step names its own resources: the
  browser client_ids it may drive, the MCP service+method it calls, the agent
  a ``run_session`` step launches. Executors resolve authorization from the
  run's owner identity, not from any agent.
- **Standard workflow graph.** ``nodes`` + ``edges``. An edge may carry a
  ``when`` predicate; a node runs when **at least one** incoming edge is
  active (its source succeeded and the predicate holds). Routing is a
  property of the transition — the same node can be reached from a yes and a
  no branch — which the old per-node ``when``/``depends_on`` model could not
  express. Node-level ``when``/``depends_on`` are rejected at save time.
- **Declarative, statically validated.** The whole graph is checked before a
  run starts — unique ids, acyclic edges, declared inputs, and every ``$ref``
  resolving to an *ancestor* node's declared ``output_schema`` field. A graph
  that references a variable it cannot see is rejected at save time.
- **Typed steps.** Seven step kinds — ``code_run`` / ``file_read`` /
  ``file_write`` / ``web`` / ``run_mcp`` / ``run_session`` / ``cache``. The
  engine treats each node's extra fields as opaque params (deep-resolved
  against the context) and delegates to an executor; it only knows the kind's
  *minimum* required params for static validation.
- **Variables are validated outputs.** ``$node.field`` is legal only because
  ``node`` declared ``output_schema`` containing ``field``, and the node's
  actual output passed that schema at run time.
- **Failures localize.** A failed node deactivates its outgoing edges; an
  unrelated branch keeps running. A ``when`` that cannot be evaluated is
  simply not taken — it never throws and never takes down the graph.

Inputs have **sources**: ``custom`` is a static value (overridable per run
via ``args``), ``account_list`` resolves at run start to the credential
account list matching a URL — account metadata only, never passwords.

Launch methods (``triggers``) declare how a workflow is *started* — ``manual``
(the UI run button), ``cron`` (scheduled; each trigger carries its own cron
expression and args), ``agent`` (launched from ``workflow.run``). Each trigger's
``args`` become the run's base ``$args.*``; an explicitly-passed args object
overrides them key by key. The same graph thus behaves differently per launch
method (a nightly full sweep vs an ad-hoc probe) without duplicating it.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

from loguru import logger

# Step kinds. Each kind maps to one executor; the engine only knows the
# minimum required params (for static validation) and treats the rest as an
# opaque, context-resolved param bag.
NODE_KINDS = ("code_run", "file_read", "file_write", "web", "run_mcp", "run_session", "cache")
# The only cache keys a workflow may touch start with this prefix (the remark
# in the editor states it; the store layer enforces it again at run time).
CACHE_KEY_PREFIX = "wf:"
# Input declaration types (入参类型): how the run panel renders the field and
# how the typed value round-trips. ``account_list`` inputs are array-typed.
INPUT_TYPES = ("string", "number", "boolean", "json", "array")
# Launch-method kinds (启动方式): only ``cron`` is user-declared. ``manual``
# (the UI run button) and ``agent`` (launched via workflow.run) are implicit —
# always available, never stored, drawn as fixed nodes above「开始」.
TRIGGER_KINDS = ("cron",)
# Trigger param sources: how a trigger supplies the run's inputs.
# ``agent`` = the launching agent passes them (``value`` is a fallback for the
# unattended cron fire); ``custom`` = a static JSON value merged into $args;
# ``account_list`` = resolve the credential account list matching a URL
# (metadata only, never passwords).
TRIGGER_PARAM_SOURCES = ("agent", "custom", "account_list")
# When the 结束 notification fires (通知时机). Failure retry is configured
# separately (failure.agent_id), so notification timing lives only here now.
NOTIFY_WHEN = ("success", "failed", "always")
# Cap on a notification template (chars) — a runaway template is a bug, not data.
MAX_NOTIFY_TEMPLATE_CHARS = 2000
# Node fields the engine owns; everything else on a node is that kind's params.
_ENGINE_FIELDS = frozenset({"id", "name", "kind", "foreach", "output_schema", "position", "note", "description"})
# Default cap on concurrent nodes in one topological layer.
DEFAULT_MAX_PARALLEL = 8
# Bounded output size per node stored in the run record (chars); large payloads
# are the caller's job to spill, the engine only bounds what it persists.
MAX_NODE_OUTPUT_CHARS = 20000


class WorkflowDefError(ValueError):
    """A workflow definition failed static validation."""


# ──────────────────────────────────────────────────────────────────────────────
# Reference grammar: $args.x | $input.x | $node.field | $item.field | $node
# ──────────────────────────────────────────────────────────────────────────────

_REF_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)((?:\.[A-Za-z0-9_]+)*)")
# Template interpolation: {...} where ... is a $ref (allows a bare ref in a
# string, e.g. "account {$item.account}").
_TEMPLATE_RE = re.compile(r"\{(\$[^{}]+)\}")

# Reference roots that are not node ids.
_VAR_ROOTS = ("args", "input", "item")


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
    finished node's output."""
    inputs: dict[str, Any] = field(default_factory=dict)
    args: dict[str, Any] = field(default_factory=dict)
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Current foreach element (set while expanding a foreach node).
    item: Any = None

    def resolve(self, ref: RefPath) -> Any:
        """Resolve a reference, raising :class:`WorkflowDefError` on a bad path."""
        if ref.root == "args":
            cur: Any = self.args
        elif ref.root == "input":
            cur = self.inputs
        elif ref.root == "item":
            cur = self.item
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
        return {"inputs": self.inputs, "args": self.args, "nodes": self.nodes}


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
}

_CACHE_ACTIONS = ("get", "set", "delete")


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
    then illegal). Each entry is ``{key, type?, note?}`` — a **declaration** of
    what the workflow expects (the 入参说明 the 开始 node edits). ``type`` drives
    how the run panel renders the field and how the value round-trips (a string
    the user typed stays a string, a number stays a number).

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
        out[key] = {"key": key, "type": type_, "note": str(spec.get("note") or "")}
    return out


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
        if t == "string":
            out[key] = raw if isinstance(raw, str) else str(raw)
        elif t == "number":
            if isinstance(raw, bool):
                raise WorkflowDefError(f"input {key!r}: expected a number, got a boolean")
            if isinstance(raw, (int, float)):
                out[key] = raw
            else:
                try:
                    s = str(raw).strip()
                    out[key] = int(s) if re.fullmatch(r"[+-]?\d+", s) else float(s)
                except ValueError:
                    raise WorkflowDefError(f"input {key!r}: expected a number, got {raw!r}") from None
        elif t == "boolean":
            if isinstance(raw, bool):
                out[key] = raw
            elif str(raw).strip().lower() in ("true", "1", "yes", "on"):
                out[key] = True
            elif str(raw).strip().lower() in ("false", "0", "no", "off"):
                out[key] = False
            else:
                raise WorkflowDefError(f"input {key!r}: expected a boolean, got {raw!r}")
        elif t == "json":
            out[key] = raw
        elif t == "array":
            if isinstance(raw, list):
                out[key] = raw
            elif isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    raise WorkflowDefError(f"input {key!r}: expected a JSON array") from None
                if not isinstance(parsed, list):
                    raise WorkflowDefError(f"input {key!r}: expected a JSON array")
                out[key] = parsed
            else:
                raise WorkflowDefError(f"input {key!r}: expected a JSON array, got {type(raw).__name__}")
        else:  # unreachable — validate_inputs already rejected the type
            out[key] = raw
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
        扇出 N 遍，每条 run 的 ``$input.accounts`` = 单个账号；false = 一条 run，
        ``$input.accounts`` = 数组)
      - ``custom`` → ``value`` (a JSON object merged into ``$args``; an
        explicitly-passed args still overrides key by key)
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
                f"trigger {tid!r}: unknown kind {kind!r} (only {TRIGGER_KINDS} is declared — "
                f"manual/agent 启动是隐式的，不用配置)"
            )
        cron = str(spec.get("cron") or "").strip()
        if not cron:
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


def validate_end_failure(defn: dict) -> tuple[dict, dict]:
    """Validate the 结束 (end) terminal config — success/failure handling merged.

    ``end`` — the notification: ``{notify_template?, notify_channels?,
    notify_when?, notify_params?}``. Notification reuses the platform's channels
    (``mc_notify_channels``); ``notify_when`` decides when it fires —
    ``success`` (ok/partial only) | ``failed`` (failed only) | ``always``
    (default: both). The template is the message body (supports the
    ``{$workflow.*}``/``{$run.*}``/``{$failed.*}`` placeholders).

    ``failure`` — the failure handling, merged into the end panel: only
    ``{agent_id?}``. A non-null ``agent_id`` = hand the failure context to that
    agent, which investigates and decides whether to re-run (the workflow does
    not loop). Null/absent = no retry. The old ``action`` field is rejected —
    notification timing lives in ``notify_when`` now.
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
    """Transitive source closure of ``node_id`` along incoming edges."""
    seen: set[str] = set()
    stack = list(incoming.get(node_id, []))
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        stack.extend(incoming.get(nid, []))
    return seen


def validate_def(defn: dict, *, allow_empty: bool = False) -> None:
    """Full static validation of a workflow definition. Raises WorkflowDefError.

    ``allow_empty=True`` lets a node-less shell through — the create-form path
    ("先建壳、再进详情页填节点图") saves ``{nodes: []}`` before any node exists.
    Update and run never pass it, so an empty graph can never be saved-as-real
    or executed; only the initial draft shell is tolerated.
    """
    if not isinstance(defn, dict):
        raise WorkflowDefError("definition must be an object")
    inputs = validate_inputs(defn)
    validate_triggers(defn)
    validate_end_failure(defn)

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
    _check_acyclic(incoming, set(by_id))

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

    # Reference validation: every ref must resolve to a declared input, an
    # ancestor node (or args/item).
    for nid, node in by_id.items():
        anc = _ancestors(nid, incoming)
        for ref in find_refs(_param_text(node)):
            if ref.root == "item":
                if not node.get("foreach") and not _in_foreach_scope(nid, incoming, by_id):
                    raise WorkflowDefError(f"node {nid}: uses $item but is not inside a foreach")
                continue
            if ref.root == "args":
                continue
            if ref.root == "input":
                if ref.path and ref.path[0] not in inputs:
                    raise WorkflowDefError(f"node {nid}: reference {ref.text} names an undeclared input")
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
            if ref.root in ("args", "item", "input"):
                if ref.root == "input" and ref.path and ref.path[0] not in inputs:
                    raise WorkflowDefError(f"edge #{i}: reference {ref.text} names an undeclared input")
                continue
            if ref.root not in by_id:
                raise WorkflowDefError(f"edge #{i}: reference {ref.text} names unknown node {ref.root!r}")
            if ref.root not in anc:
                raise WorkflowDefError(
                    f"edge #{i}: condition may only reference {e['source']!r} or its ancestors"
                )


def _in_foreach_scope(node_id: str, incoming: dict[str, list[str]], by_id: dict[str, dict]) -> bool:
    """True if any ancestor is a foreach node (so $item is meaningful)."""
    for anc in _ancestors(node_id, incoming):
        if by_id[anc].get("foreach"):
            return True
    return False


def _check_acyclic(incoming: dict[str, list[str]], node_ids: set[str]) -> None:
    """DFS over the edge graph; a back edge to a visiting node is a cycle."""
    state: dict[str, int] = {}  # 0=visiting, 1=done

    def visit(nid: str) -> None:
        s = state.get(nid)
        if s == 1:
            return
        if s == 0:
            raise WorkflowDefError(f"cycle detected involving node {nid!r}")
        state[nid] = 0
        for src in incoming.get(nid, []):
            visit(src)
        state[nid] = 1

    for nid in node_ids:
        visit(nid)


def topo_layers(defn: dict) -> list[list[str]]:
    """Node ids grouped into dependency layers (each layer may run in parallel)."""
    by_id = {n["id"]: n for n in defn["nodes"]}
    incoming: dict[str, list[str]] = {}
    for e in _edges_of(defn, by_id):
        incoming.setdefault(e["target"], []).append(e["source"])
    done: set[str] = set()
    layers: list[list[str]] = []
    remaining = set(by_id)
    while remaining:
        layer = sorted(nid for nid in remaining if all(d in done for d in incoming.get(nid, [])))
        if not layer:
            raise WorkflowDefError("dependency cycle prevents scheduling")
        layers.append(layer)
        done.update(layer)
        remaining.difference_update(layer)
    return layers


def node_params(node: dict) -> dict[str, Any]:
    """A node's executor param bag: everything the engine does not own."""
    return {k: v for k, v in node.items() if k not in _ENGINE_FIELDS}


# ──────────────────────────────────────────────────────────────────────────────
# Node executors (dependency-injected)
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


@dataclass
class NodeResult:
    node_id: str
    status: str  # ok | failed | skipped
    output: Any = None
    error: str = ""
    decision: str = ""  # which edge/foreach path was taken, for replay
    duration_ms: int = 0


def _bound_output(value: Any) -> Any:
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


class WorkflowRunner:
    """Executes a validated definition against a context, one layer at a time."""

    def __init__(
        self,
        defn: dict,
        *,
        executors: NodeExecutors,
        max_parallel: int = DEFAULT_MAX_PARALLEL,
        on_node_done: Optional[Callable[[NodeResult], Awaitable[None]]] = None,
    ) -> None:
        validate_def(defn)
        self.defn = defn
        self.by_id = {n["id"]: n for n in defn["nodes"]}
        self.edges = _edges_of(defn, self.by_id)
        self.incoming: dict[str, list[dict]] = {}
        for e in self.edges:
            self.incoming.setdefault(e["target"], []).append(e)
        self.executors = executors
        self.max_parallel = max(1, int(max_parallel))
        self.on_node_done = on_node_done
        self.results: dict[str, NodeResult] = {}

    async def run(self, ctx: WorkflowContext) -> dict[str, Any]:
        """Run every node; return ``{status, nodes, context}``.

        ``status`` is ``ok`` when all nodes succeeded, ``partial`` when at least
        one failed/was skipped but the run completed, ``failed`` when every
        reachable node failed.
        """
        for layer in topo_layers(self.defn):
            sem = asyncio.Semaphore(self.max_parallel)

            async def _one(nid: str) -> None:
                async with sem:
                    res = await self._run_node(nid, ctx)
                self.results[nid] = res
                # Publish the node's output into the shared context so downstream
                # nodes can resolve ``$nid...`` references. Written AFTER the node
                # completes so a sibling never reads a half-built value; a foreach
                # node writes its collected list, not the per-item value.
                ctx.nodes[nid] = {"status": res.status, "output": res.output}
                if self.on_node_done:
                    try:
                        await self.on_node_done(res)
                    except Exception:  # noqa: BLE001 - logging must not break the run
                        logger.debug("[workflow] on_node_done failed for %s", nid, exc_info=True)

            await asyncio.gather(*[_one(nid) for nid in layer])

        statuses = {r.status for r in self.results.values()}
        if statuses <= {"ok"}:
            overall = "ok"
        elif statuses == {"failed", "skipped"}:
            overall = "failed"
        else:
            overall = "partial"
        return {
            "status": overall,
            "nodes": {nid: _result_dict(r) for nid, r in self.results.items()},
            "context": ctx.snapshot(),
        }

    async def _run_node(self, nid: str, ctx: WorkflowContext) -> NodeResult:
        import time
        node = self.by_id[nid]
        started = time.monotonic()

        # Gate 1: edge activation. A node with incoming edges runs when at
        # least one edge is active (source ok + predicate holds); a node with
        # no incoming edges is a root and always runs. A predicate that cannot
        # be evaluated is simply not taken (never fatal).
        incoming = self.incoming.get(nid) or []
        if incoming:
            active = False
            reasons: list[str] = []
            for e in incoming:
                dep_res = self.results.get(e["source"])
                if dep_res is None or dep_res.status != "ok":
                    reasons.append(f"{e['source']} not ok")
                    continue
                if e["when"]:
                    try:
                        taken = eval_predicate(e["when"], ctx)
                    except WorkflowDefError as exc:
                        logger.warning("[workflow] edge %s->%s when %r not evaluable: %s",
                                       e["source"], nid, e["when"], exc)
                        taken = False
                    if not taken:
                        reasons.append(f"when {e['when']!r} = false")
                        continue
                active = True
                break
            if not active:
                return NodeResult(nid, "skipped", decision="; ".join(reasons) or "no active edge",
                                  duration_ms=_ms(started))

        # foreach: expand over a referenced list, one element per child run.
        if node.get("foreach"):
            return await self._run_foreach(nid, node, ctx, started)

        try:
            output = await self._dispatch(node, ctx, item=None)
        except Exception as exc:  # noqa: BLE001 - a node failure is data, not a crash
            logger.warning("[workflow] node %s failed: %s", nid, exc)
            return NodeResult(nid, "failed", error=f"{type(exc).__name__}: {exc}",
                              duration_ms=_ms(started))
        return NodeResult(nid, "ok", output=_bound_output(output),
                          duration_ms=_ms(started))

    async def _run_foreach(self, nid: str, node: dict, ctx: WorkflowContext, started: float) -> NodeResult:
        """Run the node once per element of the ``foreach`` collection."""
        try:
            items = ctx.resolve_str(str(node["foreach"]))
        except WorkflowDefError as exc:
            return NodeResult(nid, "failed", error=f"foreach resolve: {exc}", duration_ms=_ms(started))
        if not isinstance(items, list):
            return NodeResult(nid, "failed", error="foreach target is not a list", duration_ms=_ms(started))

        sem = asyncio.Semaphore(self.max_parallel)
        outputs: list[Any] = [None] * len(items)

        async def _item(i: int, element: Any) -> None:
            async with sem:
                try:
                    outputs[i] = await self._dispatch(node, ctx, item=element)
                except Exception as exc:  # noqa: BLE001 - per-item failure → null
                    logger.warning("[workflow] node %s item %d failed: %s", nid, i, exc)
                    outputs[i] = None

        await asyncio.gather(*[_item(i, el) for i, el in enumerate(items)])
        ok_count = sum(1 for o in outputs if o is not None)
        status = "ok" if ok_count == len(items) else ("failed" if ok_count == 0 else "ok")
        return NodeResult(
            nid, status, output=_bound_output(outputs),
            decision=f"foreach over {len(items)} items ({ok_count} ok)",
            duration_ms=_ms(started),
        )

    async def _dispatch(self, node: dict, ctx: WorkflowContext, item: Any) -> Any:
        """Resolve a node's params against the context and run its executor."""
        kind = node["kind"].lower()
        # A foreach element is scoped to this node only.
        scoped = WorkflowContext(inputs=ctx.inputs, args=ctx.args, nodes=ctx.nodes, item=item)
        params = resolve_value(node_params(node), scoped)
        ex = self.executors
        if kind == "code_run":
            out = await ex.run_code_run(node, scoped, params)
        elif kind == "file_read":
            out = await ex.run_file_read(node, scoped, params)
        elif kind == "file_write":
            out = await ex.run_file_write(node, scoped, params)
        elif kind == "web":
            out = await ex.run_web(node, scoped, params)
        elif kind == "run_mcp":
            out = await ex.run_mcp(node, scoped, params)
        elif kind == "run_session":
            out = await ex.run_session(node, scoped, params)
        elif kind == "cache":
            out = await ex.run_cache(node, scoped, params)
        else:  # pragma: no cover - validate_def rejects unknown kinds
            raise WorkflowDefError(f"unhandled node kind: {kind}")

        # Output schema validation (deterministic gate — the variable's birth check).
        schema = node.get("output_schema")
        if schema:
            errs = validate_output(out, schema)
            if errs:
                raise WorkflowDefError(f"output_schema violated: {'; '.join(errs)}")
        return out


def _ms(started: float) -> int:
    import time
    return int((time.monotonic() - started) * 1000)


def _result_dict(r: NodeResult) -> dict[str, Any]:
    return {
        "status": r.status,
        "output": r.output,
        "error": r.error,
        "decision": r.decision,
        "duration_ms": r.duration_ms,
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
    "coerce_inputs",
    "TRIGGER_KINDS",
    "TRIGGER_PARAM_SOURCES",
    "NOTIFY_WHEN",
    "WorkflowDefError",
    "WorkflowContext",
    "WorkflowRunner",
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
    "validate_triggers",
    "validate_end_failure",
    "validate_output",
    "topo_layers",
    "node_params",
]
