import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactElement, type ReactNode } from 'react'
import {
  Alert,
  Button as AntButton,
  Empty,
  Form,
  Modal,
  Pagination,
  Segmented,
  Select,
  Slider,
  Tag as AntTag,
} from 'antd'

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
import { deleteProvider, getProviders } from '../../api/providers'
import type { ProviderLite } from '../../types/admin'
import {
  AdminPage,
  SectionCard,
  SimpleTable,
} from '../shared/AdminPage'
import { UnifiedProviderModal } from '../Channels/Channels'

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

function Button({ children, onClick, disabled = false, tone = 'default', type = 'button' }: { children: ReactNode; onClick?: () => void; disabled?: boolean; tone?: 'default' | 'primary' | 'danger'; type?: 'button' | 'submit' }) {
  return (
    <AntButton
      type={tone === 'primary' ? 'primary' : 'default'}
      danger={tone === 'danger'}
      disabled={disabled}
      onClick={onClick}
      htmlType={type}
      size="small"
    >
      {children}
    </AntButton>
  )
}

function Chip({ children, active, onClick }: { children: ReactNode; active: boolean; onClick: () => void }) {
  return (
    <AntTag.CheckableTag checked={active} onChange={() => onClick()} style={{ border: '1px solid var(--border)', borderRadius: 999, padding: '4px 10px', marginInlineEnd: 0 }}>
      {children}
    </AntTag.CheckableTag>
  )
}

function Tag({ children, tone = 'default', onClick, title }: { children: ReactNode; tone?: 'default' | 'blue' | 'green' | 'red' | 'yellow' | 'purple'; onClick?: () => void; title?: string }) {
  const colors = {
    default: 'default',
    blue: 'blue',
    green: 'green',
    red: 'red',
    yellow: 'gold',
    purple: 'purple',
  } as const
  return (
    <AntTag color={colors[tone]} title={title} onClick={onClick} style={{ cursor: onClick ? 'pointer' : 'default', marginInlineEnd: 0 }}>
      {children}
    </AntTag>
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
  return <Form.Item label={label} style={{ marginBottom: 0 }}>{children}</Form.Item>
}

const inputStyle = { width: '100%' } satisfies React.CSSProperties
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
  const [editingProvider, setEditingProvider] = useState<ProviderLite | null>(null)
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

  const openProviderEditor = useCallback((providerName: string) => {
    const summary = providerSummaries.find((item) => item.name === providerName || item.id === providerName)
    if (!summary) { setError(`未找到渠道：${providerName}`); return }
    setEditingProvider(summary)
  }, [providerSummaries])

  const providerTags = useCallback((model: UnifiedModel) => (
    <span style={{ display: 'flex', flexWrap: 'wrap', gap: '4px' }}>
      {model._providers.length > 0 ? model._providers.map((provider) => <Tag key={provider} tone="blue" title={`${provider}（点击编辑渠道）`} onClick={() => openProviderEditor(provider)}>{providerLabel(provider)}</Tag>) : <span style={{ color: 'var(--text2)', fontSize: '12px' }}>无渠道</span>}
    </span>
  ), [openProviderEditor, providerLabel])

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
      <div style={{ display: 'flex', flexWrap: 'nowrap', gap: '6px', alignItems: 'center', justifyContent: 'flex-end', width: '100%', overflowX: 'auto' }}>
        {model._hasMeta ? <><Button onClick={() => openMetadataModal('edit', model)}>编辑</Button><Button tone="danger" disabled={saving} onClick={() => void handleDelete(model)}>删除</Button></> : <Button tone="primary" onClick={() => openMetadataModal('add', model)}>创建元数据</Button>}
        <span style={{ width: '1px', alignSelf: 'stretch', background: 'var(--border)', margin: '0 2px' }} />
        <Button onClick={() => openImportModal('openrouter', model)} disabled={saving}>OR 导入</Button>
        <Button onClick={() => openImportModal('modelsdev', model)} disabled={saving}>dev 导入</Button>
        <Button onClick={() => void autoImportFromOriginal(model)} disabled={saving || !originalSource}>原渠道</Button>
      </div>
    )
  }, [autoImportFromOriginal, handleDelete, openImportModal, openMetadataModal, saving])

  const renderMetadataForm = (isDefaultModal: boolean, isMetadataModal: boolean) => {
    const formInputStyle = { ...inputStyle, padding: '7px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--textH)', fontSize: '13px' } satisfies React.CSSProperties
    const readOnlyModelId = isDefaultModal || (isMetadataModal && modal?.kind === 'metadata' && modal.mode === 'edit')
    return (
      <form onSubmit={isDefaultModal ? handleSubmitDefault : handleSubmitMetadata} style={{ display: 'flex', flexDirection: 'column', gap: '18px' }}>
        {isDefaultModal && <div style={{ color: 'var(--text2)', fontSize: '13px', lineHeight: 1.6, padding: '10px 12px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>默认元数据用于没有单独配置元数据的模型。保存会调用 <code>PUT /admin/model-metadata/default</code>。</div>}

        <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
          <label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>model_id</label>
          <input style={formInputStyle} value={isDefaultModal ? '__default__' : form.model_id} readOnly={readOnlyModelId} onChange={(event) => setForm((prev) => ({ ...prev, model_id: event.target.value }))} placeholder="qwen3-max" />
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '14px' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>name</label><input style={formInputStyle} value={form.name} onChange={(event) => setForm((prev) => ({ ...prev, name: event.target.value }))} /></div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>owned_by</label><input style={formInputStyle} value={form.owned_by} onChange={(event) => setForm((prev) => ({ ...prev, owned_by: event.target.value }))} /></div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>object</label><input style={formInputStyle} value={form.object} onChange={(event) => setForm((prev) => ({ ...prev, object: event.target.value }))} /></div>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '14px' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>max_context_tokens</label><input type="number" style={formInputStyle} value={form.max_context_tokens} onChange={(event) => setForm((prev) => ({ ...prev, max_context_tokens: event.target.value }))} /></div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>max_tokens</label><input type="number" style={formInputStyle} value={form.max_tokens} onChange={(event) => setForm((prev) => ({ ...prev, max_tokens: event.target.value }))} /></div>
        </div>

        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '14px' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>input_modalities（逗号分隔）</label><input style={formInputStyle} value={form.input_modalities} onChange={(event) => setForm((prev) => ({ ...prev, input_modalities: event.target.value }))} placeholder="text,image" /></div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>output_modalities（逗号分隔）</label><input style={formInputStyle} value={form.output_modalities} onChange={(event) => setForm((prev) => ({ ...prev, output_modalities: event.target.value }))} placeholder="text" /></div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>multimodal（逗号分隔）</label><input style={formInputStyle} value={form.multimodal} onChange={(event) => setForm((prev) => ({ ...prev, multimodal: event.target.value }))} placeholder="text,image" /></div>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '18px', padding: '10px 12px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '13px', color: 'var(--textH)' }}><input type="checkbox" checked={form.function_calling} onChange={(event) => setForm((prev) => ({ ...prev, function_calling: event.target.checked }))} /> function_calling</label>
          <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '13px', color: 'var(--textH)' }}><input type="checkbox" checked={form.auto_thinking} onChange={(event) => setForm((prev) => ({ ...prev, auto_thinking: event.target.checked }))} /> auto_thinking</label>
          <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '13px', color: 'var(--textH)' }}><input type="checkbox" checked={form.auto_search} onChange={(event) => setForm((prev) => ({ ...prev, auto_search: event.target.checked }))} /> auto_search</label>
        </div>

        <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
          <label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>icon_url</label>
          <input style={formInputStyle} value={form.icon_url} onChange={(event) => setForm((prev) => ({ ...prev, icon_url: event.target.value }))} />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
          <label style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>capabilities JSON</label>
          <textarea style={{ ...textareaMonoStyle, minHeight: '120px', padding: '9px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--textH)', fontSize: '12px' }} value={form.capabilitiesText} onChange={(event) => setForm((prev) => ({ ...prev, capabilitiesText: event.target.value }))} />
        </div>
        {formError && <div style={{ color: 'var(--red)', fontSize: '13px' }}>{formError}</div>}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px', paddingTop: '4px', borderTop: '1px solid var(--border)' }}><Button onClick={() => setModal(null)} disabled={saving}>取消</Button><Button type="submit" tone="primary" disabled={saving}>{saving ? '保存中...' : '保存'}</Button></div>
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
      <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
        <div style={{ color: 'var(--text2)', fontSize: '12px' }}>为 <b style={{ color: 'var(--textH)' }}>{model.model_id}</b> 选择 {isOpenRouter ? 'OpenRouter' : 'models.dev'} 元数据来源（导入将覆盖现有配置）。</div>
        <form style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }} onSubmit={(event) => { event.preventDefault(); void searchModelsDevCatalog() }}>
          <input style={{ ...inputStyle, width: '260px', padding: '7px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--textH)' }} value={catalogSearch} onChange={(event) => setCatalogSearch(event.target.value)} placeholder="输入 id / name 后回车或点击搜索..." />
          {!isOpenRouter && <select style={{ padding: '7px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--textH)', minWidth: '160px' }} value={modelsDevProviderFilter} onChange={(event) => { setModelsDevProviderFilter(event.target.value); setModelsDevPage(1) }}><option value="">所有渠道商</option>{(modelsDevCatalog?.providers ?? []).map((provider) => <option key={provider} value={provider}>{provider}</option>)}</select>}
          <Button type="submit" tone="primary" disabled={catalogLoading}>{catalogLoading ? '搜索中...' : '搜索'}</Button>
          <span style={{ marginLeft: 'auto', color: 'var(--text2)', fontSize: '12px' }}>{catalogLoading ? '拉取中...' : `匹配 ${totalCount} / ${items.length}（第 ${currentPage}/${totalPages} 页）`}</span>        </form>
        {formError && <div style={{ color: 'var(--red)', fontSize: '13px' }}>{formError}</div>}
        <div style={{ maxHeight: '50vh', overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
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
        {totalCount > 200 && (
          <div style={{ display: 'flex', justifyContent: 'center' }}>
            <Pagination size="small" current={currentPage} total={totalCount} pageSize={200} showSizeChanger={false} onChange={setModelsDevPage} showTotal={(total) => `共 ${total} 个`} />
          </div>
        )}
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
        <SectionCard title="模拟客户端默认配置" description="仅在模拟客户端（伪装客户端 preset）场景下补缺省字段；非模拟请求不注入默认思考等级与默认搜索。"><div style={{ display: 'flex', flexWrap: 'wrap', gap: '24px', alignItems: 'center' }}><Field label="默认思考等级（reasoning_effort）"><select style={{ padding: '6px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--textH)' }} value={globalConfig.simulatedReasoningEffort} onChange={(event) => setGlobalConfig((current) => ({ ...current, simulatedReasoningEffort: event.target.value }))}><option value="">不设置（透传客户端原值）</option><option value="low">low</option><option value="medium">medium</option><option value="high">high</option><option value="xhigh">xhigh</option></select></Field><label style={{ display: 'flex', alignItems: 'center', gap: '8px', cursor: 'pointer', color: 'var(--textH)', fontSize: '13px' }}><input type="checkbox" checked={globalConfig.simulatedAutoSearch} onChange={(event) => setGlobalConfig((current) => ({ ...current, simulatedAutoSearch: event.target.checked }))} />默认开启搜索（auto_search）</label></div></SectionCard>
        <SectionCard title="默认元数据" description="没有单独配置元数据的模型将使用默认值"><Button onClick={() => { setModal(null); openDefaultModal() }}>编辑默认元数据</Button></SectionCard>
      </>}
      {formError && <div style={{ color: 'var(--red)', fontSize: '13px' }}>{formError}</div>}
      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '8px' }}><Button onClick={() => setModal(null)} disabled={saving}>取消</Button><Button type="submit" tone="primary" disabled={saving || globalConfig.loading}>{saving ? '保存中...' : '保存全局配置'}</Button></div>
    </form>
  )

  const renderModal = () => {
    if (!modal) return null
    const isMetadataModal = modal.kind === 'metadata'
    const isDefaultModal = modal.kind === 'default'
    const title = isMetadataModal ? `${modal.mode === 'edit' ? '编辑' : '新增'}模型元数据${modal.model?.model_id ? ` - ${modal.model.model_id}` : ''}` : isDefaultModal ? '默认元数据' : modal.kind === 'import' ? `${modal.source === 'openrouter' ? '从 OpenRouter 导入' : '从 models.dev 导入'} - ${modal.model.model_id}` : '全局配置'
    return (
      <Modal
        open
        title={title}
        onCancel={() => setModal(null)}
        footer={null}
        width={modal.kind === 'import' || modal.kind === 'global-config' ? 900 : 760}
        styles={{ body: { maxHeight: '76vh', overflow: 'auto' } }}
        destroyOnHidden
      >
        {modal.kind === 'import' ? renderImportModal(modal.source, modal.model) : modal.kind === 'global-config' ? renderGlobalConfigModal() : renderMetadataForm(isDefaultModal, isMetadataModal)}
      </Modal>
    )
  }

  return (
    <AdminPage title="模型元数据" description="模型市场：统一展示运行时模型、元数据、渠道与能力信息" actions={<Button onClick={openGlobalConfigModal}>全局配置</Button>} contentStyle={{ gap: '16px' }}>
      {error && <Alert type="error" showIcon message="加载/操作错误" description={error} />}
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(280px, 320px) minmax(0, 1fr)', gridTemplateRows: 'minmax(0, 1fr)', gap: '16px', alignItems: 'stretch', flex: 1, minHeight: 0 }}>
        <SectionCard title="筛选" description="按配置状态、渠道和输出 token 范围筛选" style={{ height: '100%', display: 'flex', flexDirection: 'column' }} bodyStyle={{ flex: 1, minHeight: 0, overflow: 'hidden', display: 'flex', flexDirection: 'column' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '18px', flex: 1, minHeight: 0 }}>
            <input style={{ ...inputStyle, padding: '8px 10px', borderRadius: 'var(--radius)', border: '1px solid var(--border)', background: 'var(--bg2)', color: 'var(--textH)' }} value={search} onChange={(event) => setSearch(event.target.value)} placeholder="搜索 model_id / name / 渠道 / upstream" />
            <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', paddingTop: '18px', borderTop: '1px solid var(--border)' }}><div style={{ color: 'var(--text2)', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>状态</div><div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>{STATUS_FILTERS.map((item) => <Chip key={item.key} active={status === item.key} onClick={() => setStatus(item.key)}>{item.label}</Chip>)}</div></div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '10px', paddingTop: '18px', borderTop: '1px solid var(--border)', flex: 1, minHeight: 0 }}><div style={{ color: 'var(--text2)', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>渠道</div><div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px', flex: 1, minHeight: 0, overflow: 'auto', alignContent: 'flex-start' }}>{providers.length === 0 ? <span style={{ color: 'var(--text2)', fontSize: '12px' }}>暂无渠道</span> : providers.map((provider) => <Chip key={provider} active={selectedProviders.includes(provider)} onClick={() => toggleProvider(provider)}>{providerLabel(provider)}</Chip>)}</div></div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px', paddingTop: '18px', borderTop: '1px solid var(--border)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: '10px', alignItems: 'center' }}><div style={{ color: 'var(--text2)', fontSize: '11px', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>max_tokens 范围</div><span style={{ color: 'var(--text2)', fontSize: '11px', fontFamily: 'var(--fontM)' }}>{formatCount(parseTokenFilter(minTokens) ?? tokenBounds.min)} - {formatCount(parseTokenFilter(maxTokens) ?? tokenBounds.max)}</span></div>
              <Slider range min={sliderMin} max={sliderMax} step={sliderStep} disabled={sliderDisabled} value={[Math.min(sliderLow, sliderHigh), Math.max(sliderLow, sliderHigh)]} onChange={([low, high]) => { setMinTokens(String(low)); setMaxTokens(String(high)) }} />
            </div>
          </div>
        </SectionCard>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '16px', minWidth: 0, height: '100%' }}>
          <SectionCard title="模型列表" description={`显示 ${pageItems.length} / 筛选 ${filtered.length} / 全部 ${unified.length}`} style={{ height: '100%', display: 'flex', flexDirection: 'column' }} bodyStyle={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }} toolbar={<div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap', justifyContent: 'flex-end' }}><div style={{ display: 'flex', gap: '6px', alignItems: 'center', color: 'var(--text2)', fontSize: '12px', fontWeight: 700 }}><span>模型 {stats.modelCount}</span><span>未配置 {stats.missing}</span><span>可用 {stats.available}</span><span>渠道 {stats.providerCount}</span></div><Button tone="primary" onClick={() => openMetadataModal('add')}>新增元数据</Button><Button onClick={() => void loadData()} disabled={loading}>{loading ? '刷新中...' : '刷新数据'}</Button><Segmented size="small" value={viewMode} onChange={(value) => setViewMode(value as ViewMode)} options={[{ label: '卡片', value: 'card' }, { label: '表格', value: 'table' }]} /><div style={{ display: 'flex', alignItems: 'center', gap: '8px', color: 'var(--text2)', fontSize: '12px', fontWeight: 700 }}><span>每页</span><Select size="small" style={{ width: 100 }} value={pageSize} onChange={setPageSize} options={PAGE_SIZES.map((size) => ({ value: size, label: `${size}/页` }))} /></div></div>}>
            <div style={{ flex: 1, minHeight: '320px', overflowY: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '12px', background: 'var(--bg2)' }}>
            {loading && !data ? <div style={{ padding: '36px' }}><Empty description="加载中..." /></div> : viewMode === 'card' ? <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(330px, 1fr))', gap: '12px' }}>{pageItems.length === 0 ? <div style={{ gridColumn: '1 / -1' }}><Empty description="暂无匹配模型" /></div> : pageItems.map((model) => { const statusInfo = getStatusLabel(model); return <div key={model.model_id} style={{ display: 'flex', flexDirection: 'column', gap: '12px', padding: '16px', border: `1px solid ${model._hasMeta ? 'var(--border)' : 'rgba(251,113,133,.35)'}`, borderRadius: 'var(--radiusL)', background: model._hasMeta ? 'var(--surface2)' : 'rgba(251,113,133,.05)' }}><div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '8px', minWidth: 0 }}><div style={{ minWidth: 0 }}><div title={model.model_id} style={{ fontFamily: 'var(--fontM)', fontSize: '13px', color: model._hasMeta ? 'var(--textH)' : 'var(--red)', fontWeight: 800, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{model.model_id}</div><div style={{ marginTop: '3px', color: 'var(--text2)', fontSize: '12px' }}>{model.name || (model._hasMeta ? '—' : '未配置元数据')}</div></div><Tag tone={statusInfo.tone}>{statusInfo.label}</Tag></div>{providerTags(model)}{routeLines(model)}<div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '10px 12px' }}><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>context</span><b style={{ display: 'block', color: 'var(--textH)', fontFamily: 'var(--fontM)', fontSize: '13px' }}>{formatCount(model.max_context_tokens)}</b></div><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>max_tokens</span><b style={{ display: 'block', color: 'var(--textH)', fontFamily: 'var(--fontM)', fontSize: '13px' }}>{formatCount(model.max_tokens)}</b></div><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>owned_by</span><b style={{ display: 'block', color: 'var(--textH)', fontSize: '13px' }}>{model.owned_by || '—'}</b></div><div><span style={{ fontSize: '10px', color: 'var(--text2)', fontWeight: 700, textTransform: 'uppercase', letterSpacing: '0.4px' }}>modalities</span><b style={{ display: 'block', color: 'var(--textH)', fontSize: '13px' }}>{model.multimodal.join('/') || [...model.input_modalities, ...model.output_modalities].join('/') || '—'}</b></div></div><CapabilityTags model={model} /><OtherParams model={model} /><div style={{ marginTop: 'auto', paddingTop: '12px', borderTop: '1px solid var(--border)' }}>{renderActions(model)}</div></div> })}</div> : <SimpleTable<UnifiedModel> rows={pageItems} emptyText="暂无匹配模型" columns={[{ key: 'model_id', label: '模型ID', width: '200px', render: (_value, row) => <span style={{ color: row._hasMeta ? 'var(--textH)' : 'var(--red)', fontFamily: 'var(--fontM)', fontWeight: 700 }}>{row.model_id}</span> }, { key: 'name', label: '名称', width: '150px', render: (_value, row) => <span style={{ color: row.name ? 'var(--text)' : 'var(--text2)' }}>{row.name || (row._hasMeta ? '—' : '未配置')}</span> }, { key: '_providers', label: '渠道 / Route', width: '240px', render: (_value, row) => <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>{providerTags(row)}{routeLines(row)}</div> }, { key: 'max_context_tokens', label: 'Context', width: '110px', render: (_value, row) => <span style={{ fontFamily: 'var(--fontM)', fontVariantNumeric: 'tabular-nums' }}>{formatCount(row.max_context_tokens)}</span> }, { key: 'max_tokens', label: 'Output', width: '100px', render: (_value, row) => <span style={{ fontFamily: 'var(--fontM)', fontVariantNumeric: 'tabular-nums' }}>{formatCount(row.max_tokens)}</span> }, { key: 'multimodal', label: '模态/能力', width: '180px', render: (_value, row) => <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}><span style={{ color: 'var(--text2)', fontSize: '11px' }}>{row.multimodal.join('/') || '—'}</span><CapabilityTags model={row} /></div> }, { key: '_available', label: '状态', width: '80px', render: (_value, row) => { const statusInfo = getStatusLabel(row); return <Tag tone={statusInfo.tone}>{statusInfo.label}</Tag> } }, { key: 'other_params', label: '其他参数', width: '220px', render: (_value, row) => <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}><OtherParams model={row} /></div> }, { key: '_routes', label: '操作', width: '280px', render: (_value, row) => renderActions(row) }]} />}
            </div>
            <div style={{ display: 'flex', justifyContent: 'center', marginTop: 16 }}><Pagination size="small" current={currentPage} total={filtered.length} pageSize={pageSize} showSizeChanger={false} onChange={setPage} showTotal={(total) => `共 ${total} 个`} /></div>
          </SectionCard>
        </div>
      </div>
      {renderModal()}
      <UnifiedProviderModal
        open={editingProvider !== null}
        provider={editingProvider}
        initialTab="basic"
        onClose={() => setEditingProvider(null)}
        onRefresh={loadData}
        onDelete={async (id) => { await deleteProvider(id); await loadData() }}
      />
    </AdminPage>
  )
}
