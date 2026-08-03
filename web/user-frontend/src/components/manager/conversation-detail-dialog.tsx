/**
 * Manager conversation detail dialog (read-only).
 *
 * agent / chat conversations live in ClickHouse. The detail goes through the
 * model-api /admin/* endpoints (apiRequest attaches the admin Bearer token),
 * NOT the user-side agentClient — that uses the C-side session cookie, so a
 * manager logged in via session gets filtered by user_id and 404s on other
 * users' conversations. project conversations have their own detail page and
 * do not enter this dialog.
 */
import { useEffect, useState } from "react"
import { toast } from "sonner"
import { useTranslation } from "react-i18next"

import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Spinner } from "@/components/ui/spinner"
import { apiRequest } from "@/utils/requestUtils"

export type ConversationDetailKind = "agent" | "chat"

interface DetailConversation {
  id?: string
  title?: string
  model?: string
  status?: string
  kind?: string
  user_id?: string | null
  system_prompt?: string
}

interface DetailMessage {
  id: number
  role: string
  content?: string
  status?: string
  error?: string | null
  created_at?: string
}

const ENDPOINT_BY_KIND: Record<ConversationDetailKind, string> = {
  agent: "v1AdminAgentConversationsDetail",
  chat: "v1AdminChatConversationsDetail",
}

export default function ConversationDetailDialog({
  kind,
  conversationId,
  open,
  onOpenChange,
}: {
  kind: ConversationDetailKind
  conversationId?: string
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { t } = useTranslation()
  const [loading, setLoading] = useState(false)
  const [conversation, setConversation] = useState<DetailConversation | null>(null)
  const [messages, setMessages] = useState<DetailMessage[]>([])

  useEffect(() => {
    // Clear on close / missing id so switching tabs or picking another
    // conversation never shows the previous one's content.
    if (!open || !conversationId) {
      setConversation(null)
      setMessages([])
      return
    }
    let active = true
    setLoading(true)
    setConversation(null)
    setMessages([])
    apiRequest(ENDPOINT_BY_KIND[kind], {}, [conversationId], (resp) => {
      if (!active) return
      if (resp.code === 0) {
        setConversation((resp.data?.conversation || null) as DetailConversation | null)
        setMessages((resp.data?.messages || []) as DetailMessage[])
      } else {
        toast.error(resp.message || t("managerConversations.detail.fetchFailed"))
      }
    }).finally(() => {
      if (active) setLoading(false)
    })
    return () => {
      active = false
    }
  }, [conversationId, kind, open, t])

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[85vh] min-h-0 flex-col sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle>{t("managerConversations.detail.title")}</DialogTitle>
          <DialogDescription>
            {conversation?.title || t("managerConversations.fallback.untitled")}
          </DialogDescription>
        </DialogHeader>
        {loading ? (
          <div className="flex min-h-40 items-center justify-center">
            <Spinner />
          </div>
        ) : (
          <div className="min-h-0 flex-1 space-y-4 overflow-auto pr-1">
            {conversation && (
              <div className="space-y-1 rounded-md border bg-muted/20 p-3 text-sm">
                <div className="text-muted-foreground">
                  {t("managerConversations.detail.model")}: {conversation.model || "-"}
                </div>
                <div className="text-muted-foreground">
                  {t("managerConversations.detail.status")}: {conversation.status || "-"}
                </div>
                <div className="text-muted-foreground">
                  {t("managerConversations.detail.owner")}: {conversation.user_id || "-"}
                </div>
                {conversation.system_prompt ? (
                  <div className="whitespace-pre-wrap break-words pt-2 text-xs">
                    {conversation.system_prompt}
                  </div>
                ) : null}
              </div>
            )}
            {messages.length === 0 ? (
              <p className="py-8 text-center text-sm text-muted-foreground">
                {t("managerConversations.detail.empty")}
              </p>
            ) : (
              messages.map((message) => (
                <div key={message.id} className="rounded-md border p-3">
                  <div className="mb-1 text-xs font-medium uppercase text-muted-foreground">
                    {message.role}
                  </div>
                  <div className="whitespace-pre-wrap break-words text-sm">
                    {message.content || "-"}
                  </div>
                  {message.error ? (
                    <div className="mt-2 text-xs text-destructive">{message.error}</div>
                  ) : null}
                </div>
              ))
            )}
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}
