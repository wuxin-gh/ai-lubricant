import { useCallback, useEffect, useMemo, useState } from "react"
import { useNavigate, useParams } from "react-router-dom"
import dayjs from "dayjs"
import { toast } from "sonner"

import {
  cancelUserTask, deleteUserTask, disableUserTaskKey, getUserTask,
  getUserTaskFiles, getUserTaskLog, getUserTaskStats, listUserTaskLogs,
  restartUserTask, rotateUserTaskKey, sendUserTaskMessage, stopUserTask,
  userTaskEventsUrl, userTaskTerminalUrl,
  type UserTaskDetail, type UserTaskFileResponse, type UserTaskLog, type UserTaskStats,
} from "@/api/userTaskClient"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { ArrowLeft, Ban, File, KeyRound, RefreshCw, RotateCw, Send, Square, Terminal, Trash2 } from "lucide-react"

interface LiveEvent { id: string; kind: string; text: string; raw?: unknown; time: number }

export default function TaskDetailPage() {
  const { taskId = "" } = useParams()
  const navigate = useNavigate()
  const [task, setTask] = useState<UserTaskDetail | null>(null)
  const [stats, setStats] = useState<UserTaskStats>({ input_tokens: 0, output_tokens: 0, total_tokens: 0 })
  const [logs, setLogs] = useState<UserTaskLog[]>([])
  const [selectedLog, setSelectedLog] = useState<UserTaskLog | null>(null)
  const [events, setEvents] = useState<LiveEvent[]>([])
  const [message, setMessage] = useState("")
  const [loading, setLoading] = useState(true)
  const [sending, setSending] = useState(false)
  const [workspacePath, setWorkspacePath] = useState("/")
  const [fileData, setFileData] = useState<UserTaskFileResponse | null>(null)
  const [terminalOpen, setTerminalOpen] = useState(false)
  const [terminalId, setTerminalId] = useState("")
  const [terminalOutput, setTerminalOutput] = useState("")
  const [terminalInput, setTerminalInput] = useState("")

  const refresh = useCallback(async () => {
    if (!taskId) return
    const [detail, nextStats, nextLogs] = await Promise.all([
      getUserTask(taskId), getUserTaskStats(taskId).catch(() => stats), listUserTaskLogs(taskId).catch(() => ({ rows: [] })),
    ])
    setTask(detail); setStats(nextStats); setLogs(("logs" in nextLogs ? (nextLogs.rows || nextLogs.logs) : nextLogs.rows) || [])
  }, [taskId, stats])

  useEffect(() => { setLoading(true); void refresh().catch((error) => toast.error(error.message)).finally(() => setLoading(false)) }, [refresh])
  useEffect(() => {
    if (!taskId || !task?.node_session_id) return
    const source = new EventSource(userTaskEventsUrl(taskId), { withCredentials: true })
    const append = (kind: string, event: MessageEvent) => {
      let raw: unknown = event.data; try { raw = JSON.parse(event.data) } catch { /* keep text */ }
      const body = raw as Record<string, unknown>
      const text = typeof raw === "string" ? raw : String(body?.text || body?.content || body?.message || JSON.stringify(raw))
      setEvents((current) => [...current, { id: `${Date.now()}-${current.length}`, kind, text, raw, time: Date.now() }])
      if (kind === "result") void refresh()
    }
    for (const kind of ["output", "structured", "agent_event", "result", "message"]) source.addEventListener(kind, (event) => append(kind, event as MessageEvent))
    source.onerror = () => source.close()
    return () => source.close()
  }, [refresh, task?.node_session_id, taskId])

  useEffect(() => {
    if (!taskId) return
    void getUserTaskFiles(taskId, workspacePath).then(setFileData).catch(() => setFileData(null))
  }, [taskId, workspacePath])

  useEffect(() => {
    if (!terminalOpen || !taskId) return
    const socket = new WebSocket(userTaskTerminalUrl(taskId, terminalId || undefined))
    socket.binaryType = "arraybuffer"
    socket.onmessage = (event) => setTerminalOutput((value) => value + (typeof event.data === "string" ? event.data : new TextDecoder().decode(event.data)))
    socket.onerror = () => setTerminalOutput((value) => `${value}\n[终端连接失败]\n`)
    ;(window as Window & { __taskTerminalSocket?: WebSocket }).__taskTerminalSocket = socket
    return () => { socket.close(); delete (window as Window & { __taskTerminalSocket?: WebSocket }).__taskTerminalSocket }
  }, [taskId, terminalId, terminalOpen])

  const statusVariant = task?.status === "processing" ? "default" : task?.status === "error" ? "destructive" : "outline"
  const fileEntries = useMemo(() => fileData?.is_dir ? fileData.entries || [] : [], [fileData])
  if (loading) return <div className="flex min-h-60 items-center justify-center"><Spinner className="size-8" /></div>
  if (!task) return <div className="p-8 text-center">任务不存在</div>

  const action = async (fn: () => Promise<unknown>, success: string) => { try { await fn(); toast.success(success); await refresh() } catch (error) { toast.error(error instanceof Error ? error.message : "操作失败") } }
  const submitMessage = async () => { const text = message.trim(); if (!text) return; setSending(true); try { await sendUserTaskMessage(taskId, text); setMessage(""); setEvents((rows) => [...rows, { id: `${Date.now()}-user`, kind: "user", text, time: Date.now() }]) } catch (error) { toast.error(error instanceof Error ? error.message : "发送失败") } finally { setSending(false) } }

  return <div className="flex h-full min-h-0 flex-col gap-4 p-4">
    <div className="flex flex-wrap items-center gap-2"><Button variant="ghost" size="icon" onClick={() => navigate(-1)}><ArrowLeft /></Button><div className="min-w-0 flex-1"><h1 className="truncate text-xl font-semibold">{task.title || task.content}</h1><div className="mt-1 flex flex-wrap gap-2 text-xs text-muted-foreground"><Badge variant={statusVariant}>{task.status}</Badge><span>{task.provider}</span><span>{task.node_id || "未绑定节点"}</span><span>{task.model_id || task.models?.[0] || "默认模型"}</span></div></div>
      <Button variant="outline" size="sm" onClick={() => void action(() => restartUserTask(taskId), "运行时已重启")}><RotateCw className="size-4" />重启</Button>
      <Button variant="outline" size="sm" onClick={() => void action(() => stopUserTask(taskId), "任务已停止")}><Square className="size-4" />停止</Button>
      <Button variant="outline" size="sm" onClick={() => void action(() => cancelUserTask(taskId), "已请求取消当前轮次")}><Ban className="size-4" />取消轮次</Button>
      <Button variant="destructive" size="sm" onClick={() => { if (confirm("确认删除任务？")) void action(() => deleteUserTask(taskId).then(() => navigate("/console/tasks")), "任务已删除") }}><Trash2 className="size-4" />删除</Button>
    </div>
    <Tabs defaultValue="conversation" className="flex min-h-0 flex-1 flex-col"><TabsList><TabsTrigger value="conversation">实时输出</TabsTrigger><TabsTrigger value="files"><File className="size-4" />文件</TabsTrigger><TabsTrigger value="terminal"><Terminal className="size-4" />终端</TabsTrigger><TabsTrigger value="logs">请求日志</TabsTrigger><TabsTrigger value="settings"><KeyRound className="size-4" />运行设置</TabsTrigger></TabsList>
      <TabsContent value="conversation" className="flex min-h-0 flex-1 flex-col gap-3"><ScrollArea className="min-h-0 flex-1 rounded-md border p-4"><div className="mb-4 rounded-md bg-muted p-3 whitespace-pre-wrap"><div className="mb-1 text-xs text-muted-foreground">初始任务</div>{task.content}</div>{events.map((event) => <div key={event.id} className="mb-3 rounded-md border p-3"><div className="mb-1 text-xs text-muted-foreground">{event.kind} · {dayjs(event.time).format("HH:mm:ss")}</div><pre className="whitespace-pre-wrap break-words font-sans text-sm">{event.text}</pre></div>)}</ScrollArea><div className="flex gap-2"><Textarea value={message} onChange={(event) => setMessage(event.target.value)} placeholder="继续向任务发送消息…" /><Button disabled={sending || task.status !== "processing"} onClick={() => void submitMessage()}><Send className="size-4" /></Button></div></TabsContent>
      <TabsContent value="files" className="min-h-0 flex-1"><Card className="h-full"><CardHeader><CardTitle className="flex items-center gap-2 text-sm"><Input value={workspacePath} onChange={(event) => setWorkspacePath(event.target.value)} /><Button size="icon" variant="outline" onClick={() => void getUserTaskFiles(taskId, workspacePath).then(setFileData)}><RefreshCw /></Button></CardTitle></CardHeader><CardContent><ScrollArea className="h-[55vh]">{fileData?.is_dir ? fileEntries.map((entry, index) => { const name = String(entry.name || entry.path || `entry-${index}`); return <button key={name} className="block w-full rounded px-2 py-1 text-left hover:bg-muted" onClick={() => setWorkspacePath(`${workspacePath.replace(/\/$/, "")}/${name}`)}>{name}</button> }) : <pre className="whitespace-pre-wrap text-sm">{fileData?.content || ""}</pre>}</ScrollArea></CardContent></Card></TabsContent>
      <TabsContent value="terminal" className="min-h-0 flex-1"><Card><CardHeader><CardTitle className="flex gap-2 text-sm"><Input value={terminalId} onChange={(event) => setTerminalId(event.target.value)} placeholder="可选：已有 terminal_id" /><Button onClick={() => { setTerminalOutput(""); setTerminalOpen((value) => !value) }}>{terminalOpen ? "断开" : "连接"}</Button></CardTitle></CardHeader><CardContent><pre className="h-[45vh] overflow-auto rounded bg-black p-3 text-xs text-green-300">{terminalOutput}</pre><div className="mt-2 flex gap-2"><Input value={terminalInput} onChange={(event) => setTerminalInput(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") { (window as Window & { __taskTerminalSocket?: WebSocket }).__taskTerminalSocket?.send(`${terminalInput}\r`); setTerminalInput("") } }} /><Button onClick={() => { (window as Window & { __taskTerminalSocket?: WebSocket }).__taskTerminalSocket?.send(`${terminalInput}\r`); setTerminalInput("") }}>发送</Button></div></CardContent></Card></TabsContent>
      <TabsContent value="logs" className="min-h-0 flex-1"><div className="grid h-full gap-3 md:grid-cols-2"><ScrollArea className="rounded-md border p-2">{logs.map((log) => <button key={String(log.id)} className="block w-full rounded border-b p-2 text-left hover:bg-muted" onClick={() => void getUserTaskLog(taskId, log.id).then(setSelectedLog)}><div className="text-sm">{String(log.request_path || log.model || `#${log.id}`)}</div><div className="text-xs text-muted-foreground">{log.status_code || ""} · {log.total_tokens || 0} tokens</div></button>)}</ScrollArea><pre className="overflow-auto rounded-md border p-3 text-xs">{selectedLog ? JSON.stringify(selectedLog, null, 2) : "选择一条日志查看详情"}</pre></div></TabsContent>
      <TabsContent value="settings"><div className="grid gap-4 sm:grid-cols-2"><Card><CardHeader><CardTitle className="text-sm">Token 用量</CardTitle></CardHeader><CardContent>{stats.total_tokens} total · {stats.input_tokens} input · {stats.output_tokens} output</CardContent></Card><Card><CardHeader><CardTitle className="text-sm">Task API Key</CardTitle></CardHeader><CardContent className="space-y-3"><div className="font-mono text-sm">{task.api_key?.key_masked || "未签发"}</div><div className="flex gap-2"><Button variant="outline" onClick={() => void action(() => rotateUserTaskKey(taskId), "Task Key 已轮换并下发运行时")}><RotateCw className="size-4" />轮换</Button><Button variant="destructive" onClick={() => void action(() => disableUserTaskKey(taskId), "Task Key 已停用")}>停用</Button></div></CardContent></Card></div></TabsContent>
    </Tabs>
  </div>
}
