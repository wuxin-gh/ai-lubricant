/**
 * 市场管理页悬浮 Agent 对话（薄壳）。
 *
 * 实际会话/SSE/审批/空状态都在通用 AgentConversation 里；这里只负责列出 Agent、
 * 持有当前选中 Agent 与会话开关，并以非模态 FloatingPanel 承载——打开后仍可操作
 * 底下的市场管理页。未传 messages/terminalContext/onApproval，走组件非受控模式。
 *
 * Agent 选择器右侧挂「新建 / 配置」两个按钮，复用 AgentManagerDialog（与节点终端
 * 悬浮气泡同款入口），保存后回调 reloadAgents 刷新下拉。
 */
import { useCallback, useEffect, useState } from "react"
import { IconPlus, IconSettings } from "@tabler/icons-react"
import { toast } from "sonner"
import { listAgents, type AgentInstance } from "@/api/agentClient"
import { AgentConversation } from "@/components/console/agent/agent-conversation"
import { Button } from "@/components/ui/button"
import { FloatingPanel } from "@/components/ui/floating-panel"
import AgentManagerDialog from "@/pages/console/user/agent-manager-dialog"

const MARKETPLACE_EMPTY_HINT = {
  title: "市场管理 Agent",
  desc: "描述想上架的资源，Agent 会用市场管理工具校验并写入 GitHub（需 Agent 显式绑定 marketplace-status MCP）。",
}

export function EmbeddedAgentChat({
  open,
  onOpenChange,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(null)
  const [managerOpen, setManagerOpen] = useState(false)
  const [managerCreate, setManagerCreate] = useState(false)

  const reloadAgents = useCallback(() => {
    return listAgents()
      .then((list) => {
        setAgents(list)
        setSelectedAgentId((current) => {
          if (current && list.some((a) => a.id === current && a.enabled)) return current
          const firstEnabled = list.find((a) => a.enabled)
          return firstEnabled?.id ?? null
        })
      })
      .catch((error) => toast.error(error instanceof Error ? error.message : String(error)))
  }, [])

  useEffect(() => {
    // 仅打开时拉一次；选中由用户改，后续由弹框 onChanged 回调刷新。
    if (open) void reloadAgents()
  }, [open, reloadAgents])

  const handleSelectedAgentIdChange = useCallback((id: number | null) => {
    setSelectedAgentId(id)
  }, [])

  const selectedAgent = agents.find((agent) => agent.id === selectedAgentId) || null

  return (
    <FloatingPanel open={open} onOpenChange={onOpenChange} title="市场 Agent" storageKey="mp-agent-panel">
      <AgentConversation
        agents={agents}
        selectedAgentId={selectedAgentId}
        onSelectedAgentIdChange={handleSelectedAgentIdChange}
        emptyHint={MARKETPLACE_EMPTY_HINT}
        composerActions={<>
          <Button
            variant="ghost"
            size="icon"
            className="size-8 shrink-0 rounded-lg"
            title="新建 Agent"
            onClick={() => {
              setManagerCreate(true)
              setManagerOpen(true)
            }}
          >
            <IconPlus className="size-4" />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            className="size-8 shrink-0 rounded-lg"
            title={selectedAgent ? `配置 ${selectedAgent.display_name || selectedAgent.name}` : "先选择一个 Agent"}
            disabled={!selectedAgentId}
            onClick={() => {
              setManagerCreate(false)
              setManagerOpen(true)
            }}
          >
            <IconSettings className="size-4" />
          </Button>
        </>}
        className="h-full"
      />
      <AgentManagerDialog
        open={managerOpen}
        onOpenChange={(value) => {
          setManagerOpen(value)
          if (!value) setManagerCreate(false)
        }}
        initialAgentId={managerCreate ? null : selectedAgentId}
        initialCreate={managerCreate}
        onChanged={() => { void reloadAgents() }}
      />
    </FloatingPanel>
  )
}
