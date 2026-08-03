import { Fragment, useMemo } from "react"
import { RefreshCw, Server } from "lucide-react"
import { useTranslation } from "react-i18next"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useCommonData } from "@/components/console/data-provider"
import { nodeCapacityLabel, nodeEditorOccupancyLabel, type NodeInfo } from "@/api/nodes"
import {
  machineInfoLine,
  machineSpecsLine,
  nodeEditors,
  ROLE_LABEL,
  STATUS_META,
} from "@/pages/manager/platform/nodes/types"

// 只读「节点」分区：与管理端节点管理页同款父子树形——管理节点（纯分组容器 / 可管理
// 客户端）为父行，其下执行节点为子行，未归属任何管理节点的执行节点落入末尾「未受管」
// 组。C 端用户只查看自己所属分组被授权、可控制的那部分节点，不做入驻/审批/分配等写
// 操作（那些由管理端负责）。数据来自 GET /api/v1/teams/my-nodes（含管理节点派生出的
// 执行子节点）。
//
// 列布局与管理端对齐：节点 / 版本 / 支持的编辑器 / 状态，便于用户读到与管理端同款的信息
// 密度，但去掉仅管理员可见的「操作」列。

/** 容器节点（纯分组容器）不暴露客户端版本、编辑器、容量等客户端字段。 */
function isContainer(node: NodeInfo): boolean {
  return Boolean(node.is_passive)
}

/** 一个节点是否为管理节点（含纯分组容器）。role 已把两类管理节点都投影成 management。 */
function isManagement(node: NodeInfo): boolean {
  return node.node_role === "management"
}

/** 版本列：节点客户端版本（编辑器版本只在详情页显示）。容器/无节点 → 空。 */
function VersionCell({ node }: { node: NodeInfo | null }) {
  if (!node || isContainer(node)) return null
  const version = (node.capabilities?.client_version || "").trim()
  if (!version) return <span className="text-xs text-muted-foreground">—</span>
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

/** 名称 + 角色徽标 + 机器信息/规格 + 容量占用（与管理端 renderNodeCell 同款；编辑器另起一列）。 */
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
  const caps = node.capabilities
  const showSpecs = !isContainer(node)
  const infoLine = machineInfoLine(caps)
  const specsLine = showSpecs ? machineSpecsLine(caps) : ""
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
        {infoLine ? (
          <span>{infoLine}</span>
        ) : (
          <code className="rounded bg-muted px-1.5 py-0.5 font-mono">{node.node_id}</code>
        )}
      </div>
      {specsLine ? <div className="text-xs text-muted-foreground">{specsLine}</div> : null}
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

/** 审批通过后只显示在线/离线；纯分组容器即用无需安装（与管理端 renderClientStatus 同款）。 */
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
    return (
      <Badge
        variant={node.connected ? "outline" : "secondary"}
        className={node.connected ? "text-green-600 dark:text-green-400" : undefined}
      >
        {node.connected
          ? t("consoleSettings.nodes.online", "在线")
          : t("consoleSettings.nodes.offline", "离线")}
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
  const { t } = useTranslation()
  const { nodes, loadingNodes, nodesInited, reloadNodes } = useCommonData()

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
        <Button variant="outline" size="sm" disabled={loadingNodes} onClick={() => reloadNodes()}>
          <RefreshCw className={loadingNodes ? "animate-spin" : undefined} />
          {t("consoleSettings.nodes.refresh", "刷新")}
        </Button>
      </div>

      <div className="min-h-0 flex-1 overflow-auto rounded-md border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="min-w-[220px]">{t("consoleSettings.nodes.colNode", "节点")}</TableHead>
              <TableHead className="w-[110px]">{t("consoleSettings.nodes.colVersion", "版本")}</TableHead>
              <TableHead className="w-[180px]">{t("consoleSettings.nodes.colEditors", "支持的编辑器")}</TableHead>
              <TableHead className="w-[140px]">{t("consoleSettings.nodes.colStatus", "状态")}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {loadingNodes && !nodesInited ? (
              <TableRow>
                <TableCell colSpan={4} className="h-24 text-center">
                  <Spinner />
                </TableCell>
              </TableRow>
            ) : nodeGroups.length === 0 ? (
              <TableRow>
                <TableCell colSpan={4} className="h-24 text-center text-muted-foreground">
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
                      <TableCell className="align-top">
                        <VersionCell node={manager} />
                      </TableCell>
                      <TableCell className="align-top">
                        <EditorsCell node={manager} />
                      </TableCell>
                      <TableCell className="align-top">
                        {manager ? <NodeStatus node={manager} /> : null}
                      </TableCell>
                    </TableRow>

                    {/* 子行：该管理节点下的执行节点。 */}
                    {grp.children.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={4} className="py-2 pl-10 text-xs text-muted-foreground">
                          {manager
                            ? t("consoleSettings.nodes.noExecution", "该管理节点下暂无执行节点。")
                            : t("consoleSettings.nodes.noOrphan", "无未受管执行节点。")}
                        </TableCell>
                      </TableRow>
                    ) : (
                      grp.children.map((node) => (
                        <TableRow key={node.node_id}>
                          <TableCell className="align-top pl-10">
                            <NodeCell
                              node={node}
                              kindLabel={ROLE_LABEL.execution}
                              badgeClass="text-blue-600 dark:text-blue-400"
                            />
                          </TableCell>
                          <TableCell className="align-top">
                            <VersionCell node={node} />
                          </TableCell>
                          <TableCell className="align-top">
                            <EditorsCell node={node} />
                          </TableCell>
                          <TableCell className="align-top">
                            <NodeStatus node={node} />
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
    </div>
  )
}
