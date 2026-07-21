/**
 * API Keys 管理页 —— 从 admin-frontend 的 antd 版重写为 shadcn。
 * 数据层沿用 `@admin/api/*`（纯 axios），仅重写 view 层。
 */
import { useState, useEffect, useCallback, useMemo, useRef } from "react"
import { Plus, RefreshCw, Check, ChevronsUpDown, X, Copy } from "lucide-react"
import { AdminPage, SectionCard, InfoList } from "@/components/manager/platform-page"
import { Alert, AlertTitle, AlertDescription, AlertAction } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Progress } from "@/components/ui/progress"
import { Spinner } from "@/components/ui/spinner"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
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
import { cn } from "@/lib/utils"
import { toast } from "sonner"
import {
  addApiKey,
  deleteApiKey,
  getApiKeyUsage,
  getApiKeys,
  toggleApiKeyDisabled,
  toggleApiKeysEnabled,
  updateApiKey,
} from "@admin/api/apiKeys"
import { getProviders } from "@admin/api/providers"
import type { ApiKey, ApiKeyConfig, ApiKeyUsageItem, ProviderLite } from "@admin/types/admin"

interface KeyFormValues {
  name: string
  requestsPerMinute?: number | null
  requestsPer5h?: number | null
  requestsPerDay?: number | null
  requestsPerWeek?: number | null
  tokensPerMinute?: number | null
  tokensPerDay?: number | null
  tokensPerWeek?: number | null
  concurrentRequests?: number | null
  whitelist?: string[]
  blacklist?: string[]
  modelWhitelist?: string[]
  modelBlacklist?: string[]
  selectionStrategy?: string
}

const SELECTION_STRATEGY_OPTIONS: { value: string; label: string }[] = [
  { value: "intelligent", label: "智能选择（推荐）" },
  { value: "fast_intelligent", label: "快速智能选择" },
  { value: "sequential", label: "顺序（按优先级依次尝试）" },
  { value: "random_member", label: "成员随机（按自定义模型成员随机）" },
  { value: "model_random", label: "模型随机" },
  { value: "random_all", label: "全局随机（所有可用渠道随机）" },
]

const DEFAULT_SELECTION_STRATEGY = "intelligent"

const USAGE_METRICS: { key: string; label: string }[] = [
  { key: "rpm", label: "RPM" },
  { key: "rp5h", label: "5H" },
  { key: "rpd", label: "RPD" },
  { key: "rpw", label: "RPW" },
  { key: "tpm", label: "TPM" },
  { key: "tpd", label: "TPD" },
  { key: "tpw", label: "TPW" },
  { key: "concurrent", label: "并发" },
]

function maskKey(key: string): string {
  if (!key) return "-"
  if (key.length <= 12) return "****"
  return `${key.slice(0, 8)}****${key.slice(-4)}`
}

function formatNum(n: number): string {
  return n.toLocaleString()
}

function valueFromRateLimit(rateLimit: Record<string, unknown>, keys: string[]): number | undefined {
  for (const key of keys) {
    const value = rateLimit[key]
    if (typeof value === "number") return value
    const parsed = Number(value)
    if (Number.isFinite(parsed) && parsed > 0) return parsed
  }
  return undefined
}

function keyToFormData(key: ApiKey): KeyFormValues {
  const rl = key.rate_limit || {}
  return {
    name: key.name,
    requestsPerMinute: valueFromRateLimit(rl, ["requests_per_minute", "rpm"]),
    requestsPer5h: valueFromRateLimit(rl, ["requests_per_5h", "requests_per_5_hours"]),
    requestsPerDay: valueFromRateLimit(rl, ["requests_per_day", "rpd"]),
    requestsPerWeek: valueFromRateLimit(rl, ["requests_per_week", "rpw"]),
    tokensPerMinute: valueFromRateLimit(rl, ["tokens_per_minute", "tpm"]),
    tokensPerDay: valueFromRateLimit(rl, ["tokens_per_day", "tpd"]),
    tokensPerWeek: valueFromRateLimit(rl, ["tokens_per_week", "tpw"]),
    concurrentRequests: valueFromRateLimit(rl, ["concurrent_requests", "concurrent"]),
    whitelist: key.provider_whitelist,
    blacklist: key.provider_blacklist,
    modelWhitelist: key.model_whitelist,
    modelBlacklist: key.model_blacklist,
    selectionStrategy: key.selection_strategy || DEFAULT_SELECTION_STRATEGY,
  }
}

function addPositiveNumber(target: Record<string, number>, key: string, value?: number | null) {
  if (typeof value === "number" && Number.isFinite(value) && value > 0) target[key] = value
}

function formDataToPayload(data: KeyFormValues): Record<string, unknown> {
  const rateLimit: Record<string, number> = {}
  addPositiveNumber(rateLimit, "requests_per_minute", data.requestsPerMinute)
  addPositiveNumber(rateLimit, "requests_per_5h", data.requestsPer5h)
  addPositiveNumber(rateLimit, "requests_per_day", data.requestsPerDay)
  addPositiveNumber(rateLimit, "requests_per_week", data.requestsPerWeek)
  addPositiveNumber(rateLimit, "tokens_per_minute", data.tokensPerMinute)
  addPositiveNumber(rateLimit, "tokens_per_day", data.tokensPerDay)
  addPositiveNumber(rateLimit, "tokens_per_week", data.tokensPerWeek)
  addPositiveNumber(rateLimit, "concurrent_requests", data.concurrentRequests)

  return {
    name: data.name.trim(),
    rate_limit: rateLimit,
    provider_whitelist: data.whitelist || [],
    provider_blacklist: data.blacklist || [],
    model_whitelist: (data.modelWhitelist || []).map((m) => m.trim()).filter(Boolean),
    model_blacklist: (data.modelBlacklist || []).map((m) => m.trim()).filter(Boolean),
    selection_strategy: data.selectionStrategy || DEFAULT_SELECTION_STRATEGY,
  }
}

async function copyText(text: string, msg = "已复制") {
  try {
    await navigator.clipboard.writeText(text)
    toast.success(msg)
  } catch {
    toast.error("复制失败")
  }
}

// ---------------------------------------------------------------------------
// MultiSelect —— 替代 antd `Select mode="multiple"`（从固定 options 里多选）。
// ---------------------------------------------------------------------------
function MultiSelect({
  value,
  options,
  placeholder,
  disabled,
  onChange,
}: {
  value: string[]
  options: string[]
  placeholder: string
  disabled?: boolean
  onChange: (next: string[]) => void
}) {
  const [open, setOpen] = useState(false)
  const toggle = (opt: string) => {
    onChange(value.includes(opt) ? value.filter((v) => v !== opt) : [...value, opt])
  }
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          disabled={disabled}
          className="h-auto min-h-9 w-full justify-between px-2.5 py-1.5 font-normal"
        >
          <span className="flex flex-1 flex-wrap gap-1">
            {value.length === 0 ? (
              <span className="text-muted-foreground">{placeholder}</span>
            ) : (
              value.map((v) => (
                <Badge key={v} variant="secondary" className="gap-1">
                  {v}
                  <span
                    role="button"
                    tabIndex={-1}
                    className="hover:text-foreground"
                    onClick={(e) => {
                      e.stopPropagation()
                      toggle(v)
                    }}
                  >
                    <X className="size-3" />
                  </span>
                </Badge>
              ))
            )}
          </span>
          <ChevronsUpDown className="size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        <Command>
          <CommandInput placeholder="搜索..." />
          <CommandList>
            <CommandEmpty>无匹配项</CommandEmpty>
            <CommandGroup>
              {options.map((opt) => {
                const checked = value.includes(opt)
                return (
                  <CommandItem key={opt} value={opt} onSelect={() => toggle(opt)}>
                    <Check className={cn("size-4", checked ? "opacity-100" : "opacity-0")} />
                    {opt}
                  </CommandItem>
                )
              })}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

// ---------------------------------------------------------------------------
// TagsInput —— 替代 antd `Select mode="tags"`（可从 options 选，也可自由输入回车新增）。
// ---------------------------------------------------------------------------
function TagsInput({
  value,
  options,
  placeholder,
  disabled,
  onChange,
}: {
  value: string[]
  options: string[]
  placeholder: string
  disabled?: boolean
  onChange: (next: string[]) => void
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState("")
  const inputRef = useRef<HTMLInputElement | null>(null)

  const add = (raw: string) => {
    const v = raw.trim()
    if (!v || value.includes(v)) return
    onChange([...value, v])
  }
  const toggle = (opt: string) => {
    onChange(value.includes(opt) ? value.filter((v) => v !== opt) : [...value, opt])
  }
  const remove = (v: string) => onChange(value.filter((x) => x !== v))

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          disabled={disabled}
          className="h-auto min-h-9 w-full justify-between px-2.5 py-1.5 font-normal"
        >
          <span className="flex flex-1 flex-wrap gap-1">
            {value.length === 0 ? (
              <span className="text-muted-foreground">{placeholder}</span>
            ) : (
              value.map((v) => (
                <Badge key={v} variant="secondary" className="gap-1">
                  {v}
                  <span
                    role="button"
                    tabIndex={-1}
                    className="hover:text-foreground"
                    onClick={(e) => {
                      e.stopPropagation()
                      remove(v)
                    }}
                  >
                    <X className="size-3" />
                  </span>
                </Badge>
              ))
            )}
          </span>
          <ChevronsUpDown className="size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-(--radix-popover-trigger-width) p-0" align="start">
        <Command>
          <CommandInput
            ref={inputRef}
            value={search}
            onValueChange={setSearch}
            placeholder="输入模型名后回车新增"
            onKeyDown={(e) => {
              if (e.key === "Enter" && search.trim()) {
                e.preventDefault()
                add(search)
                setSearch("")
              }
            }}
          />
          <CommandList>
            <CommandEmpty>
              {search.trim() ? (
                <button
                  type="button"
                  className="text-sm text-foreground hover:underline"
                  onClick={() => {
                    add(search)
                    setSearch("")
                  }}
                >
                  添加 “{search.trim()}”
                </button>
              ) : (
                "输入以添加"
              )}
            </CommandEmpty>
            <CommandGroup>
              {options.map((opt) => {
                const checked = value.includes(opt)
                return (
                  <CommandItem key={opt} value={opt} onSelect={() => toggle(opt)}>
                    <Check className={cn("size-4", checked ? "opacity-100" : "opacity-0")} />
                    {opt}
                  </CommandItem>
                )
              })}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

// ---------------------------------------------------------------------------
// 数字输入 —— 替代 antd InputNumber（留空/0 视为不限制）。
// ---------------------------------------------------------------------------
function NumberField({
  label,
  value,
  disabled,
  onChange,
}: {
  label: string
  value?: number | null
  disabled?: boolean
  onChange: (next: number | null) => void
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <Label>{label}</Label>
      <Input
        type="number"
        min={0}
        disabled={disabled}
        placeholder="不限"
        value={value ?? ""}
        onChange={(e) => {
          const raw = e.target.value
          onChange(raw === "" ? null : Number(raw))
        }}
      />
    </div>
  )
}

function UsageMetric({ label, used, limit }: { label: string; used: number; limit: number }) {
  const percent = limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0
  const barColor =
    percent > 90
      ? "bg-red-500"
      : percent > 60
        ? "bg-yellow-500"
        : "bg-green-500"
  return (
    <div className="flex min-w-[150px] items-center gap-1.5">
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className="font-mono text-xs">
        {formatNum(used)}/{limit > 0 ? formatNum(limit) : "∞"}
      </span>
      {limit > 0 ? (
        <Progress value={percent} indicatorClassName={barColor} className="w-[54px]" />
      ) : null}
    </div>
  )
}

function KeyModal({
  open,
  editingKey,
  saving,
  error,
  newKey,
  allChannels,
  allModels,
  onSave,
  onClose,
}: {
  open: boolean
  editingKey: ApiKey | null
  saving: boolean
  error: string | null
  newKey: string | null
  allChannels: string[]
  allModels: string[]
  onSave: (data: KeyFormValues) => void
  onClose: () => void
}) {
  const isEdit = editingKey !== null
  const showSuccess = newKey !== null

  const [data, setData] = useState<KeyFormValues>({ name: "", selectionStrategy: DEFAULT_SELECTION_STRATEGY })
  const [nameError, setNameError] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    setNameError(null)
    setData(
      editingKey
        ? keyToFormData(editingKey)
        : {
            name: "",
            whitelist: [],
            blacklist: [],
            modelWhitelist: [],
            modelBlacklist: [],
            selectionStrategy: DEFAULT_SELECTION_STRATEGY,
          },
    )
  }, [open, editingKey])

  const set = <K extends keyof KeyFormValues>(key: K, value: KeyFormValues[K]) =>
    setData((d) => ({ ...d, [key]: value }))

  const submit = () => {
    if (!data.name.trim()) {
      setNameError("请输入名称")
      return
    }
    setNameError(null)
    onSave(data)
  }

  return (
    <Dialog open={open} onOpenChange={(o) => (o ? undefined : onClose())}>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-[680px]">
        <DialogHeader>
          <DialogTitle>{showSuccess ? "密钥创建成功" : isEdit ? "编辑密钥" : "新建密钥"}</DialogTitle>
        </DialogHeader>

        {showSuccess ? (
          <div className="flex flex-col gap-4">
            <Alert>
              <AlertDescription>
                请立即复制并妥善保存以下密钥，此后将无法再次查看完整内容。
              </AlertDescription>
            </Alert>
            <div className="flex items-start gap-2">
              <code className="min-w-0 flex-1 rounded bg-muted px-2 py-1.5 font-mono text-xs break-all">
                {newKey}
              </code>
              <Button
                size="icon-sm"
                variant="outline"
                onClick={() => void copyText(newKey!)}
                aria-label="复制密钥"
              >
                <Copy />
              </Button>
            </div>
            <div className="text-right">
              <Button onClick={onClose}>关闭</Button>
            </div>
          </div>
        ) : (
          <div className="flex flex-col gap-4">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="key-name">名称</Label>
              <Input
                id="key-name"
                autoFocus
                disabled={saving}
                placeholder="例如：生产环境密钥"
                value={data.name}
                aria-invalid={!!nameError}
                onChange={(e) => set("name", e.target.value)}
              />
              {nameError ? <span className="text-xs text-destructive">{nameError}</span> : null}
            </div>

            <Card size="sm" className="shadow-none">
              <CardHeader>
                <CardTitle>速率限制</CardTitle>
              </CardHeader>
              <CardContent className="flex flex-col gap-3">
                <p className="text-xs text-muted-foreground">留空表示不限制，填 0 也视为不限制。</p>
                <div className="grid grid-cols-2 gap-3">
                  <NumberField label="每分钟请求数" value={data.requestsPerMinute} disabled={saving} onChange={(v) => set("requestsPerMinute", v)} />
                  <NumberField label="每分钟 Token 数" value={data.tokensPerMinute} disabled={saving} onChange={(v) => set("tokensPerMinute", v)} />
                  <NumberField label="每 5 小时请求数" value={data.requestsPer5h} disabled={saving} onChange={(v) => set("requestsPer5h", v)} />
                  <NumberField label="每日 Token 数" value={data.tokensPerDay} disabled={saving} onChange={(v) => set("tokensPerDay", v)} />
                  <NumberField label="每日请求数" value={data.requestsPerDay} disabled={saving} onChange={(v) => set("requestsPerDay", v)} />
                  <NumberField label="每周 Token 数" value={data.tokensPerWeek} disabled={saving} onChange={(v) => set("tokensPerWeek", v)} />
                  <NumberField label="每周请求数" value={data.requestsPerWeek} disabled={saving} onChange={(v) => set("requestsPerWeek", v)} />
                  <NumberField label="并发请求数" value={data.concurrentRequests} disabled={saving} onChange={(v) => set("concurrentRequests", v)} />
                </div>
              </CardContent>
            </Card>

            <div className="flex flex-col gap-1.5">
              <Label>渠道白名单</Label>
              <MultiSelect
                value={data.whitelist || []}
                options={allChannels}
                placeholder="留空表示允许所有渠道"
                disabled={saving}
                onChange={(v) => set("whitelist", v)}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label>渠道黑名单</Label>
              <MultiSelect
                value={data.blacklist || []}
                options={allChannels}
                placeholder="留空表示不屏蔽任何渠道"
                disabled={saving}
                onChange={(v) => set("blacklist", v)}
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <Label>选择策略</Label>
              <Select
                value={data.selectionStrategy || DEFAULT_SELECTION_STRATEGY}
                disabled={saving}
                onValueChange={(v) => set("selectionStrategy", v)}
              >
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="默认：顺序" />
                </SelectTrigger>
                <SelectContent>
                  {SELECTION_STRATEGY_OPTIONS.map((o) => (
                    <SelectItem key={o.value} value={o.value}>
                      {o.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <span className="text-xs text-muted-foreground">决定命中多个可用渠道时如何挑选</span>
            </div>

            <div className="flex flex-col gap-1.5">
              <Label>模型白名单</Label>
              <TagsInput
                value={data.modelWhitelist || []}
                options={allModels}
                placeholder="输入模型名后回车，可多个"
                disabled={saving}
                onChange={(v) => set("modelWhitelist", v)}
              />
              <span className="text-xs text-muted-foreground">
                留空表示允许所有模型；填写后仅允许调用列出的模型名（含自定义模型名/别名）
              </span>
            </div>
            <div className="flex flex-col gap-1.5">
              <Label>模型黑名单</Label>
              <TagsInput
                value={data.modelBlacklist || []}
                options={allModels}
                placeholder="输入模型名后回车，可多个"
                disabled={saving}
                onChange={(v) => set("modelBlacklist", v)}
              />
              <span className="text-xs text-muted-foreground">留空表示不屏蔽任何模型</span>
            </div>

            {error ? (
              <Alert variant="destructive">
                <AlertDescription>{error}</AlertDescription>
              </Alert>
            ) : null}

            <div className="flex justify-end gap-2">
              <Button variant="outline" onClick={onClose} disabled={saving}>
                取消
              </Button>
              <Button onClick={submit} disabled={saving}>
                {saving ? <Spinner /> : null}
                {isEdit ? "保存修改" : "创建密钥"}
              </Button>
            </div>
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}

export function ApiKeys() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [config, setConfig] = useState<ApiKeyConfig | null>(null)
  const [usage, setUsage] = useState<ApiKeyUsageItem[]>([])
  const [providers, setProviders] = useState<ProviderLite[]>([])
  const [modalOpen, setModalOpen] = useState(false)
  const [editingKey, setEditingKey] = useState<ApiKey | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)
  const [newKey, setNewKey] = useState<string | null>(null)
  const [togglingId, setTogglingId] = useState<number | null>(null)
  const [deletingId, setDeletingId] = useState<number | null>(null)
  const [togglingGlobal, setTogglingGlobal] = useState(false)
  const [confirmKey, setConfirmKey] = useState<ApiKey | null>(null)

  const allChannelNames = useMemo(() => providers.map((p) => p.name).filter(Boolean).sort(), [providers])
  const allModelNames = useMemo(() => {
    const set = new Set<string>()
    providers.forEach((p) => (p.models || []).forEach((m) => { if (m) set.add(m) }))
    return Array.from(set).sort()
  }, [providers])

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [configData, usageData, providersData] = await Promise.all([
        getApiKeys(),
        getApiKeyUsage(),
        getProviders({ lite: true }).catch(() => []),
      ])
      setConfig(configData)
      setUsage(usageData)
      setProviders(providersData)
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载数据失败")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void fetchData() }, [fetchData])

  const handleCreate = () => {
    setEditingKey(null)
    setModalError(null)
    setNewKey(null)
    setModalOpen(true)
  }

  const handleEdit = (key: ApiKey) => {
    setEditingKey(key)
    setModalError(null)
    setNewKey(null)
    setModalOpen(true)
  }

  const handleSave = async (data: KeyFormValues) => {
    setSaving(true)
    setModalError(null)
    try {
      const payload = formDataToPayload(data)
      if (editingKey) {
        await updateApiKey(editingKey.id, payload)
        setModalOpen(false)
        toast.success("密钥已更新")
      } else {
        const result = await addApiKey(payload)
        setNewKey(result.key.key)
        toast.success("密钥已创建")
      }
      await fetchData()
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (id: number) => {
    setDeletingId(id)
    try {
      await deleteApiKey(id)
      toast.success("密钥已删除")
      await fetchData()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除失败")
    } finally {
      setDeletingId(null)
    }
  }

  const handleToggle = async (key: ApiKey) => {
    setTogglingId(key.id)
    try {
      await toggleApiKeyDisabled(key.id, !key.disabled)
      toast.success(key.disabled ? "密钥已启用" : "密钥已停用")
      await fetchData()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换状态失败")
    } finally {
      setTogglingId(null)
    }
  }

  const handleToggleGlobal = async (enabled: boolean) => {
    setTogglingGlobal(true)
    try {
      await toggleApiKeysEnabled(enabled)
      toast.success(enabled ? "API Key 认证已启用" : "API Key 认证已关闭")
      await fetchData()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换总开关失败")
    } finally {
      setTogglingGlobal(false)
    }
  }

  const usageMap = useMemo(() => {
    const map = new Map<number, ApiKeyUsageItem>()
    usage.forEach((item) => map.set(item.id, item))
    return map
  }, [usage])

  const keys = config?.keys ?? []
  const showTableSpinner = loading && !config

  const renderKeyCell = (keyObj: ApiKey) => (
    <div className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-center gap-2">
        <span className={cn("font-medium", keyObj.disabled ? "text-muted-foreground line-through" : "")}>
          {keyObj.name}
        </span>
        {keyObj.disabled ? (
          <Badge variant="secondary">已停用</Badge>
        ) : (
          <Badge variant="outline" className="text-green-600 dark:text-green-400">
            启用
          </Badge>
        )}
      </div>
      <div className="flex items-center gap-1.5">
        <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{maskKey(keyObj.key)}</code>
        <Button
          size="icon-xs"
          variant="ghost"
          onClick={() => void copyText(keyObj.key)}
          aria-label="复制完整密钥"
        >
          <Copy />
        </Button>
      </div>
    </div>
  )

  const renderUsageCell = (keyObj: ApiKey) => {
    const u = usageMap.get(keyObj.id)?.usage as Record<string, unknown> | undefined
    const metrics = USAGE_METRICS.flatMap((m) => {
      const used = Number(u?.[`${m.key}_used`] || 0)
      const limit = Number(u?.[`${m.key}_limit`] || 0)
      return used > 0 || limit > 0 ? [{ label: m.label, used, limit }] : []
    })
    return metrics.length > 0 ? (
      <div className="flex flex-wrap gap-x-2 gap-y-1.5">
        {metrics.map((m) => (
          <UsageMetric key={m.label} {...m} />
        ))}
      </div>
    ) : (
      <span className="text-muted-foreground">暂无用量</span>
    )
  }

  const renderChannelCell = (keyObj: ApiKey) => {
    const whitelist = keyObj.provider_whitelist || []
    const blacklist = keyObj.provider_blacklist || []
    if (whitelist.length === 0 && blacklist.length === 0)
      return <span className="text-muted-foreground">无限制</span>
    return (
      <div className="flex flex-col gap-1">
        {whitelist.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1">
            <span className="text-muted-foreground">白名单：</span>
            {whitelist.map((name) => (
              <Badge key={name} variant="outline" className="text-green-600 dark:text-green-400">
                {name}
              </Badge>
            ))}
          </div>
        ) : null}
        {blacklist.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1">
            <span className="text-muted-foreground">黑名单：</span>
            {blacklist.map((name) => (
              <Badge key={name} variant="destructive">
                {name}
              </Badge>
            ))}
          </div>
        ) : null}
      </div>
    )
  }

  const renderModelCell = (keyObj: ApiKey) => {
    const whitelist = keyObj.model_whitelist || []
    const blacklist = keyObj.model_blacklist || []
    const strategy = SELECTION_STRATEGY_OPTIONS.find((o) => o.value === keyObj.selection_strategy)
    return (
      <div className="flex flex-col gap-1">
        <div className="flex flex-wrap items-center gap-1">
          <span className="text-muted-foreground">策略：</span>
          <Badge variant="outline" className="text-blue-600 dark:text-blue-400">
            {strategy?.label ?? keyObj.selection_strategy ?? DEFAULT_SELECTION_STRATEGY}
          </Badge>
        </div>
        {whitelist.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1">
            <span className="text-muted-foreground">白名单：</span>
            {whitelist.map((name) => (
              <Badge key={name} variant="outline" className="text-green-600 dark:text-green-400">
                {name}
              </Badge>
            ))}
          </div>
        ) : null}
        {blacklist.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1">
            <span className="text-muted-foreground">黑名单：</span>
            {blacklist.map((name) => (
              <Badge key={name} variant="destructive">
                {name}
              </Badge>
            ))}
          </div>
        ) : null}
        {whitelist.length === 0 && blacklist.length === 0 ? (
          <span className="text-muted-foreground">模型不限制</span>
        ) : null}
      </div>
    )
  }

  return (
    <AdminPage
      title="API Keys"
      description="管理 OpenAI 兼容接口的访问密钥"
      actions={
        <>
          <Button variant="outline" disabled={loading} onClick={() => void fetchData()}>
            <RefreshCw className={loading ? "animate-spin" : undefined} />
            刷新数据
          </Button>
          <Button onClick={handleCreate}>
            <Plus />
            新建密钥
          </Button>
        </>
      }
    >
      {error ? (
        <Alert variant="destructive">
          <AlertTitle>加载失败</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
          <AlertAction>
            <Button size="sm" variant="outline" onClick={() => void fetchData()}>
              重试
            </Button>
          </AlertAction>
        </Alert>
      ) : null}

      <SectionCard
        title="密钥列表"
        extra={
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm text-muted-foreground">共 {keys.length} 个密钥</span>
            <span className="text-sm text-muted-foreground">认证总开关</span>
            <Switch
              checked={!!config?.enabled}
              disabled={togglingGlobal}
              onCheckedChange={handleToggleGlobal}
            />
          </div>
        }
      >
        {showTableSpinner ? (
          <div className="flex h-24 items-center justify-center">
            <Spinner />
          </div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>密钥</TableHead>
                <TableHead className="w-[360px]">用量 / 限制</TableHead>
                <TableHead className="w-[260px]">渠道限制</TableHead>
                <TableHead className="w-[260px]">模型与策略</TableHead>
                <TableHead className="w-[220px]">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {keys.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={5} className="h-24 text-center text-muted-foreground">
                    暂无 API Key，点击「新建密钥」创建
                  </TableCell>
                </TableRow>
              ) : (
                keys.map((keyObj) => (
                  <TableRow key={keyObj.id}>
                    <TableCell className="align-top">{renderKeyCell(keyObj)}</TableCell>
                    <TableCell className="align-top whitespace-normal">{renderUsageCell(keyObj)}</TableCell>
                    <TableCell className="align-top whitespace-normal">{renderChannelCell(keyObj)}</TableCell>
                    <TableCell className="align-top whitespace-normal">{renderModelCell(keyObj)}</TableCell>
                    <TableCell className="align-top">
                      <div className="flex flex-wrap items-center gap-2">
                        <Switch
                          checked={!keyObj.disabled}
                          disabled={togglingId === keyObj.id}
                          onCheckedChange={() => void handleToggle(keyObj)}
                          size="sm"
                        />
                        <Button size="sm" variant="outline" onClick={() => handleEdit(keyObj)}>
                          编辑
                        </Button>
                        <Button
                          size="sm"
                          variant="destructive"
                          disabled={deletingId === keyObj.id}
                          onClick={() => setConfirmKey(keyObj)}
                        >
                          删除
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        )}
      </SectionCard>

      <SectionCard title="安全策略">
        <InfoList
          columns={1}
          items={[
            {
              label: "Key 认证",
              value: config?.enabled ? (
                <Badge variant="outline" className="text-green-600 dark:text-green-400">
                  已启用
                </Badge>
              ) : (
                <Badge variant="secondary">未启用</Badge>
              ),
            },
            { label: "默认权限", value: "仅允许调用 chat 与 models 接口" },
            { label: "轮换建议", value: "生产 Key 每 30 天轮换一次" },
            { label: "泄露处理", value: "停用后立即拒绝新请求" },
            { label: "审计记录", value: "记录来源、模型、Token 用量与响应状态" },
          ]}
        />
      </SectionCard>

      <KeyModal
        open={modalOpen}
        editingKey={editingKey}
        saving={saving}
        error={modalError}
        newKey={newKey}
        allChannels={allChannelNames}
        allModels={allModelNames}
        onSave={handleSave}
        onClose={() => setModalOpen(false)}
      />

      <AlertDialog
        open={confirmKey !== null}
        onOpenChange={(o) => (o ? undefined : setConfirmKey(null))}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>确认删除该密钥？</AlertDialogTitle>
            <AlertDialogDescription>删除后无法恢复。</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={confirmKey ? deletingId === confirmKey.id : false}
              onClick={() => {
                if (confirmKey) void handleDelete(confirmKey.id)
              }}
            >
              删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </AdminPage>
  )
}

export default ApiKeys
