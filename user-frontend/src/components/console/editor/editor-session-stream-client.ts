/**
 * Live event stream for one editor session.
 *
 * The node reports a session's runtime frames upstream; the backend bridges them
 * onto a JSON SSE endpoint (`/sessions/{id}/events`) so the browser never has to
 * decode protobuf. This client owns the EventSource lifecycle, reconnection, and
 * the reduction of raw runtime frames into the shared task-detail MessageType so
 * the editor conversation renders identically to the classic task page (agent
 * text / reasoning / tool calls / plan), tracks turn-running state, and surfaces
 * the runtime's context-window usage.
 */

import type { MessageType } from "@/components/console/task/message"
import type { TaskPlan } from "@/components/console/task/task-shared"

export type EditorStreamConnectionState = "connecting" | "connected" | "reconnecting" | "closed"

/**
 * One sub-agent of the running task. Runtime items carry an `agent_id`: empty
 * means the root agent, non-empty means the item belongs to a sub-agent the
 * root spawned. Shape matches AgentSubagentDisplay so the shared SubagentBlock
 * renders it unchanged.
 */
export interface EditorSessionSubAgent {
  id: string
  name: string
  task: string
  status: "running" | "done"
  content: string
  toolCalls: Array<{ name: string; args: unknown; result?: unknown; status: "running" | "done" }>
  summary?: string
}

export interface EditorStreamState {
  messages: MessageType[]
  plan: TaskPlan
  contextUsage: { size: number | null; used: number | null }
  /** Sub-agents seen in this session's stream, in first-seen order. */
  subAgents: EditorSessionSubAgent[]
  /** Confirmation ids the runtime has asked the user to approve and not yet resolved. */
  pendingApprovals: string[]
  connectionState: EditorStreamConnectionState
  /** True while a turn is in flight (between turn started and completed). */
  running: boolean
  /** Terminal error surfaced by the stream, if any. */
  error: string | null
}

interface StreamEvent {
  kind?: string
  event_type?: string
  item_type?: string
  agent_id?: string
  seq?: number
  text?: string
  payload?: unknown
  error?: string
}

const RECONNECT_DELAYS_MS = [500, 1000, 2000, 4000, 8000]

/** Fold a streaming tool call into a sub-agent's tool list, matching by name+order. */
function mergeToolCall(
  existing: EditorSessionSubAgent["toolCalls"],
  next: EditorSessionSubAgent["toolCalls"][number],
): EditorSessionSubAgent["toolCalls"] {
  // Tool calls keyed by name aren't reliable (a sub-agent may call the same
  // tool twice); instead append a fresh running entry, and when the same call
  // arrives again with a result we can't reliably pair it back — so keep it
  // simple: append on new, leave prior running entries as-is. The block is a
  // live snapshot, not a strict log.
  if (!existing.length) return [next]
  // Replace a trailing running entry with the same name to avoid duplicates.
  const last = existing[existing.length - 1]
  if (last.status === "running" && last.name === next.name) {
    return [...existing.slice(0, -1), { ...last, ...next, status: next.result != null ? "done" : "running" }]
  }
  return [...existing, next]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function stringField(item: Record<string, unknown>, ...keys: string[]): string {
  for (const key of keys) {
    const value = item[key]
    if (typeof value === "string" && value) return value
  }
  return ""
}

function confirmationIdOf(payload: StreamEvent): string {
  const direct = (payload as StreamEvent & { confirmation_id?: unknown }).confirmation_id
  if (typeof direct === "string" && direct) return direct
  const body = isRecord(payload.payload) ? payload.payload : {}
  const inner = isRecord(body.event) ? body.event : body
  return stringField(inner, "confirmation_id") || stringField(body, "confirmation_id")
}

/** Map a runtime agent_event item.type onto the shared MessageType.type. */
function messageTypeForItem(itemType: string): MessageType["type"] | null {
  switch (itemType) {
    case "agent_message":
      return "agent_message_chunk"
    case "reasoning":
    case "thinking":
      return "agent_thought_chunk"
    case "command_execution":
    case "mcp_tool_call":
    case "file_change":
    case "web_search":
      return "tool_call"
    default:
      return null
  }
}

/** Human-readable title for tool-call style items. */
function toolTitle(itemType: string, item: Record<string, unknown>): string {
  if (itemType === "command_execution") return stringField(item, "command") || "命令执行"
  if (itemType === "mcp_tool_call") {
    // Both halves can be absent; a bare "/" is worse than the generic label.
    const parts = [stringField(item, "server"), stringField(item, "tool")].filter(Boolean)
    return parts.length ? parts.join("/") : "MCP 调用"
  }
  if (itemType === "file_change") return "文件变更"
  if (itemType === "web_search") return stringField(item, "query") || "联网搜索"
  return itemType
}

/** Pull display text out of a runtime item for text/thought/tool bodies. */
function itemText(itemType: string, item: Record<string, unknown>): string {
  const direct = stringField(item, "text", "message", "content")
  if (direct) return direct
  if (itemType === "command_execution") {
    const output = stringField(item, "aggregated_output", "output")
    return output
  }
  if (itemType === "file_change" && Array.isArray(item.changes)) {
    return item.changes
      .map((change) => (isRecord(change) ? `${String(change.kind)}: ${String(change.path)}` : ""))
      .filter(Boolean)
      .join("\n")
  }
  return ""
}

export class EditorSessionStreamClient {
  private source: EventSource | null = null
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private reconnectAttempts = 0
  private closedByCaller = false
  private state: EditorStreamState = {
    messages: [],
    plan: { entries: [], version: 0 },
    contextUsage: { size: null, used: null },
    subAgents: [],
    pendingApprovals: [],
    connectionState: "closed",
    running: false,
    error: null,
  }

  constructor(
    private readonly url: string,
    private readonly onState: (state: EditorStreamState) => void,
  ) {}

  getState(): EditorStreamState {
    return this.state
  }

  connect(): void {
    this.closedByCaller = false
    this.open()
  }

  /** Optimistically append the message the user just sent. */
  appendUserMessage(text: string): void {
    this.patch({
      messages: [
        ...this.state.messages,
        { id: `user-${this.state.messages.length}-${text.length}`, time: 0, role: "user", type: "user_input", data: { content: text } },
      ],
      running: true,
    })
  }

  close(): void {
    this.closedByCaller = true
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    this.source?.close()
    this.source = null
    this.patch({ connectionState: "closed" })
  }

  private open(): void {
    this.source?.close()
    this.patch({
      connectionState: this.reconnectAttempts > 0 ? "reconnecting" : "connecting",
      error: null,
    })
    const source = new EventSource(this.url, { withCredentials: true })
    this.source = source

    source.onopen = () => {
      this.reconnectAttempts = 0
      this.patch({ connectionState: "connected" })
    }
    source.addEventListener("agent_event", (event) => this.handleEvent(event as MessageEvent))
    source.addEventListener("output", (event) => this.handleEvent(event as MessageEvent))
    source.addEventListener("result", (event) => this.handleEvent(event as MessageEvent))
    source.addEventListener("error", (event) => {
      const data = (event as MessageEvent).data
      if (typeof data === "string" && data) {
        try {
          const parsed = JSON.parse(data) as { message?: string }
          this.patch({ error: parsed.message || "会话事件流出错", running: false })
        } catch {
          this.patch({ error: "会话事件流出错", running: false })
        }
        return
      }
      this.scheduleReconnect()
    })
  }

  private scheduleReconnect(): void {
    if (this.closedByCaller) return
    this.source?.close()
    this.source = null
    const delay = RECONNECT_DELAYS_MS[Math.min(this.reconnectAttempts, RECONNECT_DELAYS_MS.length - 1)]
    this.reconnectAttempts += 1
    this.patch({ connectionState: "reconnecting" })
    this.reconnectTimer = setTimeout(() => this.open(), delay)
  }

  private handleEvent(event: MessageEvent): void {
    let payload: StreamEvent
    try {
      payload = JSON.parse(event.data) as StreamEvent
    } catch {
      return
    }
    if (payload.kind === "result") {
      this.patch({ running: false })
      return
    }
    if (payload.kind === "output") {
      // Raw stdio is noise once structured events are rendered.
      return
    }
    this.handleStructured(payload)
  }

  private handleStructured(payload: StreamEvent): void {
    const type = payload.event_type || ""
    if (type === "confirmation_required") {
      // Runtime is asking the user to approve a command. Track the pending id so
      // the workspace surfaces a red dot until it is resolved.
      const confirmationId = confirmationIdOf(payload)
      if (confirmationId && !this.state.pendingApprovals.includes(confirmationId)) {
        this.patch({ pendingApprovals: [...this.state.pendingApprovals, confirmationId] })
      }
      return
    }
    if (type === "confirmation_resolved" || type === "confirmation_expired") {
      const confirmationId = confirmationIdOf(payload)
      if (confirmationId) {
        this.patch({ pendingApprovals: this.state.pendingApprovals.filter((id) => id !== confirmationId) })
      }
      return
    }
    if (type === "agent_turn_started") {
      this.patch({ running: true })
      return
    }
    if (type === "agent_turn_completed" || type === "result") {
      // A finished turn means no sub-agent can still be working.
      this.patch({
        running: false,
        subAgents: this.state.subAgents.map((agent) => (agent.status === "running" ? { ...agent, status: "done" } : agent)),
      })
      return
    }
    if (type === "error") {
      const message = payload.error || "运行时报告错误"
      this.patch({
        messages: [...this.state.messages, { id: `error-${payload.seq ?? this.state.messages.length}`, time: 0, role: "agent", type: "error_message", data: { text: message } }],
        running: false,
      })
      return
    }
    if (type !== "agent_event") return

    const body = isRecord(payload.payload) ? payload.payload : {}
    const inner = isRecord(body.event) ? body.event : body
    const item = isRecord(inner.item) ? inner.item : null
    if (!item) return

    const itemType = String(item.type || payload.item_type || "")
    // agent_id attributes an item to a sub-agent; empty means the root agent.
    const agentId = stringField(item, "agent_id") || stringField(inner, "agent_id") || payload.agent_id || ""

    // Todo lists drive the plan strip, not the message list.
    if (itemType === "todo_list" && Array.isArray(item.items)) {
      const entries = item.items
        .filter(isRecord)
        .map((entry) => ({ content: stringField(entry, "content", "text"), priority: "", status: stringField(entry, "status") || "pending" }))
        .filter((entry) => entry.content)
      this.patch({ plan: { entries, version: this.state.plan.version + 1 } })
      return
    }

    // Context/token usage frames update the usage indicator.
    const usage = isRecord(item.usage) ? item.usage : (isRecord(inner.usage) ? inner.usage : null)
    if (usage) {
      const size = Number(usage.context_window ?? usage.max_context ?? usage.window ?? this.state.contextUsage.size ?? 0) || this.state.contextUsage.size
      const used = Number(usage.used ?? usage.total_tokens ?? usage.tokens ?? this.state.contextUsage.used ?? 0) || this.state.contextUsage.used
      this.patch({ contextUsage: { size, used } })
    }

    const mappedType = messageTypeForItem(itemType)
    if (!mappedType) return

    const isTool = mappedType === "tool_call"
    const text = itemText(itemType, item)
    if (!isTool && !text) return

    // Sub-agent attribution: items with a non-empty agent_id belong to a
    // sub-agent, not the root agent. Mirror the item into the matching
    // EditorSessionSubAgent (creating one on first sight) and skip the root
    // message list so the root transcript stays focused on the root agent.
    if (agentId) {
      const toolCall = isTool
        ? { name: toolTitle(itemType, item), args: item.input ?? item, result: item.output, status: "running" as const }
        : null
      const subAgents = this.state.subAgents.slice()
      const index = subAgents.findIndex((agent) => agent.id === agentId)
      const existing = index >= 0 ? subAgents[index] : null
      const updated: EditorSessionSubAgent = existing
        ? {
            ...existing,
            status: "running",
            task: existing.task || stringField(item, "task", "goal") || stringField(inner, "task", "goal"),
            content: !isTool && text ? text : existing.content,
            toolCalls: toolCall
              ? mergeToolCall(existing.toolCalls, toolCall)
              : existing.toolCalls,
          }
        : {
            id: agentId,
            name: stringField(item, "agent_name", "name") || stringField(inner, "agent_name", "name") || `子 Agent ${agentId.slice(0, 8)}`,
            task: stringField(item, "task", "goal") || stringField(inner, "task", "goal"),
            status: "running",
            content: !isTool && text ? text : "",
            toolCalls: toolCall ? [toolCall] : [],
          }
      if (index >= 0) subAgents[index] = updated
      else subAgents.push(updated)
      this.patch({ subAgents })
      return
    }

    const id = `item-${String(item.id ?? payload.seq ?? this.state.messages.length)}`
    const data: MessageType["data"] = isTool
      ? { title: toolTitle(itemType, item), content: text, rawInput: item.input ?? item, rawOutput: item.output ?? item }
      : { content: text }

    const message: MessageType = { id, time: 0, role: "agent", type: mappedType, data }
    const existingIndex = this.state.messages.findIndex((m) => m.id === id)
    if (existingIndex >= 0) {
      // Runtime items stream incrementally; replace in place so text grows.
      const messages = this.state.messages.slice()
      messages[existingIndex] = message
      this.patch({ messages })
      return
    }
    this.patch({ messages: [...this.state.messages, message] })
  }

  private patch(next: Partial<EditorStreamState>): void {
    this.state = { ...this.state, ...next }
    this.onState(this.state)
  }
}

export function editorSessionEventsUrl(editorId: string, sessionId: string): string {
  return `/api/v1/users/editors/${encodeURIComponent(editorId)}/sessions/${encodeURIComponent(sessionId)}/events`
}
