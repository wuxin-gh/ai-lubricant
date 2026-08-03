import { useEffect, useState } from "react"
import { Copy } from "lucide-react"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { toast } from "sonner"
import {
  getLatestNodeVersion,
  installNodeEditor,
  selfUpgradeNode,
  upgradeNodeEditor,
  type NodeInfo,
} from "@/@admin-port/api/nodes"
import { getManagerEditors, type EditorInstance } from "@/api/editorClient"
import {
  ROLE_LABEL,
  STATUS_META,
  machineInfoLine,
  machineSpecs,
  nodeEditorVersions,
  nodeNetwork,
} from "./types"
import { copyText } from "./install-guide"

/** 机器信息主行（带兜底文案），用于客户端列表的子项副行。 */
function machineInfo(node: NodeInfo) {
  return machineInfoLine(node.capabilities) || "尚未上报"
}

/** 一个管理节点是否为纯分组容器（无客户端）。 */
function isContainer(node: NodeInfo): boolean {
  return Boolean(node.is_passive)
}

/** 去掉版本串前缀 v，统一展示。 */
function cleanVersion(v: string): string {
  return v.replace(/^v/i, "")
}

/**
 * 编辑器版本 + 在线安装/升级，作为概览底部的编辑器管理区。表格三列：编辑器 / 当前版本 / 操作。
 * 已装显示版本号 + 「升级」；未装显示「未安装」+ 「安装」。安装/升级是同步阻塞调用
 * （后端等节点跑完官方命令再回 ack），成功后回调父层刷新，版本号随之更新。
 */
function EditorManagement({ node, onChanged }: { node: NodeInfo; onChanged?: () => void }) {
  const [busy, setBusy] = useState<string | null>(null)
  const editors = nodeEditorVersions(node.capabilities)
  const online = node.connected

  const run = async (editor: string, action: "install" | "upgrade") => {
    setBusy(editor)
    try {
      const res =
        action === "install"
          ? await installNodeEditor(node.node_id, editor)
          : await upgradeNodeEditor(node.node_id, editor)
      toast.success(
        `${action === "install" ? "已安装" : "已升级"} ${editor}${res.version ? ` → v${cleanVersion(res.version)}` : ""}`,
      )
      onChanged?.()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `${action === "install" ? "安装" : "升级"}失败`)
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="flex flex-col gap-3">
      <span className="text-xs text-muted-foreground">编辑器</span>
      {!online ? (
        <p className="text-xs text-muted-foreground">节点离线，连接后可安装或升级编辑器。</p>
      ) : null}
      <div className="overflow-hidden rounded border">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b bg-muted/40 text-xs text-muted-foreground">
              <th className="px-3 py-2 text-center font-medium">编辑器</th>
              <th className="px-3 py-2 text-center font-medium">当前版本</th>
              <th className="px-3 py-2 text-center font-medium">操作</th>
            </tr>
          </thead>
          <tbody className="divide-y">
            {editors.map((e) => (
              <tr key={e.editor}>
                <td className="px-3 py-2 text-center font-medium">{e.label}</td>
                <td className="px-3 py-2 text-center text-muted-foreground">
                  {e.installed ? (
                    e.version ? (
                      <span className="font-mono">v{cleanVersion(e.version)}</span>
                    ) : (
                      "已安装 · 版本未知"
                    )
                  ) : (
                    "未安装"
                  )}
                </td>
                <td className="px-3 py-2 text-center">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={!online || busy !== null}
                    onClick={() => void run(e.editor, e.installed ? "upgrade" : "install")}
                  >
                    {busy === e.editor ? <Spinner /> : null}
                    {e.installed ? "升级" : "安装"}
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-muted-foreground">
        安装/升级会在节点上执行该编辑器的官方命令，可能耗时数分钟，请耐心等待。
      </p>
    </div>
  )
}

/** 客户端版本行 + （版本落后时的）自升级按钮。 */
function ClientVersionRow({
  node,
  latestVersion,
  onChanged,
}: {
  node: NodeInfo
  latestVersion: string
  onChanged?: () => void
}) {
  const [busy, setBusy] = useState(false)
  const current = (node.capabilities?.client_version || "").trim()
  // 版本串是 <date>-<sha>，非语义版本：不等即可更新（latest 非空且与当前不同）。
  const outdated = Boolean(latestVersion) && Boolean(current) && current !== latestVersion

  const doUpgrade = async () => {
    setBusy(true)
    try {
      await selfUpgradeNode(node.node_id)
      toast.success("已下发更新，节点将下载新版本并重启，稍后刷新查看版本")
      onChanged?.()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "下发更新失败")
    } finally {
      setBusy(false)
    }
  }

  if (!current) return null
  return (
    <div className="flex flex-col gap-1 sm:col-span-2">
      <span className="text-xs text-muted-foreground">客户端版本</span>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-sm break-all">v{cleanVersion(current)}</span>
        {outdated ? (
          <>
            <Badge variant="secondary" className="text-orange-600 dark:text-orange-400">
              可更新 → v{cleanVersion(latestVersion)}
            </Badge>
            <Button size="sm" variant="outline" disabled={!node.connected || busy} onClick={() => void doUpgrade()}>
              {busy ? <Spinner /> : null}
              更新
            </Button>
          </>
        ) : (
          <Badge variant="outline" className="text-green-600 dark:text-green-400">
            最新
          </Badge>
        )}
      </div>
    </div>
  )
}

function NodeOverview({
  node,
  latestVersion,
  onChanged,
}: {
  node: NodeInfo
  latestVersion: string
  onChanged?: () => void
}) {
  const status = STATUS_META[node.status] || STATUS_META.unknown
  // 客户端版本单独成行（带自升级按钮），故从通用规格里剔除。
  const specs = machineSpecs(node.capabilities).filter((s) => s.label !== "客户端版本")
  const network = nodeNetwork(node.capabilities)
  const showVersion = !isContainer(node)
  // 有客户端的节点（执行 / 管理客户端）才有编辑器可管理；纯分组容器没有。
  const showEditors = !isContainer(node)
  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-base font-medium">{node.node_name || node.node_id}</span>
        <Badge variant="outline">{ROLE_LABEL[node.role] || node.role}</Badge>
        {node.status === "approved" ? (
          <Badge variant={node.connected ? "outline" : "secondary"} className={node.connected ? "text-green-600 dark:text-green-400" : ""}>
            {node.connected ? "在线" : "离线"}
          </Badge>
        ) : (
          <Badge variant="outline" className={status.className}>{status.label}</Badge>
        )}
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">节点 ID</span>
          <div className="flex items-center gap-1">
            <code className="min-w-0 flex-1 break-all rounded bg-muted px-2 py-1 font-mono text-xs">{node.node_id}</code>
            <Button size="icon-xs" variant="ghost" onClick={() => void copyText(node.node_id)} aria-label="复制节点 ID"><Copy /></Button>
          </div>
        </div>
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">机器信息</span>
          <span className="text-sm">{machineInfo(node)}</span>
        </div>
        {specs.map((spec) => (
          <div key={spec.label} className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">{spec.label}</span>
            <span className="text-sm">{spec.value}</span>
          </div>
        ))}
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">运行中会话</span>
          <span className="text-sm">{node.active_session_ids.length} 个</span>
        </div>
        <div className="flex flex-col gap-1">
          <span className="text-xs text-muted-foreground">最近心跳</span>
          <span className="text-sm">{node.last_heartbeat_at || "尚未上报"}</span>
        </div>
        {network.map((row) => (
          <div key={row.label} className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">{row.label}</span>
            <code className="rounded bg-muted px-2 py-1 font-mono text-xs break-all">{row.value}</code>
          </div>
        ))}
        {node.capabilities?.docker ? (
          <div className="flex flex-col gap-1">
            <span className="text-xs text-muted-foreground">Docker</span>
            <span className="text-sm">{node.capabilities.docker === "true" ? "支持" : "不支持"}</span>
          </div>
        ) : null}
      </div>
      {/* 客户端版本单独放在概览最下方整行显示（版本串较长，独占一行更清晰）。 */}
      {showVersion ? (
        <ClientVersionRow node={node} latestVersion={latestVersion} onChanged={onChanged} />
      ) : null}
      {/* 编辑器安装/升级表放在概览最底部（纯分组容器无客户端，不显示）。 */}
      {showEditors ? <EditorManagement node={node} onChanged={onChanged} /> : null}
    </div>
  )
}

/**
 * 该节点绑定的编辑器实例（EditorInstance）列表，作为执行节点详情的独立 tab。
 * 注意：这与概览底部的「编辑器安装/升级表」是两套数据——那张表是节点上装没装
 * claude/codex/... 这几个 CLI（从 capabilities 派生）；这里是用户创建、通过
 * node_id 绑定到本节点的 provider 编辑器实例（editors 表的行）。
 * 数据来自管理端 GET /api/v1/teams/editors?node_id=<id>（后端按 node_id 过滤）。
 */
function NodeEditorInstances({ nodeId }: { nodeId: string }) {
  const [loading, setLoading] = useState(true)
  const [editors, setEditors] = useState<EditorInstance[]>([])

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    void getManagerEditors({ node_id: nodeId })
      .then((res) => {
        if (!cancelled) setEditors(res.rows)
      })
      .catch((err) => {
        if (!cancelled) {
          setEditors([])
          toast.error(err instanceof Error ? err.message : "加载编辑器实例失败")
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [nodeId])

  if (loading) {
    return (
      <div className="flex justify-center py-8">
        <Spinner />
      </div>
    )
  }
  if (editors.length === 0) {
    return <p className="text-sm text-muted-foreground">该节点暂无编辑器实例。</p>
  }
  return (
    <div className="flex flex-col divide-y rounded border">
      {editors.map((editor) => (
        <div key={editor.id} className="flex items-center justify-between gap-3 px-3 py-2">
          <div className="min-w-0">
            <div className="truncate text-sm font-medium">{editor.name || editor.id}</div>
            <div className="truncate text-xs text-muted-foreground">
              项目: {editor.project_id || "未绑定"} · {editor.sessions?.length || 0} 会话
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            <Badge variant="secondary">{editor.provider}</Badge>
            <Badge variant="outline">{editor.status}</Badge>
          </div>
        </div>
      ))}
    </div>
  )
}

export function NodeDetailModal({
  open,
  node,
  nodes,
  onClose,
  onChanged,
}: {
  open: boolean
  node: NodeInfo | null
  nodes: NodeInfo[]
  onClose: () => void
  /** 编辑器安装/升级、节点自升级成功后触发，父层据此刷新节点列表。 */
  onChanged?: () => void
}) {
  const [latestVersion, setLatestVersion] = useState("")
  // 打开弹窗时拉一次服务端托管的最新节点版本，用于「更新」按钮判定。
  useEffect(() => {
    if (!open) return
    let cancelled = false
    void getLatestNodeVersion()
      .then((v) => {
        if (!cancelled) setLatestVersion(v)
      })
      .catch(() => {
        if (!cancelled) setLatestVersion("")
      })
    return () => {
      cancelled = true
    }
  }, [open])

  if (!node) return null
  const children = node.role === "management"
    ? nodes.filter((candidate) => candidate.role === "execution" && candidate.manager_node_id === node.node_id)
    : []
  const hasClients = node.role === "management"
  // 执行节点才展示「编辑器列表」tab（编辑器实例通过 node_id 绑定到执行节点）。
  const hasEditorList = node.role === "execution"

  const overview = <NodeOverview node={node} latestVersion={latestVersion} onChanged={onChanged} />

  return (
    <Dialog open={open} onOpenChange={(value) => (value ? undefined : onClose())}>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-[680px]">
        <DialogHeader>
          <DialogTitle>节点详情</DialogTitle>
        </DialogHeader>
        {hasClients || hasEditorList ? (
          <Tabs defaultValue="overview">
            <TabsList>
              <TabsTrigger value="overview">概览</TabsTrigger>
              {hasClients ? <TabsTrigger value="clients">客户端列表</TabsTrigger> : null}
              {hasEditorList ? <TabsTrigger value="editor-list">编辑器列表</TabsTrigger> : null}
            </TabsList>
            <TabsContent value="overview" className="pt-4">{overview}</TabsContent>
            {hasClients ? (
              <TabsContent value="clients" className="pt-4">
                {children.length ? (
                  <div className="flex flex-col divide-y rounded border">
                    {children.map((child) => (
                      <div key={child.node_id} className="flex items-center justify-between gap-3 px-3 py-2">
                        <div className="min-w-0"><div className="truncate text-sm font-medium">{child.node_name || child.node_id}</div><div className="truncate text-xs text-muted-foreground">{machineInfo(child)}</div></div>
                        <Badge variant="outline" className={(STATUS_META[child.status] || STATUS_META.unknown).className}>{(STATUS_META[child.status] || STATUS_META.unknown).label}</Badge>
                      </div>
                    ))}
                  </div>
                ) : <p className="text-sm text-muted-foreground">该管理节点下暂无执行节点。</p>}
              </TabsContent>
            ) : null}
            {hasEditorList ? (
              <TabsContent value="editor-list" className="pt-4">
                <NodeEditorInstances nodeId={node.node_id} />
              </TabsContent>
            ) : null}
          </Tabs>
        ) : (
          overview
        )}
      </DialogContent>
    </Dialog>
  )
}
