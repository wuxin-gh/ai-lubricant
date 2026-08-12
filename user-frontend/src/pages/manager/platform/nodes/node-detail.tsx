import { useEffect, useMemo, useState } from "react"
import { useNavigate } from "react-router-dom"
import { Copy } from "lucide-react"
import { IconPlayerStop, IconPlugConnected, IconTerminal2, IconTrash } from "@tabler/icons-react"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { toast } from "sonner"
import {
  closeNodeTerminal,
  getLatestNodeVersion,
  installNodeEditor,
  interruptNodeTerminal,
  listNodeTerminals,
  runtimeUpgradeNode,
  selfUpgradeNode,
  upgradeNodeEditor,
  type NodeInfo,
  type NodeTerminalStatus,
} from "@/@admin-port/api/nodes"
import { editorDisplayName, getManagerEditors, type EditorInstance } from "@/api/editorClient"
import {
  ROLE_LABEL,
  STATUS_META,
  machineInfoLine,
  machineSpecs,
  nodeEditorVersions,
  nodeNetwork,
} from "./types"
import { copyText } from "./install-guide"
import { NodeShellApproval } from "./node-shell-approval"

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
      <span className="text-xs text-muted-foreground">编辑器客户端</span>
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

/** Go 节点程序更新按钮；当前版本由环境表的版本列展示。 */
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

  if (!current) return <span className="text-xs text-muted-foreground">—</span>
  return outdated ? (
    <Button size="sm" variant="outline" disabled={!node.connected || busy} onClick={() => void doUpgrade()}>
      {busy ? <Spinner /> : null}
      更新
    </Button>
  ) : (
    <span className="text-xs text-muted-foreground">已是最新</span>
  )
}

/** 节点运行环境：Go 客户端、Node.js/npm、runtime 与编辑器客户端。 */
function NodeEnvironment({
  node,
  latestVersion,
  onChanged,
}: {
  node: NodeInfo
  latestVersion: string
  onChanged?: () => void
}) {
  const [runtimeBusy, setRuntimeBusy] = useState(false)
  const caps = node.capabilities || {}
  const runtimeVersion = (caps.runtime_version || "").trim()

  const upgradeRuntime = async () => {
    setRuntimeBusy(true)
    try {
      const result = await runtimeUpgradeNode(node.node_id)
      toast.success(
        result.target_version
          ? `runtime 已更新至 v${cleanVersion(result.target_version)}`
          : "runtime 已安装或更新",
      )
      onChanged?.()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "runtime 更新失败")
    } finally {
      setRuntimeBusy(false)
    }
  }

  const environmentRows = [
    { label: "Go 节点程序", value: (caps.client_version || "").trim() },
    { label: "Node.js", value: (caps.node_version || "").trim() },
    { label: "npm", value: (caps.npm_version || "").trim() },
  ]

  return (
    <div className="flex flex-col gap-5">
      <div className="overflow-hidden rounded border">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b bg-muted/40 text-xs text-muted-foreground">
              <th className="px-3 py-2 text-left font-medium">组件</th>
              <th className="px-3 py-2 text-left font-medium">当前版本</th>
              <th className="px-3 py-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody className="divide-y">
            {environmentRows.map((row) => (
              <tr key={row.label}>
                <td className="px-3 py-2 font-medium">{row.label}</td>
                <td className={`px-3 py-2 ${row.value ? "font-mono" : "text-destructive"}`}>
                  {row.value ? `v${cleanVersion(row.value)}` : "未安装或未上报"}
                </td>
                <td className="px-3 py-2 text-right">
                  {row.label === "Go 节点程序" ? (
                    <ClientVersionRow node={node} latestVersion={latestVersion} onChanged={onChanged} />
                  ) : (
                    <span className="text-xs text-muted-foreground">请在节点主机配置</span>
                  )}
                </td>
              </tr>
            ))}
            <tr>
              <td className="px-3 py-2 font-medium">agent-compose runtime</td>
              <td className={`px-3 py-2 ${runtimeVersion ? "font-mono" : "text-destructive"}`}>
                {runtimeVersion ? `v${cleanVersion(runtimeVersion)}` : "未安装"}
              </td>
              <td className="px-3 py-2 text-right">
                <Button
                  size="sm"
                  variant="outline"
                  disabled={!node.connected || runtimeBusy}
                  onClick={() => void upgradeRuntime()}
                >
                  {runtimeBusy ? <Spinner /> : null}
                  {runtimeVersion ? "更新" : "安装"}
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      {!caps.node_version || !caps.npm_version ? (
        <p className="text-xs text-destructive">
          runtime 和编辑器客户端依赖 Node.js/npm，请先在节点主机完成基础环境安装。
        </p>
      ) : null}
      <EditorManagement node={node} onChanged={onChanged} />
    </div>
  )
}

function NodeOverview({ node }: { node: NodeInfo }) {
  const status = STATUS_META[node.status] || STATUS_META.unknown
  // 版本与升级操作统一放到「环境」tab，概览只展示机器、网络和运行状态。
  const specs = machineSpecs(node.capabilities).filter((s) => s.label !== "客户端版本")
  const network = nodeNetwork(node.capabilities)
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
            <div className="truncate text-sm font-medium">{editorDisplayName(editor)}</div>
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

/** 把节点/服务端给的时间（RFC3339 或 epoch 秒）转成本地可读串。 */
function formatMoment(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—"
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString()
}

/** 运行时长（从 started_at 到现在），供「正在跑」的命令展示。 */
function formatElapsed(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === "") return ""
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value)
  if (Number.isNaN(date.getTime())) return ""
  const seconds = Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000))
  if (seconds < 60) return `${seconds} 秒`
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟`
  return `${Math.floor(seconds / 3600)} 小时 ${Math.floor((seconds % 3600) / 60)} 分`
}

/**
 * 节点终端管理：列出该节点上所有活着的宿主机终端，看清每个在跑什么、谁在用，
 * 并提供续接 / 终止命令 / 关闭终端三个动作。
 *
 * 数据以节点为准（节点持有 PTY），服务端只补两件节点不知道的事：owner（谁开的）
 * 和 agent 归因（同一条命令行是 agent 注入还是操作者手敲）。「终止命令」发 Ctrl-C
 * 保留终端；「关闭终端」杀掉 PTY，里面跑的东西一并结束——所以关闭前二次确认。
 */
function NodeTerminals({ node }: { node: NodeInfo }) {
  const navigate = useNavigate()
  const [loading, setLoading] = useState(true)
  const [terminals, setTerminals] = useState<NodeTerminalStatus[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState("")
  const nodeId = node.node_id

  const refresh = useMemo(
    () => async (showSpinner: boolean) => {
      if (showSpinner) setLoading(true)
      try {
        setTerminals(await listNodeTerminals(nodeId))
        setError("")
      } catch (err) {
        setTerminals([])
        setError(err instanceof Error ? err.message : "加载终端列表失败")
      } finally {
        if (showSpinner) setLoading(false)
      }
    },
    [nodeId],
  )

  // 首次加载 + 每 5 秒轮询：命令状态（running / current_command）随时在变，
  // 管理页要看到当前值而不是打开那一刻的快照。
  useEffect(() => {
    let cancelled = false
    void refresh(true)
    const timer = window.setInterval(() => {
      if (!cancelled) void refresh(false)
    }, 5000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [refresh])

  const interrupt = async (terminal: NodeTerminalStatus) => {
    setBusy(terminal.id)
    try {
      const res = await interruptNodeTerminal(nodeId, terminal.id)
      toast.success(res.agent_command_interrupted ? "已中断该终端的 agent 命令" : "已发送中断")
      await refresh(false)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "中断失败")
    } finally {
      setBusy(null)
    }
  }

  const close = async (terminal: NodeTerminalStatus) => {
    const warning = terminal.running
      ? `该终端正在运行「${terminal.current_command}」，关闭会一并终止它。确认关闭？`
      : "关闭后该终端的 shell 与工作目录都会丢失。确认关闭？"
    if (!window.confirm(warning)) return
    setBusy(terminal.id)
    try {
      await closeNodeTerminal(nodeId, terminal.id)
      toast.success("已关闭终端")
      await refresh(false)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "关闭失败")
    } finally {
      setBusy(null)
    }
  }

  // 续接：带上这个终端的 id 打开全屏终端页，服务端据此重连同一个 PTY
  // （cwd 与前台进程都还在），而不是开一个新 shell。
  const attach = (terminal: NodeTerminalStatus) => {
    navigate(
      `/manager/nodes/${encodeURIComponent(nodeId)}/terminal?terminal_id=${encodeURIComponent(terminal.id)}`,
    )
  }

  if (!node.connected) {
    return <p className="text-sm text-muted-foreground">节点离线，无法查看终端。节点重连后终端会自动恢复。</p>
  }
  if (loading) {
    return (
      <div className="flex justify-center py-8">
        <Spinner />
      </div>
    )
  }
  if (error) {
    return (
      <div className="flex flex-col items-start gap-2">
        <p className="text-sm text-destructive">{error}</p>
        <Button size="sm" variant="outline" onClick={() => void refresh(true)}>
          重试
        </Button>
      </div>
    )
  }
  if (terminals.length === 0) {
    return (
      <div className="flex flex-col items-start gap-3">
        <p className="text-sm text-muted-foreground">该节点当前没有打开的终端。</p>
        <Button size="sm" variant="outline" onClick={() => navigate(`/manager/nodes/${encodeURIComponent(nodeId)}/terminal`)}>
          <IconTerminal2 />
          打开终端
        </Button>
      </div>
    )
  }

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between">
        <span className="text-xs text-muted-foreground">
          共 {terminals.length} 个终端 · 每 5 秒刷新
        </span>
        <Button size="sm" variant="outline" onClick={() => void refresh(true)}>
          刷新
        </Button>
      </div>
      <div className="flex flex-col divide-y rounded border">
        {terminals.map((terminal) => (
          <div key={terminal.id} className="flex flex-col gap-2 px-3 py-3">
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={terminal.source === "agent" ? "default" : "secondary"}>
                {terminal.source === "agent" ? "Agent 使用" : "个人使用"}
              </Badge>
              {terminal.running ? (
                <Badge variant="outline" className="text-amber-600 dark:text-amber-400">
                  运行中{formatElapsed(terminal.started_at) ? ` · ${formatElapsed(terminal.started_at)}` : ""}
                </Badge>
              ) : (
                <Badge variant="outline">空闲</Badge>
              )}
              {terminal.browser_attached ? <Badge variant="outline">有人在看</Badge> : null}
              {!terminal.managed ? (
                <Badge variant="outline" className="text-muted-foreground">
                  无服务端桥
                </Badge>
              ) : null}
              <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs text-muted-foreground">
                {terminal.id}
              </code>
            </div>
            <div className="grid gap-1 text-xs text-muted-foreground sm:grid-cols-2">
              <div className="min-w-0">
                <span>当前命令：</span>
                {terminal.current_command ? (
                  <code className="break-all font-mono text-foreground">{terminal.current_command}</code>
                ) : (
                  <span>尚未执行命令</span>
                )}
              </div>
              <div>占用者：{terminal.owner || "未知"}</div>
              <div>打开时间：{formatMoment(terminal.created_at)}</div>
              <div>命令开始：{formatMoment(terminal.started_at)}</div>
            </div>
            <div className="flex flex-wrap gap-1.5">
              <Button size="sm" variant="outline" onClick={() => attach(terminal)}>
                <IconPlugConnected />
                续接
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={busy !== null || !terminal.running}
                onClick={() => void interrupt(terminal)}
              >
                {busy === terminal.id ? <Spinner /> : <IconPlayerStop />}
                终止命令
              </Button>
              <Button
                size="sm"
                variant="outline"
                className="text-destructive"
                disabled={busy !== null}
                onClick={() => void close(terminal)}
              >
                {busy === terminal.id ? <Spinner /> : <IconTrash />}
                关闭终端
              </Button>
            </div>
          </div>
        ))}
      </div>
      <p className="text-xs text-muted-foreground">
        「终止命令」向终端发送 Ctrl-C，终端本身保留；「关闭终端」会杀掉 shell，里面运行的任务一并结束。
        浏览器断开不会结束终端——长时间无人观看的终端由服务端按闲置策略回收。
      </p>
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
  const hasShellApproval = node.role === "execution"
  // 有客户端的节点才有宿主机终端可管理（纯分组容器没有进程，开不出 PTY）。
  const hasEnvironment = !isContainer(node)
  const hasTerminals = !isContainer(node) && node.capabilities?.terminal === "true"

  const overview = <NodeOverview node={node} />

  return (
    <Dialog open={open} onOpenChange={(value) => (value ? undefined : onClose())}>
      <DialogContent className="flex h-[720px] max-h-[90vh] flex-col overflow-hidden sm:max-w-[820px]">
        <DialogHeader className="shrink-0">
          <DialogTitle>节点详情</DialogTitle>
        </DialogHeader>
        {hasClients || hasEnvironment || hasEditorList || hasShellApproval || hasTerminals ? (
          <Tabs defaultValue="overview" className="flex min-h-0 flex-1 flex-col">
            <TabsList className="shrink-0">
              <TabsTrigger value="overview">概览</TabsTrigger>
              {hasClients ? <TabsTrigger value="clients">客户端列表</TabsTrigger> : null}
              {hasEnvironment ? <TabsTrigger value="environment">环境</TabsTrigger> : null}
              {hasEditorList ? <TabsTrigger value="editor-list">编辑器列表</TabsTrigger> : null}
              {hasShellApproval ? <TabsTrigger value="shell-approval">授权配置</TabsTrigger> : null}
              {hasTerminals ? <TabsTrigger value="terminals">终端</TabsTrigger> : null}
            </TabsList>
            <TabsContent value="overview" className="min-h-0 flex-1 overflow-y-auto pt-4">{overview}</TabsContent>
            {hasClients ? (
              <TabsContent value="clients" className="min-h-0 flex-1 overflow-y-auto pt-4">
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
            {hasEnvironment ? (
              <TabsContent value="environment" className="min-h-0 flex-1 overflow-y-auto pt-4">
                <NodeEnvironment node={node} latestVersion={latestVersion} onChanged={onChanged} />
              </TabsContent>
            ) : null}
            {hasEditorList ? (
              <TabsContent value="editor-list" className="min-h-0 flex-1 overflow-y-auto pt-4">
                <NodeEditorInstances nodeId={node.node_id} />
              </TabsContent>
            ) : null}
            {hasShellApproval ? (
              <TabsContent value="shell-approval" className="min-h-0 flex-1 overflow-y-auto pt-4">
                <NodeShellApproval nodeId={node.node_id} />
              </TabsContent>
            ) : null}
            {hasTerminals ? (
              <TabsContent value="terminals" className="min-h-0 flex-1 overflow-y-auto pt-4">
                <NodeTerminals node={node} />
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
