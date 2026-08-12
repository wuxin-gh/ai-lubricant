import { useState } from "react"
import { Bot, ChevronDown, ChevronRight, Wrench } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Markdown } from "@/components/common/markdown"
import { Spinner } from "@/components/ui/spinner"
import { cn } from "@/lib/utils"
import type { AgentApprovalRequest } from "./agent-stream-events"

export interface AgentToolCallDisplay {
  name: string
  args: unknown
  result?: unknown
  status: "running" | "done"
}

export interface AgentSubagentDisplay {
  id: string
  name: string
  task: string
  status: "running" | "done"
  content: string
  toolCalls: AgentToolCallDisplay[]
  summary?: string
}

export interface AgentDisplayMessage {
  id: string
  role: "user" | "assistant"
  content: string
  status: "pending" | "streaming" | "done" | "error"
  error?: string
  model?: string
  createdAt?: string
  retry?: { attempt: number; max: number; reason: string; scope?: string; delayMs?: number }
  toolCalls: AgentToolCallDisplay[]
  subagents: AgentSubagentDisplay[]
  approvals?: AgentApprovalRequest[]
}

const safeParseArgs = (value: string) => {
  try {
    return JSON.parse(value)
  } catch {
    return value
  }
}

export const mergeAgentToolResults = (
  rawToolCalls: unknown[],
  results: unknown[] | null | undefined,
): AgentToolCallDisplay[] => {
  const toolCalls: AgentToolCallDisplay[] = (rawToolCalls || []).map((raw) => {
    if (!raw || typeof raw !== "object") {
      return { name: "unknown", args: {}, status: "done" as const }
    }
    const record = raw as Record<string, unknown>
    if ("name" in record) {
      return { name: String(record.name || "unknown"), args: record.args ?? {}, status: "done" as const }
    }
    const fn = record.function && typeof record.function === "object"
      ? (record.function as Record<string, unknown>)
      : undefined
    return {
      name: String(fn?.name || "unknown"),
      args: typeof fn?.arguments === "string" ? safeParseArgs(fn.arguments) : fn?.arguments ?? {},
      status: "done" as const,
    }
  })
  if (!Array.isArray(results) || results.length === 0) return toolCalls
  return toolCalls.map((toolCall, index) => {
    const result = results[index]
    return result != null ? { ...toolCall, result, status: "done" as const } : toolCall
  })
}

const truncate = (value: unknown, length: number) => {
  const text = typeof value === "string" ? value : JSON.stringify(value)
  if (!text) return ""
  return text.length > length ? text.slice(0, length) + "…" : text
}

const formatMessageTime = (value?: string) => {
  if (!value) return ""
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return ""
  const now = new Date()
  const sameDay = d.toDateString() === now.toDateString()
  return sameDay
    ? d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
}

function ToolCallCard({ toolCall }: { toolCall: AgentToolCallDisplay }) {
  const [open, setOpen] = useState(false)
  return (
    <div className="rounded-md border border-border/60 bg-muted/30 text-xs">
      <button type="button" className="flex w-full items-center gap-2 px-2 py-1.5 text-left" onClick={() => setOpen((value) => !value)}>
        {toolCall.status === "running" ? <Spinner className="size-3" /> : <Wrench className="size-3 text-muted-foreground" />}
        <span className="font-medium">{toolCall.name}</span>
        <span className="ml-auto text-muted-foreground">{open ? "收起" : "展开"}</span>
      </button>
      {open && (
        <div className="space-y-1 border-t border-border/60 px-2 py-1.5">
          <pre className="whitespace-pre-wrap break-all text-[11px] text-muted-foreground">参数: {truncate(toolCall.args, 400)}</pre>
          {toolCall.result != null && (
            <pre className="whitespace-pre-wrap break-all text-[11px] text-muted-foreground">结果: {truncate(toolCall.result, 800)}</pre>
          )}
        </div>
      )}
    </div>
  )
}

function ApprovalCard({
  approval,
  onApproval,
}: {
  approval: AgentApprovalRequest
  onApproval?: (approval: AgentApprovalRequest, result: "allow" | "deny") => void
}) {
  const multi = approval.commands.length > 1
  return (
    <div className="rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-xs">
      <div className="font-medium">
        {multi ? `命令执行审批（${approval.commands.length} 条，需一并授权）` : "命令执行审批"}
      </div>
      {approval.message ? <div className="mt-1 text-muted-foreground">{approval.message}</div> : null}
      <div className="mt-2 space-y-1">
        {(approval.commands.length ? approval.commands : [approval.command]).map((command, index) => (
          <pre key={index} className="max-h-32 overflow-auto whitespace-pre-wrap break-all rounded bg-background/60 p-2 font-mono text-[11px]">{command}</pre>
        ))}
      </div>
      {approval.nodeId || approval.shellFlavor ? (
        <div className="mt-1 text-muted-foreground">
          {approval.nodeId ? `节点：${approval.nodeId}` : ""}
          {approval.nodeId && approval.shellFlavor ? " · " : ""}
          {approval.shellFlavor ? `Shell：${{ powershell: "PowerShell", cmd: "CMD", posix: "POSIX", unknown: "未知" }[approval.shellFlavor] || approval.shellFlavor}` : ""}
        </div>
      ) : null}
      {approval.error ? <div className="mt-1 text-destructive">{approval.error}</div> : null}
      <div className="mt-2 flex items-center justify-end gap-2">
        {approval.state === "pending" ? (
          onApproval ? (
            <>
              <Button size="sm" variant="outline" onClick={() => onApproval(approval, "deny")}>{multi ? "全部拒绝" : "拒绝"}</Button>
              <Button size="sm" onClick={() => onApproval(approval, "allow")}>{multi ? "全部允许" : "允许执行"}</Button>
            </>
          ) : (
            <Badge variant="secondary">待审批</Badge>
          )
        ) : approval.state === "submitting" ? (
          <span className="flex items-center gap-1 text-muted-foreground"><Spinner className="size-3" />提交中…</span>
        ) : (
          <Badge variant="secondary">{{ allowed: "已允许", denied: "已拒绝", expired: "已过期", interrupted: "已中断" }[approval.state]}</Badge>
        )}
      </div>
    </div>
  )
}

export function SubagentBlock({ subagent }: { subagent: AgentSubagentDisplay }) {
  const [open, setOpen] = useState(true)
  return (
    <div className="rounded-md border border-primary/30 bg-primary/5 text-xs">
      <button type="button" className="flex w-full items-center gap-2 px-2 py-1.5 text-left" onClick={() => setOpen((value) => !value)}>
        {open ? <ChevronDown className="size-3" /> : <ChevronRight className="size-3" />}
        <Bot className="size-3 text-primary" />
        <span className="font-medium">{subagent.name}</span>
        {subagent.status === "running" && <Spinner className="size-3" />}
        <span className="ml-auto truncate text-muted-foreground">{truncate(subagent.task, 40)}</span>
      </button>
      {open && (
        <div className="space-y-1.5 border-t border-primary/20 px-2 py-1.5">
          {subagent.content && <div className="whitespace-pre-wrap text-[11px]">{subagent.content}</div>}
          {subagent.toolCalls.map((toolCall, index) => <ToolCallCard key={index} toolCall={toolCall} />)}
          {subagent.summary && <div className="text-[11px] text-muted-foreground">小结: {subagent.summary}</div>}
        </div>
      )}
    </div>
  )
}

export function AgentMessageBubble({
  message,
  onApproval,
}: {
  message: AgentDisplayMessage
  onApproval?: (approval: AgentApprovalRequest, result: "allow" | "deny") => void
}) {
  const isUser = message.role === "user"
  return (
    <div className={cn("flex", isUser ? "justify-start" : "justify-end")}>
      <div className={cn("max-w-[80%] space-y-2 rounded-lg px-3 py-2 text-sm", isUser ? "bg-primary text-primary-foreground" : "bg-muted")}>
        <div className="flex items-center gap-2 text-xs opacity-60">
          <span>{isUser ? "你" : "Agent"}</span>
          {message.createdAt && <span className="ml-auto">{formatMessageTime(message.createdAt)}</span>}
        </div>
        {message.subagents.map((subagent) => <SubagentBlock key={subagent.id} subagent={subagent} />)}
        {message.toolCalls.map((toolCall, index) => <ToolCallCard key={index} toolCall={toolCall} />)}
        {message.approvals?.map((approval) => (
          <ApprovalCard key={approval.confirmationId} approval={approval} onApproval={onApproval} />
        ))}
        {message.content && (
          isUser
            ? <div className="whitespace-pre-wrap break-words">{message.content}</div>
            : <Markdown allowHtml>{message.content}</Markdown>
        )}
        {(message.status === "pending" || message.status === "streaming") && !message.content && message.toolCalls.length === 0 && !(message.approvals?.length) && (
          <div className="flex items-center gap-1 opacity-60"><Spinner className="size-3" /> 思考中…</div>
        )}
        {message.retry && (
          <div className="text-xs text-amber-500">
            第 {message.retry.attempt}/{message.retry.max} 次重试
            {message.retry.scope ? `（${message.retry.scope}）` : ""}
            {message.retry.reason ? `：${message.retry.reason}` : ""}
          </div>
        )}
        {message.status === "error" && message.error && <div className="text-xs text-destructive">错误：{message.error}</div>}
        {!isUser && message.model && (
          <div className="text-[11px] text-muted-foreground">模型：{message.model}</div>
        )}
      </div>
    </div>
  )
}

export function AgentMessageList({
  messages,
  onApproval,
}: {
  messages: AgentDisplayMessage[]
  onApproval?: (approval: AgentApprovalRequest, result: "allow" | "deny") => void
}) {
  return (
    <div className="flex w-full flex-col gap-3 px-1 py-4">
      {messages.map((message) => <AgentMessageBubble key={message.id} message={message} onApproval={onApproval} />)}
    </div>
  )
}
