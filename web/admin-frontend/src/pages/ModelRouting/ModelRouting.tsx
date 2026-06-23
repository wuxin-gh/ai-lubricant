import { useState, useEffect, useCallback, type CSSProperties } from 'react'
import { AdminPage, SectionCard, InfoList, StatCard, StatGrid } from '../shared/AdminPage'
import {
  createModelGroup,
  createModelRoute,
  deleteModelGroup,
  deleteModelRoute,
  getModelRoutingWithFallback,
  updateModelGroup,
  updateModelRoute,
} from '../../api/modelRouting'
import type { ModelRoutingResponse, ModelRouteProvider } from '../../types/admin'

interface RouteEntryDraft extends Record<string, unknown> {
  provider: string
  account: string
  weight: number
  priority: number
}

interface RouteDraft extends Record<string, unknown> {
  id?: string
  model: string
  remark: string
  enabled: boolean
  selection_strategy: string
  use_all_api_keys: boolean
  api_key_ids: string
  api_key_names: string
  entries: RouteEntryDraft[]
}

interface GroupDraft extends Record<string, unknown> {
  name: string
  remark: string
  enabled: boolean
  selection_strategy: string
  hidden_in_admin: boolean
  extra_cache: boolean
  use_all_api_keys: boolean
  api_key_ids: string
  api_key_names: string
  models: string[]
  provider_whitelist: string
  provider_blacklist: string
  backup_model_group: string
}

type RouteModalState =
  | { mode: 'create'; draft: RouteDraft }
  | { mode: 'edit'; routeId: string; draft: RouteDraft }

type GroupModalState =
  | { mode: 'create'; draft: GroupDraft }
  | { mode: 'edit'; originalName: string; draft: GroupDraft }

const STRATEGY_OPTIONS = [
  ['sequential', '顺序'],
  ['random_member', '渠道随机'],
  ['model_random', '模型随机'],
  ['random_all', '全部随机'],
  ['intelligent', '智能选择'],
  ['fast_intelligent', '智能快速选择'],
] as const

const STRATEGY_LABELS: Record<string, string> = Object.fromEntries(STRATEGY_OPTIONS) as Record<string, string>

function textValue(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function boolValue(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback
}

function numberValue(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : []
}

function numberList(value: unknown): number[] {
  return Array.isArray(value)
    ? value.map((item) => Number(item)).filter((item) => Number.isFinite(item))
    : []
}

function commaList(value: string): string[] {
  return value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function commaNumbers(value: string): number[] {
  return commaList(value)
    .map((item) => Number(item))
    .filter((item) => Number.isFinite(item))
}

function strategyOf(record: Record<string, unknown>): string {
  const strategy = textValue(record.selection_strategy || record.strategy)
  return strategy || 'sequential'
}

function rawEntries(route: Record<string, unknown>): RouteEntryDraft[] {
  const entries = Array.isArray(route.entries)
    ? route.entries
    : [
        {
          provider: route.provider,
          account: route.account ?? route.username,
          weight: route.weight,
          priority: route.priority,
        },
      ]

  return entries
    .filter((entry): entry is Record<string, unknown> => Boolean(entry) && typeof entry === 'object')
    .map((entry) => ({
      provider: textValue(entry.provider),
      account: textValue(entry.account ?? entry.username),
      weight: numberValue(entry.weight, 1),
      priority: numberValue(entry.priority, 0),
    }))
}

function routeDraftFromRaw(raw?: Record<string, unknown>): RouteDraft {
  if (!raw) {
    return {
      model: '',
      remark: '',
      enabled: true,
      selection_strategy: 'sequential',
      use_all_api_keys: true,
      api_key_ids: '',
      api_key_names: '',
      entries: [{ provider: '', account: '', weight: 1, priority: 0 }],
    }
  }

  return {
    id: textValue(raw.id) || undefined,
    model: textValue(raw.model),
    remark: textValue(raw.remark),
    enabled: boolValue(raw.enabled, true),
    selection_strategy: strategyOf(raw),
    use_all_api_keys: boolValue(raw.use_all_api_keys, true),
    api_key_ids: numberList(raw.api_key_ids).join(', '),
    api_key_names: stringList(raw.api_key_names).join(', '),
    entries: rawEntries(raw),
  }
}

function groupDraftFromRaw(name?: string, raw?: Record<string, unknown>): GroupDraft {
  if (!raw) {
    return {
      name: name ?? '',
      remark: '',
      enabled: true,
      selection_strategy: 'sequential',
      hidden_in_admin: false,
      extra_cache: false,
      use_all_api_keys: true,
      api_key_ids: '',
      api_key_names: '',
      models: [''],
      provider_whitelist: '',
      provider_blacklist: '',
      backup_model_group: '',
    }
  }

  return {
    name: textValue(raw.name) || name || '',
    remark: textValue(raw.remark),
    enabled: boolValue(raw.enabled, true),
    selection_strategy: strategyOf(raw),
    hidden_in_admin: boolValue(raw.hidden_in_admin, false),
    extra_cache: boolValue(raw.extra_cache, false),
    use_all_api_keys: boolValue(raw.use_all_api_keys, true),
    api_key_ids: numberList(raw.api_key_ids).join(', '),
    api_key_names: stringList(raw.api_key_names).join(', '),
    models: stringList(raw.models),
    provider_whitelist: stringList(raw.provider_whitelist).join(', '),
    provider_blacklist: stringList(raw.provider_blacklist).join(', '),
    backup_model_group: textValue(raw.backup_model_group || raw.backup_group),
  }
}

function routePayload(draft: RouteDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    enabled: draft.enabled,
    model: draft.model.trim(),
    remark: draft.remark.trim(),
    selection_strategy: draft.selection_strategy,
    use_all_api_keys: draft.use_all_api_keys,
    api_key_ids: commaNumbers(draft.api_key_ids),
    api_key_names: commaList(draft.api_key_names),
    entries: draft.entries
      .filter((entry) => entry.provider.trim())
      .map((entry) => ({
        provider: entry.provider.trim(),
        account: entry.account.trim(),
        weight: entry.weight,
        priority: entry.priority,
      })),
  }
  if (draft.id) payload.id = draft.id
  return payload
}

function groupPayload(draft: GroupDraft): Record<string, unknown> {
  return {
    name: draft.name.trim(),
    remark: draft.remark.trim(),
    enabled: draft.enabled,
    selection_strategy: draft.selection_strategy,
    hidden_in_admin: draft.hidden_in_admin,
    extra_cache: draft.extra_cache,
    use_all_api_keys: draft.use_all_api_keys,
    api_key_ids: commaNumbers(draft.api_key_ids),
    api_key_names: commaList(draft.api_key_names),
    models: draft.models.map((model) => model.trim()).filter(Boolean),
    provider_whitelist: commaList(draft.provider_whitelist),
    provider_blacklist: commaList(draft.provider_blacklist),
    backup_model_group: draft.backup_model_group.trim(),
  }
}

function modelName(raw: Record<string, unknown>): string {
  return textValue(raw.model_id || raw.id || raw.name || raw.upstream_model_id)
}

function apiKeySummary(record: Record<string, unknown>): string {
  if (boolValue(record.use_all_api_keys, true)) return '所有 API Key'
  const ids = numberList(record.api_key_ids)
  const names = stringList(record.api_key_names)
  const chunks = [
    ids.length ? `ID: ${ids.join(', ')}` : '',
    names.length ? `名称: ${names.join(', ')}` : '',
  ].filter(Boolean)
  return chunks.length ? chunks.join(' / ') : '未选择 API Key'
}

function providerFilterSummary(record: Record<string, unknown>): string {
  const whitelist = stringList(record.provider_whitelist)
  const blacklist = stringList(record.provider_blacklist)
  if (whitelist.length) return `白名单：${whitelist.join(', ')}`
  if (blacklist.length) return `黑名单：${blacklist.join(', ')}`
  return '不限制渠道'
}

function routeProviderSummary(route: Record<string, unknown>): string {
  const entries = rawEntries(route)
  if (!entries.length) return '暂无渠道条目'
  return entries
    .slice(0, 3)
    .map((entry) => `${entry.provider || '未选渠道'}${entry.account ? ` / ${entry.account}` : ''}`)
    .join('；') + (entries.length > 3 ? ` 等 ${entries.length} 项` : '')
}

function statusBadge(enabled: boolean) {
  return (
    <span
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        padding: '3px 9px',
        borderRadius: '999px',
        fontSize: '12px',
        fontWeight: 800,
        color: enabled ? 'var(--green)' : 'var(--red)',
        background: enabled ? 'rgba(34,197,94,0.12)' : 'rgba(251,113,133,0.12)',
        border: `1px solid ${enabled ? 'var(--green)' : 'var(--red)'}`,
      }}
    >
      {enabled ? '启用' : '禁用'}
    </span>
  )
}

const inputStyle: CSSProperties = {
  width: '100%',
  padding: '8px 10px',
  fontSize: '13px',
  fontWeight: 500,
  color: 'var(--text)',
  background: 'var(--bg2)',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  outline: 'none',
}

const selectStyle: CSSProperties = { ...inputStyle, cursor: 'pointer' }

const btnBase: CSSProperties = {
  padding: '8px 14px',
  fontSize: '13px',
  fontWeight: 700,
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  cursor: 'pointer',
  transition: 'all 0.12s',
}

const btnPrimary: CSSProperties = { ...btnBase, background: 'var(--blue)', color: 'var(--bg)', borderColor: 'var(--blue)' }
const btnSecondary: CSSProperties = { ...btnBase, background: 'var(--bg3)', color: 'var(--text)' }
const btnDanger: CSSProperties = { ...btnBase, background: 'transparent', color: 'var(--red)', borderColor: 'var(--red)' }
const btnTiny: CSSProperties = { ...btnSecondary, padding: '5px 9px', fontSize: '12px' }

const labelStyle: CSSProperties = {
  display: 'block',
  marginBottom: '5px',
  fontSize: '12px',
  fontWeight: 800,
  color: 'var(--text2)',
}

const gridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))',
  gap: '14px',
}

const cardStyle: CSSProperties = {
  position: 'relative',
  overflow: 'hidden',
  padding: '18px',
  background: 'linear-gradient(145deg, var(--surface2), var(--bg2))',
  border: '1px solid var(--border)',
  borderRadius: 'calc(var(--radius) + 4px)',
  boxShadow: 'var(--shadow)',
}

const modalBackdropStyle: CSSProperties = {
  position: 'fixed',
  inset: 0,
  zIndex: 1000,
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  padding: '24px',
  background: 'rgba(0, 0, 0, 0.56)',
}

const modalStyle: CSSProperties = {
  width: 'min(980px, 96vw)',
  maxHeight: '90vh',
  overflow: 'auto',
  background: 'var(--surface)',
  border: '1px solid var(--border)',
  borderRadius: 'calc(var(--radius) + 8px)',
  boxShadow: '0 24px 80px rgba(0,0,0,0.35)',
}

const toastStyle: CSSProperties = {
  position: 'fixed',
  bottom: '24px',
  right: '24px',
  padding: '12px 20px',
  fontSize: '14px',
  fontWeight: 700,
  color: 'var(--bg)',
  background: 'var(--green)',
  borderRadius: 'var(--radius)',
  boxShadow: 'var(--shadow)',
  zIndex: 9999,
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label>
      <span style={labelStyle}>{label}</span>
      {children}
    </label>
  )
}

function TextLine({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
      <span style={{ fontSize: '11px', fontWeight: 800, color: 'var(--text2)', textTransform: 'uppercase' }}>
        {label}
      </span>
      <span style={{ fontSize: '13px', color: 'var(--text)' }}>{value || '—'}</span>
    </div>
  )
}

function StrategySelect({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  return (
    <select value={value} onChange={(event) => onChange(event.target.value)} style={selectStyle}>
      {STRATEGY_OPTIONS.map(([strategy, label]) => (
        <option key={strategy} value={strategy}>
          {label}
        </option>
      ))}
    </select>
  )
}

function CheckboxField({ label, checked, onChange }: { label: string; checked: boolean; onChange: (checked: boolean) => void }) {
  return (
    <label style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '13px', fontWeight: 700 }}>
      <input type="checkbox" checked={checked} onChange={(event) => onChange(event.target.checked)} />
      {label}
    </label>
  )
}

function ModalShell({ title, error, saving, onClose, onSave, children }: {
  title: string
  error: string | null
  saving: boolean
  onClose: () => void
  onSave: () => void
  children: React.ReactNode
}) {
  return (
    <div style={modalBackdropStyle} onMouseDown={onClose}>
      <div style={modalStyle} onMouseDown={(event) => event.stopPropagation()}>
        <div style={{ padding: '20px 22px', borderBottom: '1px solid var(--border)' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', alignItems: 'center' }}>
            <h2 style={{ margin: 0, color: 'var(--textH)', fontSize: '20px' }}>{title}</h2>
            <button type="button" onClick={onClose} style={btnSecondary}>关闭</button>
          </div>
          {error && <div style={{ marginTop: '12px', color: 'var(--red)', fontSize: '13px', fontWeight: 700 }}>{error}</div>}
        </div>
        <div style={{ padding: '22px', display: 'flex', flexDirection: 'column', gap: '18px' }}>{children}</div>
        <div style={{ padding: '16px 22px', borderTop: '1px solid var(--border)', display: 'flex', justifyContent: 'flex-end', gap: '10px' }}>
          <button type="button" onClick={onClose} disabled={saving} style={btnSecondary}>取消</button>
          <button type="button" onClick={onSave} disabled={saving} style={{ ...btnPrimary, opacity: saving ? 0.65 : 1 }}>
            {saving ? '保存中...' : '保存当前项'}
          </button>
        </div>
      </div>
    </div>
  )
}

function moveItem<T>(items: T[], index: number, targetIndex: number): T[] {
  if (targetIndex < 0 || targetIndex >= items.length) return items
  const next = [...items]
  const [item] = next.splice(index, 1)
  next.splice(targetIndex, 0, item)
  return next
}

export function ModelRouting() {
  const [data, setData] = useState<ModelRoutingResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [fallback, setFallback] = useState(false)
  const [toast, setToast] = useState<string | null>(null)
  const [routeModal, setRouteModal] = useState<RouteModalState | null>(null)
  const [groupModal, setGroupModal] = useState<GroupModalState | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)

  const loadData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const result = await getModelRoutingWithFallback()
      setData(result)
      setFallback(result.model_routes.routes.length === 0 && Object.keys(result.model_groups.groups).length === 0)
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取模型路由配置失败')
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadData()
  }, [loadData])

  useEffect(() => {
    if (!toast) return
    const timer = window.setTimeout(() => setToast(null), 3000)
    return () => window.clearTimeout(timer)
  }, [toast])

  const routes = data?.model_routes.routes ?? []
  const groups = data?.model_groups.groups ?? {}
  const groupEntries = Object.entries(groups).map(([name, raw]) => ({
    name,
    group: raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {},
  }))
  const providers = data?.providers ?? []
  const apiKeys = data?.api_keys ?? []
  const modelOptions = data?.models.map(modelName).filter(Boolean) ?? []
  const groupOptions = groupEntries.map(({ name }) => name).filter(Boolean)

  const setRouteDraft = (updater: (draft: RouteDraft) => RouteDraft) => {
    setRouteModal((current) => (current ? { ...current, draft: updater(current.draft) } : current))
  }

  const setGroupDraft = (updater: (draft: GroupDraft) => GroupDraft) => {
    setGroupModal((current) => (current ? { ...current, draft: updater(current.draft) } : current))
  }

  const openRoute = (raw?: Record<string, unknown>) => {
    setModalError(null)
    const draft = routeDraftFromRaw(raw)
    if (draft.id) setRouteModal({ mode: 'edit', routeId: draft.id, draft })
    else setRouteModal({ mode: 'create', draft })
  }

  const openGroup = (name?: string, raw?: Record<string, unknown>) => {
    setModalError(null)
    const draft = groupDraftFromRaw(name, raw)
    if (name && raw) setGroupModal({ mode: 'edit', originalName: name, draft })
    else setGroupModal({ mode: 'create', draft })
  }

  const afterMutation = async (message: string) => {
    setToast(message)
    await loadData()
  }

  const saveRoute = async () => {
    if (!routeModal) return
    const payload = routePayload(routeModal.draft)
    if (!textValue(payload.model)) {
      setModalError('模型名称不能为空')
      return
    }
    const entries = Array.isArray(payload.entries) ? payload.entries : []
    if (!entries.length) {
      setModalError('至少需要一个 Provider 条目')
      return
    }
    setSaving(true)
    setModalError(null)
    try {
      if (routeModal.mode === 'create') await createModelRoute(payload)
      else await updateModelRoute(routeModal.routeId, payload)
      setRouteModal(null)
      await afterMutation('线路已保存')
    } catch (err) {
      setModalError(err instanceof Error ? err.message : '保存线路失败')
    } finally {
      setSaving(false)
    }
  }

  const saveGroup = async () => {
    if (!groupModal) return
    const payload = groupPayload(groupModal.draft)
    const name = textValue(payload.name)
    const models = Array.isArray(payload.models) ? payload.models : []
    if (!name) {
      setModalError('模型组名称不能为空')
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
      await afterMutation('模型组已保存')
    } catch (err) {
      setModalError(err instanceof Error ? err.message : '保存模型组失败')
    } finally {
      setSaving(false)
    }
  }

  const toggleRoute = async (raw: Record<string, unknown>) => {
    const draft = routeDraftFromRaw(raw)
    if (!draft.id) return
    setSaving(true)
    try {
      await updateModelRoute(draft.id, routePayload({ ...draft, enabled: !draft.enabled }))
      await afterMutation(draft.enabled ? '线路已禁用' : '线路已启用')
    } finally {
      setSaving(false)
    }
  }

  const toggleGroup = async (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    setSaving(true)
    try {
      await updateModelGroup(name, groupPayload({ ...draft, enabled: !draft.enabled }))
      await afterMutation(draft.enabled ? '模型组已禁用' : '模型组已启用')
    } finally {
      setSaving(false)
    }
  }

  const removeRoute = async (raw: Record<string, unknown>) => {
    const routeId = textValue(raw.id)
    if (!routeId || !window.confirm('确认删除这条模型线路？')) return
    await deleteModelRoute(routeId)
    await afterMutation('线路已删除')
  }

  const removeGroup = async (name: string) => {
    if (!window.confirm(`确认删除模型组 ${name}？`)) return
    await deleteModelGroup(name)
    await afterMutation('模型组已删除')
  }

  const copyGroup = async (name: string, raw: Record<string, unknown>) => {
    const newName = window.prompt('请输入新模型组名称', `${name}-copy`)
    const trimmed = newName?.trim() ?? ''
    if (!trimmed) {
      window.alert('模型组名称不能为空')
      return
    }
    if (Object.prototype.hasOwnProperty.call(groups, trimmed)) {
      window.alert('模型组名称已存在')
      return
    }
    const draft = { ...groupDraftFromRaw(name, raw), name: trimmed }
    await createModelGroup(groupPayload(draft))
    await afterMutation('模型组已复制')
  }

  const renderRouteCard = (raw: Record<string, unknown>, index: number) => {
    const draft = routeDraftFromRaw(raw)
    const title = draft.remark || draft.model || '未选择模型'
    return (
      <article key={draft.id || `${draft.model}-${index}`} style={cardStyle}>
        <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', marginBottom: '16px' }}>
          <div>
            <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '18px' }}>{title}</h3>
            <div style={{ marginTop: '5px', fontSize: '12px', color: 'var(--text2)' }}>模型 ID：{draft.model || '—'}</div>
          </div>
          {statusBadge(draft.enabled)}
        </div>
        <div style={{ display: 'grid', gap: '12px', marginBottom: '16px' }}>
          <TextLine label="API Key 范围" value={apiKeySummary(raw)} />
          <TextLine label="Provider / Account" value={routeProviderSummary(raw)} />
          <TextLine label="选择策略" value={STRATEGY_LABELS[draft.selection_strategy] || draft.selection_strategy} />
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px' }}>
          <button type="button" onClick={() => openRoute(raw)} style={btnTiny}>详情</button>
          <button type="button" onClick={() => void toggleRoute(raw)} disabled={saving} style={btnTiny}>{draft.enabled ? '禁用' : '启用'}</button>
          <button type="button" onClick={() => void removeRoute(raw)} style={btnDanger}>删除</button>
        </div>
      </article>
    )
  }

  const renderGroupCard = (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    const title = draft.remark || name
    const modelSummary = draft.models.length ? `${draft.models.slice(0, 4).join(', ')}${draft.models.length > 4 ? ` 等 ${draft.models.length} 个` : ''}` : '暂无模型'
    return (
      <article key={name} style={cardStyle}>
        <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', marginBottom: '16px' }}>
          <div>
            <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '18px' }}>{title}</h3>
            <div style={{ marginTop: '5px', fontSize: '12px', color: 'var(--text2)' }}>组名：{name}</div>
          </div>
          {statusBadge(draft.enabled)}
        </div>
        <div style={{ display: 'grid', gap: '12px', marginBottom: '16px' }}>
          <TextLine label="选择策略" value={STRATEGY_LABELS[draft.selection_strategy] || draft.selection_strategy} />
          <TextLine label="模型列表" value={modelSummary} />
          <TextLine label="渠道过滤" value={providerFilterSummary(raw)} />
          <TextLine label="API Key 范围" value={apiKeySummary(raw)} />
          <TextLine label="备用模型组" value={draft.backup_model_group || '无（主组全部不可用时直接报错）'} />
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px' }}>
          <button type="button" onClick={() => openGroup(name, raw)} style={btnTiny}>详情</button>
          <button type="button" onClick={() => void copyGroup(name, raw)} style={btnTiny}>复制</button>
          <button type="button" onClick={() => void toggleGroup(name, raw)} disabled={saving} style={btnTiny}>{draft.enabled ? '禁用' : '启用'}</button>
          <button type="button" onClick={() => void removeGroup(name)} style={btnDanger}>删除</button>
        </div>
      </article>
    )
  }

  const renderRouteModal = () => {
    if (!routeModal) return null
    const draft = routeModal.draft
    return (
      <ModalShell title={routeModal.mode === 'create' ? '新增线路' : '线路详情'} error={modalError} saving={saving} onClose={() => setRouteModal(null)} onSave={() => void saveRoute()}>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
          <Field label="model">
            <input list="route-model-options" value={draft.model} onChange={(event) => setRouteDraft((current) => ({ ...current, model: event.target.value }))} style={inputStyle} />
            <datalist id="route-model-options">{modelOptions.map((model) => <option key={model} value={model} />)}</datalist>
          </Field>
          <Field label="remark">
            <input value={draft.remark} onChange={(event) => setRouteDraft((current) => ({ ...current, remark: event.target.value }))} style={inputStyle} />
          </Field>
          <Field label="selection_strategy">
            <StrategySelect value={draft.selection_strategy} onChange={(value) => setRouteDraft((current) => ({ ...current, selection_strategy: value }))} />
          </Field>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '18px' }}>
          <CheckboxField label="enabled" checked={draft.enabled} onChange={(checked) => setRouteDraft((current) => ({ ...current, enabled: checked }))} />
          <CheckboxField label="use_all_api_keys" checked={draft.use_all_api_keys} onChange={(checked) => setRouteDraft((current) => ({ ...current, use_all_api_keys: checked }))} />
        </div>
        {!draft.use_all_api_keys && (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
            <Field label="selected API key IDs">
              <input value={draft.api_key_ids} onChange={(event) => setRouteDraft((current) => ({ ...current, api_key_ids: event.target.value }))} placeholder="1, 2, 3" style={inputStyle} />
            </Field>
            <Field label="selected API key names">
              <input value={draft.api_key_names} onChange={(event) => setRouteDraft((current) => ({ ...current, api_key_names: event.target.value }))} placeholder="default, team-a" style={inputStyle} />
            </Field>
          </div>
        )}
        {apiKeys.length > 0 && (
          <InfoList layout="horizontal" items={apiKeys.map((key) => ({ label: key.name || `Key #${key.id}`, value: key.label || (key.disabled ? '已禁用' : '可用'), tone: key.disabled ? 'red' : 'green' }))} />
        )}
        <div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px' }}>
            <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '15px' }}>entries</h3>
            <button type="button" onClick={() => setRouteDraft((current) => ({ ...current, entries: [...current.entries, { provider: '', account: '', weight: 1, priority: 0 }] }))} style={btnTiny}>添加条目</button>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
            {draft.entries.map((entry, index) => (
              <div key={index} style={{ display: 'grid', gridTemplateColumns: 'minmax(160px, 1.4fr) minmax(140px, 1fr) 90px 90px auto', gap: '8px', alignItems: 'center' }}>
                <select value={entry.provider} onChange={(event) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, provider: event.target.value } : item) }))} style={selectStyle}>
                  <option value="">选择渠道</option>
                  {providers.map((provider) => <option key={provider.name} value={provider.name}>{provider.remark || provider.name}</option>)}
                </select>
                <input value={entry.account} onChange={(event) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, account: event.target.value } : item) }))} placeholder="account" style={inputStyle} />
                <input type="number" value={entry.weight} onChange={(event) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, weight: Number(event.target.value) } : item) }))} style={inputStyle} />
                <input type="number" value={entry.priority} onChange={(event) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, priority: Number(event.target.value) } : item) }))} style={inputStyle} />
                <div style={{ display: 'flex', gap: '5px', flexWrap: 'wrap' }}>
                  <button type="button" onClick={() => setRouteDraft((current) => ({ ...current, entries: moveItem(current.entries, index, index - 1) }))} style={btnTiny}>上移</button>
                  <button type="button" onClick={() => setRouteDraft((current) => ({ ...current, entries: moveItem(current.entries, index, index + 1) }))} style={btnTiny}>下移</button>
                  <button type="button" onClick={() => setRouteDraft((current) => ({ ...current, entries: moveItem(current.entries, index, 0) }))} style={btnTiny}>置顶</button>
                  <button type="button" onClick={() => setRouteDraft((current) => ({ ...current, entries: current.entries.filter((_, itemIndex) => itemIndex !== index) }))} style={btnDanger}>删除</button>
                </div>
              </div>
            ))}
          </div>
        </div>
      </ModalShell>
    )
  }

  const renderGroupModal = () => {
    if (!groupModal) return null
    const draft = groupModal.draft
    return (
      <ModalShell title={groupModal.mode === 'create' ? '新增模型组' : '模型组详情'} error={modalError} saving={saving} onClose={() => setGroupModal(null)} onSave={() => void saveGroup()}>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
          <Field label="name">
            <input value={draft.name} readOnly={groupModal.mode === 'edit'} onChange={(event) => setGroupDraft((current) => ({ ...current, name: event.target.value }))} style={{ ...inputStyle, opacity: groupModal.mode === 'edit' ? 0.72 : 1 }} />
          </Field>
          <Field label="remark">
            <input value={draft.remark} onChange={(event) => setGroupDraft((current) => ({ ...current, remark: event.target.value }))} style={inputStyle} />
          </Field>
          <Field label="selection_strategy">
            <StrategySelect value={draft.selection_strategy} onChange={(value) => setGroupDraft((current) => ({ ...current, selection_strategy: value }))} />
          </Field>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '18px' }}>
          <CheckboxField label="enabled" checked={draft.enabled} onChange={(checked) => setGroupDraft((current) => ({ ...current, enabled: checked }))} />
          <CheckboxField label="hidden_in_admin" checked={draft.hidden_in_admin} onChange={(checked) => setGroupDraft((current) => ({ ...current, hidden_in_admin: checked }))} />
          <CheckboxField label="extra_cache" checked={draft.extra_cache} onChange={(checked) => setGroupDraft((current) => ({ ...current, extra_cache: checked }))} />
          <CheckboxField label="use_all_api_keys" checked={draft.use_all_api_keys} onChange={(checked) => setGroupDraft((current) => ({ ...current, use_all_api_keys: checked }))} />
        </div>
        {!draft.use_all_api_keys && (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
            <Field label="selected API key IDs">
              <input value={draft.api_key_ids} onChange={(event) => setGroupDraft((current) => ({ ...current, api_key_ids: event.target.value }))} placeholder="1, 2, 3" style={inputStyle} />
            </Field>
            <Field label="selected API key names">
              <input value={draft.api_key_names} onChange={(event) => setGroupDraft((current) => ({ ...current, api_key_names: event.target.value }))} placeholder="default, team-a" style={inputStyle} />
            </Field>
          </div>
        )}
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
          <Field label="provider_whitelist">
            <input value={draft.provider_whitelist} onChange={(event) => setGroupDraft((current) => ({ ...current, provider_whitelist: event.target.value }))} placeholder="provider-a, provider-b" style={inputStyle} />
          </Field>
          <Field label="provider_blacklist">
            <input value={draft.provider_blacklist} onChange={(event) => setGroupDraft((current) => ({ ...current, provider_blacklist: event.target.value }))} placeholder="provider-c" style={inputStyle} />
          </Field>
          <Field label="backup_model_group（备用主组）">
            <input
              list="group-backup-options"
              value={draft.backup_model_group}
              onChange={(event) => setGroupDraft((current) => ({ ...current, backup_model_group: event.target.value }))}
              placeholder="可不填；主组全部不可用时回退到此模型组"
              style={inputStyle}
            />
          </Field>
        </div>
        <div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px' }}>
            <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '15px' }}>models</h3>
            <button type="button" onClick={() => setGroupDraft((current) => ({ ...current, models: [...current.models, ''] }))} style={btnTiny}>添加模型</button>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
            {draft.models.map((model, index) => (
              <div key={index} style={{ display: 'grid', gridTemplateColumns: 'minmax(220px, 1fr) auto', gap: '8px', alignItems: 'center' }}>
                <input list="group-model-options" value={model} onChange={(event) => setGroupDraft((current) => ({ ...current, models: current.models.map((item, itemIndex) => itemIndex === index ? event.target.value : item) }))} style={inputStyle} />
                <div style={{ display: 'flex', gap: '5px', flexWrap: 'wrap' }}>
                  <button type="button" onClick={() => setGroupDraft((current) => ({ ...current, models: moveItem(current.models, index, index - 1) }))} style={btnTiny}>上移</button>
                  <button type="button" onClick={() => setGroupDraft((current) => ({ ...current, models: moveItem(current.models, index, index + 1) }))} style={btnTiny}>下移</button>
                  <button type="button" onClick={() => setGroupDraft((current) => ({ ...current, models: moveItem(current.models, index, 0) }))} style={btnTiny}>置顶</button>
                  <button type="button" onClick={() => setGroupDraft((current) => ({ ...current, models: current.models.filter((_, itemIndex) => itemIndex !== index) }))} style={btnDanger}>删除</button>
                </div>
              </div>
            ))}
            <datalist id="group-model-options">{modelOptions.map((model) => <option key={model} value={model} />)}</datalist>
            <datalist id="group-backup-options">{groupOptions.map((group) => <option key={group} value={group} />)}</datalist>
          </div>
        </div>
      </ModalShell>
    )
  }

  return (
    <>
      <AdminPage
        title="模型路由"
        description="以卡片管理每条线路和每个模型组；保存、启停、删除都只作用于当前项。"
        actions={
          <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}>
            <button type="button" onClick={() => openRoute()} disabled={fallback} style={{ ...btnPrimary, opacity: fallback ? 0.6 : 1 }}>新增线路</button>
            <button type="button" onClick={() => openGroup()} disabled={fallback} style={{ ...btnPrimary, opacity: fallback ? 0.6 : 1 }}>新增模型组</button>
            <button type="button" onClick={() => void loadData()} disabled={loading} style={btnSecondary}>{loading ? '刷新中...' : '刷新'}</button>
          </div>
        }
      >
        {fallback && (
          <div style={{ padding: '12px 16px', background: 'var(--tint)', border: '1px solid var(--blue)', borderRadius: 'var(--radius)', fontSize: '13px', color: 'var(--blue)' }}>
            模型路由接口暂不可用，当前展示渠道-模型映射数据（降级模式）
          </div>
        )}

        <StatGrid columns={4}>
          <StatCard label="路由规则数" value={routes.length} tone="blue" />
          <StatCard label="模型组数" value={groupEntries.length} tone="default" />
          <StatCard label="启用模型组" value={groupEntries.filter(({ group }) => boolValue(group.enabled, true)).length} tone="green" />
          <StatCard label="可用渠道数" value={providers.length} tone="yellow" />
        </StatGrid>

        {loading && !data ? (
          <SectionCard title="加载中" description="正在获取模型路由数据...">
            <div style={{ padding: '24px 0', color: 'var(--text2)' }}>正在加载模型路由数据...</div>
          </SectionCard>
        ) : error && !data ? (
          <SectionCard title="加载失败" description="无法获取模型路由数据">
            <div style={{ padding: '24px 0', color: 'var(--red)' }}>
              <div style={{ marginBottom: '12px' }}>{error}</div>
              <button type="button" onClick={() => void loadData()} style={btnSecondary}>重试</button>
            </div>
          </SectionCard>
        ) : !data ? (
          <SectionCard title="暂无数据">
            <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无模型路由数据</div>
          </SectionCard>
        ) : (
          <>
            <SectionCard title="模型组" description="每个模型组独立编辑、复制、启停和删除" toolbar={<span style={{ fontSize: '12px', color: 'var(--text2)' }}>共 {groupEntries.length} 个组</span>}>
              {groupEntries.length ? <div style={gridStyle}>{groupEntries.map(({ name, group }) => renderGroupCard(name, group))}</div> : <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无模型组，点击“新增模型组”创建。</div>}
            </SectionCard>

            <SectionCard title="路由规则" description="模型到渠道的显式路由映射；每张卡片单独保存" toolbar={<span style={{ fontSize: '12px', color: 'var(--text2)' }}>共 {routes.length} 条规则</span>}>
              {routes.length ? <div style={gridStyle}>{routes.map((route, index) => renderRouteCard(route, index))}</div> : <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无路由规则，点击“新增线路”创建。</div>}
            </SectionCard>

            <SectionCard title="渠道-模型映射" description="各渠道支持的模型列表" toolbar={<span style={{ fontSize: '12px', color: 'var(--text2)' }}>共 {providers.length} 个渠道</span>}>
              {providers.length ? (
                <div style={gridStyle}>
                  {providers.map((provider: ModelRouteProvider) => (
                    <article key={provider.name} style={cardStyle}>
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', marginBottom: '12px' }}>
                        <div>
                          <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '16px' }}>{provider.remark || provider.name}</h3>
                          <div style={{ marginTop: '4px', fontSize: '12px', color: 'var(--text2)' }}>{provider.name}</div>
                        </div>
                        {statusBadge(provider.enabled)}
                      </div>
                      <TextLine label="账号数" value={String(provider.accounts.length)} />
                      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px', marginTop: '12px' }}>
                        {provider.models.length ? provider.models.map((model) => <span key={model} style={{ padding: '2px 8px', fontSize: '12px', background: 'var(--surface2)', border: '1px solid var(--border)', borderRadius: '999px' }}>{model}</span>) : <span style={{ color: 'var(--text2)' }}>暂无模型</span>}
                      </div>
                    </article>
                  ))}
                </div>
              ) : <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无渠道数据</div>}
            </SectionCard>
          </>
        )}
      </AdminPage>

      {renderRouteModal()}
      {renderGroupModal()}
      {toast && <div style={toastStyle}>{toast}</div>}
    </>
  )
}
