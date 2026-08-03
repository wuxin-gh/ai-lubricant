import { useCallback, useEffect, useRef, useState } from "react"
import { useNavigate } from "react-router-dom"
import { Check, CirclePlus, Copy, Eye, Pencil, Plus, RefreshCw, Trash2 } from "lucide-react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Spinner } from "@/components/ui/spinner"
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from "@/components/ui/table"
import { useCommonData } from "@/components/console/data-provider"
import NodeTree from "@/components/console/editor/node-tree"
import { EditorResourcePicker } from "@/components/console/editor/resource-picker"
import { ProjectPromptSelector } from "@/components/console/editor/project-prompt-selector"
import { listAvailableMcp, type AvailableMcpItem } from "@/api/agentClient"
import { fetchSkillListing, fetchPluginListing, type SkillListItem, type PluginListItem } from "@/lib/agent-resources-api"
import { machineInfoLine, machineSpecsLine } from "@/pages/manager/platform/nodes/types"
import {
  createProjectEditor,
  deleteProjectEditor,
  duplicateProjectEditor,
  listProjectEditors,
  updateProjectEditor,
  type CreateEditorPayload,
  type EditorInstance,
  type EditorProvider,
  type UpdateEditorPayload,
} from "@/api/editorClient"

const PROVIDERS: Array<{ value: EditorProvider; label: string }> = [
  { value: "claude", label: "Claude Code" },
  { value: "codex", label: "Codex" },
  { value: "opencode", label: "OpenCode" },
]

type ConfigEntry = Record<string, unknown>

function configEntries(value: unknown): ConfigEntry[] {
  return Array.isArray(value) ? value.filter((item): item is ConfigEntry => Boolean(item && typeof item === "object")).map((item) => ({ ...item })) : []
}

/** 表格行用的节点信息串：机器 + 规格；无节点返回空。 */
function nodeInfoLine(editor: EditorInstance, nodes: ReturnType<typeof useCommonData>["nodes"]): string {
  const node = nodes.find((item) => item.node_id === editor.node_id)
  if (!node) return editor.node_id ? "节点未授权" : "自动节点"
  return [machineInfoLine(node.capabilities), machineSpecsLine(node.capabilities)].filter(Boolean).join(" · ") || node.node_name || node.node_id
}

export default function ProjectOverviewEditorTab({ projectId, focusEditorId, autoOpen }: { projectId: string; focusEditorId?: string; autoOpen?: "editor" | "session" }) {
  const { nodes } = useCommonData()
  const navigate = useNavigate()
  const [editors, setEditors] = useState<EditorInstance[]>([])
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)

  const [createOpen, setCreateOpen] = useState(false)
  const [creating, setCreating] = useState(false)
  const [configTarget, setConfigTarget] = useState<EditorInstance | null>(null)
  const [configSaving, setConfigSaving] = useState(false)

  const [provider, setProvider] = useState<EditorProvider>("claude")
  const [name, setName] = useState("")
  const [branch, setBranch] = useState("")
  const [nodeId, setNodeId] = useState("")
  const [createPromptId, setCreatePromptId] = useState("")
  const [createMcp, setCreateMcp] = useState<ConfigEntry[]>([])
  const [createSkills, setCreateSkills] = useState<ConfigEntry[]>([])
  const [createPlugins, setCreatePlugins] = useState<ConfigEntry[]>([])
  const [editName, setEditName] = useState("")
  const [editBranch, setEditBranch] = useState("")
  const [editPromptId, setEditPromptId] = useState("")
  const [editMcp, setEditMcp] = useState<ConfigEntry[]>([])
  const [editSkills, setEditSkills] = useState<ConfigEntry[]>([])
  const [editPlugins, setEditPlugins] = useState<ConfigEntry[]>([])
  const [availableMcp, setAvailableMcp] = useState<AvailableMcpItem[]>([])
  const [availableSkills, setAvailableSkills] = useState<SkillListItem[]>([])
  const [availablePlugins, setAvailablePlugins] = useState<PluginListItem[]>([])

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true)
    else setRefreshing(true)
    try {
      setEditors(await listProjectEditors(projectId))
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "加载编辑器失败")
    } finally {
      setLoading(false)
      setRefreshing(false)
    }
  }, [projectId])

  useEffect(() => { void load() }, [load])

  useEffect(() => {
    void Promise.all([
      listAvailableMcp().then((response) => setAvailableMcp([...response.builtin, ...response.admin, ...response.upstream])).catch(() => setAvailableMcp([])),
      fetchSkillListing().then(setAvailableSkills).catch(() => setAvailableSkills([])),
      fetchPluginListing().then(setAvailablePlugins).catch(() => setAvailablePlugins([])),
    ])
  }, [])

  // 侧边栏/表格：focusEditorId 或 new=session 直接进独立详情页；new=editor 在表格弹新建。
  const autoHandledRef = useRef<string | null>(null)
  useEffect(() => {
    if (autoHandledRef.current) return
    if (autoOpen === "editor") {
      autoHandledRef.current = "editor"
      resetCreateForm()
      setCreateOpen(true)
      return
    }
    if (focusEditorId) {
      autoHandledRef.current = "focus"
      const suffix = autoOpen === "session" ? "?new=session" : ""
      navigate(`/console/editor/${focusEditorId}${suffix}`)
    }
  }, [autoOpen, focusEditorId, projectId, navigate])

  function resetCreateForm() {
    setProvider("claude")
    setName("")
    setBranch("")
    setNodeId("")
    setCreatePromptId("")
    setCreateMcp([])
    setCreateSkills([])
    setCreatePlugins([])
  }

  function openConfig(editor: EditorInstance) {
    setConfigTarget(editor)
    setEditName(editor.name || "")
    setEditBranch(editor.branch || "")
    setEditPromptId(editor.prompt_id || "")
    setEditMcp(configEntries(editor.mcp_config))
    setEditSkills(configEntries(editor.skill_config))
    setEditPlugins(configEntries(editor.plugin_config))
  }

  async function submitCreate() {
    const payload: CreateEditorPayload = {
      provider,
      ...(name.trim() ? { name: name.trim() } : {}),
      ...(branch.trim() ? { branch: branch.trim() } : {}),
      ...(nodeId ? { node_id: nodeId } : {}),
      ...(createPromptId ? { prompt_id: createPromptId } : {}),
      mcp_config: createMcp,
      skill_config: createSkills,
      plugin_config: createPlugins,
    }
    setCreating(true)
    try {
      const created = await createProjectEditor(projectId, payload)
      await load(true)
      setCreateOpen(false)
      navigate(`/console/editor/${created.id}`)
      toast.success("编辑器已创建")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "创建编辑器失败")
    } finally {
      setCreating(false)
    }
  }

  async function submitConfig() {
    if (!configTarget) return
    const payload: UpdateEditorPayload = {
      name: editName.trim(),
      prompt_id: editPromptId,
      mcp_config: editMcp,
      skill_config: editSkills,
      plugin_config: editPlugins,
    }
    setConfigSaving(true)
    try {
      const next = await updateProjectEditor(projectId, payload)
      setEditors((current) => current.map((item) => item.id === next.id ? { ...item, ...next } : item))
      setConfigTarget(null)
      const failed = (next as EditorInstance & { config_resync?: { failed?: string[] } }).config_resync?.failed || []
      if (failed.length) toast.warning(`配置已保存，但 ${failed.length} 个任务重下发失败`)
      else toast.success("编辑器配置已更新")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "更新编辑器失败")
    } finally {
      setConfigSaving(false)
    }
  }

  async function removeEditor(editor: EditorInstance) {
    if (!window.confirm(`确认删除编辑器“${editor.name || editor.id}”？`)) return
    try {
      await deleteProjectEditor(projectId, editor.id)
      await load(true)
      toast.success("编辑器已删除，历史日志保留")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "删除编辑器失败")
    }
  }

  async function duplicateEditor(editor: EditorInstance) {
    try {
      const created = await duplicateProjectEditor(projectId, editor.id)
      await load(true)
      navigate(`/console/editor/${created.id}`)
      toast.success("编辑器已复制")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "复制编辑器失败")
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 overflow-hidden">
      <div className="flex shrink-0 items-center justify-between gap-2">
        <h2 className="font-medium">编辑器 <span className="text-muted-foreground">{editors.length}</span></h2>
        <div className="flex gap-2">
          <Button variant="outline" size="sm" onClick={() => void load(true)} disabled={refreshing}>
            <RefreshCw className={refreshing ? "size-4 animate-spin" : "size-4"} /> 刷新
          </Button>
          <Button size="sm" onClick={() => { resetCreateForm(); setCreateOpen(true) }}>
            <CirclePlus className="size-4" /> 新建编辑器
          </Button>
        </div>
      </div>

      {loading ? <div className="flex justify-center py-16"><Spinner /></div> : (
        <div className="min-h-0 flex-1 overflow-auto rounded-md border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>编辑器名字</TableHead>
                <TableHead className="w-[120px]">类型</TableHead>
                <TableHead>节点信息</TableHead>
                <TableHead className="w-[90px]">任务数</TableHead>
                <TableHead className="w-[180px] text-right">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {editors.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={5} className="h-24 text-center text-muted-foreground">
                    还没有编辑器，点击「新建编辑器」开始。
                  </TableCell>
                </TableRow>
              ) : editors.map((editor) => (
                <TableRow key={editor.id}>
                  <TableCell className="font-medium">{editor.name || editor.id}</TableCell>
                  <TableCell><Badge variant="secondary">{editor.provider}</Badge></TableCell>
                  <TableCell className="text-xs text-muted-foreground">{nodeInfoLine(editor, nodes)}</TableCell>
                  <TableCell>{(editor.sessions || []).length}</TableCell>
                  <TableCell className="text-right">
                    <div className="flex items-center justify-end gap-1">
                      <Button variant="ghost" size="icon" className="size-7" title="查看详情" onClick={() => navigate(`/console/editor/${editor.id}`)}><Eye className="size-4" /></Button>
                      <Button variant="ghost" size="icon" className="size-7" title="创建任务" onClick={() => navigate(`/console/editor/${editor.id}?new=session`)}><Plus className="size-4" /></Button>
                      <Button variant="ghost" size="icon" className="size-7" title="编辑配置" onClick={() => openConfig(editor)}><Pencil className="size-4" /></Button>
                      <Button variant="ghost" size="icon" className="size-7" title="复制编辑器" onClick={() => void duplicateEditor(editor)}><Copy className="size-4" /></Button>
                      <Button variant="ghost" size="icon" className="size-7" title="删除编辑器" onClick={() => void removeEditor(editor)}><Trash2 className="size-4 text-destructive" /></Button>
                    </div>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="max-h-[90vh] overflow-auto sm:max-w-xl"><DialogHeader><DialogTitle>新建编辑器</DialogTitle></DialogHeader>
          <div className="grid gap-4 py-2">
            <div className="grid gap-2"><Label>编辑器类型</Label><select className="h-9 rounded-md border bg-background px-3 text-sm" value={provider} onChange={(event) => { setProvider(event.target.value as EditorProvider); setNodeId("") }}>{PROVIDERS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}</select></div>
            <div className="grid gap-2"><Label>名称</Label><Input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如：主项目 Claude" /></div>
            <div className="grid gap-2"><Label>分支（可输入或选择）</Label><Input value={branch} onChange={(event) => setBranch(event.target.value)} placeholder="main" list={`project-${projectId}-branches`} /><datalist id={`project-${projectId}-branches`}><option value="main" /><option value="master" /></datalist></div>
            <div className="grid gap-2">
              <Label>执行节点 <span className="text-xs font-normal text-muted-foreground">共 {nodes.length} 个</span></Label>
              <NodeTree nodes={nodes} value={nodeId} onChange={setNodeId} provider={provider} />
            </div>
            <ProjectPromptSelector value={createPromptId} onChange={setCreatePromptId} provider={provider} />
            <EditorResourcePicker label="MCP 服务" items={availableMcp} selected={createMcp} onChange={setCreateMcp} />
            <EditorResourcePicker label="Skills" items={availableSkills} selected={createSkills} onChange={setCreateSkills} />
            <EditorResourcePicker label="Plugins" items={availablePlugins} selected={createPlugins} onChange={setCreatePlugins} />
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setCreateOpen(false)}>取消</Button><Button onClick={() => void submitCreate()} disabled={creating}>{creating ? <Spinner /> : <Check className="size-4" />} 创建</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      {configTarget && <ConfigDialog />}
    </div>
  )

  function ConfigDialog() {
    return (
      <Dialog open={Boolean(configTarget)} onOpenChange={(open) => { if (!open) setConfigTarget(null) }}>
        <DialogContent className="max-h-[90vh] overflow-auto sm:max-w-2xl"><DialogHeader><DialogTitle>编辑器配置</DialogTitle></DialogHeader>
          <div className="grid gap-4 py-2">
            <div className="rounded-md bg-muted/50 p-3 text-sm text-muted-foreground">编辑器类型属于编辑器身份，不可就地修改；换类型请新建编辑器。分支不可修改，换分支请新建编辑器。保存后 MCP / Skills / Plugins 会重新下发给活跃任务并重启运行时。</div>
            <div className="grid gap-3 sm:grid-cols-2"><div className="grid gap-2"><Label>名称</Label><Input value={editName} onChange={(event) => setEditName(event.target.value)} /></div><div className="grid gap-2"><Label>分支（不可修改）</Label><Input value={editBranch} disabled readOnly placeholder="main" /></div></div>
            {configTarget && <ProjectPromptSelector value={editPromptId} onChange={setEditPromptId} provider={configTarget.provider} />}
            <EditorResourcePicker label="MCP 服务" items={availableMcp} selected={editMcp} onChange={setEditMcp} />
            <EditorResourcePicker label="Skills" items={availableSkills} selected={editSkills} onChange={setEditSkills} />
            <EditorResourcePicker label="Plugins" items={availablePlugins} selected={editPlugins} onChange={setEditPlugins} />
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setConfigTarget(null)}>取消</Button><Button onClick={() => void submitConfig()} disabled={configSaving}>{configSaving ? <Spinner /> : <Check className="size-4" />} 保存并下发</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    )
  }
}
