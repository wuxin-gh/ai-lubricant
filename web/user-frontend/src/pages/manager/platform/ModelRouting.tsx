/**
 * 自定义模型路由（平台管理页）。
 * 从 admin-frontend 的 antd 版重写为 shadcn；数据层继续复用 `@admin/api/*`（纯 axios）。
 * 交互、状态、API 调用、校验与错误路径与原版保持一致。
 */
import { useState, useEffect, useCallback } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { Check, ChevronsUpDown, CircleHelp, Copy, Eye, Pencil, RefreshCw, X } from 'lucide-react'
import { toast } from 'sonner'
import { AdminPage, SectionCard } from '@/components/manager/platform-page'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Spinner } from '@/components/ui/spinner'
import { Switch } from '@/components/ui/switch'
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { cn } from '@/lib/utils'
import {
  createModelGroup,
  deleteModelGroup,
  getModelRoutingWithFallback,
  updateModelGroup,
} from '@admin/api/modelRouting'
import { getProviderAccounts, getProviderDetail } from '@admin/api/providers'
import type { ModelRouteProvider, ModelRoutingResponse, ProviderAccount, ProviderLite } from '@admin/types/admin'
import { UnifiedProviderModal } from '@admin/pages/Channels/Channels'

// ==================== Draft 类型 ====================

interface GroupDraft extends Record<string, unknown> {
  name: string
  remark: string
  enabled: boolean
  aliases: string[]
  models: string[]
  provider_whitelist: string[]
  provider_blacklist: string[]
  backup_model_group: string
  response_model: string
  metadata_model: string
}

type GroupModalState =
  | { mode: 'create'; draft: GroupDraft }
  | { mode: 'edit'; originalName: string; draft: GroupDraft }

// ==================== 工具函数 ====================

function textValue(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function boolValue(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : []
}

function numberValue(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string') {
    const parsed = Number(value)
    if (Number.isFinite(parsed)) return parsed
    const time = Date.parse(value)
    if (Number.isFinite(time)) return time
  }
  return fallback
}

function groupDraftFromRaw(name?: string, raw?: Record<string, unknown>): GroupDraft {
  if (!raw) {
    return {
      name: name ?? '',
      remark: '',
      enabled: true,
      aliases: [],
      models: [],
      provider_whitelist: [],
      provider_blacklist: [],
      backup_model_group: '',
      response_model: '',
      metadata_model: '',
    }
  }

  return {
    name: textValue(raw.name) || name || '',
    remark: textValue(raw.remark),
    enabled: boolValue(raw.enabled, true),
    aliases: stringList(raw.aliases),
    models: stringList(raw.models),
    provider_whitelist: stringList(raw.provider_whitelist),
    provider_blacklist: stringList(raw.provider_blacklist),
    backup_model_group: textValue(raw.backup_model_group || raw.backup_group),
    response_model: textValue(raw.response_model),
    metadata_model: textValue(raw.metadata_model),
  }
}

function groupPayload(draft: GroupDraft): Record<string, unknown> {
  return {
    name: draft.name.trim(),
    remark: draft.remark.trim(),
    enabled: draft.enabled,
    aliases: draft.aliases.map((s) => s.trim()).filter(Boolean),
    models: draft.models.map((model) => model.trim()).filter(Boolean),
    provider_whitelist: draft.provider_whitelist.map((s) => s.trim()).filter(Boolean),
    provider_blacklist: draft.provider_blacklist.map((s) => s.trim()).filter(Boolean),
    backup_model_group: draft.backup_model_group.trim() || null,
    response_model: draft.response_model.trim(),
    metadata_model: draft.metadata_model.trim() || null,
  }
}

function modelName(raw: Record<string, unknown>): string {
  return textValue(raw.model_id || raw.id || raw.name || raw.upstream_model_id)
}

function providerFilterSummary(record: Record<string, unknown>): string {
  const whitelist = stringList(record.provider_whitelist)
  const blacklist = stringList(record.provider_blacklist)
  if (whitelist.length) return `白名单：${whitelist.join(', ')}`
  if (blacklist.length) return `黑名单：${blacklist.join(', ')}`
  return '不限制渠道'
}

// 单个可用渠道视图：渠道 + 命中的成员模型 + 渠道账号
interface AvailableChannel {
  name: string
  remark: string
  enabled: boolean
  accounts: string[]
  matchedModels: string[]
}

// 计算某自定义模型的可用渠道：与后端 model_group_allows_provider 一致的白/黑名单判定，
// 叠加"渠道确实承载该组任一成员模型"的交集判定。只读展示，不改变路由行为。
function computeAvailableChannels(draft: GroupDraft, providers: ModelRouteProvider[]): AvailableChannel[] {
  const whitelist = new Set(draft.provider_whitelist)
  const blacklist = new Set(draft.provider_blacklist)
  const groupModels = new Set(draft.models)
  const result: AvailableChannel[] = []
  for (const provider of providers) {
    if (whitelist.size && !whitelist.has(provider.name)) continue
    if (blacklist.size && blacklist.has(provider.name)) continue
    const matchedModels = (provider.models ?? []).filter((model) => groupModels.has(model))
    if (!matchedModels.length) continue
    result.push({
      name: provider.name,
      remark: provider.remark || '',
      enabled: provider.enabled !== false,
      accounts: provider.accounts ?? [],
      matchedModels,
    })
  }
  return result
}

// 卡片上模型/渠道过滤标签的最大展示数量，超出折叠为"+N"
const CARD_TAG_LIMIT = 5

// ==================== 色调与标签 ====================

type StatusTone = 'green' | 'yellow' | 'red' | 'muted'

const TONE_TEXT: Record<StatusTone, string> = {
  green: 'text-green-600 dark:text-green-400',
  yellow: 'text-yellow-600 dark:text-yellow-400',
  red: 'text-red-600 dark:text-red-400',
  muted: 'text-muted-foreground',
}

const TONE_DOT: Record<StatusTone, string> = {
  green: 'bg-green-600 dark:bg-green-400',
  yellow: 'bg-yellow-600 dark:bg-yellow-400',
  red: 'bg-red-600 dark:bg-red-400',
  muted: 'bg-muted-foreground',
}

// antd Tag color → tailwind 边框/文字色
type TagTone = 'green' | 'purple' | 'blue' | 'orange' | 'geekblue' | 'cyan' | 'default'
const TAG_TONE: Record<TagTone, string> = {
  green: 'border-green-600/40 text-green-700 dark:border-green-400/40 dark:text-green-400',
  purple: 'border-purple-600/40 text-purple-700 dark:border-purple-400/40 dark:text-purple-400',
  blue: 'border-blue-600/40 text-blue-700 dark:border-blue-400/40 dark:text-blue-400',
  orange: 'border-orange-600/40 text-orange-700 dark:border-orange-400/40 dark:text-orange-400',
  geekblue: 'border-indigo-600/40 text-indigo-700 dark:border-indigo-400/40 dark:text-indigo-400',
  cyan: 'border-cyan-600/40 text-cyan-700 dark:border-cyan-400/40 dark:text-cyan-400',
  default: '',
}

function ColorTag({ tone, className, children }: { tone: TagTone; className?: string; children: ReactNode }) {
  return (
    <Badge variant="outline" className={cn(TAG_TONE[tone], className)}>
      {children}
    </Badge>
  )
}

// 卡片上的渠道过滤：白/黑名单以标签展示并截断到前 N 个，其余折叠为"+N"；不限制时给一句说明。
// 标签文案取渠道备注名（resolveLabel），白名单用绿色、黑名单用橙色区分。
function renderFilterTags(record: Record<string, unknown>, resolveLabel: (name: string) => string): ReactNode {
  const whitelist = stringList(record.provider_whitelist)
  const blacklist = stringList(record.provider_blacklist)
  const items = whitelist.length ? whitelist : blacklist
  if (!items.length) {
    return <span className="text-[13px] text-muted-foreground">不限制渠道</span>
  }
  const tone: TagTone = whitelist.length ? 'green' : 'orange'
  const overflow = items.slice(CARD_TAG_LIMIT)
  return (
    <div className="flex flex-wrap items-center gap-1">
      {items.slice(0, CARD_TAG_LIMIT).map((item) => (
        <ColorTag key={item} tone={tone}>{resolveLabel(item)}</ColorTag>
      ))}
      {overflow.length ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="cursor-help">
              <ColorTag tone={tone}>+{overflow.length}</ColorTag>
            </span>
          </TooltipTrigger>
          <TooltipContent>{overflow.map(resolveLabel).join('、')}</TooltipContent>
        </Tooltip>
      ) : null}
    </div>
  )
}

// 账号状态徽标：与渠道页 getAccountBadge 口径一致（已冻结 > 已禁用 > 认证态）
type AccountBadge = { label: string; tone: StatusTone }
function getAccountBadge(a: ProviderAccount): AccountBadge {
  if (a.cooldown) return { label: '已冻结', tone: 'yellow' }
  if (a.switch === false) return { label: '已禁用', tone: 'muted' }
  if (a.auth === true) return { label: '已认证', tone: 'green' }
  if (a.auth === false) {
    if (a.auth_error?.includes('等待自动刷新')) return { label: '已过期', tone: 'yellow' }
    if (a.auth_error?.includes('需人工')) return { label: '需重新登录', tone: 'red' }
    return { label: '未认证', tone: 'red' }
  }
  return { label: '待检查', tone: 'muted' }
}

// 渠道级状态：由账号态聚合。有可用账号（已认证且未冻结未禁用）即为"可用"，
// 否则若全部冻结/禁用/未认证则相应降级；无账号则"无可用账号"。
function summarizeChannelStatus(enabled: boolean, accounts: ProviderAccount[] | undefined): AccountBadge {
  if (!enabled) return { label: '渠道已禁用', tone: 'muted' }
  if (accounts === undefined) return { label: '加载中', tone: 'muted' }
  if (!accounts.length) return { label: '无账号', tone: 'muted' }
  const usable = accounts.some((a) => a.switch !== false && !a.cooldown && a.auth === true)
  if (usable) return { label: '可用', tone: 'green' }
  if (accounts.every((a) => a.switch === false)) return { label: '账号全禁用', tone: 'muted' }
  if (accounts.some((a) => a.cooldown)) return { label: '账号冻结中', tone: 'yellow' }
  return { label: '无可用账号', tone: 'red' }
}

// ==================== 样式 ====================

const gridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(380px, 1fr))',
  gap: '14px',
}

const channelsGridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))',
  gap: '12px',
}

// ==================== 通用小组件 ====================

function FieldLabel({ label, hint }: { label: string; hint?: string }) {
  return (
    <Label className="mb-1.5 flex items-center gap-1.5 text-[13px] font-bold text-foreground">
      <span>{label}</span>
      {hint ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="cursor-help text-muted-foreground">
              <CircleHelp className="size-3" />
            </span>
          </TooltipTrigger>
          <TooltipContent className="max-w-sm">{hint}</TooltipContent>
        </Tooltip>
      ) : null}
    </Label>
  )
}

function Field({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col">
      <FieldLabel label={label} hint={hint} />
      {children}
    </div>
  )
}

interface Option {
  value: string
  label: string
}

// 渠道白/黑名单/模型搜索：同时按 value 与 label 过滤（对齐原 providerFilterOption）
function optionMatches(option: Option, keyword: string): boolean {
  const k = keyword.trim().toLowerCase()
  if (!k) return true
  return option.value.toLowerCase().includes(k) || option.label.toLowerCase().includes(k)
}

// 多选：Popover + Command 手动过滤（替代 antd Select mode="multiple"）
function MultiSelect({
  value,
  onChange,
  options,
  placeholder,
}: {
  value: string[]
  onChange: (value: string[]) => void
  options: Option[]
  placeholder?: string
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const selectedSet = new Set(value)
  const labelOf = (v: string) => options.find((o) => o.value === v)?.label ?? v
  const toggle = (v: string) => {
    if (selectedSet.has(v)) onChange(value.filter((item) => item !== v))
    else onChange([...value, v])
  }
  const filtered = options.filter((o) => optionMatches(o, search))
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="outline" role="combobox" aria-expanded={open} className="h-auto min-h-9 w-full justify-between">
          <span className="flex flex-1 flex-wrap items-center gap-1 py-0.5 text-left">
            {value.length ? (
              value.map((v) => (
                <Badge key={v} variant="secondary" className="gap-1">
                  {labelOf(v)}
                  <span
                    role="button"
                    tabIndex={-1}
                    className="opacity-60 hover:opacity-100"
                    onClick={(e) => {
                      e.stopPropagation()
                      toggle(v)
                    }}
                  >
                    <X className="size-3" />
                  </span>
                </Badge>
              ))
            ) : (
              <span className="text-muted-foreground">{placeholder}</span>
            )}
          </span>
          <ChevronsUpDown className="ml-1 size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-[var(--radix-popover-trigger-width)] p-0" align="start">
        <Command shouldFilter={false}>
          <CommandInput placeholder="搜索..." value={search} onValueChange={setSearch} />
          <CommandList>
            <CommandEmpty>无匹配项</CommandEmpty>
            {filtered.map((opt) => (
              <CommandItem key={opt.value} value={opt.value} onSelect={() => toggle(opt.value)}>
                <span className="flex-1">{opt.label}</span>
                {selectedSet.has(opt.value) ? <Check className="size-4" /> : null}
              </CommandItem>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

// 单选（可搜索、可清除）：替代 antd Select showSearch allowClear
function SearchSelect({
  value,
  onChange,
  options,
  placeholder,
}: {
  value: string | undefined
  onChange: (value: string | undefined) => void
  options: Option[]
  placeholder?: string
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const selectedLabel = value ? options.find((o) => o.value === value)?.label ?? value : ''
  const filtered = options.filter((o) => optionMatches(o, search))
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="outline" role="combobox" aria-expanded={open} className="w-full justify-between font-normal">
          <span className={cn('flex-1 truncate text-left', value ? '' : 'text-muted-foreground')}>
            {value ? selectedLabel : placeholder}
          </span>
          <span className="flex items-center gap-1">
            {value ? (
              <span
                role="button"
                tabIndex={-1}
                className="opacity-60 hover:opacity-100"
                onClick={(e) => {
                  e.stopPropagation()
                  onChange(undefined)
                }}
              >
                <X className="size-4" />
              </span>
            ) : null}
            <ChevronsUpDown className="size-4 shrink-0 opacity-50" />
          </span>
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-[var(--radix-popover-trigger-width)] p-0" align="start">
        <Command shouldFilter={false}>
          <CommandInput placeholder="搜索..." value={search} onValueChange={setSearch} />
          <CommandList>
            <CommandEmpty>无匹配项</CommandEmpty>
            {filtered.map((opt) => (
              <CommandItem
                key={opt.value}
                value={opt.value}
                onSelect={() => {
                  onChange(opt.value)
                  setOpen(false)
                }}
              >
                <span className="flex-1">{opt.label}</span>
                {value === opt.value ? <Check className="size-4" /> : null}
              </CommandItem>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

// 标签录入：替代 antd Select mode="tags"（回车添加、退格删除）
function TagsInput({
  value,
  onChange,
  placeholder,
}: {
  value: string[]
  onChange: (value: string[]) => void
  placeholder?: string
}) {
  const [input, setInput] = useState('')
  const add = () => {
    const t = input.trim()
    if (t && !value.includes(t)) onChange([...value, t])
    setInput('')
  }
  return (
    <div className="flex min-h-9 w-full flex-wrap items-center gap-1.5 rounded-md border border-input bg-transparent px-2.5 py-1.5 text-sm shadow-xs focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50 dark:bg-input/30">
      {value.map((tag) => (
        <Badge key={tag} variant="secondary" className="gap-1">
          {tag}
          <span
            role="button"
            tabIndex={-1}
            className="opacity-60 hover:opacity-100"
            onClick={() => onChange(value.filter((t) => t !== tag))}
          >
            <X className="size-3" />
          </span>
        </Badge>
      ))}
      <input
        className="min-w-16 flex-1 bg-transparent outline-none placeholder:text-muted-foreground"
        value={input}
        placeholder={value.length ? '' : placeholder}
        onChange={(e) => setInput(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.preventDefault()
            add()
          } else if (e.key === 'Backspace' && !input && value.length) {
            onChange(value.slice(0, -1))
          }
        }}
        onBlur={add}
      />
    </div>
  )
}

function ModalShell({ title, error, saving, onClose, onSave, children }: {
  title: string
  error: string | null
  saving: boolean
  onClose: () => void
  onSave: () => void
  children: ReactNode
}) {
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent className="flex max-h-[85vh] max-w-[1000px] sm:max-w-[1000px] flex-col gap-4">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        <div className="flex max-h-[72vh] flex-col gap-[18px] overflow-auto pr-1">
          {error ? (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          ) : null}
          {children}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>取消</Button>
          <Button onClick={onSave} disabled={saving}>
            {saving ? <Spinner /> : null}
            保存当前项
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// ==================== 主组件 ====================

export function ModelRouting() {
  const [data, setData] = useState<ModelRoutingResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [groupModal, setGroupModal] = useState<GroupModalState | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)
  // 查看可用渠道弹框：记录被查看的自定义模型名，渠道数据从已加载的 data.providers 现算
  const [channelsModal, setChannelsModal] = useState<{ name: string; draft: GroupDraft } | null>(null)
  // 弹框打开时按命中渠道逐个拉取账号实时状态：{ 渠道名: 账号列表 }；渠道级状态由账号态聚合而来
  const [channelAccounts, setChannelAccounts] = useState<Record<string, ProviderAccount[]>>({})
  const [channelsLoading, setChannelsLoading] = useState(false)
  // 就地打开的渠道编辑弹框：复用渠道页 UnifiedProviderModal，仅需一个最小 ProviderLite 定位目标，其余数据由弹框自行按 id 拉取
  const [editorProvider, setEditorProvider] = useState<ProviderLite | null>(null)

  const loadData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const result = await getModelRoutingWithFallback()
      setData(result)
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取自定义模型配置失败')
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadData()
  }, [loadData])

  const groups = data?.model_groups.groups ?? {}
  // 按创建时间升序排序（后端 list_model_groups 已 ORDER BY created_at ASC，但前端聚合后仍需稳定排序）
  const groupEntries = Object.entries(groups)
    .map(([name, raw]) => ({
      name,
      group: raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {},
      createdAt: numberValue((raw as Record<string, unknown> | undefined)?.created_at, 0),
    }))
    .sort((a, b) => a.createdAt - b.createdAt || a.name.localeCompare(b.name))

  const providers = data?.providers ?? []
  // 选择模型只能是真实模型：过滤掉自定义模型（type === "model_group"）条目
  const modelOptions = data?.models
    .filter((m) => m.type !== 'model_group')
    .map(modelName)
    .filter(Boolean) ?? []
  const groupOptions = groupEntries.map(({ name }) => name).filter(Boolean)
  // 渠道内部名 -> 展示名（备注优先）；卡片与弹框统一按备注名展示渠道
  const providerLabel = (providerName: string): string => {
    const hit = providers.find((p) => p.name === providerName)
    return hit ? hit.remark || hit.name : providerName
  }

  const setGroupDraft = (updater: (draft: GroupDraft) => GroupDraft) => {
    setGroupModal((current) => (current ? { ...current, draft: updater(current.draft) } : current))
  }

  const openGroup = (name?: string, raw?: Record<string, unknown>) => {
    setModalError(null)
    const draft = groupDraftFromRaw(name, raw)
    if (name && raw) setGroupModal({ mode: 'edit', originalName: name, draft })
    else setGroupModal({ mode: 'create', draft })
  }

  // 按命中渠道逐个拉取账号实时状态；供打开弹框与手动刷新复用
  const loadChannelAccounts = useCallback(async (draft: GroupDraft) => {
    const matched = computeAvailableChannels(draft, providers)
    setChannelAccounts({})
    if (!matched.length) return
    setChannelsLoading(true)
    try {
      const entries = await Promise.all(
        matched.map(async (channel) => {
          try {
            const accounts = await getProviderAccounts(channel.name)
            return [channel.name, accounts] as const
          } catch {
            return [channel.name, [] as ProviderAccount[]] as const
          }
        }),
      )
      setChannelAccounts(Object.fromEntries(entries))
    } finally {
      setChannelsLoading(false)
    }
  }, [providers])

  const openChannels = (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    setChannelsModal({ name, draft })
    void loadChannelAccounts(draft)
  }

  // 就地打开该渠道的编辑弹框：先拉渠道详情拿到 custom_channel/builtin_type/protocol，
  // 这几项决定弹框展示哪些 tab（UnifiedProviderModal 的 isCustom 读的是 provider 而非重载后的 detail），
  // 因此必须在打开前带准，否则内置渠道会被当自定义渠道渲染错 tab。
  const openChannelEditor = async (providerName: string) => {
    const hit = providers.find((p) => p.name === providerName)
    const base: ProviderLite = {
      id: providerName,
      name: providerName,
      enabled: hit ? hit.enabled !== false : true,
      remark: hit?.remark || '',
      custom_channel: false,
      builtin_type: '',
      protocol: null,
      models: hit?.models ?? [],
    }
    try {
      const detail = await getProviderDetail(providerName)
      setEditorProvider({
        ...base,
        enabled: detail.enabled !== false,
        remark: detail.remark || base.remark,
        custom_channel: detail.custom_channel ?? false,
        builtin_type: detail.builtin_type || '',
        protocol: detail.protocol ?? null,
      })
    } catch {
      // 详情拉取失败时退化为快照数据，仍可打开弹框（弹框内部会再拉一次并展示错误）
      setEditorProvider(base)
    }
  }

  const afterMutation = async (messageText: string) => {
    toast.success(messageText)
    await loadData()
  }

  const saveGroup = async () => {
    if (!groupModal) return
    const payload = groupPayload(groupModal.draft)
    const name = textValue(payload.name)
    const models = Array.isArray(payload.models) ? payload.models : []
    if (!name) {
      setModalError('自定义模型名称不能为空')
      return
    }
    if (!models.length) {
      setModalError('至少需要一个模型')
      return
    }
    setSaving(true)
    setModalError(null)
    try {
      if (groupModal.mode === 'create') await createModelGroup(payload)
      else await updateModelGroup(groupModal.originalName, payload)
      setGroupModal(null)
      await afterMutation('自定义模型已保存')
    } catch (err) {
      setModalError(err instanceof Error ? err.message : '保存自定义模型失败')
    } finally {
      setSaving(false)
    }
  }

  const toggleGroup = async (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    setSaving(true)
    try {
      await updateModelGroup(name, groupPayload({ ...draft, enabled: !draft.enabled }))
      await afterMutation(draft.enabled ? '自定义模型已禁用' : '自定义模型已启用')
    } finally {
      setSaving(false)
    }
  }

  const removeGroup = async (name: string) => {
    if (!window.confirm(`确认删除自定义模型 ${name}？`)) return
    await deleteModelGroup(name)
    await afterMutation('自定义模型已删除')
  }

  const copyGroup = async (name: string, raw: Record<string, unknown>) => {
    const newName = window.prompt('请输入新自定义模型名称', `${name}-copy`)
    const trimmed = newName?.trim() ?? ''
    if (!trimmed) {
      window.alert('名称不能为空')
      return
    }
    if (Object.prototype.hasOwnProperty.call(groups, trimmed)) {
      window.alert('名称已存在')
      return
    }
    const draft = { ...groupDraftFromRaw(name, raw), name: trimmed }
    await createModelGroup(groupPayload(draft))
    await afterMutation('自定义模型已复制')
  }

  // ==================== 卡片渲染 ====================

  const renderGroupCard = (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    const title = draft.remark || name
    const aliasTags = draft.aliases
    return (
      <article key={name} className="relative overflow-hidden rounded-lg border bg-card p-[18px] shadow-sm">
        <div className="mb-3 flex justify-between gap-3">
          <div className="flex flex-col gap-1.5">
            <h3 className="m-0 text-lg font-semibold text-foreground">{title}</h3>
            <div className="flex flex-wrap items-center gap-1.5">
              <ColorTag tone="green">{name}</ColorTag>
              {aliasTags.length ? aliasTags.map((alias) => (
                <ColorTag key={alias} tone="purple">{alias}</ColorTag>
              )) : null}
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Switch checked={draft.enabled} disabled={saving} onCheckedChange={() => void toggleGroup(name, raw)} />
            <span className="text-xs text-muted-foreground">{draft.enabled ? '启用' : '禁用'}</span>
          </div>
        </div>
        <div className="flex flex-col gap-3">
          <div>
            <div className="mb-1.5 text-[11px] font-extrabold text-muted-foreground">模型列表</div>
            {draft.models.length ? (
              <div className="flex flex-wrap items-center gap-1">
                {draft.models.slice(0, CARD_TAG_LIMIT).map((model) => (
                  <ColorTag key={model} tone="blue">{model}</ColorTag>
                ))}
                {draft.models.length > CARD_TAG_LIMIT ? (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <span className="cursor-help">
                        <ColorTag tone="blue">+{draft.models.length - CARD_TAG_LIMIT}</ColorTag>
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>{draft.models.slice(CARD_TAG_LIMIT).join('、')}</TooltipContent>
                  </Tooltip>
                ) : null}
              </div>
            ) : (
              <span className="text-[13px] text-muted-foreground">暂无模型</span>
            )}
          </div>
          <div>
            <div className="mb-1.5 text-[11px] font-extrabold text-muted-foreground">渠道过滤</div>
            {renderFilterTags(raw, providerLabel)}
          </div>
          <div>
            <div className="mb-1 flex items-center gap-1.5">
              <span className="text-[11px] font-extrabold text-muted-foreground">备用自定义模型</span>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="cursor-help text-muted-foreground">
                    <CircleHelp className="size-3" />
                  </span>
                </TooltipTrigger>
                <TooltipContent className="max-w-sm">主组所有成员全部不可用时，按此备用自定义模型继续兜底；留空则直接返回错误。</TooltipContent>
              </Tooltip>
            </div>
            <span className="text-[13px] text-foreground">{draft.backup_model_group || '无（直接报错）'}</span>
          </div>
        </div>
        {draft.response_model ? (
          <div className="mt-3">
            <ColorTag tone="geekblue">返回模型名：{draft.response_model}</ColorTag>
          </div>
        ) : null}
        <div className={draft.response_model ? 'mt-2' : 'mt-3'}>
          <ColorTag tone={draft.metadata_model ? 'cyan' : 'default'}>
            元数据：{draft.metadata_model || '最小值'}
          </ColorTag>
        </div>
        <div className="mt-4 flex flex-wrap items-center gap-1">
          <Button variant="ghost" size="sm" className="text-muted-foreground" onClick={() => openGroup(name, raw)}>
            <Pencil /> 详情
          </Button>
          <Button variant="ghost" size="sm" className="text-muted-foreground" onClick={() => openChannels(name, raw)}>
            <Eye /> 渠道状态
          </Button>
          <Button variant="ghost" size="sm" className="text-muted-foreground" onClick={() => void copyGroup(name, raw)}>
            <Copy /> 复制
          </Button>
          <Button variant="ghost" size="sm" className="text-red-600 hover:text-red-600 dark:text-red-400" onClick={() => void removeGroup(name)}>
            删除
          </Button>
        </div>
      </article>
    )
  }

  // ==================== 可用渠道弹框 ====================

  const renderChannelsModal = () => {
    if (!channelsModal) return null
    const { name, draft } = channelsModal
    const title = draft.remark || name
    const channels = computeAvailableChannels(draft, providers)
    const totalAccounts = channels.reduce((sum, ch) => sum + ch.accounts.length, 0)
    return (
      <Dialog open onOpenChange={(o) => { if (!o) setChannelsModal(null) }}>
        <DialogContent className="flex max-h-[88vh] w-[92vw] max-w-[1600px] sm:max-w-[1600px] flex-col gap-4">
          <DialogHeader>
            <DialogTitle>{`查看渠道状态 · ${title}`}</DialogTitle>
          </DialogHeader>
          <div className="flex max-h-[72vh] flex-col gap-4 overflow-auto pr-1">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <Alert className="min-w-[320px] flex-1">
                <AlertDescription>
                  <span>
                    当前配置下命中 <b>{channels.length}</b> 个渠道、<b>{totalAccounts}</b> 个渠道账号。
                    {' '}
                    {providerFilterSummary(groups[name] as Record<string, unknown> ?? {})}。
                  </span>
                  <span className="mt-1 block text-muted-foreground">
                    按渠道白/黑名单叠加「渠道确实承载该自定义模型任一成员模型」的交集计算；账号与渠道状态为拉取时的实时快照，可点刷新更新。
                  </span>
                </AlertDescription>
              </Alert>
              <Button variant="outline" disabled={channelsLoading} onClick={() => void loadChannelAccounts(draft)}>
                {channelsLoading ? <Spinner /> : <RefreshCw />}
                刷新
              </Button>
            </div>
            {channels.length ? (
              <div style={channelsGridStyle}>
                {channels.map((channel) => {
                  const accounts = channelAccounts[channel.name]
                  const channelStatus = summarizeChannelStatus(channel.enabled, accounts)
                  return (
                    <div key={channel.name} className="rounded-md border bg-background p-[14px]">
                      <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <span className="text-[15px] font-bold text-foreground">{channel.remark || channel.name}</span>
                          <Badge
                            variant="outline"
                            className={channelStatus.tone === 'green' ? TAG_TONE.green : TONE_TEXT[channelStatus.tone]}
                          >
                            {channelStatus.label}
                          </Badge>
                        </div>
                        <Button variant="link" size="sm" className="h-auto p-0" onClick={() => void openChannelEditor(channel.name)}>
                          <Pencil /> 编辑渠道
                        </Button>
                      </div>
                      <div className="mb-2.5">
                        <div className="mb-1.5 text-[11px] font-extrabold text-muted-foreground">命中的成员模型（{channel.matchedModels.length}）</div>
                        <div className="flex flex-wrap items-center gap-1">
                          {channel.matchedModels.map((model) => (
                            <ColorTag key={model} tone="blue">{model}</ColorTag>
                          ))}
                        </div>
                      </div>
                      <div>
                        <div className="mb-1.5 text-[11px] font-extrabold text-muted-foreground">渠道账号（{channel.accounts.length}）</div>
                        {accounts === undefined ? (
                          <span className="flex items-center gap-1.5 text-[13px] text-muted-foreground"><Spinner className="size-3" /> 状态加载中…</span>
                        ) : channel.accounts.length ? (
                          <div className="flex w-full flex-col gap-1.5">
                            {channel.accounts.map((username) => {
                              const account = accounts.find((a) => a.username === username)
                              const badge = account ? getAccountBadge(account) : null
                              return (
                                <div key={username} className="flex flex-wrap items-center gap-2">
                                  <Badge variant="outline">{username}</Badge>
                                  {badge ? (
                                    <span className={cn('inline-flex items-center gap-1 text-xs', TONE_TEXT[badge.tone])}>
                                      <span className={cn('inline-block size-1.5 rounded-full', TONE_DOT[badge.tone])} />
                                      {badge.label}
                                    </span>
                                  ) : (
                                    <span className="text-xs text-muted-foreground">状态未知</span>
                                  )}
                                </div>
                              )
                            })}
                          </div>
                        ) : (
                          <span className="text-[13px] text-muted-foreground">暂无账号</span>
                        )}
                      </div>
                    </div>
                  )
                })}
              </div>
            ) : (
              <Empty>
                <EmptyHeader>
                  <EmptyDescription>当前没有承载该自定义模型成员模型且符合渠道过滤的渠道</EmptyDescription>
                </EmptyHeader>
              </Empty>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setChannelsModal(null)}>关闭</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    )
  }

  // ==================== 自定义模型详情弹框 ====================

  const renderGroupModal = () => {
    if (!groupModal) return null
    const draft = groupModal.draft
    // 白/黑名单只列出"承载了当前已选成员模型至少一个"的渠道；未选模型时不做限制。
    // 已在名单里的渠道始终保留为选项，避免历史配置里的渠道被过滤后无法显示/取消。
    const selectedModels = new Set(draft.models)
    const providerSupportsSelected = (p: ModelRouteProvider): boolean =>
      !selectedModels.size || (p.models ?? []).some((m) => selectedModels.has(m))
    const whitelistOptions = providers
      .filter((p) => providerSupportsSelected(p) || draft.provider_whitelist.includes(p.name))
      .map((p) => ({ value: p.name, label: p.remark || p.name }))
    const blacklistOptions = providers
      .filter((p) => providerSupportsSelected(p) || draft.provider_blacklist.includes(p.name))
      .map((p) => ({ value: p.name, label: p.remark || p.name }))
    return (
      <ModalShell title={groupModal.mode === 'create' ? '新增自定义模型' : '自定义模型详情'} error={modalError} saving={saving} onClose={() => setGroupModal(null)} onSave={() => void saveGroup()}>
        {/* 成对字段一行两个：自定义模型 ID + 备注 */}
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '14px' }}>
          <Field label="自定义模型 ID" hint="允许与真实模型或其他自定义模型重名，重名时按创建时间优先解析">
            <Input value={draft.name} readOnly={groupModal.mode === 'edit'} onChange={(event) => setGroupDraft((current) => ({ ...current, name: event.target.value }))} />
          </Field>
          <Field label="备注">
            <Input value={draft.remark} onChange={(event) => setGroupDraft((current) => ({ ...current, remark: event.target.value }))} />
          </Field>
        </div>
        {/* 别名 + 备用自定义模型 */}
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '14px' }}>
          <Field label="别名" hint="别名同样可作为请求入口，重名按创建时间优先；输入后回车添加为一个标签">
            <TagsInput
              value={draft.aliases}
              onChange={(values) => setGroupDraft((current) => ({ ...current, aliases: values.map((v) => v.trim()).filter(Boolean) }))}
              placeholder="输入别名后回车，可多个"
            />
          </Field>
          <Field label="备用自定义模型" hint="主组所有成员全部不可用时，按此备用自定义模型继续兜底；留空则直接返回错误">
            <SearchSelect
              value={draft.backup_model_group || undefined}
              onChange={(value) => setGroupDraft((current) => ({ ...current, backup_model_group: value ?? '' }))}
              placeholder="无（主组全部不可用时直接报错）"
              options={groupOptions.map((name) => ({ value: name, label: name }))}
            />
          </Field>
        </div>
        {/* 返回模型名 + 模型元数据 */}
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '14px' }}>
          <Field label="返回模型名" hint="覆盖对外返回的模型名字段，留空表示按请求名原样返回">
            <Input value={draft.response_model} onChange={(event) => setGroupDraft((current) => ({ ...current, response_model: event.target.value }))} placeholder="留空 = 请求名原样返回" />
          </Field>
          <Field label="模型元数据" hint="选择一个真实模型，该自定义模型对外暴露的元数据（max_tokens、上下文、模态等）采用所选模型的元数据；留空则按成员最小值自动合成">
            <SearchSelect
              value={draft.metadata_model || undefined}
              onChange={(value) => setGroupDraft((current) => ({ ...current, metadata_model: value ?? '' }))}
              placeholder="留空 = 按成员最小值自动合成"
              options={modelOptions.map((m) => ({ value: m, label: m }))}
            />
          </Field>
        </div>
        {/* 渠道白名单：独占一行 */}
        <div>
          <Field label="渠道白名单" hint="只在所选渠道中调用该自定义模型，留空表示不限制；仅列出承载了已选成员模型的渠道">
            <MultiSelect
              value={draft.provider_whitelist}
              onChange={(values) => setGroupDraft((current) => ({ ...current, provider_whitelist: values }))}
              placeholder={selectedModels.size ? '不限制（留空）' : '请先选择模型'}
              options={whitelistOptions}
            />
          </Field>
        </div>
        {/* 渠道黑名单：独占一行 */}
        <div>
          <Field label="渠道黑名单" hint="排除所选渠道，留空表示不限制；仅列出承载了已选成员模型的渠道">
            <MultiSelect
              value={draft.provider_blacklist}
              onChange={(values) => setGroupDraft((current) => ({ ...current, provider_blacklist: values }))}
              placeholder={selectedModels.size ? '不限制（留空）' : '请先选择模型'}
              options={blacklistOptions}
            />
          </Field>
        </div>
        {/* 选择模型：独占一行 */}
        <div>
          <Field label="选择模型" hint="只能选择真实模型（模型广场中的模型），不支持选择其他自定义模型或别名">
            <MultiSelect
              value={draft.models}
              onChange={(values) => setGroupDraft((current) => ({ ...current, models: values }))}
              placeholder="从列表选择真实模型"
              options={modelOptions.map((m) => ({ value: m, label: m }))}
            />
          </Field>
        </div>
      </ModalShell>
    )
  }

  // ==================== 页面渲染 ====================

  return (
    <TooltipProvider>
      <AdminPage
        title="自定义模型"
        description="以卡片管理自定义模型；支持别名、渠道过滤与备用模型；保存、启停、删除都只作用于当前项。"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Button onClick={() => openGroup()}>新增自定义模型</Button>
            <Button variant="outline" onClick={() => void loadData()} disabled={loading}>{loading ? '刷新中...' : '刷新'}</Button>
          </div>
        }
      >
        {loading && !data ? (
          <SectionCard title="加载中" description="正在获取自定义模型数据...">
            <Empty>
              <EmptyHeader>
                <EmptyDescription>正在加载自定义模型数据...</EmptyDescription>
              </EmptyHeader>
            </Empty>
          </SectionCard>
        ) : error && !data ? (
          <SectionCard title="加载失败" description="无法获取自定义模型数据">
            <Alert variant="destructive">
              <AlertDescription className="flex items-center justify-between gap-3">
                <span>{error}</span>
                <Button variant="outline" size="sm" onClick={() => void loadData()}>重试</Button>
              </AlertDescription>
            </Alert>
          </SectionCard>
        ) : !data ? (
          <SectionCard title="暂无数据">
            <Empty>
              <EmptyHeader>
                <EmptyDescription>暂无自定义模型数据</EmptyDescription>
              </EmptyHeader>
            </Empty>
          </SectionCard>
        ) : (
          <SectionCard title="自定义模型" description="每个自定义模型独立编辑、复制、启停和删除；按创建时间排序" toolbar={<span className="text-xs text-muted-foreground">共 {groupEntries.length} 个 · 启用 {groupEntries.filter(({ group }) => boolValue(group.enabled, true)).length}</span>}>
            {groupEntries.length ? <div style={gridStyle}>{groupEntries.map(({ name, group }) => renderGroupCard(name, group))}</div> : <div className="py-6 text-muted-foreground">暂无自定义模型，点击"新增自定义模型"创建。</div>}
          </SectionCard>
        )}
      </AdminPage>

      {renderGroupModal()}
      {renderChannelsModal()}

      <UnifiedProviderModal
        open={editorProvider !== null}
        provider={editorProvider}
        initialTab="overview"
        onClose={() => setEditorProvider(null)}
        onRefresh={() => { void loadData(); if (channelsModal) void loadChannelAccounts(channelsModal.draft) }}
      />
    </TooltipProvider>
  )
}
