import { useState, useEffect, useCallback, type CSSProperties } from 'react'
import {
  Alert,
  Button,
  Checkbox,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Tag,
  Tooltip,
  message,
} from 'antd'
import {
  ArrowUpOutlined,
  ArrowDownOutlined,
  VerticalAlignTopOutlined,
  DeleteOutlined,
  CopyOutlined,
  EditOutlined,
  CheckCircleOutlined,
  StopOutlined,
  ExclamationCircleOutlined,
} from '@ant-design/icons'
import { AdminPage, SectionCard, StatCard, StatGrid } from '../shared/AdminPage'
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

// ==================== Draft 类型 ====================

interface RouteEntryDraft extends Record<string, unknown> {
  provider: string
  accounts: string[]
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
  api_key_ids: number[]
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
  api_key_ids: number[]
  models: string[]
  provider_whitelist: string[]
  provider_blacklist: string[]
  backup_model_group: string
  response_model: string
}

type RouteModalState =
  | { mode: 'create'; draft: RouteDraft }
  | { mode: 'edit'; routeId: string; draft: RouteDraft }

type GroupModalState =
  | { mode: 'create'; draft: GroupDraft }
  | { mode: 'edit'; originalName: string; draft: GroupDraft }

// ==================== 常量 ====================

const STRATEGY_OPTIONS = [
  ['sequential', '顺序'],
  ['random_member', '渠道随机'],
  ['model_random', '模型随机'],
  ['random_all', '全部随机'],
  ['intelligent', '智能选择'],
  ['fast_intelligent', '智能快速选择'],
] as const

const STRATEGY_LABELS: Record<string, string> = Object.fromEntries(STRATEGY_OPTIONS) as Record<string, string>

const STRATEGY_DESCRIPTIONS: Record<string, string> = {
  sequential: '按优先级从高到低依次尝试，同一优先级内按权重比例分配',
  random_member: '随机选一个渠道，每个渠道被选概率相等',
  model_random: '按模型维度随机，同一模型下的渠道内部再做选择',
  random_all: '所有渠道完全随机，不考虑模型分组',
  intelligent: '根据渠道延迟、成功率等指标智能选择最优渠道',
  fast_intelligent: '与智能选择类似，但优先选择响应最快的渠道',
}

// ==================== 工具函数 ====================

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
      accounts: stringList(entry.accounts ?? entry.account ?? entry.username),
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
      api_key_ids: [],
      entries: [{ provider: '', accounts: [], weight: 1, priority: 0 }],
    }
  }

  return {
    id: textValue(raw.id) || undefined,
    model: textValue(raw.model),
    remark: textValue(raw.remark),
    enabled: boolValue(raw.enabled, true),
    selection_strategy: strategyOf(raw),
    use_all_api_keys: boolValue(raw.use_all_api_keys, true),
    api_key_ids: numberList(raw.api_key_ids),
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
      api_key_ids: [],
      models: [],
      provider_whitelist: [],
      provider_blacklist: [],
      backup_model_group: '',
      response_model: '',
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
    api_key_ids: numberList(raw.api_key_ids),
    models: stringList(raw.models),
    provider_whitelist: stringList(raw.provider_whitelist),
    provider_blacklist: stringList(raw.provider_blacklist),
    backup_model_group: textValue(raw.backup_model_group || raw.backup_group),
    response_model: textValue(raw.response_model),
  }
}

function routePayload(draft: RouteDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    enabled: draft.enabled,
    model: draft.model.trim(),
    remark: draft.remark.trim(),
    selection_strategy: draft.selection_strategy,
    use_all_api_keys: draft.use_all_api_keys,
    api_key_ids: draft.api_key_ids,
    entries: draft.entries
      .filter((entry) => entry.provider.trim())
      .map((entry) => ({
        provider: entry.provider.trim(),
        accounts: entry.accounts.map((a) => a.trim()).filter(Boolean),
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
    api_key_ids: draft.api_key_ids,
    models: draft.models.map((model) => model.trim()).filter(Boolean),
    provider_whitelist: draft.provider_whitelist.map((s) => s.trim()).filter(Boolean),
    provider_blacklist: draft.provider_blacklist.map((s) => s.trim()).filter(Boolean),
    backup_model_group: draft.backup_model_group.trim() || null,
    response_model: draft.response_model.trim(),
  }
}

function modelName(raw: Record<string, unknown>): string {
  return textValue(raw.model_id || raw.id || raw.name || raw.upstream_model_id)
}

function apiKeySummary(record: Record<string, unknown>): string {
  if (boolValue(record.use_all_api_keys, true)) return '所有 API Key'
  const ids = numberList(record.api_key_ids)
  return ids.length ? `ID: ${ids.join(', ')}` : '未选择 API Key'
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
    .map((entry) => `${entry.provider || '未选渠道'}${entry.accounts.length ? ` / ${entry.accounts.slice(0, 2).join(',')}${entry.accounts.length > 2 ? '…' : ''}` : ''}`)
    .join('；') + (entries.length > 3 ? ` 等 ${entries.length} 项` : '')
}

function statusBadge(enabled: boolean) {
  return <Tag color={enabled ? 'green' : 'red'}>{enabled ? '启用' : '禁用'}</Tag>
}

// ==================== 样式 ====================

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

const iconBtnStyle: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '4px',
  padding: '2px 8px',
  border: 'none',
  background: 'transparent',
  color: 'var(--text2)',
  cursor: 'pointer',
  fontSize: '12px',
  borderRadius: '4px',
  transition: 'color 0.2s, background 0.2s',
}

// ==================== 通用小组件 ====================

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return <Form.Item label={label} extra={hint} style={{ marginBottom: 0 }}>{children}</Form.Item>
}

function TextLine({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
      <span style={{ fontSize: '11px', fontWeight: 800, color: 'var(--text2)' }}>
        {label}
      </span>
      <span style={{ fontSize: '13px', color: 'var(--text)' }}>{value || '—'}</span>
    </div>
  )
}

function StrategySelect({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  return (
    <Space.Compact style={{ width: '100%' }}>
      <Select
        value={value}
        onChange={onChange}
        style={{ flex: 1 }}
        options={STRATEGY_OPTIONS.map(([value, label]) => ({ value, label }))}
      />
      <Tooltip title={STRATEGY_DESCRIPTIONS[value] || '未知策略'} placement="topRight">
        <Button icon={<ExclamationCircleOutlined />} style={{ borderLeft: 0 }} />
      </Tooltip>
    </Space.Compact>
  )
}

function CheckboxField({ label, checked, onChange }: { label: string; checked: boolean; onChange: (checked: boolean) => void }) {
  return <Checkbox checked={checked} onChange={(event) => onChange(event.target.checked)}>{label}</Checkbox>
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
    <Modal
      open
      title={title}
      onCancel={onClose}
      onOk={onSave}
      confirmLoading={saving}
      okText="保存当前项"
      cancelText="取消"
      width={980}
      styles={{ body: { maxHeight: '72vh', overflow: 'auto' } }}
      destroyOnHidden
    >
      <Space direction="vertical" size={18} style={{ width: '100%' }}>
        {error ? <Alert type="error" showIcon message={error} /> : null}
        {children}
      </Space>
    </Modal>
  )
}

function moveItem<T>(items: T[], index: number, targetIndex: number): T[] {
  if (targetIndex < 0 || targetIndex >= items.length) return items
  const next = [...items]
  const [item] = next.splice(index, 1)
  next.splice(targetIndex, 0, item)
  return next
}

// ==================== 主组件 ====================

export function ModelRouting() {
  const [data, setData] = useState<ModelRoutingResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [fallback, setFallback] = useState(false)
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
  const providerOptions = providers.map((p) => ({ value: p.name, label: p.remark || p.name }))

  // 渠道名→账号列表 的映射，用于账号多选
  const providerAccountsMap: Record<string, string[]> = {}
  for (const p of providers) {
    providerAccountsMap[p.name] = (p as ModelRouteProvider).accounts ?? []
  }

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

  const afterMutation = async (messageText: string) => {
    message.success(messageText)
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
      setModalError('至少需要一个渠道条目')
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
      await afterMutation(draft.enabled ? '自定义模型已禁用' : '自定义模型已启用')
    } finally {
      setSaving(false)
    }
  }

  const removeRoute = async (raw: Record<string, unknown>) => {
    const routeId = textValue(raw.id)
    if (!routeId || !window.confirm('确认删除这条专线？')) return
    await deleteModelRoute(routeId)
    await afterMutation('线路已删除')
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
          <TextLine label="渠道 / 账号" value={routeProviderSummary(raw)} />
          <TextLine label="选择策略" value={STRATEGY_LABELS[draft.selection_strategy] || draft.selection_strategy} />
        </div>
        <Space wrap size={4}>
          <button style={iconBtnStyle} onClick={() => openRoute(raw)}><EditOutlined /> 详情</button>
          <button style={iconBtnStyle} onClick={() => void toggleRoute(raw)} disabled={saving}>{draft.enabled ? <><StopOutlined /> 禁用</> : <><CheckCircleOutlined /> 启用</>}</button>
          <button style={{ ...iconBtnStyle, color: 'var(--red)' }} onClick={() => void removeRoute(raw)}><DeleteOutlined /> 删除</button>
        </Space>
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
            <div style={{ marginTop: '5px', fontSize: '12px', color: 'var(--text2)' }}>自定义模型 ID：{name}</div>
          </div>
          {statusBadge(draft.enabled)}
        </div>
        <div style={{ display: 'grid', gap: '12px', marginBottom: '16px' }}>
          <TextLine label="选择策略" value={STRATEGY_LABELS[draft.selection_strategy] || draft.selection_strategy} />
          <TextLine label="模型列表" value={modelSummary} />
          <TextLine label="渠道过滤" value={providerFilterSummary(raw)} />
          <TextLine label="API Key 范围" value={apiKeySummary(raw)} />
          <TextLine label="备用自定义模型" value={draft.backup_model_group || '无（主组全部不可用时直接报错）'} />
        </div>
        <Space wrap size={4}>
          <button style={iconBtnStyle} onClick={() => openGroup(name, raw)}><EditOutlined /> 详情</button>
          <button style={iconBtnStyle} onClick={() => void copyGroup(name, raw)}><CopyOutlined /> 复制</button>
          <button style={iconBtnStyle} onClick={() => void toggleGroup(name, raw)} disabled={saving}>{draft.enabled ? <><StopOutlined /> 禁用</> : <><CheckCircleOutlined /> 启用</>}</button>
          <button style={{ ...iconBtnStyle, color: 'var(--red)' }} onClick={() => void removeGroup(name)}><DeleteOutlined /> 删除</button>
        </Space>
      </article>
    )
  }

  // ==================== 专线详情弹框 ====================

  const renderRouteModal = () => {
    if (!routeModal) return null
    const draft = routeModal.draft
    return (
      <ModalShell title={routeModal.mode === 'create' ? '新增专线' : '专线详情'} error={modalError} saving={saving} onClose={() => setRouteModal(null)} onSave={() => void saveRoute()}>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
          <Field label="模型">
            <Select
              showSearch
              value={draft.model || undefined}
              onChange={(value) => setRouteDraft((current) => ({ ...current, model: value }))}
              placeholder="选择或输入模型 ID"
              options={modelOptions.map((m) => ({ value: m, label: m }))}
            />
          </Field>
          <Field label="备注">
            <Input value={draft.remark} onChange={(event) => setRouteDraft((current) => ({ ...current, remark: event.target.value }))} />
          </Field>
          <Field label="选择策略">
            <StrategySelect value={draft.selection_strategy} onChange={(value) => setRouteDraft((current) => ({ ...current, selection_strategy: value }))} />
          </Field>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '18px' }}>
          <CheckboxField label="启用" checked={draft.enabled} onChange={(checked) => setRouteDraft((current) => ({ ...current, enabled: checked }))} />
          <CheckboxField label="使用所有 API Key" checked={draft.use_all_api_keys} onChange={(checked) => setRouteDraft((current) => ({ ...current, use_all_api_keys: checked }))} />
        </div>
        {!draft.use_all_api_keys && (
          <Field label="指定 API Key">
            <Select
              mode="multiple"
              showSearch
              value={draft.api_key_ids.map((id) => String(id))}
              onChange={(values) => setRouteDraft((current) => ({ ...current, api_key_ids: values.map(Number).filter(Number.isFinite) }))}
              placeholder="搜索选择 API Key"
              optionFilterProp="label"
              options={apiKeys.map((key) => ({ value: String(key.id), label: `${key.name || `Key #${key.id}`}${key.disabled ? '（已禁用）' : ''}` }))}
              style={{ width: '100%' }}
            />
          </Field>
        )}
        <div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px' }}>
            <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '15px' }}>渠道条目</h3>
            <Button size="small" onClick={() => setRouteDraft((current) => ({ ...current, entries: [...current.entries, { provider: '', accounts: [], weight: 1, priority: 0 }] }))}>添加条目</Button>
          </div>
          <div style={{ maxHeight: '280px', overflowY: 'auto', border: '1px solid var(--border)', borderRadius: '6px', padding: '8px' }}>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
              {/* 表头 */}
              <div style={{ display: 'grid', gridTemplateColumns: 'minmax(120px, 1.2fr) minmax(120px, 1.5fr) 80px 80px 100px', gap: '8px', alignItems: 'center', padding: '0 4px', fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>
                <span>渠道</span>
                <span>账号</span>
                <span>权重</span>
                <span>优先级</span>
                <span>操作</span>
              </div>
              {draft.entries.map((entry, index) => (
                <div key={index} style={{ display: 'grid', gridTemplateColumns: 'minmax(120px, 1.2fr) minmax(120px, 1.5fr) 80px 80px 100px', gap: '8px', alignItems: 'center' }}>
                  <Select
                    value={entry.provider || undefined}
                    placeholder="选择渠道"
                    onChange={(value) => setRouteDraft((current) => ({
                      ...current,
                      entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, provider: value, accounts: [] } : item),
                    }))}
                    options={providerOptions}
                  />
                  <Select
                    mode="multiple"
                    showSearch
                    value={entry.accounts}
                    onChange={(values) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, accounts: values } : item) }))}
                    placeholder={entry.provider ? '选择账号' : '先选渠道'}
                    disabled={!entry.provider}
                    options={(providerAccountsMap[entry.provider] ?? []).map((a) => ({ value: a, label: a }))}
                    style={{ width: '100%' }}
                    maxTagCount={2}
                  />
                  <InputNumber style={{ width: '100%' }} value={entry.weight} onChange={(value) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, weight: Number(value || 0) } : item) }))} />
                  <InputNumber style={{ width: '100%' }} value={entry.priority} onChange={(value) => setRouteDraft((current) => ({ ...current, entries: current.entries.map((item, itemIndex) => itemIndex === index ? { ...item, priority: Number(value || 0) } : item) }))} />
                  <Space size={2}>
                    <Tooltip title="上移"><Button size="small" type="text" icon={<ArrowUpOutlined />} onClick={() => setRouteDraft((current) => ({ ...current, entries: moveItem(current.entries, index, index - 1) }))} /></Tooltip>
                    <Tooltip title="下移"><Button size="small" type="text" icon={<ArrowDownOutlined />} onClick={() => setRouteDraft((current) => ({ ...current, entries: moveItem(current.entries, index, index + 1) }))} /></Tooltip>
                    <Tooltip title="置顶"><Button size="small" type="text" icon={<VerticalAlignTopOutlined />} onClick={() => setRouteDraft((current) => ({ ...current, entries: moveItem(current.entries, index, 0) }))} /></Tooltip>
                    <Tooltip title="删除"><Button size="small" type="text" danger icon={<DeleteOutlined />} onClick={() => setRouteDraft((current) => ({ ...current, entries: current.entries.filter((_, itemIndex) => itemIndex !== index) }))} /></Tooltip>
                  </Space>
                </div>
              ))}
            </div>
          </div>
        </div>
      </ModalShell>
    )
  }

  // ==================== 自定义模型详情弹框 ====================

  const renderGroupModal = () => {
    if (!groupModal) return null
    const draft = groupModal.draft
    return (
      <ModalShell title={groupModal.mode === 'create' ? '新增自定义模型' : '自定义模型详情'} error={modalError} saving={saving} onClose={() => setGroupModal(null)} onSave={() => void saveGroup()}>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
          <Field label="自定义模型 ID">
            <Input value={draft.name} readOnly={groupModal.mode === 'edit'} onChange={(event) => setGroupDraft((current) => ({ ...current, name: event.target.value }))} />
          </Field>
          <Field label="备注">
            <Input value={draft.remark} onChange={(event) => setGroupDraft((current) => ({ ...current, remark: event.target.value }))} />
          </Field>
          <Field label="选择策略">
            <StrategySelect value={draft.selection_strategy} onChange={(value) => setGroupDraft((current) => ({ ...current, selection_strategy: value }))} />
          </Field>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '18px' }}>
          <CheckboxField label="启用" checked={draft.enabled} onChange={(checked) => setGroupDraft((current) => ({ ...current, enabled: checked }))} />
          <CheckboxField label="在管理端隐藏" checked={draft.hidden_in_admin} onChange={(checked) => setGroupDraft((current) => ({ ...current, hidden_in_admin: checked }))} />
          <CheckboxField label="额外缓存" checked={draft.extra_cache} onChange={(checked) => setGroupDraft((current) => ({ ...current, extra_cache: checked }))} />
          <CheckboxField label="使用所有 API Key" checked={draft.use_all_api_keys} onChange={(checked) => setGroupDraft((current) => ({ ...current, use_all_api_keys: checked }))} />
        </div>
        {!draft.use_all_api_keys && (
          <Field label="指定 API Key">
            <Select
              mode="multiple"
              showSearch
              value={draft.api_key_ids.map((id) => String(id))}
              onChange={(values) => setGroupDraft((current) => ({ ...current, api_key_ids: values.map(Number).filter(Number.isFinite) }))}
              placeholder="搜索选择 API Key"
              optionFilterProp="label"
              options={apiKeys.map((key) => ({ value: String(key.id), label: `${key.name || `Key #${key.id}`}${key.disabled ? '（已禁用）' : ''}` }))}
              style={{ width: '100%' }}
            />
          </Field>
        )}
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))', gap: '14px' }}>
          <Field label="渠道白名单">
            <Select
              mode="multiple"
              value={draft.provider_whitelist}
              onChange={(values) => setGroupDraft((current) => ({ ...current, provider_whitelist: values }))}
              placeholder="不限制（留空）"
              options={providerOptions}
              style={{ width: '100%' }}
            />
          </Field>
          <Field label="渠道黑名单">
            <Select
              mode="multiple"
              value={draft.provider_blacklist}
              onChange={(values) => setGroupDraft((current) => ({ ...current, provider_blacklist: values }))}
              placeholder="不限制（留空）"
              options={providerOptions}
              style={{ width: '100%' }}
            />
          </Field>
          <Field label="备用自定义模型">
            <Select
              showSearch
              allowClear
              value={draft.backup_model_group || undefined}
              onChange={(value) => setGroupDraft((current) => ({ ...current, backup_model_group: value ?? '' }))}
              placeholder="无（主组全部不可用时直接报错）"
              options={groupOptions.map((name) => ({ value: name, label: name }))}
              style={{ width: '100%' }}
            />
          </Field>
          <Field label="返回模型名">
            <Input value={draft.response_model} onChange={(event) => setGroupDraft((current) => ({ ...current, response_model: event.target.value }))} placeholder="留空 = 自定义模型名" />
          </Field>
        </div>
        <div>
          <Field label="选择模型">
            <Select
              mode="multiple"
              showSearch
              value={draft.models}
              onChange={(values) => setGroupDraft((current) => ({ ...current, models: values }))}
              placeholder="从列表选择或输入模型 ID"
              options={modelOptions.map((m) => ({ value: m, label: m }))}
              style={{ width: '100%' }}
            />
          </Field>
        </div>
      </ModalShell>
    )
  }

  // ==================== 页面渲染 ====================

  return (
    <>
      <AdminPage
        title="自定义模型/模型线路"
        description="以卡片管理自定义模型和专线；保存、启停、删除都只作用于当前项。"
        actions={
          <Space wrap>
            <Button type="primary" onClick={() => openRoute()} disabled={fallback}>新增专线</Button>
            <Button type="primary" onClick={() => openGroup()} disabled={fallback}>新增自定义模型</Button>
            <Button onClick={() => void loadData()} disabled={loading}>{loading ? '刷新中...' : '刷新'}</Button>
          </Space>
        }
      >
        {fallback && (
          <Alert type="info" showIcon message="模型路由接口暂不可用，当前展示降级数据" />
        )}

        <StatGrid columns={3}>
          <StatCard label="专线数" value={routes.length} tone="blue" />
          <StatCard label="自定义模型数" value={groupEntries.length} tone="default" />
          <StatCard label="启用的自定义模型" value={groupEntries.filter(({ group }) => boolValue(group.enabled, true)).length} tone="green" />
        </StatGrid>

        {loading && !data ? (
          <SectionCard title="加载中" description="正在获取模型路由数据...">
            <Empty description="正在加载模型路由数据..." />
          </SectionCard>
        ) : error && !data ? (
          <SectionCard title="加载失败" description="无法获取模型路由数据">
            <Alert type="error" showIcon message={error} action={<Button onClick={() => void loadData()}>重试</Button>} />
          </SectionCard>
        ) : !data ? (
          <SectionCard title="暂无数据">
            <Empty description="暂无模型路由数据" />
          </SectionCard>
        ) : (
          <>
            <SectionCard title="自定义模型" description="每个自定义模型独立编辑、复制、启停和删除" toolbar={<span style={{ fontSize: '12px', color: 'var(--text2)' }}>共 {groupEntries.length} 个</span>}>
              {groupEntries.length ? <div style={gridStyle}>{groupEntries.map(({ name, group }) => renderGroupCard(name, group))}</div> : <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无自定义模型，点击"新增自定义模型"创建。</div>}
            </SectionCard>

            <SectionCard title="专线" description="模型到渠道的显式路由映射；每张卡片单独保存" toolbar={<span style={{ fontSize: '12px', color: 'var(--text2)' }}>共 {routes.length} 条</span>}>
              {routes.length ? <div style={gridStyle}>{routes.map((route, index) => renderRouteCard(route, index))}</div> : <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无专线，点击"新增专线"创建。</div>}
            </SectionCard>
          </>
        )}
      </AdminPage>

      {renderRouteModal()}
      {renderGroupModal()}
    </>
  )
}
