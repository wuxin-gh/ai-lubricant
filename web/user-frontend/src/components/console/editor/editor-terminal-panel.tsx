import { useEffect, useRef, useState } from "react"
import { v4 as uuidv4 } from "uuid"
import { IconPlus, IconReload, IconTerminal2, IconX } from "@tabler/icons-react"

import Terminal from "@/components/common/terminal"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia } from "@/components/ui/empty"
import { useTheme } from "@/components/theme-context"
import { editorTerminalWs } from "@/api/editorClient"

/**
 * 编辑器终端（编辑器级，非任务级）。复用通用 Terminal 组件（同款 JSON ws 信封），
 * ws 指向用户级 facade /api/v1/users/editors/{eid}/terminal：服务端校验编辑器归属，
 * 取编辑器任一活跃任务的 node_session_id，让节点把 shell 起在该编辑器共享工作目录内
 * （浏览器不发 cwd/node_id）。与选中哪个任务无关。
 */
interface EditorTerminalPanelProps {
  editorId: string
  onClosePanel?: () => void
}

export function EditorTerminalPanel({ editorId, onClosePanel }: EditorTerminalPanelProps) {
  const { resolvedTheme } = useTheme()
  const [currentId, setCurrentId] = useState<string | null>(null)
  const [signal, setSignal] = useState(0)
  const [connectionStatus, setConnectionStatus] = useState<"connecting" | "connected" | "disconnected">("disconnected")
  const [error, setError] = useState<string | null>(null)
  const openedRef = useRef(false)

  const wsUrl = editorTerminalWs(editorId)
  const terminalTheme = resolvedTheme === "dark" ? "Dracula" : "Tomorrow"

  useEffect(() => {
    // 编辑器终端打开后自动创建一个终端连接；不以任务选择状态阻断。
    if (!openedRef.current && !currentId) {
      openedRef.current = true
      setCurrentId(uuidv4())
      setSignal((prev) => prev + 1)
    }
  }, [currentId])

  function newSession() {
    setCurrentId(uuidv4())
    setSignal((prev) => prev + 1)
    setError(null)
  }

  return (
    <div className="flex h-full min-h-0 flex-col rounded-lg border">
      <div className="flex items-center justify-between border-b bg-muted/30 px-2 py-1.5">
        <span className="flex items-center gap-1 text-xs font-medium">
          <IconTerminal2 className="size-3.5" /> 终端
          {connectionStatus === "connecting" && <Spinner className="size-3.5" />}
          {connectionStatus === "disconnected" && error && <span className="text-destructive">· {error}</span>}
        </span>
        <div className="flex shrink-0 items-center gap-0.5">
          <Button variant="ghost" size="icon" className="size-7" title="新建终端" onClick={newSession}><IconPlus className="size-4" /></Button>
          <Button variant="ghost" size="icon" className="size-7" title="重连" onClick={() => setSignal((prev) => prev + 1)}><IconReload className="size-4" /></Button>
          {onClosePanel && <Button variant="ghost" size="icon" className="size-7" title="关闭" onClick={onClosePanel}><IconX className="size-4" /></Button>}
        </div>
      </div>
      <div className="min-h-0 flex-1">
        {currentId ? (
          <Terminal
            ws={wsUrl}
            theme={terminalTheme}
            signal={signal}
            onTitleChanged={() => {}}
            onUserNameChanged={() => {}}
            onConnectionStatusChanged={(status) => {
              setConnectionStatus(status)
              if (status === "disconnected") {
                setError("连接已断开")
              }
            }}
          />
        ) : (
          <Empty className="w-full h-full">
            <EmptyHeader>
              <EmptyMedia variant="icon"><IconTerminal2 className="size-6" /></EmptyMedia>
              <EmptyDescription>点击新建终端</EmptyDescription>
            </EmptyHeader>
          </Empty>
        )}
      </div>
    </div>
  )
}
