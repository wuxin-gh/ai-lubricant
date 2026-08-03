/**
 * 节点审批弹窗（列表「审批」与入驻弹窗连接成功后共用同一个入口）。
 *
 * 审批不再是列表里点一下就直接生效：无论从列表进入，还是节点刚连回服务端，都先进
 * 这个弹窗核对节点上报的详细信息（机器规格、已装编辑器、客户端内网/公网 IP、服务端
 * 看到的连接地址），确认无误后再点「通过审批」。
 *
 * 面板本体 NodeInfoPanel 是内联组件（不是 Dialog），所以可以被入驻弹窗直接嵌进去，
 * 不会出现双层 Dialog。
 */
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import type { NodeInfo } from "@/@admin-port/api/nodes"
import {
  ROLE_LABEL,
  STATUS_META,
  machineInfoLine,
  machineSpecs,
  nodeEditors,
  nodeNetwork,
} from "./types"

/** 节点上报信息只读面板：状态、ID、机器规格、编辑器、网络地址。 */
export function NodeInfoPanel({ node }: { node?: NodeInfo | null }) {
  if (!node) {
    return <p className="text-sm text-muted-foreground">节点信息尚未上报，请稍候。</p>
  }
  const status = STATUS_META[node.status] || STATUS_META.unknown
  const specs = machineSpecs(node.capabilities)
  const editors = nodeEditors(node.capabilities)
  const network = nodeNetwork(node.capabilities)
  const machine = machineInfoLine(node.capabilities)

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-base font-medium">{node.node_name || node.node_id}</span>
        <Badge variant="outline">{ROLE_LABEL[node.role] || node.role}</Badge>
        {node.connected ? (
          <Badge variant="outline" className="text-green-600 dark:text-green-400">
            已连回
          </Badge>
        ) : null}
        <Badge variant="outline" className={status.className}>
          {status.label}
        </Badge>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">节点 ID</span>
          <code className="break-all rounded bg-muted px-2 py-1 font-mono text-xs">{node.node_id}</code>
        </div>
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">机器信息</span>
          <span className="text-sm">{machine || "尚未上报"}</span>
        </div>
        {specs.map((spec) => (
          <div key={spec.label} className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">{spec.label}</span>
            <span className="text-sm">{spec.value}</span>
          </div>
        ))}
        {network.map((row) => (
          <div key={row.label} className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">{row.label}</span>
            <code className="break-all rounded bg-muted px-2 py-1 font-mono text-xs">{row.value}</code>
          </div>
        ))}
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">最近心跳</span>
          <span className="text-sm">{node.last_heartbeat_at || "尚未上报"}</span>
        </div>
        {editors.length > 0 ? (
          <div className="flex flex-col gap-1 sm:col-span-2">
            <span className="text-xs text-muted-foreground">已安装的支持编辑器</span>
            <div className="flex flex-wrap gap-1">
              {editors.map((editor) => (
                <Badge key={editor} variant="secondary">
                  {editor}
                </Badge>
              ))}
            </div>
          </div>
        ) : null}
      </div>
    </div>
  )
}

export function ApproveNodeModal({
  open,
  node,
  submitting,
  onApprove,
  onClose,
}: {
  open: boolean
  node: NodeInfo | null
  submitting?: boolean
  onApprove: (nodeId: string) => void
  onClose: () => void
}) {
  if (!node) return null
  const alreadyApproved = node.status === "approved"

  return (
    <Dialog open={open} onOpenChange={(value) => (value ? undefined : onClose())}>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-[680px]">
        <DialogHeader>
          <DialogTitle>{alreadyApproved ? "节点信息" : "审批节点"}</DialogTitle>
        </DialogHeader>

        <Alert>
          <AlertDescription>
            {alreadyApproved
              ? "该节点已审批通过，下面是它上报的详细信息。"
              : "核对节点上报的机器信息与来源地址后再通过审批。审批通过后该节点即可接受派活。"}
          </AlertDescription>
        </Alert>

        <NodeInfoPanel node={node} />

        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            {alreadyApproved ? "关闭" : "暂不审批"}
          </Button>
          {alreadyApproved ? null : (
            <Button disabled={submitting} onClick={() => onApprove(node.node_id)}>
              {submitting ? <Spinner /> : null}
              通过审批
            </Button>
          )}
        </div>
      </DialogContent>
    </Dialog>
  )
}
