/**
 * Agent 对话页（用户侧）。
 *
 * 选择一个可用 Agent（自建 + 平台公共），与之多轮对话。后端走 /agent/conversations*，
 * SSE 流式返回；事件状态机（content / tool_call / tool_result / subagent_* / retry）
 * 从旧 admin AgentChat.tsx 移植。数据按 user_id 隔离。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import ConversationHistorySidebar from "@/components/console/conversation-history-sidebar"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Spinner } from "@/components/ui/spinner"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { toast } from "sonner"
import {
  Bot,
  Plus,
  Send,
  Square,
  SlidersHorizontal,
  Gauge,
} from "lucide-react"
import AgentManagerDialog from "./agent-manager-dialog"
import { useSearchParams } from "react-router-dom"
import {
  abortConversation,
  createConversation,
  deleteConversation,
  getConversation,
  listAgents,
  listConversations,
  sendMessageStream,
  type AgentConversation,
  type AgentInstance,
} from "@/api/agentClient"
import {
  AgentMessageBubble,
  mergeAgentToolResults,
  type AgentDisplayMessage,
} from "@/components/console/agent/agent-message-list"

interface AgentTokenUsage {
  promptTokens: number
  completionTokens: number
}

type AgentStreamEvent = Record<string, unknown> & {
  type?: string
  text?: string
  name?: string
  args?: unknown
  data?: unknown
  message?: string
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

// 将一个 SSE 事件不可变地应用到某条 assistant 消息。
const applyAssistantEvent = (msg: AgentDisplayMessage, event: AgentStreamEvent): AgentDisplayMessage => {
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
  if (t === "done") {
    return { ...msg, status: "done" as const, retry: undefined }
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

const makeId = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`

const formatTime = (value?: string) => {
  if (!value) return ""
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return ""
  const now = new Date()
  const sameDay = d.toDateString() === now.toDateString()
  return sameDay
    ? d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" })
}


export default function AgentChatPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const initialAgentId = Number(searchParams.get("agentId") || 0) || null
  const initialConversationId = searchParams.get("conversationId")
  // 智能任务快捷入口带来的首条消息：会话已在入口建好，进来后自动发出。
  const initialSendText = searchParams.get("send") || ""
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(initialAgentId)
  const [conversations, setConversations] = useState<AgentConversation[]>([])
  const [activeConvId, setActiveConvId] = useState<string | null>(initialConversationId)
  const [messages, setMessages] = useState<AgentDisplayMessage[]>([])
  const [input, setInput] = useState("")
  const [loading, setLoading] = useState(false)
  const [latestUsage, setLatestUsage] = useState<AgentTokenUsage | null>(null)
  const [managerOpen, setManagerOpen] = useState(false)
  const [convToDelete, setConvToDelete] = useState<string | null>(null)

  const abortRef = useRef<(() => void) | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  const refreshConversations = useCallback(async () => {
    try {
      setConversations(await listConversations())
    } catch (e) {
      toast.error((e as Error).message)
    }
  }, [])

  const refreshAgents = useCallback(async () => {
    try {
      const list = await listAgents()
      setAgents(list)
      // 同步更新下拉选中：若当前选中项已不存在，回退到第一个可用 Agent
      if (selectedAgentId != null && !list.find((a) => a.id === selectedAgentId)) {
        const firstEnabled = list.find((a) => a.enabled) || list[0]
        if (firstEnabled) setSelectedAgentId(firstEnabled.id)
      }
    } catch (e) {
      toast.error((e as Error).message)
    }
  }, [selectedAgentId])

  useEffect(() => {
    listAgents()
      .then((list) => {
        setAgents(list)
        const enabled = list.filter((a) => a.enabled)
        const requested = initialAgentId ? enabled.find((a) => a.id === initialAgentId) : null
        const firstEnabled = requested || enabled[0] || list[0]
        if (firstEnabled) {
          setSelectedAgentId(firstEnabled.id)
        }
      })
      .catch((e) => toast.error((e as Error).message))
    refreshConversations()
    // initial query params are intentionally applied once when opening the page.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshConversations])

  useEffect(() => {
    setLatestUsage(null)
  }, [selectedAgentId])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" })
  }, [messages])

  useEffect(() => () => abortRef.current?.(), [])

  const selectConversation = useCallback(async (convId: string) => {
    setLatestUsage(null)
    setActiveConvId(convId)
    try {
      const { conversation, messages: history } = await getConversation(convId)
      if (conversation.agent_id) {
        setSelectedAgentId(conversation.agent_id)
        setSearchParams(
          { agentId: String(conversation.agent_id), conversationId: convId },
          { replace: true },
        )
      } else {
        setSearchParams({ conversationId: convId }, { replace: true })
      }
      if (conversation.model) {
        // no-op：模型跟随会话
      }
      const display: AgentDisplayMessage[] = history
        .filter((m) => m.role === "user" || m.role === "assistant")
        .map((m) => ({
          id: String(m.id),
          role: m.role as "user" | "assistant",
          content: m.content || "",
          status: (m.status as AgentDisplayMessage["status"]) || "done",
          error: m.error || undefined,
          model: m.model || undefined,
          createdAt: m.created_at,
          toolCalls: mergeAgentToolResults(m.tool_calls || [], m.tool_results),
          subagents: [],
        }))
      setMessages(display)
    } catch (e) {
      toast.error((e as Error).message)
    }
  }, [setSearchParams])

  useEffect(() => {
    if (!initialConversationId || conversations.length === 0) return
    const conversation = conversations.find((item) => item.id === initialConversationId)
    if (!conversation) return
    if (conversation.agent_id) {
      setSelectedAgentId(conversation.agent_id)
    }
    void selectConversation(initialConversationId)
    // only restore a deep-linked conversation once.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversations.length, initialConversationId, selectConversation])

  const handleNewConversation = useCallback((agentId?: number) => {
    setLatestUsage(null)
    if (agentId) {
      setSelectedAgentId(agentId)
      setSearchParams({ agentId: String(agentId) }, { replace: true })
    } else if (selectedAgentId) {
      setSearchParams({ agentId: String(selectedAgentId) }, { replace: true })
    }
    setActiveConvId(null)
    setMessages([])
  }, [selectedAgentId, setSearchParams])

  const handleDeleteConversation = useCallback(
    async (convId: string) => {
      try {
        await deleteConversation(convId)
        if (activeConvId === convId) handleNewConversation()
        await refreshConversations()
      } catch (e) {
        toast.error((e as Error).message)
      }
    },
    [activeConvId, handleNewConversation, refreshConversations],
  )

  const handleStop = useCallback(async () => {
    abortRef.current?.()
    if (activeConvId) {
      try {
        await abortConversation(activeConvId)
      } catch {
        // ignore
      }
    }
    setLoading(false)
  }, [activeConvId])

  const handleSend = useCallback(async (textOverride?: string) => {
    const content = (textOverride ?? input).trim()
    if (!content || loading) return
    if (!selectedAgentId) {
      toast.error("请先选择一个 Agent")
      return
    }

    let convId = activeConvId
    if (!convId) {
      try {
        const conv = await createConversation({ agent_id: selectedAgentId })
        convId = conv.id
        setActiveConvId(convId)
        await refreshConversations()
      } catch (e) {
        toast.error((e as Error).message)
        return
      }
    }

    if (textOverride === undefined) setInput("")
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
      if (event.type === "done") {
        const promptTokens = event.usage?.prompt_tokens
        const completionTokens = event.usage?.completion_tokens
        if (
          typeof promptTokens === "number" && Number.isFinite(promptTokens) && promptTokens >= 0 &&
          typeof completionTokens === "number" && Number.isFinite(completionTokens) && completionTokens >= 0
        ) {
          setLatestUsage({ promptTokens, completionTokens })
        }
      }
      setMessages((prev) => {
        if (event.type === "done" && event.model) {
          return prev.map((m) =>
            m.id === assistantId
              ? applyAssistantEvent({ ...m, model: m.model || event.model }, event)
              : m,
          )
        }
        return prev.map((m) => (m.id === assistantId ? applyAssistantEvent(m, event) : m))
      })
    }

    try {
      const { response, abort } = sendMessageStream(convId, content)
      abortRef.current = abort
      const resp = await response
      if (!resp.ok || !resp.body) {
        throw new Error(`HTTP ${resp.status}`)
      }
      const reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ""
      // eslint-disable-next-line no-constant-condition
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
            // ignore malformed line
          }
        }
      }
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantId && m.status === "streaming" ? { ...m, status: "done" } : m)),
      )
    } catch (e) {
      const errMsg = (e as Error).message
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantId ? { ...m, status: "error", error: errMsg } : m)),
      )
    } finally {
      setLoading(false)
      abortRef.current = null
      refreshConversations()
    }
  }, [input, loading, selectedAgentId, activeConvId, refreshConversations])

  const selectedAgent = useMemo(
    () => agents.find((a) => a.id === selectedAgentId) || null,
    [agents, selectedAgentId],
  )

  // 智能任务快捷入口：会话已在入口建好并带 ?conversationId&send=，进来后自动发首条。
  const autoSentRef = useRef(false)
  useEffect(() => {
    if (autoSentRef.current || !initialSendText || !activeConvId) return
    autoSentRef.current = true
    const text = initialSendText
    const next = new URLSearchParams(searchParams)
    next.delete("send")
    setSearchParams(next, { replace: true })
    void handleSend(text)
  }, [initialSendText, activeConvId, searchParams, setSearchParams, handleSend])

  return (
    <div className="flex h-full min-h-0 gap-4">
      {/* 侧栏：当前 Agent 的会话。Agent 树形选择在主用户侧边栏，不混入这里。 */}
      <ConversationHistorySidebar
        conversations={conversations.filter((conversation) => (
          selectedAgentId == null || conversation.agent_id == null || conversation.agent_id === selectedAgentId
        ))}
        activeConversationId={activeConvId}
        formatTime={formatTime}
        onSelect={(conversationId) => void selectConversation(conversationId)}
        onDelete={setConvToDelete}
        header={(
          <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            className="min-w-0 flex-1"
            onClick={() => handleNewConversation()}
            disabled={!selectedAgentId}
            title={selectedAgent ? `新建 ${selectedAgent.display_name || selectedAgent.name} 对话` : "先选择一个 Agent"}
          >
            <Plus className="size-4" /> 新建对话
          </Button>
          <Button
            variant="outline"
            size="sm"
            className="shrink-0"
            title={selectedAgent ? `配置 ${selectedAgent.display_name || selectedAgent.name}` : "先选择一个 Agent"}
            onClick={() => setManagerOpen(true)}
            disabled={!selectedAgentId}
          >
            <SlidersHorizontal className="size-4" />
            配置
          </Button>
          </div>
        )}
      />

      {/* 主区：与首页智能任务一致的留白消息流 + 圆角悬浮输入框 */}
      <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-xl border bg-background shadow-sm">
        <div className="flex shrink-0 items-center gap-3 border-b px-5 py-3">
          <div className="flex size-8 items-center justify-center rounded-lg bg-primary/10 text-primary">
            <Bot className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2">
              <div className="truncate text-sm font-medium">
                {selectedAgent?.display_name || selectedAgent?.name || "Agent 对话"}
              </div>
              {selectedAgent && latestUsage && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button variant="outline" size="xs" className="h-6 shrink-0 gap-1 px-2 text-[11px]">
                      <Gauge className="size-3" />
                      输入 {latestUsage.promptTokens.toLocaleString("zh-CN")} · 输出 {latestUsage.completionTokens.toLocaleString("zh-CN")}
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>
                    <div>输入 Token：{latestUsage.promptTokens.toLocaleString("zh-CN")}</div>
                    <div>输出 Token：{latestUsage.completionTokens.toLocaleString("zh-CN")}</div>
                  </TooltipContent>
                </Tooltip>
              )}
            </div>
            <div className="truncate text-xs text-muted-foreground">
              {selectedAgent?.main_model || selectedAgent?.model || "选择左侧 Agent 开始对话"}
            </div>
          </div>
          {loading && <Spinner className="size-4" />}
        </div>
        <ScrollArea className="min-h-0 flex-1">
          <div className="flex w-full flex-col gap-6 px-5 py-6">
            {messages.length === 0 ? (
              <div className="flex min-h-72 flex-col items-center justify-center gap-3 text-center text-muted-foreground">
                <div className="flex size-12 items-center justify-center rounded-2xl bg-primary/10 text-primary">
                  <Bot className="size-6" />
                </div>
                <div>
                  <p className="text-sm font-medium text-foreground">
                    {selectedAgent ? `与 ${selectedAgent.display_name || selectedAgent.name} 开始新对话` : "选择一个 Agent"}
                  </p>
                  <p className="mt-1 text-xs">输入需求后，Agent 会在这里展示思考、工具调用和子 Agent 进度。</p>
                </div>
              </div>
            ) : (
              messages.map((m) => <AgentMessageBubble key={m.id} message={m} />)
            )}
            <div ref={bottomRef} />
          </div>
        </ScrollArea>
        <div className="shrink-0 bg-gradient-to-t from-background via-background to-transparent px-4 pb-4 pt-2">
          <div className="flex w-full items-end gap-2 rounded-2xl border bg-card p-2 shadow-sm focus-within:border-primary/50 focus-within:ring-2 focus-within:ring-primary/10">
            <Textarea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault()
                  handleSend()
                }
              }}
              placeholder="输入消息，Enter 发送，Shift+Enter 换行"
              className="max-h-40 min-h-[44px] flex-1 resize-none overflow-y-auto border-0 bg-transparent shadow-none focus-visible:ring-0"
              rows={1}
            />
            {loading ? (
              <Button variant="destructive" size="icon" className="shrink-0 rounded-xl" onClick={handleStop}>
                <Square className="size-4" />
              </Button>
            ) : (
              <Button size="icon" className="shrink-0 rounded-xl" onClick={() => void handleSend()} disabled={!input.trim() || !selectedAgentId}>
                <Send className="size-4" />
              </Button>
            )}
          </div>
        </div>
      </div>

      <AlertDialog open={!!convToDelete} onOpenChange={(o) => !o && setConvToDelete(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除对话</AlertDialogTitle>
            <AlertDialogDescription>删除后不可恢复，确认删除该对话？</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={() => {
                if (convToDelete) handleDeleteConversation(convToDelete)
                setConvToDelete(null)
              }}
            >
              删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AgentManagerDialog
        open={managerOpen}
        onOpenChange={setManagerOpen}
        initialAgentId={selectedAgentId}
        onChanged={refreshAgents}
      />
    </div>
  )
}
