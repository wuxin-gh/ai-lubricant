# Workflow SOP

## What a workflow is

A workflow is a **saved, versioned graph** — a user-owned automation, drawn and
edited on the workflow page. You (the agent) can only **launch** an existing
workflow; you cannot create or edit its graph:

- `workflow.list` — every workflow visible to you (latest version each).
- `workflow.get` — one definition in full. `args`: `def_id`, optional `version`.
- `workflow.run` — start a run in the background. `args`: `def_id`, `args` (run
  overrides for the declared custom inputs), optional `version`. Returns a
  `run_id` immediately; poll `workflow.get`-style run endpoints for progress.
  **Do not re-run a workflow you already started** — wait for it.

`workflow.create` / `update` / `delete` no longer exist for you: a workflow is a
user asset, and the graph decides its own execution. If a user needs a new or
changed graph, they draw it on the workflow page.

## The graph: nodes + edges

A definition is `{inputs?, nodes, edges?}`:

- `nodes` — typed steps (below). Each node: `id`, `name` (中文), `kind`,
  the kind's own params, optional `foreach`, optional `output_schema`.
- `edges` — routing. An edge `{source, target, when?}` is active when its
  source succeeded AND `when` holds. A node runs when **at least one** incoming
  edge is active; nodes with no incoming edges run immediately. Branch logic
  lives on edges (the yes/no paths of a gateway), not on nodes.

## Step kinds

| kind | runs | required fields |
|------|------|-----------------|
| `code_run` | shell/python/powershell in the workflow's own workspace | `code` (+ `type`, `timeout`) |
| `file_read` | read a file under the workflow workspace | `path` (+ `start`/`count`/`keyword`) |
| `file_write` | write/append a file under the workflow workspace | `path`, `content` (+ `mode`) |
| `web` | one browser operation (self-selected browser client) | `operation` (+ `client_id`, `url`, `script`, `tab`…) |
| `run_mcp` | one MCP service method call | `service`, `method`, `args` |
| `run_session` | a bounded agent run whose prompt is an SOP-style text | `sop` (+ `agent_id` or `"any"`) |
| `cache` | Redis get/set/delete under the fixed `wf:` key prefix | `action`, `key` (+ `value`, `ttl`) |

Prefer deterministic kinds. Reserve `run_session` for steps that genuinely need
an agent to think or explore; a fixed procedure is `code_run` / `run_mcp` / `web`.

## Inputs: declared, typed `$input.*`

The definition declares an inputs table — `{key, type?, note?}` per entry (the
**declaration**, edited on the 开始 node). `type` is one of `string` (default) /
`number` / `boolean` / `json` / `array`: it decides how the run panel renders the
field and how the value round-trips. Values you pass via `workflow.run`'s `args`
are coerced to the declared type, so `"7"` for a `number` arrives as `7`; a value
that cannot be read as its type fails the run with a clear message. How each
input is *supplied* is a per-launch-method decision (see 启动方式 below): the same
key can come from a cron trigger's account-list sweep or from a manual run's
explicit `args` — which fill the declared inputs directly.

Nodes reference inputs as `$input.key`:

- `{$input.accounts}` inside any string interpolates (a single account when the
  trigger fanned out per-account; the whole list otherwise).
- `"foreach": "$input.accounts"` runs the node once per account, with
  `$item.username` bound per element — the standard per-account fan-out.

Runtime scopes: `$input.*` (declared inputs), `$args.*` (run overrides),
`$node.field` (an upstream node's validated output), `$item.*` (foreach element).
A reference must point at an ancestor (an edge path leads from it), and the
field must exist in that node's `output_schema` — the whole graph is checked at
save time.

## Launch methods (启动方式)

Only **cron** triggers are declared: `triggers: [{id, kind: "cron", cron, label?,
enabled?, params?}]`. `manual` (the UI run button) and `agent` (`workflow.run`)
are implicit — always available, never stored, shown as fixed nodes above「开始」.

Each trigger's `params` decides how the run's inputs are supplied:

- `{source: "custom", value: {...}}` — a static JSON object; each key becomes
  `$input.<key>` (an explicit run-time `args[key]` overrides it key by key).
- `{source: "account_list", url, multiple}` — resolve the credential account
  list matching the URL's site (metadata only, never passwords) into
  `$input.accounts`. `multiple: true` **fans the whole graph out** into one run
  per account (each run's `$input.accounts` = that single account);
  `multiple: false` runs once with the whole array.

Several cron triggers can coexist (a nightly full sweep and an hourly probe of
the same graph, each with its own params). Triggers live in the definition —
they save, export and import with it. A run-time args object overrides a
trigger's custom value key by key; pass `trigger_id` to select which trigger to
launch with.

## Terminal node (结束，含失败处理)

**结束** is the single terminal — its panel merges the notification and the
failure handling:

- **通知** `{notify_template?, notify_channels?, notify_when?}`: reuse the
  platform's channels (`mc_notify_channels`, webhook/钉钉/飞书/站内…); the user
  multi-selects which to deliver to. The template is the message body and
  supports `{$workflow.name}`, `{$workflow.label}`, `{$run.id}`, `{$run.status}`,
  `{$failed.node}`, `{$failed.error}`. `notify_when` decides when it fires —
  `success` (ok/partial only) | `failed` (failed only) | `always` (default).
- **失败处理** `{agent_id?}`: a non-null `agent_id` = on a failed run, hand the
  failure context (failed step, error) to that agent, which investigates and
  decides whether to re-run via `workflow.run` — the workflow never loops on its
  own. Null = no retry. (Whether a failure *notifies* is decided by
  `notify_when`, not here.)

## Conditions on edges

`when` is a small closed grammar, not Python: `$x == 'ok'`, `$x != 1`,
`$x >= 3`, `$x in ['a','b']`, `exists($x)`, plus `not` / `and` / `or`. A
condition may reference the edge's source or its ancestors. A `when` that
cannot be evaluated is treated as not-taken — never fatal.

## cache keys

Cache steps may only touch keys starting with the fixed prefix `wf:` (the editor
remark states it; validation enforces it at save and again at run time). The
platform's global `REDIS_PREFIX_KEY` is added on top, so a stored key reads
`<prefix>:wf:<key>`. Anything outside `wf:` is invisible to workflows.

## Failure semantics

- A node that raises → `failed`; its outgoing edges deactivate; dependents with
  no other active edge → `skipped`; unrelated branches keep running.
- An output violating its `output_schema` → the node fails (this is how you
  catch an agent that ignored your format).

## When to use a workflow at all

Use one when work **fans out across independent units** (N accounts, N pages,
N files) or when a fixed multi-step procedure with branches should run
unattended and repeatably. A single linear task is a plain agent turn — do not
start a one-node workflow.
