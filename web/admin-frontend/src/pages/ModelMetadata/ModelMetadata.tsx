import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactElement, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'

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
} from '../../api/modelMetadata'
import { getProviders } from '../../api/providers'
import type { ProviderSummary } from '../../types/admin'
import {
  AdminPage,
  SectionCard,
  SimpleTable,
  StatCard,
  StatGrid,
} from '../shared/AdminPage'

type ViewMode = 'card' | 'table'
type StatusFilter = 'configured' | 'missing' | 'no-route' | 'runtime' | 'all'
type ImportSource = 'openrouter' | 'modelsdev'
type ModalState =
  | { kind: 'config'; model: UnifiedModel }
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

function Button({ children, onClick, disabled = false, tone = 'default', type = 'button' }: { children: ReactNode; onClick?: () => void; disabled?: boolean; tone?: 'default' | 'primary' | 'danger'; type?: 'button' | 'submit' }) {
  const colors = {
    default: { background: 'var(--bg3)', color: 'var(--text)', border: 'var(--border)' },
    primary: { background: 'var(--blue)', color: '#fff', border: 'var(--blue)' },
    danger: { background: 'rgba(251,113,133,.12)', color: 'var(--red)', border: 'rgba(251,113,133,.35)' },
  }
  const color = colors[tone]
  return (
    <button type={type} onClick={onClick} disabled={disabled} style={{ padding: '7px 11px', fontSize: '12px', fontWeight: 700, borderRadius: 'var(--radius)', border: `1px solid ${color.border}`, background: color.background, color: color.color, cursor: disabled ? 'not-allowed' : 'pointer', opacity: disabled ? 0.6 : 1, whiteSpace: 'nowrap' }}>
      {children}
    </button>
  )
}

function Chip({ children, active, onClick }: { children: ReactNode; active: boolean; onClick: () => void }) {
  return (
    <button type="button" onClick={onClick} style={{ padding: '6px 10px', borderRadius: '999px', border: `1px solid ${active ? 'var(--blue)' : 'var(--border)'}`, background: active ? 'var(--tint)' : 'var(--surface2)', color: active ? 'var(--blue)' : 'var(--text2)', fontSize: '12px', fontWeight: 700, cursor: 'pointer' }}>
      {children}
    </button>
  )
}

function Tag({ children, tone = 'default', onClick, title }: { children: ReactNode; tone?: 'default' | 'blue' | 'green' | 'red' | 'yellow' | 'purple'; onClick?: () => void; title?: string }) {
  const palette = {
    default: { background: 'var(--surface2)', color: 'var(--text2)' },
    blue: { background: 'rgba(96,165,250,.12)', color: 'var(--blue)' },
    green: { background: 'rgba(52,211,153,.12)', color: 'var(--green)' },
    red: { background: 'rgba(251,113,133,.12)', color: 'var(--red)' },
    yellow: { background: 'rgba(251,191,36,.12)', color: 'var(--yellow)' },
    purple: { background: 'rgba(167,139,250,.12)', color: '#a78bfa' },
  }
  const Component = onClick ? 'button' : 'span'
  return (
    <Component type={onClick ? 'button' : undefined} title={title} onClick={onClick} style={{ display: 'inline-flex', alignItems: 'center', gap: '4px', padding: '2px 7px', borderRadius: '999px', border: 0, background: palette[tone].background, color: palette[tone].color, fontSize: '11px', fontWeight: 700, lineHeight: 1.6, cursor: onClick ? 'pointer' : 'default' }}>
      {children}
    </Component>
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

  if (tags.length === 0) return <span style={{ color: 'var(--text2)', fontSize: '12px' }}>—</span>
  return <span style={{ display: 'flex', flexWrap: 'wrap', gap: '4px' }}>{tags}</span>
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

function getModelKey(model: UnifiedModel): string {
  return model.model_id || model.name || 'unknown-model'
}

function OtherParams({ model }: { model: UnifiedModel }) {
  return (
    <details style={{ marginTop: '4px' }}>
      <summary style={{ cursor: 'pointer', color: 'var(--text2)', fontSize: '11px', fontWeight: 700, userSelect: 'none' }}>其他参数</summary>
      <div style={{ display: 'grid', gap: '8px', marginTop: '8px', padding: '10px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>
        <div style={{ display: 'grid', gridTemplateColumns: '88px minmax(0, 1fr)', gap: '8px', fontSize: '12px' }}><b style={{ color: 'var(--text2)' }}>object</b><span style={{ fontFamily: 'var(--fontM)', color: 'var(--textH)', overflowWrap: 'anywhere' }}>{model.object || '—'}</span></div>
        <div style={{ display: 'grid', gridTemplateColumns: '88px minmax(0, 1fr)', gap: '8px', fontSize: '12px' }}><b style={{ color: 'var(--text2)' }}>icon_url</b><span style={{ fontFamily: 'var(--fontM)', color: 'var(--textH)', overflowWrap: 'anywhere' }}>{model.icon_url || '—'}</span></div>
        <div style={{ display: 'grid', gridTemplateColumns: '88px minmax(0, 1fr)', gap: '8px', fontSize: '12px' }}><b style={{ color: 'var(--text2)' }}>created</b><span style={{ fontFamily: 'var(--fontM)', color: 'var(--textH)' }}>{formatCreated(model.created)}</span></div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '5px', fontSize: '12px' }}><b style={{ color: 'var(--text2)' }}>capabilities</b><pre style={{ margin: 0, maxHeight: '150px', overflow: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-word', fontFamily: 'var(--fontM)', fontSize: '11px', color: 'var(--textH)', background: 'var(--surface2)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '8px' }}>{JSON.stringify(model.capabilities ?? {}, null, 2)}</pre></div>
      </div>
    </details>
  )
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label style={{ display: 'flex', flexDirection: 'column', gap: '6px', fontSize: '12px', color: 'var(--text2)', fontWeight: 700 }}>{label}{children}</label>
}

const inputStyle = { width: '100%', boxSizing: 'border-box', padding: '9px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--text)', fontSize: '13px' } satisfies React.CSSProperties
const textareaMonoStyle = { ...inputStyle, fontFamily: 'var(--fontM)' } satisfies React.CSSProperties

function isModelsDevCatalogItem(item: CatalogItem | ModelsDevCatalogItem): item is ModelsDevCatalogItem {
  return typeof item.provider === 'string'
}

function CatalogPreview({ item }: { item: CatalogItem | ModelsDevCatalogItem }) {
  const normalized = recordValue(item.normalized)
  return (
    <details style={{ marginTop: '6px' }}>
      <summary style={{ cursor: 'pointer', color: 'var(--text2)', fontSize: '11px' }}>预览导入字段</summary>
      <pre style={{ maxHeight: '110px', overflow: 'auto', whiteSpace: 'pre-wrap', fontSize: '10px', color: 'var(--text2)', fontFamily: 'var(--fontM)', margin: '6px 0 0' }}>{JSON.stringify(normalized, null, 2)}</pre>
    </details>
  )
}

export function ModelMetadata() {
  const navigate = useNavigate()
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [data, setData] = useState<ModelMetadataResponse | null>(null)
  const [providerSummaries, setProviderSummaries] = useState<ProviderSummary[]>([])
  const [search, setSearch] = useState('')
  const [status, setStatus] = useState<StatusFilter>('configured')
  const [selectedProviders, setSelectedProviders] = useState<string[]>([])
  const [minTokens, setMinTokens] = useState('')
  const [maxTokens, setMaxTokens] = useState('')
  const [expandedOtherParams, setExpandedOtherParams] = useState<Record<string, boolean>>({})
  const [viewMode, setViewMode] = useState<ViewMode>('card')
  const [pageSize, setPageSize] = useState(24)
  const [page, setPage] = useState(1)
  const [modal, setModal] = useState<ModalState>(null)
  const [form, setForm] = useState<MetadataFormState>(() => createFormState(null))
  const [formError, setFormError] = useState<string | null>(null)
  const [openRouterCatalog, setOpenRouterCatalog] = useState<CatalogItem[] | null>(null)
  const [modelsDevCatalog, setModelsDevCatalog] = useState<{ items: ModelsDevCatalogItem[]; providers: string[] } | null>(null)
  const [catalogLoading, setCatalogLoading] = useState(false)
  const [catalogSearch, setCatalogSearch] = useState('')
  const [modelsDevProviderFilter, setModelsDevProviderFilter] = useState('')
  const [globalConfig, setGlobalConfig] = useState<GlobalConfigFormState>({ loading: true, tokenizerRulesText: '[]', ownedByOptions: [], selectedOwnedBy: [], thinkingGlobalEnabled: false, thinkingDefaultsText: '{}', reasoningDefaultsText: '{}' })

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
        getProviders().catch(() => [] as ProviderSummary[]),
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

  const toggleOtherParams = useCallback((key: string) => {
    setExpandedOtherParams((current) => ({ ...current, [key]: !current[key] }))
  }, [])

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

  const openConfigModal = useCallback((model: UnifiedModel) => {
    setFormError(null)
    setModal({ kind: 'config', model })
  }, [])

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

  const loadOpenRouterCatalog = useCallback(async () => {
    if (openRouterCatalog) return openRouterCatalog
    setCatalogLoading(true)
    try {
      const catalog = await fetchOpenRouterCatalog()
      setOpenRouterCatalog(catalog.items)
      return catalog.items
    } finally {
      setCatalogLoading(false)
    }
  }, [openRouterCatalog])

  const loadModelsDevCatalog = useCallback(async () => {
    if (modelsDevCatalog) return modelsDevCatalog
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
    setModelsDevProviderFilter(source === 'modelsdev' ? (sourceInfo?.provider ?? '') : '')
    setModal({ kind: 'import', source, model })
    void (source === 'openrouter' ? loadOpenRouterCatalog() : loadModelsDevCatalog()).catch((err) => setFormError(err instanceof Error ? err.message : '拉取目录失败'))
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
      await updateThinkingGlobalConfig({ reasoning_owned_by: globalConfig.selectedOwnedBy, thinking_global_enabled: globalConfig.thinkingGlobalEnabled })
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

  const providerTags = useCallback((model: UnifiedModel) => (
    <span style={{ display: 'flex', flexWrap: 'wrap', gap: '4px' }}>
      {model._providers.length > 0 ? model._providers.map((provider) => <Tag key={provider} tone="blue" title={provider} onClick={() => navigate(`/channels?provider=${encodeURIComponent(provider)}`)}>{providerLabel(provider)}</Tag>) : <span style={{ color: 'var(--text2)', fontSize: '12px' }}>无渠道</span>}
    </span>
  ), [navigate, providerLabel])

  const routeLines = useCallback((model: UnifiedModel) => (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '3px' }}>
      {model._routes.length > 0 ? model._routes.slice(0, 4).map((route, index) => (
        <div key={`${getRouteText(route)}-${index}`} style={{ fontFamily: 'var(--fontM)', fontSize: '10px', color: 'var(--text2)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={getRouteText(route)}>
          <span style={{ color: 'var(--blue)' }}>{providerLabel(textValue(route.provider)) || '—'}</span> / {textValue(route.upstream_model_id) || textValue(route.routed_model) || '—'}
        </div>
      )) : <span style={{ color: 'var(--text2)', fontSize: '11px' }}>无 route/upstream</span>}
      {model._routes.length > 4 && <span style={{ color: 'var(--text2)', fontSize: '10px' }}>+{model._routes.length - 4} 条路由</span>}
    </div>
  ), [providerLabel])

  const renderActions = useCallback((model: UnifiedModel) => {
    const originalSource = getOriginalSource(model)
    return (
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px', alignItems: 'center', justifyContent: 'flex-end', width: '100%' }}>
        <Button onClick={() => openConfigModal(model)}>配置</Button>
        {model._hasMeta ? <><Button onClick={() => openMetadataModal('edit', model)}>编辑</Button><Button tone="danger" disabled={saving} onClick={() => void handleDelete(model)}>删除</Button></> : <Button tone="primary" onClick={() => openMetadataModal('add', model)}>创建元数据</Button>}
        <span style={{ width: '1px', alignSelf: 'stretch', background: 'var(--border)', margin: '0 2px' }} />
        <Button onClick={() => openImportModal('openrouter', model)} disabled={saving}>OR 导入</Button>
        <Button onClick={() => openImportModal('modelsdev', model)} disabled={saving}>dev 导入</Button>
        <Button onClick={() => void autoImportFromOriginal(model)} disabled={saving || !originalSource}>原渠道</Button>
      </div>
    )
  }, [autoImportFromOriginal, handleDelete, openConfigModal, openImportModal, openMetadataModal, saving])

  const renderMetadataForm = (isDefaultModal: boolean, isMetadataModal: boolean) => (
    <form onSubmit={isDefaultModal ? handleSubmitDefault : handleSubmitMetadata} style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
      {isDefaultModal && <div style={{ color: 'var(--text2)', fontSize: '13px', lineHeight: 1.6 }}>默认元数据用于没有单独配置元数据的模型。保存会调用 <code>PUT /admin/model-metadata/default</code>。</div>}
      <Field label="model_id"><input style={inputStyle} value={isDefaultModal ? '__default__' : form.model_id} readOnly={isDefaultModal || (isMetadataModal && modal?.kind === 'metadata' && modal.mode === 'edit')} onChange={(event) => setForm((prev) => ({ ...prev, model_id: event.target.value }))} placeholder="qwen3-max" /></Field>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '12px' }}>
        <Field label="name"><input style={inputStyle} value={form.name} onChange={(event) => setForm((prev) => ({ ...prev, name: event.target.value }))} /></Field>
        <Field label="owned_by"><input style={inputStyle} value={form.owned_by} onChange={(event) => setForm((prev) => ({ ...prev, owned_by: event.target.value }))} /></Field>
        <Field label="object"><input style={inputStyle} value={form.object} onChange={(event) => setForm((prev) => ({ ...prev, object: event.target.value }))} /></Field>
      </div>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '12px' }}>
        <Field label="max_context_tokens"><input type="number" style={inputStyle} value={form.max_context_tokens} onChange={(event) => setForm((prev) => ({ ...prev, max_context_tokens: event.target.value }))} /></Field>
        <Field label="max_tokens"><input type="number" style={inputStyle} value={form.max_tokens} onChange={(event) => setForm((prev) => ({ ...prev, max_tokens: event.target.value }))} /></Field>
      </div>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '12px' }}>
        <Field label="input_modalities（逗号分隔）"><input style={inputStyle} value={form.input_modalities} onChange={(event) => setForm((prev) => ({ ...prev, input_modalities: event.target.value }))} placeholder="text,image" /></Field>
        <Field label="output_modalities（逗号分隔）"><input style={inputStyle} value={form.output_modalities} onChange={(event) => setForm((prev) => ({ ...prev, output_modalities: event.target.value }))} placeholder="text" /></Field>
        <Field label="multimodal（逗号分隔）"><input style={inputStyle} value={form.multimodal} onChange={(event) => setForm((prev) => ({ ...prev, multimodal: event.target.value }))} placeholder="text,image" /></Field>
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '14px' }}>
        <label><input type="checkbox" checked={form.function_calling} onChange={(event) => setForm((prev) => ({ ...prev, function_calling: event.target.checked }))} /> function_calling</label>
        <label><input type="checkbox" checked={form.auto_thinking} onChange={(event) => setForm((prev) => ({ ...prev, auto_thinking: event.target.checked }))} /> auto_thinking</label>
        <label><input type="checkbox" checked={form.auto_search} onChange={(event) => setForm((prev) => ({ ...prev, auto_search: event.target.checked }))} /> auto_search</label>
      </div>
      <Field label="icon_url"><input style={inputStyle} value={form.icon_url} onChange={(event) => setForm((prev) => ({ ...prev, icon_url: event.target.value }))} /></Field>
      <Field label="capabilities JSON"><textarea style={{ ...textareaMonoStyle, minHeight: '120px' }} value={form.capabilitiesText} onChange={(event) => setForm((prev) => ({ ...prev, capabilitiesText: event.target.value }))} /></Field>
      {formError && <div style={{ color: 'var(--red)', fontSize: '13px' }}>{formError}</div>}
      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px' }}><Button onClick={() => setModal(null)} disabled={saving}>取消</Button><Button type="submit" tone="primary" disabled={saving}>{saving ? '保存中...' : '保存'}</Button></div>
    </form>
  )

  const renderConfigModal = (model: UnifiedModel) => {
    const statusInfo = getStatusLabel(model)
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px', padding: '12px', border: '1px solid var(--border)', borderRadius: 'var(--radiusL)', background: 'var(--bg2)' }}>
          <div style={{ minWidth: 0, flex: 1 }}>
            <div style={{ fontFamily: 'var(--fontM)', fontSize: '15px', color: 'var(--textH)', fontWeight: 800, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={model.model_id}>{model.model_id}</div>
            <div style={{ marginTop: '3px', color: 'var(--text2)', fontSize: '12px' }}>{model.name || '未配置元数据'} · owned_by {model.owned_by || '—'}</div>
          </div>
          <Tag tone={statusInfo.tone}>{statusInfo.label}</Tag>
        </div>

        <SectionCard title="渠道映射" description={`${model._providers.length} 个 provider / ${model._routes.length} 条路由`}>
          {model._routes.length === 0 ? <div style={{ color: 'var(--text2)', fontSize: '13px' }}>暂无路由，模型不可调用。</div> : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              {model._routes.map((route, index) => (
                <div key={`${model.model_id}-route-${index}`} style={{ display: 'grid', gridTemplateColumns: '110px minmax(0, 1fr) auto', gap: '10px', alignItems: 'center', padding: '10px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--surface2)' }}>
                  <span style={{ color: 'var(--blue)', fontFamily: 'var(--fontM)', fontSize: '12px' }}>{providerLabel(textValue(route.provider)) || '—'}</span>
                  <span style={{ fontFamily: 'var(--fontM)', fontSize: '12px', color: 'var(--textH)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={textValue(route.upstream_model_id) || textValue(route.routed_model) || model.model_id}>{textValue(route.upstream_model_id) || textValue(route.routed_model) || model.model_id}</span>
                  <Button onClick={() => navigate(`/channels?provider=${encodeURIComponent(textValue(route.provider))}`)}>去渠道</Button>
                </div>
              ))}
            </div>
          )}
        </SectionCard>

        <SectionCard title="元数据快照" description="只读展示当前入库的元数据">
          <pre style={{ maxHeight: '35vh', overflow: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-word', fontFamily: 'var(--fontM)', fontSize: '11px', color: 'var(--textH)', background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '10px', margin: 0 }}>{JSON.stringify({
            model_id: model.model_id,
            name: model.name,
            owned_by: model.owned_by,
            object: model.object,
            max_context_tokens: model.max_context_tokens,
            max_tokens: model.max_tokens,
            input_modalities: model.input_modalities,
            output_modalities: model.output_modalities,
            multimodal: model.multimodal,
            function_calling: model.function_calling,
            auto_thinking: model.auto_thinking,
            auto_search: model.auto_search,
            capabilities: model.capabilities,
            icon_url: model.icon_url,
            created: model.created,
          }, null, 2)}</pre>
        </SectionCard>

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px' }}>
          <Button onClick={() => openMetadataModal('edit', model)}>编辑元数据</Button>
          <Button onClick={() => setModal(null)}>关闭</Button>
        </div>
      </div>
    )
  }

  const renderImportModal = (source: ImportSource, model: UnifiedModel) => {
    const isOpenRouter = source === 'openrouter'
    const query = catalogSearch.trim().toLowerCase()
    const items = isOpenRouter ? (openRouterCatalog ?? []) : (modelsDevCatalog?.items ?? [])
    const visibleItems = items.filter((item) => {
      const text = [item.id, item.name ?? '', 'provider' in item ? item.provider : ''].join(' ').toLowerCase()
      if (query && !text.includes(query)) return false
      if (!isOpenRouter && modelsDevProviderFilter && 'provider' in item && item.provider !== modelsDevProviderFilter) return false
      return true
    }).slice(0, 200)

    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
        <div style={{ color: 'var(--text2)', fontSize: '12px' }}>为 <b style={{ color: 'var(--textH)' }}>{model.model_id}</b> 选择 {isOpenRouter ? 'OpenRouter' : 'models.dev'} 元数据来源（导入将覆盖现有配置）。</div>
        <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
          <input style={{ ...inputStyle, width: '260px' }} value={catalogSearch} onChange={(event) => setCatalogSearch(event.target.value)} placeholder="过滤 id / name..." />
          {!isOpenRouter && <select style={{ ...inputStyle, width: '180px' }} value={modelsDevProviderFilter} onChange={(event) => setModelsDevProviderFilter(event.target.value)}><option value="">所有渠道商</option>{(modelsDevCatalog?.providers ?? []).map((provider) => <option key={provider} value={provider}>{provider}</option>)}</select>}
          <span style={{ marginLeft: 'auto', color: 'var(--text2)', fontSize: '12px' }}>{catalogLoading ? '拉取中...' : `匹配 ${visibleItems.length} / ${items.length}`}</span>
        </div>
        {formError && <div style={{ color: 'var(--red)', fontSize: '13px' }}>{formError}</div>}
        <div style={{ maxHeight: '55vh', overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
          <SimpleTable<CatalogItem | ModelsDevCatalogItem>
            rows={visibleItems}
            emptyText={catalogLoading ? '正在拉取目录...' : '暂无匹配模型'}
            columns={isOpenRouter ? [
              { key: 'id', label: 'OpenRouter ID', render: (_value, row) => <span style={{ color: 'var(--textH)', fontFamily: 'var(--fontM)', fontSize: '12px' }}>{row.id}<CatalogPreview item={row} /></span> },
              { key: 'name', label: '名称', width: '220px', render: (_value, row) => <span style={{ color: 'var(--text2)', fontSize: '12px' }}>{row.name || '—'}</span> },
              { key: 'context_length', label: 'context', width: '90px', render: (_value, row) => <span style={{ fontFamily: 'var(--fontM)' }}>{formatCount(row.context_length)}</span> },
              { key: 'action', label: '操作', width: '120px', render: (_value, row) => <Button tone="primary" disabled={saving} onClick={() => void importFromOpenRouter(model.model_id, row)}>选择并覆盖</Button> },
            ] : [
              { key: 'provider', label: '渠道商', width: '90px', render: (_value, row) => <span style={{ color: '#a78bfa', fontFamily: 'var(--fontM)', fontSize: '11px' }}>{isModelsDevCatalogItem(row) ? row.provider : ''}</span> },
              { key: 'id', label: '源 ID', render: (_value, row) => <span style={{ color: 'var(--textH)', fontFamily: 'var(--fontM)', fontSize: '12px' }}>{row.id}<CatalogPreview item={row} /></span> },
              { key: 'name', label: '名称', width: '180px', render: (_value, row) => <span style={{ color: 'var(--text2)', fontSize: '12px' }}>{row.name || '—'}</span> },
              { key: 'limits', label: 'ctx/out', width: '120px', render: (_value, row) => <span style={{ fontFamily: 'var(--fontM)' }}>{formatCount(row.context_length)} / {isModelsDevCatalogItem(row) ? formatCount(row.output_limit) : '—'}</span> },
              { key: 'action', label: '操作', width: '120px', render: (_value, row) => isModelsDevCatalogItem(row) ? <Button tone="primary" disabled={saving} onClick={() => void importFromModelsDev(model.model_id, row)}>选择并覆盖</Button> : null },
            ]}
          />
        </div>
      </div>
    )
  }

  const renderGlobalConfigModal = () => (
    <form onSubmit={saveGlobalConfig} style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
      {globalConfig.loading ? <div style={{ padding: '24px', color: 'var(--text2)', textAlign: 'center' }}>正在加载全局配置...</div> : <>
        <SectionCard title="Tokenizer 规则" description="这里只保存自定义规则；内置默认规则不入库。"><Field label="rules JSON"><textarea style={{ ...textareaMonoStyle, minHeight: '180px' }} value={globalConfig.tokenizerRulesText} onChange={(event) => setGlobalConfig((current) => ({ ...current, tokenizerRulesText: event.target.value }))} placeholder={JSON.stringify([{ name: '业务 GPT 别名', enabled: true, pattern: '^gpt-5\\.5$', type: 'chars', chars_per_token: 2 }], null, 2)} /></Field></SectionCard>
        <SectionCard title="推理厂商" description="reasoning_owned_by 多选，仅来自模型元数据已有 owned_by 值。"><div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(160px, 1fr))', gap: '8px' }}>{globalConfig.ownedByOptions.length ? globalConfig.ownedByOptions.map((ownedBy) => <label key={ownedBy} style={{ display: 'flex', alignItems: 'center', gap: '8px', padding: '7px 9px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)', cursor: 'pointer' }}><input type="checkbox" checked={globalConfig.selectedOwnedBy.includes(ownedBy)} onChange={() => toggleOwnedBy(ownedBy)} /><span style={{ fontFamily: 'var(--fontM)', fontSize: '12px', color: 'var(--textH)' }}>{ownedBy}</span></label>) : <div style={{ color: 'var(--text2)', fontSize: '12px' }}>暂无 owned_by 元数据。</div>}</div></SectionCard>
        <SectionCard title="思考体系全局开关" description="thinking_global_enabled"><label style={{ display: 'flex', alignItems: 'center', gap: '10px', cursor: 'pointer', width: 'max-content' }}><input type="checkbox" checked={globalConfig.thinkingGlobalEnabled} onChange={(event) => setGlobalConfig((current) => ({ ...current, thinkingGlobalEnabled: event.target.checked }))} />启用 thinking 参数体系</label></SectionCard>
        <SectionCard title="默认值展示区" description="只读"><div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))', gap: '12px' }}><Field label="thinking_defaults"><textarea readOnly style={{ ...textareaMonoStyle, minHeight: '150px' }} value={globalConfig.thinkingDefaultsText} /></Field><Field label="reasoning_defaults"><textarea readOnly style={{ ...textareaMonoStyle, minHeight: '150px' }} value={globalConfig.reasoningDefaultsText} /></Field></div></SectionCard>
      </>}
      {formError && <div style={{ color: 'var(--red)', fontSize: '13px' }}>{formError}</div>}
      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px' }}><Button onClick={() => setModal(null)} disabled={saving}>取消</Button><Button type="submit" tone="primary" disabled={saving || globalConfig.loading}>{saving ? '保存中...' : '保存全局配置'}</Button></div>
    </form>
  )

  const renderModal = () => {
    if (!modal) return null
    const isMetadataModal = modal.kind === 'metadata'
    const isDefaultModal = modal.kind === 'default'
    const title = modal.kind === 'config' ? `模型配置 - ${modal.model.model_id}` : isMetadataModal ? `${modal.mode === 'edit' ? '编辑' : '新增'}模型元数据${modal.model?.model_id ? ` - ${modal.model.model_id}` : ''}` : isDefaultModal ? '默认元数据' : modal.kind === 'import' ? `${modal.source === 'openrouter' ? '从 OpenRouter 导入' : '从 models.dev 导入'} - ${modal.model.model_id}` : '全局配置'
    return (
      <div role="dialog" aria-modal="true" style={{ position: 'fixed', inset: 0, zIndex: 1000, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '24px', background: 'rgba(0,0,0,.55)' }} onMouseDown={(event) => { if (event.target === event.currentTarget) setModal(null) }}>
        <div style={{ width: modal.kind === 'import' || modal.kind === 'global-config' || modal.kind === 'config' ? 'min(900px, 96vw)' : 'min(760px, 96vw)', maxHeight: '88vh', overflow: 'auto', background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radiusL)', boxShadow: 'var(--shadow)' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', alignItems: 'center', padding: '16px 18px', borderBottom: '1px solid var(--border)', position: 'sticky', top: 0, background: 'var(--surface)', zIndex: 10 }}><h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '16px' }}>{title}</h3><Button onClick={() => setModal(null)}>关闭</Button></div>
          <div style={{ padding: '18px' }}>{modal.kind === 'config' ? renderConfigModal(modal.model) : modal.kind === 'import' ? renderImportModal(modal.source, modal.model) : modal.kind === 'global-config' ? renderGlobalConfigModal() : renderMetadataForm(isDefaultModal, isMetadataModal)}</div>
        </div>
      </div>
    )
  }

  return (
    <AdminPage title="模型元数据" description="模型市场：统一展示运行时模型、元数据、渠道与能力信息" actions={<><Button onClick={openDefaultModal}>默认元数据</Button><Button onClick={openGlobalConfigModal}>全局配置</Button><Button tone="primary" onClick={() => openMetadataModal('add')}>新增元数据</Button><Button onClick={() => void loadData()} disabled={loading}>{loading ? '刷新中...' : '刷新数据'}</Button></>}>
      {error && <SectionCard title="加载/操作错误"><div style={{ color: 'var(--red)' }}>{error}</div></SectionCard>}
      <StatGrid columns={4}><StatCard label="模型数" value={stats.modelCount} tone="blue" /><StatCard label="未配置" value={stats.missing} tone={stats.missing > 0 ? 'red' : 'green'} /><StatCard label="可用模型" value={stats.available} tone="green" /><StatCard label="渠道数" value={stats.providerCount} tone="yellow" /></StatGrid>
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(280px, 320px) minmax(0, 1fr)', gap: '16px', alignItems: 'start' }}>
        <SectionCard title="筛选" description="按配置状态、渠道和输出 token 范围筛选">
          <div style={{ display: 'flex', flexDirection: 'column', gap: '18px' }}>
            <Field label="搜索（model_id / name / provider / upstream）"><input style={inputStyle} value={search} onChange={(event) => setSearch(event.target.value)} placeholder="qwen / openai / upstream" /></Field>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', paddingTop: '18px', borderTop: '1px solid var(--border)' }}><div style={{ color: 'var(--text2)', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>状态</div><div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>{STATUS_FILTERS.map((item) => <Chip key={item.key} active={status === item.key} onClick={() => setStatus(item.key)}>{item.label}</Chip>)}</div></div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', paddingTop: '18px', borderTop: '1px solid var(--border)' }}><div style={{ color: 'var(--text2)', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>Provider</div><div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px', maxHeight: '260px', overflow: 'auto' }}>{providers.length === 0 ? <span style={{ color: 'var(--text2)', fontSize: '12px' }}>暂无渠道</span> : providers.map((provider) => <Chip key={provider} active={selectedProviders.includes(provider)} onClick={() => toggleProvider(provider)}>{providerLabel(provider)}</Chip>)}</div></div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px', paddingTop: '18px', borderTop: '1px solid var(--border)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: '10px', alignItems: 'center' }}><div style={{ color: 'var(--text2)', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>max_tokens 范围</div><span style={{ color: 'var(--text2)', fontSize: '11px', fontFamily: 'var(--fontM)' }}>{formatCount(parseTokenFilter(minTokens) ?? tokenBounds.min)} - {formatCount(parseTokenFilter(maxTokens) ?? tokenBounds.max)}</span></div>
              <div style={{ position: 'relative', height: '34px', opacity: sliderDisabled ? 0.55 : 1 }}>
                <input type="range" min={sliderMin} max={sliderMax} step={sliderStep} disabled={sliderDisabled} value={Math.min(sliderLow, sliderHigh)} onChange={(event) => { const value = Number.parseInt(event.target.value, 10); setMinTokens(String(Math.min(value, sliderHigh))) }} style={{ position: 'absolute', inset: '6px 0 auto', width: '100%', accentColor: 'var(--blue)' }} />
                <input type="range" min={sliderMin} max={sliderMax} step={sliderStep} disabled={sliderDisabled} value={Math.max(sliderLow, sliderHigh)} onChange={(event) => { const value = Number.parseInt(event.target.value, 10); setMaxTokens(String(Math.max(value, sliderLow))) }} style={{ position: 'absolute', inset: '18px 0 auto', width: '100%', accentColor: 'var(--green)' }} />
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px' }}><Field label="最小输出 token"><input type="number" style={inputStyle} value={minTokens} onChange={(event) => setMinTokens(event.target.value)} placeholder={String(tokenBounds.min || '')} /></Field><Field label="最大输出 token"><input type="number" style={inputStyle} value={maxTokens} onChange={(event) => setMaxTokens(event.target.value)} placeholder={String(tokenBounds.max || '')} /></Field></div>
            </div>
          </div>
        </SectionCard>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '16px', minWidth: 0 }}>
          <SectionCard title="模型列表" description={`显示 ${pageItems.length} / 筛选 ${filtered.length} / 全部 ${unified.length}`} toolbar={<div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap', justifyContent: 'flex-end' }}><div style={{ display: 'flex', gap: '6px', alignItems: 'center', padding: '4px', border: '1px solid var(--border)', borderRadius: '999px', background: 'var(--bg2)' }}><Button tone={viewMode === 'card' ? 'primary' : 'default'} onClick={() => setViewMode('card')}>卡片</Button><Button tone={viewMode === 'table' ? 'primary' : 'default'} onClick={() => setViewMode('table')}>表格</Button></div><div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--text2)', fontSize: '12px', fontWeight: 700 }}><span>每页</span><select style={{ ...inputStyle, width: '96px', padding: '7px 9px' }} value={pageSize} onChange={(event) => setPageSize(Number.parseInt(event.target.value, 10))}>{PAGE_SIZES.map((size) => <option key={size} value={size}>{size}/页</option>)}</select></div></div>}>
            <div style={{ maxHeight: 'calc(100vh - 280px)', minHeight: '320px', overflowY: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '12px', background: 'var(--bg2)' }}>
            {loading && !data ? <div style={{ padding: '36px', textAlign: 'center', color: 'var(--text2)' }}>加载中...</div> : viewMode === 'card' ? <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(330px, 1fr))', gap: '12px' }}>{pageItems.length === 0 ? <div style={{ gridColumn: '1 / -1', padding: '32px', textAlign: 'center', color: 'var(--text2)' }}>暂无匹配模型</div> : pageItems.map((model) => { const statusInfo = getStatusLabel(model); return <div key={model.model_id} style={{ display: 'flex', flexDirection: 'column', gap: '12px', padding: '16px', border: `1px solid ${model._hasMeta ? 'var(--border)' : 'rgba(251,113,133,.35)'}`, borderRadius: 'var(--radiusL)', background: model._hasMeta ? 'var(--surface2)' : 'rgba(251,113,133,.05)' }}><div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '8px', minWidth: 0 }}><div style={{ minWidth: 0 }}><div title={model.model_id} style={{ fontFamily: 'var(--fontM)', fontSize: '13px', color: model._hasMeta ? 'var(--textH)' : 'var(--red)', fontWeight: 800, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{model.model_id}</div><div style={{ marginTop: '3px', color: 'var(--text2)', fontSize: '12px' }}>{model.name || (model._hasMeta ? '—' : '未配置元数据')}</div></div><Tag tone={statusInfo.tone}>{statusInfo.label}</Tag></div>{providerTags(model)}{routeLines(model)}<div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px 12px' }}><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>context</span><b style={{ display: 'block', color: 'var(--textH)', fontFamily: 'var(--fontM)', fontSize: '13px' }}>{formatCount(model.max_context_tokens)}</b></div><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>max_tokens</span><b style={{ display: 'block', color: 'var(--textH)', fontFamily: 'var(--fontM)', fontSize: '13px' }}>{formatCount(model.max_tokens)}</b></div><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>owned_by</span><b style={{ display: 'block', color: 'var(--textH)', fontSize: '13px' }}>{model.owned_by || '—'}</b></div><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>modalities</span><b style={{ display: 'block', color: 'var(--textH)', fontSize: '13px' }}>{model.multimodal.join('/') || [...model.input_modalities, ...model.output_modalities].join('/') || '—'}</b></div></div><CapabilityTags model={model} /><Button onClick={() => toggleOtherParams(getModelKey(model))}>{expandedOtherParams[getModelKey(model)] ? '收起其他参数' : '其他参数'}</Button>{expandedOtherParams[getModelKey(model)] && <OtherParams model={model} />}<div style={{ marginTop: 'auto', paddingTop: '12px', borderTop: '1px solid var(--border)' }}>{renderActions(model)}</div></div> })}</div> : <SimpleTable<UnifiedModel> rows={pageItems} emptyText="暂无匹配模型" columns={[{ key: 'model_id', label: '模型ID', width: '200px', render: (_value, row) => <span style={{ color: row._hasMeta ? 'var(--textH)' : 'var(--red)', fontFamily: 'var(--fontM)', fontWeight: 700 }}>{row.model_id}</span> }, { key: 'name', label: '名称', width: '150px', render: (_value, row) => <span style={{ color: row.name ? 'var(--text)' : 'var(--text2)' }}>{row.name || (row._hasMeta ? '—' : '未配置')}</span> }, { key: '_providers', label: 'Provider / Route', width: '240px', render: (_value, row) => <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>{providerTags(row)}{routeLines(row)}</div> }, { key: 'max_context_tokens', label: 'Context', width: '110px', render: (_value, row) => <span style={{ fontFamily: 'var(--fontM)', fontVariantNumeric: 'tabular-nums' }}>{formatCount(row.max_context_tokens)}</span> }, { key: 'max_tokens', label: 'Output', width: '100px', render: (_value, row) => <span style={{ fontFamily: 'var(--fontM)', fontVariantNumeric: 'tabular-nums' }}>{formatCount(row.max_tokens)}</span> }, { key: 'multimodal', label: '模态/能力', width: '180px', render: (_value, row) => <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><span style={{ color: 'var(--text2)', fontSize: '11px' }}>{row.multimodal.join('/') || '—'}</span><CapabilityTags model={row} /></div> }, { key: '_available', label: '状态', width: '80px', render: (_value, row) => { const statusInfo = getStatusLabel(row); return <Tag tone={statusInfo.tone}>{statusInfo.label}</Tag> } }, { key: 'other_params', label: '其他参数', width: '220px', render: (_value, row) => <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}><Button onClick={() => toggleOtherParams(getModelKey(row))}>{expandedOtherParams[getModelKey(row)] ? '收起其他参数' : '其他参数'}</Button>{expandedOtherParams[getModelKey(row)] && <OtherParams model={row} />}</div> }, { key: '_routes', label: '操作', width: '280px', render: (_value, row) => renderActions(row) }]} />}
            </div>
            <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', gap: '8px', marginTop: '16px', flexWrap: 'wrap', color: 'var(--text2)', fontSize: '12px' }}><Button disabled={currentPage <= 1} onClick={() => setPage((value) => Math.max(1, value - 1))}>上一页</Button><span>第 {currentPage} / {totalPages} 页，共 {filtered.length} 个</span><Button disabled={currentPage >= totalPages} onClick={() => setPage((value) => Math.min(totalPages, value + 1))}>下一页</Button></div>
          </SectionCard>
        </div>
      </div>
      {renderModal()}
    </AdminPage>
  )
}
