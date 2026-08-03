/**
 * 模型元数据（模型广场，平台管理页）。
 * 从 admin-frontend 的 antd 版重写为 shadcn；数据层继续复用 `@/@admin-port/api/*`（纯 axios）。
 * 交互、状态、API 调用、字段、表格、弹框、校验与错误路径与原版保持一致。
 */
import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactElement, type ReactNode } from 'react'

import { AdminPage, SectionCard, SimpleTable } from '@/components/manager/platform-page'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button as UIButton } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { NativeSelect, NativeSelectOption } from '@/components/ui/native-select'
import { Slider } from '@/components/ui/slider'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'

import {
  deleteModelMetadata,
  fetchModelsDevCatalog,
  fetchOpenRouterCatalog,
  getModelMetadata,
  getOwnedByList,
  getThinkingGlobalConfig,
  getTokenizerRulesConfig,
  syncModelsDevMetadata,
  syncOpenRouterMetadata,
  updateDefaultMetadata,
  updateModelMetadata,
  updateThinkingGlobalConfig,
  updateTokenizerRulesConfig,
  type CatalogItem,
  type ModelMetadataEntry,
  type ModelMetadataResponse,
  type ModelsDevCatalogItem,
  type RuntimeModelEntry,
  type UpdateModelMetadataBody,
} from '@/@admin-port/api/modelMetadata'
import { getProviders } from '@/@admin-port/api/providers'
import type { ProviderLite } from '@/@admin-port/types/admin'
import { UnifiedProviderModal } from './Channels'

type ViewMode = 'card' | 'table'
type StatusFilter = 'configured' | 'missing' | 'no-route' | 'runtime' | 'all'
type ImportSource = 'openrouter' | 'modelsdev'
type ModalState =
  | { kind: 'metadata'; mode: 'add' | 'edit'; model: UnifiedModel | null }
  | { kind: 'default' }
  | { kind: 'import'; source: ImportSource; model: UnifiedModel }
  | { kind: 'global-config' }
  | null

interface UnifiedModel extends Record<string, unknown> {
  model_id: string
  name: string
  owned_by: string
  object: string
  max_context_tokens: number | null
  max_tokens: number | null
  input_modalities: string[]
  output_modalities: string[]
  multimodal: string[]
  function_calling: boolean
  auto_thinking: boolean
  auto_search: boolean
  capabilities: Record<string, unknown>
  icon_url: string
  created: number | string | null
  _hasMeta: boolean
  _runtime: boolean
  _available: boolean
  _providers: string[]
  _routes: Record<string, unknown>[]
  _reason: string | null
}

interface MetadataFormState {
  model_id: string
  name: string
  owned_by: string
  object: string
  max_context_tokens: string
  max_tokens: string
  input_modalities: string
  output_modalities: string
  multimodal: string
  function_calling: boolean
  auto_thinking: boolean
  auto_search: boolean
  icon_url: string
  capabilitiesText: string
}

interface GlobalConfigFormState {
  loading: boolean
  tokenizerRulesText: string
  ownedByOptions: string[]
  selectedOwnedBy: string[]
  thinkingGlobalEnabled: boolean
  thinkingDefaultsText: string
  reasoningDefaultsText: string
  simulatedReasoningEffort: string
  simulatedAutoSearch: boolean
}

const PAGE_SIZES = [12, 24, 48, 96]
const MODELSDEV_PROVIDER_HINTS = ['anthropic', 'openai', 'google', 'gemini', 'mistral', 'groq', 'xai', 'cohere']

const STATUS_FILTERS: { key: StatusFilter; label: string }[] = [
  { key: 'configured', label: '已配置' },
  { key: 'missing', label: '缺元数据' },
  { key: 'no-route', label: '无渠道' },
  { key: 'runtime', label: 'runtime' },
  { key: 'all', label: '全部' },
]

function formatCount(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value)
    ? value.toLocaleString('zh-CN')
    : '—'
}

function textValue(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function numberValue(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function booleanValue(value: unknown): boolean {
  return value === true
}

function stringArrayValue(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string')
}

function recordValue(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
  return value as Record<string, unknown>
}

function normalizeMetadata(entry: ModelMetadataEntry | Record<string, unknown> | null | undefined): UnifiedModel {
  const source = entry ?? {}
  const modelId = textValue(source.model_id) || textValue(source.id)
  const inputModalities = stringArrayValue(source.input_modalities)

  return {
    model_id: modelId,
    name: textValue(source.name),
    owned_by: textValue(source.owned_by),
    object: textValue(source.object) || 'model',
    max_context_tokens: numberValue(source.max_context_tokens),
    max_tokens: numberValue(source.max_tokens),
    input_modalities: inputModalities,
    output_modalities: stringArrayValue(source.output_modalities),
    multimodal: stringArrayValue(source.multimodal).length > 0 ? stringArrayValue(source.multimodal) : inputModalities,
    function_calling: booleanValue(source.function_calling),
    auto_thinking: booleanValue(source.auto_thinking),
    auto_search: booleanValue(source.auto_search),
    capabilities: recordValue(source.capabilities),
    icon_url: textValue(source.icon_url),
    created: typeof source.created === 'number' || typeof source.created === 'string' ? source.created : null,
    _hasMeta: false,
    _runtime: false,
    _available: false,
    _providers: [],
    _routes: [],
    _reason: null,
  }
}

function mergeModels(metaModels: ModelMetadataEntry[], runtimeModels: RuntimeModelEntry[]): UnifiedModel[] {
  const byModelId = new Map<string, UnifiedModel>()

  for (const runtime of runtimeModels) {
    const modelId = textValue(runtime.model_id) || textValue(runtime.id)
    if (!modelId) continue
    const metadata = normalizeMetadata(runtime.metadata)
    byModelId.set(modelId, {
      ...metadata,
      model_id: modelId,
      _runtime: true,
      _hasMeta: runtime.has_metadata === true,
      _available: runtime.available === true,
      _routes: runtime.routes ?? [],
      _providers: runtime.providers ?? [],
      _reason: typeof runtime.reason === 'string' ? runtime.reason : null,
    })
  }

  for (const meta of metaModels) {
    const modelId = textValue(meta.model_id) || textValue(meta.id)
    if (!modelId) continue
    const metadata = normalizeMetadata(meta)
    const current = byModelId.get(modelId)
    byModelId.set(modelId, {
      ...metadata,
      model_id: modelId,
      _runtime: current?._runtime ?? false,
      _hasMeta: true,
      _available: current?._runtime ? true : false,
      _routes: current?._routes ?? [],
      _providers: current?._providers ?? [],
      _reason: current?._reason ?? null,
    })
  }

  return Array.from(byModelId.values()).sort((a, b) => {
    if (a._hasMeta !== b._hasMeta) return a._hasMeta ? 1 : -1
    return a.model_id.localeCompare(b.model_id)
  })
}

function getRouteText(route: Record<string, unknown>): string {
  const provider = textValue(route.provider)
  const upstream = textValue(route.upstream_model_id) || textValue(route.routed_model)
  return [provider, upstream].filter(Boolean).join(' / ')
}

function getOriginalSource(model: UnifiedModel): { provider: string; upstreamModelId: string } | null {
  const route = model._routes.find((item) => textValue(item.provider) || textValue(item.upstream_model_id) || textValue(item.routed_model))
  if (!route) return null
  const upstreamModelId = textValue(route.upstream_model_id) || textValue(route.routed_model) || model.model_id
  if (!upstreamModelId) return null
  return { provider: textValue(route.provider), upstreamModelId }
}

function getStatusLabel(model: UnifiedModel): { label: string; tone: 'green' | 'red' | 'yellow' } {
  if (!model._hasMeta) return { label: '未配置', tone: 'red' }
  if (!model._runtime) return { label: '无渠道', tone: 'yellow' }
  return { label: '可用', tone: 'green' }
}

function createFormState(model: UnifiedModel | null, defaultModelId = ''): MetadataFormState {
  return {
    model_id: model?.model_id ?? defaultModelId,
    name: model?.name ?? '',
    owned_by: model?.owned_by ?? '',
    object: model?.object ?? 'model',
    max_context_tokens: model?.max_context_tokens ? String(model.max_context_tokens) : '',
    max_tokens: model?.max_tokens ? String(model.max_tokens) : '',
    input_modalities: model?.input_modalities.join(',') ?? '',
    output_modalities: model?.output_modalities.join(',') ?? '',
    multimodal: model?.multimodal.join(',') ?? '',
    function_calling: model?.function_calling ?? false,
    auto_thinking: model?.auto_thinking ?? false,
    auto_search: model?.auto_search ?? false,
    icon_url: model?.icon_url ?? '',
    capabilitiesText: JSON.stringify(model?.capabilities ?? {}, null, 2),
  }
}

function parseList(value: string): string[] {
  return value.split(',').map((item) => item.trim()).filter(Boolean)
}

function parsePositiveInteger(value: string): number {
  const parsed = Number.parseInt(value, 10)
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0
}

function buildMetadataBody(form: MetadataFormState): UpdateModelMetadataBody {
  const capabilities = JSON.parse(form.capabilitiesText || '{}') as unknown
  if (!capabilities || typeof capabilities !== 'object' || Array.isArray(capabilities)) {
    throw new Error('capabilities 必须是 JSON 对象')
  }

  const body: UpdateModelMetadataBody = {
    name: form.name.trim(),
    owned_by: form.owned_by.trim(),
    object: form.object.trim() || 'model',
    max_context_tokens: parsePositiveInteger(form.max_context_tokens),
    max_tokens: parsePositiveInteger(form.max_tokens),
    input_modalities: parseList(form.input_modalities),
    output_modalities: parseList(form.output_modalities),
    multimodal: parseList(form.multimodal),
    function_calling: form.function_calling,
    auto_thinking: form.auto_thinking,
    auto_search: form.auto_search,
    capabilities: capabilities as Record<string, unknown>,
  }

  const iconUrl = form.icon_url.trim()
  if (iconUrl) body.icon_url = iconUrl
  return body
}

// ==================== 色调与小组件 ====================

type TagTone = 'default' | 'blue' | 'green' | 'red' | 'yellow' | 'purple'

const TAG_TONE: Record<TagTone, string> = {
  default: '',
  blue: 'border-blue-600/40 text-blue-700 dark:border-blue-400/40 dark:text-blue-400',
  green: 'border-green-600/40 text-green-700 dark:border-green-400/40 dark:text-green-400',
  red: 'border-red-600/40 text-red-700 dark:border-red-400/40 dark:text-red-400',
  yellow: 'border-yellow-600/40 text-yellow-700 dark:border-yellow-400/40 dark:text-yellow-400',
  purple: 'border-purple-600/40 text-purple-700 dark:border-purple-400/40 dark:text-purple-400',
}

// antd Button 包装：tone default→outline / primary→default / danger→destructive；固定 size="sm"
function Button({ children, onClick, disabled = false, tone = 'default', type = 'button' }: { children: ReactNode; onClick?: () => void; disabled?: boolean; tone?: 'default' | 'primary' | 'danger'; type?: 'button' | 'submit' }) {
  const variant = tone === 'primary' ? 'default' : tone === 'danger' ? 'destructive' : 'outline'
  return (
    <UIButton type={type} variant={variant} size="sm" disabled={disabled} onClick={onClick}>
      {children}
    </UIButton>
  )
}

// 可勾选筛选标签（替代 antd Tag.CheckableTag）
function Chip({ children, active, onClick }: { children: ReactNode; active: boolean; onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        'rounded-full border px-2.5 py-1 text-xs transition-colors',
        active
          ? 'border-primary bg-primary text-primary-foreground'
          : 'border-border text-muted-foreground hover:bg-muted',
      )}
    >
      {children}
    </button>
  )
}

// 只读展示标签（替代 antd Tag color=...）
function Tag({ children, tone = 'default', onClick, title }: { children: ReactNode; tone?: TagTone; onClick?: () => void; title?: string }) {
  return (
    <Badge
      variant="outline"
      title={title}
      onClick={onClick}
      className={cn(TAG_TONE[tone], onClick ? 'cursor-pointer' : undefined)}
    >
      {children}
    </Badge>
  )
}

function CapabilityTags({ model }: { model: UnifiedModel }) {
  const modal = new Set([...model.input_modalities, ...model.output_modalities, ...model.multimodal])
  const tags = [
    model.function_calling ? <Tag key="tool" tone="blue">工具</Tag> : null,
    model.auto_thinking ? <Tag key="thinking" tone="purple">思考</Tag> : null,
    model.auto_search ? <Tag key="search" tone="green">搜索</Tag> : null,
    modal.has('image') ? <Tag key="image" tone="yellow">图像</Tag> : null,
    modal.has('video') ? <Tag key="video" tone="red">视频</Tag> : null,
  ].filter((tag): tag is ReactElement => tag !== null)

  if (tags.length === 0) return <span className="text-xs text-muted-foreground">—</span>
  return <span className="flex flex-wrap gap-1">{tags}</span>
}

function formatCreated(value: number | string | null | undefined): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return '—'
    const date = new Date(value > 1_000_000_000_000 ? value : value * 1000)
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN')
  }
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN')
}

function tokenNumber(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function parseTokenFilter(value: string): number | null {
  if (!value.trim()) return null
  const parsed = Number.parseInt(value, 10)
  return Number.isFinite(parsed) ? parsed : null
}

function clampToken(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function OtherParams({ model }: { model: UnifiedModel }) {
  return (
    <details className="mt-1">
      <summary className="cursor-pointer select-none text-[11px] font-bold text-muted-foreground">其他参数</summary>
      <div className="mt-2 grid gap-2 rounded-md border bg-muted p-2.5">
        <div className="grid gap-2 text-xs" style={{ gridTemplateColumns: '88px minmax(0, 1fr)' }}><b className="text-muted-foreground">object</b><span className="font-mono text-foreground [overflow-wrap:anywhere]">{model.object || '—'}</span></div>
        <div className="grid gap-2 text-xs" style={{ gridTemplateColumns: '88px minmax(0, 1fr)' }}><b className="text-muted-foreground">icon_url</b><span className="font-mono text-foreground [overflow-wrap:anywhere]">{model.icon_url || '—'}</span></div>
        <div className="grid gap-2 text-xs" style={{ gridTemplateColumns: '88px minmax(0, 1fr)' }}><b className="text-muted-foreground">created</b><span className="font-mono text-foreground">{formatCreated(model.created)}</span></div>
        <div className="flex flex-col gap-1.5 text-xs"><b className="text-muted-foreground">capabilities</b><pre className="m-0 max-h-[150px] overflow-auto whitespace-pre-wrap break-words rounded-md border bg-card p-2 font-mono text-[11px] text-foreground">{JSON.stringify(model.capabilities ?? {}, null, 2)}</pre></div>
      </div>
    </details>
  )
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <Label className="text-xs font-semibold text-muted-foreground">{label}</Label>
      {children}
    </div>
  )
}

function isModelsDevCatalogItem(item: CatalogItem | ModelsDevCatalogItem): item is ModelsDevCatalogItem {
  return typeof item.provider === 'string'
}

function CatalogPreview({ item }: { item: CatalogItem | ModelsDevCatalogItem }) {
  const normalized = recordValue(item.normalized)
  return (
    <details className="mt-1.5">
      <summary className="cursor-pointer text-[11px] text-muted-foreground">预览导入字段</summary>
      <pre className="mt-1.5 max-h-[110px] overflow-auto whitespace-pre-wrap font-mono text-[10px] text-muted-foreground">{JSON.stringify(normalized, null, 2)}</pre>
    </details>
  )
}

// 简易分页条（替代 antd Pagination）
function Pager({ current, total, pageSize, onChange }: { current: number; total: number; pageSize: number; onChange: (page: number) => void }) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  const page = Math.min(current, totalPages)
  return (
    <div className="flex items-center gap-2">
      <Button onClick={() => onChange(page - 1)} disabled={page <= 1}>上一页</Button>
      <span className="text-xs text-muted-foreground">第 {page}/{totalPages} 页 · 共 {total} 个</span>
      <Button onClick={() => onChange(page + 1)} disabled={page >= totalPages}>下一页</Button>
    </div>
  )
}

export function ModelMetadata() {
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [data, setData] = useState<ModelMetadataResponse | null>(null)
  const [providerSummaries, setProviderSummaries] = useState<ProviderLite[]>([])
  const [search, setSearch] = useState('')
  const [status, setStatus] = useState<StatusFilter>('configured')
  const [selectedProviders, setSelectedProviders] = useState<string[]>([])
  const [minTokens, setMinTokens] = useState('')
  const [maxTokens, setMaxTokens] = useState('')
  const [viewMode, setViewMode] = useState<ViewMode>('card')
  const [pageSize, setPageSize] = useState(24)
  const [page, setPage] = useState(1)
  const [modal, setModal] = useState<ModalState>(null)
  const [editingProviderId, setEditingProviderId] = useState<string | null>(null)
  const [form, setForm] = useState<MetadataFormState>(() => createFormState(null))
  const [formError, setFormError] = useState<string | null>(null)
  const [openRouterCatalog, setOpenRouterCatalog] = useState<CatalogItem[] | null>(null)
  const [modelsDevCatalog, setModelsDevCatalog] = useState<{ items: ModelsDevCatalogItem[]; providers: string[] } | null>(null)
  const [catalogLoading, setCatalogLoading] = useState(false)
  const [catalogSearch, setCatalogSearch] = useState('')
  const [modelsDevProviderFilter, setModelsDevProviderFilter] = useState('')
  const [modelsDevPage, setModelsDevPage] = useState(1)
  const [globalConfig, setGlobalConfig] = useState<GlobalConfigFormState>({ loading: true, tokenizerRulesText: '[]', ownedByOptions: [], selectedOwnedBy: [], thinkingGlobalEnabled: false, thinkingDefaultsText: '{}', reasoningDefaultsText: '{}', simulatedReasoningEffort: '', simulatedAutoSearch: false })

  const providerLabelMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const provider of providerSummaries) map.set(provider.name, provider.remark || provider.name)
    return map
  }, [providerSummaries])

  const providerLabel = useCallback((provider: string) => providerLabelMap.get(provider) || provider, [providerLabelMap])

  const loadData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [metadata, providersData] = await Promise.all([
        getModelMetadata(),
        getProviders({ lite: true }).catch(() => [] as ProviderLite[]),
      ])
      setData(metadata)
      setProviderSummaries(providersData)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void loadData() }, [loadData])

  const unified = useMemo(() => mergeModels(data?.models ?? [], data?.runtime_models ?? []), [data])
  const providers = useMemo(() => Array.from(new Set(unified.flatMap((model) => model._providers))).sort(), [unified])
  const tokenBounds = useMemo(() => {
    const values = unified.map((model) => tokenNumber(model.max_tokens)).filter((value): value is number => value !== null && value > 0)
    if (values.length === 0) return { min: 0, max: 200000 }
    const lo = Math.min(...values)
    const hi = Math.max(...values)
    return { min: lo, max: Math.max(hi, lo + 1) }
  }, [unified])

  const sliderMin = tokenBounds.min
  const sliderMax = tokenBounds.max > tokenBounds.min ? tokenBounds.max : tokenBounds.min + 1
  const sliderStep = Math.max(1, Math.round((sliderMax - sliderMin) / 100) || 1)
  const sliderLow = clampToken(parseTokenFilter(minTokens) ?? sliderMin, sliderMin, sliderMax)
  const sliderHigh = clampToken(parseTokenFilter(maxTokens) ?? sliderMax, sliderMin, sliderMax)
  const sliderDisabled = unified.length === 0

  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase()
    const min = parseTokenFilter(minTokens)
    const max = parseTokenFilter(maxTokens)

    return unified.filter((model) => {
      const routesText = model._routes.map(getRouteText).join(' ').toLowerCase()
      const providerLabels = model._providers.map(providerLabel).join(' ')
      const searchText = [model.model_id, model.name, model.owned_by, model._providers.join(' '), providerLabels, routesText].join(' ').toLowerCase()
      if (query && !searchText.includes(query)) return false
      if (status === 'configured' && !model._hasMeta) return false
      if (status === 'missing' && model._hasMeta) return false
      if (status === 'no-route' && model._runtime) return false
      if (status === 'runtime' && !model._runtime) return false
      if (selectedProviders.length > 0 && !model._providers.some((provider) => selectedProviders.includes(provider))) return false
      const outputTokens = model.max_tokens ?? 0
      if (min !== null && Number.isFinite(min) && outputTokens < min) return false
      if (max !== null && Number.isFinite(max) && outputTokens > max) return false
      return true
    })
  }, [maxTokens, minTokens, providerLabel, search, selectedProviders, status, unified])

  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize))
  const currentPage = Math.min(page, totalPages)
  const pageItems = filtered.slice((currentPage - 1) * pageSize, currentPage * pageSize)

  useEffect(() => { setPage(1) }, [search, status, selectedProviders, minTokens, maxTokens, pageSize])

  const stats = useMemo(() => ({
    modelCount: data?.summary.runtime_model_count ?? unified.length,
    missing: data?.summary.missing_metadata_count ?? unified.filter((model) => !model._hasMeta && model._runtime).length,
    available: unified.filter((model) => model._hasMeta && model._runtime).length,
    providerCount: providers.length,
  }), [data, providers.length, unified])

  const openMetadataModal = useCallback((mode: 'add' | 'edit', model: UnifiedModel | null = null) => {
    setForm(createFormState(model, model?.model_id ?? ''))
    setFormError(null)
    setModal({ kind: 'metadata', mode, model })
  }, [])

  const handleSubmitMetadata = useCallback(async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setFormError(null)
    const modelId = form.model_id.trim()
    if (!modelId) { setFormError('model_id 必填'); return }
    setSaving(true)
    try {
      await updateModelMetadata(modelId, buildMetadataBody(form))
      setModal(null)
      await loadData()
    } catch (err) {
      setFormError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }, [form, loadData])

  const handleSubmitDefault = useCallback(async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setFormError(null)
    setSaving(true)
    try {
      await updateDefaultMetadata(buildMetadataBody(form))
      setModal(null)
      await loadData()
    } catch (err) {
      setFormError(err instanceof Error ? err.message : '保存默认元数据失败')
    } finally {
      setSaving(false)
    }
  }, [form, loadData])

  const handleDelete = useCallback(async (model: UnifiedModel) => {
    if (!window.confirm(`确定删除模型 ${model.model_id} 的元数据？`)) return
    setSaving(true)
    try {
      await deleteModelMetadata(model.model_id)
      await loadData()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败')
    } finally {
      setSaving(false)
    }
  }, [loadData])

  const toggleProvider = useCallback((provider: string) => {
    setSelectedProviders((current) => current.includes(provider) ? current.filter((item) => item !== provider) : [...current, provider])
  }, [])

  const openDefaultModal = useCallback(() => {
    const defaultMeta = normalizeMetadata(data?.default ?? {})
    setForm(createFormState({ ...defaultMeta, model_id: '__default__', _hasMeta: true, _runtime: false, _available: false, _providers: [], _routes: [], _reason: null }))
    setFormError(null)
    setModal({ kind: 'default' })
  }, [data])

  const loadOpenRouterCatalog = useCallback(async (options?: { force?: boolean }) => {
    if (!options?.force && openRouterCatalog) return openRouterCatalog
    setCatalogLoading(true)
    try {
      const catalog = await fetchOpenRouterCatalog()
      setOpenRouterCatalog(catalog.items)
      return catalog.items
    } finally {
      setCatalogLoading(false)
    }
  }, [openRouterCatalog])

  const loadModelsDevCatalog = useCallback(async (options?: { force?: boolean }) => {
    if (!options?.force && modelsDevCatalog) return modelsDevCatalog
    setCatalogLoading(true)
    try {
      const catalog = await fetchModelsDevCatalog()
      const result = { items: catalog.items, providers: catalog.providers ?? Array.from(new Set(catalog.items.map((item) => item.provider))).sort() }
      setModelsDevCatalog(result)
      return result
    } finally {
      setCatalogLoading(false)
    }
  }, [modelsDevCatalog])

  const openImportModal = useCallback((source: ImportSource, model: UnifiedModel) => {
    setFormError(null)
    const sourceInfo = getOriginalSource(model)
    const searchTerm = sourceInfo?.upstreamModelId ?? model.model_id.split('/').pop() ?? model.model_id
    setCatalogSearch(searchTerm)
    setModelsDevProviderFilter('')
    setModelsDevPage(1)
    setModal({ kind: 'import', source, model })
    void (source === 'openrouter' ? loadOpenRouterCatalog({ force: true }) : loadModelsDevCatalog({ force: true })).catch((err) => setFormError(err instanceof Error ? err.message : '拉取目录失败'))
  }, [loadModelsDevCatalog, loadOpenRouterCatalog])

  const ensureImportResultOk = (results: { ok: boolean; error?: string }[]) => {
    const first = results[0]
    if (first && !first.ok) throw new Error(first.error || '导入失败')
  }

  const importFromOpenRouter = useCallback(async (modelId: string, item: CatalogItem) => {
    if (!window.confirm(`确定用 OpenRouter《${item.id}》覆盖 ${modelId} 的元数据？`)) return
    setSaving(true)
    try {
      const response = await syncOpenRouterMetadata([{ openrouter_id: item.id, model_id: modelId }])
      ensureImportResultOk(response.results)
      setModal(null)
      await loadData()
    } catch (err) {
      setFormError(err instanceof Error ? err.message : 'OpenRouter 导入失败')
    } finally {
      setSaving(false)
    }
  }, [loadData])

  const importFromModelsDev = useCallback(async (modelId: string, item: ModelsDevCatalogItem) => {
    if (!window.confirm(`确定用 models.dev《${item.provider}/${item.id}》覆盖 ${modelId} 的元数据？`)) return
    setSaving(true)
    try {
      const response = await syncModelsDevMetadata([{ provider: item.provider, source_id: item.id, model_id: modelId }])
      ensureImportResultOk(response.results)
      setModal(null)
      await loadData()
    } catch (err) {
      setFormError(err instanceof Error ? err.message : 'models.dev 导入失败')
    } finally {
      setSaving(false)
    }
  }, [loadData])

  const searchModelsDevCatalog = useCallback(async () => {
    setModelsDevPage(1)
    await loadModelsDevCatalog({ force: true })
  }, [loadModelsDevCatalog])

  const autoImportFromOriginal = useCallback(async (model: UnifiedModel) => {
    const source = getOriginalSource(model)
    if (!source) { setError('没有可用的原渠道路由'); return }
    if (!window.confirm(`按原渠道 ${source.provider || '-'} / ${source.upstreamModelId} 自动匹配并覆盖 ${model.model_id} 的元数据？`)) return
    setSaving(true)
    setError(null)
    try {
      const sourceLower = source.upstreamModelId.toLowerCase()
      const providerLower = source.provider.toLowerCase()
      const pickModelsDev = async (): Promise<boolean> => {
        const catalog = await loadModelsDevCatalog()
        const items = catalog.items
        const item = items.find((entry) => entry.provider.toLowerCase() === providerLower && entry.id.toLowerCase() === sourceLower)
          ?? items.find((entry) => entry.id.toLowerCase() === sourceLower)
          ?? items.find((entry) => sourceLower.endsWith(`/${entry.id.toLowerCase()}`) || entry.id.toLowerCase().endsWith(`/${sourceLower.split('/').pop() ?? sourceLower}`))
        if (!item) return false
        const response = await syncModelsDevMetadata([{ provider: item.provider, source_id: item.id, model_id: model.model_id }])
        ensureImportResultOk(response.results)
        return true
      }
      const pickOpenRouter = async (): Promise<boolean> => {
        const items = await loadOpenRouterCatalog()
        const item = items.find((entry) => entry.id.toLowerCase() === sourceLower)
          ?? items.find((entry) => entry.id.toLowerCase().endsWith(`/${sourceLower.split('/').pop() ?? sourceLower}`))
        if (!item) return false
        const response = await syncOpenRouterMetadata([{ openrouter_id: item.id, model_id: model.model_id }])
        ensureImportResultOk(response.results)
        return true
      }
      const preferModelsDev = MODELSDEV_PROVIDER_HINTS.some((hint) => providerLower.includes(hint))
      const ok = preferModelsDev ? (await pickModelsDev() || await pickOpenRouter()) : (await pickOpenRouter() || await pickModelsDev())
      if (!ok) throw new Error(`未找到原渠道模型：${source.upstreamModelId}`)
      await loadData()
    } catch (err) {
      setError(err instanceof Error ? err.message : '原渠道匹配失败')
    } finally {
      setSaving(false)
    }
  }, [loadData, loadModelsDevCatalog, loadOpenRouterCatalog])

  const openGlobalConfigModal = useCallback(() => {
    setFormError(null)
    setGlobalConfig((current) => ({ ...current, loading: true }))
    setModal({ kind: 'global-config' })
    void Promise.all([getTokenizerRulesConfig(), getThinkingGlobalConfig(), getOwnedByList()])
      .then(([tokenizer, thinking, ownedBy]) => {
        const selected = thinking.reasoning_owned_by ?? []
        const options = Array.from(new Set([...(ownedBy.owned_by ?? []), ...selected])).sort()
        setGlobalConfig({
          loading: false,
          tokenizerRulesText: JSON.stringify(tokenizer.rules ?? [], null, 2),
          ownedByOptions: options,
          selectedOwnedBy: selected,
          thinkingGlobalEnabled: thinking.thinking_global_enabled,
          thinkingDefaultsText: JSON.stringify(thinking.thinking_defaults ?? {}, null, 2),
          reasoningDefaultsText: JSON.stringify(thinking.reasoning_defaults ?? {}, null, 2),
          simulatedReasoningEffort: thinking.simulated_client_defaults?.reasoning_effort ?? '',
          simulatedAutoSearch: thinking.simulated_client_defaults?.auto_search === true,
        })
      })
      .catch((err) => {
        setFormError(err instanceof Error ? err.message : '加载全局配置失败')
        setGlobalConfig((current) => ({ ...current, loading: false }))
      })
  }, [])

  const saveGlobalConfig = useCallback(async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setFormError(null)
    let rules: unknown
    try { rules = JSON.parse(globalConfig.tokenizerRulesText || '[]') } catch { setFormError('Tokenizer 规则不是合法 JSON'); return }
    if (!Array.isArray(rules) || !rules.every((item) => item && typeof item === 'object' && !Array.isArray(item))) {
      setFormError('Tokenizer 规则必须是 JSON 对象数组')
      return
    }
    setSaving(true)
    try {
      await updateTokenizerRulesConfig(rules as Array<Record<string, unknown>>)
      await updateThinkingGlobalConfig({
        reasoning_owned_by: globalConfig.selectedOwnedBy,
        thinking_global_enabled: globalConfig.thinkingGlobalEnabled,
        simulated_client_defaults: {
          reasoning_effort: globalConfig.simulatedReasoningEffort.trim(),
          auto_search: globalConfig.simulatedAutoSearch,
        },
      })
      setModal(null)
    } catch (err) {
      setFormError(err instanceof Error ? err.message : '保存全局配置失败')
    } finally {
      setSaving(false)
    }
  }, [globalConfig])

  const toggleOwnedBy = useCallback((ownedBy: string) => {
    setGlobalConfig((current) => ({ ...current, selectedOwnedBy: current.selectedOwnedBy.includes(ownedBy) ? current.selectedOwnedBy.filter((item) => item !== ownedBy) : [...current.selectedOwnedBy, ownedBy] }))
  }, [])

  // 渠道 id 即渠道名，弹窗自行按 id 拉取详情，这里不再反查快照列表。
  const openProviderEditor = useCallback((providerName: string) => {
    setEditingProviderId(providerName)
  }, [])

  const providerTags = useCallback((model: UnifiedModel) => (
    <span className="flex flex-wrap gap-1">
      {model._providers.length > 0 ? model._providers.map((provider) => <Tag key={provider} tone="blue" title={`${provider}（点击编辑渠道）`} onClick={() => openProviderEditor(provider)}>{providerLabel(provider)}</Tag>) : <span className="text-xs text-muted-foreground">无渠道</span>}
    </span>
  ), [openProviderEditor, providerLabel])

  const routeLines = useCallback((model: UnifiedModel) => (
    <div className="flex flex-col gap-[3px]">
      {model._routes.length > 0 ? model._routes.slice(0, 4).map((route, index) => (
        <div key={`${getRouteText(route)}-${index}`} className="overflow-hidden text-ellipsis whitespace-nowrap font-mono text-[10px] text-muted-foreground" title={getRouteText(route)}>
          <span className="text-blue-600 dark:text-blue-400">{providerLabel(textValue(route.provider)) || '—'}</span> / {textValue(route.upstream_model_id) || textValue(route.routed_model) || '—'}
        </div>
      )) : <span className="text-[11px] text-muted-foreground">无 route/upstream</span>}
      {model._routes.length > 4 && <span className="text-[10px] text-muted-foreground">+{model._routes.length - 4} 条路由</span>}
    </div>
  ), [providerLabel])

  const renderActions = useCallback((model: UnifiedModel) => {
    const originalSource = getOriginalSource(model)
    return (
      <div className="flex w-full flex-nowrap items-center justify-end gap-1.5 overflow-x-auto">
        {model._hasMeta ? <><Button onClick={() => openMetadataModal('edit', model)}>编辑</Button><Button tone="danger" disabled={saving} onClick={() => void handleDelete(model)}>删除</Button></> : <Button tone="primary" onClick={() => openMetadataModal('add', model)}>创建元数据</Button>}
        <span className="mx-0.5 w-px self-stretch bg-border" />
        <Button onClick={() => openImportModal('openrouter', model)} disabled={saving}>OR 导入</Button>
        <Button onClick={() => openImportModal('modelsdev', model)} disabled={saving}>dev 导入</Button>
        <Button onClick={() => void autoImportFromOriginal(model)} disabled={saving || !originalSource}>原渠道</Button>
      </div>
    )
  }, [autoImportFromOriginal, handleDelete, openImportModal, openMetadataModal, saving])

  const renderMetadataForm = (isDefaultModal: boolean, isMetadataModal: boolean) => {
    const readOnlyModelId = isDefaultModal || (isMetadataModal && modal?.kind === 'metadata' && modal.mode === 'edit')
    return (
      <form onSubmit={isDefaultModal ? handleSubmitDefault : handleSubmitMetadata} className="flex flex-col gap-[18px]">
        {isDefaultModal && <div className="rounded-md border bg-muted px-3 py-2.5 text-[13px] leading-relaxed text-muted-foreground">默认元数据用于没有单独配置元数据的模型。保存会调用 <code>PUT /admin/model-metadata/default</code>。</div>}

        <div className="flex flex-col gap-1.5">
          <Label className="text-xs font-semibold text-muted-foreground">model_id</Label>
          <Input value={isDefaultModal ? '__default__' : form.model_id} readOnly={readOnlyModelId} onChange={(event) => setForm((prev) => ({ ...prev, model_id: event.target.value }))} placeholder="qwen3-max" />
        </div>

        <div className="grid gap-3.5" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))' }}>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">name</Label><Input value={form.name} onChange={(event) => setForm((prev) => ({ ...prev, name: event.target.value }))} /></div>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">owned_by</Label><Input value={form.owned_by} onChange={(event) => setForm((prev) => ({ ...prev, owned_by: event.target.value }))} /></div>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">object</Label><Input value={form.object} onChange={(event) => setForm((prev) => ({ ...prev, object: event.target.value }))} /></div>
        </div>

        <div className="grid gap-3.5" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))' }}>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">max_context_tokens</Label><Input type="number" value={form.max_context_tokens} onChange={(event) => setForm((prev) => ({ ...prev, max_context_tokens: event.target.value }))} /></div>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">max_tokens</Label><Input type="number" value={form.max_tokens} onChange={(event) => setForm((prev) => ({ ...prev, max_tokens: event.target.value }))} /></div>
        </div>

        <div className="grid gap-3.5" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))' }}>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">input_modalities（逗号分隔）</Label><Input value={form.input_modalities} onChange={(event) => setForm((prev) => ({ ...prev, input_modalities: event.target.value }))} placeholder="text,image" /></div>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">output_modalities（逗号分隔）</Label><Input value={form.output_modalities} onChange={(event) => setForm((prev) => ({ ...prev, output_modalities: event.target.value }))} placeholder="text" /></div>
          <div className="flex flex-col gap-1.5"><Label className="text-xs font-semibold text-muted-foreground">multimodal（逗号分隔）</Label><Input value={form.multimodal} onChange={(event) => setForm((prev) => ({ ...prev, multimodal: event.target.value }))} placeholder="text,image" /></div>
        </div>

        <div className="flex flex-wrap gap-[18px] rounded-md border bg-muted px-3 py-2.5">
          <label className="flex items-center gap-2 text-[13px] text-foreground"><Checkbox checked={form.function_calling} onCheckedChange={(value) => setForm((prev) => ({ ...prev, function_calling: value === true }))} /> function_calling</label>
          <label className="flex items-center gap-2 text-[13px] text-foreground"><Checkbox checked={form.auto_thinking} onCheckedChange={(value) => setForm((prev) => ({ ...prev, auto_thinking: value === true }))} /> auto_thinking</label>
          <label className="flex items-center gap-2 text-[13px] text-foreground"><Checkbox checked={form.auto_search} onCheckedChange={(value) => setForm((prev) => ({ ...prev, auto_search: value === true }))} /> auto_search</label>
        </div>

        <div className="flex flex-col gap-1.5">
          <Label className="text-xs font-semibold text-muted-foreground">icon_url</Label>
          <Input value={form.icon_url} onChange={(event) => setForm((prev) => ({ ...prev, icon_url: event.target.value }))} />
        </div>
        <div className="flex flex-col gap-1.5">
          <Label className="text-xs font-semibold text-muted-foreground">capabilities JSON</Label>
          <Textarea className="min-h-[120px] font-mono text-xs" value={form.capabilitiesText} onChange={(event) => setForm((prev) => ({ ...prev, capabilitiesText: event.target.value }))} />
        </div>
        {formError && <div className="text-[13px] text-red-600 dark:text-red-400">{formError}</div>}
        <div className="flex justify-end gap-2 border-t pt-1"><Button onClick={() => setModal(null)} disabled={saving}>取消</Button><Button type="submit" tone="primary" disabled={saving}>{saving ? '保存中...' : '保存'}</Button></div>
      </form>
    )
  }

  const renderImportModal = (source: ImportSource, model: UnifiedModel) => {
    const isOpenRouter = source === 'openrouter'
    const query = catalogSearch.trim().toLowerCase()
    const items = isOpenRouter ? (openRouterCatalog ?? []) : (modelsDevCatalog?.items ?? [])
    const filteredItems = items.filter((item) => {
      const text = [item.id, item.name ?? '', 'provider' in item ? item.provider : ''].join(' ').toLowerCase()
      if (query && !text.includes(query)) return false
      if (!isOpenRouter && modelsDevProviderFilter && 'provider' in item && item.provider !== modelsDevProviderFilter) return false
      return true
    })

    const totalCount = filteredItems.length
    const totalPages = Math.max(1, Math.ceil(totalCount / 200))
    const currentPage = Math.min(modelsDevPage, totalPages)
    const visibleItems = filteredItems.slice((currentPage - 1) * 200, currentPage * 200)

    return (
      <div className="flex flex-col gap-3">
        <div className="text-xs text-muted-foreground">为 <b className="text-foreground">{model.model_id}</b> 选择 {isOpenRouter ? 'OpenRouter' : 'models.dev'} 元数据来源（导入将覆盖现有配置）。</div>
        <form className="flex flex-wrap items-center gap-2" onSubmit={(event) => { event.preventDefault(); void searchModelsDevCatalog() }}>
          <Input className="w-[260px]" value={catalogSearch} onChange={(event) => setCatalogSearch(event.target.value)} placeholder="输入 id / name 后回车或点击搜索..." />
          {!isOpenRouter && <NativeSelect className="min-w-[160px]" value={modelsDevProviderFilter} onChange={(event) => { setModelsDevProviderFilter(event.target.value); setModelsDevPage(1) }}><NativeSelectOption value="">所有渠道商</NativeSelectOption>{(modelsDevCatalog?.providers ?? []).map((provider) => <NativeSelectOption key={provider} value={provider}>{provider}</NativeSelectOption>)}</NativeSelect>}
          <Button type="submit" tone="primary" disabled={catalogLoading}>{catalogLoading ? '搜索中...' : '搜索'}</Button>
          <span className="ml-auto text-xs text-muted-foreground">{catalogLoading ? '拉取中...' : `匹配 ${totalCount} / ${items.length}（第 ${currentPage}/${totalPages} 页）`}</span>
        </form>
        {formError && <div className="text-[13px] text-red-600 dark:text-red-400">{formError}</div>}
        <div className="max-h-[50vh] overflow-auto rounded-md border">
          <SimpleTable<CatalogItem | ModelsDevCatalogItem>
            rows={visibleItems}
            emptyText={catalogLoading ? '正在拉取目录...' : '暂无匹配模型'}
            columns={isOpenRouter ? [
              { key: 'id', label: 'OpenRouter ID', render: (_value, row) => <span className="font-mono text-xs text-foreground">{row.id}<CatalogPreview item={row} /></span> },
              { key: 'name', label: '名称', width: '220px', render: (_value, row) => <span className="text-xs text-muted-foreground">{row.name || '—'}</span> },
              { key: 'context_length', label: 'context', width: '90px', render: (_value, row) => <span className="font-mono">{formatCount(row.context_length)}</span> },
              { key: 'action', label: '操作', width: '120px', render: (_value, row) => <Button tone="primary" disabled={saving} onClick={() => void importFromOpenRouter(model.model_id, row)}>选择并覆盖</Button> },
            ] : [
              { key: 'provider', label: '渠道商', width: '90px', render: (_value, row) => <span className="font-mono text-[11px] text-purple-500 dark:text-purple-400">{isModelsDevCatalogItem(row) ? row.provider : ''}</span> },
              { key: 'id', label: '源 ID', render: (_value, row) => <span className="font-mono text-xs text-foreground">{row.id}<CatalogPreview item={row} /></span> },
              { key: 'name', label: '名称', width: '180px', render: (_value, row) => <span className="text-xs text-muted-foreground">{row.name || '—'}</span> },
              { key: 'limits', label: 'ctx/out', width: '120px', render: (_value, row) => <span className="font-mono">{formatCount(row.context_length)} / {isModelsDevCatalogItem(row) ? formatCount(row.output_limit) : '—'}</span> },
              { key: 'action', label: '操作', width: '120px', render: (_value, row) => isModelsDevCatalogItem(row) ? <Button tone="primary" disabled={saving} onClick={() => void importFromModelsDev(model.model_id, row)}>选择并覆盖</Button> : null },
            ]}
          />
        </div>
        {totalCount > 200 && (
          <div className="flex justify-center">
            <Pager current={currentPage} total={totalCount} pageSize={200} onChange={setModelsDevPage} />
          </div>
        )}
      </div>
    )
  }

  const renderGlobalConfigModal = () => (
    <form onSubmit={saveGlobalConfig} className="flex flex-col gap-3.5">
      {globalConfig.loading ? <div className="p-6 text-center text-muted-foreground">正在加载全局配置...</div> : <>
        <SectionCard title="Tokenizer 规则" description="这里只保存自定义规则；内置默认规则不入库。"><Field label="rules JSON"><Textarea className="min-h-[180px] font-mono" value={globalConfig.tokenizerRulesText} onChange={(event) => setGlobalConfig((current) => ({ ...current, tokenizerRulesText: event.target.value }))} placeholder={JSON.stringify([{ name: '业务 GPT 别名', enabled: true, pattern: '^gpt-5\\.5$', type: 'chars', chars_per_token: 2 }], null, 2)} /></Field></SectionCard>
        <SectionCard title="推理厂商" description="reasoning_owned_by 多选，仅来自模型元数据已有 owned_by 值。"><div className="grid gap-2" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(160px, 1fr))' }}>{globalConfig.ownedByOptions.length ? globalConfig.ownedByOptions.map((ownedBy) => <label key={ownedBy} className="flex cursor-pointer items-center gap-2 rounded-md border bg-muted px-2.5 py-1.5"><Checkbox checked={globalConfig.selectedOwnedBy.includes(ownedBy)} onCheckedChange={() => toggleOwnedBy(ownedBy)} /><span className="font-mono text-xs text-foreground">{ownedBy}</span></label>) : <div className="text-xs text-muted-foreground">暂无 owned_by 元数据。</div>}</div></SectionCard>
        <SectionCard title="思考体系全局开关" description="thinking_global_enabled"><label className="flex w-max cursor-pointer items-center gap-2.5"><Checkbox checked={globalConfig.thinkingGlobalEnabled} onCheckedChange={(value) => setGlobalConfig((current) => ({ ...current, thinkingGlobalEnabled: value === true }))} />启用 thinking 参数体系</label></SectionCard>
        <SectionCard title="默认值展示区" description="只读"><div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))' }}><Field label="thinking_defaults"><Textarea readOnly className="min-h-[150px] font-mono" value={globalConfig.thinkingDefaultsText} /></Field><Field label="reasoning_defaults"><Textarea readOnly className="min-h-[150px] font-mono" value={globalConfig.reasoningDefaultsText} /></Field></div></SectionCard>
        <SectionCard title="模拟客户端默认配置" description="仅在模拟客户端（伪装客户端 preset）场景下补缺省字段；非模拟请求不注入默认思考等级与默认搜索。"><div className="flex flex-wrap items-center gap-6"><Field label="默认思考等级（reasoning_effort）"><NativeSelect value={globalConfig.simulatedReasoningEffort} onChange={(event) => setGlobalConfig((current) => ({ ...current, simulatedReasoningEffort: event.target.value }))}><NativeSelectOption value="">不设置（透传客户端原值）</NativeSelectOption><NativeSelectOption value="low">low</NativeSelectOption><NativeSelectOption value="medium">medium</NativeSelectOption><NativeSelectOption value="high">high</NativeSelectOption><NativeSelectOption value="xhigh">xhigh</NativeSelectOption></NativeSelect></Field><label className="flex cursor-pointer items-center gap-2 text-[13px] text-foreground"><Checkbox checked={globalConfig.simulatedAutoSearch} onCheckedChange={(value) => setGlobalConfig((current) => ({ ...current, simulatedAutoSearch: value === true }))} />默认开启搜索（auto_search）</label></div></SectionCard>
        <SectionCard title="默认元数据" description="没有单独配置元数据的模型将使用默认值"><Button onClick={() => { setModal(null); openDefaultModal() }}>编辑默认元数据</Button></SectionCard>
      </>}
      {formError && <div className="text-[13px] text-red-600 dark:text-red-400">{formError}</div>}
      <div className="flex justify-end gap-2"><Button onClick={() => setModal(null)} disabled={saving}>取消</Button><Button type="submit" tone="primary" disabled={saving || globalConfig.loading}>{saving ? '保存中...' : '保存全局配置'}</Button></div>
    </form>
  )

  const renderModal = () => {
    if (!modal) return null
    const isMetadataModal = modal.kind === 'metadata'
    const isDefaultModal = modal.kind === 'default'
    const title = isMetadataModal ? `${modal.mode === 'edit' ? '编辑' : '新增'}模型元数据${modal.model?.model_id ? ` - ${modal.model.model_id}` : ''}` : isDefaultModal ? '默认元数据' : modal.kind === 'import' ? `${modal.source === 'openrouter' ? '从 OpenRouter 导入' : '从 models.dev 导入'} - ${modal.model.model_id}` : '全局配置'
    const wide = modal.kind === 'import' || modal.kind === 'global-config'
    return (
      <Dialog open onOpenChange={(o) => { if (!o) setModal(null) }}>
        {/* 宽度用行内 style：shadcn DialogContent 基础类含 sm:max-w-md（响应式变体，
            编译后排在普通 max-w-* 之后），会压过 className 里的 max-w-[…]，导致弹框
            怎么调 className 都卡在 448px。行内 style 优先级最高，稳定生效。 */}
        <DialogContent
          className="flex max-h-[90vh] flex-col gap-4"
          style={{ width: wide ? '94vw' : '90vw', maxWidth: wide ? 1400 : 1200 }}
        >
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
          </DialogHeader>
          <div className="max-h-[80vh] overflow-auto pr-1">
            {modal.kind === 'import' ? renderImportModal(modal.source, modal.model) : modal.kind === 'global-config' ? renderGlobalConfigModal() : renderMetadataForm(isDefaultModal, isMetadataModal)}
          </div>
        </DialogContent>
      </Dialog>
    )
  }

  return (
    <AdminPage title="模型元数据" description="模型市场：统一展示运行时模型、元数据、渠道与能力信息" actions={<Button onClick={openGlobalConfigModal}>全局配置</Button>} contentStyle={{ gap: '16px' }}>
      {error && <Alert variant="destructive"><AlertTitle>加载/操作错误</AlertTitle><AlertDescription>{error}</AlertDescription></Alert>}
      <div className="grid min-h-0 flex-1 items-stretch gap-4" style={{ gridTemplateColumns: 'minmax(280px, 320px) minmax(0, 1fr)', gridTemplateRows: 'minmax(0, 1fr)' }}>
        <SectionCard title="筛选" description="按配置状态、渠道和输出 token 范围筛选" style={{ height: '100%', display: 'flex', flexDirection: 'column' }} bodyStyle={{ flex: 1, minHeight: 0, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}>
          <div className="flex min-h-0 flex-1 flex-col gap-[18px]">
            <Input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="搜索 model_id / name / 渠道 / upstream" />
            <div className="flex flex-col gap-2.5 border-t pt-[18px]"><div className="text-[11px] font-bold uppercase tracking-[0.4px] text-muted-foreground">状态</div><div className="flex flex-wrap gap-1.5">{STATUS_FILTERS.map((item) => <Chip key={item.key} active={status === item.key} onClick={() => setStatus(item.key)}>{item.label}</Chip>)}</div></div>
            <div className="flex flex-col gap-3 border-t pt-[18px]">
              <div className="flex items-center justify-between gap-2.5"><div className="text-[11px] font-bold uppercase tracking-[0.4px] text-muted-foreground">max_tokens 范围</div><span className="font-mono text-[11px] text-muted-foreground">{formatCount(parseTokenFilter(minTokens) ?? tokenBounds.min)} - {formatCount(parseTokenFilter(maxTokens) ?? tokenBounds.max)}</span></div>
              <Slider min={sliderMin} max={sliderMax} step={sliderStep} disabled={sliderDisabled} value={[Math.min(sliderLow, sliderHigh), Math.max(sliderLow, sliderHigh)]} onValueChange={([low, high]) => { setMinTokens(String(low)); setMaxTokens(String(high)) }} />
            </div>
            <div className="flex min-h-0 flex-1 flex-col gap-2.5 border-t pt-[18px]"><div className="text-[11px] font-bold uppercase tracking-[0.4px] text-muted-foreground">渠道</div><div className="flex min-h-0 flex-1 flex-wrap content-start gap-1.5 overflow-y-auto">{providers.length === 0 ? <span className="text-xs text-muted-foreground">暂无渠道</span> : providers.map((provider) => <Chip key={provider} active={selectedProviders.includes(provider)} onClick={() => toggleProvider(provider)}>{providerLabel(provider)}</Chip>)}</div></div>
          </div>
        </SectionCard>
        <div className="flex h-full min-w-0 flex-col gap-4">
          <SectionCard title="模型列表" description={`显示 ${pageItems.length} / 筛选 ${filtered.length} / 全部 ${unified.length}`} style={{ height: '100%', display: 'flex', flexDirection: 'column' }} bodyStyle={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }} toolbar={<div className="flex flex-wrap items-center justify-end gap-2.5"><div className="flex items-center gap-1.5 text-xs font-bold text-muted-foreground"><span>模型 {stats.modelCount}</span><span>未配置 {stats.missing}</span><span>可用 {stats.available}</span><span>渠道 {stats.providerCount}</span></div><Button tone="primary" onClick={() => openMetadataModal('add')}>新增元数据</Button><Button onClick={() => void loadData()} disabled={loading}>{loading ? '刷新中...' : '刷新数据'}</Button><div className="inline-flex rounded-md border p-0.5">{(['card', 'table'] as ViewMode[]).map((mode) => <button key={mode} type="button" onClick={() => setViewMode(mode)} className={cn('rounded px-2 py-0.5 text-xs', viewMode === mode ? 'bg-primary text-primary-foreground' : 'text-muted-foreground')}>{mode === 'card' ? '卡片' : '表格'}</button>)}</div><div className="flex items-center gap-2 text-xs font-bold text-muted-foreground"><span>每页</span><NativeSelect size="sm" value={String(pageSize)} onChange={(event) => setPageSize(Number(event.target.value))}>{PAGE_SIZES.map((size) => <NativeSelectOption key={size} value={String(size)}>{size}/页</NativeSelectOption>)}</NativeSelect></div></div>}>
            <div className="min-h-[320px] flex-1 overflow-y-auto rounded-md border bg-muted p-3">
            {loading && !data ? <div className="p-9"><Empty><EmptyHeader><EmptyDescription>加载中...</EmptyDescription></EmptyHeader></Empty></div> : viewMode === 'card' ? <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(330px, 1fr))' }}>{pageItems.length === 0 ? <div style={{ gridColumn: '1 / -1' }}><Empty><EmptyHeader><EmptyDescription>暂无匹配模型</EmptyDescription></EmptyHeader></Empty></div> : pageItems.map((model) => { const statusInfo = getStatusLabel(model); return <div key={model.model_id} className={cn('flex flex-col gap-3 rounded-lg border p-4', model._hasMeta ? 'bg-card' : 'border-red-400/35 bg-red-400/5')}><div className="flex min-w-0 items-start justify-between gap-2"><div className="min-w-0"><div title={model.model_id} className={cn('overflow-hidden text-ellipsis whitespace-nowrap font-mono text-[13px] font-extrabold', model._hasMeta ? 'text-foreground' : 'text-red-600 dark:text-red-400')}>{model.model_id}</div><div className="mt-[3px] text-xs text-muted-foreground">{model.name || (model._hasMeta ? '—' : '未配置元数据')}</div></div><Tag tone={statusInfo.tone}>{statusInfo.label}</Tag></div>{providerTags(model)}{routeLines(model)}<div className="grid grid-cols-2 gap-x-3 gap-y-2.5"><div><span className="text-[10px] font-bold uppercase tracking-[0.4px] text-muted-foreground">context</span><b className="block font-mono text-[13px] text-foreground">{formatCount(model.max_context_tokens)}</b></div><div><span className="text-[10px] font-bold uppercase tracking-[0.4px] text-muted-foreground">max_tokens</span><b className="block font-mono text-[13px] text-foreground">{formatCount(model.max_tokens)}</b></div><div><span className="text-[10px] font-bold uppercase tracking-[0.4px] text-muted-foreground">owned_by</span><b className="block text-[13px] text-foreground">{model.owned_by || '—'}</b></div><div><span className="text-[10px] font-bold uppercase tracking-[0.4px] text-muted-foreground">modalities</span><b className="block text-[13px] text-foreground">{model.multimodal.join('/') || [...model.input_modalities, ...model.output_modalities].join('/') || '—'}</b></div></div><CapabilityTags model={model} /><OtherParams model={model} /><div className="mt-auto border-t pt-3">{renderActions(model)}</div></div> })}</div> : <SimpleTable<UnifiedModel> rows={pageItems} emptyText="暂无匹配模型" columns={[{ key: 'model_id', label: '模型ID', width: '200px', render: (_value, row) => <span className={cn('font-mono font-bold', row._hasMeta ? 'text-foreground' : 'text-red-600 dark:text-red-400')}>{row.model_id}</span> }, { key: 'name', label: '名称', width: '150px', render: (_value, row) => <span className={row.name ? 'text-foreground' : 'text-muted-foreground'}>{row.name || (row._hasMeta ? '—' : '未配置')}</span> }, { key: '_providers', label: '渠道 / Route', width: '240px', render: (_value, row) => <div className="flex flex-col gap-1.5">{providerTags(row)}{routeLines(row)}</div> }, { key: 'max_context_tokens', label: 'Context', width: '110px', render: (_value, row) => <span className="font-mono tabular-nums">{formatCount(row.max_context_tokens)}</span> }, { key: 'max_tokens', label: 'Output', width: '100px', render: (_value, row) => <span className="font-mono tabular-nums">{formatCount(row.max_tokens)}</span> }, { key: 'multimodal', label: '模态/能力', width: '180px', render: (_value, row) => <div className="flex flex-col gap-1.5"><span className="text-[11px] text-muted-foreground">{row.multimodal.join('/') || '—'}</span><CapabilityTags model={row} /></div> }, { key: '_available', label: '状态', width: '80px', render: (_value, row) => { const statusInfo = getStatusLabel(row); return <Tag tone={statusInfo.tone}>{statusInfo.label}</Tag> } }, { key: 'other_params', label: '其他参数', width: '220px', render: (_value, row) => <div className="flex flex-col gap-2"><OtherParams model={row} /></div> }, { key: '_routes', label: '操作', width: '280px', render: (_value, row) => renderActions(row) }]} />}
            </div>
            <div className="mt-4 flex justify-center"><Pager current={currentPage} total={filtered.length} pageSize={pageSize} onChange={setPage} /></div>
          </SectionCard>
        </div>
      </div>
      {renderModal()}
      <UnifiedProviderModal
        open={editingProviderId !== null}
        providerId={editingProviderId ?? undefined}
        initialTab="basic"
        onClose={() => setEditingProviderId(null)}
        onChanged={() => { void loadData() }}
      />
    </AdminPage>
  )
}
