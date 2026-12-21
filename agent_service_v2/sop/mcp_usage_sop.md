# MCP Usage SOP

## Purpose

分两类处理，别混：

- **平台业务域**（squad/worktask/version/automation/kb/defect/testing/memory，以及
  collab/git/node/agent 等）：方法已升为一级工具，名字是 `<域>_<方法>`
  （如 `memory_propose`、`kb_doc_list`、`automation_run`）。**直接调这些一级工具**，
  不要包 `capability_call`——多一层中转只是污染。
- **外挂/用户自装 MCP 服务**（mail、marketplace-status、issue-workflow 等）：
  它们不是一级工具，经 `capability_call` 按 `<service>.<method>` 调用。

本 SOP 讲外挂 MCP 的发现与调用；平台域直接看 system prompt 里的一级工具即可。

## Discover capabilities

The system prompt's `[Available Capabilities]` section lists bound **external** MCP
services with their available method names and a pointer to each service's SOP
(platform domains are not repeated here — they are first-class tools):

```text
[Available Capabilities]
- mail: mail_info, mail_list, query_messages (SOP: memory/sop/mcp/mail_sop.md)
```

Read a service's SOP body on demand with `file_read("memory/sop/mcp/<service>_sop.md")` to learn its method semantics before first use.

When the conversation has a scene (a browser panel, a marketplace admin chat), the
service that scene exists to drive is hoisted to the **top** of the system prompt
instead, under `[Scene Tools]` plus a `[Scene Capability: <service>]` block holding
its full method and parameter detail. That service is deliberately not repeated in
`[Available Capabilities]` below, so check the scene block first: its detail is
already inline and needs no `file_read`.

## Invoke a capability

```text
capability_call(name="<service>.<method>", args={...})
```

Examples (external MCP only):

```text
capability_call(name="mail.mail_info", args={})
capability_call(name="mail.query_messages", args={"query": "invoice", "limit": 10})
```

Unknown `name` returns `capability_not_found`; a method missing on a service returns an MCP error from that service.

## First use auto-generates a SOP skeleton

The first `capability_call` against an MCP service creates `memory/sop/mcp/<service>_sop.md` with the service name, a list of available methods, and an empty "Experience" section. A short L1 pointer `mcp.<service>` is added so the index stays consistent.

## Distill experience after success

After a verified successful use of an MCP method, submit what mattered — `summary`,
`evidence` (required, cite the tool result), and why it is reusable — via
`memory_propose`. The backend writes the reusable procedure into the service's SOP
(L3) and updates L1, so later turns benefit from prior success.

## Limitations

- MCP services must be bound to the Agent (via its MCP principal) to appear in the index. Unbound services are invisible.
- Authenticated services require a valid token; a 401 at call time is reported as a tool error and does not block the Agent.
- Browser-class MCP services are detected dynamically (capability labels or browser primitives) — the `web` tool routes browser operations to them automatically; do not hardcode a service name.
