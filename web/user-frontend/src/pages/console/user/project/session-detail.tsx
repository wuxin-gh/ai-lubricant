import { useEffect, useState } from "react"
import { ArrowLeft, MessageSquare, RefreshCw } from "lucide-react"
import { Link, useParams } from "react-router-dom"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Spinner } from "@/components/ui/spinner"
import { getEditorDetail, type EditorSession } from "@/api/editorClient"

export default function EditorSessionDetailPage() {
  const { editorId = "", sessionId = "" } = useParams<{ editorId: string; sessionId: string }>()
  const [session, setSession] = useState<EditorSession | null>(null)
  const [editorName, setEditorName] = useState("")
  const [provider, setProvider] = useState("")
  const [loading, setLoading] = useState(true)

  const load = async () => {
    setLoading(true)
    try {
      const editor = await getEditorDetail(editorId)
      const found = (editor.sessions || []).find((item) => item.id === sessionId)
      if (!found) throw new Error("Session 不存在或不属于当前编辑器")
      setSession(found)
      setEditorName(editor.name || editor.id)
      setProvider(editor.provider)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "加载 session 详情失败")
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { void load() }, [editorId, sessionId])

  if (loading) return <div className="flex h-full items-center justify-center"><Spinner /></div>
  if (!session) return <div className="flex h-full items-center justify-center"><Card><CardContent className="py-10 text-center">Session 不存在</CardContent></Card></div>

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-hidden p-4 md:p-6">
      <header className="flex items-center justify-between">
        <div>
          <Button variant="ghost" size="sm" asChild><Link to={`/console/editor/${editorId}`}><ArrowLeft className="size-4" />返回编辑器</Link></Button>
          <h1 className="mt-2 flex items-center gap-2 text-2xl font-semibold"><MessageSquare className="size-5" />Session 详情</h1>
          <p className="text-sm text-muted-foreground">{editorName} · {provider} · {session.id}</p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void load()}><RefreshCw className="size-4" />刷新</Button>
      </header>
      <Card className="flex min-h-0 flex-1 flex-col">
        <CardHeader>
          <div className="flex items-center gap-2"><CardTitle className="text-base">当前会话工作区</CardTitle><Badge variant={session.status === "active" ? "default" : "outline"}>{session.status}</Badge></div>
          <p className="text-sm text-muted-foreground">模型：{session.model || "默认模型"} · provider 对话状态独立于任务系统。</p>
        </CardHeader>
        <CardContent className="flex min-h-0 flex-1 items-center justify-center"><div className="max-w-xl rounded-lg bg-muted/50 p-8 text-center text-sm text-muted-foreground">这里是 editor session 专属详情工作区。后续接入 editor runtime adapter、消息历史、文件、终端和发送消息能力；当前不会伪造 taskId 或复用任务流。</div></CardContent>
      </Card>
    </div>
  )
}
