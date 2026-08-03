import { useCallback, useEffect, useMemo, useState } from "react"
import { ArrowLeft, Ban, Copy, KeyRound, Pencil, Play, RefreshCw, Trash2, X } from "lucide-react"
import { IconDeviceDesktop, IconFolder, IconInfoCircle, IconList, IconTerminal2 } from "@tabler/icons-react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from "@/components/ui/resizable"
import { Spinner } from "@/components/ui/spinner"
import { TaskPreviewPanel } from "@/components/console/task/task-preview-panel"
import CreateTaskDialog from "@/components/console/editor/create-task-dialog"
import EditorFileExplorer from "@/components/console/editor/editor-file-explorer"
import { EditorTerminalPanel } from "@/components/console/editor/editor-terminal-panel"
import {
  ARCH_LABEL,
  OS_LABEL,
  ROLE_LABEL,
  STATUS_META,
  machineInfoLine,
  machineSpecs,
  nodeEditorVersions,
  nodeNetwork,
} from "@/pages/manager/platform/nodes/types"
import type { NodeInfo } from "@/api/nodes"
import type { DomainVMPort } from "@/api/Api"
import {
  closeEditorSession,
  disableEditorSessionApiKey,
  getProjectEditorDetail,
  listEditorPorts,
  rotateEditorSessionApiKey,
  switchEditorSessionModel,
  type EditorInstance,
  type EditorSession,
  type ParentKeyItem,
} from "@/api/editorClient"

const STATUS_LABELS: Record<string, string> = {
  provisioning: "准备中",
  pending_first_request: "等待首次请求",
  active: "运行中",
  closed: "已关闭",
  error: "错误",
}

function statusLabel(value: string): string {
  return STATUS_LABELS[value] || value || "未知"
}

function formatTime(value?: string | null): string {
  if (!value) return "尚未使用"
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function mask(value?: string | null): string {
  if (!value) return "未返回"
  if (value.length <= 12) return value
  return `${value.slice(0, 7)}...${value.slice(-4)}`
}

function formatLimit(value: unknown): string {
  if (value === null || value === undefined || value === "") return "未设置"
  const numeric = Number(value)
  return Number.isFinite(numeric) ? numeric.toLocaleString() : String(value)
}

/**
 * 编辑器详情工作区。布局沿用任务详情页那套交互词汇：顶部切换按钮 + 主区上下分栏，
 * 终端作为底部可折叠面板独立于内容区，端口预览作为弹窗。
 *
 * 关键：终端 / 文件 / 端口是**编辑器级**，不随选中任务切换——编辑器绑定的节点上，
 * 所有任务共享同一工作目录（editor_workdir）。浏览器只发 editor_id，后端取编辑器任一
 * 活跃任务的 node_session_id 作节点句柄。只要编辑器有运行中的任务，工作区就可用，
 * 与列表里选中哪个任务无关。任务列表只用于查看/操作各任务的对话状态与 Key。
 */
export default function EditorDetail({
  projectId,
  editor: editorSummary,
  parentKeys,
  models,
  nodes,
  autoOpenTask = false,
  onBack,
  onRemoved,
  onEditConfig,
  onMutated,
}: {
  projectId: string
  editor: EditorInstance
  parentKeys: ParentKeyItem[]
  /** 模型下拉的回退集合（来自网关模型目录）；优先用各任务自带的 models。 */
  models: Array<{ value: string; label?: string }>
  /** 用户被授权的节点，用于展示编辑器绑定节点的系统/CPU/内存/在线状态。 */
  nodes: NodeInfo[]
  /** 进入详情时是否自动弹「创建任务」。 */
  autoOpenTask?: boolean
  onBack: () => void
  onRemoved: () => void
  onEditConfig: () => void
  onMutated: () => void
}) {
  const [detail, setDetail] = useState<EditorInstance | null>(null)
  const [loading, setLoading] = useState(true)
  const [taskOpen, setTaskOpen] = useState(false)
  const [terminalOpen, setTerminalOpen] = useState(false)
  const [previewOpen, setPreviewOpen] = useState(false)
  const [taskManagerOpen, setTaskManagerOpen] = useState(false)
  const [directoryOpen, setDirectoryOpen] = useState(false)
  const [newlyIssuedKey, setNewlyIssuedKey] = useState<{ sessionId: string; key: string } | null>(null)
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null)
  const [ports, setPorts] = useState<DomainVMPort[] | undefined>(undefined)
  const [portsSupported, setPortsSupported] = useState(true)
  const [filesSignal, setFilesSignal] = useState(0)

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      setDetail(await getProjectEditorDetail(projectId, editorSummary.id))
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "加载编辑器详情失败")
    } finally {
      setLoading(false)
    }
  }, [projectId, editorSummary.id])

  useEffect(() => { void reload() }, [reload])

  useEffect(() => {
    if (autoOpenTask) setTaskOpen(true)
  }, [autoOpenTask])

  const selected = detail || editorSummary
  const node = nodes.find((item) => item.node_id === selected.node_id) || null
  const sessions = useMemo(() => (selected.sessions || []) as EditorSession[], [selected.sessions])

  // 默认选中运行中的任务，否则第一个；被选任务消失时回落。
  useEffect(() => {
    setSelectedSessionId((current) => {
      if (current && sessions.some((item) => item.id === current)) return current
      const active = sessions.find((item) => item.status === "active")
      return active?.id || sessions[0]?.id || null
    })
  }, [sessions])

  const loadPorts = useCallback(async () => {
    try {
      const result = await listEditorPorts(selected.id)
      setPortsSupported(Boolean(result.supported))
      setPorts((result.ports || []).map((port) => ({
        port: port.port,
        status: port.status as DomainVMPort["status"],
        preview_url: port.preview_url,
        error_message: port.error_message,
      })))
    } catch {
      setPorts([])
    }
  }, [selected.id])

  useEffect(() => { void loadPorts() }, [loadPorts])

  async function closeSession(session: EditorSession) {
    try {
      await closeEditorSession(selected.id, session.id)
      await reload()
      onMutated()
      toast.success("任务已关闭")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "关闭任务失败")
    }
  }

  async function switchModel(session: EditorSession, nextModel: string) {
    if (!nextModel || nextModel === (session.model || "")) return
    try {
      await switchEditorSessionModel(selected.id, session.id, nextModel)
      await reload()
      toast.success("模型已切换并重启运行时")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "切换模型失败")
    }
  }

  async function copySessionKey(session: EditorSession) {
    const key = newlyIssuedKey && newlyIssuedKey.sessionId === session.id ? newlyIssuedKey.key : null
    if (!key) return toast.info("出于安全原因，密钥只在创建/轮换响应中返回一次")
    await navigator.clipboard.writeText(key)
    toast.success("已复制任务 API Key")
  }

  async function rotateSessionKey(session: EditorSession) {
    if (!window.confirm(`确认轮换任务“${session.id}”的 API Key？旧 Key 立即停用，历史日志保留。`)) return
    try {
      const result = await rotateEditorSessionApiKey(selected.id, session.id)
      setNewlyIssuedKey({ sessionId: session.id, key: result.key })
      await reload()
      toast.success("任务 API Key 已轮换，新 Key 仅本次可见")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "轮换 API Key 失败")
    }
  }

  async function disableSessionKey(session: EditorSession) {
    if (!window.confirm(`确认停用任务“${session.id}”的 API Key？停用后该任务请求将被网关拒绝。`)) return
    try {
      await disableEditorSessionApiKey(selected.id, session.id)
      await reload()
      toast.success("任务 API Key 已停用")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "停用 API Key 失败")
    }
  }

  async function removeEditor() {
    if (!window.confirm(`确认删除编辑器“${selected.name || selected.id}”？`)) return
    try {
      const { deleteProjectEditor } = await import("@/api/editorClient")
      await deleteProjectEditor(projectId, selected.id)
      onRemoved()
      toast.success("编辑器已删除，历史日志保留")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "删除编辑器失败")
    }
  }

  /** 任务管理侧栏列表：与文件侧栏同位置同样式，不含添加任务按钮（顶部已有「创建任务」）。
   *  点击任务项切换左侧会话详情，侧栏保持打开便于继续切换。 */
  function TaskManagerSidebar() {
    return (
      <div className="flex h-full min-h-0 flex-col rounded-lg border">
        <div className="flex items-center justify-between border-b bg-muted/30 px-2 py-1.5">
          <span className="flex items-center gap-1 text-xs font-medium">
            <IconList className="size-3.5" /> 任务管理
            <span className="text-muted-foreground">· {sessions.length}</span>
          </span>
          <Button variant="ghost" size="icon" className="size-7" title="关闭" onClick={() => setTaskManagerOpen(false)}><X className="size-4" /></Button>
        </div>
        <div className="min-h-0 flex-1 overflow-auto p-1">
          {sessions.length === 0 ? (
            <div className="flex h-full flex-col items-center justify-center gap-2 px-3 py-6 text-center text-xs text-muted-foreground">
              <span>还没有任务</span>
              <Button size="sm" onClick={() => setTaskOpen(true)}><Play className="size-4" /> 创建任务</Button>
            </div>
          ) : (
            <ul className="space-y-1">
              {sessions.map((session) => (
                <li
                  key={session.id}
                  onClick={() => setSelectedSessionId(session.id)}
                  className={`cursor-pointer rounded-md border p-2 transition-colors ${session.id === selectedSessionId ? "border-primary bg-primary/5" : "border-transparent hover:bg-muted/50"}`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-[11px]">{session.id}</span>
                    <Badge variant={session.status === "active" ? "default" : "outline"} className="shrink-0 text-[10px]">{statusLabel(session.status)}</Badge>
                  </div>
                  <div className="mt-1 truncate text-[11px] text-muted-foreground">
                    {session.status === "active" || session.status === "pending_first_request" ? (
                      <select
                        className="h-6 max-w-full rounded border bg-background px-1 text-[11px]"
                        value={session.model || ""}
                        title="切换模型（重启运行时）"
                        onClick={(event) => event.stopPropagation()}
                        onChange={(event) => { event.stopPropagation(); void switchModel(session, event.target.value) }}
                      >
                        <option value="">默认模型</option>
                        {(session.models?.length ? session.models : models.map((item) => item.value)).map((modelId) => (
                          <option key={modelId} value={modelId}>{modelId}</option>
                        ))}
                      </select>
                    ) : (
                      <span>模型：{session.model || "默认"}</span>
                    )}
                  </div>
                  <div className="mt-1 truncate text-[11px] text-muted-foreground">最近请求：{formatTime(session.last_request_at)}</div>
                  <div className="mt-1.5 flex items-center gap-1 text-[11px] text-muted-foreground" onClick={(event) => event.stopPropagation()}>
                    <KeyRound className="size-3 shrink-0" />
                    <span className="truncate">{newlyIssuedKey?.sessionId === session.id ? "新 Key 可复制" : (session.api_key_copy?.key_masked || (session.api_key_id ? "已绑定" : "旧任务 Key"))}</span>
                    <Button variant="ghost" size="icon" className="size-5 shrink-0" title="复制任务 API Key" onClick={() => void copySessionKey(session)}><Copy className="size-3" /></Button>
                    <Button variant="ghost" size="icon" className="size-5 shrink-0" title="轮换任务 API Key" onClick={() => void rotateSessionKey(session)}><KeyRound className="size-3" /></Button>
                    <Button variant="ghost" size="icon" className="size-5 shrink-0" title="停用任务 API Key" disabled={session.api_key_copy?.disabled} onClick={() => void disableSessionKey(session)}><Ban className="size-3 text-destructive" /></Button>
                    {session.status !== "closed" && <Button variant="ghost" size="icon" className="size-5 shrink-0" title="关闭任务" onClick={() => void closeSession(session)}><X className="size-3" /></Button>}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    )
  }

  function SessionWorkspace({ session, editor }: { session: EditorSession | null; editor: EditorInstance }) {
    if (!session) return null

    const usageLimit = session.api_key_copy?.usage_limit || {}
    const maxRequests = usageLimit.max_requests
    const maxTotalTokens = usageLimit.max_total_tokens
    const expiresAt = session.api_key_copy?.expires_at
    const runtimeReady = Boolean(session.node_session_id) && session.status !== "closed" && session.status !== "error"

    return (
      <Card className="flex h-full min-h-0 flex-col overflow-hidden">
        <CardHeader className="shrink-0">
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle className="text-base">任务详情</CardTitle>
            <Badge variant={session.status === "active" ? "default" : "outline"}>{statusLabel(session.status)}</Badge>
            {runtimeReady && <span className="text-xs text-muted-foreground">运行时已绑定</span>}
          </div>
          <p className="text-sm text-muted-foreground">
            {editor.name || editor.id} · {editor.provider} · 任务 {session.id}
          </p>
        </CardHeader>
        <CardContent className="min-h-0 flex-1 overflow-auto">
          <div className="grid content-start gap-x-8 gap-y-4 text-sm sm:grid-cols-2">
            <Row label="任务 ID" value={session.id} mono />
            <Row label="任务状态" value={statusLabel(session.status)} />
            <Row label="Provider Thread" value={mask(session.provider_thread_id)} mono />
            <Row label="当前模型" value={session.model || "默认模型"} />
            <Row label="可用模型" value={session.models?.length ? session.models.join("、") : "未返回"} />
            <Row label="最近请求" value={formatTime(session.last_request_at)} />
            <Row label="创建时间" value={formatTime(session.created_at)} />
            <Row label="节点运行时" value={mask(session.node_session_id)} mono />
            <Row label="API Key" value={session.api_key_copy?.key_masked || (session.api_key_id ? "已绑定" : "旧任务 Key")} />
            <Row label="API Key 最大请求数" value={formatLimit(maxRequests)} />
            <Row label="API Key 最大总 Token" value={formatLimit(maxTotalTokens)} />
            <Row label="API Key 过期时间" value={expiresAt ? formatTime(new Date(expiresAt * 1000).toISOString()) : "未设置"} />
            <Row label="编辑器工作目录" value={editor.workdir || `editors/${editor.id}`} mono />
          </div>
          <div className="mt-6 rounded-lg border border-dashed bg-muted/20 p-4 text-sm text-muted-foreground">
            <div className="font-medium text-foreground">任务运行区</div>
            <p className="mt-1">
              该任务属于编辑器会话运行时。消息流使用编辑器会话协议，文件、终端和端口预览通过上方编辑器级工作区操作；切换「任务管理」可以选择其他任务。
            </p>
            {!runtimeReady && <p className="mt-2 text-destructive">当前任务运行时不可用，请在任务管理中检查任务状态或重新创建任务。</p>}
          </div>
        </CardContent>
      </Card>
    )
  }

  if (loading && !detail) {
    return <div className="flex justify-center py-16"><Spinner /></div>
  }

  const previewPortCount = (ports ?? []).length

  return (
    <div className="flex h-full min-h-0 flex-col gap-2">
      {/* 头部：编辑器身份 + 终端/预览切换 + 编辑器操作 */}
      <div className="shrink-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <Button variant="ghost" size="sm" onClick={onBack}><ArrowLeft className="size-4" />返回列表</Button>
            <h2 className="truncate font-medium">{selected.name || selected.id}</h2>
            <Badge variant="secondary">{selected.provider}</Badge>
            <span className="truncate text-xs text-muted-foreground">
              {selected.branch ? `分支 ${selected.branch}` : "默认分支"} · {selected.workdir || `editors/${selected.id}`}
            </span>
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            <Button size="sm" onClick={() => setTaskOpen(true)}><Play className="size-4" /> 创建任务</Button>
            <Button
              variant="ghost"
              size="sm"
              className={terminalOpen ? "bg-accent text-primary" : ""}
              onClick={() => setTerminalOpen((prev) => !prev)}
              title="在编辑器工作目录打开终端"
            >
              <IconTerminal2 className="size-3.5" /> 终端
            </Button>
            <Button
              variant="ghost"
              size="sm"
              className={previewOpen ? "bg-accent text-primary" : ""}
              onClick={() => setPreviewOpen((prev) => !prev)}
              title="端口预览"
            >
              <IconDeviceDesktop className="size-3.5" /> 预览{previewPortCount > 0 ? ` (${previewPortCount})` : ""}
            </Button>
            <Button variant="ghost" size="sm" className={taskManagerOpen ? "bg-accent text-primary" : ""} onClick={() => { setTaskManagerOpen((value) => !value); setDirectoryOpen(false) }} title="任务管理">
              <IconList className="size-3.5" /> 任务管理{sessions.length > 0 ? ` (${sessions.length})` : ""}
            </Button>
            <Button variant="ghost" size="sm" className={directoryOpen ? "bg-accent text-primary" : ""} onClick={() => { setDirectoryOpen((value) => !value); setTaskManagerOpen(false) }} title="编辑器目录">
              <IconFolder className="size-3.5" /> 目录
            </Button>
            <NodeInfoPopover node={node} selected={selected} />
            <Button variant="ghost" size="sm" onClick={onEditConfig} title="编辑配置"><Pencil className="size-3.5" /> 编辑</Button>
            <Button variant="ghost" size="sm" onClick={() => void removeEditor()} title="删除编辑器"><Trash2 className="size-3.5 text-destructive" /> 删除</Button>
            <Button variant="ghost" size="sm" onClick={() => void reload()} title="刷新"><RefreshCw className="size-3.5" /> 刷新</Button>
          </div>
        </div>
      </div>

      {/* 主区：左侧始终是会话详情/对话（或空状态），右侧是任务管理或目录侧栏（互斥），
          底部是终端面板。点任务管理/目录只切右侧栏，不替换会话详情。 */}
      <div className="min-h-0 flex-1">
        <ResizablePanelGroup orientation="vertical" className="h-full min-h-0">
          <ResizablePanel defaultSize={terminalOpen ? 65 : 100} minSize={30} className="min-h-0">
            <ResizablePanelGroup orientation="horizontal" className="h-full min-h-0">
              <ResizablePanel defaultSize={taskManagerOpen || directoryOpen ? 60 : 100} minSize={30} className="min-h-0">
                {selectedSessionId ? (
                  <SessionWorkspace session={sessions.find((item) => item.id === selectedSessionId) || null} editor={selected} />
                ) : (
                  <Card className="flex h-full min-h-0 items-center justify-center">
                    <CardContent className="flex flex-col items-center gap-3 text-center">
                      <p className="text-sm text-muted-foreground">还没有任务</p>
                      <Button onClick={() => setTaskOpen(true)}><Play className="size-4" /> 创建任务</Button>
                    </CardContent>
                  </Card>
                )}
              </ResizablePanel>
              {(taskManagerOpen || directoryOpen) && (
                <>
                  <ResizableHandle withHandle className="mx-1 shrink-0 bg-transparent after:hidden" />
                  <ResizablePanel defaultSize={40} minSize={20} className="min-h-0">
                    {taskManagerOpen ? (
                      <TaskManagerSidebar />
                    ) : (
                      <EditorFileExplorer editorId={selected.id} disabled={false} refreshSignal={filesSignal} onClosePanel={() => setDirectoryOpen(false)} />
                    )}
                  </ResizablePanel>
                </>
              )}
            </ResizablePanelGroup>
          </ResizablePanel>
          {terminalOpen && (
            <>
              <ResizableHandle withHandle className="my-1 shrink-0 bg-transparent after:hidden" />
              <ResizablePanel defaultSize={35} minSize={15} className="min-h-0">
                <EditorTerminalPanel editorId={selected.id} onClosePanel={() => setTerminalOpen(false)} />
              </ResizablePanel>
            </>
          )}
        </ResizablePanelGroup>
      </div>

      {/* 端口预览弹窗：复用任务详情的 TaskPreviewPanel（编辑器级） */}
      <Dialog open={previewOpen} onOpenChange={setPreviewOpen}>
        <DialogContent>
          <DialogHeader className="flex-row items-center justify-start gap-2 pr-8">
            <DialogTitle>端口预览</DialogTitle>
            {!portsSupported && (
              <span className="text-xs text-muted-foreground">当前节点未提供端口能力</span>
            )}
          </DialogHeader>
          <TaskPreviewPanel
            ports={ports}
            onRefresh={() => void loadPorts()}
            disabled={false}
            embedded
          />
        </DialogContent>
      </Dialog>

      <CreateTaskDialog
        open={taskOpen}
        onOpenChange={setTaskOpen}
        projectId={projectId}
        editor={selected}
        parentKeys={parentKeys}
        onCreated={() => { void reload(); onMutated(); setFilesSignal((key) => key + 1) }}
      />
    </div>
  )
}

/** 节点信息浮动 Popover：内容对齐管理后台节点详情弹框。 */
function NodeInfoPopover({ node, selected }: { node: NodeInfo | null; selected: EditorInstance }) {
  const [open, setOpen] = useState(false)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className={open ? "bg-accent text-primary" : ""} title="节点信息">
          <IconInfoCircle className="size-3.5" /> 节点信息
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-96 p-3">
        {node ? <NodeInfoBody node={node} /> : (
          <div className="text-sm text-muted-foreground">{selected.node_id ? "节点未授权或已离线" : "未指定节点，由调度自动挑选"}</div>
        )}
      </PopoverContent>
    </Popover>
  )
}

function NodeInfoBody({ node }: { node: NodeInfo }) {
  const caps = node.capabilities || {}
  const status = STATUS_META[node.status] || STATUS_META.unknown
  const infoLine = machineInfoLine(caps) || "尚未上报"
  const specs = machineSpecs(caps).filter((s) => s.label !== "客户端版本")
  const network = nodeNetwork(caps)
  const editors = nodeEditorVersions(caps)
  const clientVersion = (caps.client_version || "").trim()
  const docker = caps.docker
  return (
    <div className="flex flex-col gap-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{node.node_name || node.node_id}</span>
        <Badge variant="outline">{ROLE_LABEL[node.node_role] || node.node_role}</Badge>
        {node.status === "approved" ? (
          <Badge variant="outline" className={node.connected ? "text-green-600 dark:text-green-400" : ""}>{node.connected ? "在线" : "离线"}</Badge>
        ) : (
          <Badge variant="outline" className={status.className}>{status.label}</Badge>
        )}
      </div>
      <div className="grid gap-2">
        <Row label="节点 ID" value={node.node_id} mono />
        <Row label="机器信息" value={infoLine} />
        {specs.map((spec) => <Row key={spec.label} label={spec.label} value={spec.value} />)}
        <Row label="系统" value={[OS_LABEL[caps.os || ""] || caps.os, ARCH_LABEL[caps.arch || ""] || caps.arch].filter(Boolean).join(" / ") || "尚未上报"} />
        <Row label="运行中会话" value={`${node.active_sessions ?? 0} 个`} />
        <Row label="编辑器占用" value={`${node.editor_occupancy ?? 0} 个`} />
        <Row label="最近心跳" value={node.last_heartbeat_at || "尚未上报"} />
        {network.map((row) => <Row key={row.label} label={row.label} value={row.value} mono />)}
        {docker ? <Row label="Docker" value={docker === "true" ? "支持" : "不支持"} /> : null}
        {clientVersion ? <Row label="客户端版本" value={`v${clientVersion.replace(/^v/i, "")}`} mono /> : null}
      </div>
      {editors.length > 0 && (
        <div className="flex flex-col gap-1.5">
          <span className="text-xs text-muted-foreground">编辑器</span>
          <div className="overflow-hidden rounded border">
            <table className="w-full text-xs">
              <thead className="bg-muted/40 text-muted-foreground">
                <tr>
                  <th className="px-2 py-1 text-left font-medium">编辑器</th>
                  <th className="px-2 py-1 text-left font-medium">当前版本</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {editors.map((e) => (
                  <tr key={e.editor}>
                    <td className="px-2 py-1">{e.label}</td>
                    <td className="px-2 py-1 text-muted-foreground">
                      {e.installed ? (e.version ? `v${e.version.replace(/^v/i, "")}` : "已安装 · 版本未知") : "未安装"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  )
}

function Row({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="flex items-start justify-between gap-3">
      <span className="shrink-0 text-muted-foreground">{label}</span>
      <span className={`min-w-0 truncate text-right font-medium ${mono ? "font-mono text-xs" : ""}`} title={value}>{value}</span>
    </div>
  )
}
