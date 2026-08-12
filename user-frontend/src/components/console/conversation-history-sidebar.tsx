import type { ReactNode } from "react"
import { X } from "lucide-react"

import { cn } from "@/lib/utils"

export interface ConversationHistoryItem {
  id: string
  title?: string
  updated_at?: string
}

interface ConversationHistorySidebarProps<T extends ConversationHistoryItem> {
  conversations: T[]
  activeConversationId: string | null
  header: ReactNode
  emptyText?: string
  formatTime: (value?: string) => string
  onSelect: (conversationId: string) => void
  onDelete: (conversationId: string) => void
}

export default function ConversationHistorySidebar<T extends ConversationHistoryItem>({
  conversations,
  activeConversationId,
  header,
  emptyText = "暂无对话",
  formatTime,
  onSelect,
  onDelete,
}: ConversationHistorySidebarProps<T>) {
  const renderConversationRow = (conversation: T) => (
    <div
      key={conversation.id}
      className={cn(
        "group flex w-full min-w-0 max-w-full cursor-pointer items-center gap-1 overflow-hidden rounded-md px-2 py-1.5 text-sm hover:bg-accent",
        activeConversationId === conversation.id && "bg-accent",
      )}
      onClick={() => onSelect(conversation.id)}
    >
      <div className="min-w-0 flex-1 truncate">{conversation.title || "新对话"}</div>
      <span className="shrink-0 text-xs text-muted-foreground">{formatTime(conversation.updated_at)}</span>
      <button
        type="button"
        className="shrink-0 opacity-0 group-hover:opacity-100"
        title="删除对话"
        aria-label={`删除对话：${conversation.title || "新对话"}`}
        onClick={(event) => {
          event.stopPropagation()
          onDelete(conversation.id)
        }}
      >
        <X className="size-3.5 text-muted-foreground hover:text-destructive" />
      </button>
    </div>
  )

  return (
    <div className="flex h-full w-64 min-w-0 shrink-0 flex-col gap-2 overflow-hidden">
      <div className="min-w-0 shrink-0">{header}</div>
      <div className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto rounded-md border">
        <div className="flex w-full min-w-0 max-w-full flex-col gap-0.5 overflow-hidden p-1">
          {conversations.map(renderConversationRow)}
          {conversations.length === 0 && (
            <div className="p-3 text-center text-xs text-muted-foreground">{emptyText}</div>
          )}
        </div>
      </div>
    </div>
  )
}
