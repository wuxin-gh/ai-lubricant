/**
 * Agent SSE 事件 → 展示态消息的纯函数归约层。
 *
 * `/agent/conversations/{id}/messages` 的 SSE 每行是一个 JSON 事件；这里把一个
 * 事件不可变地应用到一条 assistant 消息上。抽成独立模块是为了让用户侧 Agent 对话页
 * 与节点终端的 AI 助手面板共用同一套事件语义——两边渲染不同，但「事件怎么改变消息」
 * 必须一致，否则同一个后端流在两个页面会显示出不同的结果。
 */
import type { AgentDisplayMessage } from "./agent-message-list"

export type AgentStreamEvent = Record<string, unknown> & {
  type?: string
  text?: string
  name?: string
  args?: unknown
  data?: unknown
  message?: string
  /** Batch approval command list; single-command approvals may omit it. */
  commands?: unknown[]
  attempt?: number
  max?: number
  reason?: string
  scope?: string
  delay_ms?: number
  subagent_id?: string | number
  subagent_name?: string
  task?: string
  summary?: string
  usage?: {
    prompt_tokens?: number
    completion_tokens?: number
  }
  model?: string
}

/** 一条待管理员裁决的节点命令审批。 */
export interface AgentApprovalRequest {
  confirmationId: string
  toolName: string
  /** 一次审批可能覆盖多条命令（同轮批量授权）；单命令时长度为 1。 */
  commands: string[]
  /** 兼容字段：commands[0] 或后端返回的合并文本。 */
  command: string
  message: string
  nodeId: string
  shellFlavor: string
  commandHash: string
  expiresAt: number
  /** 本地裁决态：提交中 / 已裁决 / 已过期 / 服务重启导致中断。 */
  state: "pending" | "submitting" | "allowed" | "denied" | "expired" | "interrupted"
  error?: string
}

function readCommands(event: Record<string, unknown>): string[] {
  const raw = event.commands
  if (Array.isArray(raw)) {
    const list = raw.map((item) => String(item ?? "").trim()).filter(Boolean)
    if (list.length) return list
  }
  const single = String(event.command ?? "").trim()
  return single ? [single] : []
}

/** 从 `confirmation_required` 事件构造一张审批卡。 */
export function approvalFromEvent(event: AgentStreamEvent): AgentApprovalRequest | null {
  const confirmationId = String(event.confirmation_id ?? "")
  if (!confirmationId) return null
  const commands = readCommands(event as Record<string, unknown>)
  return {
    confirmationId,
    toolName: String(event.tool_name ?? "node_shell_exec"),
    commands,
    command: commands[0] ?? String(event.command ?? ""),
    message: String(event.message ?? ""),
    nodeId: String(event.node_id ?? ""),
    shellFlavor: String(event.shell_flavor ?? "unknown"),
    commandHash: String(event.command_hash ?? ""),
    expiresAt: Number(event.expires_at ?? 0),
    state: "pending",
  }
}

/** 后端 `GET .../approvals` 的一行 → 审批卡（重连后恢复未决审批用）。 */
export function approvalFromRow(row: Record<string, unknown>): AgentApprovalRequest | null {
  const confirmationId = String(row.confirmation_id ?? "")
  if (!confirmationId) return null
  const resolved = String(row.resolved ?? row.status ?? "pending")
  const state: AgentApprovalRequest["state"] = resolved === "allow"
    ? "allowed"
    : resolved === "deny"
      ? "denied"
      : resolved === "timeout"
        ? "expired"
        : resolved === "interrupted"
          ? "interrupted"
          : "pending"
  const commands = readCommands(row)
  return {
    confirmationId,
    toolName: String(row.tool_name ?? "node_shell_exec"),
    commands,
    command: commands[0] ?? String(row.command ?? ""),
    message: String(row.message ?? ""),
    nodeId: String(row.node_id ?? ""),
    shellFlavor: String(row.shell_flavor ?? "unknown"),
    commandHash: String(row.command_hash ?? ""),
    expiresAt: Number(row.expires_at ?? 0),
    state,
  }
}

// 将一个 SSE 事件不可变地应用到某条 assistant 消息。
export const applyAssistantEvent = (
  msg: AgentDisplayMessage,
  event: AgentStreamEvent,
): AgentDisplayMessage => {
  const t = event?.type
  if (t === "retry") {
    return {
      ...msg,
      retry: {
        attempt: Number(event.attempt ?? 0),
        max: Number(event.max ?? 0),
        reason: String(event.reason ?? ""),
        scope: event.scope,
        delayMs: Number(event.delay_ms ?? 0) || undefined,
      },
    }
  }
  if (t === "content") {
    return { ...msg, content: (msg.content ?? "") + (event.text ?? ""), retry: undefined }
  }
  if (t === "tool_call") {
    return {
      ...msg,
      retry: undefined,
      toolCalls: [...msg.toolCalls, { name: String(event.name || "unknown"), args: event.args, status: "running" }],
    }
  }
  if (t === "tool_result") {
    return {
      ...msg,
      toolCalls: msg.toolCalls.map((x) =>
        x.name === event.name && x.status === "running"
          ? { ...x, result: event.data, status: "done" as const }
          : x,
      ),
    }
  }
  if (t === "question") {
    const data = event.data && typeof event.data === "object" ? event.data as Record<string, unknown> : {}
    const question = String(data.question ?? event.message ?? "需要补充信息")
    return { ...msg, content: `${msg.content ? `${msg.content}\n\n` : ""}${question}`, status: "done" as const, retry: undefined }
  }
  if (t === "done") {
    return { ...msg, status: "done" as const, model: event.model || msg.model, retry: undefined }
  }
  if (t === "error") {
    return { ...msg, status: "error" as const, error: String(event.message ?? "出错"), retry: undefined }
  }
  if (t === "subagent_start") {
    return {
      ...msg,
      subagents: [
        ...msg.subagents,
        {
          id: String(event.subagent_id || "subagent"),
          name: String(event.subagent_name || "子 Agent"),
          task: String(event.task || ""),
          status: "running" as const,
          content: "",
          toolCalls: [],
        },
      ],
    }
  }
  if (t === "subagent_end") {
    return {
      ...msg,
      subagents: msg.subagents.map((s) =>
        s.id === String(event.subagent_id)
          ? { ...s, status: "done" as const, summary: event.summary ?? s.summary }
          : s,
      ),
    }
  }
  if (t === "subagent_content") {
    return {
      ...msg,
      subagents: msg.subagents.map((s) =>
        s.id === String(event.subagent_id) ? { ...s, content: (s.content ?? "") + (event.text ?? "") } : s,
      ),
    }
  }
  if (t === "subagent_tool_call") {
    return {
      ...msg,
      subagents: msg.subagents.map((s) =>
        s.id === String(event.subagent_id)
          ? { ...s, toolCalls: [...s.toolCalls, { name: String(event.name || "unknown"), args: event.args, status: "running" as const }] }
          : s,
      ),
    }
  }
  if (t === "subagent_tool_result") {
    return {
      ...msg,
      subagents: msg.subagents.map((s) =>
        s.id === String(event.subagent_id)
          ? {
              ...s,
              toolCalls: s.toolCalls.map((x) =>
                x.name === event.name && x.status === "running"
                  ? { ...x, result: event.data, status: "done" as const }
                  : x,
              ),
            }
          : s,
      ),
    }
  }
  return msg
}
