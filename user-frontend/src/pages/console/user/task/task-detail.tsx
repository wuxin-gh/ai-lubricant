import { useCallback, useEffect, useMemo, useState } from "react"
import { useNavigate, useParams } from "react-router-dom"
import { ArrowLeft, Ban, FileText, Folder, KeyRound, RefreshCw, RotateCw, Square, Terminal, Trash2 } from "lucide-react"
import { IconDeviceDesktop, IconInfoCircle } from "@tabler/icons-react"
import { toast } from "sonner"

import type { DomainVMPort } from "@/api/Api"
import {
  cancelUserTask,
  deleteUserTask,
  disableUserTaskKey,
  getUserTask,
  getUserTaskLog,
  getUserTaskStats,
  listUserTaskLogs,
  listUserTaskPorts,
  restartUserTask,
  rotateUserTaskKey,
  startUserTask,
  stopUserTask,
  switchUserTaskModel,
  updateUserTask,
  type UserTaskDetail,
  type UserTaskLog,
  type UserTaskStats,
} from "@/api/userTaskClient"
import { editorNodeHealth, type EditorNodeHealth, type NodeInfo } from "@/api/nodes"
import { listChatModels, type AvailableModel } from "@/api/agentClient"
import { editorModeOptions, nodeModeOptions } from "@/api/editorClient"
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
import { useBreadcrumbTask } from "@/components/console/breadcrumb-task-context"
import { useCommonData } from "@/components/console/data-provider"
import type { EditorSessionSubAgent } from "@/components/console/editor/editor-session-stream-client"
import { TaskPreviewPanel } from "@/components/console/task/task-preview-panel"
import TaskFileExplorer from "@/components/console/task/task-workspace-file-explorer"
import TaskWorkspaceChat from "@/components/console/task/task-workspace-chat"
import { TaskWorkspaceTerminalPanel } from "@/components/console/task/task-workspace-terminal-panel"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover"
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from "@/components/ui/resizable"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Spinner } from "@/components/ui/spinner"
import { cn } from "@/lib/utils"
import { getTaskDisplayName } from "@/utils/common"

const STATUS_LABELS: Record<string, string> = {
  pending: "等待中",
  processing: "运行中",
  finished: "已完成",
  error: "错误",
}

function statusLabel(value: string): string {
  return STATUS_LABELS[value] || value || "未知"
}

/**
 * 任务状态的展示文案。
 *
 * 不能只做 status 的字典映射：`pending` 同时覆盖了三种完全不同的处境——还没派发到
 * 节点、节点正在准备环境、环境已就绪在等用户输入。三者都显示「等待中」，用户没法
 * 知道该等还是该动手。所以这里结合运行时句柄与节点上报的准备阶段把它拆开。
 */
function taskStateLabel(task: UserTaskDetail): string {
  if (task.workspace_state === "dispatch_failed") return "派发失败"
  const stage = task.runtime_stage
  if (stage?.ok === false) return `未启动 · ${stage.label || "准备失败"}`
  if (stage?.preparing) {
    const step = stage.index && stage.total ? `${stage.index}/${stage.total}` : ""
    return `准备环境${step ? ` · ${step}` : ""} · ${stage.label || ""}`.replace(/ · $/, "")
  }
  if (task.status === "pending") {
    // 有运行时句柄 = 环境已经起来了，只是还没有人说话。
    return task.node_session_id ? "就绪 · 等待输入" : "等待派发"
  }
  return statusLabel(task.status)
}

function formatTime(value?: string | number | null): string {
  if (!value) return "尚未使用"
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value)
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString()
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
 * 任务详情工作区。排版与交互对齐编辑器会话详情页：顶部一排身份徽章 + 工具按钮
 * （终端 / 预览 / 目录 / 日志 / 任务信息 / 节点信息 / Key / 运行时操作 / 刷新），
 * 主区是可拖拽的对话 + 底部终端分栏，目录与信息走 Popover、预览与日志走 Dialog。
 *
 * 数据全部走任务侧端点（/api/v1/users/tasks/{id}/...）：浏览器只发 task_id，
 * 工作目录与运行时句柄由服务端解析。
 */
export default function TaskDetailPage() {
  const { taskId = "" } = useParams<{ taskId: string }>()
  const navigate = useNavigate()
  const { nodes, reloadNodes } = useCommonData()
  const setTaskName = useBreadcrumbTask()?.setTaskName

  const [task, setTask] = useState<UserTaskDetail | null>(null)
  const [stats, setStats] = useState<UserTaskStats | null>(null)
  const [keyModels, setKeyModels] = useState<AvailableModel[]>([])
  // The chat view now owns the merged (replay + live) sub-agent list and drives
  // the side rail + dialog itself; the page only needs the id it wants opened.
  // We still receive the list via onSubAgents but don't render it here.
  const [, setSubAgents] = useState<EditorSessionSubAgent[]>([])
  const [activeSubAgentId, setActiveSubAgentId] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [notFound, setNotFound] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [terminalOpen, setTerminalOpen] = useState(false)
  const [previewOpen, setPreviewOpen] = useState(false)
  const [directoryOpen, setDirectoryOpen] = useState(false)
  const [logsOpen, setLogsOpen] = useState(false)
  const [ports, setPorts] = useState<DomainVMPort[] | undefined>(undefined)
  const [portsSupported, setPortsSupported] = useState(true)
  const [filesSignal, setFilesSignal] = useState(0)
  const [keyPending, setKeyPending] = useState(false)
  const [runtimePending, setRuntimePending] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [deleting, setDeleting] = useState(false)
  // 上下文窗口用量由 chat 的事件流上抛，驱动输入框旁的进度圈。
  const [contextUsage, setContextUsage] = useState<{ size: number | null; used: number | null }>({ size: null, used: null })

  const loadDetail = useCallback(async () => {
    const next = await getUserTask(taskId)
    setTask(next)
    return next
  }, [taskId])

  const loadStats = useCallback(async () => {
    try {
      setStats(await getUserTaskStats(taskId))
    } catch {
      // 统计缺失不该拦住详情页。
    }
  }, [taskId])

  const loadPorts = useCallback(async () => {
    try {
      const result = await listUserTaskPorts(taskId)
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
  }, [taskId])

  const reload = useCallback(async () => {
    if (!taskId) return
    setLoading(true)
    try {
      await Promise.all([loadDetail(), loadStats(), loadPorts()])
      setNotFound(false)
    } catch (error) {
      setNotFound(true)
      toast.error(error instanceof Error ? error.message : "加载任务详情失败")
    } finally {
      setLoading(false)
    }
  }, [loadDetail, loadPorts, loadStats, taskId])

  useEffect(() => { void reload() }, [reload])

  // 环境准备期轮询详情，让步骤能自己往前走。
  //
  // 这段时间拿不到事件流：SSE 只在任务可交互（有运行时且状态可收消息）时才开，
  // 而准备期恰好两个条件都不满足。没有轮询的话，页面会停在第一条上报的步骤上
  // 一动不动，直到用户手动刷新——那正是「什么都看不到」的老毛病。
  // 准备结束（就绪或某步失败）即停，不留常驻定时器。
  useEffect(() => {
    if (!task?.runtime_stage?.preparing) return
    const timer = setInterval(() => { void loadDetail().catch(() => undefined) }, 2000)
    return () => clearInterval(timer)
  }, [loadDetail, task?.runtime_stage?.preparing])

  // 任务详情模型列表按其父 API Key 的白/黑名单拉取；任务快照只作断网回退。
  useEffect(() => {
    const apiKeyId = Number(task?.parent_api_key_id)
    if (!apiKeyId) { setKeyModels([]); return }
    let active = true
    listChatModels(apiKeyId)
      .then((rows) => { if (active) setKeyModels(rows) })
      .catch(() => { if (active) setKeyModels([]) })
    return () => { active = false }
  }, [task?.parent_api_key_id])

  useEffect(() => {
    if (!task || !setTaskName) return
    setTaskName(getTaskDisplayName(task))
    return () => setTaskName(null)
  }, [setTaskName, task])

  async function refreshAll() {
    if (refreshing) return
    setRefreshing(true)
    try {
      await Promise.all([loadDetail(), loadStats(), loadPorts(), reloadNodes()])
      setFilesSignal((value) => value + 1)
      toast.success("刷新成功")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "刷新失败")
    } finally {
      setRefreshing(false)
    }
  }

  async function runtimeAction(action: () => Promise<unknown>, success: string) {
    if (runtimePending) return
    setRuntimePending(true)
    try {
      await action()
      await loadDetail()
      toast.success(success)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "操作失败")
    } finally {
      setRuntimePending(false)
    }
  }

  async function startRuntime() {
    if (runtimePending) return
    setRuntimePending(true)
    try {
      await startUserTask(taskId)
      await loadDetail()
      toast.success("任务运行时已启动")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "启动任务运行时失败")
      throw error
    } finally {
      setRuntimePending(false)
    }
  }

  async function keyAction(action: () => Promise<unknown>, success: string) {
    setKeyPending(true)
    try {
      await action()
      await loadDetail()
      toast.success(success)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "操作失败")
    } finally {
      setKeyPending(false)
    }
  }

  async function confirmDelete() {
    setDeleting(true)
    try {
      await deleteUserTask(taskId)
      toast.success("任务已删除，请求日志按审计要求保留")
      navigate("/console/tasks")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "删除任务失败")
    } finally {
      setDeleting(false)
      setDeleteOpen(false)
    }
  }

  async function switchModel(nextModel: string) {
    if (!task || !nextModel || nextModel === (task.model_id || task.models?.[0] || "")) return
    try {
      await switchUserTaskModel(taskId, nextModel)
      await loadDetail()
      toast.success("模型已切换，下一轮消息生效")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "切换模型失败")
    }
  }

  async function switchMode(nextMode: string) {
    if (!task || nextMode === (task.mode || "")) return
    try {
      await updateUserTask(taskId, { mode: nextMode })
      await loadDetail()
      toast.success("模式已切换，下一轮消息生效")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "切换模式失败")
    }
  }

  async function switchReasoningEffort(reasoningEffort: "" | "low" | "medium" | "high" | "xhigh") {
    if (!task || reasoningEffort === (task.reasoning_effort || "")) return
    try {
      await updateUserTask(taskId, { reasoning_effort: reasoningEffort })
      await loadDetail()
      toast.success("思考等级已切换，下一轮消息生效")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "切换思考等级失败")
    }
  }

  const nodeHealth = useMemo(() => editorNodeHealth(task?.node_id, nodes), [nodes, task?.node_id])

  if (loading && !task) return <div className="flex h-full items-center justify-center"><Spinner /></div>
  if (notFound || !task) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <Card>
          <CardContent className="flex flex-col items-center gap-3 py-10 text-center">
            <p className="text-sm text-muted-foreground">任务不存在或已删除</p>
            <Button variant="outline" size="sm" onClick={() => navigate("/console/tasks")}><ArrowLeft className="size-4" />返回任务列表</Button>
          </CardContent>
        </Card>
      </div>
    )
  }

  const node = nodes.find((item) => item.node_id === task.node_id) || null
  const previewPortCount = (ports ?? []).length
  const modeLabel = task.mode_label || task.mode || "默认模式"
  // 终端 / 预览 / 目录 / Key 轮换都需要活跃运行时（node_session_id）。
  // 任务状态不是充分条件：存储态任务（没选节点或节点服务没起导致没派发）
  // 即便 status==pending 也没有 node_session_id，这些操作会 409。
  // 模型切换不在此列——switch_task_model 只改快照，不需要运行时。
  const hasRuntime = Boolean(task.node_session_id)
  const dispatchFailed = task.workspace_state === "dispatch_failed"
  // 派发失败分两种：可重试（离线/控制面不可达，任务仍 pending）与终态（节点被删/拒绝，status=error）。
  // 只有可重试的才给重试按钮；终态只展示原因，不让用户空点。
  const canStartRuntime = !hasRuntime && (task.status === "pending" || task.status === "processing") && Boolean(task.node_id)
  // 这段文案会出现在一堆禁用按钮的 tooltip 里，用户看到的应该是「为什么不能点」
  // 而不是内部术语（运行时/派发）。原因优先用服务端翻译好的 dispatch_error。
  const runtimeReason = !hasRuntime
    ? (!task.node_id
        ? "任务还没有执行节点，请联系管理员分配"
        : task.dispatch_error
          ? `任务没能运行起来：${task.dispatch_error}${canStartRuntime ? "" : "（当前无法自动重试）"}`
          : "任务还没开始运行，可点击「开始运行」")
    : ""
  const startButtonLabel = task.dispatch_error ? "重新运行" : "开始运行"
  const keyDisabled = Boolean(task.api_key?.disabled)
  const keyLocked = keyDisabled || !hasRuntime
  const statusVariant = task.status === "processing" ? "default" : task.status === "error" ? "destructive" : "outline"
  const totalTokens = Number(stats?.total_tokens || 0)
  const currentModel = task.model_id || task.models?.[0] || ""
  const keyModelIds = keyModels.map((item) => item.id)
  const modelOptions = keyModelIds.length ? keyModelIds : (task.models?.length ? task.models : (currentModel ? [currentModel] : []))
  const currentModelMaxTokens = Number(keyModels.find((item) => item.id === currentModel)?.max_context_tokens) || undefined
  const modeOptions = nodeModeOptions(node, task.provider) || editorModeOptions(task.provider)

  return (
    <div className="flex h-full min-h-0 flex-col gap-1.5 overflow-hidden p-2 md:p-3">
      <div className="shrink-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <Button variant="ghost" size="sm" onClick={() => navigate("/console/tasks")}><ArrowLeft className="size-4" />返回列表</Button>
            <h2 className="truncate font-medium" title={task.id}>{getTaskDisplayName(task)}</h2>
            <Badge variant="secondary">{task.provider}</Badge>
            <Badge variant={dispatchFailed || task.runtime_stage?.ok === false ? "destructive" : statusVariant}>任务：{taskStateLabel(task)}</Badge>
            {/* 绑定节点的实时健康：节点被删/吊销/掉线时任务跑不起来，这里直接标异常。 */}
            <Badge
              variant={nodeHealth.abnormal ? "destructive" : "outline"}
              className={nodeHealth.state === "ok" ? "text-green-600 dark:text-green-400" : undefined}
              title={nodeHealth.abnormal ? `绑定节点 ${task.node_id}：${nodeHealth.reason}` : undefined}
            >
              节点：{nodeHealth.label}
            </Badge>
            {/* 模型 / 模式切换在输入框区域（见 TaskWorkspaceChat），这里不重复。 */}
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            <Button
              variant="ghost"
              size="sm"
              className={terminalOpen ? "bg-accent text-primary" : ""}
              disabled={!hasRuntime}
              onClick={() => setTerminalOpen((prev) => !prev)}
              title={hasRuntime ? "在任务工作目录打开终端" : runtimeReason}
            >
              <Terminal className="size-3.5" /> 终端
            </Button>
            <Button
              variant="ghost"
              size="sm"
              className={previewOpen ? "bg-accent text-primary" : ""}
              disabled={!hasRuntime}
              onClick={() => setPreviewOpen((prev) => !prev)}
              title={hasRuntime ? "端口预览" : runtimeReason}
            >
              <IconDeviceDesktop className="size-3.5" /> 预览{previewPortCount > 0 ? ` (${previewPortCount})` : ""}
            </Button>
            <Popover open={directoryOpen && hasRuntime} onOpenChange={setDirectoryOpen}>
              <PopoverTrigger asChild>
                <Button variant="ghost" size="sm" className={directoryOpen ? "bg-accent text-primary" : ""} disabled={!hasRuntime} title={hasRuntime ? "任务工作目录" : runtimeReason}>
                  <Folder className="size-3.5" /> 目录
                </Button>
              </PopoverTrigger>
              <PopoverContent align="end" className="w-[min(28rem,calc(100vw-2rem))] p-0">
                <div className="h-[min(32rem,var(--radix-popover-content-available-height))]">
                  <TaskFileExplorer taskId={taskId} disabled={false} refreshSignal={filesSignal} onClosePanel={() => setDirectoryOpen(false)} />
                </div>
              </PopoverContent>
            </Popover>
            <Button variant="ghost" size="sm" className={logsOpen ? "bg-accent text-primary" : ""} onClick={() => setLogsOpen(true)} title="网关请求日志">
              <FileText className="size-3.5" /> 请求日志
            </Button>
            <TaskInfoPopover task={task} stats={stats} nodeHealth={nodeHealth} />
            <Button variant="ghost" size="sm" disabled={keyPending || keyLocked} onClick={() => void keyAction(() => rotateUserTaskKey(taskId), "任务 API Key 已轮换并下发运行时")} title={keyDisabled ? "API Key 已停用" : !hasRuntime ? runtimeReason : "轮换任务 API Key"}>
              <KeyRound className="size-3.5" /> 轮换 Key
            </Button>
            <Button variant="ghost" size="sm" disabled={keyPending} onClick={() => void keyAction(() => disableUserTaskKey(taskId), "任务 API Key 已停用")} title={keyDisabled ? "API Key 已停用" : "停用任务 API Key"}>
              <Ban className="size-3.5 text-destructive" /> 停用 Key
            </Button>
            <NodeInfoPopover node={node} task={task} health={nodeHealth} />
            {hasRuntime ? (
              <Button variant="ghost" size="sm" disabled={runtimePending} onClick={() => void runtimeAction(() => restartUserTask(taskId), "任务运行时已重启")} title="重启任务运行时（清空进程内上下文）">
                <RotateCw className="size-3.5" /> 重启
              </Button>
            ) : (
              <Button variant="ghost" size="sm" disabled={runtimePending || !canStartRuntime} onClick={() => void startRuntime().catch(() => undefined)} title={canStartRuntime ? (dispatchFailed ? "重新运行这个任务" : "开始运行这个任务") : runtimeReason || "当前任务无法运行"}>
                <RotateCw className="size-3.5" /> {startButtonLabel}
              </Button>
            )}
            <Button variant="ghost" size="sm" disabled={runtimePending || !hasRuntime} onClick={() => void runtimeAction(() => stopUserTask(taskId), "任务已停止，详情与历史仍可查看")} title={hasRuntime ? "停止任务运行时" : runtimeReason}>
              <Square className="size-3.5" /> 停止
            </Button>
            <Button variant="ghost" size="sm" disabled={runtimePending || !hasRuntime} onClick={() => void runtimeAction(() => cancelUserTask(taskId), "已请求取消当前轮次")} title={hasRuntime ? "中断当前轮次，任务保持运行" : runtimeReason}>
              <Ban className="size-3.5" /> 取消轮次
            </Button>
            <Button variant="ghost" size="sm" onClick={() => setDeleteOpen(true)} title="删除任务"><Trash2 className="size-3.5 text-destructive" /> 删除</Button>
            <Button variant="ghost" size="sm" disabled={refreshing} onClick={() => void refreshAll()} title="刷新">
              <RefreshCw className={`size-3.5 ${refreshing ? "animate-spin" : ""}`} /> 刷新
            </Button>
          </div>
        </div>
      </div>

      <div className="relative min-h-0 flex-1">
        <ResizablePanelGroup orientation="vertical" className="h-full min-h-0">
          <ResizablePanel defaultSize={terminalOpen ? 65 : 100} minSize={30} className="relative min-h-0">
            <div className="flex h-full min-h-0 gap-3">
              <div className="flex min-h-0 min-w-0 flex-1 flex-col rounded-lg border">
                <TaskWorkspaceChat
                  taskId={taskId}
                  status={task.status}
                  nodeSessionId={task.node_session_id}
                  nodeId={task.node_id}
                  dispatchError={task.dispatch_error || null}
                  runtimeStage={task.runtime_stage || null}
                  active
                  onStartRuntime={startRuntime}
                  onSubAgents={setSubAgents}
                  activeSubAgentId={activeSubAgentId}
                  onSelectSubAgent={setActiveSubAgentId}
                  modelLabel={{ model: currentModel || "默认模型", mode: modeOptions.find((option) => option.value === (task.mode || ""))?.label || modeLabel }}
                  models={modelOptions}
                  onSwitchModel={switchModel}
                  modeOptions={modeOptions}
                  onSwitchMode={switchMode}
                  reasoningEffort={task.reasoning_effort || ""}
                  onSwitchReasoningEffort={switchReasoningEffort}
                  contextUsage={contextUsage}
                  onContextUsage={setContextUsage}
                  totalTokens={totalTokens}
                  modelMaxTokens={currentModelMaxTokens}
                  onRestartRuntime={() => runtimeAction(() => restartUserTask(taskId), "任务运行时已重启")}
                  onSessionTerminal={() => { void loadDetail() }}
                />
              </div>
            </div>
          </ResizablePanel>
          {terminalOpen && (
            <>
              <ResizableHandle withHandle className="my-1 shrink-0 bg-transparent after:hidden" />
              <ResizablePanel defaultSize={35} minSize={15} className="min-h-0">
                <TaskWorkspaceTerminalPanel taskId={taskId} onClosePanel={() => setTerminalOpen(false)} />
              </ResizablePanel>
            </>
          )}
        </ResizablePanelGroup>
      </div>

      <Dialog open={previewOpen} onOpenChange={setPreviewOpen}>
        <DialogContent>
          <DialogHeader className="flex-row items-center justify-start gap-2 pr-8">
            <DialogTitle>端口预览</DialogTitle>
            {!portsSupported && <span className="text-xs text-muted-foreground">当前节点未提供端口能力</span>}
          </DialogHeader>
          <TaskPreviewPanel ports={ports} onRefresh={() => void loadPorts()} disabled={false} embedded />
        </DialogContent>
      </Dialog>

      <RequestLogsDialog taskId={taskId} open={logsOpen} onOpenChange={setLogsOpen} />

      <AlertDialog open={deleteOpen} onOpenChange={(open) => { if (!open && !deleting) setDeleteOpen(false) }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除任务「{getTaskDisplayName(task)}」？</AlertDialogTitle>
            <AlertDialogDescription>
              将终止任务运行时并永久删除任务数据，请求日志按审计口径保留。此操作不可恢复。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>取消</AlertDialogCancel>
            <AlertDialogAction variant="destructive" disabled={deleting} onClick={(event) => { event.preventDefault(); void confirmDelete() }}>
              {deleting && <Spinner className="mr-2 size-4" />}删除任务
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

/** 网关请求日志：左列表右详情，替代原来的 logs tab。 */
function RequestLogsDialog({ taskId, open, onOpenChange }: { taskId: string; open: boolean; onOpenChange: (open: boolean) => void }) {
  const [logs, setLogs] = useState<UserTaskLog[]>([])
  const [selected, setSelected] = useState<UserTaskLog | null>(null)
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!open) return
    let active = true
    setLoading(true)
    void listUserTaskLogs(taskId)
      .then((page) => { if (active) setLogs(page.rows || page.logs || []) })
      .catch((error: unknown) => toast.error(error instanceof Error ? error.message : "加载请求日志失败"))
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [open, taskId])

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-4xl">
        <DialogHeader><DialogTitle>网关请求日志</DialogTitle></DialogHeader>
        <div className="grid gap-3 md:grid-cols-2">
          <ScrollArea className="h-[55vh] rounded-md border p-1">
            {loading ? (
              <div className="flex h-40 items-center justify-center"><Spinner /></div>
            ) : logs.length === 0 ? (
              <div className="flex h-40 items-center justify-center text-sm text-muted-foreground">暂无请求日志</div>
            ) : logs.map((log) => (
              <button
                key={String(log.id)}
                type="button"
                className={cn("block w-full rounded border-b p-2 text-left hover:bg-muted", selected?.id === log.id && "bg-muted")}
                onClick={() => void getUserTaskLog(taskId, log.id).then(setSelected).catch((error: unknown) => toast.error(error instanceof Error ? error.message : "加载日志详情失败"))}
              >
                <div className="truncate text-sm">{String(log.request_path || log.model || `#${log.id}`)}</div>
                <div className="text-xs text-muted-foreground">{String(log.status_code ?? log.status ?? "")} · {log.total_tokens || 0} tokens · {formatTime((log.time as number | string | null) ?? log.created_at)}</div>
              </button>
            ))}
          </ScrollArea>
          <pre className="h-[55vh] overflow-auto rounded-md border p-3 text-xs">
            {selected ? JSON.stringify(selected, null, 2) : "选择一条日志查看详情"}
          </pre>
        </div>
      </DialogContent>
    </Dialog>
  )
}

/** 任务信息浮动 Popover：状态 / 运行时句柄 / Key 限额 / Token 用量。 */
function TaskInfoPopover({ task, stats, nodeHealth }: { task: UserTaskDetail; stats: UserTaskStats | null; nodeHealth: EditorNodeHealth }) {
  const [open, setOpen] = useState(false)
  const usageLimit = task.api_key?.usage_limit || {}
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className={open ? "bg-accent text-primary" : ""} title="任务信息">
          <IconInfoCircle className="size-3.5" /> 任务信息
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="max-h-[var(--radix-popover-content-available-height)] w-[min(30rem,calc(100vw-2rem))] overflow-y-auto p-3">
        <div className="flex flex-col gap-3 text-sm">
          <div className="font-medium">{getTaskDisplayName(task)}</div>
          <div className="grid gap-2">
            {/* 与顶部徽标同源，避免两处对同一个 pending 给出不同说法。 */}
            <Row label="状态" value={taskStateLabel(task)} />
            <Row label="任务 ID" value={task.id} mono />
            <Row label="类型" value={[task.kind, task.sub_type].filter(Boolean).join(" / ") || "未标注"} />
            <Row label="当前模型" value={task.model_id || task.models?.[0] || "默认模型"} />
            <Row label="当前模式" value={task.mode_label || task.mode || "默认模式"} />
            <Row label="可用模型" value={task.models?.join("、") || "未返回"} />
            <Row label="Token 用量" value={stats ? `${formatLimit(stats.total_tokens)} 总 · ${formatLimit(stats.input_tokens)} 入 · ${formatLimit(stats.output_tokens)} 出` : "暂无统计"} />
            <Row label="API Key" value={task.api_key?.key_masked || "未签发"} mono />
            <Row label="请求上限" value={formatLimit(usageLimit.max_requests)} />
            <Row label="Token 上限" value={formatLimit(usageLimit.max_total_tokens)} />
            <Row label="Key 过期" value={task.api_key?.expires_at ? formatTime(task.api_key.expires_at) : "未设置"} />
            <Row label="节点运行时" value={mask(task.node_session_id)} mono />
            <Row label="绑定节点" value={nodeHealth.node?.node_name || task.node_id || "自动节点"} />
            <Row label="仓库 / 分支" value={[task.repo_url, task.branch].filter(Boolean).join(" @ ") || "未关联仓库"} />
            <Row label="创建时间" value={formatTime(task.created_at)} />
            <Row label="最近活跃" value={formatTime(task.last_active_at)} />
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}

function NodeInfoPopover({ node, task, health }: { node: NodeInfo | null; task: UserTaskDetail; health: EditorNodeHealth }) {
  const [open, setOpen] = useState(false)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className={open ? "bg-accent text-primary" : ""} title="节点信息">
          <IconInfoCircle className="size-3.5" /> 节点信息
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="max-h-[var(--radix-popover-content-available-height)] w-[min(32rem,calc(100vw-2rem))] overflow-y-auto p-3">
        {health.abnormal && <div className="mb-3 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">任务节点状态异常：{health.reason}</div>}
        {node ? <NodeInfoBody node={node} /> : (
          <div className="text-sm text-muted-foreground">{task.node_id ? "节点不存在" : "未指定节点，由调度自动挑选"}</div>
        )}
      </PopoverContent>
    </Popover>
  )
}

/** 节点信息正文：对齐编辑器详情页/管理后台节点详情弹框。机器信息 / 系统 / 网络 /
 *  Docker / 客户端版本 / 编辑器版本表。任务侧不展示「编辑器占用」。 */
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
