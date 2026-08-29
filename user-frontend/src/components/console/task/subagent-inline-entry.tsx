/**
 * Inline collapsed entry marking where a sub-agent's turn sits in the root
 * transcript. Clicking opens the sub-agent detail dialog (one of two entries to
 * the same view; the other is the left rail of live sub-agents).
 */
import { IconChevronRight } from "@tabler/icons-react"
import { Spinner } from "@/components/ui/spinner"
import type { EditorSessionSubAgent } from "@/components/console/editor/editor-session-stream-client"

export function SubagentInlineEntry({
  subAgent,
  onOpen,
}: {
  subAgent: EditorSessionSubAgent | null
  onOpen: () => void
}) {
  const name = subAgent?.name ?? "子 Agent"
  const task = subAgent?.task
  const running = subAgent?.status === "running"
  return (
    <button
      type="button"
      onClick={onOpen}
      className="mx-auto flex w-full max-w-[860px] items-center gap-2 rounded-md border border-dashed border-border bg-muted/20 px-3 py-1.5 text-xs hover:bg-muted/40 transition-colors"
    >
      <IconChevronRight className="size-3.5 shrink-0 text-muted-foreground" />
      {running ? <Spinner className="size-3.5" /> : null}
      <span className="truncate font-medium text-primary">{name}</span>
      {task && <span className="truncate text-muted-foreground">· {task}</span>}
      <span className="ml-auto shrink-0 text-muted-foreground">
        {running ? "进行中" : "已完成"} · 点击查看
      </span>
    </button>
  )
}
