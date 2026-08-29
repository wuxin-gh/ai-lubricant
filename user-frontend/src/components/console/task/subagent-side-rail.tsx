/**
 * Floating left rail of live (running) sub-agents. Entry B to the sub-agent
 * detail dialog. Hidden when there are no sub-agents at all; live ones are
 * highlighted so the user sees which turns are still in flight.
 */
import { Spinner } from "@/components/ui/spinner"
import type { EditorSessionSubAgent } from "@/components/console/editor/editor-session-stream-client"

export function SubagentSideRail({
  subAgents,
  activeSubAgentId,
  onSelect,
}: {
  subAgents: EditorSessionSubAgent[]
  activeSubAgentId?: string | null
  onSelect: (id: string | null) => void
}) {
  if (subAgents.length === 0) return null
  // Show live (running) ones first, then finished; within a group keep order.
  const ordered = [...subAgents].sort((a, b) => {
    const aRun = a.status === "running" ? 0 : 1
    const bRun = b.status === "running" ? 0 : 1
    return aRun - bRun
  })
  return (
    <div className="pointer-events-none fixed left-2 top-1/2 z-20 -translate-y-1/2">
      <div className="pointer-events-auto flex flex-col gap-1 rounded-lg border border-border bg-background/80 p-1 shadow-sm backdrop-blur">
        {ordered.map((agent) => {
          const running = agent.status === "running"
          const active = agent.id === activeSubAgentId
          return (
            <button
              key={agent.id}
              type="button"
              onClick={() => onSelect(active ? null : agent.id)}
              title={agent.task || agent.name}
              className={`flex max-w-[140px] items-center gap-1.5 rounded-md px-2 py-1 text-xs transition-colors ${
                active ? "bg-primary/10 text-primary" : "text-muted-foreground hover:bg-muted hover:text-foreground"
              }`}
            >
              {running ? <Spinner className="size-3" /> : null}
              <span className="truncate">{agent.name}</span>
            </button>
          )
        })}
      </div>
    </div>
  )
}
