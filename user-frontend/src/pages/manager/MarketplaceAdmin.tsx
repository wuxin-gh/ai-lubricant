import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Plus, RefreshCw, Upload, Download, Trash2, MessageCircle, FileJson } from "lucide-react"
import { AdminPage } from "@/components/manager/platform-page"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Empty } from "@/components/ui/empty"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { EmbeddedAgentChat } from "@/components/console/agent/embedded-agent-chat"
import { NodeVersionEditor } from "@/components/marketplace/NodeVersionEditor"
import { UnifiedProviderModal } from "./platform/Channels"
import {
  deleteMarketplaceItem,
  exportMarketplace,
  fetchExportableChannels,
  fetchMarketplaceCatalog,
  fetchMarketplaceManifest,
  fetchMarketplaceStatus,
  importMarketplace,
  importCurrentChannelTemplates,
  refreshMarketplaceCache,
  upsertMarketplaceItem,
  type ExportableChannel,
  type MarketplaceItem,
  type MarketplaceManifest,
  type MarketplaceModule,
  type MarketplaceStatus,
} from "@/api/marketplaceAdmin"
import { toast } from "sonner"

type EditMode = "mcp-remote" | "mcp-stdio" | "plugin" | "skill" | "prompt"

export default function MarketplaceAdmin() {
  // status 三态：undefined=探测中，null=不可管理/探测失败，对象=可管理。
  // 管理页要求 writable（服务端配了 github_token）；只配仓库地址时市场可看但不可管。
  const [status, setStatus] = useState<MarketplaceStatus | null | undefined>(undefined)
  const [module, setModule] = useState<MarketplaceModule>("mcp")
  const [items, setItems] = useState<MarketplaceItem[]>([])
  const [loading, setLoading] = useState(false)
  const [query, setQuery] = useState("")

  const [editOpen, setEditOpen] = useState(false)
  const [editItem, setEditItem] = useState<MarketplaceManifest | null>(null)
  const [editMode, setEditMode] = useState<EditMode>("mcp-remote")

  // 渠道模板与节点版本用专用编辑器，不走通用 EditDialog。
  const [channelEditOpen, setChannelEditOpen] = useState(false)
  const [channelEditItem, setChannelEditItem] = useState<MarketplaceManifest | null>(null)
  const [nodeEditOpen, setNodeEditOpen] = useState(false)
  const [nodeEditItem, setNodeEditItem] = useState<MarketplaceManifest | null>(null)

  const [importOpen, setImportOpen] = useState(false)
  const [importText, setImportText] = useState("")
  const importFileRef = useRef<HTMLInputElement>(null)
  const [draggingImportFile, setDraggingImportFile] = useState(false)

  const [assistantOpen, setAssistantOpen] = useState(false)

  // 「从当前平台导入」多选弹框：拉当前渠道清单、勾选、只发布选中项到 GitHub。
  const [importChannelsOpen, setImportChannelsOpen] = useState(false)

  const readImportFile = async (file: File | undefined) => {
    if (!file) return
    if (file.size > 10 * 1024 * 1024) {
      toast.error("导入文件不能超过 10MB")
      return
    }
    try {
      const text = await file.text()
      if (!text.trim()) throw new Error("文件为空")
      setImportText(text)
      toast.success(`已读取 ${file.name}`)
    } catch (err) {
      toast.error(`读取文件失败：${String(err)}`)
    }
  }

  useEffect(() => {
    let cancelled = false
    fetchMarketplaceStatus()
      .then((st) => { if (!cancelled) setStatus(st.writable ? st : null) })
      .catch(() => { if (!cancelled) setStatus(null) })
    return () => { cancelled = true }
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const cat = await fetchMarketplaceCatalog(module, query)
      setItems(cat.items || [])
    } catch (err) {
      toast.error(String(err))
    } finally {
      setLoading(false)
    }
  }, [module, query])

  // 只有启用后才拉目录，避免未配置时刷一片 404 错误提示。
  useEffect(() => { if (status) void load() }, [status, load])

  const handleCreate = () => {
    if (module === "channels") {
      setChannelEditItem(null)
      setChannelEditOpen(true)
      return
    }
    if (module === "node-versions") {
      setNodeEditItem(null)
      setNodeEditOpen(true)
      return
    }
    setEditItem(null)
    setEditMode(module === "mcp" ? "mcp-remote" : module === "plugins" ? "plugin" : module === "prompts" ? "prompt" : "skill")
    setEditOpen(true)
  }

  const handleEdit = async (item: MarketplaceItem) => {
    try {
      const manifest = await fetchMarketplaceManifest(module, item.id!)
      if (module === "channels") {
        setChannelEditItem(manifest)
        setChannelEditOpen(true)
        return
      }
      if (module === "node-versions") {
        setNodeEditItem(manifest)
        setNodeEditOpen(true)
        return
      }
      setEditItem(manifest)
      const resType = manifest.resource?.type as string
      if (module === "mcp") {
        setEditMode(resType === "stdio_mcp" ? "mcp-stdio" : "mcp-remote")
      } else {
        setEditMode(module === "plugins" ? "plugin" : module === "prompts" ? "prompt" : "skill")
      }
      setEditOpen(true)
    } catch (err) {
      toast.error(String(err))
    }
  }

  const handleSave = async (manifest: MarketplaceManifest) => {
    try {
      await upsertMarketplaceItem(module, manifest)
      toast.success("已保存")
      setEditOpen(false)
      void load()
    } catch (err: any) {
      const detail = err?.message || String(err)
      if (detail.includes("errors")) {
        toast.error("校验失败，请检查字段", { description: detail })
      } else {
        toast.error(String(err))
      }
    }
  }

  const handleChannelSave = async (manifest: MarketplaceManifest) => {
    try {
      await upsertMarketplaceItem("channels", manifest)
      toast.success("渠道模板已保存")
      setChannelEditOpen(false)
      void load()
    } catch (err: any) {
      toast.error("渠道模板校验失败，请检查完整配置", { description: err?.message || String(err) })
    }
  }

  const handleNodeVersionSave = async (manifest: MarketplaceManifest) => {
    try {
      await upsertMarketplaceItem("node-versions", manifest)
      toast.success("节点版本已发布")
      setNodeEditOpen(false)
      void load()
    } catch (err: any) {
      toast.error("节点版本校验失败，请检查发行信息", { description: err?.message || String(err) })
    }
  }


  const handleDelete = async (item: MarketplaceItem, hard: boolean) => {
    if (!confirm(`确认${hard ? "硬删除" : "隐藏"}「${item.display_name || item.name}」？`)) return
    try {
      await deleteMarketplaceItem(module, item.id!, hard)
      toast.success(hard ? "已删除" : "已隐藏")
      void load()
    } catch (err) {
      toast.error(String(err))
    }
  }

  // 取消隐藏：读回完整 manifest，把 status 改成 published 再 upsert。
  // 隐藏只改索引行的 status，manifest 本身不动，所以这里能原样恢复。
  const handleUnhide = async (item: MarketplaceItem) => {
    try {
      const manifest = await fetchMarketplaceManifest(module, item.id!)
      await upsertMarketplaceItem(module, { ...manifest, status: "published" })
      toast.success("已恢复显示")
      void load()
    } catch (err) {
      toast.error(String(err))
    }
  }

  const handleImportCurrentChannels = () => {
    setImportChannelsOpen(true)
  }

  const handleExport = async () => {
    try {
      const data = await exportMarketplace(module)
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" })
      const url = URL.createObjectURL(blob)
      const a = document.createElement("a")
      a.href = url
      a.download = `marketplace-${module}-${Date.now()}.json`
      a.click()
      URL.revokeObjectURL(url)
    } catch (err) {
      toast.error(String(err))
    }
  }

  const handleImport = async (mode: "merge" | "replace") => {
    try {
      const body = JSON.parse(importText)
      const res = await importMarketplace(body, mode)
      toast.success(`导入完成：写入 ${res.count} 条，删除 ${res.deleted.length} 条，失败 ${res.failed.length} 条`, {
        description: res.failed.length ? `失败：${res.failed.map(f => f.id).join(", ")}` : undefined,
      })
      setImportOpen(false)
      setImportText("")
      void load()
    } catch (err) {
      toast.error(String(err))
    }
  }

  if (status === undefined) return <Spinner />

  if (status === null) {
    return (
      <AdminPage title="市场管理" description="管理 MCP / 插件 / Skill / 项目提示词 / 渠道模板 / 节点版本市场资源（GitHub 代管）">
        <Empty>
          <div className="text-base font-medium">市场管理未启用</div>
          <div className="text-sm text-muted-foreground">
            浏览市场只需在服务端 <code className="font-mono">env.ini</code> 的{" "}
            <code className="font-mono">[marketplace]</code> 段填一行仓库地址（
            <code className="font-mono">repo_url = https://github.com/owner/repo</code>）；
            要在这里新建/导入/删除资源，还需补上 <code className="font-mono">github_token</code>
            （Contents 读写权限）后重启服务。
          </div>
        </Empty>
      </AdminPage>
    )
  }

  return (
    <AdminPage
      title="市场管理"
      description={
        <span>
          管理 MCP / 插件 / Skill / 项目提示词 / 渠道模板 / 节点版本市场资源（GitHub 代管）。当前仓库：
          {status.repo_url ? (
            <a href={status.repo_url} target="_blank" rel="noopener noreferrer" className="font-mono underline">
              {status.owner}/{status.repo}
            </a>
          ) : (
            <span className="font-mono">-</span>
          )}
          <span className="text-muted-foreground"> @ {status.branch}</span>
        </span>
      }
    >
      <div className="space-y-4">
        <Tabs value={module} onValueChange={(v) => setModule(v as MarketplaceModule)}>
          <div className="flex items-center justify-between">
            <TabsList>
              <TabsTrigger value="mcp">MCP ({items.filter((i) => i.module === "mcp" || module === "mcp").length})</TabsTrigger>
              <TabsTrigger value="plugins">插件 ({items.filter((i) => i.module === "plugins" || module === "plugins").length})</TabsTrigger>
              <TabsTrigger value="skills">Skill ({items.filter((i) => i.module === "skills" || module === "skills").length})</TabsTrigger>
              <TabsTrigger value="prompts">项目提示词 ({items.filter((i) => i.module === "prompts" || module === "prompts").length})</TabsTrigger>
              <TabsTrigger value="channels">渠道模板 ({items.filter((i) => i.module === "channels" || module === "channels").length})</TabsTrigger>
              <TabsTrigger value="node-versions">节点版本 ({items.filter((i) => i.module === "node-versions" || module === "node-versions").length})</TabsTrigger>
            </TabsList>
            <div className="flex gap-2">
              <Input placeholder="搜索..." value={query} onChange={(e) => setQuery(e.target.value)} className="w-48" />
              {module === "channels" && <Button size="sm" variant="outline" onClick={() => void handleImportCurrentChannels()}>从当前平台导入</Button>}
              <Button size="sm" variant="outline" onClick={() => { refreshMarketplaceCache(); void load() }}><RefreshCw className="h-4 w-4" /></Button>
              <Button size="sm" variant="outline" onClick={() => setImportOpen(true)}><Upload className="h-4 w-4" /></Button>
              <Button size="sm" variant="outline" onClick={handleExport}><Download className="h-4 w-4" /></Button>
              <Button size="sm" onClick={handleCreate}><Plus className="h-4 w-4 mr-1" />{module === "node-versions" ? "上传新版本" : "新建"}</Button>
            </div>
          </div>
        </Tabs>

        {loading && <Spinner />}
        {!loading && items.length === 0 && (
          <Empty>
            <div className="text-base font-medium">暂无资源</div>
            <div className="text-sm text-muted-foreground">点击「新建」添加第一条市场资源，或用「导入」批量写入</div>
          </Empty>
        )}
        {!loading && items.length > 0 && (
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {items.map((item) => (
              <Card key={item.id} className="hover:shadow-md transition-shadow">
                <CardContent className="p-4 space-y-3">
                  <div className="flex items-start justify-between">
                    <div className="flex-1 min-w-0">
                      <div className="font-semibold truncate">{item.display_name || item.name}</div>
                      <div className="text-xs text-muted-foreground">{item.publisher}</div>
                    </div>
                    <Badge variant={item.status === "published" ? "default" : "secondary"}>{item.status || "published"}</Badge>
                  </div>
                  <div className="text-sm text-muted-foreground line-clamp-2">{item.summary}</div>
                  <div className="flex flex-wrap gap-1">
                    {(item.tags || []).slice(0, 3).map((t) => (
                      <Badge key={t} variant="outline" className="text-xs">{t}</Badge>
                    ))}
                  </div>
                  <div className="flex gap-2 pt-2">
                    <Button size="sm" variant="outline" onClick={() => void handleEdit(item)}>编辑</Button>
                    {item.status === "hidden" ? (
                      <Button size="sm" variant="outline" onClick={() => void handleUnhide(item)}>恢复</Button>
                    ) : (
                      <Button size="sm" variant="ghost" onClick={() => void handleDelete(item, false)}>隐藏</Button>
                    )}
                    <Button size="sm" variant="ghost" className="text-destructive" onClick={() => void handleDelete(item, true)}><Trash2 className="h-3 w-3" /></Button>
                  </div>
                </CardContent>
              </Card>
            ))}
          </div>
        )}
      </div>

      {editOpen && (
        <EditDialog
          open={editOpen}
          onOpenChange={setEditOpen}
          mode={editMode}
          item={editItem}
          onSave={handleSave}
        />
      )}

      {channelEditOpen && (
        <UnifiedProviderModal
          open={channelEditOpen}
          mode="create"
          templateMode
          templateManifest={channelEditItem as never}
          onClose={() => setChannelEditOpen(false)}
          onSaveTemplate={async (manifest) => { await handleChannelSave(manifest as MarketplaceManifest) }}
        />
      )}

      {nodeEditOpen && (
        <NodeVersionEditor
          open={nodeEditOpen}
          onOpenChange={setNodeEditOpen}
          item={nodeEditItem as never}
          onSave={handleNodeVersionSave as (manifest: Record<string, any>) => Promise<void>}
        />
      )}

      {importOpen && (
        <Dialog open={importOpen} onOpenChange={setImportOpen}>
          <DialogContent className="max-w-2xl">
            <DialogHeader><DialogTitle>导入市场资源</DialogTitle></DialogHeader>
            <div className="space-y-4">
              <Textarea placeholder="粘贴 JSON（单条 manifest / 数组 / 完整 export 包）" value={importText} onChange={(e) => setImportText(e.target.value)} rows={12} className="font-mono text-sm" />
              <input ref={importFileRef} type="file" accept=".json,application/json" className="hidden" onChange={(e) => { void readImportFile(e.target.files?.[0]); e.currentTarget.value = "" }} />
              <button type="button" className={`flex w-full flex-col items-center justify-center gap-1 rounded-md border border-dashed p-5 text-sm ${draggingImportFile ? "border-primary bg-primary/5" : "hover:bg-muted/50"}`} onClick={() => importFileRef.current?.click()} onDragOver={(e) => { e.preventDefault(); setDraggingImportFile(true) }} onDragLeave={() => setDraggingImportFile(false)} onDrop={(e) => { e.preventDefault(); setDraggingImportFile(false); void readImportFile(e.dataTransfer.files?.[0]) }}>
                <FileJson className="h-5 w-5 text-muted-foreground" />
                <span>点击选择 JSON 文件，或拖拽文件到这里</span>
                <span className="text-xs text-muted-foreground">最大 10MB；读取后仍可编辑内容</span>
              </button>
              <div className="flex gap-2 justify-end">
                <Button variant="outline" onClick={() => void handleImport("merge")}>Merge 导入</Button>
                <Button variant="destructive" onClick={() => void handleImport("replace")}>Replace 替换</Button>
              </div>
            </div>
          </DialogContent>
        </Dialog>
      )}

      {importChannelsOpen && (
        <ImportCurrentChannelsDialog
          open={importChannelsOpen}
          onOpenChange={setImportChannelsOpen}
          onDone={() => void load()}
        />
      )}

      <EmbeddedAgentChat open={assistantOpen} onOpenChange={setAssistantOpen} />
      <Button type="button" size="icon" className="fixed bottom-6 right-6 z-50 h-12 w-12 rounded-full shadow-lg" onClick={() => setAssistantOpen((value) => !value)} aria-label="打开市场 Agent 助手"><MessageCircle className="h-5 w-5" /></Button>
    </AdminPage>
  )
}

/**
 * 「从当前平台导入」多选弹框：拉当前平台可导出渠道、勾选、只发布选中项到市场仓库。
 * 默认勾选「未在市场发布过」的渠道；已发布的默认不勾选，避免误覆盖。
 */
function ImportCurrentChannelsDialog({
  open,
  onOpenChange,
  onDone,
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  onDone: () => void
}) {
  const [channels, setChannels] = useState<ExportableChannel[]>([])
  const [loading, setLoading] = useState(false)
  const [publishing, setPublishing] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [query, setQuery] = useState("")
  const [onlyUnpublished, setOnlyUnpublished] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const resp = await fetchExportableChannels()
      const items = resp.items || []
      setChannels(items)
      // 默认勾选未发布的；已发布的不勾（避免误覆盖）。
      setSelected(new Set(items.filter((item) => !item.published).map((item) => item.provider)))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "加载渠道清单失败")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (open) void load()
  }, [open, load])

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    return channels.filter((item) => {
      if (onlyUnpublished && item.published) return false
      if (!q) return true
      return JSON.stringify(item).toLowerCase().includes(q)
    })
  }, [channels, query, onlyUnpublished])

  const visibleSelected = filtered.filter((item) => selected.has(item.provider)).length
  const allVisibleSelected = filtered.length > 0 && visibleSelected === filtered.length

  const toggle = (provider: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(provider)) next.delete(provider)
      else next.add(provider)
      return next
    })
  }
  const toggleAllVisible = () => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (allVisibleSelected) {
        filtered.forEach((item) => next.delete(item.provider))
      } else {
        filtered.forEach((item) => next.add(item.provider))
      }
      return next
    })
  }

  const publish = async () => {
    if (selected.size === 0) {
      toast.error("请至少选择一个渠道")
      return
    }
    setPublishing(true)
    try {
      const result = await importCurrentChannelTemplates(Array.from(selected))
      toast.success(`已发布 ${result.written.length} 个渠道模板`, {
        description: result.failed.length
          ? `失败 ${result.failed.length} 个：${result.failed.map((item) => item.provider).join(", ")}`
          : undefined,
      })
      onOpenChange(false)
      onDone()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "发布失败")
    } finally {
      setPublishing(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] w-[92vw] max-w-3xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>从当前平台导入渠道模板</DialogTitle>
          <p className="text-xs text-muted-foreground">
            勾选要发布的渠道，确认后只把所选渠道的<strong>基础配置</strong>（不含账号、密钥、Token、Cookie）写入市场仓库。已发布的默认不勾选。
          </p>
        </DialogHeader>
        <div className="flex flex-wrap items-center gap-2">
          <Input placeholder="搜索渠道名称/类型/地址" value={query} onChange={(e) => setQuery(e.target.value)} className="max-w-sm" />
          <label className="flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
            <Checkbox checked={onlyUnpublished} onCheckedChange={(v) => setOnlyUnpublished(v === true)} />
            只看未发布
          </label>
          <Button size="sm" variant="outline" onClick={() => void load()} disabled={loading}>重新加载</Button>
          <div className="ml-auto flex items-center gap-3">
            <Checkbox checked={allVisibleSelected} onCheckedChange={() => toggleAllVisible()} />
            <span className="text-xs text-muted-foreground">全选当前视图（已选 {selected.size}）</span>
          </div>
        </div>
        {loading ? (
          <div className="flex justify-center py-10"><Spinner /></div>
        ) : filtered.length === 0 ? (
          <Empty><div className="text-sm">没有匹配的渠道</div></Empty>
        ) : (
          <div className="max-h-[55vh] overflow-y-auto rounded-md border">
            {filtered.map((item) => {
              const checked = selected.has(item.provider)
              return (
                <label key={item.provider} className={`flex cursor-pointer items-center gap-3 border-b px-3 py-2 text-sm last:border-b-0 ${checked ? "bg-primary/5" : "hover:bg-muted/50"}`}>
                  <Checkbox checked={checked} onCheckedChange={() => toggle(item.provider)} />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="truncate font-medium">{item.display_name}</span>
                      <Badge variant="outline" className="text-[10px]">{item.builtin_type}</Badge>
                      {item.published && <Badge variant="secondary" className="text-[10px]">已发布</Badge>}
                      {!item.enabled && <Badge variant="outline" className="text-[10px]">停用</Badge>}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">{item.provider} · {item.base_url || "-"}</div>
                  </div>
                </label>
              )
            })}
          </div>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
          <Button onClick={() => void publish()} disabled={publishing || selected.size === 0}>
            {publishing ? "发布中..." : `发布 ${selected.size} 个渠道模板`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function EditDialog({
  open,
  onOpenChange,
  mode,
  item,
  onSave,
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  mode: EditMode
  item: MarketplaceManifest | null
  onSave: (manifest: MarketplaceManifest) => Promise<void>
}) {
  const [form, setForm] = useState<Record<string, any>>(item || {})

  useEffect(() => {
    if (!item) {
      const base: Record<string, any> = {
        id: "",
        name: "",
        display_name: "",
        summary: "",
        publisher: "",
        category: "custom",
        tags: [],
        version: "latest",
        status: "published",
        resource: {},
      }
      if (mode === "mcp-remote") {
        base.kind = "mcp"
        base.resource = { type: "remote_mcp", transport: "sse", url: "" }
      } else if (mode === "mcp-stdio") {
        base.kind = "mcp"
        base.resource = { type: "stdio_mcp", command: "npx", args: [] }
      } else if (mode === "plugin") {
        base.kind = "editor_plugin"
        base.download_url = ""
        base.resource = { type: "editor_plugin", provider: "claude", package_format: "tar", entry: ".claude-plugin/marketplace.json" }
      } else if (mode === "prompt") {
        base.kind = "project_prompt"
        base.resource = {
          type: "project_prompt",
          content: "",
          providers: ["claude", "codex", "opencode"],
          target_files: ["CLAUDE.md", "AGENTS.md"],
        }
      } else {
        base.kind = "skill"
        base.source_url = ""
        base.resource = { type: "skill_package", source: "github", url: "", entry: "SKILL.md", ref: "main" }
      }
      setForm(base)
    } else {
      setForm(item)
    }
  }, [item, mode])

  const handleSubmit = () => {
    onSave(form as MarketplaceManifest)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl max-h-[80vh] overflow-y-auto">
        <DialogHeader><DialogTitle>{item ? "编辑资源" : "新建资源"}</DialogTitle></DialogHeader>
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-4">
            <div>
              <Label>ID *</Label>
              <Input value={form.id || ""} onChange={(e) => setForm({ ...form, id: e.target.value })} placeholder="publisher.name" />
            </div>
            <div>
              <Label>Name *</Label>
              <Input value={form.name || ""} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </div>
          </div>
          <div>
            <Label>Display Name *</Label>
            <Input value={form.display_name || ""} onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
          </div>
          <div>
            <Label>Summary *</Label>
            <Input value={form.summary || ""} onChange={(e) => setForm({ ...form, summary: e.target.value })} />
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <Label>Publisher</Label>
              <Input value={form.publisher || ""} onChange={(e) => setForm({ ...form, publisher: e.target.value })} />
            </div>
            <div>
              <Label>Category</Label>
              <Input value={form.category || ""} onChange={(e) => setForm({ ...form, category: e.target.value })} />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <Label>Version</Label>
              <Input value={form.version || ""} onChange={(e) => setForm({ ...form, version: e.target.value })} />
            </div>
            <div>
              <Label>Status</Label>
              <Select value={form.status || "published"} onValueChange={(v) => setForm({ ...form, status: v })}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="published">published</SelectItem>
                  <SelectItem value="hidden">hidden</SelectItem>
                  <SelectItem value="draft">draft</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          {mode === "mcp-remote" && (
            <>
              <div>
                <Label>URL * (HTTPS)</Label>
                <Input value={form.resource?.url || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, url: e.target.value } })} placeholder="https://mcp.example.com/mcp" />
              </div>
              <div>
                <Label>Transport</Label>
                <Select value={form.resource?.transport || "sse"} onValueChange={(v) => setForm({ ...form, resource: { ...form.resource, transport: v } })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="sse">sse</SelectItem>
                    <SelectItem value="streamable-http">streamable-http</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </>
          )}

          {mode === "mcp-stdio" && (
            <>
              <div>
                <Label>Command *</Label>
                <Input value={form.resource?.command || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, command: e.target.value } })} placeholder="npx" />
              </div>
              <div>
                <Label>Args (JSON 数组)</Label>
                <Input value={JSON.stringify(form.resource?.args || [])} onChange={(e) => { try { setForm({ ...form, resource: { ...form.resource, args: JSON.parse(e.target.value) } }) } catch { /**/ } }} placeholder='["-y", "@package/name"]' />
              </div>
            </>
          )}

          {mode === "plugin" && (
            <>
              <div>
                <Label>Download URL * (HTTPS)</Label>
                <Input value={form.download_url || ""} onChange={(e) => setForm({ ...form, download_url: e.target.value })} placeholder="https://github.com/user/repo/archive/refs/heads/main.tar.gz" />
              </div>
              <div>
                <Label>Provider</Label>
                <Input value={form.resource?.provider || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, provider: e.target.value } })} placeholder="claude" />
              </div>
            </>
          )}

          {mode === "skill" && (
            <>
              <div>
                <Label>Source URL (HTTPS)</Label>
                <Input value={form.source_url || form.resource?.url || ""} onChange={(e) => setForm({ ...form, source_url: e.target.value, resource: { ...form.resource, url: e.target.value } })} placeholder="https://github.com/user/repo" />
              </div>
              <div className="grid grid-cols-2 gap-4">
                <div>
                  <Label>Path (optional)</Label>
                  <Input value={form.resource?.path || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, path: e.target.value } })} placeholder="skills" />
                </div>
                <div>
                  <Label>Ref</Label>
                  <Input value={form.resource?.ref || "main"} onChange={(e) => setForm({ ...form, resource: { ...form.resource, ref: e.target.value } })} />
                </div>
              </div>
            </>
          )}

          {mode === "prompt" && (
            <>
              <div>
                <Label>提示词内容（Markdown）*</Label>
                <Textarea
                  rows={14}
                  className="font-mono text-xs"
                  value={form.resource?.content || ""}
                  onChange={(e) => setForm({ ...form, resource: { ...form.resource, content: e.target.value } })}
                />
              </div>
              <div>
                <Label>适用编辑器</Label>
                <div className="mt-2 flex flex-wrap gap-3">
                  {["claude", "codex", "opencode"].map((provider) => {
                    const providers = Array.isArray(form.resource?.providers) ? form.resource.providers : []
                    return (
                      <label key={provider} className="flex items-center gap-2 text-sm">
                        <input
                          type="checkbox"
                          checked={providers.includes(provider)}
                          onChange={(event) => setForm({
                            ...form,
                            resource: {
                              ...form.resource,
                              providers: event.target.checked
                                ? [...providers, provider]
                                : providers.filter((value: string) => value !== provider),
                            },
                          })}
                        />
                        {provider}
                      </label>
                    )
                  })}
                </div>
              </div>
            </>
          )}

          <div className="pt-4 flex justify-end gap-2">
            <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
            <Button onClick={handleSubmit}>保存</Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
