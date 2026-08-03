/**
 * Agent 对话页（用户侧）。
 *
 * 选择一个可用 Agent（自建 + 平台公共），与之多轮对话。后端走 /agent/conversations*，
 * SSE 流式返回；事件状态机（content / tool_call / tool_result / subagent_* / retry）
 * 从旧 admin AgentChat.tsx 移植。数据按 user_id 隔离。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Spinner } from "@/components/ui/spinner"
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
import { cn } from "@/lib/utils"
import { toast } from "sonner"
import {
  Bot,
  ChevronDown,
  ChevronRight,
  Plus,
  Send,
  Square,
  Wrench,
  X,
  SlidersHorizontal,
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

// ── 类型（移植自 admin AgentChat.tsx）──────────────────────────────────

interface ToolCallDisplay {
  name: string
  args: unknown
  result?: unknown
  status: "running" | "done"
}

interface SubagentDisplay {
  id: string
  name: string
  task: string
  status: "running" | "done"
  content: string
  toolCalls: ToolCallDisplay[]
  summary?: string
}

interface DisplayMessage {
  id: string
  role: "user" | "assistant"
  content: string
  status: "pending" | "streaming" | "done" | "error"
  error?: string
  retry?: { attempt: number; max: number; reason: string; scope?: string; delayMs?: number }
  toolCalls: ToolCallDisplay[]
  subagents: SubagentDisplay[]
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
}

const safeParseArgs = (value: string) => {
  try {
    return JSON.parse(value)
  } catch {
    return value
  }
}

// 历史回放：后端 tool_calls 存 OpenAI raw {function:{name,arguments}} 或扁平 {name,args}。
const mergeToolResults = (
  rawToolCalls: unknown[],
  results: unknown[] | null | undefined,
): ToolCallDisplay[] => {
  const toolCalls: ToolCallDisplay[] = (rawToolCalls || []).map((raw) => {
    if (!raw || typeof raw !== "object") {
      return { name: "unknown", args: {}, status: "done" as const }
    }
    const record = raw as Record<string, unknown>
    if ("name" in record) {
      return { name: String(record.name || "unknown"), args: record.args ?? {}, status: "done" as const }
    }
    const fn =
      record.function && typeof record.function === "object"
        ? (record.function as Record<string, unknown>)
        : undefined
    return {
      name: String(fn?.name || "unknown"),
      args: typeof fn?.arguments === "string" ? safeParseArgs(fn.arguments) : fn?.arguments ?? {},
      status: "done" as const,
    }
  })
  if (!Array.isArray(results) || results.length === 0) return toolCalls
  return toolCalls.map((tc, i) => {
    const r = results[i]
    return r != null ? { ...tc, result: r, status: "done" as const } : tc
  })
}

// 将一个 SSE 事件不可变地应用到某条 assistant 消息。
const applyAssistantEvent = (msg: DisplayMessage, event: AgentStreamEvent): DisplayMessage => {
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

const truncate = (v: unknown, n: number) => {
  const s = typeof v === "string" ? v : JSON.stringify(v)
  if (!s) return ""
  return s.length > n ? s.slice(0, n) + "…" : s
}

// ── 子组件 ─────────────────────────────────────────────────────────────

function ToolCallCard({ tc }: { tc: ToolCallDisplay }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="rounded-md border border-border/60 bg-muted/30 text-xs">
      <button
        type="button"
        className="flex w-full items-center gap-2 px-2 py-1.5 text-left"
        onClick={() => setOpen((v) => !v)}
      >
        {tc.status === "running" ? <Spinner className="size-3" /> : <Wrench className="size-3 text-muted-foreground" />}
        <span className="font-medium">{tc.name}</span>
        <span className="ml-auto text-muted-foreground">{open ? "收起" : "展开"}</span>
      </button>
      {open && (
        <div className="space-y-1 border-t border-border/60 px-2 py-1.5">
          <pre className="whitespace-pre-wrap break-all text-[11px] text-muted-foreground">
            参数: {truncate(tc.args, 400)}
          </pre>
          {tc.result != null && (
            <pre className="whitespace-pre-wrap break-all text-[11px] text-muted-foreground">
              结果: {truncate(tc.result, 800)}
            </pre>
          )}
        </div>
      )}
    </div>
  )
}

function SubagentBlock({ s }: { s: SubagentDisplay }) {
  const [open, setOpen] = useState(true)
  return (
    <div className="rounded-md border border-primary/30 bg-primary/5 text-xs">
      <button
        type="button"
        className="flex w-full items-center gap-2 px-2 py-1.5 text-left"
        onClick={() => setOpen((v) => !v)}
      >
        {open ? <ChevronDown className="size-3" /> : <ChevronRight className="size-3" />}
        <Bot className="size-3 text-primary" />
        <span className="font-medium">{s.name}</span>
        {s.status === "running" && <Spinner className="size-3" />}
        <span className="ml-auto truncate text-muted-foreground">{truncate(s.task, 40)}</span>
      </button>
      {open && (
        <div className="space-y-1.5 border-t border-primary/20 px-2 py-1.5">
          {s.content && <div className="whitespace-pre-wrap text-[11px]">{s.content}</div>}
          {s.toolCalls.map((tc, i) => (
            <ToolCallCard key={i} tc={tc} />
          ))}
          {s.summary && <div className="text-[11px] text-muted-foreground">小结: {s.summary}</div>}
        </div>
      )}
    </div>
  )
}

function MessageBubble({ msg }: { msg: DisplayMessage }) {
  const isUser = msg.role === "user"
  return (
    <div className={cn("flex", isUser ? "justify-end" : "justify-start")}>
      <div
        className={cn(
          "max-w-[80%] space-y-2 rounded-lg px-3 py-2 text-sm",
          isUser ? "bg-primary text-primary-foreground" : "bg-muted",
        )}
      >
        <div className="text-xs opacity-60">{isUser ? "你" : "Agent"}</div>
        {msg.subagents.map((s) => (
          <SubagentBlock key={s.id} s={s} />
        ))}
        {msg.toolCalls.map((tc, i) => (
          <ToolCallCard key={i} tc={tc} />
        ))}
        {msg.content && <div className="whitespace-pre-wrap break-words">{msg.content}</div>}
        {msg.status === "streaming" && !msg.content && msg.toolCalls.length === 0 && (
          <div className="flex items-center gap-1 opacity-60">
            <Spinner className="size-3" /> 思考中…
          </div>
        )}
        {msg.retry && (
          <div className="text-xs text-amber-500">
            第 {msg.retry.attempt}/{msg.retry.max} 次重试
            {msg.retry.scope ? `（${msg.retry.scope}）` : ""}
            {msg.retry.reason ? `：${msg.retry.reason}` : ""}
          </div>
        )}
        {msg.status === "error" && msg.error && (
          <div className="text-xs text-destructive">错误：{msg.error}</div>
        )}
      </div>
    </div>
  )
}

// ── 主页面 ─────────────────────────────────────────────────────────────

export default function AgentChatPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const initialAgentId = Number(searchParams.get("agentId") || 0) || null
  const initialConversationId = searchParams.get("conversationId")
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(initialAgentId)
  const [conversations, setConversations] = useState<AgentConversation[]>([])
  const [activeConvId, setActiveConvId] = useState<string | null>(initialConversationId)
  const [messages, setMessages] = useState<DisplayMessage[]>([])
  const [input, setInput] = useState("")
  const [loading, setLoading] = useState(false)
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
    bottomRef.current?.scrollIntoView({ behavior: "smooth" })
  }, [messages])

  useEffect(() => () => abortRef.current?.(), [])

  const selectConversation = useCallback(async (convId: string) => {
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
      const display: DisplayMessage[] = history
        .filter((m) => m.role === "user" || m.role === "assistant")
        .map((m) => ({
          id: String(m.id),
          role: m.role as "user" | "assistant",
          content: m.content || "",
          status: (m.status as DisplayMessage["status"]) || "done",
          error: m.error || undefined,
          toolCalls: mergeToolResults(m.tool_calls || [], m.tool_results),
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

  const handleSend = useCallback(async () => {
    const content = input.trim()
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

    setInput("")
    const userMsg: DisplayMessage = {
      id: makeId(),
      role: "user",
      content,
      status: "done",
      toolCalls: [],
      subagents: [],
    }
    const assistantId = makeId()
    const assistantMsg: DisplayMessage = {
      id: assistantId,
      role: "assistant",
      content: "",
      status: "streaming",
      toolCalls: [],
      subagents: [],
    }
    setMessages((prev) => [...prev, userMsg, assistantMsg])
    setLoading(true)

    const applyEvent = (event: AgentStreamEvent) => {
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantId ? applyAssistantEvent(m, event) : m)),
      )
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

  const renderConversationRow = (c: AgentConversation) => (
    <div
      key={c.id}
      className={cn(
        "group flex cursor-pointer items-center gap-1 rounded-md px-2 py-1.5 text-sm hover:bg-accent",
        activeConvId === c.id && "bg-accent",
      )}
      onClick={() => selectConversation(c.id)}
    >
      <div className="min-w-0 flex-1 truncate">{c.title || "新对话"}</div>
      <span className="shrink-0 text-xs text-muted-foreground">{formatTime(c.updated_at)}</span>
      <button
        type="button"
        className="shrink-0 opacity-0 group-hover:opacity-100"
        onClick={(e) => {
          e.stopPropagation()
          setConvToDelete(c.id)
        }}
      >
        <X className="size-3.5 text-muted-foreground hover:text-destructive" />
      </button>
    </div>
  )

  return (
    <div className="flex h-full min-h-0 gap-4">
      {/* 侧栏：当前 Agent 的会话。Agent 树形选择在主用户侧边栏，不混入这里。 */}
      <div className="flex h-full w-64 shrink-0 flex-col gap-2">
        {/* 配置（管理 Agent） + 新建对话 同一排 */}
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
            title="配置 / 管理 Agent"
            onClick={() => setManagerOpen(true)}
          >
            <SlidersHorizontal className="size-4" />
            配置
          </Button>
        </div>

        <ScrollArea className="min-h-0 flex-1 rounded-md border">
          <div className="flex flex-col gap-0.5 p-1">
            {conversations.filter((conversation) => (
              selectedAgentId == null || conversation.agent_id == null || conversation.agent_id === selectedAgentId
            )).map(renderConversationRow)}
            {conversations.length === 0 && (
              <div className="p-3 text-center text-xs text-muted-foreground">暂无对话</div>
            )}
          </div>
        </ScrollArea>
      </div>

      {/* 主区：与首页智能任务一致的留白消息流 + 圆角悬浮输入框 */}
      <div className="flex h-full min-h-[560px] min-w-0 flex-1 flex-col overflow-hidden rounded-xl border bg-background shadow-sm">
        <div className="flex shrink-0 items-center gap-3 border-b px-5 py-3">
          <div className="flex size-8 items-center justify-center rounded-lg bg-primary/10 text-primary">
            <Bot className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <div className="truncate text-sm font-medium">
              {selectedAgent?.display_name || selectedAgent?.name || "Agent 对话"}
            </div>
            <div className="truncate text-xs text-muted-foreground">
              {selectedAgent?.main_model || selectedAgent?.model || "选择左侧 Agent 开始对话"}
            </div>
          </div>
          {loading && <Spinner className="size-4" />}
        </div>
        <ScrollArea className="min-h-0 flex-1">
          <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 px-5 py-6">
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
              messages.map((m) => <MessageBubble key={m.id} msg={m} />)
            )}
            <div ref={bottomRef} />
          </div>
        </ScrollArea>
        <div className="shrink-0 bg-gradient-to-t from-background via-background to-transparent px-4 pb-4 pt-2">
          <div className="mx-auto flex w-full max-w-3xl items-end gap-2 rounded-2xl border bg-card p-2 shadow-sm focus-within:border-primary/50 focus-within:ring-2 focus-within:ring-primary/10">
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
              className="max-h-40 min-h-[44px] flex-1 resize-none border-0 bg-transparent shadow-none focus-visible:ring-0"
              rows={1}
            />
            {loading ? (
              <Button variant="destructive" size="icon" className="shrink-0 rounded-xl" onClick={handleStop}>
                <Square className="size-4" />
              </Button>
            ) : (
              <Button size="icon" className="shrink-0 rounded-xl" onClick={handleSend} disabled={!input.trim() || !selectedAgentId}>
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
        onChanged={refreshAgents}
      />
    </div>
  )
}
