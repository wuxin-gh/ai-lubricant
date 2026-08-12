/**
 * 通用 Agent 对话组件。
 *
 * 一个组件承载 Agent 选择、消息流（SSE）、清空、停止、审批裁决和空状态；
 * 不同宿主页通过入参提供上下文与扩展行为：
 * - 市场页（悬浮浮窗）：非受控，不传 messages/terminalContext/onApproval；
 * - 节点终端页：受控 messages（跨 tab 不丢）+ initialConversationId + onConversationIdChange
 *   持久化 + getTerminalContext 注入 cwd/terminal_id/recent_lines。
 *
 * 事件归约复用 agent-stream-events.ts 的 applyAssistantEvent，渲染复用
 * AgentMessageList；不再在各宿主页各写一份 SSE 循环与 reducer。
 */
import { useCallback, useEffect, useRef, useState } from "react"
import { Bot, Eraser, Send, Square } from "lucide-react"
import { toast } from "sonner"
import {
  abortConversation,
  createConversation,
  resolveApproval,
  sendMessageStream,
  type AgentInstance,
} from "@/api/agentClient"
import {
  AgentMessageList,
  type AgentDisplayMessage,
} from "@/components/console/agent/agent-message-list"
import {
  applyAssistantEvent,
  approvalFromEvent,
  type AgentApprovalRequest,
  type AgentStreamEvent,
} from "@/components/console/agent/agent-stream-events"
import { Button } from "@/components/ui/button"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Spinner } from "@/components/ui/spinner"
import { Textarea } from "@/components/ui/textarea"

const makeId = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`

export interface AgentConversationProps {
  agents: AgentInstance[]
  selectedAgentId: number | null
  onSelectedAgentIdChange: (id: number | null) => void
  /** 受控会话 id：提供则宿主持有（终端从 localStorage 恢复后能同步进来）；不提供则组件内部 state。 */
  conversationId?: string | null
  /** 初始会话 id：仅非受控时用于首挂种子。 */
  initialConversationId?: string | null
  /** 会话 id 变化（创建/清空）时通知宿主持久化。 */
  onConversationIdChange?: (id: string | null) => void
  /** 受控消息：提供则宿主持有（终端跨 tab 不丢）；不提供则组件内部 state。 */
  messages?: AgentDisplayMessage[]
  onMessagesChange?: React.Dispatch<React.SetStateAction<AgentDisplayMessage[]>>
  /** 新建会话的宿主上下文（终端传 node_id/title；市场页不传）。 */
  getCreateConversationPayload?: () => {
    title?: string
    node_id?: string
  }
  /** 终端上下文：发送时实时调用取最新 cwd/terminal_id/recent_lines。 */
  getTerminalContext?: () => {
    cwd?: string
    terminalId?: string
    recentLines?: string[]
  }
  /** 空状态文案。 */
  emptyHint?: { title: string; desc: string }
  placeholder?: string
  /** 终端 agentCommand 运行时锁输入。 */
  inputDisabled?: boolean
  /** 是否显示 Agent 选择器（默认 true；完整页用侧栏可传 false）。 */
  showAgentSelector?: boolean
  /** 宿主注入的输入区快捷操作，显示在 Agent 选择器右侧。 */
  composerActions?: React.ReactNode
  /** done 事件的 token usage 回调（完整页徽章用）。 */
  onUsage?: (prompt: number, completion: number) => void
  className?: string
}

export function AgentConversation({
  agents,
  selectedAgentId,
  onSelectedAgentIdChange,
  conversationId: controlledConversationId,
  initialConversationId = null,
  onConversationIdChange,
  messages: controlledMessages,
  onMessagesChange,
  getCreateConversationPayload,
  getTerminalContext,
  emptyHint,
  placeholder = "输入消息，Enter 发送，Shift+Enter 换行",
  inputDisabled = false,
  showAgentSelector = true,
  composerActions,
  onUsage,
  className,
}: AgentConversationProps) {
  const [internalMessages, setInternalMessages] = useState<AgentDisplayMessage[]>([])
  const [internalConversationId, setInternalConversationId] = useState<string | null>(initialConversationId)
  const [input, setInput] = useState("")
  const [loading, setLoading] = useState(false)
  const abortRef = useRef<(() => void) | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  const messages = controlledMessages ?? internalMessages
  const setMessages: React.Dispatch<React.SetStateAction<AgentDisplayMessage[]>> =
    onMessagesChange ?? setInternalMessages

  const conversationId = controlledConversationId !== undefined ? controlledConversationId : internalConversationId

  const updateConversationId = useCallback((id: string | null) => {
    if (controlledConversationId === undefined) setInternalConversationId(id)
    onConversationIdChange?.(id)
  }, [controlledConversationId, onConversationIdChange])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" })
  }, [messages])

  useEffect(() => () => abortRef.current?.(), [])

  // 审批过期：每秒把到期 pending 翻成 expired。
  useEffect(() => {
    const timer = setInterval(() => {
      const now = Date.now()
      setMessages((prev) => {
        let changed = false
        const next = prev.map((message) => {
          if (!message.approvals?.some((item) => item.state === "pending" && item.expiresAt > 0 && item.expiresAt <= now)) {
            return message
          }
          changed = true
          return {
            ...message,
            approvals: message.approvals.map((item) => (
              item.state === "pending" && item.expiresAt > 0 && item.expiresAt <= now
                ? { ...item, state: "expired" as const }
                : item
            )),
          }
        })
        return changed ? next : prev
      })
    }, 1000)
    return () => clearInterval(timer)
  }, [setMessages])

  const selectedAgent = agents.find((agent) => agent.id === selectedAgentId) || null
  const agentReady = Boolean(selectedAgent?.main_api_key_id && (selectedAgent.main_model || selectedAgent.model))

  const resolveApprovalFn = useCallback(async (approval: AgentApprovalRequest, result: "allow" | "deny") => {
    if (approval.state !== "pending") return
    const convId = conversationId
    if (!convId) return
    const key = approval.confirmationId
    const mutate = (transform: (item: AgentApprovalRequest) => AgentApprovalRequest) =>
      setMessages((prev) => prev.map((message) => {
        if (!message.approvals?.some((item) => item.confirmationId === key)) return message
        return {
          ...message,
          approvals: message.approvals.map((item) => item.confirmationId === key ? transform(item) : item),
        }
      }))
    mutate((item) => ({ ...item, state: "submitting", error: undefined }))
    try {
      await resolveApproval(convId, approval.confirmationId, result, approval.commandHash)
      mutate((item) => ({ ...item, state: result === "allow" ? "allowed" : "denied" }))
    } catch (error) {
      mutate((item) => ({
        ...item,
        state: "pending",
        error: error instanceof Error ? error.message : String(error),
      }))
    }
  }, [conversationId, setMessages])

  const handleStop = useCallback(() => {
    abortRef.current?.()
    abortRef.current = null
    setLoading(false)
    const convId = conversationId
    if (convId) void abortConversation(convId).catch(() => {})
  }, [conversationId])

  const handleClear = useCallback(() => {
    abortRef.current?.()
    abortRef.current = null
    setLoading(false)
    const convId = conversationId
    if (convId) void abortConversation(convId).catch(() => {})
    setMessages([])
    updateConversationId(null)
  }, [conversationId, setMessages, updateConversationId])

  const handleSend = useCallback(async () => {
    const content = input.trim()
    if (!content || loading || !selectedAgentId || !agentReady) return
    let convId = conversationId
    if (!convId) {
      try {
        const conv = await createConversation({
          agent_id: selectedAgentId,
          ...getCreateConversationPayload?.(),
        })
        convId = conv.id
        updateConversationId(conv.id)
      } catch (error) {
        toast.error(error instanceof Error ? error.message : String(error))
        return
      }
    }
    setInput("")
    const userMsg: AgentDisplayMessage = {
      id: makeId(),
      role: "user",
      content,
      status: "done",
      createdAt: new Date().toISOString(),
      toolCalls: [],
      subagents: [],
    }
    const assistantId = makeId()
    const assistantMsg: AgentDisplayMessage = {
      id: assistantId,
      role: "assistant",
      content: "",
      status: "streaming",
      createdAt: new Date().toISOString(),
      toolCalls: [],
      subagents: [],
    }
    setMessages((prev) => [...prev, userMsg, assistantMsg])
    setLoading(true)

    const applyEvent = (event: AgentStreamEvent) => {
      if (event.type === "confirmation_required") {
        const approval = approvalFromEvent(event)
        if (approval) {
          setMessages((prev) => prev.map((message) => (
            message.id === assistantId
              ? { ...message, approvals: [...(message.approvals || []), approval] }
              : message
          )))
        }
        return
      }
      if (event.type === "done") {
        const prompt = event.usage?.prompt_tokens
        const completion = event.usage?.completion_tokens
        if (
          typeof prompt === "number" && Number.isFinite(prompt) && prompt >= 0 &&
          typeof completion === "number" && Number.isFinite(completion) && completion >= 0
        ) {
          onUsage?.(prompt, completion)
        }
      }
      setMessages((prev) => prev.map((message) => (
        message.id === assistantId
          ? applyAssistantEvent({ ...message, approvals: message.approvals || [] }, event)
          : message
      )))
    }

    try {
      const ctx = getTerminalContext?.()
      const { response, abort } = sendMessageStream(convId, content, undefined, ctx ? {
        cwd: ctx.cwd,
        terminal_id: ctx.terminalId,
        recent_lines: ctx.recentLines,
      } : undefined)
      abortRef.current = abort
      const resp = await response
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`)
      const reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ""
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split("\n")
        buffer = lines.pop() || ""
        for (const line of lines) {
          const trimmed = line.trim()
          if (!trimmed.startsWith("data:")) continue
          const payload = trimmed.slice(5).trim()
          if (!payload || payload === "[DONE]") continue
          try {
            applyEvent(JSON.parse(payload) as AgentStreamEvent)
          } catch {
            // 忽略半截 SSE 行，等下一个完整事件。
          }
        }
      }
      setMessages((prev) => prev.map((message) => (
        message.id === assistantId && message.status === "streaming" ? { ...message, status: "done" as const } : message
      )))
    } catch (error) {
      const text = error instanceof Error ? error.message : String(error)
      setMessages((prev) => prev.map((message) => (
        message.id === assistantId ? { ...message, status: "error" as const, error: text } : message
      )))
    } finally {
      setLoading(false)
      abortRef.current = null
    }
  }, [input, loading, selectedAgentId, agentReady, conversationId, getCreateConversationPayload, getTerminalContext, onUsage, setMessages, updateConversationId])

  const hasMessages = messages.length > 0
  const canSend = !loading && !inputDisabled && Boolean(selectedAgentId) && agentReady && input.trim().length > 0

  return (
    <div className={`flex min-h-0 flex-1 flex-col ${className ?? ""}`}>
      <ScrollArea className="min-h-0 flex-1">
        <div className="flex w-full flex-col gap-4 px-2 py-4">
          {hasMessages ? (
            <AgentMessageList messages={messages} onApproval={resolveApprovalFn} />
          ) : (
            <div className="flex min-h-60 flex-col items-center justify-center gap-3 text-center text-muted-foreground">
              <div className="flex size-12 items-center justify-center rounded-2xl bg-primary/10 text-primary">
                <Bot className="size-6" />
              </div>
              <div>
                <p className="text-sm font-medium text-foreground">
                  {emptyHint?.title ?? (selectedAgent ? `与 ${selectedAgent.display_name || selectedAgent.name} 开始对话` : "选择一个 Agent")}
                </p>
                <p className="mt-1 text-xs">
                  {emptyHint?.desc ?? "输入需求后，Agent 会在这里展示思考、工具调用和子 Agent 进度。"}
                </p>
              </div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>
      </ScrollArea>
      <div className="shrink-0 border-t bg-card p-2">
        <div className="flex w-full flex-col gap-2 rounded-xl border bg-background p-2 focus-within:border-primary/50 focus-within:ring-2 focus-within:ring-primary/10">
          <Textarea
            value={input}
            onChange={(event) => setInput(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault()
                void handleSend()
              }
            }}
            placeholder={placeholder}
            className="min-h-[110px] max-h-60 flex-1 resize-none overflow-y-auto border-0 bg-transparent px-1 py-1 shadow-none focus-visible:ring-0"
            disabled={inputDisabled || (!selectedAgentId && !agents.length)}
            rows={4}
          />
          <div className="flex items-center gap-2">
            {showAgentSelector && (
              <Select
                value={selectedAgentId ? String(selectedAgentId) : ""}
                onValueChange={(value) => onSelectedAgentIdChange(Number(value) || null)}
              >
                <SelectTrigger className="h-8 w-[150px] shrink-0">
                  <SelectValue placeholder="选择 Agent" />
                </SelectTrigger>
                <SelectContent>
                  {agents.filter((agent) => agent.enabled).map((agent) => (
                    <SelectItem key={agent.id} value={String(agent.id)}>
                      {agent.display_name || agent.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            {composerActions ? <div className="flex shrink-0 items-center gap-1">{composerActions}</div> : null}
            {loading && <span className="flex items-center gap-1 text-[11px] text-muted-foreground"><Spinner className="size-3" /> 流式中…</span>}
            <div className="ml-auto flex items-center gap-2">
              <Button
                variant="ghost"
                size="icon"
                className="size-8 shrink-0 rounded-lg"
                title="清空对话（下次发送会创建新会话）"
                disabled={!hasMessages && !conversationId}
                onClick={handleClear}
              >
                <Eraser className="size-4" />
              </Button>
              {loading ? (
                <Button variant="destructive" size="icon" className="size-8 shrink-0 rounded-lg" onClick={handleStop}>
                  <Square className="size-4" />
                </Button>
              ) : (
                <Button size="icon" className="size-8 shrink-0 rounded-lg" onClick={() => void handleSend()} disabled={!canSend}>
                  <Send className="size-4" />
                </Button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
