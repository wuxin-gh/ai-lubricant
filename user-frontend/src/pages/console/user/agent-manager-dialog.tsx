/** Agent 配置详情弹框；配置内容与完整管理页面共用同一工作区。 */
import {
  Dialog,
  DialogContent,
} from "@/components/ui/dialog"
import AgentManagerWorkspace from "@/pages/console/user/agent-manager"

export interface AgentManagerDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** 打开时直接定位某个 Agent 的详情。 */
  initialAgentId?: number | null
  /** 打开时直接进入新建 Agent 表单。 */
  initialCreate?: boolean
  /** Agent 发生变更后回调，供宿主刷新自己的 Agent 列表。 */
  onChanged?: () => void
}

export default function AgentManagerDialog({
  open,
  onOpenChange,
  initialAgentId = null,
  initialCreate = false,
  onChanged,
}: AgentManagerDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="h-[80vh] max-h-[90vh] w-[92vw] max-w-4xl overflow-hidden p-0 sm:max-w-4xl">
        {open && (
          <AgentManagerWorkspace
            showAgentList={false}
            initialAgentId={initialAgentId}
            initialCreate={initialCreate}
            onChanged={onChanged}
            className="rounded-none border-0 shadow-none [&>div:first-child]:pr-14"
          />
        )}
      </DialogContent>
    </Dialog>
  )
}
