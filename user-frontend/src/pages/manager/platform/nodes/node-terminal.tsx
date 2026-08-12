/**
 * 节点终端控制页——全屏 xterm 连到某个授权节点宿主机的 shell。
 *
 * 管理端和用户侧共用页面及终端组件，但使用不同 WebSocket 路径：管理端由平台管理员
 * 鉴权，用户侧由服务端校验当前用户是否拥有该节点授权。
 */
import { useCallback, useMemo, useRef, useState } from "react"
import { useNavigate, useParams } from "react-router-dom"
import { v4 as uuidv4 } from "uuid"
import {
  IconArrowLeft,
  IconFolder,
  IconReload,
  IconRobot,
  IconTerminal2,
  IconXboxXFilled,
} from "@tabler/icons-react"
import Terminal, { type TerminalHandle } from "@/components/common/terminal"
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
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Separator } from "@/components/ui/separator"
import { Spinner } from "@/components/ui/spinner"
import { nodeTerminalWsPath } from "@/@admin-port/api/nodes"
import { NodeFileBrowser } from "@/pages/manager/platform/nodes/node-file-browser"
import { NodeTerminalAgentChat } from "@/pages/manager/platform/nodes/node-terminal-agent-chat"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import themes from "@/utils/terminalThemes"

/**
 * 稳定的 terminal_id 存储键。
 *
 * 浏览器断开只是解除观察，节点上的 PTY 仍然存活；下次带同一个 terminal_id 连回去
 * 就续接原 shell，cwd 和前台进程都不变。所以这个 id 必须跨刷新/重连保持，存
 * localStorage 而不是内存。
 */
function terminalIdStorageKey(nodeId: string): string {
  return `node-terminal-id:${nodeId}`
}

/**
 * 解析本次要连接的 terminal_id。
 *
 * 优先用 URL 上显式指定的 id：节点详情「终端」Tab 的「续接」就是这样把管理员送到
 * 某个具体终端的，此时不能落到本机 localStorage 里那个「我自己的终端」上，否则点
 * 续接会连错终端。显式续接的 id 也写回 localStorage，这样后续刷新继续停在同一个
 * 终端上，与直接进入终端页的行为一致。
 *
 * 没带 id 时才回到默认行为：复用本机保存的 id（跨刷新/重连续接原 PTY），没有就新建。
 */
function loadOrCreateTerminalId(nodeId: string): string {
  if (!nodeId) return ""
  const key = terminalIdStorageKey(nodeId)
  const requested = (new URLSearchParams(window.location.search).get("terminal_id") || "").trim()
  if (requested) {
    localStorage.setItem(key, requested)
    return requested
  }
  const saved = localStorage.getItem(key)
  if (saved) return saved
  const created = uuidv4()
  localStorage.setItem(key, created)
  return created
}

export function NodeTerminal() {
  const navigate = useNavigate()
  const { nodeId = "" } = useParams<{ nodeId: string }>()
  // 从 query 读一个可选的展示名（列表页跳转时带上），纯展示用，不影响连接。
  const nodeName = useMemo(() => new URLSearchParams(window.location.search).get("name") || "", [])

  const [signal] = useState(1)
  // 稳定的 terminal_id：断线重连时带回同一个 id 续接原 PTY（保 cwd + 前台进程）。
  const [terminalId] = useState(() => loadOrCreateTerminalId(nodeId))
  const [title, setTitle] = useState("")
  const [status, setStatus] = useState<"connecting" | "connected" | "disconnected">("disconnected")
  // 返回确认：终端等价宿主机 shell，离开会关掉它，所以连着时先问一句。
  const [leaveConfirmOpen, setLeaveConfirmOpen] = useState(false)
  const [currentTheme, setCurrentTheme] = useState(
    () => localStorage.getItem("terminalTheme") || "MonkeyCode",
  )
  const [assistantOpen, setAssistantOpen] = useState(false)
  const [fileBrowserOpen, setFileBrowserOpen] = useState(false)
  // 文件浏览器当前目录：作为 Agent 终端上下文的 cwd。状态由 NodeFileBrowser 持有，
  // 这里只保留最新路径供发送消息时取用。
  const [filePath, setFilePath] = useState("/")
  // Agent 正在该终端执行命令时，服务端通过 WS 推 agent_command_start/end；
  // 这里记下当前运行的命令，用来在终端上方提示并禁止键盘输入。
  const [agentCommand, setAgentCommand] = useState<{ running: boolean; command: string }>({ running: false, command: "" })
  const terminalHandle = useRef<TerminalHandle | null>(null)

  const onFileBrowserPathChange = useCallback((path: string) => { setFilePath(path) }, [])

  const userMode = window.location.pathname.startsWith("/console/nodes/")
  const returnPath = userMode ? "/console/tasks" : "/manager/nodes"
  const ws = nodeId
    ? userMode
      ? `/api/v1/teams/my-nodes/${encodeURIComponent(nodeId)}/terminal?terminal_id=${encodeURIComponent(terminalId)}`
      : `${nodeTerminalWsPath(nodeId)}?terminal_id=${encodeURIComponent(terminalId)}`
    : ""

  // 离开时"断开并关闭"：显式关掉节点 PTY（连带前台进程），再返回。仅"断开并保留"
  // 时才让 PTY 存活以便续接。关闭动作走终端组件的 close 帧。
  const closeTerminalAndLeave = () => {
    terminalHandle.current?.closeTerminal()
    localStorage.removeItem(terminalIdStorageKey(nodeId))
    navigate(returnPath)
  }

  const statusBadge = () => {
    if (status === "connecting") {
      return (
        <Badge variant="secondary" className="gap-1">
          <Spinner className="size-3" />
          连接中
        </Badge>
      )
    }
    if (status === "connected") {
      return (
        <Badge variant="outline" className="gap-1 text-green-600 dark:text-green-400">
          <IconTerminal2 className="size-3" />
          已连接
        </Badge>
      )
    }
    return (
      <Badge variant="secondary" className="gap-1 text-danger">
        <IconXboxXFilled className="size-3" />
        未连接
      </Badge>
    )
  }

  return (
    <div className="relative flex h-screen flex-col">
      <div className="flex items-center justify-between gap-2 p-2">
        <div className="flex min-w-0 items-center gap-2">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              // 已连接时先确认：离开会卸载终端并关闭节点上的 shell。
              if (status === "connected") {
                setLeaveConfirmOpen(true)
                return
              }
              navigate(returnPath)
            }}
          >
            <IconArrowLeft />
            返回
          </Button>
          <Separator orientation="vertical" className="h-5" />
          <span className="truncate text-sm font-medium">{nodeName || nodeId}</span>
          {statusBadge()}
          {title ? <span className="truncate text-xs text-muted-foreground">{title}</span> : null}
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            disabled={status === "connecting"}
            onClick={() => terminalHandle.current?.reconnect()}
          >
            <IconReload />
            重连
          </Button>
          <Select
            value={currentTheme}
            onValueChange={(value) => {
              setCurrentTheme(value)
              localStorage.setItem("terminalTheme", value)
            }}
          >
            <SelectTrigger className="hidden w-[150px] md:flex" size="sm">
              <SelectValue placeholder="主题" />
            </SelectTrigger>
            <SelectContent>
              <SelectGroup>
                <SelectLabel>主题</SelectLabel>
                {Object.keys(themes).map((theme) => (
                  <SelectItem key={theme} value={theme}>
                    {themes[theme as keyof typeof themes].name}
                  </SelectItem>
                ))}
              </SelectGroup>
            </SelectContent>
          </Select>
        </div>
      </div>
      <Separator />
      <div className="relative min-h-0 flex-1">
        {agentCommand.running ? (
          <div className="flex items-center gap-2 border-b bg-amber-500/10 px-3 py-1.5 text-xs text-amber-700 dark:text-amber-300">
            <Spinner className="size-3" />
            <span className="min-w-0 truncate">
              Agent 正在终端执行命令{agentCommand.command ? `：${agentCommand.command}` : "…"}（此时键盘输入已锁定）
            </span>
          </div>
        ) : null}
        <div className="min-h-0 h-full">
          {ws ? (
            <Terminal
              ws={ws}
              theme={currentTheme}
              signal={signal}
              onTitleChanged={setTitle}
              onUserNameChanged={() => {}}
              onConnectionStatusChanged={setStatus}
              onReady={(handle) => { terminalHandle.current = handle }}
              onAgentCommandChanged={(running, command) => setAgentCommand({ running, command })}
            />
          ) : (
            <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
              缺少节点 ID，请从节点列表进入
            </div>
          )}
        </div>
      </div>
      {!userMode ? (
        <>
          <Button
            type="button"
            size="icon"
            className="absolute bottom-6 right-6 z-30 h-12 w-12 rounded-full shadow-lg"
            onClick={() => setFileBrowserOpen((value) => !value)}
            aria-label="打开文件浏览器"
            title="文件浏览器"
          >
            <IconFolder className="h-5 w-5" />
          </Button>
          <Button
            type="button"
            size="icon"
            className="absolute bottom-6 right-20 z-30 h-12 w-12 rounded-full shadow-lg"
            onClick={() => setAssistantOpen((value) => !value)}
            aria-label="打开 AI 助手"
            title="AI 助手"
          >
            <IconRobot className="h-5 w-5" />
          </Button>
          <NodeFileBrowser
            nodeId={nodeId}
            open={fileBrowserOpen}
            onOpenChange={setFileBrowserOpen}
            onPathChange={onFileBrowserPathChange}
          />
          <NodeTerminalAgentChat
            nodeId={nodeId}
            nodeName={nodeName}
            open={assistantOpen}
            onOpenChange={setAssistantOpen}
            terminalHandleRef={terminalHandle}
            filePath={filePath}
            agentCommandRunning={agentCommand.running}
          />
        </>
      ) : null}
      <AlertDialog open={leaveConfirmOpen} onOpenChange={setLeaveConfirmOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>离开终端？</AlertDialogTitle>
            <AlertDialogDescription>
              浏览器断开只是解除观察，节点上的 shell 与正在运行的命令会保留一段时间，
              稍后可重新进入续接（工作目录和前台进程不变）。
              也可以直接关闭终端，立即终止其中运行的命令并释放该节点上的 shell。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter className="gap-2 sm:justify-between">
            <AlertDialogCancel>留在此页</AlertDialogCancel>
            <div className="flex gap-2">
              <AlertDialogAction
                className="bg-secondary text-secondary-foreground hover:bg-secondary/80"
                onClick={() => navigate(returnPath)}
              >
                断开并保留
              </AlertDialogAction>
              <AlertDialogAction
                className="bg-destructive text-white hover:bg-destructive/90"
                onClick={closeTerminalAndLeave}
              >
                关闭终端并离开
              </AlertDialogAction>
            </div>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}

export default NodeTerminal
