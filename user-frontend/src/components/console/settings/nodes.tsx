import { Fragment, useMemo, useState } from "react"
import { Copy, RefreshCw, Server, Terminal as TerminalIcon } from "lucide-react"
import { useNavigate } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useCommonData } from "@/components/console/data-provider"
import { nodeAvailability, nodeCapacityLabel, nodeEditorOccupancyLabel, type NodeInfo } from "@/api/nodes"
import {
  formatBytes,
  machineFactRows,
  machineInfoLine,
  nodeEditorVersions,
  nodeEditors,
  nodeNetwork,
  ROLE_LABEL,
  STATUS_META,
} from "@/pages/manager/platform/nodes/types"

// 只读「节点」分区：与管理端节点管理页同款父子树形——管理节点（纯分组容器 / 可管理
// 客户端）为父行，其下执行节点为子行，未归属任何管理节点的执行节点落入末尾「未受管」
// 组。C 端用户只查看自己所属分组被授权、可控制的那部分节点，不做入驻/审批/分配等写
// 操作（那些由管理端负责）。数据来自 GET /api/v1/teams/my-nodes（含管理节点派生出的
// 执行子节点）。
//
// 节点 Tab 的列表直接展示：节点 / 系统 / CPU / 内存 / 节点客户端版本 / 编辑器 / 状态。
// 用户无需打开详情弹窗即可核对 /api/v1/teams/my-nodes 返回的机器字段。

/** 容器节点（纯分组容器）不暴露客户端版本、编辑器、容量等客户端字段。 */
function isContainer(node: NodeInfo): boolean {
  return Boolean(node.is_passive)
}

/** 一个节点是否为管理节点（含纯分组容器）。role 已把两类管理节点都投影成 management。 */
function isManagement(node: NodeInfo): boolean {
  return node.node_role === "management"
}

function canOpenTerminal(node: NodeInfo): boolean {
  return (
    !node.display_only &&
    !isContainer(node) &&
    node.status === "approved" &&
    Boolean(node.online ?? node.connected)
  )
}

/** 列表机器字段。字段位置固定，接口没有上报时直接说明，不再藏在节点名称副行里。 */
function MachineFactCell({ node, fact }: { node: NodeInfo | null; fact: "system" | "cpu" | "memory" }) {
  if (!node) return null
  if (node.display_only) return <span className="text-xs text-muted-foreground">未授权查看</span>
  if (isContainer(node)) return <span className="text-xs text-muted-foreground">无客户端</span>
  const row = machineFactRows(node.capabilities).find((item) => item.key === fact)
  return (
    <span className={row?.reported ? "text-xs whitespace-normal" : "text-xs text-muted-foreground"}>
      {row?.value || "尚未上报"}
    </span>
  )
}

/** 版本列：节点客户端版本（编辑器版本只在详情页显示）。 */
function VersionCell({ node }: { node: NodeInfo | null }) {
  if (!node) return null
  if (node.display_only) return <span className="text-xs text-muted-foreground">未授权查看</span>
  if (isContainer(node)) return <span className="text-xs text-muted-foreground">无客户端</span>
  const version = (node.capabilities?.client_version || "").trim()
  if (!version) return <span className="text-xs text-muted-foreground">尚未上报</span>
  return <span className="font-mono text-xs break-all">v{version.replace(/^v/i, "")}</span>
}

/** 编辑器列：已装编辑器 tag。容器/无节点 → 空。 */
function EditorsCell({ node }: { node: NodeInfo | null }) {
  if (!node || isContainer(node)) return null
  const editors = nodeEditors(node.capabilities)
  if (editors.length === 0) return <span className="text-xs text-muted-foreground">—</span>
  return (
    <div className="flex flex-wrap items-center gap-1">
      {editors.map((editor) => (
        <Badge key={editor} variant="secondary" className="text-[11px]">
          {editor}
        </Badge>
      ))}
    </div>
  )
}

/** 名称、角色、主机名和容量占用；系统/CPU/内存/版本由列表独立列展示。 */
function NodeCell({
  node,
  kindLabel,
  badgeClass,
  subTag,
}: {
  node: NodeInfo
  kindLabel: string
  badgeClass: string
  subTag?: { label: string; className: string }
}) {
  const hostname = (node.capabilities?.hostname || "").trim()
  // 仅归属展示的管理节点不暴露容量/占用（用户未被授权它本身）。
  const occupancyTags = node.display_only
    ? []
    : [nodeCapacityLabel(node), nodeEditorOccupancyLabel(node)].filter(Boolean)
  return (
    <div className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{node.node_name || node.node_id}</span>
        <Badge variant="outline" className={badgeClass}>
          {kindLabel}
        </Badge>
        {subTag ? (
          <Badge variant="secondary" className={subTag.className}>
            {subTag.label}
          </Badge>
        ) : null}
      </div>
      <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
        {node.display_only ? (
          <span>机器信息未授权查看</span>
        ) : hostname ? (
          <span>{hostname}</span>
        ) : (
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono">{node.node_id}</code>
        )}
      </div>
      {occupancyTags.length > 0 ? (
        <div className="flex flex-wrap items-center gap-1">
          {occupancyTags.map((tag) => (
            <Badge key={tag} variant="outline" className="text-[11px]">
              {tag}
            </Badge>
          ))}
        </div>
      ) : null}
    </div>
  )
}

/** 审批通过后按服务端心跳口径显示在线状态；连接存在不等于心跳仍新鲜。 */
function NodeStatus({ node }: { node: NodeInfo }) {
  const { t } = useTranslation()
  // 仅归属展示的管理节点：用户没被授权它本身，不暴露其在线/机器状态，只作树形归属。
  if (node.display_only) {
    return (
      <span className="text-xs text-muted-foreground">
        {t("consoleSettings.nodes.contextOnlyHint", "仅用于归属展示")}
      </span>
    )
  }
  if (isContainer(node)) {
    return (
      <span className="text-xs text-muted-foreground">
        {t("consoleSettings.nodes.container", "即用 · 无需安装")}
      </span>
    )
  }
  if (node.status === "approved") {
    const liveness = node.node_role === "execution"
      ? nodeAvailability(node).liveness
      : (node.online ?? node.connected)
        ? "online"
        : node.connected
          ? "heartbeat_timeout"
          : node.last_heartbeat_at
            ? "offline"
            : "awaiting"
    const labels: Record<string, string> = {
      online: t("consoleSettings.nodes.online", "在线"),
      heartbeat_timeout: t("consoleSettings.nodes.heartbeatTimeout", "连接存在 · 心跳超时"),
      offline: t("consoleSettings.nodes.offline", "离线"),
      awaiting: t("consoleSettings.nodes.awaiting", "待连接"),
    }
    return (
      <Badge
        variant={liveness === "online" ? "outline" : "secondary"}
        className={liveness === "online" ? "text-green-600 dark:text-green-400" : undefined}
      >
        {labels[liveness] || t("consoleSettings.nodes.offline", "离线")}
      </Badge>
    )
  }
  const meta = STATUS_META[node.status] || STATUS_META.unknown
  return (
    <Badge variant="outline" className={meta.className}>
      {meta.label}
    </Badge>
  )
}

export default function Nodes() {
  const navigate = useNavigate()
  const { t } = useTranslation()
  const { nodes, loadingNodes, nodesInited, reloadNodes } = useCommonData()
  const [detailNode, setDetailNode] = useState<NodeInfo | null>(null)

  // 与管理端 nodeGroups 同款：管理节点父行 + 执行节点子行 + 未受管合成组。
  const nodeGroups = useMemo<
    { key: string; manager: NodeInfo | null; children: NodeInfo[] }[]
  >(() => {
    const managers = nodes.filter(isManagement)
    const executions = nodes.filter((n) => n.node_role === "execution")
    const childrenByManager = new Map<string, NodeInfo[]>()
    for (const exe of executions) {
      const key = exe.manager_node_id || ""
      const list = childrenByManager.get(key) || []
      list.push(exe)
      childrenByManager.set(key, list)
    }
    const managerIds = new Set(managers.map((m) => m.node_id))
    const result: { key: string; manager: NodeInfo | null; children: NodeInfo[] }[] =
      managers.map((manager) => ({
        key: manager.node_id,
        manager,
        children: childrenByManager.get(manager.node_id) || [],
      }))
    const orphans = executions.filter(
      (e) => !e.manager_node_id || !managerIds.has(e.manager_node_id),
    )
    if (orphans.length > 0) {
      result.push({ key: "__unmanaged__", manager: null, children: orphans })
    }
    return result
  }, [nodes])

  const openTerminal = (node: NodeInfo) => {
    const name = encodeURIComponent(node.node_name || node.node_id)
    navigate(`/console/nodes/${encodeURIComponent(node.node_id)}/terminal?name=${name}`)
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex items-center justify-between">
        <div className="flex flex-col gap-0.5">
          <h2 className="flex items-center gap-2 text-base font-semibold">
            <Server className="size-4" />
            {t("consoleSettings.nodes.title", "节点")}
          </h2>
          <p className="text-sm text-muted-foreground">
            {t(
              "consoleSettings.nodes.description",
              "你所属分组被授权的节点。管理节点归拢执行节点，创建任务时选择一个空闲执行节点运行。",
            )}
          </p>
        </div>
        <Button variant="outline" size="sm" disabled={loadingNodes} onClick={() => void reloadNodes().catch((error) => toast.error(error instanceof Error ? error.message : "刷新节点失败"))}>
          <RefreshCw className={loadingNodes ? "animate-spin" : undefined} />
          {t("consoleSettings.nodes.refresh", "刷新")}
        </Button>
      </div>

      <div className="min-h-0 flex-1 overflow-auto rounded-md border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="min-w-[220px]">{t("consoleSettings.nodes.colNode", "节点")}</TableHead>
              <TableHead className="min-w-[150px]">{t("consoleSettings.nodes.colSystem", "系统")}</TableHead>
              <TableHead className="min-w-[180px]">CPU</TableHead>
              <TableHead className="min-w-[110px]">{t("consoleSettings.nodes.colMemory", "内存")}</TableHead>
              <TableHead className="min-w-[140px]">{t("consoleSettings.nodes.colVersion", "节点客户端版本")}</TableHead>
              <TableHead className="min-w-[180px]">{t("consoleSettings.nodes.colEditors", "支持的编辑器")}</TableHead>
              <TableHead className="min-w-[140px]">{t("consoleSettings.nodes.colStatus", "状态")}</TableHead>
              <TableHead className="min-w-[96px] text-right">{t("consoleSettings.nodes.colActions", "操作")}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {loadingNodes && !nodesInited ? (
              <TableRow>
                <TableCell colSpan={8} className="h-24 text-center">
                  <Spinner />
                </TableCell>
              </TableRow>
            ) : nodeGroups.length === 0 ? (
              <TableRow>
                <TableCell colSpan={8} className="h-24 text-center text-muted-foreground">
                  {t("consoleSettings.nodes.empty", "暂无可用节点，请联系管理员分配。")}
                </TableCell>
              </TableRow>
            ) : (
              nodeGroups.map((grp) => {
                const manager = grp.manager
                const container = manager ? isContainer(manager) : false
                return (
                  <Fragment key={grp.key}>
                    {/* 父行：管理节点（分组容器 / 管理客户端）或未受管合成组。 */}
                    <TableRow className="bg-muted/40">
                      <TableCell className="align-top">
                        {manager ? (
                          <NodeCell
                            node={manager}
                            kindLabel={ROLE_LABEL.management}
                            badgeClass="text-purple-600 dark:text-purple-400"
                            subTag={
                              manager.display_only
                                ? {
                                    label: t("consoleSettings.nodes.contextOnly", "仅归属展示"),
                                    className: "text-slate-500 dark:text-slate-400",
                                  }
                                : container
                                  ? {
                                      label: t("consoleSettings.nodes.container", "不可管理"),
                                      className: "text-slate-600 dark:text-slate-300",
                                    }
                                  : {
                                      label: t("consoleSettings.nodes.manageable", "可管理"),
                                      className: "text-emerald-600 dark:text-emerald-400",
                                    }
                            }
                          />
                        ) : (
                          <div className="flex flex-col gap-1">
                            <span className="font-medium text-muted-foreground">
                              {t("consoleSettings.nodes.unmanaged", "未受管 / 直连")}
                            </span>
                            <span className="text-xs text-muted-foreground">
                              {t("consoleSettings.nodes.unmanagedHint", "未归属任何管理节点的执行节点")}
                            </span>
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="align-top whitespace-normal">
                        <MachineFactCell node={manager} fact="system" />
                      </TableCell>
                      <TableCell className="align-top whitespace-normal">
                        <MachineFactCell node={manager} fact="cpu" />
                      </TableCell>
                      <TableCell className="align-top whitespace-normal">
                        <MachineFactCell node={manager} fact="memory" />
                      </TableCell>
                      <TableCell className="align-top whitespace-normal">
                        <VersionCell node={manager} />
                      </TableCell>
                      <TableCell className="align-top">
                        <EditorsCell node={manager} />
                      </TableCell>
                      <TableCell className="align-top">
                        {manager ? <NodeStatus node={manager} /> : null}
                      </TableCell>
                      <TableCell className="align-top text-right">
                        {manager ? (
                          <div className="flex justify-end gap-2">
                            <Button size="sm" variant="outline" onClick={() => setDetailNode(manager)}>
                              {t("consoleSettings.nodes.details", "详情")}
                            </Button>
                            {canOpenTerminal(manager) ? (
                              <Button size="sm" variant="outline" onClick={() => openTerminal(manager)}>
                                <TerminalIcon />
                                {t("consoleSettings.nodes.terminal", "终端")}
                              </Button>
                            ) : null}
                          </div>
                        ) : null}
                      </TableCell>
                    </TableRow>

                    {/* 子行：该管理节点下的执行节点。 */}
                    {grp.children.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={8} className="py-2 pl-10 text-xs text-muted-foreground">
                          {manager
                            ? t("consoleSettings.nodes.noExecution", "该管理节点下暂无执行节点。")
                            : t("consoleSettings.nodes.noOrphan", "无未受管执行节点。")}
                        </TableCell>
                      </TableRow>
                    ) : (
                      grp.children.map((node) => (
                        <TableRow key={node.node_id}>
                          <TableCell className="align-top pl-10 whitespace-normal">
                            <NodeCell
                              node={node}
                              kindLabel={ROLE_LABEL.execution}
                              badgeClass="text-blue-600 dark:text-blue-400"
                            />
                          </TableCell>
                          <TableCell className="align-top whitespace-normal">
                            <MachineFactCell node={node} fact="system" />
                          </TableCell>
                          <TableCell className="align-top whitespace-normal">
                            <MachineFactCell node={node} fact="cpu" />
                          </TableCell>
                          <TableCell className="align-top whitespace-normal">
                            <MachineFactCell node={node} fact="memory" />
                          </TableCell>
                          <TableCell className="align-top whitespace-normal">
                            <VersionCell node={node} />
                          </TableCell>
                          <TableCell className="align-top">
                            <EditorsCell node={node} />
                          </TableCell>
                          <TableCell className="align-top">
                            <NodeStatus node={node} />
                          </TableCell>
                          <TableCell className="align-top text-right">
                            <div className="flex justify-end gap-2">
                              <Button size="sm" variant="outline" onClick={() => setDetailNode(node)}>
                                {t("consoleSettings.nodes.details", "详情")}
                              </Button>
                              {canOpenTerminal(node) ? (
                                <Button size="sm" variant="outline" onClick={() => openTerminal(node)}>
                                  <TerminalIcon />
                                  {t("consoleSettings.nodes.terminal", "终端")}
                                </Button>
                              ) : null}
                            </div>
                          </TableCell>
                        </TableRow>
                      ))
                    )}
                  </Fragment>
                )
              })
            )}
          </TableBody>
        </Table>
      </div>

      <NodeDetailDialog
        open={detailNode !== null}
        node={detailNode}
        nodes={nodes}
        onClose={() => setDetailNode(null)}
      />
    </div>
  )
}

function DetailField({ label, children, mono = false }: { label: string; children: React.ReactNode; mono?: boolean }) {
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <span className="text-xs text-muted-foreground">{label}</span>
      <div className={mono ? "break-all rounded bg-muted px-2 py-1 font-mono text-xs" : "break-words text-sm"}>
        {children}
      </div>
    </div>
  )
}

function NodeDetailDialog({
  open,
  node,
  nodes,
  onClose,
}: {
  open: boolean
  node: NodeInfo | null
  nodes: NodeInfo[]
  onClose: () => void
}) {
  const { t } = useTranslation()
  if (!node) return null

  const container = isContainer(node)
  const status = STATUS_META[node.status] || STATUS_META.unknown
  const notReported = t("consoleSettings.nodes.detail.notReported", "尚未上报")
  const facts = machineFactRows(node.capabilities, notReported)
  const network = nodeNetwork(node.capabilities)
  const editorVersions = container ? [] : nodeEditorVersions(node.capabilities)
  const manager = node.manager_node_id
    ? nodes.find((candidate) => candidate.node_id === node.manager_node_id) || null
    : null
  const children = isManagement(node)
    ? nodes.filter((candidate) => candidate.node_role === "execution" && candidate.manager_node_id === node.node_id)
    : []
  const capacity = node.capacity
  const capacityItems = [
    capacity?.max_sessions
      ? t("consoleSettings.nodes.detail.maxSessionsValue", { count: capacity.max_sessions, defaultValue: `最多 ${capacity.max_sessions} 个并发会话` })
      : t("consoleSettings.nodes.detail.unlimitedSessions", "会话数不限"),
    capacity?.cpu_total
      ? t("consoleSettings.nodes.detail.allocatableCpuValue", { count: capacity.cpu_total, defaultValue: `可分配 CPU ${capacity.cpu_total} 核` })
      : null,
    capacity?.memory_total
      ? t("consoleSettings.nodes.detail.allocatableMemoryValue", { value: formatBytes(capacity.memory_total), defaultValue: `可分配内存 ${formatBytes(capacity.memory_total)}` })
      : null,
  ].filter(Boolean)

  const copyNodeId = async () => {
    try {
      await navigator.clipboard.writeText(node.node_id)
      toast.success(t("consoleSettings.nodes.detail.copied", "节点 ID 已复制"))
    } catch {
      toast.error(t("consoleSettings.nodes.detail.copyFailed", "复制失败"))
    }
  }

  const overview = (
    <div className="flex flex-col gap-5">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-base font-medium">{node.node_name || node.node_id}</span>
        <Badge variant="outline">{ROLE_LABEL[node.node_role] || node.node_role}</Badge>
        {node.display_only ? (
          <Badge variant="secondary">{t("consoleSettings.nodes.contextOnly", "仅归属展示")}</Badge>
        ) : node.status === "approved" ? (
          <NodeStatus node={node} />
        ) : (
          <Badge variant="outline" className={status.className}>{status.label}</Badge>
        )}
      </div>

      {node.display_only ? (
        <p className="rounded-md border border-dashed p-3 text-sm text-muted-foreground">
          {t("consoleSettings.nodes.detail.contextOnlyTelemetry", "该管理节点仅用于展示执行节点归属；你未获授权查看它的机器和运行时信息。")}
        </p>
      ) : container ? (
        <p className="rounded-md border border-dashed p-3 text-sm text-muted-foreground">
          {t("consoleSettings.nodes.detail.containerTelemetry", "这是纯分组容器，没有节点客户端，因此不会上报 CPU、内存、系统或客户端版本。")}
        </p>
      ) : Object.keys(node.capabilities || {}).length === 0 ? (
        <p className="rounded-md border border-dashed p-3 text-sm text-muted-foreground">
          {t("consoleSettings.nodes.detail.noTelemetry", "尚未收到该节点的机器信息上报；节点连接并完成上报后会在这里显示。")}
        </p>
      ) : !(node.online ?? node.connected) ? (
        <p className="rounded-md border border-dashed p-3 text-sm text-muted-foreground">
          {t("consoleSettings.nodes.detail.lastReportedTelemetry", "节点当前不在线，以下为最近一次上报的机器信息。")}
        </p>
      ) : null}

      <div className="grid gap-4 sm:grid-cols-2">
        <div className="flex min-w-0 flex-col gap-1">
          <span className="text-xs text-muted-foreground">{t("consoleSettings.nodes.detail.nodeId", "节点 ID")}</span>
          <div className="flex items-center gap-1">
            <code className="min-w-0 flex-1 break-all rounded bg-muted px-2 py-1 font-mono text-xs">{node.node_id}</code>
            <Button size="icon-xs" variant="ghost" onClick={() => void copyNodeId()} aria-label={t("consoleSettings.nodes.detail.copyNodeId", "复制节点 ID")}>
              <Copy />
            </Button>
          </div>
        </div>
        {node.node_role === "execution" ? (
          <DetailField label={t("consoleSettings.nodes.detail.manager", "归属管理节点")}>
            {manager?.node_name || manager?.node_id || node.manager_node_id || t("consoleSettings.nodes.detail.unmanaged", "未受管 / 直连")}
          </DetailField>
        ) : null}
        {!node.display_only && !container
          ? facts.map((fact) => (
              <DetailField key={fact.key} label={fact.label}>
                <span className={fact.reported ? undefined : "text-muted-foreground"}>
                  {fact.key === "client_version" && fact.reported
                    ? `v${fact.value.replace(/^v/i, "")}`
                    : fact.value}
                </span>
              </DetailField>
            ))
          : null}
        {!container && !node.display_only ? (
          <>
            <DetailField label={t("consoleSettings.nodes.detail.activeSessions", "运行中会话")}>
              {t("consoleSettings.nodes.detail.sessionCount", { count: node.active_sessions || 0, defaultValue: `${node.active_sessions || 0} 个` })}
            </DetailField>
            <DetailField label={t("consoleSettings.nodes.detail.editorOccupancy", "绑定的编辑器")}>
              {t("consoleSettings.nodes.detail.editorCount", { count: node.editor_occupancy || 0, defaultValue: `${node.editor_occupancy || 0} 个` })}
            </DetailField>
            <DetailField label={t("consoleSettings.nodes.detail.capacity", "调度容量")}>
              {capacityItems.join(" · ")}
            </DetailField>
          </>
        ) : null}
        {!node.display_only ? (
          <DetailField label={t("consoleSettings.nodes.detail.lastHeartbeat", "最近心跳")}>
            {node.last_heartbeat_at || notReported}
          </DetailField>
        ) : null}
        {!node.display_only && !container
          ? network.map((row) => (
              <DetailField key={row.label} label={row.label} mono>{row.value}</DetailField>
            ))
          : null}
        {node.capabilities?.docker ? (
          <DetailField label="Docker">
            {node.capabilities.docker === "true"
              ? t("consoleSettings.nodes.detail.supported", "支持")
              : t("consoleSettings.nodes.detail.unsupported", "不支持")}
          </DetailField>
        ) : null}
      </div>

      {!container && !node.display_only ? (
        <div className="flex flex-col gap-2">
          <span className="text-xs text-muted-foreground">{t("consoleSettings.nodes.detail.installedEditors", "已安装编辑器")}</span>
          <div className="overflow-hidden rounded border">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b bg-muted/40 text-xs text-muted-foreground">
                  <th className="px-3 py-2 text-left font-medium">{t("consoleSettings.nodes.detail.editor", "编辑器")}</th>
                  <th className="px-3 py-2 text-left font-medium">{t("consoleSettings.nodes.detail.version", "版本")}</th>
                  <th className="px-3 py-2 text-left font-medium">{t("consoleSettings.nodes.detail.installStatus", "安装状态")}</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {editorVersions.map((editor) => (
                  <tr key={editor.editor}>
                    <td className="px-3 py-2 font-medium">{editor.label}</td>
                    <td className="px-3 py-2 font-mono text-xs text-muted-foreground">
                      {editor.version ? `v${editor.version.replace(/^v/i, "")}` : "—"}
                    </td>
                    <td className="px-3 py-2">
                      <Badge variant={editor.installed ? "outline" : "secondary"}>
                        {editor.installed
                          ? t("consoleSettings.nodes.detail.installed", "已安装")
                          : t("consoleSettings.nodes.detail.notInstalled", "未安装")}
                      </Badge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="text-xs text-muted-foreground">
            {t("consoleSettings.nodes.detail.readonlyHint", "这里只展示节点上报的信息；安装和升级由管理员操作。")}
          </p>
        </div>
      ) : null}
    </div>
  )

  return (
    <Dialog open={open} onOpenChange={(value) => (value ? undefined : onClose())}>
      <DialogContent className="max-h-[88vh] overflow-y-auto sm:max-w-[760px]">
        <DialogHeader>
          <DialogTitle>{t("consoleSettings.nodes.detail.title", "节点详情")}</DialogTitle>
        </DialogHeader>
        {isManagement(node) ? (
          <Tabs defaultValue="overview">
            <TabsList>
              <TabsTrigger value="overview">{t("consoleSettings.nodes.detail.overview", "概览")}</TabsTrigger>
              <TabsTrigger value="executions">{t("consoleSettings.nodes.detail.executionNodes", "执行节点")}</TabsTrigger>
            </TabsList>
            <TabsContent value="overview" className="pt-4">{overview}</TabsContent>
            <TabsContent value="executions" className="pt-4">
              {children.length > 0 ? (
                <div className="flex flex-col divide-y rounded border">
                  {children.map((child) => (
                    <div key={child.node_id} className="flex items-center justify-between gap-3 px-3 py-2">
                      <div className="min-w-0">
                        <div className="truncate text-sm font-medium">{child.node_name || child.node_id}</div>
                        <div className="truncate text-xs text-muted-foreground">
                          {machineInfoLine(child.capabilities) || child.node_id}
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-2">
                        <Badge variant="secondary">{nodeCapacityLabel(child) || t("consoleSettings.nodes.detail.idle", "空闲")}</Badge>
                        <NodeStatus node={child} />
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="text-sm text-muted-foreground">
                  {t("consoleSettings.nodes.noExecution", "该管理节点下暂无执行节点。")}
                </p>
              )}
            </TabsContent>
          </Tabs>
        ) : overview}
      </DialogContent>
    </Dialog>
  )
}
