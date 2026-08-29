/**
 * Sub-agent detail dialog. Both entry points (the left rail of live sub-agents
 * and the inline collapsed entry in the transcript) land here. Renders the
 * sub-agent's accumulated content + tool calls; the same shape the old inline
 * block drew, now in an overlay so it never replaces the root conversation.
 */
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Spinner } from "@/components/ui/spinner"
import { MessageItem } from "@/components/console/task/message"
import type { EditorSessionSubAgent } from "@/components/console/editor/editor-session-stream-client"

export function SubagentDetailDialog({
  subAgent,
  open,
  onOpenChange,
}: {
  subAgent: EditorSessionSubAgent | null
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const running = subAgent?.status === "running"
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[80vh] overflow-hidden sm:max-w-[760px]">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2 text-sm">
            {running ? <Spinner className="size-4" /> : null}
            <span className="truncate">{subAgent?.name ?? "子 Agent"}</span>
            {subAgent?.task && (
              <span className="truncate text-muted-foreground font-normal">· {subAgent.task}</span>
            )}
            <span className="ml-auto text-xs text-muted-foreground font-normal">
              {running ? "进行中" : "已完成"}
            </span>
          </DialogTitle>
        </DialogHeader>
        <div className="-mx-2 flex-1 overflow-auto px-2">
          {subAgent && subAgent.content && (
            <div className="whitespace-pre-wrap break-words rounded-lg bg-muted px-3 py-2 text-sm">
              {subAgent.content}
            </div>
          )}
          {subAgent && subAgent.toolCalls.map((toolCall, index) => {
            const key = `${subAgent.id}-tool-${index}`
            return (
              <MessageItem
                key={key}
                message={{
                  id: key,
                  time: 0,
                  role: "agent",
                  type: "tool_call",
                  data: {
                    title: toolCall.name,
                    content: "",
                    rawInput: toolCall.args,
                    rawOutput: toolCall.result,
                  },
                }}
                isLatest={false}
              />
            )
          })}
          {subAgent && subAgent.summary && (
            <div className="text-xs text-muted-foreground">小结：{subAgent.summary}</div>
          )}
          {subAgent && !subAgent.content && subAgent.toolCalls.length === 0 && !subAgent.summary && (
            <div className="flex h-32 items-center justify-center text-sm text-muted-foreground">
              该子 Agent 还没有输出
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  )
}
