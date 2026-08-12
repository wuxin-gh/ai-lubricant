import type { DomainProject } from "@/api/Api"
import { listUsableKeys, type RuntimeKeyItem } from "@/api/agentClient"
import { editorModeOptions, fetchGatewayModels, nodeModeOptions, type GatewayModelOption } from "@/api/editorClient"
import { listEffectiveResources, type ResourceReference } from "@/api/resourceReferences"
import { createUserTask, type TaskProvider, type UserTaskDetail } from "@/api/userTaskClient"
import { useCommonData } from "@/components/console/data-provider"
import EditorResourcePicker, { type ConfigEntry, type ResourceItem } from "@/components/console/editor/resource-picker"
import MultiSelect from "@/components/console/editor/multi-select"
import { ProjectPromptSelector } from "@/components/console/editor/project-prompt-selector"
import { resolveTaskIntent, type IssueTaskType, type TaskIntent } from "@/components/console/editor/task-intent"
import {
  isNodeUsable,
  nodeAvailability,
  nodeCapacityLabel,
  NODE_STATUS_META,
  type NodeInfo,
} from "@/api/nodes"
import { Hint, NumberField, SearchSelect } from "@/components/console/task/task-form-fields"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { cn } from "@/lib/utils"
import { IconChevronDown } from "@tabler/icons-react"
import { useEffect, useMemo, useState } from "react"
import { useNavigate } from "react-router-dom"
import { toast } from "sonner"

/**
 * 全站唯一的创建任务弹框：项目页「创建任务」、侧栏加号、任务列表页、需求/bug
 * 「分配」都用它。传 issueId 只额外做两件事——预填任务内容、提交 issue_id 让
 * 服务端挂上需求/bug 工作流，界面完全一致。
 *
 * 关键点（参照 auto-review-dialog 的展示风格）：
 * - 执行节点渲染成卡片列表，execution 节点全显示，不可用的 disabled 并标原因，
 *   不再只过滤出可用节点而看不出为什么不能选。
 * - 权限方式来自节点注册握手时上报的 ``capabilities.editors``（Go 客户端探测），
 *   经 monkeycode_compat ``flatten_capabilities`` 透传；节点没上报时回落硬编码
 *   ``editorModeOptions`` 并提示「节点未上报」。
 * - 可用模型取网关真实模型目录 /v1/models（fetchGatewayModels），多选即该任务
 *   可切换的模型集合，激活模型取第一个。
 * - 技能/MCP/插件只列当前用户分组已授权的资源（/resources/effective），收进
 *   「资源附加」折叠框的 4 个 Tab；项目提示词由服务端解析后拼到任务正文前。
 * - 限额（请求数 / 总 token / 过期）是该任务派生 Key 的额度，收进高级参数。
 */

const PROVIDERS: Array<{ value: TaskProvider; label: string }> = [
  { value: "claude", label: "Claude Code" },
  { value: "opencode", label: "OpenCode" },
  { value: "codex", label: "Codex" },
]

/** 把已授权资源引用行映射成 EditorResourcePicker 的 item。 */
function toResourceItems(rows: ResourceReference[]): ResourceItem[] {
  return rows.map((row) => ({
    id: row.id,
    name: row.name,
    display_name: row.display_name || row.name,
    description: row.version ? `v${row.version}` : undefined,
  }))
}

/** 从 EditorResourcePicker 的 selected ConfigEntry[] 抽回 id 列表。 */
function selectedIds(entries: ConfigEntry[]): string[] {
  return entries
    .map((entry) => String(entry.id || entry.name || entry.url || entry.entry || ""))
    .filter(Boolean)
}

interface CanonicalCreateTaskDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  projectId?: string
  initialContent?: string
  issueId?: string
  /** 需求/bug 入口传入：驱动任务意图到 task_role / sub_type 的映射。 */
  issueType?: IssueTaskType
  onCreated?: (task: UserTaskDetail) => void
}

export default function CanonicalCreateTaskDialog({
  open,
  onOpenChange,
  projectId,
  initialContent = "",
  issueId,
  issueType,
  onCreated,
}: CanonicalCreateTaskDialogProps) {
  const navigate = useNavigate()
  const { projects, nodes, reloadProjects, reloadUnlinkedTasks } = useCommonData()
  const [content, setContent] = useState(initialContent)
  const [provider, setProvider] = useState<TaskProvider>("claude")
  const [nodeId, setNodeId] = useState("")
  const [keyId, setKeyId] = useState("")
  const [intent, setIntent] = useState<TaskIntent>("fix")
  const [selectedModels, setSelectedModels] = useState<string[]>([])
  const [mode, setMode] = useState("")
  const [selectedSkills, setSelectedSkills] = useState<ConfigEntry[]>([])
  const [selectedMcps, setSelectedMcps] = useState<ConfigEntry[]>([])
  const [selectedPlugins, setSelectedPlugins] = useState<ConfigEntry[]>([])
  const [promptId, setPromptId] = useState("")
  const [installationId, setInstallationId] = useState("")
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [resourcesOpen, setResourcesOpen] = useState(false)
  const [maxRequests, setMaxRequests] = useState("")
  const [maxTotalTokens, setMaxTotalTokens] = useState("")
  const [expiresAt, setExpiresAt] = useState("")
  const [keys, setKeys] = useState<RuntimeKeyItem[]>([])
  const [models, setModels] = useState<GatewayModelOption[]>([])
  const [skillRows, setSkillRows] = useState<ResourceReference[]>([])
  const [mcpRows, setMcpRows] = useState<ResourceReference[]>([])
  const [pluginRows, setPluginRows] = useState<ResourceReference[]>([])
  const [submitting, setSubmitting] = useState(false)

  const project = useMemo(
    () => projects.find((item) => item.id === projectId) as DomainProject | undefined,
    [projectId, projects],
  )
  // execution 节点全显示：不可用的在卡片上标原因并禁用，便于看出为什么不能选。
  const executionNodes = useMemo(
    () => nodes.filter((node) => node.node_role === "execution"),
    [nodes],
  )
  const selectedNode = useMemo(
    () => nodes.find((node) => node.node_id === nodeId) as NodeInfo | undefined,
    [nodeId, nodes],
  )

  useEffect(() => {
    if (!open) return
    setContent(initialContent)
    setIntent(issueId ? "analysis" : "fix")
    setMode("")
    setAdvancedOpen(false)
    setResourcesOpen(false)
    setMaxRequests("")
    setMaxTotalTokens("")
    setExpiresAt("")
    setInstallationId("")
    setPromptId("")
    void listUsableKeys()
      .then((rows) => {
        const available = rows.filter((item) => !item.disabled)
        setKeys(available)
        setKeyId((current) => current && available.some((item) => String(item.id) === current) ? current : String(available[0]?.id || ""))
      })
      .catch(() => setKeys([]))
    void fetchGatewayModels()
      .then((rows) => {
        setModels(rows)
        setSelectedModels((current) => {
          const allowed = current.filter((id) => rows.some((item) => item.value === id))
          return allowed.length ? allowed : rows.slice(0, 1).map((item) => item.value)
        })
      })
      .catch(() => setModels([]))
    void Promise.all([
      listEffectiveResources("skill").catch(() => []),
      listEffectiveResources("mcp").catch(() => []),
      listEffectiveResources("plugin").catch(() => []),
    ]).then(([skills, mcps, plugins]) => {
      setSkillRows(skills)
      setMcpRows(mcps)
      setPluginRows(plugins)
      const keep = (entries: ConfigEntry[], rows: ResourceReference[]) =>
        entries.filter((entry) => rows.some((row) => row.id === String(entry.id || entry.name || "")))
      setSelectedSkills((cur) => keep(cur, skills))
      setSelectedMcps((cur) => keep(cur, mcps))
      setSelectedPlugins((cur) => keep(cur, plugins))
    })
  }, [initialContent, issueId, open])

  // 节点 / 执行客户端变化时，重算权限方式：优先节点上报的，否则回落硬编码；
  // 当前值不在新选项集里就清空。
  const modeReported = useMemo(() => nodeModeOptions(selectedNode, provider), [selectedNode, provider])
  const modeOptions = modeReported ?? editorModeOptions(provider)
  useEffect(() => {
    const allowed = modeOptions.map((option) => option.value)
    setMode((current) => (allowed.includes(current) ? current : ""))
  }, [modeOptions])

  const submit = async () => {
    const text = content.trim()
    if (!text) return toast.error("请输入任务内容")
    if (!nodeId) return toast.error("请选择执行节点")
    if (!keyId) return toast.error("请选择父 API Key")
    if (provider === "codex" && !installationId.trim()) return toast.error("Codex 任务需要 installation_id")
    const mapping = resolveTaskIntent(intent, issueType)
    const skillIds = selectedIds(selectedSkills)
    const pluginIds = selectedIds(selectedPlugins)
    const mcpIds = selectedIds(selectedMcps)
    const extra = {
      ...(project ? { project_id: project.id } : {}),
      ...(issueId ? { issue_id: issueId } : {}),
      ...(skillIds.length ? { skill_ids: skillIds } : {}),
      ...(pluginIds.length ? { plugin_ids: pluginIds } : {}),
    }
    setSubmitting(true)
    try {
      const task = await createUserTask({
        content: text,
        node_id: nodeId,
        provider,
        cli_name: provider,
        parent_api_key_id: Number(keyId),
        ...(selectedModels.length ? { models: selectedModels } : {}),
        ...(mode ? { mode } : {}),
        ...((maxRequests || maxTotalTokens) ? {
          usage_limit: {
            ...(maxRequests ? { max_requests: Number(maxRequests) } : {}),
            ...(maxTotalTokens ? { max_total_tokens: Number(maxTotalTokens) } : {}),
          },
        } : {}),
        ...(expiresAt ? { expires_at: new Date(expiresAt).getTime() / 1000 } : {}),
        ...(promptId ? { prompt_id: promptId } : {}),
        ...(project?.git_identity_id ? { git_identity_id: project.git_identity_id } : {}),
        ...(project ? { repo: { repo_url: project.repo_url || undefined } } : {}),
        ...(Object.keys(extra).length ? { extra } : {}),
        ...(mcpIds.length ? { mcp_config: mcpIds.map((id) => ({ resource_id: id })) } : {}),
        task_type: mapping.taskType,
        sub_type: mapping.subType,
        task_role: mapping.taskRole,
        ...(provider === "codex" ? {
          expected_client_id: installationId.trim(),
          bootstrap_content: text,
        } : {}),
      })
      onOpenChange(false)
      onCreated?.(task)
      void reloadProjects()
      void reloadUnlinkedTasks()
      navigate(`/console/task/${task.id}`)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "创建任务失败")
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-3xl">
        <DialogHeader><DialogTitle>创建开发任务</DialogTitle></DialogHeader>
        <div className="space-y-5 py-2">
          <div className="grid gap-2">
            <Label>任务内容</Label>
            <Textarea className="min-h-32" value={content} onChange={(event) => setContent(event.target.value)} />
          </div>

          {/* 执行配置：客户端 + 节点卡片 + 父 Key + 意图 + 模型 + 权限方式 */}
          <section className="space-y-4 rounded-md border p-3">
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label>执行客户端</Label>
                <Select value={provider} onValueChange={(value) => setProvider(value as TaskProvider)}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>{PROVIDERS.map((item) => <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>)}</SelectContent>
                </Select>
              </div>
              <div className="space-y-2">
                <div className="flex items-center gap-1">
                  <Label>任务意图</Label>
                  <Hint label="分析：针对需求生成技术方案、针对 bug 定位根因，不改代码。实现/修复：修改代码并完成实现。" />
                </div>
                <Select value={intent} onValueChange={(value) => setIntent(value as TaskIntent)}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="analysis">分析</SelectItem>
                    <SelectItem value="fix">实现 / 修复</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="space-y-2">
              <div className="flex items-center gap-1">
                <Label>执行节点</Label>
                <Hint label="只列你所属分组已授权的 execution 节点。离线、待审批、会话已满的节点会禁用并标原因。" />
              </div>
              <div className="max-h-64 space-y-2 overflow-y-auto rounded-md border p-2">
                {executionNodes.length === 0 && (
                  <div className="p-4 text-center text-sm text-muted-foreground">暂无可选执行节点</div>
                )}
                {executionNodes.map((node) => {
                  const usable = isNodeUsable(node)
                  const statusMeta = NODE_STATUS_META[node.status] || NODE_STATUS_META.unknown
                  const capacity = nodeCapacityLabel(node)
                  const reason = nodeAvailability(node).reason
                  const selected = node.node_id === nodeId
                  return (
                    <label
                      key={node.node_id}
                      className={cn(
                        "flex cursor-pointer items-start gap-3 rounded-md border p-3",
                        selected ? "border-primary" : "",
                        usable ? "" : "cursor-not-allowed opacity-60",
                      )}
                    >
                      <input
                        type="radio"
                        name="task-node"
                        className="mt-1"
                        checked={selected}
                        disabled={!usable}
                        onChange={() => usable && setNodeId(node.node_id)}
                      />
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="truncate font-medium">{node.node_name || node.node_id}</span>
                          <span className="text-xs text-muted-foreground">· {node.node_id}</span>
                          <Badge variant="outline" className={statusMeta.className}>{statusMeta.label}</Badge>
                          {capacity && <Badge variant="secondary">{capacity}</Badge>}
                        </div>
                        {!usable && reason && (
                          <p className="mt-1 text-xs text-destructive">{reason}</p>
                        )}
                      </div>
                    </label>
                  )
                })}
              </div>
            </div>

            <div className="space-y-2">
              <div className="flex items-center gap-1">
                <Label>父 API Key</Label>
                <Hint label="该任务会从父 Key 派生一把独立子 Key，额度与过期单独计数。" />
              </div>
              <SearchSelect
                value={keyId}
                onChange={setKeyId}
                options={keys.map((key) => ({
                  value: String(key.id),
                  label: key.name || key.key_masked || `#${key.id}`,
                  hint: key.key_masked,
                  disabled: key.disabled,
                }))}
                placeholder="选择父 API Key"
                emptyHint="没有可用的父 Key"
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center gap-1">
                <Label>可用模型</Label>
                <Hint label="来自网关模型目录 /v1/models；运行时可在这些模型间切换，当前激活模型取第一个。" />
              </div>
              <MultiSelect
                options={models}
                value={selectedModels}
                onChange={setSelectedModels}
                placeholder="选择该任务可切换的模型（可多选）"
                emptyHint="暂无可用模型"
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center gap-1">
                <Label>权限方式</Label>
                <Hint
                  label={
                    modeReported
                      ? "来自该节点注册握手时上报的权限方式（客户端探测）。留空使用客户端默认。"
                      : "节点未上报该客户端的权限方式，以下为客户端默认选项；留空使用客户端默认。"
                  }
                />
              </div>
              <Select value={mode || "__default__"} onValueChange={(value) => setMode(value === "__default__" ? "" : value)}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  {modeOptions.map((option) => (
                    <SelectItem key={option.value || "__default__"} value={option.value || "__default__"}>{option.label}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {!modeReported && (
                <p className="text-xs text-muted-foreground">节点未上报权限方式，以下为客户端默认。</p>
              )}
            </div>
          </section>

          {/* Codex installation_id（codex 时） */}
          {provider === "codex" && (
            <div className="grid gap-2">
              <div className="flex items-center gap-1">
                <Label>Codex installation_id</Label>
                <Hint label="来自 Codex 客户端 metadata，用于首条请求匹配本任务后绑定。" />
              </div>
              <Input value={installationId} onChange={(event) => setInstallationId(event.target.value)} placeholder="来自 Codex 客户端 metadata" />
            </div>
          )}

          {/* 资源附加：技能 / MCP / 插件 / 项目提示词，一个折叠框 + 4 Tab */}
          <Collapsible open={resourcesOpen} onOpenChange={setResourcesOpen}>
            <div className="rounded-md border">
              <CollapsibleTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  className="flex h-auto w-full items-center justify-between rounded-md px-3 py-2 text-sm hover:bg-muted/50 aria-expanded:bg-transparent"
                >
                  <div className="flex items-center gap-1">
                    <span className="font-medium">资源附加</span>
                    <Hint label="技能 / MCP / 插件只列你分组已授权的；项目提示词由服务端解析后拼到任务正文前。" />
                  </div>
                  <span className="flex items-center gap-2 text-xs text-muted-foreground">
                    {selectedSkills.length + selectedMcps.length + selectedPlugins.length + (promptId ? 1 : 0) > 0
                      ? `已选 ${selectedSkills.length + selectedMcps.length + selectedPlugins.length + (promptId ? 1 : 0)}`
                      : (resourcesOpen ? "收起" : "展开")}
                    <IconChevronDown className={cn("size-4 transition-transform", resourcesOpen && "rotate-180")} />
                  </span>
                </Button>
              </CollapsibleTrigger>
              <CollapsibleContent>
                <div className="border-t p-3">
                  <Tabs defaultValue="skill" className="w-full">
                    <TabsList className="grid w-full grid-cols-4">
                      <TabsTrigger value="skill">技能 ({selectedSkills.length})</TabsTrigger>
                      <TabsTrigger value="mcp">MCP ({selectedMcps.length})</TabsTrigger>
                      <TabsTrigger value="plugin">插件 ({selectedPlugins.length})</TabsTrigger>
                      <TabsTrigger value="prompt">提示词 {promptId ? "·" : ""}</TabsTrigger>
                    </TabsList>
                    <TabsContent value="skill" className="mt-3">
                      <EditorResourcePicker label="技能" items={toResourceItems(skillRows)} selected={selectedSkills} onChange={setSelectedSkills} />
                    </TabsContent>
                    <TabsContent value="mcp" className="mt-3">
                      <EditorResourcePicker label="MCP" items={toResourceItems(mcpRows)} selected={selectedMcps} onChange={setSelectedMcps} />
                    </TabsContent>
                    <TabsContent value="plugin" className="mt-3">
                      <EditorResourcePicker label="插件" items={toResourceItems(pluginRows)} selected={selectedPlugins} onChange={setSelectedPlugins} />
                    </TabsContent>
                    <TabsContent value="prompt" className="mt-3">
                      <ProjectPromptSelector value={promptId} onChange={setPromptId} provider={provider} />
                    </TabsContent>
                  </Tabs>
                </div>
              </CollapsibleContent>
            </div>
          </Collapsible>

          {/* 高级参数 · API Key 限额 */}
          <Collapsible open={advancedOpen} onOpenChange={setAdvancedOpen}>
            <div className="rounded-md border">
              <CollapsibleTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  className="flex h-auto w-full items-center justify-between rounded-md px-3 py-2 text-sm hover:bg-muted/50 aria-expanded:bg-transparent"
                >
                  <span className="font-medium">高级参数 · API Key 限额</span>
                  <IconChevronDown className={cn("size-4 text-muted-foreground transition-transform", advancedOpen && "rotate-180")} />
                </Button>
              </CollapsibleTrigger>
              <CollapsibleContent>
                <div className="grid gap-3 border-t px-3 py-3 sm:grid-cols-2">
                  <NumberField label="最大请求次数" value={maxRequests} onChange={setMaxRequests} hint="该任务派生 Key 的最大请求次数" placeholder="不限制" />
                  <NumberField label="最大总 Token" value={maxTotalTokens} onChange={setMaxTotalTokens} hint="该任务派生 Key 的最大累计 token" placeholder="不限制" />
                  <div className="grid gap-1.5 sm:col-span-2">
                    <Label className="text-xs">过期时间</Label>
                    <Input type="datetime-local" value={expiresAt} onChange={(event) => setExpiresAt(event.target.value)} />
                  </div>
                </div>
              </CollapsibleContent>
            </div>
          </Collapsible>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
          <Button onClick={() => void submit()} disabled={submitting}>{submitting && <Spinner />} 创建并运行</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
