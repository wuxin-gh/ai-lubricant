import { useEffect, useState } from "react"
import { Play } from "lucide-react"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Spinner } from "@/components/ui/spinner"
import MultiSelect from "@/components/console/editor/multi-select"
import { createProjectEditorSession, fetchGatewayModels, type GatewayModelOption } from "@/api/editorClient"
import type { EditorInstance, EditorSession, ParentKeyItem } from "@/api/editorClient"

/**
 * 创建任务（原「预注册编辑器会话」）。一个任务 = 一个独立 provider 对话状态 + 一把
 * 派生 API Key，共享编辑器的项目/分支/节点/工具配置。
 *
 * 关键点：
 * - 可用模型取网关真实模型目录 /v1/models（fetchGatewayModels），不读团队模型表——后者
 *   常为空，会导致模型列表空白选不了。
 * - 模型用下拉多选，选中的即该任务可切换的模型集合；当前激活模型取第一个。
 * - 限额（请求数 / 总 token）收进「高级参数」折叠区，文案明确这是 API Key 的可用次数。
 */
export default function CreateTaskDialog({
  open,
  onOpenChange,
  projectId,
  editor,
  parentKeys,
  onCreated,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  projectId: string
  editor: EditorInstance
  parentKeys: ParentKeyItem[]
  onCreated: (session: EditorSession) => void
}) {
  const [parentKeyId, setParentKeyId] = useState("")
  const [models, setModels] = useState<GatewayModelOption[]>([])
  const [modelsLoading, setModelsLoading] = useState(false)
  const [selectedModels, setSelectedModels] = useState<string[]>([])
  const [taskContent, setTaskContent] = useState("")
  const [showAdvanced, setShowAdvanced] = useState(false)
  const [maxRequests, setMaxRequests] = useState("")
  const [maxTotalTokens, setMaxTotalTokens] = useState("")
  const [expiresAt, setExpiresAt] = useState("")
  const [expectedClientId, setExpectedClientId] = useState("")
  const [submitting, setSubmitting] = useState(false)

  // 打开时加载网关模型目录；弹框复用同一实例，models 缓存避免重复请求。
  useEffect(() => {
    if (!open) return
    setParentKeyId(parentKeys[0] ? String(parentKeys[0].id) : "")
    setTaskContent("")
    setShowAdvanced(false)
    setMaxRequests("")
    setMaxTotalTokens("")
    setExpiresAt("")
    setExpectedClientId("")
    if (models.length === 0 && !modelsLoading) {
      setModelsLoading(true)
      fetchGatewayModels()
        .then((options) => {
          setModels(options)
          setSelectedModels(options.slice(0, 1).map((item) => item.value))
        })
        .catch(() => setModels([]))
        .finally(() => setModelsLoading(false))
    } else {
      setSelectedModels((current) => (current.length ? current : models.slice(0, 1).map((item) => item.value)))
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, parentKeys])

  async function submit() {
    if (!parentKeyId) {
      toast.error("请选择父 API Key")
      return
    }
    if (editor.provider === "codex" && (!expectedClientId.trim() || !taskContent.trim())) {
      toast.error("Codex 任务需要预注册 installation_id 和任务内容")
      return
    }
    setSubmitting(true)
    try {
      const session = await createProjectEditorSession(projectId, editor.id, {
        parent_api_key_id: Number(parentKeyId),
        ...(selectedModels.length ? { models: selectedModels, model: selectedModels[0] } : {}),
        ...((maxRequests || maxTotalTokens) ? {
          usage_limit: {
            ...(maxRequests ? { max_requests: Number(maxRequests) } : {}),
            ...(maxTotalTokens ? { max_total_tokens: Number(maxTotalTokens) } : {}),
          },
        } : {}),
        ...(expiresAt ? { expires_at: new Date(expiresAt).getTime() / 1000 } : {}),
        ...(expectedClientId.trim() ? { expected_client_id: expectedClientId.trim() } : {}),
        ...(taskContent.trim() ? { first_content: taskContent } : {}),
      })
      onOpenChange(false)
      onCreated(session)
      toast.success("任务已创建")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "创建任务失败")
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] overflow-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>创建任务</DialogTitle>
        </DialogHeader>
        <div className="grid gap-4 py-2">
          <div className="rounded-md bg-muted/50 p-3 text-sm text-muted-foreground">
            任务继承 {editor.provider} 编辑器的项目、分支、节点和工具配置，但拥有独立的 provider 对话状态与独立的 API Key。
          </div>

          <div className="grid gap-2">
            <Label>父 API Key</Label>
            <select
              className="h-9 rounded-md border bg-background px-3 text-sm"
              value={parentKeyId}
              onChange={(event) => setParentKeyId(event.target.value)}
            >
              <option value="">选择可用的父 Key</option>
              {parentKeys.map((key) => (
                <option key={key.id} value={key.id}>
                  {key.name} · {key.source} · {key.key_masked}
                </option>
              ))}
            </select>
          </div>

          <div className="grid gap-2">
            <Label>可用模型</Label>
            <MultiSelect
              options={models}
              value={selectedModels}
              onChange={setSelectedModels}
              placeholder={modelsLoading ? "加载模型中…" : "选择该任务可切换的模型（可多选）"}
              emptyHint={modelsLoading ? "加载模型中…" : "暂无可用模型"}
            />
            <p className="text-xs text-muted-foreground">来自网关模型目录；运行时可在这些模型间切换，当前激活模型取第一个。</p>
          </div>

          <div className="grid gap-2">
            <Label>任务内容</Label>
            <Textarea
              className="min-h-28"
              value={taskContent}
              onChange={(event) => setTaskContent(event.target.value)}
              placeholder="本次任务要处理的内容（作为预注册的第一条消息）"
            />
          </div>

          {editor.provider === "codex" && (
            <div className="grid gap-2">
              <Label>Codex installation_id</Label>
              <Input
                value={expectedClientId}
                onChange={(event) => setExpectedClientId(event.target.value)}
                placeholder="来自 Codex 请求 metadata"
              />
            </div>
          )}

          <div className="rounded-md border">
            <button
              type="button"
              onClick={() => setShowAdvanced((current) => !current)}
              className="flex w-full items-center justify-between px-3 py-2 text-left text-sm font-medium hover:bg-muted/50"
            >
              <span>高级参数 · API Key 限额</span>
              <span className="text-xs text-muted-foreground">{showAdvanced ? "收起" : "展开"}</span>
            </button>
            {showAdvanced && (
              <div className="grid gap-3 border-t px-3 py-3 sm:grid-cols-2">
                <div className="grid gap-1.5">
                  <Label className="text-xs">API Key 最大请求次数</Label>
                  <Input type="number" min="1" value={maxRequests} onChange={(event) => setMaxRequests(event.target.value)} placeholder="不限制" />
                  <p className="text-[11px] text-muted-foreground">该任务派生 Key 的最大请求次数</p>
                </div>
                <div className="grid gap-1.5">
                  <Label className="text-xs">API Key 最大总 Token</Label>
                  <Input type="number" min="1" value={maxTotalTokens} onChange={(event) => setMaxTotalTokens(event.target.value)} placeholder="不限制" />
                  <p className="text-[11px] text-muted-foreground">该任务派生 Key 的最大累计 token</p>
                </div>
                <div className="grid gap-1.5 sm:col-span-2">
                  <Label className="text-xs">API Key 过期时间</Label>
                  <Input type="datetime-local" value={expiresAt} onChange={(event) => setExpiresAt(event.target.value)} />
                </div>
              </div>
            )}
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
          <Button onClick={() => void submit()} disabled={submitting}>
            {submitting ? <Spinner /> : <Play className="size-4" />} 创建
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
