/**
 * 节点终端控制页（管理端）—— 全屏 xterm 连到某个节点宿主机的 shell。
 *
 * 复用通用 `Terminal` 组件（xterm + 现有 JSON WS 协议），后端见
 * `routes_nodes_terminal.py`。终端等价宿主机 shell 权限，路由后端严格限管理员。
 * 仅执行节点 / 带客户端的管理节点可开；分组容器（is_passive）无客户端、开不了。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useNavigate, useParams } from "react-router-dom"
import { IconArrowLeft, IconReload, IconTerminal2, IconXboxXFilled, IconSend, IconRobot } from "@tabler/icons-react"
import Terminal from "@/components/common/terminal"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Separator } from "@/components/ui/separator"
import { Spinner } from "@/components/ui/spinner"
import { Textarea } from "@/components/ui/textarea"
import { createConversation, listAgents, sendMessageStream, type AgentInstance } from "@/api/agentClient"
import { nodeHostFile, type NodeHostFileEntry } from "@/@admin-port/api/nodes"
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
import { nodeTerminalWsPath } from "@/@admin-port/api/nodes"

export function NodeTerminal() {
  const navigate = useNavigate()
  const { nodeId = "" } = useParams<{ nodeId: string }>()
  // 从 query 读一个可选的展示名（列表页跳转时带上），纯展示用，不影响连接。
  const nodeName = useMemo(() => new URLSearchParams(window.location.search).get("name") || "", [])

  const [signal, setSignal] = useState(1)
  const [title, setTitle] = useState("")
  const [status, setStatus] = useState<"connecting" | "connected" | "disconnected">("disconnected")
  const [currentTheme, setCurrentTheme] = useState(
    () => localStorage.getItem("terminalTheme") || "MonkeyCode",
  )
  const [chatOpen, setChatOpen] = useState(true)
  const [activeTab, setActiveTab] = useState<"chat" | "files">("chat")
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(null)
  const [agentsError, setAgentsError] = useState("")
  const [chatInput, setChatInput] = useState("")
  const [chatMessages, setChatMessages] = useState<Array<{ role: "user" | "assistant"; text: string }>>([])
  const [chatLoading, setChatLoading] = useState(false)
  const [filePath, setFilePath] = useState("/")
  const [fileEntries, setFileEntries] = useState<NodeHostFileEntry[]>([])
  const [fileContent, setFileContent] = useState<string | null>(null)
  const [fileLoading, setFileLoading] = useState(false)
  const [fileError, setFileError] = useState("")
  const conversationId = useRef<string | null>(null)
  const chatAbort = useRef<(() => void) | null>(null)

  useEffect(() => {
    let cancelled = false
    listAgents()
      .then((items) => {
        if (cancelled) return
        const usable = items.filter((item) => item.enabled)
        setAgents(usable)
        if (usable.length) setSelectedAgentId(usable[0].id)
      })
      .catch((error) => {
        if (!cancelled) setAgentsError(error instanceof Error ? error.message : String(error))
      })
    return () => { cancelled = true }
  }, [])

  const selectedAgent = agents.find((agent) => agent.id === selectedAgentId)
  const agentReady = Boolean(selectedAgent?.main_api_key_id && (selectedAgent.main_model || selectedAgent.model))

  const sendChat = useCallback(async () => {
    const content = chatInput.trim()
    if (!content || chatLoading || !nodeId || !selectedAgentId || !agentReady) return
    setChatInput("")
    setChatMessages((messages) => [...messages, { role: "user", text: content }, { role: "assistant", text: "" }])
    setChatLoading(true)
    try {
      if (!conversationId.current) {
        const conv = await createConversation({ title: `节点 ${nodeName || nodeId}`, agent_id: selectedAgentId, node_id: nodeId })
        conversationId.current = conv.id
      }
      const { response, abort } = sendMessageStream(conversationId.current, content)
      chatAbort.current = abort
      const resp = await response
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`)
      const reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ""
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split("\n")
        buffer = lines.pop() || ""
        for (const line of lines) {
          if (!line.trim().startsWith("data:")) continue
          try {
            const event = JSON.parse(line.trim().slice(5).trim()) as { type?: string; text?: string; data?: unknown; message?: string }
            const text = event.type === "content" ? event.text || String(event.data || "") : event.type === "tool_result" ? `\n[工具结果] ${JSON.stringify(event.data)}\n` : event.type === "error" ? `\n[错误] ${event.message || "未知错误"}` : ""
            if (text) setChatMessages((messages) => messages.map((item, index) => index === messages.length - 1 ? { ...item, text: item.text + text } : item))
          } catch {
            // Ignore incomplete or malformed SSE lines.
          }
        }
      }
    } catch (error) {
      const text = error instanceof Error ? error.message : String(error)
      setChatMessages((messages) => messages.map((item, index) => index === messages.length - 1 ? { ...item, text: item.text + `\n[错误] ${text}` } : item))
    } finally {
      setChatLoading(false)
      chatAbort.current = null
    }
  }, [chatInput, chatLoading, nodeId, nodeName, selectedAgentId, agentReady])

  const stopChat = useCallback(() => {
    chatAbort.current?.()
    chatAbort.current = null
    setChatLoading(false)
  }, [])

  const loadFiles = useCallback(async (path: string) => {
    if (!nodeId) return
    setFileLoading(true)
    setFileError("")
    setFileContent(null)
    try {
      const result = await nodeHostFile(nodeId, { path, operation: "list" })
      setFilePath(result.path || path)
      setFileEntries(result.entries || [])
    } catch (error) {
      setFileError(error instanceof Error ? error.message : String(error))
    } finally {
      setFileLoading(false)
    }
  }, [nodeId])

  const openFile = useCallback(async (entry: NodeHostFileEntry) => {
    if (entry.is_dir) {
      await loadFiles(entry.path)
      return
    }
    setFileLoading(true)
    setFileError("")
    try {
      const result = await nodeHostFile(nodeId, { path: entry.path, operation: "read" })
      setFilePath(entry.path)
      setFileContent(result.content || "")
    } catch (error) {
      setFileError(error instanceof Error ? error.message : String(error))
    } finally {
      setFileLoading(false)
    }
  }, [loadFiles, nodeId])

  const mutateFile = useCallback(async (operation: string, path: string, content = "", destination = "") => {
    if (!nodeId || !window.confirm(`确认执行 ${operation}：${path}${destination ? ` → ${destination}` : ""}`)) return
    setFileLoading(true)
    setFileError("")
    try {
      await nodeHostFile(nodeId, { path, operation, content, destination })
      const parent = operation === "write" ? path.replace(/\/[^/]+$/, "") || "/" : filePath
      await loadFiles(parent)
    } catch (error) {
      setFileError(error instanceof Error ? error.message : String(error))
    } finally {
      setFileLoading(false)
    }
  }, [nodeId, filePath, loadFiles])

  useEffect(() => {
    if (activeTab === "files" && nodeId) void loadFiles(filePath)
  }, [activeTab, nodeId, loadFiles])

  const ws = nodeId ? nodeTerminalWsPath(nodeId) : ""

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
    <div className="flex h-screen flex-col">
      <div className="flex items-center justify-between gap-2 p-2">
        <div className="flex min-w-0 items-center gap-2">
          <Button variant="ghost" size="sm" onClick={() => navigate("/manager/nodes")}>
            <IconArrowLeft />
            返回
          </Button>
          <Separator orientation="vertical" className="h-5" />
          <span className="truncate text-sm font-medium">{nodeName || nodeId}</span>
          {statusBadge()}
          {title ? <span className="truncate text-xs text-muted-foreground">{title}</span> : null}
        </div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setChatOpen((open) => !open)}>
            <IconRobot />
            Agent 助手
          </Button>
          <Button variant="outline" size="sm" onClick={() => setSignal((s) => s + 1)}>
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
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <div className={chatOpen ? "min-w-0 flex-1 overflow-hidden" : "min-w-0 flex-1 overflow-hidden"}>
          {ws ? (
            <Terminal
              ws={ws}
              theme={currentTheme}
              signal={signal}
              onTitleChanged={setTitle}
              onUserNameChanged={() => {}}
              onConnectionStatusChanged={setStatus}
            />
          ) : (
            <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
              缺少节点 ID，请从节点列表进入
            </div>
          )}
        </div>
        {chatOpen ? (
          <aside className="flex w-[360px] shrink-0 flex-col border-l bg-background">
            <div className="flex items-center gap-2 border-b px-3 py-2 text-sm font-medium">
              <IconRobot className="size-4" />
              节点 AI 助手
              <span className="ml-auto text-xs text-muted-foreground">服务端 Agent</span>
            </div>
            <div className="flex border-b">
              <button className={`flex-1 px-3 py-2 text-xs ${activeTab === "chat" ? "border-b-2 border-primary font-medium" : "text-muted-foreground"}`} onClick={() => setActiveTab("chat")}>AI 对话</button>
              <button className={`flex-1 px-3 py-2 text-xs ${activeTab === "files" ? "border-b-2 border-primary font-medium" : "text-muted-foreground"}`} onClick={() => setActiveTab("files")}>文件浏览器</button>
            </div>
            {activeTab === "chat" ? <>
              <div className="border-b px-3 py-2">
                <div className="mb-1 text-[11px] text-muted-foreground">Agent / 模型</div>
                <select className="w-full rounded border bg-background px-2 py-1 text-xs" value={selectedAgentId ?? ""} onChange={(event) => { conversationId.current = null; setSelectedAgentId(Number(event.target.value) || null) }}>
                  <option value="">请选择 Agent</option>
                  {agents.map((agent) => <option key={agent.id} value={agent.id}>{agent.display_name || agent.name} · {agent.main_model || agent.model}</option>)}
                </select>
                <div className="mt-1 text-[10px] text-muted-foreground">POST /agent/conversations/:id/messages · GatewayLLMBridge</div>
                {selectedAgent && <div className="text-[10px] text-muted-foreground">模型：{selectedAgent.main_model || selectedAgent.model} · Key #{selectedAgent.main_api_key_id}</div>}
                {agentsError && <div className="mt-1 text-xs text-destructive">Agent 加载失败：{agentsError}</div>}
                {!agentsError && agents.length === 0 && <div className="mt-1 text-xs text-muted-foreground">暂无可用 Agent，请先配置 Agent、网关 Key 和模型。</div>}
              </div>
              <div className="min-h-0 flex-1 space-y-2 overflow-y-auto p-3">
                {chatMessages.length === 0 ? <div className="text-xs text-muted-foreground">可以让 AI 查看节点状态、读取文件或执行命令。</div> : chatMessages.map((message, index) => (
                  <div key={index} className={message.role === "user" ? "ml-5 rounded-md bg-muted p-2 text-sm" : "mr-3 whitespace-pre-wrap rounded-md border p-2 text-sm"}>{message.text || (chatLoading && message.role === "assistant" ? "执行中..." : "")}</div>
                ))}
              </div>
              <div className="border-t p-3">
                <Textarea value={chatInput} onChange={(event) => setChatInput(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void sendChat() } }} placeholder="让 AI 操作当前节点..." className="min-h-[72px] resize-none" disabled={chatLoading} />
                <div className="mt-2 flex justify-end">{chatLoading ? <Button size="sm" variant="outline" onClick={stopChat}>停止</Button> : <Button size="sm" onClick={() => void sendChat()} disabled={!chatInput.trim() || !nodeId || !agentReady}><IconSend />发送</Button>}</div>
              </div>
            </> : <>
              <div className="flex items-center gap-1 border-b px-2 py-2">
                <Button size="sm" variant="ghost" onClick={() => void loadFiles(filePath === "/" ? "/" : filePath.replace(/\/[^/]+$/, "") || "/")}>上级</Button>
                <div className="min-w-0 flex-1 truncate font-mono text-xs" title={filePath}>{filePath}</div>
                <Button size="sm" variant="ghost" onClick={() => { const name = window.prompt("新建目录名称"); if (name) void mutateFile("mkdir", `${filePath === "/" ? "" : filePath}/${name}`) }}>新建目录</Button>
                <Button size="sm" variant="ghost" onClick={() => { const name = window.prompt("新建文件名称"); if (name) void mutateFile("write", `${filePath === "/" ? "" : filePath}/${name}`, "") }}>新建文件</Button>
                <Button size="sm" variant="ghost" onClick={() => void loadFiles(filePath)}>刷新</Button>
              </div>
              {fileError && <div className="border-b px-3 py-2 text-xs text-destructive">{fileError}</div>}
              <div className="min-h-0 flex-1 overflow-y-auto">
                {fileLoading ? <div className="flex h-full items-center justify-center"><Spinner /></div> : fileContent !== null ? (
                  <div className="flex h-full flex-col"><div className="border-b px-3 py-2 text-xs">文本预览</div><pre className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap p-3 font-mono text-xs">{fileContent}</pre></div>
                ) : fileEntries.length === 0 ? <div className="p-4 text-center text-xs text-muted-foreground">目录为空</div> : fileEntries.map((entry) => (
                  <div key={entry.path} className="flex w-full items-center gap-2 border-b px-3 py-2 text-left text-xs hover:bg-muted">
                    <button className="flex min-w-0 flex-1 items-center gap-2" onClick={() => void openFile(entry)}>
                      <span>{entry.is_dir ? "📁" : "📄"}</span><span className="min-w-0 flex-1 truncate">{entry.name}</span>{!entry.is_dir && <span className="text-muted-foreground">{entry.size} B</span>}
                    </button>
                    <button className="text-muted-foreground hover:text-foreground" title="重命名" onClick={() => { const dest = window.prompt("重命名为（绝对路径）", entry.path); if (dest) void mutateFile("rename", entry.path, "", dest) }}>✎</button>
                    <button className="text-destructive" title="删除" onClick={() => void mutateFile("delete", entry.path)}>✕</button>
                  </div>
                ))}
              </div>
            </>}
          </aside>
        ) : null}
      </div>
    </div>
  )
}

export default NodeTerminal
