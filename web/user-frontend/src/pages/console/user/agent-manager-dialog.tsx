/**
 * Agent 管理弹框（用户侧）。
 *
 * 由 Agent 对话页触发。左侧 Agent 列表 + 右侧当前 Agent 配置：打开自动选中第一个
 * Agent 并展示其配置，点列表项切换，点「新建」在右侧填一份新配置。网关 Key / 模型
 * 选择器均为可输入筛选（Popover + Command），与聊天页口径一致。变更后通过 onChanged
 * 通知宿主刷新 Agent 列表。
 */
import { useCallback, useEffect, useMemo, useState } from "react"
import {
  listAgents,
  createAgent,
  updateAgent,
  deleteAgent,
  toggleAgent,
  listUsableKeys,
  listChatModels,
  listAvailableMcp,
  type AgentInstance,
  type CreateAgentPayload,
  type RuntimeKeyItem,
  type AvailableModel,
  type AvailableMcpItem,
  type AvailableMcpResponse,
  type AvailableMcpSource,
} from "@/api/agentClient"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Textarea } from "@/components/ui/textarea"
import { Switch } from "@/components/ui/switch"
import { Badge } from "@/components/ui/badge"
import { Spinner } from "@/components/ui/spinner"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { cn } from "@/lib/utils"
import { Bot, Plus, RefreshCw, Trash2, Check, ChevronsUpDown } from "lucide-react"
import { toast } from "sonner"

const REASONING_EFFORTS = ["low", "medium", "high", "xhigh"]
const DEFAULT_DENIED_PATTERNS = ["/etc/", "/var/", ".env", ".git/", "node_modules/"]
const DEFAULT_ALLOWED_ROOTS = ["agent/workspace", "agent/temp"]

// 内置工具（只读展示，随 Agent 固定挂载）。与管理端 AgentEditorForm 对齐。
const BUILTIN_TOOLS = [
  "code_run", "file_read", "file_write", "file_patch",
  "bbs_post", "bbs_read", "bbs_reply", "bbs_claim_task", "bbs_get_unread",
  "memory_update", "memory_query",
  "scheduler_create", "scheduler_list", "scheduler_cancel", "scheduler_run_now",
  "ask_user", "update_working_checkpoint",
]

interface EditorState {
  displayName: string
  description: string
  systemPrompt: string
  maxTurns: number
  enabled: boolean
  memoryEnabled: boolean
  skillAutoLearn: boolean
  schedulerEnabled: boolean
  // 网关秘钥绑定：主/子 Agent 各自选（网关 Key + 模型）；子空=跟随主。
  mainApiKeyId: number | null
  mainModel: string
  subagentApiKeyId: number | null
  subagentModel: string
  thinkingEnabled: boolean
  reasoningEffort: string
  deniedPatterns: string
  guardianEnabled: boolean
  guardianInterval: number
  autonomousEnabled: boolean
  // MCP 服务挂载：勾选项 = 服务 id + enabled。builtin 默认挂（enabled 即生效），
  // 其余按勾选保存；后端 resolve_effective_services 据此解析实际挂载集。
  mcpServers: Array<{ service_id: number; enabled: boolean }>
}

const DEFAULT_EDITOR: EditorState = {
  displayName: "",
  description: "",
  systemPrompt: "",
  maxTurns: 80,
  enabled: true,
  memoryEnabled: true,
  skillAutoLearn: true,
  schedulerEnabled: false,
  mainApiKeyId: null,
  mainModel: "",
  subagentApiKeyId: null,
  subagentModel: "",
  thinkingEnabled: false,
  reasoningEffort: "medium",
  deniedPatterns: DEFAULT_DENIED_PATTERNS.join(", "),
  guardianEnabled: false,
  guardianInterval: 300,
  autonomousEnabled: false,
  mcpServers: [],
}

function agentToEditor(agent: AgentInstance): EditorState {
  // mcp_servers 来自 JSONB，结构 [{name, enabled?, ...}]；这里只保留 service_id+enabled。
  // 老数据只存了 name（没 service_id）——这种 agent 在保存时会被新结构覆盖，先按 name 去匹配可用列表。
  const rawMcp = (agent as AgentInstance & { mcp_servers?: unknown }).mcp_servers
  const mcpServers: Array<{ service_id: number; enabled: boolean }> = []
  if (Array.isArray(rawMcp)) {
    for (const item of rawMcp) {
      if (item && typeof item === "object") {
        const obj = item as Record<string, unknown>
        const sid = obj.service_id ?? obj.id
        if (typeof sid === "number") {
          mcpServers.push({ service_id: sid, enabled: obj.enabled !== false })
        }
      }
    }
  }
  return {
    displayName: agent.display_name || agent.name || "",
    description: agent.description || "",
    systemPrompt: agent.system_prompt || "",
    maxTurns: agent.max_turns || 80,
    enabled: agent.enabled,
    memoryEnabled: agent.memory_enabled,
    skillAutoLearn: agent.skill_auto_learn ?? true,
    schedulerEnabled: agent.scheduler_enabled ?? false,
    mainApiKeyId: agent.main_api_key_id ?? null,
    mainModel: agent.main_model || "",
    subagentApiKeyId: agent.subagent_api_key_id ?? null,
    subagentModel: agent.subagent_model || "",
    thinkingEnabled: !!agent.thinking_enabled,
    reasoningEffort: agent.reasoning_effort || "medium",
    deniedPatterns: (agent.denied_patterns || DEFAULT_DENIED_PATTERNS).join(", "),
    guardianEnabled: agent.guardian_enabled ?? false,
    guardianInterval: agent.guardian_interval || 300,
    autonomousEnabled: agent.autonomous_enabled ?? false,
    mcpServers,
  }
}

// ── MCP 服务挂载区 ────────────────────────────────────────────────────
// 在「工具」标签页展示当前用户可挂载的 MCP 服务，按 builtin/admin/upstream 分组，
// 每项 Switch 控制 enabled。builtin 默认挂（无显式条目时后端自动挂），勾选状态
// 只在用户显式关闭时写 enabled=false。勾选项随 mcp_servers 保存。
const MCP_SOURCE_LABELS: Record<AvailableMcpSource, string> = {
  builtin: "内置",
  admin: "管理端",
  upstream: "个人",
}

function McpServiceSection({
  available,
  loading,
  onLoad,
  selected,
  onChange,
}: {
  available: AvailableMcpResponse | null
  loading: boolean
  onLoad: () => Promise<AvailableMcpResponse | null>
  selected: Array<{ service_id: number; enabled: boolean }>
  onChange: (next: Array<{ service_id: number; enabled: boolean }>) => void
}) {
  // 首次进入工具页时懒拉一次；已加载或加载中跳过。
  useEffect(() => {
    if (!available && !loading) void onLoad()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [available, loading])

  const enabledMap = useMemo(() => {
    const m = new Map<number, boolean>()
    for (const item of selected) m.set(item.service_id, item.enabled)
    return m
  }, [selected])

  const toggle = (serviceId: number, enabled: boolean) => {
    const others = selected.filter((s) => s.service_id !== serviceId)
    onChange([...others, { service_id: serviceId, enabled }])
  }

  if (loading && !available) {
    return (
      <div className="border-t pt-4 space-y-2">
        <Label>MCP 服务</Label>
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <Spinner className="size-3" /> 加载中...
        </div>
      </div>
    )
  }

  const groups: Array<[AvailableMcpSource, AvailableMcpItem[]]> = available
    ? [
        ["builtin", available.builtin],
        ["admin", available.admin],
        ["upstream", available.upstream],
      ]
    : []

  const isEmpty = groups.every(([, items]) => items.length === 0)

  return (
    <div className="border-t pt-4 space-y-3">
      <div className="flex items-center justify-between">
        <div>
          <Label>MCP 服务</Label>
          <p className="text-xs text-muted-foreground">
            勾选要挂载到该 Agent 的 MCP 服务；内置默认挂载，取消勾选即对该 Agent 停用。
          </p>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 gap-1"
          onClick={() => void onLoad()}
          disabled={loading}
        >
          <RefreshCw className={cn("size-3.5", loading && "animate-spin")} />
          刷新
        </Button>
      </div>
      {isEmpty ? (
        <p className="text-xs text-muted-foreground">暂无可挂载的 MCP 服务。</p>
      ) : (
        groups.map(([source, items]) =>
          items.length === 0 ? null : (
            <div key={source} className="space-y-1.5">
              <div className="text-xs font-medium text-muted-foreground">
                {MCP_SOURCE_LABELS[source]}
              </div>
              <div className="space-y-1">
                {items.map((svc) => {
                  const isEnabled = enabledMap.has(svc.id)
                    ? enabledMap.get(svc.id)!
                    : source === "builtin"
                  return (
                    <div
                      key={svc.id}
                      className="flex items-center justify-between rounded-md border px-3 py-2"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-sm font-medium">
                            {svc.display_name || svc.name}
                          </span>
                          <Badge variant="outline" className="font-mono text-[10px]">
                            {svc.tool_count} 工具
                          </Badge>
                          {!svc.enabled && (
                            <Badge variant="secondary" className="text-[10px]">
                              已停用
                            </Badge>
                          )}
                        </div>
                        {svc.description && (
                          <p className="truncate text-xs text-muted-foreground">
                            {svc.description}
                          </p>
                        )}
                      </div>
                      <Switch
                        checked={isEnabled}
                        onCheckedChange={(v) => toggle(svc.id, v)}
                      />
                    </div>
                  )
                })}
              </div>
            </div>
          ),
        )
      )}
    </div>
  )
}

// ── 可搜索单选下拉（Popover + Command）─────────────────────────────────
// 触发器占满整行，每项支持副标题（description）；用于网关 Key 与模型选择。
interface SearchableOption {
  value: string
  label: string
  description?: string
  keywords?: string[]
}

function SearchableSelect({
  value,
  options,
  placeholder,
  searchPlaceholder = "搜索...",
  emptyText = "无匹配项",
  disabled = false,
  onChange,
}: {
  value: string
  options: SearchableOption[]
  placeholder: string
  searchPlaceholder?: string
  emptyText?: string
  disabled?: boolean
  onChange: (value: string) => void
}) {
  const [open, setOpen] = useState(false)
  const selected = options.find((o) => o.value === value)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          disabled={disabled}
          className="h-auto min-h-9 w-full justify-between px-2.5 py-1.5 font-normal"
        >
          <span className="flex min-w-0 flex-col items-start">
            {selected ? (
              <>
                <span className="truncate">{selected.label}</span>
                {selected.description && (
                  <span className="truncate text-xs text-muted-foreground">
                    {selected.description}
                  </span>
                )}
              </>
            ) : (
              <span className="text-muted-foreground">{placeholder}</span>
            )}
          </span>
          <ChevronsUpDown className="size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        <Command>
          <CommandInput placeholder={searchPlaceholder} />
          <CommandList>
            <CommandEmpty>{emptyText}</CommandEmpty>
            <CommandGroup>
              {options.map((o) => (
                <CommandItem
                  key={o.value}
                  value={o.value}
                  keywords={[o.label, ...(o.keywords || [])]}
                  onSelect={() => {
                    onChange(o.value)
                    setOpen(false)
                  }}
                >
                  <Check className={cn("size-4 shrink-0", o.value === value ? "opacity-100" : "opacity-0")} />
                  <span className="flex min-w-0 flex-col">
                    <span className="truncate">{o.label}</span>
                    {o.description && (
                      <span className="truncate text-xs text-muted-foreground">{o.description}</span>
                    )}
                  </span>
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

// 模型 → 可搜索选项（模型 ID 作主标题，后端合成的 description 作副标题）。
function modelOptions(models: AvailableModel[]): SearchableOption[] {
  return models.map((m) => ({
    value: m.id,
    label: m.id,
    description: m.description || m.remark || undefined,
    keywords: [m.name || "", m.description || "", m.remark || ""].filter(Boolean),
  }))
}

export interface AgentManagerDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** 打开时直接定位某个 Agent 的详情。 */
  initialAgentId?: number | null
  /** 打开时直接进入新建 Agent 表单。 */
  initialCreate?: boolean
  /** 详情模式只显示当前 Agent，不显示全量 Agent 列表。 */
  detailOnly?: boolean
  /** Agent 列表发生变更（新建/编辑/删除/启停）后回调，供宿主刷新自己的 Agent 列表。 */
  onChanged?: () => void
}

export default function AgentManagerDialog({
  open,
  onOpenChange,
  initialAgentId = null,
  initialCreate = false,
  detailOnly = false,
  onChanged,
}: AgentManagerDialogProps) {
  const [agents, setAgents] = useState<AgentInstance[]>([])
  // 可用网关 Key（自有 + 分组授权系统 key）；模型按所选 Key 拉取（复用聊天页口径）。
  const [runtimeKeys, setRuntimeKeys] = useState<RuntimeKeyItem[]>([])
  const [mainModels, setMainModels] = useState<AvailableModel[]>([])
  const [subagentModels, setSubagentModels] = useState<AvailableModel[]>([])
  // Agent 可挂载的 MCP 服务（按来源分组：builtin / admin / upstream）。
  const [availableMcp, setAvailableMcp] = useState<AvailableMcpResponse | null>(null)
  const [mcpLoading, setMcpLoading] = useState(false)
  const [loading, setLoading] = useState(false)
  // 当前选中的 Agent：id 为编辑现有；null 为新建草稿。
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [isNew, setIsNew] = useState(false)
  const [form, setForm] = useState<EditorState>(DEFAULT_EDITOR)
  const [saving, setSaving] = useState(false)
  const [toDelete, setToDelete] = useState<AgentInstance | null>(null)
  const [deleting, setDeleting] = useState(false)

  const editing = useMemo(
    () => (isNew ? null : agents.find((a) => a.id === selectedId) || null),
    [agents, selectedId, isNew],
  )

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      const [ags, keys] = await Promise.all([listAgents(), listUsableKeys().catch(() => [])])
      setAgents(ags)
      setRuntimeKeys(keys.filter((k) => !k.disabled))
      return ags
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "加载失败")
      return [] as AgentInstance[]
    } finally {
      setLoading(false)
    }
  }, [])

  // 懒加载可用 MCP 列表：只在打开后首次需要时拉一次，关闭后保留缓存。
  const ensureAvailableMcp = useCallback(async () => {
    if (availableMcp || mcpLoading) return availableMcp
    setMcpLoading(true)
    try {
      const resp = await listAvailableMcp()
      setAvailableMcp(resp)
      return resp
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "MCP 列表加载失败")
      return null
    } finally {
      setMcpLoading(false)
    }
  }, [availableMcp, mcpLoading])

  // 打开时加载；加载后若未选中则自动选第一个 Agent 并展示其配置。
  useEffect(() => {
    if (!open) return
    reload().then((ags) => {
      if (initialCreate) {
        setIsNew(true)
        setSelectedId(null)
        setForm({ ...DEFAULT_EDITOR })
        return
      }
      setSelectedId((prev) => {
        if (isNew) return prev
        const requested = initialAgentId ? ags.find((a) => a.id === initialAgentId) : null
        const current = prev ? ags.find((a) => a.id === prev) : null
        const target = requested || current || (!detailOnly ? ags[0] : undefined)
        if (target) {
          setForm(agentToEditor(target))
          return target.id
        }
        return null
      })
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, reload, initialAgentId, initialCreate, detailOnly])

  // 主 Agent Key 变化 → 拉该 Key 白名单下可用模型（供主模型选择器）。
  useEffect(() => {
    if (!form.mainApiKeyId) {
      setMainModels([])
      return
    }
    listChatModels(form.mainApiKeyId)
      .then(setMainModels)
      .catch(() => setMainModels([]))
  }, [form.mainApiKeyId])

  // 子 Agent Key 变化 → 拉该 Key 下可用模型（子 Key 为空则不拉，子模型跟随主）。
  useEffect(() => {
    if (!form.subagentApiKeyId) {
      setSubagentModels([])
      return
    }
    listChatModels(form.subagentApiKeyId)
      .then(setSubagentModels)
      .catch(() => setSubagentModels([]))
  }, [form.subagentApiKeyId])

  const selectAgent = (agent: AgentInstance) => {
    setIsNew(false)
    setSelectedId(agent.id)
    setForm(agentToEditor(agent))
  }

  const startCreate = () => {
    setIsNew(true)
    setSelectedId(null)
    setForm({ ...DEFAULT_EDITOR })
  }

  const handleSave = async () => {
    if (!form.displayName.trim()) {
      toast.error("请填写显示名称")
      return
    }
    if (!form.mainApiKeyId) {
      toast.error("请选择主 Agent 的网关 API Key")
      return
    }
    if (!form.mainModel) {
      toast.error("请选择主 Agent 的模型")
      return
    }
    setSaving(true)
    try {
      const denied = form.deniedPatterns
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean)
      const payload: CreateAgentPayload = {
        // name 只是内部标识，用显示名 + 时间戳生成，避免用户填写；服务端 id 才是唯一标识
        name: editing ? editing.name : `agent-${Date.now()}`,
        display_name: form.displayName.trim(),
        description: form.description,
        system_prompt: form.systemPrompt,
        max_turns: form.maxTurns,
        enabled: form.enabled,
        memory_enabled: form.memoryEnabled,
        skill_auto_learn: form.skillAutoLearn,
        scheduler_enabled: form.schedulerEnabled,
        main_api_key_id: form.mainApiKeyId,
        main_model: form.mainModel,
        subagent_api_key_id: form.subagentApiKeyId,
        subagent_model: form.subagentModel,
        thinking_enabled: form.thinkingEnabled,
        reasoning_effort: form.reasoningEffort,
        denied_patterns: denied,
        guardian_enabled: form.guardianEnabled,
        guardian_interval: form.guardianInterval,
        autonomous_enabled: form.autonomousEnabled,
        mcp_servers: form.mcpServers,
      }
      if (editing) {
        const { name, ...rest } = payload
        void name
        await updateAgent(editing.id, rest)
        toast.success("已保存")
        const ags = await reload()
        const updated = ags.find((a) => a.id === editing.id)
        if (updated) selectAgent(updated)
      } else {
        // 新建补默认 workspace/allowed_roots（后端也有默认，这里显式带上更清晰）
        const created = await createAgent({
          ...payload,
          workspace_root: "agent/workspace",
          allowed_roots: DEFAULT_ALLOWED_ROOTS,
        })
        toast.success("已创建")
        const ags = await reload()
        const fresh = ags.find((a) => a.id === created.id) || created
        selectAgent(fresh)
      }
      onChanged?.()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  const handleToggle = async (agent: AgentInstance) => {
    try {
      await toggleAgent(agent.id)
      setAgents((prev) =>
        prev.map((a) => (a.id === agent.id ? { ...a, enabled: !a.enabled } : a)),
      )
      if (selectedId === agent.id && !isNew) {
        setForm((f) => ({ ...f, enabled: !f.enabled }))
      }
      onChanged?.()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "操作失败")
    }
  }

  const handleDelete = async () => {
    if (!toDelete) return
    setDeleting(true)
    try {
      await deleteAgent(toDelete.id)
      toast.success("已删除")
      const deletedId = toDelete.id
      setToDelete(null)
      const ags = await reload()
      // 被删的正在编辑 → 选下一个可用 Agent，否则清空。
      if (selectedId === deletedId) {
        const next = ags[0]
        if (next) selectAgent(next)
        else {
          setSelectedId(null)
          setIsNew(false)
          setForm({ ...DEFAULT_EDITOR })
        }
      }
      onChanged?.()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "删除失败")
    } finally {
      setDeleting(false)
    }
  }

  // 网关 Key 可搜索选项（自有 + 分组系统 key）。
  const keyOptions = useMemo<SearchableOption[]>(
    () =>
      runtimeKeys.map((k) => ({
        value: String(k.id),
        label: k.name || `Key #${k.id}`,
        description: k.key_masked,
        keywords: [k.key_masked],
      })),
    [runtimeKeys],
  )

  const setField = <K extends keyof EditorState>(key: K, value: EditorState[K]) =>
    setForm((f) => ({ ...f, [key]: value }))

  const hasSelection = isNew || editing != null

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="flex h-[80vh] max-h-[90vh] w-[92vw] max-w-5xl flex-col gap-0 overflow-hidden p-0 sm:max-w-5xl">
          <DialogHeader className="border-b px-6 py-4">
            <div className="flex items-center justify-between gap-2">
              <DialogTitle>我的 Agent</DialogTitle>
              <Button variant="outline" size="sm" onClick={() => reload()} disabled={loading}>
                <RefreshCw className="size-4" />
                刷新
              </Button>
            </div>
          </DialogHeader>

          <div className="flex min-h-0 flex-1">
            {!detailOnly && (
              <div className="flex w-64 shrink-0 flex-col border-r">
                <div className="p-2">
                  <Button className="w-full justify-start" variant="outline" onClick={startCreate}>
                    <Plus className="size-4" />
                    新建 Agent
                  </Button>
                </div>
                <ScrollArea className="min-h-0 flex-1 px-2 pb-2">
                  {loading && agents.length === 0 ? (
                    <div className="flex h-24 items-center justify-center"><Spinner /></div>
                  ) : agents.length === 0 && !isNew ? (
                    <div className="flex flex-col items-center gap-2 px-2 py-8 text-center text-sm text-muted-foreground">
                      <Bot className="size-8 opacity-40" />
                      <p>还没有 Agent，点上方新建。</p>
                    </div>
                  ) : (
                    <div className="flex flex-col gap-1">
                      {isNew && (
                        <div className="rounded-md border border-dashed bg-accent/50 px-3 py-2 text-sm">
                          <div className="font-medium">{form.displayName || "新 Agent"}</div>
                          <div className="text-xs text-muted-foreground">未保存</div>
                        </div>
                      )}
                      {agents.map((agent) => (
                        <button
                          key={agent.id}
                          onClick={() => selectAgent(agent)}
                          className={cn(
                            "flex items-center gap-2 rounded-md px-3 py-2 text-left text-sm hover:bg-accent",
                            !isNew && selectedId === agent.id && "bg-accent",
                          )}
                        >
                          <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary"><Bot className="size-4" /></div>
                          <div className="min-w-0 flex-1">
                            <div className="truncate font-medium">{agent.display_name || agent.name}</div>
                            <div className="truncate text-xs text-muted-foreground">{agent.main_model || agent.model || "未设置模型"}</div>
                          </div>
                          {!agent.enabled && <Badge variant="outline" className="shrink-0 text-[10px]">停用</Badge>}
                        </button>
                      ))}
                    </div>
                  )}
                </ScrollArea>
              </div>
            )}
            <div className="flex min-w-0 flex-1 flex-col">
              {!hasSelection ? (
                <div className="flex h-full flex-col items-center justify-center gap-2 text-muted-foreground">
                  <Bot className="size-10 opacity-40" />
                  <p>选择左侧 Agent 查看配置，或新建一个。</p>
                </div>
              ) : (
                <>
                  <div className="flex items-center justify-between gap-2 border-b px-6 py-3">
                    <div className="min-w-0">
                      <div className="truncate font-medium">
                        {isNew ? "新建 Agent" : editing?.display_name || editing?.name}
                      </div>
                      <div className="truncate text-xs text-muted-foreground">
                        {form.mainModel || "未设置模型"}
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      {editing && (
                        <>
                          <div className="flex items-center gap-2">
                            <Label className="text-xs text-muted-foreground">启用</Label>
                            <Switch
                              checked={editing.enabled}
                              onCheckedChange={() => handleToggle(editing)}
                            />
                          </div>
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            onClick={() => setToDelete(editing)}
                          >
                            <Trash2 className="size-4" />
                          </Button>
                        </>
                      )}
                    </div>
                  </div>

                  <Tabs defaultValue="basic" className="flex min-h-0 flex-1 flex-col gap-0">
                    <div className="px-6 pt-3">
                      <TabsList className="w-full flex-wrap">
                        <TabsTrigger value="basic">基础</TabsTrigger>
                        <TabsTrigger value="model">模型</TabsTrigger>
                        <TabsTrigger value="tools">工具</TabsTrigger>
                        <TabsTrigger value="memory">记忆</TabsTrigger>
                        <TabsTrigger value="security">安全</TabsTrigger>
                        <TabsTrigger value="guardian">守护</TabsTrigger>
                      </TabsList>
                    </div>
                    <div className="min-h-0 flex-1 overflow-auto px-6 py-4">
                      {/* 基础 */}
                      <TabsContent value="basic" className="space-y-4">
                        <div className="space-y-2">
                          <Label>显示名称</Label>
                          <Input
                            value={form.displayName}
                            onChange={(e) => setField("displayName", e.target.value)}
                            placeholder="例如：我的助手"
                          />
                        </div>
                        <div className="space-y-2">
                          <Label>描述</Label>
                          <Input
                            value={form.description}
                            onChange={(e) => setField("description", e.target.value)}
                            placeholder="可选"
                          />
                        </div>
                        <div className="space-y-2">
                          <Label>系统提示词</Label>
                          <Textarea
                            rows={5}
                            value={form.systemPrompt}
                            onChange={(e) => setField("systemPrompt", e.target.value)}
                            placeholder="定义 Agent 的角色与行为"
                          />
                        </div>
                        <div className="space-y-2">
                          <Label>最大轮次</Label>
                          <Input
                            type="number"
                            min={1}
                            value={form.maxTurns}
                            onChange={(e) => setField("maxTurns", Number(e.target.value) || 80)}
                          />
                        </div>
                        <div className="flex items-center justify-between">
                          <Label>启用 Agent</Label>
                          <Switch
                            checked={form.enabled}
                            onCheckedChange={(v) => setField("enabled", v)}
                          />
                        </div>
                      </TabsContent>

                      {/* 模型 */}
                      <TabsContent value="model" className="space-y-4">
                        <p className="text-xs text-muted-foreground">
                          Agent 的 LLM 调用走本系统网关：选择网关 API Key 与模型，token / TPM
                          与请求归属都记在该 Key 下。没有可用 Key 时请联系管理员分配。
                        </p>
                        {/* 主 Agent：网关 Key + 模型 */}
                        <div className="space-y-2">
                          <Label>主 Agent API Key</Label>
                          <SearchableSelect
                            value={form.mainApiKeyId ? String(form.mainApiKeyId) : ""}
                            placeholder={keyOptions.length ? "选择 API Key" : "无可用 Key"}
                            searchPlaceholder="搜索 Key..."
                            emptyText="无匹配的 Key"
                            options={keyOptions}
                            onChange={(v) =>
                              setForm((f) => ({ ...f, mainApiKeyId: Number(v), mainModel: "" }))
                            }
                          />
                        </div>
                        <div className="space-y-2">
                          <Label>主 Agent 模型</Label>
                          <SearchableSelect
                            value={form.mainModel}
                            placeholder={form.mainApiKeyId ? "选择模型" : "请先选择 API Key"}
                            searchPlaceholder="搜索模型..."
                            emptyText="无可用模型"
                            disabled={!form.mainApiKeyId}
                            options={modelOptions(mainModels)}
                            onChange={(v) => setField("mainModel", v)}
                          />
                        </div>
                        {/* 子 Agent：网关 Key + 模型（可留空 = 跟随主） */}
                        <div className="space-y-2 border-t pt-4">
                          <Label>子 Agent API Key</Label>
                          <SearchableSelect
                            value={form.subagentApiKeyId ? String(form.subagentApiKeyId) : ""}
                            placeholder="跟随主 Agent"
                            searchPlaceholder="搜索 Key..."
                            emptyText="无匹配的 Key"
                            options={[
                              { value: "0", label: "跟随主 Agent" },
                              ...keyOptions,
                            ]}
                            onChange={(v) =>
                              setForm((f) => ({
                                ...f,
                                subagentApiKeyId: v === "0" ? null : Number(v),
                                subagentModel: "",
                              }))
                            }
                          />
                        </div>
                        {form.subagentApiKeyId ? (
                          <div className="space-y-2">
                            <Label>子 Agent 模型</Label>
                            <SearchableSelect
                              value={form.subagentModel}
                              placeholder="选择模型"
                              searchPlaceholder="搜索模型..."
                              emptyText="无可用模型"
                              options={modelOptions(subagentModels)}
                              onChange={(v) => setField("subagentModel", v)}
                            />
                          </div>
                        ) : null}
                        <p className="text-xs text-muted-foreground">
                          子 Agent 用于并行子任务；留空则与主 Agent 用同一 Key 和模型。
                        </p>
                        <div className="flex items-center justify-between">
                          <Label>思考模式</Label>
                          <Switch
                            checked={form.thinkingEnabled}
                            onCheckedChange={(v) => setField("thinkingEnabled", v)}
                          />
                        </div>
                        {form.thinkingEnabled && (
                          <div className="space-y-2">
                            <Label>思考强度</Label>
                            <Select
                              value={form.reasoningEffort}
                              onValueChange={(v) => setField("reasoningEffort", v)}
                            >
                              <SelectTrigger>
                                <SelectValue />
                              </SelectTrigger>
                              <SelectContent>
                                {REASONING_EFFORTS.map((r) => (
                                  <SelectItem key={r} value={r}>
                                    {r}
                                  </SelectItem>
                                ))}
                              </SelectContent>
                            </Select>
                          </div>
                        )}
                      </TabsContent>

                      {/* 工具 */}
                      <TabsContent value="tools" className="space-y-4">
                        <div className="space-y-2">
                          <Label>内置工具</Label>
                          <p className="text-xs text-muted-foreground">
                            以下工具随 Agent 固定挂载，无需配置。
                          </p>
                          <div className="flex flex-wrap gap-1.5">
                            {BUILTIN_TOOLS.map((t) => (
                              <Badge key={t} variant="secondary" className="font-mono text-[11px]">
                                {t}
                              </Badge>
                            ))}
                          </div>
                        </div>
                        <div className="flex items-center justify-between border-t pt-4">
                          <div>
                            <Label>定时任务</Label>
                            <p className="text-xs text-muted-foreground">允许 Agent 创建定时任务。</p>
                          </div>
                          <Switch
                            checked={form.schedulerEnabled}
                            onCheckedChange={(v) => setField("schedulerEnabled", v)}
                          />
                        </div>
                        <McpServiceSection
                          available={availableMcp}
                          loading={mcpLoading}
                          onLoad={ensureAvailableMcp}
                          selected={form.mcpServers}
                          onChange={(next) => setField("mcpServers", next)}
                        />
                      </TabsContent>

                      {/* 记忆 */}
                      <TabsContent value="memory" className="space-y-4">
                        <div className="flex items-center justify-between">
                          <div>
                            <Label>记忆系统</Label>
                            <p className="text-xs text-muted-foreground">跨对话保留洞察与事实。</p>
                          </div>
                          <Switch
                            checked={form.memoryEnabled}
                            onCheckedChange={(v) => setField("memoryEnabled", v)}
                          />
                        </div>
                        <div className="flex items-center justify-between border-t pt-4">
                          <div>
                            <Label>自动学习技能</Label>
                            <p className="text-xs text-muted-foreground">从对话中沉淀可复用技能。</p>
                          </div>
                          <Switch
                            checked={form.skillAutoLearn}
                            onCheckedChange={(v) => setField("skillAutoLearn", v)}
                          />
                        </div>
                        {editing?.stats && (
                          <div className="grid grid-cols-3 gap-2 border-t pt-4 text-center">
                            <div>
                              <div className="text-lg font-semibold">{editing.stats.insights}</div>
                              <div className="text-xs text-muted-foreground">L1 洞察</div>
                            </div>
                            <div>
                              <div className="text-lg font-semibold">{editing.stats.facts}</div>
                              <div className="text-xs text-muted-foreground">L2 事实</div>
                            </div>
                            <div>
                              <div className="text-lg font-semibold">{editing.stats.skills}</div>
                              <div className="text-xs text-muted-foreground">L3 技能</div>
                            </div>
                          </div>
                        )}
                      </TabsContent>

                      {/* 安全 */}
                      <TabsContent value="security" className="space-y-4">
                        <div className="space-y-2">
                          <Label>禁止访问模式</Label>
                          <Textarea
                            rows={3}
                            value={form.deniedPatterns}
                            onChange={(e) => setField("deniedPatterns", e.target.value)}
                            placeholder="/etc/, /var/, .env, .git/, node_modules/"
                          />
                          <p className="text-xs text-muted-foreground">
                            逗号分隔。Agent 的文件工具不会触碰匹配这些模式的路径。
                          </p>
                        </div>
                        <div className="space-y-1 border-t pt-4 text-xs text-muted-foreground">
                          <div>
                            工作目录：<code className="font-mono">{editing?.workspace_root || "agent/workspace"}</code>
                          </div>
                          <div>
                            可访问根：
                            <code className="font-mono">
                              {(editing?.allowed_roots || DEFAULT_ALLOWED_ROOTS).join(", ")}
                            </code>
                          </div>
                        </div>
                      </TabsContent>

                      {/* 守护 */}
                      <TabsContent value="guardian" className="space-y-4">
                        <div className="flex items-center justify-between">
                          <div>
                            <Label>守护模式</Label>
                            <p className="text-xs text-muted-foreground">定期自检并推进未完成目标。</p>
                          </div>
                          <Switch
                            checked={form.guardianEnabled}
                            onCheckedChange={(v) => setField("guardianEnabled", v)}
                          />
                        </div>
                        {form.guardianEnabled && (
                          <div className="space-y-2">
                            <Label>检查间隔（秒）</Label>
                            <Input
                              type="number"
                              min={30}
                              value={form.guardianInterval}
                              onChange={(e) =>
                                setField("guardianInterval", Number(e.target.value) || 300)
                              }
                            />
                          </div>
                        )}
                        <div className="flex items-center justify-between border-t pt-4">
                          <div>
                            <Label>自主运行</Label>
                            <p className="text-xs text-muted-foreground">
                              允许 Agent 无人工介入持续运行。请谨慎开启。
                            </p>
                          </div>
                          <Switch
                            checked={form.autonomousEnabled}
                            onCheckedChange={(v) => setField("autonomousEnabled", v)}
                          />
                        </div>
                      </TabsContent>
                    </div>
                  </Tabs>

                  <div className="flex justify-end gap-2 border-t px-6 py-4">
                    <Button onClick={handleSave} disabled={saving}>
                      {saving && <Spinner className="mr-2 size-4" />}
                      {editing ? "保存" : "创建"}
                    </Button>
                  </div>
                </>
              )}
            </div>
          </div>
        </DialogContent>
      </Dialog>

      <AlertDialog open={!!toDelete} onOpenChange={(open) => !open && setToDelete(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除 Agent</AlertDialogTitle>
            <AlertDialogDescription>
              确定删除「{toDelete?.display_name || toDelete?.name}」？该操作不可撤销。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>取消</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                handleDelete()
              }}
              disabled={deleting}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {deleting ? "删除中…" : "删除"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
