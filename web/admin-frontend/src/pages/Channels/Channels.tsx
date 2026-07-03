import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import {
  addProviderAccount,
  batchSetProviderAccountSwitch,
  checkProviderAccounts,
  clearAllProviderCooldowns,
  clearProviderAccountCooldown,
  createCustomProvider,
  deleteProvider,
  deleteProviderAccount,
  deleteProviderModel,
  detectCustomProvider,
  detectModel,
  getAccountDailyUsage,
  getBuiltinProviders,
  getProviderAccounts,
  getProviderAccountSchema,
  getProviderAccountStatus,
  getProviderDetail,
  getProviderLimitPolicy,
  getProviderModels,
  getProviderRawConfig,
  getProviderUpstreamModels,
  getProviderAccountAuthStatus,
  cancelProviderAccountAuth,
  getProviders,
  initProviderAccount,
  previewCustomProviderModels,
  refreshProviderAccountAuth,
  refreshProviderModels,
  replaceProviderModels,
  runProviderHealthCheck,
  startProviderAccountAuth,
  testProviderAccounts,
  updateProviderAccount,
  updateProviderAccountSwitch,
  updateProviderClearConversation,
  updateProviderCustomConfig,
  updateProviderEnabled,
  updateProviderLimitPolicy,
} from '../../api/providers'
import { getProxies } from '../../api/proxyPool'
import type { ProxyEntry } from '../../api/proxyPool'
import { getDashboardStats } from '../../api/dashboard'
import type {
  AccountDailyUsageResponse,
  AccountSchemaField,
  BuiltinProviderInfo,
  DashboardStats,
  DetectModelResult,
  ProviderAccount,
  ProviderAccountPayload,
  ProviderAccountStatus,
  ProviderAccountSchema,
  ProviderBaseConfig,
  ProviderLimitFreezeRule,
  ProviderLimitPolicy,
  ProviderModelEntry,
  ProviderSummary,
  ProviderUpstreamModelItem,
} from '../../types/admin'
import {
  AdminPage,
  SectionCard,
} from '../shared/AdminPage'
import { UsageChart } from '../shared/UsageCharts'
import {
  type ChartType,
  type Grain,
  type RangeFilters,
  datetimeToUnix,
  toDateTimeLocal,
} from '../shared/chartUtils'

function formatTime(ts: number | string | undefined | null): string {
  if (ts === null || ts === undefined) return '—'
  if (typeof ts === 'string') {
    if (!ts.trim()) return '—'
    const date = new Date(ts)
    if (Number.isNaN(date.getTime())) return '—'
    return date.toLocaleString('zh-CN', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    })
  }
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return '—'
  const value = ts > 1_000_000_000_000 ? ts : ts * 1000
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '—'
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function getProviderUpdatedAt(provider: ProviderSummary): number | string | undefined {
  const timestamp = provider.updated_at_ts
  if (typeof timestamp === 'number' && Number.isFinite(timestamp) && timestamp > 0) return timestamp
  const updatedAt = provider.updated_at
  if (typeof updatedAt === 'string' && updatedAt.trim()) return updatedAt
  if (typeof updatedAt === 'number' && Number.isFinite(updatedAt) && updatedAt > 0) return updatedAt
  return undefined
}

function formatNumber(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '0'
  return value.toLocaleString('zh-CN')
}

function getProviderModelsCount(provider: ProviderSummary): number {
  return Array.isArray(provider.models) ? provider.models.length : 0
}

// 内置渠道账号编辑模式分类
type ChannelAuthMode = 'custom' | 'cloudflare' | 'device_auth' | 'password_login' | 'api_key' | 'manual_values'

function getChannelAuthMode(providerId: string, builtinType?: string | null): ChannelAuthMode {
  const type = builtinType || providerId
  if (!type) return 'custom'
  if (type === 'cloudflare') return 'cloudflare'
  if (['copilot', 'codex', 'atomcode', 'codebuddy'].includes(type)) return 'device_auth'
  if (['qwen', 'eaichat', 'xiaomi', 'kimi-ai'].includes(type)) return 'password_login'
  if (['qoder', 'tabbit', 'jiekou', 'zenmux', 'puter', 'gemini', 'hhhl'].includes(type)) return 'api_key'
  if (type === 'edgeone-ai' || type === 'mimocode-free') return 'manual_values'
  if (builtinType === 'custom') return 'custom'
  return 'api_key'
}

// 各渠道对应的官网/登录页面地址
const PROVIDER_WEBSITE_URLS: Record<string, string> = {
  qwen: 'https://chat.qwen.ai',
  eaichat: 'https://eaichat.ctyun.cn',
  xiaomi: 'https://aistudio.xiaomimimo.com',
  'kimi-ai': 'https://kimi-ai.chat',
  copilot: 'https://github.com/login',
  codex: 'https://auth.openai.com',
  atomcode: 'https://platform.atomgit.com',
  codebuddy: 'https://www.codebuddy.cn',
  jiekou: 'https://jiekou.ai',
  zenmux: 'https://zenmux.ai',
  puter: 'https://puter.chat',
  gemini: 'https://gemini.google.com',
  qoder: 'https://qoder.ai',
  tabbit: 'https://tabbit-ai.com',
  mimocode: 'https://api.xiaomimimo.com',
  'mimocode-free': 'https://api.xiaomimimo.com',
  hhhl: 'https://hhhl.com',
  'edgeone-ai': 'https://edgeone.dev',
}

// 各渠道的账号编辑文档说明
const PROVIDER_DOC_GUIDE: Record<string, string> = {
  cloudflare: '请先在 Cloudflare Dashboard 创建包含 Workers AI 权限的 API Token，并获取 Account ID。',
}

function formatProviderType(provider: ProviderSummary): string {
  const parts = [provider.type === 'custom' ? '自定义' : '内置']
  if (provider.protocol) parts.push(provider.protocol)
  return parts.join(' / ')
}

type ProviderStatus = 'ok' | 'requesting' | 'cooldown' | 'error' | 'disabled'
type ProviderViewFilter = 'all' | 'custom' | 'builtin' | 'openai' | 'qwen' | 'hhhl' | 'cloudflare' | 'gemini' | 'other'
type ProviderTab = 'overview' | 'basic' | 'config' | 'models' | 'limits' | 'accounts' | 'stats'

function getProviderStatus(provider: ProviderSummary): ProviderStatus {
  if (!provider.enabled) return 'disabled'
  if ((provider.requesting_account_count || 0) > 0) return 'requesting'
  if ((provider.enabled_account_count || 0) > 0 && (provider.auth_account_count || 0) === 0)
    return 'error'
  if ((provider.cooldown_account_count || 0) > 0) return 'cooldown'
  return 'ok'
}

function getStatusLabel(status: ProviderStatus): string {
  const map: Record<ProviderStatus, string> = {
    ok: '正常',
    requesting: '正在请求',
    cooldown: '冻结',
    error: '异常',
    disabled: '禁用',
  }
  return map[status]
}

function getStatusColor(status: ProviderStatus): string {
  const map: Record<ProviderStatus, string> = {
    ok: 'var(--green)',
    requesting: 'var(--yellow)',
    cooldown: 'var(--yellow)',
    error: 'var(--red)',
    disabled: 'var(--text2)',
  }
  return map[status]
}

function getModelDisplayName(model: string | ProviderModelEntry): string {
  if (typeof model === 'string') return model
  return model.model_id || model.upstream_model_id || model.name || model.id || 'unknown'
}
void getModelDisplayName // 兼容旧类型推断占位；保留供未来使用

function safeString(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  return String(value)
}

function displayString(value: unknown): string {
  const text = safeString(value)
  return text.trim() ? text : '—'
}

function safeBoolean(value: unknown): boolean {
  return value === true
}

function safeNumber(value: unknown, fallback = 0): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  const num = Number(value)
  return Number.isFinite(num) ? num : fallback
}

function parseJsonObject(text: string, fallback: Record<string, unknown> = {}): Record<string, unknown> {
  if (!text.trim()) return fallback
  try {
    const parsed: unknown = JSON.parse(text)
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : fallback
  } catch {
    return fallback
  }
}

function stringifyJson(value: unknown): string {
  return JSON.stringify(value ?? {}, null, 2)
}

// 冻结规则简写：用于折叠态展示
const FREEZE_MODE_LABEL: Record<string, string> = {
  fixed_duration: '固定时长冻结',
  account_daily: '账号当日不可用',
  account_model_daily: '账号-模型当日不可用',
  account_permanent: '账号永久冻结',
  account_model_fixed: '账号-模型固定时长冻结',
  account_model_weekly: '账号-模型本周内不可用',
  account_model_monthly: '账号-模型本月内不可用',
}

// 需要 freeze_seconds 的冻结方式
const FREEZE_MODES_WITH_SECONDS = ['fixed_duration', 'account_model_fixed']

function freezeRuleSummary(rule: ProviderLimitFreezeRule): string {
  const modeText = FREEZE_MODE_LABEL[rule.freeze_mode] || rule.freeze_mode
  const durationText = FREEZE_MODES_WITH_SECONDS.includes(rule.freeze_mode)
    ? `${rule.freeze_seconds}秒`
    : modeText
  const condMap: Record<string, string> = { status_code: '状态码', headers: '响应头', exception: '异常', error_type: '错误类型' }
  const condText = condMap[rule.condition] || rule.condition
  if (rule.condition === 'status_code') {
    return `${condText}${rule.value || ''}的冻结${durationText}`
  }
  if (rule.condition === 'headers') {
    return `${condText}${rule.key ? `「${rule.key}」` : ''}${rule.operator === 'exists' ? '存在' : `${rule.operator}${rule.value || ''}`}的冻结${durationText}`
  }
  if (rule.condition === 'error_type') {
    return `${condText}${rule.operator === 'exists' ? '存在' : `${rule.operator}${rule.value || ''}`}的冻结${durationText}`
  }
  return `${condText}触发的冻结${durationText}`
}

// 账号状态聚合：返回 {label, color}
type AccountBadge = { label: string; color: string }
function getAccountBadge(a: ProviderAccount): AccountBadge {
  if (a.cooldown) return { label: '已冻结', color: 'var(--yellow)' }
  if (a.switch === false) return { label: '已禁用', color: 'var(--text2)' }
  if (a.auth === true) return { label: '已认证', color: 'var(--green)' }
  if (a.auth === false) return { label: '未认证', color: 'var(--red)' }
  return { label: '待检查', color: 'var(--text2)' }
}

function modelCooldownSummary(status: ProviderAccountStatus): string {
  const models = status.model_cooldowns.map((item) => safeString(item.model)).filter(Boolean)
  if (models.length === 0) return ''
  const visible = models.slice(0, 3).join('、')
  return models.length > 3 ? `模型冻结：${visible} 等 ${models.length} 个` : `模型冻结：${visible}`
}

function mergeAccountStatuses(accounts: ProviderAccount[], statuses: ProviderAccountStatus[]): ProviderAccount[] {
  const statusMap = new Map(statuses.map((status) => [status.username, status]))
  return accounts.map((account) => {
    const status = statusMap.get(account.username)
    if (!status) {
      return {
        ...account,
        cooldown: false,
        cooldown_reason: '',
        cooldown_remaining: 0,
        cooldown_until: 0,
        cooldown_scope: 'none',
        model_cooldowns: [],
      }
    }
    const modelReason = modelCooldownSummary(status)
    return {
      ...account,
      cooldown: true,
      cooldown_reason: status.cooldown_reason || modelReason,
      cooldown_remaining: status.cooldown_remaining,
      cooldown_until: status.cooldown_until,
      cooldown_scope: status.cooldown_scope,
      model_cooldowns: status.model_cooldowns,
    }
  })
}

function shortenReason(reason: string, max = 14): string {
  const text = safeString(reason).trim()
  if (!text) return '—'
  return text.length > max ? `${text.slice(0, max)}…` : text
}

function buildModelRow(model?: ProviderModelEntry): ProviderModelEntry {
  return {
    upstream_model_id: safeString(model?.upstream_model_id || model?.id || model?.name),
    model_id: safeString(model?.model_id || model?.upstream_model_id || model?.id || model?.name),
    name: model?.name,
    max_tokens: model?.max_tokens ?? null,
    account_tpm: model?.account_tpm ?? model?.tpm_per_account ?? null,
    thinking_mode: model?.thinking_mode ?? '',
    thinking_max_tokens: model?.thinking_max_tokens ?? model?.max_thinking_tokens ?? null,
    extra_config: parseJsonObject(stringifyJson(model?.extra_config ?? {}), {}),
  }
}

function buildUpstreamModelRow(model: ProviderUpstreamModelItem | ProviderModelEntry | string): ProviderModelEntry {
  if (typeof model === 'string') {
    return { ...buildModelRow({ upstream_model_id: model, model_id: model }), _selection_key: model }
  }
  const item = model as ProviderModelEntry & ProviderUpstreamModelItem
  const upstream = safeString(item.upstream_model_id || item.id || item.name || item.model_id).trim()
  const modelId = safeString(item.current_model_id || item.model_id || upstream).trim() || upstream
  return {
    ...buildModelRow({ ...item, upstream_model_id: upstream, model_id: modelId }),
    _selection_key: upstream,
    tracked: item.tracked,
    current_model_id: item.current_model_id,
  }
}

function modelDraftKey(row: ProviderModelEntry, index = 0): string {
  return safeString(row._selection_key || row.upstream_model_id || row.model_id || row.id || row.name || `row-${index}`)
}

function modelMatchesSearch(row: ProviderModelEntry, search: string): boolean {
  const keyword = search.trim().toLowerCase()
  if (!keyword) return true
  return [row.upstream_model_id, row.model_id, row.id, row.name]
    .some((value) => safeString(value).toLowerCase().includes(keyword))
}

function compactProviderModelRow(row: ProviderModelEntry): ProviderModelEntry {
  return {
    upstream_model_id: safeString(row.upstream_model_id).trim(),
    model_id: safeString(row.model_id).trim() || safeString(row.upstream_model_id).trim(),
    max_tokens: row.max_tokens === null || row.max_tokens === undefined ? null : safeNumber(row.max_tokens),
    account_tpm: row.account_tpm === null || row.account_tpm === undefined ? null : safeNumber(row.account_tpm),
    thinking_mode: safeString(row.thinking_mode).trim() || null,
    thinking_max_tokens: row.thinking_max_tokens === null || row.thinking_max_tokens === undefined ? null : safeNumber(row.thinking_max_tokens),
    extra_config: parseJsonObject(stringifyJson(row.extra_config ?? {}), {}),
  }
}

function defaultLimitPolicy(providerName: string): ProviderLimitPolicy {
  return {
    provider_name: providerName,
    name: 'default',
    enabled: true,
    account_rpm: 0,
    account_tpm: 0,
    model_tpm: 0,
    account_concurrent: 0,
    cooldown_policy: { '429': '60', error: '60' },
    freeze_policy: {
      enabled: true,
      rules: [
        {
          condition: 'status_code',
          key: '',
          operator: '==',
          value: '429',
          freeze_mode: 'fixed_duration',
          freeze_seconds: 60,
        },
      ],
    },
    extra: {},
  }
}

const btnBase: React.CSSProperties = {
  padding: '7px 14px',
  fontSize: '13px',
  fontWeight: '600',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  cursor: 'pointer',
  transition: 'all 0.12s',
  whiteSpace: 'nowrap',
  background: 'var(--bg3)',
  color: 'var(--text)',
}

const btnPrimary: React.CSSProperties = {
  ...btnBase,
  background: 'var(--blue)',
  color: '#fff',
  border: '1px solid var(--blue)',
}

const btnGhost: React.CSSProperties = {
  ...btnBase,
  background: 'transparent',
  color: 'var(--text)',
}

const btnDanger: React.CSSProperties = {
  ...btnBase,
  background: 'transparent',
  color: 'var(--red)',
  borderColor: 'var(--red)',
}

const inputStyle: React.CSSProperties = {
  width: '100%',
  padding: '9px 13px',
  fontSize: '14px',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  background: 'var(--bg2)',
  color: 'var(--text)',
  outline: 'none',
  transition: 'border-color 0.12s',
  boxSizing: 'border-box',
  fontFamily: 'var(--font)',
}

const textareaStyle: React.CSSProperties = {
  ...inputStyle,
  minHeight: '120px',
  resize: 'vertical',
  fontFamily: 'var(--fontM)',
}

const selectStyle: React.CSSProperties = {
  ...inputStyle,
  cursor: 'pointer',
}

const labelStyle: React.CSSProperties = {
  display: 'block',
  marginBottom: '6px',
  fontSize: '14px',
  fontWeight: '600',
  color: 'var(--text2)',
}

const tagBase: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  padding: '2px 8px',
  fontSize: '12px',
  fontWeight: '600',
  borderRadius: '999px',
  border: '1px solid var(--border)',
  color: 'var(--text)',
  background: 'var(--bg3)',
}

const panelStyle: React.CSSProperties = {
  background: 'var(--bg2)',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  padding: '14px',
}

const grid2Style: React.CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
  gap: '12px',
}

type ModelTableEntry = { row: ProviderModelEntry; index: number }

const THINKING_MODE_OPTIONS = [
  { value: '', label: '不启用' },
  { value: 'low', label: 'Low' },
  { value: 'medium', label: 'Medium' },
  { value: 'high', label: 'High' },
  { value: 'auto', label: 'Auto' },
]

function ModelEditorModal({
  open,
  row,
  isNew,
  onClose,
  onSave,
}: {
  open: boolean
  row: ProviderModelEntry | null
  isNew: boolean
  onClose: () => void
  onSave: (row: ProviderModelEntry) => void
}) {
  const [draft, setDraft] = useState<ProviderModelEntry>(row ?? buildModelRow())

  // 每次打开时重置草稿（依赖 row 和 open）
  useEffect(() => {
    if (open && row) setDraft({ ...row })
    else if (open && isNew) setDraft(buildModelRow())
  }, [open, row, isNew])

  const update = (patch: Partial<ProviderModelEntry>) => setDraft((prev) => ({ ...prev, ...patch }))

  if (!open) return null

  const disabled = !safeString(draft.upstream_model_id).trim()
  const modalLabel = isNew ? '新增渠道模型' : `编辑模型 · ${safeString(draft.upstream_model_id) || '(空)'}`

  return (
    <Modal open title={modalLabel} onClose={onClose} maxWidth={560}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        <div style={grid2Style}>
          <div>
            <label style={labelStyle}>上游模型 ID *</label>
            <input value={safeString(draft.upstream_model_id)} onChange={(e) => update({ upstream_model_id: e.target.value })} placeholder="gpt-4o / claude-3-opus" style={inputStyle} />
          </div>
          <div>
            <label style={labelStyle}>模型 ID（对外名称）</label>
            <input value={safeString(draft.model_id)} onChange={(e) => update({ model_id: e.target.value })} placeholder="留空与上游相同" style={inputStyle} />
          </div>
        </div>
        <div style={grid2Style}>
          <div>
            <label style={labelStyle}>最大 Token（可选）</label>
            <input type="number" value={safeString(draft.max_tokens)} onChange={(e) => update({ max_tokens: e.target.value === '' ? null : Number(e.target.value) })} placeholder="不设置" style={inputStyle} />
          </div>
          <div>
            <label style={labelStyle}>每账号 TPM（可选）</label>
            <input type="number" value={safeString(draft.account_tpm)} onChange={(e) => update({ account_tpm: e.target.value === '' ? null : Number(e.target.value) })} placeholder="不设置" style={inputStyle} />
          </div>
        </div>
        <div style={grid2Style}>
          <div>
            <label style={labelStyle}>思维模式（可选）</label>
            <select value={safeString(draft.thinking_mode)} onChange={(e) => update({ thinking_mode: e.target.value })} style={inputStyle}>
              {THINKING_MODE_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>{o.label}</option>
              ))}
            </select>
          </div>
          <div>
            <label style={labelStyle}>思维上限 Token（可选）</label>
            <input type="number" value={safeString(draft.thinking_max_tokens)} onChange={(e) => update({ thinking_max_tokens: e.target.value === '' ? null : Number(e.target.value) })} placeholder="不设置" style={inputStyle} />
          </div>
        </div>
        <div>
          <label style={labelStyle}>扩展配置（JSON，可选）</label>
          <textarea value={stringifyJson(draft.extra_config ?? {})} onChange={(e) => update({ extra_config: parseJsonObject(e.target.value, {}) })} rows={4} style={{ ...textareaStyle, minHeight: 80 }} />
        </div>
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', borderTop: '1px solid var(--border)', paddingTop: '12px' }}>
          <button onClick={onClose} style={btnGhost}>取消</button>
          <button onClick={() => { onSave(draft); onClose() }} disabled={disabled} style={btnPrimary}>{isNew ? '添加' : '保存'}</button>
        </div>
      </div>
    </Modal>
  )
}

function ProviderModelTable({
  entries,
  emptyText,
  selectable = false,
  selected,
  onToggleSelected,
  onDeleteRow,
  onEditRow,
  onDetectModel,
}: {
  entries: ModelTableEntry[]
  emptyText: string
  selectable?: boolean
  selected?: Set<string>
  onToggleSelected?: (key: string, checked: boolean) => void
  onDeleteRow?: (row: ProviderModelEntry, index: number) => void | Promise<void>
  onEditRow?: (row: ProviderModelEntry, index: number) => void | Promise<void>
  onDetectModel?: (row: ProviderModelEntry) => void | Promise<void>
}) {
  const colSpan = selectable ? 4 : 3

  return (
    <div style={{ maxHeight: '420px', overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
        <thead style={{ background: 'var(--bg3)', position: 'sticky', top: 0, zIndex: 1 }}>
          <tr>
            {selectable && <th style={{ padding: '4px 8px', textAlign: 'left', width: 36 }} />}
            <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>上游模型</th>
            <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>模型 ID</th>
            <th style={{ padding: '4px 8px', textAlign: 'center', whiteSpace: 'nowrap' }}>操作</th>
          </tr>
        </thead>
        <tbody>
          {entries.length === 0 ? (
            <tr><td colSpan={colSpan} style={{ padding: '20px', textAlign: 'center', color: 'var(--text2)' }}>{emptyText}</td></tr>
          ) : entries.map(({ row, index }) => {
            const rowKey = modelDraftKey(row, index)
            return (
              <tr key={`${rowKey}-${index}`} style={{ borderBottom: '1px solid var(--border)' }}>
                {selectable && (
                  <td style={{ padding: '2px 4px', textAlign: 'center' }}>
                    <input type="checkbox" checked={!!selected?.has(rowKey)} onChange={(e) => onToggleSelected?.(rowKey, e.target.checked)} />
                  </td>
                )}
                <td style={{ padding: '6px 8px', fontSize: '13px', color: 'var(--text)', fontFamily: 'var(--fontM)' }}>{safeString(row.upstream_model_id) || '—'}</td>
                <td style={{ padding: '6px 8px', fontSize: '13px', color: safeString(row.model_id) === safeString(row.upstream_model_id) ? 'var(--text2)' : 'var(--text)', fontFamily: 'var(--fontM)' }}>
                  {safeString(row.model_id) || safeString(row.upstream_model_id) || '—'}
                </td>
                <td style={{ padding: '4px 8px', textAlign: 'center', whiteSpace: 'nowrap' }}>
                  <button onClick={() => void onEditRow?.(row, index)} style={{ ...btnPrimary, padding: '4px 10px', marginRight: '4px' }}>编辑</button>
                  {onDetectModel && safeString(row.upstream_model_id).trim() && (
                    <button onClick={() => void onDetectModel?.(row)} style={{ ...btnGhost, padding: '4px 10px', marginRight: '4px' }}>真实模型</button>
                  )}
                  <button onClick={() => void onDeleteRow?.(row, index)} style={{ ...btnDanger, padding: '4px 10px' }}>删除</button>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

function Modal({
  open,
  title,
  onClose,
  children,
  footer,
  maxWidth = 640,
}: {
  open: boolean
  title: string
  onClose: () => void
  children: React.ReactNode
  footer?: React.ReactNode
  maxWidth?: number
}) {
  if (!open) return null

  return (
    <div
      onClick={onClose}
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 1000,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'rgba(0, 0, 0, 0.5)',
        backdropFilter: 'blur(4px)',
        padding: '16px',
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: `${maxWidth}px`,
          maxWidth: '100%',
          maxHeight: '88vh',
          overflowY: footer ? 'hidden' : 'auto',
          background: 'var(--surface)',
          border: '1px solid var(--border)',
          borderRadius: 'var(--radiusL)',
          boxShadow: 'var(--shadow)',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        <div
          style={{
            padding: '18px 24px',
            borderBottom: '1px solid var(--border)',
            background: 'linear-gradient(135deg, var(--surface2) 0%, var(--surface) 100%)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '12px',
            flexShrink: 0,
            position: footer ? 'static' : 'sticky',
            top: 0,
            zIndex: 1,
          }}
        >
          <h2 style={{ margin: 0, fontSize: '17px', fontWeight: 750, color: 'var(--textH)' }}>
            {title}
          </h2>
          <button
            onClick={onClose}
            aria-label="关闭"
            style={{
              width: '32px',
              height: '32px',
              border: '1px solid var(--border)',
              borderRadius: 'var(--radius)',
              background: 'var(--bg3)',
              color: 'var(--text2)',
              fontSize: '20px',
              lineHeight: 1,
              cursor: 'pointer',
              padding: 0,
            }}
          >
            ×
          </button>
        </div>
        <div
          style={{
            padding: '24px',
            overflowY: footer ? 'auto' : undefined,
            flex: footer ? '1 1 auto' : undefined,
            minHeight: 0,
          }}
        >
          {children}
        </div>
        {footer && (
          <div
            style={{
              padding: '16px 24px',
              borderTop: '1px solid var(--border)',
              background: 'var(--surface)',
              flexShrink: 0,
            }}
          >
            {footer}
          </div>
        )}
      </div>
    </div>
  )
}

function StatusTag({
  label,
  color,
  fill = false,
}: {
  label: string
  color: string
  fill?: boolean
}) {
  return (
    <span
      style={{
        ...tagBase,
        borderColor: color,
        color: fill ? '#fff' : color,
        background: fill ? color : 'transparent',
      }}
    >
      {label}
    </span>
  )
}

function SectionBlock({
  title,
  children,
  action,
}: {
  title: string
  children: React.ReactNode
  action?: React.ReactNode
}) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '12px' }}>
        <div style={{ fontSize: '12px', fontWeight: 700, color: 'var(--text2)', letterSpacing: '0.04em' }}>{title}</div>
        {action}
      </div>
      {children}
    </div>
  )
}

function JsonPreview({ title, value }: { title: string; value: unknown }) {
  return (
    <div style={{ ...panelStyle, padding: 0, overflow: 'hidden' }}>
      <div style={{ padding: '10px 14px', borderBottom: '1px solid var(--border)', background: 'var(--bg3)', fontSize: '13px', color: 'var(--text2)' }}>{title}</div>
      <pre
        style={{
          margin: 0,
          padding: '14px',
          fontFamily: 'var(--fontM)',
          fontSize: '13px',
          lineHeight: 1.6,
          color: 'var(--text)',
          overflow: 'auto',
          maxHeight: '320px',
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-word',
        }}
      >
        {JSON.stringify(value, null, 2)}
      </pre>
    </div>
  )
}

// 已经被账号编辑表单显式处理的字段。老页面 (static/admin.html:5152) 也定义过同样的集合。
const ACCOUNT_HANDLED_KEYS = new Set([
  'switch',
  'username',
  'password',
  'api_key',
  'key',
  'account_id',
  'name',
  'model_name',
  'priority',
  'weight',
  'rpm_limit',
  'tpm_limit',
  'concurrent_limit',
  'proxy',
  'proxy_id',
  'price_remark',
  'client_id',
  'client_secret',
  'refresh_token',
  'access_token',
  'expires_at',
  'token_expires_at',
  '_access_token_expires_at',
  'access_token_expires_at',
  'add_method',
  'metadata',
])

const ACCOUNT_RUNTIME_KEYS = new Set([
  'auth',
  'auth_checked_at',
  'auth_error',
  'concurrent_used',
  'rpm_used',
  'rpm_available',
  'tpm_used',
  'tpm_available',
  'disabled',
  'disable_reason',
  'cooldown',
  'cooldown_reason',
  'cooldown_remaining',
  'cooldown_until',
  'cooldown_scope',
  'model_cooldowns',
  'has_access_token',
  'has_cookies',
  'token_expires_at',
  'proxy_url',
])
function getAccountExpiryText(value: unknown): string {
  const expiry = typeof value === 'number' && Number.isFinite(value) && value > 0
    ? value
    : (typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : 0)
  if (!expiry) return '无'
  const ts = expiry > 1_000_000_000_000 ? expiry : expiry * 1000
  const date = new Date(ts)
  if (Number.isNaN(date.getTime())) return '无'
  return date.toLocaleString('zh-CN')
}

function getExtraAccountFields(record: Record<string, unknown>, schema?: ProviderAccountSchema | null): Array<[string, unknown]> {
  const schemaKeys = new Set(normalizeSchemaFields(schema ?? null).map((field) => field.key))
  return Object.entries(record).filter(([k]) => !ACCOUNT_HANDLED_KEYS.has(k) && !ACCOUNT_RUNTIME_KEYS.has(k) && !schemaKeys.has(k))
}

function serializeExtraField(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'object') return JSON.stringify(value, null, 2)
  return String(value)
}

function parseExtraField(prev: unknown, text: string): unknown {
  const trimmed = text.trim()
  if (!trimmed) return ''
  if (typeof prev === 'number') {
    const n = Number(trimmed)
    return Number.isFinite(n) ? n : prev
  }
  if (typeof prev === 'boolean') {
    if (trimmed === 'true') return true
    if (trimmed === 'false') return false
    return prev
  }
  if (typeof prev === 'object' && prev !== null) {
    try {
      const parsed = JSON.parse(text)
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : prev
    } catch {
      return prev
    }
  }
  return text
}


function normalizeSchemaFields(schema: ProviderAccountSchema | null): AccountSchemaField[] {
  return Array.isArray(schema?.fields) ? schema.fields.filter((f) => f && f.key) : []
}

function schemaFieldValue(field: AccountSchemaField, form: ProviderAccountPayload): string {
  const raw = form[field.key]
  if (field.type === 'datetime') return getAccountExpiryText(raw)
  if (typeof raw === 'boolean') return raw ? 'true' : 'false'
  return safeString(raw)
}

function metadataBadges(account: ProviderAccount, schema: ProviderAccountSchema | null): Array<[string, string]> {
  const raw = account as Record<string, unknown>
  const meta = raw.metadata && typeof raw.metadata === 'object' && !Array.isArray(raw.metadata)
    ? raw.metadata as Record<string, unknown>
    : {}
  const keys = [...(schema?.metadata_badges ?? []), 'add_method']
  const result: Array<[string, string]> = []
  for (const key of keys) {
    const value = meta[key] ?? raw[key]
    if (value === null || value === undefined || value === '') continue
    result.push([key, String(value)])
    if (result.length >= 4) break
  }
  return result
}

function accountAuthMaterialBadges(account: ProviderAccount): string[] {
  const items: string[] = []
  const raw = account as Record<string, unknown>
  if (raw.add_method) items.push(String(raw.add_method) === 'callback' ? '回调添加' : String(raw.add_method))
  if (account.has_access_token || raw.access_token) items.push('Access Token')
  if (account.has_cookies) items.push('Cookies')
  const expiry = account.token_expires_at ?? raw.expires_at ?? raw.access_token_expires_at
  const expiryText = getAccountExpiryText(expiry)
  if (expiryText !== '无') items.push(`过期 ${expiryText}`)
  return items
}

function BuiltinTypeTag({ builtinType }: { builtinType?: string | null }) {
  if (!builtinType) {
    return (
      <span style={{ ...tagBase, fontSize: '11px', borderColor: 'var(--text2)', color: 'var(--text2)' }}>
        自定义
      </span>
    )
  }
  const color = BUILTIN_COLORS[builtinType] || 'var(--text2)'
  const label = BUILTIN_TYPE_OPTIONS.find((o) => o.value === builtinType)?.label || builtinType
  return (
    <span
      style={{
        ...tagBase,
        fontSize: '11px',
        borderColor: color,
        background: `${color}22`,
        color,
      }}
    >
      {label}
    </span>
  )
}

function AccountsTab({
  provider,
  active,
  onRefresh,
}: {
  provider: ProviderSummary | null
  active: boolean
  onRefresh?: () => void
}) {
  const [accounts, setAccounts] = useState<ProviderAccount[]>([])
  const [rawConfig, setRawConfig] = useState<Record<string, unknown> | null>(null)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [isEditing, setIsEditing] = useState(false)
  const [editingUsername, setEditingUsername] = useState<string | null>(null)
  const [form, setForm] = useState<ProviderAccountPayload>({ username: '', switch: true, proxy: '' })
  const [extraFields, setExtraFields] = useState<Record<string, unknown>>({})
  const [accountSchema, setAccountSchema] = useState<ProviderAccountSchema | null>(null)
  const [authStarting, setAuthStarting] = useState(false)
  const [authStartInfo, setAuthStartInfo] = useState<string | null>(null)
  const [authPolling, setAuthPolling] = useState(false)
  const [authError, setAuthError] = useState<string | null>(null)
  const authPollRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const authStateRef = useRef<string | null>(null)
  const [refreshingAuth, setRefreshingAuth] = useState<Record<string, boolean>>({})
  const [testModal, setTestModal] = useState<{ username: string } | null>(null)
  const [usageModal, setUsageModal] = useState<{ username: string; usage: AccountDailyUsageResponse | null; loading: boolean; error: string | null } | null>(null)
  const [initiating, setInitiating] = useState<Record<string, boolean>>({})
  const [thawing, setThawing] = useState<Record<string, boolean>>({})

  const providerId = provider?.id ?? ''
  const channelType = provider?.builtin_type || providerId
  const isCloudflare = channelType === 'cloudflare'
  const isEdgeOne = channelType === 'edgeone-ai'
  const isTabbit = channelType === 'tabbit'
  const [builtinDocUrl, setBuiltinDocUrl] = useState<string | undefined>(undefined)
  const authMode = getChannelAuthMode(providerId, provider?.builtin_type)
  const websiteUrl = PROVIDER_WEBSITE_URLS[channelType]
  const docGuide = PROVIDER_DOC_GUIDE[channelType]
  const docUrl = builtinDocUrl
  const schemaPasswordField = normalizeSchemaFields(accountSchema).find((field) => field.key === 'password' || field.key === 'api_key')
  const passwordLabel = safeString(schemaPasswordField?.label) || (isCloudflare ? 'API Key' : (isEdgeOne ? '密码 / API Key（可空）' : 'API Key / 密码'))

  const loadAccounts = useCallback(async () => {
    if (!provider) return
    setLoading(true)
    setError(null)
    try {
      const [data, cfg, proxyList, schema, statusResp] = await Promise.all([
        getProviderAccounts(provider.id),
        getProviderRawConfig(provider.id).catch(() => null),
        getProxies().catch(() => [] as ProxyEntry[]),
        getProviderAccountSchema(provider.id).catch(() => null),
        getProviderAccountStatus(provider.id).catch(() => null),
      ])
      setAccounts(mergeAccountStatuses(data, statusResp?.accounts ?? []))
      setRawConfig(cfg)
      setProxies(proxyList)
      setAccountSchema(schema)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载账号失败')
    } finally {
      setLoading(false)
    }
  }, [provider])

  useEffect(() => {
    if (active) {
      void loadAccounts()
    } else {
      // 切到其他 tab 时不清空账号数据，避免来回切换时反复拉接口
      setTestModal(null)
      setUsageModal(null)
    }
  }, [active, loadAccounts])

  // 加载内置渠道的文档链接（仅部分渠道有，如 Cloudflare）
  useEffect(() => {
    if (!channelType) return
    let cancelled = false
    getBuiltinProviders()
      .then((list) => {
        if (cancelled) return
        const info = list.find((p) => p.name === channelType)
        setBuiltinDocUrl(info?.doc_url || undefined)
      })
      .catch(() => { /* 静默失败 */ })
    return () => { cancelled = true }
  }, [channelType])

  // 监听授权回调窗口的 postMessage（来自 HTMLResponse 页面）
  useEffect(() => {
    const handler = (event: MessageEvent) => {
      if (!event.data || event.data.type !== 'model-api-account-auth') return
      if (event.data.ok) {
        setAuthStartInfo('授权完成')
        setAuthPolling(false)
        // 立即刷新账号列表
        void loadAccounts()
      } else {
        setAuthError(event.data.message || '授权失败')
        setAuthPolling(false)
      }
    }
    window.addEventListener('message', handler)
    return () => window.removeEventListener('message', handler)
  }, [loadAccounts])

  const resetForm = () => {
    setForm({ username: '', switch: true, proxy: '' })
    setExtraFields({})
    setAuthStartInfo(null)
  }

  const startCreate = () => {
    setEditingUsername(null)
    setIsEditing(true)
    resetForm()
    const schemaDefaults = Object.fromEntries(
      normalizeSchemaFields(accountSchema).map((field) => [field.key, field.default_value ?? field.default ?? '']),
    )
    setForm({
      ...schemaDefaults,
      username: '',
      password: '',
      api_key: '',
      proxy: '',
      switch: true,
      priority: 0,
      weight: 0,
      rpm_limit: 0,
      tpm_limit: 0,
      concurrent_limit: 0,
      price_remark: '',
    })
  }

  const startEdit = (account: ProviderAccount) => {
    const raw = account as Record<string, unknown>
    setEditingUsername(account.username)
    setIsEditing(true)
    const schemaValues = Object.fromEntries(
      normalizeSchemaFields(accountSchema).map((field) => [field.key, raw[field.key] ?? field.default_value ?? field.default ?? '']),
    )
    setForm({
      ...schemaValues,
      username: account.username,
      password: safeString(raw.password),
      api_key: safeString(raw.api_key || raw.key),
      key: safeString(raw.key),
      proxy: (raw.proxy_id ?? raw.proxy) === null ? null : safeString(raw.proxy_id ?? raw.proxy),
      switch: account.switch,
      priority: account.priority,
      weight: account.weight,
      rpm_limit: account.rpm_limit,
      tpm_limit: account.tpm_limit,
      concurrent_limit: account.concurrent_limit,
      price_remark: safeString(raw.price_remark),
      account_id: safeString(raw.account_id ?? (isCloudflare ? raw.username : '')),
      name: safeString(raw.name),
      model_name: safeString(raw.model_name),
      client_id: safeString(raw.client_id),
      client_secret: safeString(raw.client_secret),
      refresh_token: safeString(raw.refresh_token),
      access_token: safeString(raw.access_token),
      access_token_expires_at: typeof raw._access_token_expires_at === 'number'
        ? raw._access_token_expires_at
        : (typeof raw.expires_at === 'number' ? raw.expires_at : (typeof raw.token_expires_at === 'number' ? raw.token_expires_at : undefined)),
    })
    setExtraFields(Object.fromEntries(getExtraAccountFields(raw, accountSchema)))
  }

  const backToList = () => {
    // 返回列表时自动取消进行中的授权
    if (authPollRef.current || authStateRef.current) {
      void cancelAccountAuth()
    }
    setIsEditing(false)
    setEditingUsername(null)
    resetForm()
  }

  const saveAccount = async () => {
    if (!provider || !form.username?.trim()) return
    setSaving(true)
    setError(null)
    try {
      const username = form.username.trim()
      const payload: ProviderAccountPayload = {
        username,
        switch: form.switch !== false,
        priority: safeNumber(form.priority),
        weight: safeNumber(form.weight),
        rpm_limit: safeNumber(form.rpm_limit),
        tpm_limit: safeNumber(form.tpm_limit),
        concurrent_limit: safeNumber(form.concurrent_limit),
        price_remark: safeString(form.price_remark).trim(),
      }
      // 密码 / API Key（空值不发，避免覆盖既有值）
      const pwd = form.password?.trim() ?? ''
      if (pwd) payload.password = pwd
      const apiKey = form.api_key?.trim() ?? ''
      if (apiKey) payload.api_key = apiKey
      const key = form.key?.trim() ?? ''
      if (key) payload.key = key
      for (const field of normalizeSchemaFields(accountSchema)) {
        if (['username', 'password', 'api_key', 'key', 'proxy', 'switch'].includes(field.key)) continue
        const rawValue = form[field.key]
        const textValue = typeof rawValue === 'string' ? rawValue.trim() : rawValue
        if (field.required && (textValue === undefined || textValue === null || textValue === '')) {
          setError(`${field.label || field.key} 必填`)
          setSaving(false)
          return
        }
        if ((textValue === undefined || textValue === null || textValue === '') && field.secret && editingUsername) continue
        if (textValue !== undefined && textValue !== null && textValue !== '') payload[field.key] = textValue
      }
      // 代理
      const proxyVal = form.proxy === null ? '' : safeString(form.proxy)
      if (proxyVal) payload.proxy = proxyVal
      else payload.proxy = null
      // Cloudflare
      if (isCloudflare) {
        const accountId = safeString(form.account_id).trim()
        if (!accountId) {
          setError('Cloudflare 渠道必须填写 Account ID')
          setSaving(false)
          return
        }
        payload.account_id = accountId
      }
      // EdgeOne
      if (isEdgeOne) {
        const edgeoneName = safeString(form.name).trim()
        const modelName = safeString(form.model_name).trim()
        if (!edgeoneName) {
          setError('EdgeOne 渠道必须填写二级域名 name')
          setSaving(false)
          return
        }
        if (!modelName) {
          setError('EdgeOne 渠道必须填写模型名 model_name')
          setSaving(false)
          return
        }
        payload.name = edgeoneName
        payload.model_name = modelName
      }
      // Tabbit
      if (isTabbit) {
        const setOpt = (k: 'client_id' | 'client_secret' | 'refresh_token' | 'access_token') => {
          const v = safeString(form[k]).trim()
          if (v) payload[k] = v
        }
        setOpt('client_id')
        setOpt('client_secret')
        setOpt('refresh_token')
        setOpt('access_token')
      }
      // 额外字段回写
      Object.entries(extraFields).forEach(([k, v]) => {
        payload[k] = v
      })

      if (editingUsername) {
        await updateProviderAccount(provider.id, editingUsername, payload)
      } else {
        await addProviderAccount(provider.id, payload)
      }
      await loadAccounts()
      backToList()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存账号失败')
    } finally {
      setSaving(false)
    }
  }

  const openUsage = async (username: string) => {
    setUsageModal({ username, usage: null, loading: true, error: null })
    try {
      const usage = await getAccountDailyUsage(username, provider?.id)
      setUsageModal({ username, usage, loading: false, error: null })
    } catch (err) {
      setUsageModal({ username, usage: null, loading: false, error: err instanceof Error ? err.message : '加载每日用量失败' })
    }
  }

  const openTest = (username: string) => {
    setTestModal({ username })
  }

  const proxyOptions = proxies.map((p) => (
    <option key={p.id} value={p.id}>{p.name || p.url}</option>
  ))
  const TABBIT_TOKEN_KEYS = ['client_id', 'client_secret', 'refresh_token', 'access_token', 'access_token_expires_at']
  const tabbitTokenFields = isTabbit
    ? normalizeSchemaFields(accountSchema).filter((field) => TABBIT_TOKEN_KEYS.includes(field.key))
    : []
  const schemaFields = normalizeSchemaFields(accountSchema).filter((field) =>
    !['password'].includes(field.key) && (!isTabbit || !TABBIT_TOKEN_KEYS.includes(field.key)),
  )
  const schemaSections = Array.from(new Set(schemaFields.map((field) => safeString(field.section || '渠道字段'))))
  const canStartAuth = accountSchema?.auth_start?.enabled === true
  const canRefreshAuth = canStartAuth || (accountSchema?.add_methods ?? []).some((m) => ['device_code', 'oauth_callback', 'callback'].includes(m))

  const renderSchemaField = (field: AccountSchemaField) => {
    const value = schemaFieldValue(field, form)
    const setValue = (next: unknown) => setForm((prev) => ({ ...prev, [field.key]: next }))
    const common = {
      disabled: !!field.readonly,
      style: field.type === 'textarea' ? textareaStyle : inputStyle,
      placeholder: safeString(field.placeholder),
    }
    let control
    if (field.type === 'select' && Array.isArray(field.options)) {
      control = (
        <select value={value} onChange={(e) => setValue(e.target.value)} disabled={!!field.readonly} style={selectStyle}>
          <option value="">未设置</option>
          {field.options.map((option) => <option key={String(option.value)} value={String(option.value)}>{option.label}</option>)}
        </select>
      )
    } else if (field.type === 'checkbox') {
      control = <input type="checkbox" checked={Boolean(form[field.key])} onChange={(e) => setValue(e.target.checked)} disabled={!!field.readonly} />
    } else if (field.type === 'textarea') {
      control = <textarea value={value} onChange={(e) => setValue(e.target.value)} {...common} rows={3} />
    } else if (field.type === 'datetime') {
      control = <input value={value} readOnly style={{ ...inputStyle, opacity: 0.7 }} />
    } else {
      control = <input type={field.type === 'number' ? 'number' : (field.secret || field.type === 'password' ? 'password' : 'text')} value={value} onChange={(e) => setValue(field.type === 'number' ? Number(e.target.value) : e.target.value)} {...common} />
    }
    return (
      <div key={field.key} style={{ gridColumn: Number(field.span || 1) > 1 || field.type === 'textarea' ? '1 / -1' : undefined }}>
        <label style={labelStyle}>{field.label}{field.required ? ' *' : ''}</label>
        {control}
        {field.help_text ? <div style={{ fontSize: '12px', color: 'var(--text2)', marginTop: '4px' }}>{field.help_text}</div> : null}
      </div>
    )
  }

  // 取消授权：停轮询 + 调后端清理 state/pending
  const cancelAccountAuth = useCallback(async () => {
    if (authPollRef.current) {
      clearInterval(authPollRef.current)
      authPollRef.current = null
    }
    const st = authStateRef.current
    authStateRef.current = null
    setAuthPolling(false)
    if (provider && st) {
      try { await cancelProviderAccountAuth(provider.id, st) } catch { /* 静默 */ }
    }
  }, [provider])

  const startAccountAuth = async () => {
    if (!provider) return
    setAuthStarting(true)
    setAuthError(null)
    setAuthStartInfo(null)

    // 清除旧轮询
    if (authPollRef.current) {
      clearInterval(authPollRef.current)
      authPollRef.current = null
    }

    try {
      const result = await startProviderAccountAuth(provider.id, { account: form })
      const parts: string[] = []
      if (result.user_code) parts.push(`验证码：${result.user_code}`)
      if (result.verification_uri) parts.push(`授权地址：${result.verification_uri}`)
      if (result.message) parts.push(result.message)
      setAuthStartInfo(parts.join(' · ') || '授权流程已启动，请按新窗口提示完成。')

      const url = result.auth_url || result.verification_uri || result.login_url
      // 用固定窗口名打开：复用同一窗口，保留浏览器 cookie，避免每次开新标签
      if (url) window.open(url, 'model-api-account-auth')

      // 如果后端指示需要轮询状态
      if (result.poll_status && result.state) {
        setAuthPolling(true)
        const intervalMs = Math.max((result.poll_interval || 3) * 1000, 2000)
        const authState = result.state
        authStateRef.current = authState

        const stopPolling = () => {
          if (authPollRef.current) { clearInterval(authPollRef.current); authPollRef.current = null }
          authStateRef.current = null
          setAuthPolling(false)
        }

        // 超时不在前端处理：服务端 state 的 TTL 过期后，查询返回 404，
        // 这里统一按"已取消/已过期"处理，前端无需自带计时器。
        authPollRef.current = setInterval(async () => {
          try {
            const status = await getProviderAccountAuthStatus(provider.id, authState)
            // eslint-disable-next-line no-console
            console.log('[auth poll] status =', status)
            if (status.status === 'completed') {
              stopPolling()
              setAuthStartInfo(status.message || '授权完成')
              // 从授权结果回填用户名等字段
              const acc = status.account as Record<string, unknown> | undefined
              if (acc && acc.username) {
                setForm((prev) => {
                  const next: Record<string, unknown> = { ...prev }
                  for (const field of normalizeSchemaFields(accountSchema)) {
                    if (acc[field.key] !== undefined && acc[field.key] !== null) {
                      next[field.key] = acc[field.key]
                    }
                  }
                  next.username = String(acc.username)
                  // 兼容通用字段，避免授权成功后再点保存时触发 refresh_token 必填。
                  for (const key of ['password', 'refresh_token', 'access_token', 'access_token_expires_at_ms', 'account_id', 'user_login', 'user_email', 'user_name', 'add_method']) {
                    if (acc[key] !== undefined && acc[key] !== null) next[key] = acc[key]
                  }
                  return next
                })
              }
              await loadAccounts()
            } else if (status.status === 'error') {
              stopPolling()
              setAuthError(status.error || '授权失败')
            } else if (status.status === 'expired' || status.status === 'cancelled') {
              stopPolling()
              setAuthStartInfo(status.message || '授权已过期，请重新发起')
            }
            // pending / idle: 继续轮询
          } catch (err) {
            // 404 = state 已过期/被取消（服务端 TTL）→ 停止轮询并提示
            const httpStatus = (err as { response?: { status?: number } })?.response?.status
            if (httpStatus === 404) {
              stopPolling()
              setAuthStartInfo('授权已过期或已取消，请重新发起')
            }
            // 其他网络错误：暂停本轮，下次 interval 继续重试
          }
        }, intervalMs)
      }

      await loadAccounts()
    } catch (err) {
      setError(err instanceof Error ? err.message : '启动授权失败')
    } finally {
      setAuthStarting(false)
    }
  }

  // 清理轮询定时器 + 卸载时取消授权
  useEffect(() => {
    return () => {
      if (authPollRef.current) {
        clearInterval(authPollRef.current)
        authPollRef.current = null
      }
      // 卸载时静默取消（不 await，避免组件卸载后 setState）
      const st = authStateRef.current
      authStateRef.current = null
      if (provider && st) {
        void cancelProviderAccountAuth(provider.id, st).catch(() => {})
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        {error && <div style={{ color: 'var(--red)', fontSize: '14px', padding: '10px 14px', background: 'rgba(251, 113, 133, 0.1)', border: '1px solid var(--red)', borderRadius: 'var(--radius)' }}>{error}</div>}

        {isEditing ? (
          /* ── 编辑态 ── */
          <>
            <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
              <button onClick={backToList} style={{ ...btnGhost, padding: '5px 10px', fontSize: '13px' }}>← 返回列表</button>
              <span style={{ fontSize: '15px', fontWeight: 700, color: 'var(--textH)' }}>{editingUsername ? `编辑账号 · ${editingUsername}` : '新增账号'}</span>
            </div>

            <div style={{ ...panelStyle, display: 'flex', flexDirection: 'column', gap: '16px' }}>
              {/* Cloudflare：文档链接指引 */}
              {authMode === 'cloudflare' && (docUrl || docGuide) && (
                <div style={{ padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', display: 'flex', flexDirection: 'column', gap: '6px' }}>
                  <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>如何获取参数</div>
                  {docGuide ? <div style={{ fontSize: '12px', color: 'var(--text2)' }}>{docGuide}</div> : null}
                  {docUrl ? (
                    <a href={docUrl} target="_blank" rel="noreferrer" style={{ fontSize: '12px', color: 'var(--blue)' }}>查看获取参数文档 →</a>
                  ) : (
                    <div style={{ fontSize: '12px', color: 'var(--text2)' }}>文档地址待补充</div>
                  )}
                </div>
              )}

              {/* 跳转登录渠道：授权入口 */}
              {authMode === 'device_auth' && (
                <div style={{ padding: '12px 14px', border: `1px solid ${authError ? 'var(--red)' : 'var(--border)'}`, borderRadius: 'var(--radius)', background: authError ? 'rgba(251,113,133,0.08)' : 'var(--bg3)', display: 'flex', flexDirection: 'column', gap: '8px' }}>
                  <div style={{ display: 'flex', gap: '8px', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}>
                    <div>
                      <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>账号授权</div>
                      <div style={{ fontSize: '12px', color: 'var(--text2)', marginTop: '3px' }}>
                        {accountSchema?.add_guidance || '点击按钮打开授权页面，完成后将自动回填账号信息。'}
                      </div>
                    </div>
                    <div style={{ display: 'flex', gap: '8px' }}>
                      <button onClick={() => void startAccountAuth()} disabled={authStarting || authPolling} style={btnPrimary}>
                        {authStarting ? '授权启动中...' : authPolling ? '授权中...' : (editingUsername || form.username ? '更新授权' : '开始授权')}
                      </button>
                      {(authPolling || authStartInfo) && (
                        <button onClick={() => void cancelAccountAuth()} disabled={authStarting} style={btnGhost}>取消</button>
                      )}
                    </div>
                  </div>
                  {authPolling && <div style={{ fontSize: '12px', color: 'var(--blue)' }}>授权进行中，请在弹出窗口完成授权，完成后会自动回填…</div>}
                  {authStartInfo && !authError ? <div style={{ fontSize: '12px', color: authPolling ? 'var(--blue)' : 'var(--green)' }}>{authStartInfo}</div> : null}
                  {authError ? <div style={{ fontSize: '12px', color: 'var(--red)' }}>{authError}</div> : null}
                </div>
              )}

              {/* 用户名密码渠道：打开网站按钮 */}
              {authMode === 'password_login' && websiteUrl && (
                <div style={{ padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', display: 'flex', gap: '8px', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}>
                  <div>
                    <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>获取登录凭据</div>
                    <div style={{ fontSize: '12px', color: 'var(--text2)', marginTop: '3px' }}>{accountSchema?.add_guidance || '点击打开渠道官网登录后，填写下方用户名 / 密码。'}</div>
                  </div>
                  <button onClick={() => window.open(websiteUrl, '_blank', 'noopener')} style={btnGhost}>打开网站 ↗</button>
                </div>
              )}

              {/* 基础信息 */}
              <div>
                <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text2)', marginBottom: '8px' }}>基础信息</div>
                <div style={grid2Style}>
                  <div>
                    <label style={labelStyle}>用户名 / Key 名称 *</label>
                    <input value={safeString(form.username)} onChange={(e) => setForm((prev) => ({ ...prev, username: e.target.value }))} style={inputStyle} disabled={!!editingUsername || (authMode === 'device_auth' && authPolling)} placeholder={authMode === 'device_auth' ? '授权完成后自动回填' : '如 key-1'} />
                  </div>
                  {authMode !== 'device_auth' && (
                    <div>
                      <label style={labelStyle}>{passwordLabel}</label>
                      <input value={safeString(form.password)} onChange={(e) => setForm((prev) => ({ ...prev, password: e.target.value }))} style={inputStyle} placeholder={authMode === 'password_login' ? '登录密码' : 'sk-...'} type={authMode === 'password_login' ? 'password' : 'text'} />
                    </div>
                  )}
                  {schemaFields.length > 0 && authMode !== 'device_auth' && (
                    <div style={{ gridColumn: '1 / -1' }}>
                      <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text2)', margin: '4px 0 8px' }}>渠道字段</div>
                      <div style={grid2Style}>
                        {schemaSections.flatMap((section) => schemaFields.filter((field) => safeString(field.section || '渠道字段') === section).map(renderSchemaField))}
                      </div>
                    </div>
                  )}
                  <div style={{ gridColumn: '1 / -1' }}>
                    <label style={labelStyle}>代理（可选）</label>
                    <select
                      value={form.proxy === null ? '' : safeString(form.proxy)}
                      onChange={(e) => setForm((prev) => ({ ...prev, proxy: e.target.value || null }))}
                      style={selectStyle}
                    >
                      <option value="">不使用代理</option>
                      {proxyOptions}
                    </select>
                    <div style={{ fontSize: '12px', color: 'var(--text2)', marginTop: '4px' }}>仅可从代理池选择；如需新增代理请先到代理池维护。</div>
                  </div>
                </div>
              </div>

              {/* Tabbit Token 专属分区 */}
              {isTabbit && tabbitTokenFields.length > 0 && (
                <div style={{ ...panelStyle, display: 'flex', flexDirection: 'column', gap: '12px' }}>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
                    <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text2)' }}>Tabbit Token</div>
                    <div style={{ fontSize: '12px', color: 'var(--text2)' }}>
                      {accountSchema?.add_guidance || '登录 Tabbit 后从浏览器开发者工具的网络请求中找到 /proxy/v0/oauth/token，复制 refresh_token；client_id/client_secret 可留空使用默认值。'}
                    </div>
                  </div>
                  <div style={grid2Style}>
                    {tabbitTokenFields.map(renderSchemaField)}
                  </div>
                </div>
              )}

              {/* 限流配置 */}
              <div>
                <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text2)', marginBottom: '8px' }}>限流配置</div>
                <div style={grid2Style}>
                  <div><label style={labelStyle}>优先级</label><input type="number" value={safeString(form.priority)} onChange={(e) => setForm((prev) => ({ ...prev, priority: Number(e.target.value) }))} style={inputStyle} placeholder="留空使用渠道默认" /></div>
                  <div><label style={labelStyle}>权重</label><input type="number" value={safeString(form.weight)} onChange={(e) => setForm((prev) => ({ ...prev, weight: Number(e.target.value) }))} style={inputStyle} placeholder="留空使用渠道默认" /></div>
                  <div><label style={labelStyle}>每账号并发</label><input type="number" value={safeString(form.concurrent_limit)} onChange={(e) => setForm((prev) => ({ ...prev, concurrent_limit: Number(e.target.value) }))} style={inputStyle} placeholder="留空使用渠道默认" /></div>
                  <div><label style={labelStyle}>RPM 覆盖</label><input type="number" value={safeString(form.rpm_limit)} onChange={(e) => setForm((prev) => ({ ...prev, rpm_limit: Number(e.target.value) }))} style={inputStyle} placeholder="留空使用渠道默认" /></div>
                  <div><label style={labelStyle}>TPM 覆盖</label><input type="number" value={safeString(form.tpm_limit)} onChange={(e) => setForm((prev) => ({ ...prev, tpm_limit: Number(e.target.value) }))} style={inputStyle} placeholder="留空使用渠道默认" /></div>
                  <div>
                    <label style={labelStyle}>默认 provider RPM</label>
                    <input
                      value={displayString((rawConfig?.rate_limit as Record<string, unknown> | undefined)?.rpm_per_account ?? (rawConfig?.rate_limit as Record<string, unknown> | undefined)?.requests_per_minute_per_account)}
                      disabled
                      style={{ ...inputStyle, opacity: 0.7 }}
                    />
                  </div>
                </div>
              </div>

              {/* 备注 */}
              <div>
                <label style={labelStyle}>备注 / 价格说明</label>
                <input value={safeString(form.price_remark)} onChange={(e) => setForm((prev) => ({ ...prev, price_remark: e.target.value }))} style={inputStyle} placeholder="账号用途、价格、额度等备注" />
              </div>

              {/* 账号添加说明（仅 API Key / 自定义 / 手动值渠道展示通用引导） */}
              {(authMode === 'custom' || authMode === 'api_key' || authMode === 'manual_values') && accountSchema?.add_guidance && (
                <div style={{ padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', display: 'flex', flexDirection: 'column', gap: '8px' }}>
                  <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>添加方式</div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)' }}>{accountSchema.add_guidance}</div>
                </div>
              )}

              {/* 额外字段（未识别字段动态展示） */}
              {Object.keys(extraFields).length > 0 && (
                <div>
                  <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text2)', marginBottom: '8px' }}>额外字段</div>
                  <div style={grid2Style}>
                    {Object.entries(extraFields).map(([k, v]) => {
                      const sv = serializeExtraField(v)
                      const isLong = sv.length > 80 || sv.includes('\n')
                      return (
                        <div key={k} style={{ gridColumn: isLong ? '1 / -1' : undefined }}>
                          <label style={labelStyle}>{k}</label>
                          {isLong ? (
                            <textarea
                              value={sv}
                              onChange={(e) => setExtraFields((prev) => ({ ...prev, [k]: parseExtraField(prev[k], e.target.value) }))}
                              style={textareaStyle}
                              rows={3}
                            />
                          ) : (
                            <input
                              value={sv}
                              onChange={(e) => setExtraFields((prev) => ({ ...prev, [k]: parseExtraField(prev[k], e.target.value) }))}
                              style={inputStyle}
                            />
                          )}
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}

              <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                <input id="account-switch" type="checkbox" checked={form.switch !== false} onChange={(e) => setForm((prev) => ({ ...prev, switch: e.target.checked }))} />
                <label htmlFor="account-switch" style={{ color: 'var(--text)', fontSize: '14px' }}>启用账号</label>
              </div>
              <div style={{ display: 'flex', gap: '8px' }}>
                <button onClick={() => void saveAccount()} disabled={saving} style={btnPrimary}>{saving ? '保存中...' : editingUsername ? '保存修改' : '添加账号'}</button>
                <button onClick={backToList} style={btnGhost}>取消</button>
              </div>
            </div>
          </>
        ) : (
          /* ── 列表态 ── */
          <>
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
              <button onClick={startCreate} style={btnPrimary}>新增账号</button>
              <button onClick={() => { void loadAccounts() }} disabled={loading} style={btnGhost}>{loading ? '刷新中...' : '刷新'}</button>
              <button
                onClick={async () => {
                  if (!provider) return
                  setSaving(true)
                  try {
                    await checkProviderAccounts(provider.id)
                    await loadAccounts()
                  } catch (err) {
                    setError(err instanceof Error ? err.message : '检查账号失败')
                  } finally {
                    setSaving(false)
                  }
                }}
                disabled={saving}
                style={btnGhost}
              >
                检查账号
              </button>
              <button
                onClick={async () => {
                  if (!provider) return
                  setSaving(true)
                  try {
                    await clearAllProviderCooldowns(provider.id)
                    await loadAccounts()
                  } catch (err) {
                    setError(err instanceof Error ? err.message : '全部解冻失败')
                  } finally {
                    setSaving(false)
                  }
                }}
                disabled={saving || accounts.length === 0}
                style={btnGhost}
              >
                全部解冻
              </button>
              <button
                onClick={async () => {
                  if (!provider || !window.confirm('确定批量禁用当前渠道的全部账号吗？')) return
                  setSaving(true)
                  try {
                    await batchSetProviderAccountSwitch(provider.id, { switch: false })
                    await loadAccounts()
                  } catch (err) {
                    setError(err instanceof Error ? err.message : '批量禁用失败')
                  } finally {
                    setSaving(false)
                  }
                }}
                disabled={saving || accounts.length === 0}
                style={btnDanger}
              >
                批量禁用账号
              </button>
              <span style={{ fontSize: '13px', color: 'var(--text2)', marginLeft: 'auto' }}>共 {accounts.length} 个账号</span>
            </div>

            <div style={{ overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '14px' }}>
                <thead style={{ background: 'var(--bg3)', position: 'sticky', top: 0 }}>
                  <tr>
                    <th style={{ padding: '8px 12px', textAlign: 'left', fontWeight: 600 }}>用户名</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>状态</th>
                    <th style={{ padding: '8px 12px', textAlign: 'left', fontWeight: 600 }}>代理</th>
                    <th style={{ padding: '8px 12px', textAlign: 'left', fontWeight: 600 }}>冻结原因</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>开关</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {accounts.length === 0 ? (
                    <tr>
                      <td colSpan={6} style={{ padding: '24px', textAlign: 'center', color: 'var(--text2)' }}>
                        {loading ? '加载中...' : '暂无账号，点击上方按钮新增'}
                      </td>
                    </tr>
                  ) : (
                    accounts.map((a) => {
                      const badge = getAccountBadge(a)
                      const reason = shortenReason(a.cooldown_reason || a.auth_error || a.disable_reason || '')
                      const rowSaving = saving || initiating[a.username] || thawing[a.username] || refreshingAuth[a.username]
                      const materialBadges = accountAuthMaterialBadges(a)
                      const metaBadges = metadataBadges(a, accountSchema)
                      const proxyText = safeString(a.proxy_url || a.proxy)
                      return (
                        <tr key={a.username} style={{ borderBottom: '1px solid var(--border)' }}>
                          <td style={{ padding: '8px 12px', color: 'var(--text)' }}>
                            <div style={{ display: 'flex', flexDirection: 'column', gap: '3px' }}>
                              <span style={{ fontWeight: 650 }}>{a.username}</span>
                              {(materialBadges.length > 0 || metaBadges.length > 0) && (
                                <div style={{ display: 'flex', gap: '4px', flexWrap: 'wrap' }}>
                                  {materialBadges.slice(0, 3).map((item) => <span key={item} style={{ ...tagBase, fontSize: '11px', borderColor: 'var(--blue)', color: 'var(--blue)' }}>{item}</span>)}
                                  {metaBadges.map(([key, value]) => <span key={key} title={`${key}: ${value}`} style={{ ...tagBase, fontSize: '11px', borderColor: 'var(--text2)', color: 'var(--text2)' }}>{key}: {shortenReason(value, 18)}</span>)}
                                </div>
                              )}
                            </div>
                          </td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <StatusTag label={badge.label} color={badge.color} fill={a.cooldown} />
                          </td>
                          <td title={proxyText} style={{ padding: '8px 12px', color: proxyText ? 'var(--text)' : 'var(--text2)', fontSize: '13px', fontFamily: 'var(--fontM)' }}>{displayString(proxyText)}</td>
                          <td title={a.cooldown_reason || a.auth_error || a.disable_reason || ''} style={{ padding: '8px 12px', color: reason === '—' ? 'var(--text2)' : 'var(--text)', fontSize: '13px' }}>{reason}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <button
                              role="switch"
                              aria-checked={a.switch !== false}
                              onClick={async () => {
                                if (!provider) return
                                setSaving(true)
                                try {
                                  await updateProviderAccountSwitch(provider.id, a.username, a.switch === false)
                                  await loadAccounts()
                                } catch (err) {
                                  setError(err instanceof Error ? err.message : '切换账号开关失败')
                                } finally {
                                  setSaving(false)
                                }
                              }}
                              disabled={rowSaving}
                              style={{
                                width: '42px',
                                height: '24px',
                                padding: '2px',
                                border: '1px solid var(--border)',
                                borderRadius: '999px',
                                background: a.switch !== false ? 'var(--green)' : 'var(--bg3)',
                                cursor: rowSaving ? 'not-allowed' : 'pointer',
                                opacity: rowSaving ? 0.7 : 1,
                                transition: 'all 0.12s',
                              }}
                            >
                              <span style={{ display: 'block', width: '18px', height: '18px', borderRadius: '50%', background: '#fff', transform: a.switch !== false ? 'translateX(18px)' : 'translateX(0)', transition: 'transform 0.12s', boxShadow: '0 1px 2px rgba(0,0,0,0.2)' }} />
                            </button>
                          </td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <div style={{ display: 'flex', gap: '6px', justifyContent: 'center', flexWrap: 'wrap' }}>
                              <button onClick={() => startEdit(a)} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>编辑</button>
                              <button onClick={() => openTest(a.username)} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>测试</button>
                              {a.auth !== true && (
                                <button
                                  onClick={async () => {
                                    if (!provider) return
                                    setInitiating((prev) => ({ ...prev, [a.username]: true }))
                                    try {
                                      await initProviderAccount(provider.id, a.username)
                                      await loadAccounts()
                                    } catch (err) {
                                      setError(err instanceof Error ? err.message : '认证账号失败')
                                    } finally {
                                      setInitiating((prev) => ({ ...prev, [a.username]: false }))
                                    }
                                  }}
                                  disabled={rowSaving}
                                  style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}
                                >
                                  认证
                                </button>
                              )}
                              {a.cooldown && (
                                <button
                                  onClick={async () => {
                                    if (!provider) return
                                    setThawing((prev) => ({ ...prev, [a.username]: true }))
                                    try {
                                      await clearProviderAccountCooldown(provider.id, a.username)
                                      await loadAccounts()
                                    } catch (err) {
                                      setError(err instanceof Error ? err.message : '解冻账号失败')
                                    } finally {
                                      setThawing((prev) => ({ ...prev, [a.username]: false }))
                                    }
                                  }}
                                  disabled={rowSaving}
                                  style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}
                                >
                                  解冻
                                </button>
                              )}
                              {canRefreshAuth && (
                                <button
                                  onClick={async () => {
                                    if (!provider) return
                                    setRefreshingAuth((prev) => ({ ...prev, [a.username]: true }))
                                    try {
                                      await refreshProviderAccountAuth(provider.id, a.username)
                                      await loadAccounts()
                                    } catch (err) {
                                      setError(err instanceof Error ? err.message : '刷新授权失败')
                                    } finally {
                                      setRefreshingAuth((prev) => ({ ...prev, [a.username]: false }))
                                    }
                                  }}
                                  disabled={rowSaving}
                                  style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}
                                >
                                  刷新授权
                                </button>
                              )}
                              <button onClick={() => void openUsage(a.username)} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>用量</button>
                              <button
                                onClick={async () => {
                                  if (!provider || !window.confirm(`确定删除账号 ${a.username} 吗？`)) return
                                  setSaving(true)
                                  try {
                                    await deleteProviderAccount(provider.id, a.username)
                                    await loadAccounts()
                                  } catch (err) {
                                    setError(err instanceof Error ? err.message : '删除账号失败')
                                  } finally {
                                    setSaving(false)
                                  }
                                }}
                                style={{ ...btnDanger, padding: '4px 10px', fontSize: '12px' }}
                              >
                                删除
                              </button>
                            </div>
                          </td>
                        </tr>
                      )
                    })
                  )}
                </tbody>
              </table>
            </div>
          </>
        )}
      </div>

      <Modal open={usageModal !== null} title={usageModal ? `每日用量 - ${usageModal.username}` : '每日用量'} onClose={() => setUsageModal(null)} maxWidth={720}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
          {usageModal?.loading ? (
            <div style={{ color: 'var(--text2)' }}>加载中...</div>
          ) : usageModal?.error ? (
            <div style={{ color: 'var(--red)' }}>{usageModal.error}</div>
          ) : (
            <JsonPreview title="用量数据" value={usageModal?.usage ?? {}} />
          )}
          <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
            <button onClick={() => setUsageModal(null)} style={btnPrimary}>关闭</button>
          </div>
        </div>
      </Modal>

      {testModal && provider && (
        <AccountTestModal providerId={provider.id} accounts={accounts} defaultUsername={testModal.username} onRefresh={onRefresh} onClose={() => setTestModal(null)} reloadAccounts={loadAccounts} />
      )}
    </>
  )
}

type AccountTestRow = {
  model: string
  upstream: string
  display: string
  state: 'idle' | 'running' | 'ok' | 'fail'
  message: string
  statusCode?: number
  durationMs?: number
}

function AccountTestModal({
  providerId,
  accounts,
  defaultUsername,
  onRefresh,
  onClose,
  reloadAccounts,
}: {
  providerId: string
  accounts: ProviderAccount[]
  defaultUsername: string
  onRefresh?: () => void
  onClose: () => void
  reloadAccounts: () => Promise<void>
}) {
  const enabledAccounts = accounts.filter((a) => a.switch !== false)
  const accountList = enabledAccounts.length > 0 ? enabledAccounts : accounts
  const initialUsername = accountList.some((a) => a.username === defaultUsername) ? defaultUsername : (accountList[0]?.username ?? '')
  const [username, setUsername] = useState(initialUsername)
  const [testType, setTestType] = useState<'chat' | 'stream' | 'health'>('chat')
  const [rows, setRows] = useState<AccountTestRow[]>([])
  const [running, setRunning] = useState(false)
  const [loadModelsError, setLoadModelsError] = useState<string | null>(null)
  const [selectedModels, setSelectedModels] = useState<Set<string>>(new Set())
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    let cancelled = false
    setLoadModelsError(null)
    setRows([])
    setSelectedModels(new Set())
    getProviderModels(providerId)
      .then((models) => {
        if (cancelled) return
        const list = (models || []).map((m) => safeString(m.upstream_model_id || m.model_id)).filter(Boolean)
        if (list.length === 0) {
          setLoadModelsError('该渠道暂无可测试的模型（白名单为空）')
        }
        const next = list.map((model) => ({
          model,
          upstream: model,
          display: model,
          state: 'idle' as const,
          message: '',
        }))
        setRows(next)
        setSelectedModels(new Set(list))
      })
      .catch((err) => {
        if (cancelled) return
        setLoadModelsError(err instanceof Error ? err.message : '加载模型失败')
      })
    return () => {
      cancelled = true
    }
  }, [providerId])

  const updateRow = (model: string, patch: Partial<AccountTestRow>) => {
    setRows((prev) => prev.map((r) => (r.model === model ? { ...r, ...patch } : r)))
  }

  const runOne = async (model: string) => {
    if (!username) {
      window.alert('请先选择账号')
      return
    }
    updateRow(model, { state: 'running', message: '正在测试...', statusCode: undefined, durationMs: undefined })
    const start = performance.now()
    try {
      const resp = await testProviderAccounts(providerId, { username, model, test_type: testType })
      const r = (resp.results || [])[0] || {}
      const elapsed = typeof r.duration_ms === 'number' ? r.duration_ms : Math.round(performance.now() - start)
      const statusCode = typeof r.status_code === 'number' ? r.status_code : undefined
      if (r.ok) {
        updateRow(model, { state: 'ok', message: r.preview ? String(r.preview) : '可用', statusCode, durationMs: elapsed })
      } else {
        const errTxt = statusCode ? `[${statusCode}] ${safeString(r.error)}`.trim() : (safeString(r.error) || '测试失败')
        updateRow(model, { state: 'fail', message: errTxt, statusCode, durationMs: elapsed })
      }
    } catch (e) {
      const elapsed = Math.round(performance.now() - start)
      updateRow(model, { state: 'fail', message: e instanceof Error ? e.message : '测试失败', durationMs: elapsed })
    }
  }

  const runMany = async (models: string[]) => {
    if (running) return
    if (!username) {
      window.alert('请先选择账号')
      return
    }
    if (models.length === 0) {
      window.alert('请至少选择一个模型')
      return
    }
    const controller = new AbortController()
    abortRef.current = controller
    setRunning(true)
    for (const model of models) {
      if (controller.signal.aborted) break
      await runOne(model)
    }
    setRunning(false)
    abortRef.current = null
    try {
      await reloadAccounts()
      onRefresh?.()
    } catch {
      /* ignore */
    }
  }

  const stopRunning = () => {
    abortRef.current?.abort()
  }

  const toggleModel = (model: string, checked: boolean) => {
    setSelectedModels((prev) => {
      const next = new Set(prev)
      if (checked) next.add(model)
      else next.delete(model)
      return next
    })
  }

  const toggleSelectAll = (checked: boolean) => {
    setSelectedModels(checked ? new Set(rows.map((r) => r.model)) : new Set())
  }

  const checkedList = rows.map((r) => r.model).filter((m) => selectedModels.has(m))

  return (
    <Modal open onClose={() => { stopRunning(); onClose() }} title={`账号模型测试 - ${providerId}`} maxWidth={920}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
        <div style={{ display: 'flex', gap: '12px', flexWrap: 'wrap' }}>
          <div style={{ flex: 1, minWidth: 200 }}>
            <label style={labelStyle}>测试账号</label>
            <select value={username} onChange={(e) => setUsername(e.target.value)} style={selectStyle} disabled={accountList.length === 0}>
              {accountList.length === 0 ? <option value="">该渠道暂无账号</option> : accountList.map((a) => (
                <option key={a.username} value={a.username}>{a.username}{a.switch === false ? '（已禁用）' : ''}</option>
              ))}
            </select>
          </div>
          <div style={{ width: 160 }}>
            <label style={labelStyle}>测试类型</label>
            <select value={testType} onChange={(e) => setTestType(e.target.value as 'chat' | 'stream' | 'health')} style={selectStyle}>
              <option value="chat">聊天</option>
              <option value="stream">流式</option>
              <option value="health">连通性</option>
            </select>
          </div>
        </div>

        {loadModelsError ? (
          <div style={{ color: 'var(--red)', fontSize: '13px' }}>{loadModelsError}</div>
        ) : null}

        <div style={{ maxHeight: '420px', overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
            <thead style={{ background: 'var(--bg3)', position: 'sticky', top: 0, zIndex: 1 }}>
              <tr>
                <th style={{ padding: '8px 12px', textAlign: 'left', width: 40 }}>
                  <input
                    type="checkbox"
                    checked={rows.length > 0 && selectedModels.size === rows.length}
                    onChange={(e) => toggleSelectAll(e.target.checked)}
                  />
                </th>
                <th style={{ padding: '8px 12px', textAlign: 'left' }}>模型</th>
                <th style={{ padding: '8px 12px', textAlign: 'left' }}>测试结果</th>
                <th style={{ padding: '8px 12px', textAlign: 'right', width: 80 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={4} style={{ padding: '20px', textAlign: 'center', color: 'var(--text2)' }}>
                    {loadModelsError ? '请先在「模型列表」中添加模型白名单' : '加载中...'}
                  </td>
                </tr>
              ) : rows.map((r) => {
                const isRunning = r.state === 'running'
                const isOk = r.state === 'ok'
                const isFail = r.state === 'fail'
                const color = isRunning ? 'var(--text2)' : (isOk ? 'var(--green)' : isFail ? 'var(--red)' : 'var(--text2)')
                const icon = isRunning ? '⏳' : isOk ? '✓' : isFail ? '✗' : '-'
                const elapsed = r.durationMs != null ? ` · ${r.durationMs}ms` : ''
                return (
                  <tr key={r.model} style={{ borderTop: '1px solid var(--border)' }}>
                    <td style={{ padding: '8px 12px' }}>
                      <input
                        type="checkbox"
                        checked={selectedModels.has(r.model)}
                        onChange={(e) => toggleModel(r.model, e.target.checked)}
                      />
                    </td>
                    <td style={{ padding: '8px 12px', color: 'var(--text)' }}>{r.display}</td>
                    <td style={{ padding: '8px 12px', color, wordBreak: 'break-word', fontSize: '12px' }}>
                      <span style={{ marginRight: 6 }}>{icon}</span>
                      {r.message ? `${r.message}${elapsed}` : (isRunning ? '正在测试...' : '—')}
                    </td>
                    <td style={{ padding: '8px 12px', textAlign: 'right' }}>
                      <button
                        disabled={isRunning || !username}
                        onClick={() => void runOne(r.model)}
                        style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px', opacity: isRunning ? 0.6 : 1 }}
                      >
                        测试
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>

        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', borderTop: '1px solid var(--border)', paddingTop: '12px' }}>
          <div style={{ fontSize: '12px', color: 'var(--text2)' }}>
            已选 {checkedList.length}/{rows.length}
          </div>
          <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
            {running ? (
              <button onClick={stopRunning} style={btnDanger}>终止测试</button>
            ) : null}
            <button onClick={() => void runMany(checkedList)} disabled={running || rows.length === 0 || !username} style={btnPrimary}>{running ? '测试中...' : '测试勾选'}</button>
            <button onClick={() => void runMany(rows.map((r) => r.model))} disabled={running || rows.length === 0 || !username} style={btnGhost}>批量测试</button>
            <button onClick={() => { stopRunning(); onClose() }} style={btnGhost}>关闭</button>
          </div>
        </div>
      </div>
    </Modal>
  )
}

const STATS_METRICS: Array<{ metric: 'token' | 'calls' | 'modelToken' | 'successFail' | 'duration'; title: string }> = [
  { metric: 'token', title: 'Token 消耗' },
  { metric: 'calls', title: '请求次数' },
  { metric: 'modelToken', title: '模型消耗' },
  { metric: 'successFail', title: '成功 / 失败' },
  { metric: 'duration', title: '响应耗时' },
]

const STATS_RANGE_OPTIONS: Array<{ key: string; label: string; hours: number; grain: Grain }> = [
  { key: '24h', label: '近 24 小时', hours: 24, grain: 'hour' },
  { key: '7d', label: '近 7 天', hours: 24 * 7, grain: 'day' },
  { key: '30d', label: '近 30 天', hours: 24 * 30, grain: 'week' },
]

function buildStatsRange(hours: number, grain: Grain): RangeFilters {
  const end = new Date()
  const start = new Date(end.getTime() - hours * 60 * 60 * 1000)
  return { start: toDateTimeLocal(start), end: toDateTimeLocal(end), grain }
}

function ProviderStatsTab({ providerName, active }: { providerName: string; active: boolean }) {
  const [rangeKey, setRangeKey] = useState('24h')
  const [chartType, setChartType] = useState<ChartType>('bar')
  const [stats, setStats] = useState<DashboardStats | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const filters = useMemo(() => {
    const opt = STATS_RANGE_OPTIONS.find((o) => o.key === rangeKey) ?? STATS_RANGE_OPTIONS[0]
    return buildStatsRange(opt.hours, opt.grain)
  }, [rangeKey])

  const fetchStats = useCallback(async () => {
    if (!providerName) return
    setLoading(true)
    setError(null)
    try {
      const data = await getDashboardStats({
        start: datetimeToUnix(filters.start),
        end: datetimeToUnix(filters.end),
        grain: filters.grain,
        section: 'all',
        provider: providerName,
      })
      setStats(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载统计数据失败')
    } finally {
      setLoading(false)
    }
  }, [providerName, filters])

  useEffect(() => {
    if (active) void fetchStats()
  }, [active, fetchStats])

  const series = stats?.series ?? {}

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
      <div style={{ ...panelStyle, display: 'flex', gap: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
        <span style={{ fontSize: '13px', color: 'var(--text2)' }}>时间范围</span>
        <select value={rangeKey} onChange={(e) => setRangeKey(e.target.value)} style={{ ...selectStyle, width: 'auto' }}>
          {STATS_RANGE_OPTIONS.map((o) => (
            <option key={o.key} value={o.key}>{o.label}</option>
          ))}
        </select>
        <span style={{ fontSize: '13px', color: 'var(--text2)', marginLeft: '8px' }}>图表类型</span>
        <button onClick={() => setChartType('bar')} style={{ ...btnGhost, ...(chartType === 'bar' ? { borderColor: 'var(--blue)', color: 'var(--blue)', background: 'var(--tint)' } : {}) }}>柱状图</button>
        <button onClick={() => setChartType('line')} style={{ ...btnGhost, ...(chartType === 'line' ? { borderColor: 'var(--blue)', color: 'var(--blue)', background: 'var(--tint)' } : {}) }}>折线图</button>
        <button onClick={() => void fetchStats()} disabled={loading} style={{ ...btnGhost, marginLeft: 'auto' }}>{loading ? '刷新中...' : '刷新'}</button>
      </div>

      {error ? (
        <div style={{ color: 'var(--red)', padding: '16px 0' }}>
          <div style={{ fontSize: '14px' }}>{error}</div>
          <button onClick={() => void fetchStats()} style={{ ...btnGhost, marginTop: '12px' }}>重试</button>
        </div>
      ) : loading && !stats ? (
        <div style={{ color: 'var(--text2)', padding: '24px 0', fontSize: '14px' }}>正在加载...</div>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))', gap: '16px' }}>
          {STATS_METRICS.map((m) => (
            <UsageChart
              key={m.metric}
              metric={m.metric}
              scope="provider"
              series={series}
              filters={filters}
              chartType={chartType}
              title={m.title}
            />
          ))}
        </div>
      )}
    </div>
  )
}

export function UnifiedProviderModal({
  open,
  provider,
  initialTab = 'basic',
  onClose,
  onRefresh,
  onDelete,
}: {
  open: boolean
  provider: ProviderSummary | null
  initialTab?: ProviderTab
  onClose: () => void
  onRefresh?: () => void
  onDelete?: (id: string) => Promise<void>
}) {
  const [activeTab, setActiveTab] = useState<ProviderTab>(initialTab)

  // data state
  const [detail, setDetail] = useState<ProviderBaseConfig | null>(null)
  const [models, setModels] = useState<ProviderModelEntry[]>([])
  const [limitPolicy, setLimitPolicy] = useState<ProviderLimitPolicy | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // edit state
  const [enabled, setEnabled] = useState(false)
  const [remarkText, setRemarkText] = useState('')
  const [clearConvEnabled, setClearConvEnabled] = useState(false)
  const [clearConvHours, setClearConvHours] = useState(2)
  const [hcEnabled, setHcEnabled] = useState(false)
  const [hcInterval, setHcInterval] = useState(30)
  const [hcTestModel, setHcTestModel] = useState('')
  const [freezePolicyEnabled, setFreezePolicyEnabled] = useState(true)
  const [freezeRules, setFreezeRules] = useState<ProviderLimitFreezeRule[]>([])
  const [expandedFreezeRules, setExpandedFreezeRules] = useState<Set<number>>(new Set())
  const [upstreamSelectMode, setUpstreamSelectMode] = useState(false)
  const [upstreamDraftModels, setUpstreamDraftModels] = useState<ProviderModelEntry[]>([])
  const [upstreamSelected, setUpstreamSelected] = useState<Set<string>>(new Set())
  const [upstreamSearch, setUpstreamSearch] = useState('')
  const [loadingUpstreamModels, setLoadingUpstreamModels] = useState(false)

  // 真实模型探测
  const [detectLoading, setDetectLoading] = useState(false)
  const [detectResult, setDetectResult] = useState<DetectModelResult | null>(null)
  const [detectModelLabel, setDetectModelLabel] = useState('')
  // 降级探测大小：超大探测未拿到上限时验证连通性用
  const [fallbackSize, setFallbackSize] = useState<'4k' | '8k' | '16k' | '32k'>('8k')
  const FALLBACK_SIZES: Array<{ key: '4k' | '8k' | '16k' | '32k'; label: string; tokens: number }> = [
    { key: '4k', label: '4K', tokens: 4000 },
    { key: '8k', label: '8K', tokens: 8000 },
    { key: '16k', label: '16K', tokens: 16000 },
    { key: '32k', label: '32K', tokens: 32000 },
  ]

  // 渠道模型编辑态
  const [editingModel, setEditingModel] = useState<{ row: ProviderModelEntry; index: number; isNew: boolean } | null>(null)

  const isCustom = provider?.custom_channel ?? false
  const providerCategory = detail ? getProviderCategory(detail.builtin_type || '') : 0

  const [limitPolicyLoading, setLimitPolicyLoading] = useState(false)
  const [modelsLoading, setModelsLoading] = useState(false)
  void limitPolicyLoading; void modelsLoading

  const loadData = useCallback(async () => {
    if (!provider) return
    setLoading(true)
    setError(null)
    try {
      const base = await getProviderDetail(provider.id)
      // 路径不应为空：后端落库可能为空，前端按协议默认值预填，保证编辑态可见、保存即落库
      const defs = getProtocolDefaultPaths(safeString(base.protocol) || 'openai')
      setDetail({
        ...base,
        chat_path: safeString(base.chat_path).trim() || defs.chat_path,
        models_path: safeString(base.models_path).trim() || defs.models_path,
        image_path: safeString(base.image_path).trim() || defs.image_path,
        video_path: safeString(base.video_path).trim() || defs.video_path,
      })
      setModels(base.models.map((m) => buildModelRow({ model_id: m, upstream_model_id: m } as ProviderModelEntry)))
      // init edit state
      setEnabled(safeBoolean(base.enabled))
      setRemarkText(safeString(base.remark))
      const cc = base.clear_conversation
      setClearConvEnabled(safeBoolean(cc?.enabled))
      setClearConvHours(safeNumber(cc?.max_age_hours, 2))
      const hc = base.health_check
      setHcEnabled(safeBoolean(hc?.enabled))
      setHcInterval(safeNumber(hc?.interval_minutes, 30))
      setHcTestModel(safeString(hc?.test_model))

      // load models and policy independently
      setModelsLoading(true)
      setLimitPolicyLoading(true)
      getProviderModels(provider.id)
        .then((providerModels) => setModels(providerModels.length > 0 ? providerModels.map((item) => buildModelRow(item)) : base.models.map((m) => buildModelRow({ model_id: m, upstream_model_id: m } as ProviderModelEntry))))
        .catch(() => {})
        .finally(() => setModelsLoading(false))
      getProviderLimitPolicy(provider.id)
        .then((policy) => {
          setLimitPolicy(policy)
          setFreezePolicyEnabled(safeBoolean(policy.freeze_policy?.enabled))
          setFreezeRules(
            Array.isArray(policy.freeze_policy?.rules)
              ? policy.freeze_policy.rules.map((r) => ({
                  condition: (r.condition || 'status_code') as ProviderLimitFreezeRule['condition'],
                  key: safeString(r.key),
                  operator: (r.operator || '==') as ProviderLimitFreezeRule['operator'],
                  value: safeString(r.value),
                  freeze_mode: (r.freeze_mode || 'fixed_duration') as ProviderLimitFreezeRule['freeze_mode'],
                  freeze_seconds: safeNumber(r.freeze_seconds, 60),
                }))
              : []
          )
        })
        .catch(() => setLimitPolicy(defaultLimitPolicy(provider.id)))
        .finally(() => setLimitPolicyLoading(false))
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载详情失败')
    } finally {
      setLoading(false)
    }
  }, [provider])

  useEffect(() => {
    if (open) {
      setActiveTab('basic')
      void loadData()
    } else {
      setDetail(null)
      setModels([])
      setLimitPolicy(null)
      setError(null)
      setEnabled(false)
      setRemarkText('')
      setClearConvEnabled(false)
      setClearConvHours(2)
      setHcEnabled(false)
      setHcInterval(30)
      setHcTestModel('')
      setFreezePolicyEnabled(true)
      setFreezeRules([])
      setUpstreamSelectMode(false)
      setUpstreamDraftModels([])
      setUpstreamSelected(new Set())
      setUpstreamSearch('')
    }
  }, [open, initialTab, loadData])

  const handleSave = async () => {
    if (!provider || !detail || !limitPolicy) return
    setSaving(true)
    setError(null)
    try {
      if (enabled !== provider.enabled) {
        await updateProviderEnabled(provider.id, enabled)
      }

      const customPayload: Record<string, unknown> = {
        remark: remarkText.trim(),
        base_url: detail.base_url,
        protocol: detail.protocol,
        chat_path: detail.chat_path,
        models_path: detail.models_path,
        image_path: detail.image_path,
        video_path: detail.video_path,
        speech_path: detail.speech_path,
        supports_image_generation: detail.supports_image_generation,
        supports_video_generation: detail.supports_video_generation,
        supports_tts: detail.supports_tts,
        account_priority: safeNumber(detail.account_priority),
        account_weight: safeNumber(detail.account_weight),
        upstream_stream: safeBoolean(detail.upstream_stream),
        auto_update_models: safeBoolean(detail.auto_update_models),
        timeout: safeNumber(detail.timeout, 600),
        client_preset: detail.client_preset,
        billing_mode: detail.billing_mode || 'token',
        balance: detail.balance ?? {},
        rate_limit: detail.rate_limit ?? {},
        health_check: { enabled: hcEnabled, interval_minutes: hcInterval, test_model: hcTestModel || undefined },
      }

      await updateProviderCustomConfig(provider.id, customPayload)
      await updateProviderClearConversation(provider.id, clearConvEnabled, clearConvHours)

      const nextModels = models
        .map((model) => compactProviderModelRow(model))
        .filter((model) => model.upstream_model_id)
      await replaceProviderModels(provider.id, nextModels)

      const nextPolicy: ProviderLimitPolicy = {
        ...limitPolicy,
        enabled: enabled || safeBoolean(limitPolicy.enabled),
        account_rpm: safeNumber(limitPolicy.account_rpm),
        account_tpm: safeNumber(limitPolicy.account_tpm),
        model_tpm: safeNumber(limitPolicy.model_tpm),
        account_concurrent: safeNumber(limitPolicy.account_concurrent),
        cooldown_policy: {},
        freeze_policy: {
          enabled: freezePolicyEnabled,
          rules: freezeRules,
        },
      }
      await updateProviderLimitPolicy(provider.id, nextPolicy)

      onRefresh?.()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const handleDeleteProvider = async () => {
    if (!provider || !onDelete) return
    const label = provider.remark || provider.id
    if (!window.confirm(`确定删除渠道「${label}」吗？此操作不可恢复。`)) return
    setDeleting(true)
    try {
      await onDelete(provider.id)
      // 删除成功后父组件会刷新列表；这里关闭弹框
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除渠道失败')
    } finally {
      setDeleting(false)
    }
  }

  const handleFetchUpstreamModels = async () => {
    if (!provider) return
    setLoadingUpstreamModels(true)
    try {
      const data = await getProviderUpstreamModels(provider.id)
      const rawList = Array.isArray(data.upstream_models) ? data.upstream_models : []
      const list = rawList
        .map((item) => buildUpstreamModelRow(item))
        .filter((item) => safeString(item.upstream_model_id).trim())
      if (list.length === 0) {
        window.alert(rawList.length === 0 ? '上游返回了 0 个模型' : '未能解析上游模型列表')
        return
      }
      // 默认只勾选当前渠道已存在的上游模型
      const existingKeys = new Set(models.map((m) => safeString(m.upstream_model_id).trim()).filter(Boolean))
      const selectedKeys = new Set(
        list
          .map((item, index) => ({ key: modelDraftKey(item, index), upstream: safeString(item.upstream_model_id).trim() }))
          .filter(({ upstream }) => existingKeys.has(upstream))
          .map(({ key }) => key)
      )
      setUpstreamDraftModels(list)
      setUpstreamSelected(selectedKeys)
      setUpstreamSearch('')
      setUpstreamSelectMode(true)
    } catch (err) {
      window.alert(err instanceof Error ? err.message : '拉取上游模型失败')
    } finally {
      setLoadingUpstreamModels(false)
    }
  }

  const handleRefreshModels = async () => {
    if (!provider) return
    setSaving(true)
    try {
      await refreshProviderModels(provider.id)
      const nextModels = await getProviderModels(provider.id)
      setModels(nextModels.map((item) => buildModelRow(item)))
    } catch (err) {
      setError(err instanceof Error ? err.message : '刷新模型失败')
    } finally {
      setSaving(false)
    }
  }

  const handleHealthCheck = async () => {
    if (!provider) return
    setSaving(true)
    try {
      await runProviderHealthCheck(provider.id)
      window.alert('已触发健康检查，请稍后刷新查看认证状态')
    } catch (err) {
      setError(err instanceof Error ? err.message : '健康检查失败')
    } finally {
      setSaving(false)
    }
  }

  const runDetect = async (upstreamModelId: string, size: string) => {
    if (!provider || !upstreamModelId) return
    setDetectLoading(true)
    setDetectResult(null)
    setDetectModelLabel(upstreamModelId)
    try {
      const resp = await detectModel(provider.id, { upstream_model_id: upstreamModelId, fallback_size: size })
      setDetectResult(resp.results?.[0] ?? null)
    } catch (err) {
      setDetectResult({
        username: '',
        ok: false,
        detected: false,
        error_message: err instanceof Error ? err.message : '真实模型测试失败',
        duration_ms: 0,
      })
    } finally {
      setDetectLoading(false)
    }
  }

  const handleDetectRealModel = async (row: ProviderModelEntry) => {
    await runDetect(safeString(row.upstream_model_id).trim(), fallbackSize)
  }

  const tabs: Array<{ key: ProviderTab; label: string }> = [
    { key: 'basic', label: '基础配置' },
    ...(isCustom ? [{ key: 'config' as ProviderTab, label: '协议' }] : []),
    { key: 'models', label: '模型列表' },
    { key: 'limits', label: '冻结策略' },
    { key: 'accounts', label: '账号管理' },
    { key: 'stats', label: '数据统计' },
  ]

  const title = provider ? `${provider.remark}` : '渠道'
  const upstreamVisibleEntries = upstreamDraftModels
    .map((row, index) => ({ row, index }))
    .filter(({ row }) => modelMatchesSearch(row, upstreamSearch))
  const upstreamVisibleKeys = upstreamVisibleEntries.map(({ row, index }) => modelDraftKey(row, index))
  const upstreamVisibleSelectedCount = upstreamVisibleKeys.filter((key) => upstreamSelected.has(key)).length
  const confirmUpstreamSelection = () => {
    setModels(upstreamDraftModels
      .filter((row, index) => upstreamSelected.has(modelDraftKey(row, index)))
      .map((row) => compactProviderModelRow(row))
      .filter((row) => row.upstream_model_id))
    setUpstreamSelectMode(false)
    setUpstreamDraftModels([])
    setUpstreamSelected(new Set())
    setUpstreamSearch('')
  }
  const cancelUpstreamSelection = () => {
    setUpstreamSelectMode(false)
    setUpstreamDraftModels([])
    setUpstreamSelected(new Set())
    setUpstreamSearch('')
  }
  const setVisibleUpstreamSelection = (checked: boolean) => {
    setUpstreamSelected((prev) => {
      const next = new Set(prev)
      upstreamVisibleKeys.forEach((key) => checked ? next.add(key) : next.delete(key))
      return next
    })
  }

  return (
    <Modal
      open={open}
      title={`${title} - ${tabs.find((t) => t.key === activeTab)?.label ?? ''}`}
      onClose={onClose}
      maxWidth={1180}
      footer={
        <>
          {error && !loading && <div style={{ padding: '10px 14px', marginBottom: '12px', background: 'rgba(251, 113, 133, 0.1)', border: '1px solid var(--red)', borderRadius: 'var(--radius)', fontSize: '14px', color: 'var(--red)' }}>{error}</div>}
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '10px' }}>
            <button
              onClick={() => void handleDeleteProvider()}
              disabled={deleting || saving || loading}
              style={{ ...btnDanger, opacity: (deleting || saving || loading) ? 0.6 : 1 }}
            >
              {deleting ? '删除中...' : '删除渠道'}
            </button>
            <div style={{ display: 'flex', gap: '10px' }}>
              <button onClick={() => { void loadData() }} disabled={loading || saving} style={btnGhost}>{loading ? '刷新中...' : '刷新'}</button>
              <button onClick={onClose} disabled={saving} style={btnGhost}>取消</button>
              <button onClick={() => void handleSave()} disabled={saving || loading} style={btnPrimary}>{saving ? '保存中...' : '保存'}</button>
            </div>
          </div>
        </>
      }
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        {/* tab bar */}
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', borderBottom: '1px solid var(--border)', paddingBottom: '12px' }}>
          {tabs.map((tab) => (
            <button
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              style={{
                ...btnGhost,
                borderColor: activeTab === tab.key ? 'var(--blue)' : 'var(--border)',
                color: activeTab === tab.key ? 'var(--blue)' : 'var(--text)',
                background: activeTab === tab.key ? 'var(--tint)' : 'transparent',
              }}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {loading ? (
          <div style={{ color: 'var(--text2)', padding: '24px 0', fontSize: '14px' }}>正在加载...</div>
        ) : !detail ? (
          <div style={{ color: 'var(--red)', padding: '16px 0' }}>
            <div style={{ fontSize: '14px' }}>{error || '数据不可用'}</div>
            <button onClick={() => void loadData()} style={{ ...btnGhost, marginTop: '12px' }}>重试</button>
          </div>
        ) : (
          <>
            {/* 基础配置 */}
            {activeTab === 'basic' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
                <div>
                  <label style={labelStyle}>渠道名称</label>
                  <input value={remarkText} onChange={(e) => setRemarkText(e.target.value)} placeholder="给渠道起个名字" style={inputStyle} />
                </div>
                <div style={{ ...panelStyle, display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>启用渠道</span>
                  <button onClick={() => setEnabled((v) => !v)} style={{ ...btnPrimary, background: enabled ? 'var(--green)' : 'var(--text2)', borderColor: enabled ? 'var(--green)' : 'var(--text2)' }}>{enabled ? '已启用' : '已禁用'}</button>
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: providerCategory !== 2 ? 'repeat(4, 1fr)' : 'repeat(3, 1fr)', gap: '12px' }}>
                  <div>
                    <label style={labelStyle}>账号优先级</label>
                    <input type="number" value={String(detail.account_priority ?? 0)} onChange={(e) => setDetail((prev) => prev ? { ...prev, account_priority: e.target.value === '' ? 0 : Number(e.target.value) } : prev)} style={inputStyle} />
                  </div>
                  <div>
                    <label style={labelStyle}>账号权重</label>
                    <input type="number" value={String(detail.account_weight ?? 0)} onChange={(e) => setDetail((prev) => prev ? { ...prev, account_weight: e.target.value === '' ? 0 : Number(e.target.value) } : prev)} style={inputStyle} />
                  </div>
                  <div>
                    <label style={labelStyle}>计费方式</label>
                    <select value={safeString(detail.billing_mode) || 'token'} onChange={(e) => setDetail((prev) => prev ? { ...prev, billing_mode: e.target.value } : prev)} style={selectStyle}>
                      <option value="token">按 Token 计费</option>
                      <option value="request">按请求计费</option>
                    </select>
                  </div>
                  {providerCategory !== 2 && (
                    <div>
                      <label style={labelStyle}>客户端伪装</label>
                      <select value={safeString(detail.client_preset) || 'none'} onChange={(e) => setDetail((prev) => prev ? { ...prev, client_preset: e.target.value } : prev)} style={selectStyle}>
                        {CLIENT_PRESET_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>{opt.label}</option>
                        ))}
                      </select>
                    </div>
                  )}
                </div>

                <SectionBlock title="健康检查" action={<button onClick={handleHealthCheck} disabled={saving} style={btnGhost}>立即执行</button>}>
                  <div style={{ ...panelStyle, display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px', alignItems: 'end' }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', minHeight: '42px' }}>
                      <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>启用健康检查</span>
                      <button onClick={() => setHcEnabled((v) => !v)} style={{ ...btnPrimary, padding: '5px 12px', background: hcEnabled ? 'var(--green)' : 'var(--text2)', borderColor: hcEnabled ? 'var(--green)' : 'var(--text2)' }}>{hcEnabled ? '开' : '关'}</button>
                    </div>
                    <div>
                      <label style={labelStyle}>检查间隔（分钟）</label>
                      <input type="number" value={hcInterval} onChange={(e) => setHcInterval(safeNumber(e.target.value, 30))} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>测试模型</label>
                      <input value={hcTestModel} onChange={(e) => setHcTestModel(e.target.value)} placeholder="留空使用默认" style={inputStyle} />
                    </div>
                  </div>
                </SectionBlock>

                {!isCustom && (
                  <SectionBlock title="会话清理">
                    <div style={{ ...panelStyle, display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '12px', alignItems: 'end' }}>
                      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', minHeight: '42px' }}>
                        <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>启用自动清理</span>
                        <button onClick={() => setClearConvEnabled((v) => !v)} style={{ ...btnPrimary, padding: '5px 12px', background: clearConvEnabled ? 'var(--green)' : 'var(--text2)', borderColor: clearConvEnabled ? 'var(--green)' : 'var(--text2)' }}>{clearConvEnabled ? '开' : '关'}</button>
                      </div>
                      <div>
                        <label style={labelStyle}>最大保留小时数</label>
                        <input type="number" value={clearConvHours} onChange={(e) => setClearConvHours(safeNumber(e.target.value, 2))} style={inputStyle} />
                      </div>
                    </div>
                  </SectionBlock>
                )}
              </div>
            )}

            {/* 渠道配置 */}
            {activeTab === 'config' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
                <SectionBlock title={providerCategory > 0 ? '渠道配置（协议类参数只读）' : '协议配置'}>
                  <div style={grid2Style}>
                    <div>
                      <label style={labelStyle}>渠道地址</label>
                      <input value={safeString(detail.base_url)} onChange={(e) => setDetail((prev) => prev ? { ...prev, base_url: e.target.value } : prev)} style={inputStyle} disabled={providerCategory > 0} />
                    </div>
                    <div>
                      <label style={labelStyle}>协议</label>
                      <select value={safeString(detail.protocol) || 'openai'} onChange={(e) => setDetail((prev) => {
                        if (!prev) return prev
                        const next = e.target.value
                        const defs = getProtocolDefaultPaths(next)
                        const apply = (key: 'chat_path' | 'models_path' | 'image_path' | 'video_path') =>
                          isPathDefaultOrEmpty(prev[key], key) ? defs[key] : prev[key]
                        return {
                          ...prev,
                          protocol: next,
                          chat_path: apply('chat_path'),
                          models_path: apply('models_path'),
                          image_path: apply('image_path'),
                          video_path: apply('video_path'),
                        }
                      })} style={selectStyle} disabled={providerCategory > 0}>
                        {PROTOCOL_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>{opt.label}</option>
                        ))}
                        {detail.protocol && !PROTOCOL_OPTIONS.some((o) => o.value === detail.protocol) && (
                          <option value={detail.protocol}>{detail.protocol}</option>
                        )}
                      </select>
                    </div>
                    <div>
                      <label style={labelStyle}>超时（秒）</label>
                      <input type="number" value={String(detail.timeout ?? 600)} onChange={(e) => setDetail((prev) => prev ? { ...prev, timeout: e.target.value === '' ? 600 : Number(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                  </div>
                  {providerCategory === 0 && (
                    <>
                      <div style={grid2Style}>
                        <div>
                          <label style={labelStyle}>聊天路径</label>
                          <input value={safeString(detail.chat_path)} onChange={(e) => setDetail((prev) => prev ? { ...prev, chat_path: e.target.value } : prev)} style={inputStyle} />
                        </div>
                        <div>
                          <label style={labelStyle}>模型列表路径</label>
                          <input value={safeString(detail.models_path)} onChange={(e) => setDetail((prev) => prev ? { ...prev, models_path: e.target.value } : prev)} style={inputStyle} />
                        </div>
                        <div>
                          <label style={labelStyle}>图片生成路径</label>
                          <input value={safeString(detail.image_path)} onChange={(e) => setDetail((prev) => prev ? { ...prev, image_path: e.target.value } : prev)} style={inputStyle} />
                        </div>
                        <div>
                          <label style={labelStyle}>视频生成路径</label>
                          <input value={safeString(detail.video_path)} onChange={(e) => setDetail((prev) => prev ? { ...prev, video_path: e.target.value } : prev)} style={inputStyle} />
                        </div>
                      </div>
                      <div style={{ ...panelStyle, display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: '4px' }}>
                        <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>流式转发</span>
                        <button onClick={() => setDetail((prev) => prev ? { ...prev, upstream_stream: !prev.upstream_stream } : prev)} style={{ ...btnPrimary, background: detail.upstream_stream ? 'var(--green)' : 'var(--text2)', borderColor: detail.upstream_stream ? 'var(--green)' : 'var(--text2)' }}>{detail.upstream_stream ? '开' : '关'}</button>
                      </div>
                    </>
                  )}
                </SectionBlock>
              </div>
            )}

            {/* 模型列表 */}
            {activeTab === 'models' && (
              upstreamSelectMode ? (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                  <div style={{ ...panelStyle, display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }}>
                    <input value={upstreamSearch} onChange={(e) => setUpstreamSearch(e.target.value)} placeholder="搜索上游模型 / 模型 ID" style={{ ...inputStyle, flex: '1 1 260px' }} />
                    <button onClick={() => setVisibleUpstreamSelection(true)} disabled={upstreamVisibleKeys.length === 0} style={btnGhost}>全选</button>
                    <button onClick={() => setVisibleUpstreamSelection(false)} disabled={upstreamVisibleKeys.length === 0} style={btnGhost}>全取消</button>
                    <span style={{ fontSize: '13px', color: 'var(--text2)', marginLeft: 'auto' }}>已选 {upstreamSelected.size} / {upstreamDraftModels.length}，当前筛选 {upstreamVisibleSelectedCount} / {upstreamVisibleKeys.length}</span>
                    <button onClick={confirmUpstreamSelection} style={btnPrimary}>确认</button>
                    <button onClick={cancelUpstreamSelection} style={btnGhost}>取消</button>
                  </div>
                  <ProviderModelTable
                    entries={upstreamVisibleEntries}
                    emptyText="没有匹配的上游模型"
                    selectable
                    selected={upstreamSelected}
                    onToggleSelected={(key, checked) => setUpstreamSelected((prev) => {
                      const next = new Set(prev)
                      if (checked) next.add(key)
                      else next.delete(key)
                      return next
                    })}
                    onDeleteRow={(_, index) => {
                      setUpstreamDraftModels((prev) => prev.filter((__, i) => i !== index))
                      setUpstreamSelected((prev) => {
                        const next = new Set(prev)
                        next.delete(modelDraftKey(upstreamDraftModels[index], index))
                        return next
                      })
                    }}
                  />
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                  <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }}>
                    <button onClick={() => setEditingModel({ row: buildModelRow(), index: -1, isNew: true })} style={btnPrimary}>新增模型</button>
                    <button onClick={() => void handleFetchUpstreamModels()} disabled={loadingUpstreamModels} style={btnGhost}>{loadingUpstreamModels ? '拉取中...' : '获取上游模型'}</button>
                    <button onClick={() => void handleRefreshModels()} disabled={saving} style={btnGhost}>刷新并重载</button>
                    <button onClick={() => setModels([])} disabled={saving} style={btnDanger}>清空列表</button>
                    <label style={{ display: 'flex', alignItems: 'center', gap: '4px', fontSize: '12px', color: 'var(--text2)', cursor: 'pointer', marginLeft: 'auto' }}>
                      <input type="checkbox" checked={!!detail.auto_update_models} onChange={(e) => setDetail((prev) => prev ? { ...prev, auto_update_models: e.target.checked } : prev)} />
                      定时更新
                    </label>
                    <span style={{ fontSize: '13px', color: 'var(--text2)' }}>共 {models.length} 个模型</span>
                  </div>
                  <ProviderModelTable
                    entries={models.map((row, index) => ({ row, index }))}
                    emptyText="暂无模型，请新增或从上游获取"
                    onEditRow={(row, index) => setEditingModel({ row, index, isNew: false })}
                    onDetectModel={handleDetectRealModel}
                    onDeleteRow={async (model, index) => {
                      if (!provider || !safeString(model.upstream_model_id).trim()) {
                        setModels((prev) => prev.filter((_, i) => i !== index))
                        return
                      }
                      try {
                        await deleteProviderModel(provider.id, safeString(model.upstream_model_id).trim())
                        setModels((prev) => prev.filter((_, i) => i !== index))
                      } catch (err) {
                        setError(err instanceof Error ? err.message : '删除模型失败')
                      }
                    }}
                  />
                </div>
              )
            )}

            {/* 限制策略 */}
            {activeTab === 'limits' && limitPolicy && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
                <SectionBlock title="速率限制">
                  <div style={grid2Style}>
                    <div>
                      <label style={labelStyle}>每账号 RPM</label>
                      <input type="number" value={String(limitPolicy.account_rpm)} onChange={(e) => setLimitPolicy((prev) => prev ? { ...prev, account_rpm: safeNumber(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>每账号 TPM</label>
                      <input type="number" value={String(limitPolicy.account_tpm)} onChange={(e) => setLimitPolicy((prev) => prev ? { ...prev, account_tpm: safeNumber(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>每模型 TPM</label>
                      <input type="number" value={String(limitPolicy.model_tpm)} onChange={(e) => setLimitPolicy((prev) => prev ? { ...prev, model_tpm: safeNumber(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>每账号并发</label>
                      <input type="number" value={String(limitPolicy.account_concurrent)} onChange={(e) => setLimitPolicy((prev) => prev ? { ...prev, account_concurrent: safeNumber(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                  </div>
                </SectionBlock>

                <SectionBlock title="冻结策略" action={<button onClick={() => setFreezeRules((prev) => { const next = [...prev, { condition: 'status_code' as const, key: '', operator: '==' as const, value: '429', freeze_mode: 'fixed_duration' as const, freeze_seconds: 60 }]; setExpandedFreezeRules((s) => new Set([...s, prev.length])); return next; })} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>添加规则</button>}>
                  <div style={{ ...panelStyle, display: 'flex', flexDirection: 'column', gap: '10px' }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>启用冻结策略</span>
                      <button onClick={() => setFreezePolicyEnabled((v) => !v)} style={{ ...btnPrimary, padding: '5px 12px', background: freezePolicyEnabled ? 'var(--green)' : 'var(--text2)', borderColor: freezePolicyEnabled ? 'var(--green)' : 'var(--text2)' }}>{freezePolicyEnabled ? '开' : '关'}</button>
                    </div>
                    {freezeRules.length === 0 && (
                      <div style={{ fontSize: '13px', color: 'var(--text2)', textAlign: 'center', padding: '8px' }}>暂无冻结规则</div>
                    )}
                    {freezeRules.map((rule, idx) => {
                      const expanded = expandedFreezeRules.has(idx)
                      const summary = freezeRuleSummary(rule)
                      return (
                        <div key={idx} style={{ display: 'flex', flexDirection: 'column', gap: '8px', padding: '10px', background: 'var(--bg3)', borderRadius: 'var(--radius)', border: '1px solid var(--border)' }}>
                          <div
                            role="button"
                            onClick={() => setExpandedFreezeRules((prev) => {
                              const next = new Set(prev)
                              if (next.has(idx)) next.delete(idx)
                              else next.add(idx)
                              return next
                            })}
                            style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', cursor: 'pointer', userSelect: 'none' }}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', minWidth: 0, flex: 1 }}>
                              <span style={{ color: 'var(--text2)', fontSize: '12px', flexShrink: 0 }}>{expanded ? '▾' : '▸'}</span>
                              <span style={{ fontSize: '13px', fontWeight: 600, color: 'var(--textH)' }}>规则 {idx + 1}</span>
                              {!expanded && <span style={{ color: 'var(--text2)', fontSize: '13px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{summary}</span>}
                            </div>
                            <button
                              onClick={(e) => { e.stopPropagation(); setFreezeRules((prev) => prev.filter((_, i) => i !== idx)) }}
                              style={{ ...btnDanger, padding: '3px 8px', fontSize: '12px' }}
                            >删除</button>
                          </div>
                          {!expanded && (
                            <div style={{ fontSize: '12px', color: 'var(--text2)' }}>{summary}</div>
                          )}
                          {expanded && (
                            <div style={grid2Style}>
                              <div>
                                <label style={labelStyle}>触发条件</label>
                                <select value={rule.condition} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => {
                                  if (i !== idx) return item
                                  const condition = e.target.value as ProviderLimitFreezeRule['condition']
                                  // 切换条件时重置无关字段，避免脏数据导致后端校验失败
                                  if (condition === 'exception') return { ...item, condition, key: '', operator: '' as ProviderLimitFreezeRule['operator'], value: '' }
                                  if (condition === 'error_type') return { ...item, condition, key: '', operator: (item.operator || '==') as ProviderLimitFreezeRule['operator'], value: item.value || 'upstream_incomplete_stream' }
                                  if (condition === 'status_code') return { ...item, condition, key: '', operator: (item.operator || '==') as ProviderLimitFreezeRule['operator'], value: item.value || '429' }
                                  return { ...item, condition, operator: (item.operator || '==') as ProviderLimitFreezeRule['operator'] }
                                }))} style={selectStyle}>
                                  <option value="status_code">状态码</option>
                                  <option value="headers">响应头</option>
                                  <option value="exception">异常</option>
                                  <option value="error_type">错误类型</option>
                                </select>
                              </div>
                              {rule.condition !== 'exception' && (
                                <div>
                                  <label style={labelStyle}>比较运算</label>
                                  <select value={rule.operator} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, operator: e.target.value as ProviderLimitFreezeRule['operator'] } : item))} style={selectStyle}>
                                    <option value="==">等于 (==)</option>
                                    <option value="!=">不等于 (!=)</option>
                                    <option value="<=">小于等于 (≤)</option>
                                    <option value=">=">大于等于 (≥)</option>
                                    <option value="<">小于 (&lt;)</option>
                                    <option value=">">大于 (&gt;)</option>
                                    <option value="exists">存在</option>
                                  </select>
                                </div>
                              )}
                              {rule.condition === 'headers' && (
                                <div>
                                  <label style={labelStyle}>匹配字段</label>
                                  <input value={rule.key} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, key: e.target.value } : item))} placeholder="header 名" style={inputStyle} />
                                </div>
                              )}
                              {rule.condition === 'status_code' && (
                                <div>
                                  <label style={labelStyle}>匹配值</label>
                                  <input value={rule.value} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, value: e.target.value } : item))} placeholder="如 429" style={inputStyle} />
                                </div>
                              )}
                              {rule.condition === 'headers' && (
                                <div>
                                  <label style={labelStyle}>匹配值</label>
                                  <input value={rule.value} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, value: e.target.value } : item))} placeholder="如 429" style={inputStyle} />
                                </div>
                              )}
                              {rule.condition === 'error_type' && (
                                <div>
                                  <label style={labelStyle}>错误码</label>
                                  <input value={rule.value} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, value: e.target.value } : item))} placeholder="如 upstream_incomplete_stream" list="freeze-error-code-options" style={inputStyle} />
                                  <datalist id="freeze-error-code-options">
                                    <option value="upstream_incomplete_stream" />
                                    <option value="upstream_incomplete_usage" />
                                    <option value="upstream_empty_non_stream_response" />
                                  </datalist>
                                </div>
                              )}
                              <div>
                                <label style={labelStyle}>冻结方式</label>
                                <select value={rule.freeze_mode} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, freeze_mode: e.target.value as ProviderLimitFreezeRule['freeze_mode'] } : item))} style={selectStyle}>
                                  <option value="fixed_duration">固定时长冻结</option>
                                  <option value="account_daily">账号当日不可用</option>
                                  <option value="account_model_daily">账号-模型当日不可用</option>
                                  <option value="account_model_fixed">账号-模型固定时长冻结</option>
                                  <option value="account_model_weekly">账号-模型本周内不可用</option>
                                  <option value="account_model_monthly">账号-模型本月内不可用</option>
                                  <option value="account_permanent">账号永久冻结</option>
                                </select>
                              </div>
                              {FREEZE_MODES_WITH_SECONDS.includes(rule.freeze_mode) && (
                                <div>
                                  <label style={labelStyle}>冻结秒数</label>
                                  <input type="number" value={String(rule.freeze_seconds)} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, freeze_seconds: safeNumber(e.target.value, 60) } : item))} style={inputStyle} />
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                </SectionBlock>
              </div>
            )}

            {/* 账号管理 */}
            {activeTab === 'accounts' && (
              <AccountsTab provider={provider} active={open && activeTab === 'accounts'} onRefresh={onRefresh} />
            )}

            {/* 数据统计 */}
            {activeTab === 'stats' && (
              <ProviderStatsTab providerName={provider?.name ?? ''} active={open && activeTab === 'stats'} />
            )}
          </>
        )}
      </div>

      {/* 真实模型探测结果 */}
      <Modal
        open={detectLoading || detectResult !== null}
        title={`真实模型测试 · ${detectModelLabel}`}
        onClose={() => { if (!detectLoading) { setDetectResult(null) } }}
        maxWidth={620}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: '14px' }}>
          {detectLoading ? (
            <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text2)' }}>
              正在发送超大消息体探测实际上下文长度，可能需要数秒…
            </div>
          ) : detectResult ? (
            <>
              <div style={{ display: 'flex', gap: '24px', flexWrap: 'wrap' }}>
                <div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '4px' }}>声称上下文</div>
                  <div style={{ fontSize: '18px', fontWeight: 700, color: 'var(--text)' }}>
                    {detectResult.declared_limit ? `${detectResult.declared_limit.toLocaleString()} tokens` : '未知（无 metadata）'}
                  </div>
                </div>
                <div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '4px' }}>实际上下文</div>
                  <div style={{ fontSize: '18px', fontWeight: 800, color: detectResult.detected ? 'var(--green, #10b981)' : 'var(--red, #ef4444)' }}>
                    {detectResult.actual_limit ? `${detectResult.actual_limit.toLocaleString()} tokens` : '未能解析'}
                  </div>
                </div>
                <div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '4px' }}>耗时</div>
                  <div style={{ fontSize: '16px', fontWeight: 600, color: 'var(--text)' }}>{detectResult.duration_ms} ms</div>
                </div>
              </div>

              {detectResult.username && (
                <div style={{ fontSize: '13px', color: 'var(--text2)' }}>探测账号：<span style={{ color: 'var(--text)' }}>{detectResult.username}</span></div>
              )}

              {detectResult.matched_models && detectResult.matched_models.length > 0 && (
                <div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '6px' }}>可能匹配的真实模型（context_length ±2%）</div>
                  <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap' }}>
                    {detectResult.matched_models.map((m) => (
                      <span key={m} style={{ padding: '3px 10px', fontSize: '12px', color: 'var(--text)', background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: '999px' }}>{m}</span>
                    ))}
                  </div>
                </div>
              )}

              {detectResult.error_message && (
                <div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '6px' }}>上游报错原文</div>
                  <pre style={{ margin: 0, padding: '10px', maxHeight: '180px', overflow: 'auto', fontSize: '12px', color: 'var(--text)', background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{detectResult.error_message}</pre>
                </div>
              )}

              {/* 降级验证：超大探测未拿到上限时，用「确定能处理」的正常大小再试一次，确认模型是否可用 */}
              {detectResult.fallback && (
                <div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '6px' }}>降级验证（探测失败后用可处理的真实大小复测）</div>
                  {detectResult.fallback.ok ? (
                    <>
                      <div style={{ padding: '8px 12px', fontSize: '13px', color: 'var(--green, #10b981)', background: 'color-mix(in srgb, var(--green, #10b981) 10%, transparent)', border: '1px solid color-mix(in srgb, var(--green, #10b981) 30%, var(--border))', borderRadius: 'var(--radius)' }}>
                        ✓ 该模型能正常处理约 {detectResult.fallback.target_tokens.toLocaleString()} tokens 的请求（耗时 {detectResult.fallback.duration_ms} ms），模型可用。
                      </div>
                      {detectResult.fallback.sample && (
                        <pre style={{ margin: '8px 0 0', padding: '10px', maxHeight: '120px', overflow: 'auto', fontSize: '12px', color: 'var(--text2)', background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{detectResult.fallback.sample}</pre>
                      )}
                    </>
                  ) : (
                    <>
                      <div style={{ padding: '8px 12px', fontSize: '13px', color: 'var(--red, #ef4444)', background: 'color-mix(in srgb, var(--red, #ef4444) 10%, transparent)', border: '1px solid color-mix(in srgb, var(--red, #ef4444) 30%, var(--border))', borderRadius: 'var(--radius)' }}>
                        ✗ 降级请求（约 {detectResult.fallback.target_tokens.toLocaleString()} tokens）仍失败，模型可能不可用。
                      </div>
                      {detectResult.fallback.error_message && (
                        <pre style={{ margin: '8px 0 0', padding: '10px', maxHeight: '120px', overflow: 'auto', fontSize: '12px', color: 'var(--text)', background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{detectResult.fallback.error_message}</pre>
                      )}
                    </>
                  )}
                </div>
              )}

              {detectResult.declared_limit && detectResult.actual_limit && detectResult.declared_limit !== detectResult.actual_limit && (
                <div style={{ padding: '8px 12px', fontSize: '13px', color: 'var(--red, #ef4444)', background: 'color-mix(in srgb, var(--red, #ef4444) 10%, transparent)', border: '1px solid color-mix(in srgb, var(--red, #ef4444) 30%, var(--border))', borderRadius: 'var(--radius)' }}>
                  ⚠ 声称 {detectResult.declared_limit.toLocaleString()} 与实际 {detectResult.actual_limit.toLocaleString()} 不一致，该渠道可能存在模型映射/套壳。
                </div>
              )}
              {detectResult.declared_limit && detectResult.actual_limit && detectResult.declared_limit === detectResult.actual_limit && (
                <div style={{ padding: '8px 12px', fontSize: '13px', color: 'var(--green, #10b981)', background: 'color-mix(in srgb, var(--green, #10b981) 10%, transparent)', border: '1px solid color-mix(in srgb, var(--green, #10b981) 30%, var(--border))', borderRadius: 'var(--radius)' }}>
                  ✓ 声称与实际上下文长度一致。
                </div>
              )}
            </>
          ) : null}
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '10px', borderTop: '1px solid var(--border)', paddingTop: '12px', flexWrap: 'wrap' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' }}>
              <span style={{ fontSize: '12px', color: 'var(--text2)' }}>降级探测大小</span>
              {FALLBACK_SIZES.map((s) => (
                <button
                  key={s.key}
                  onClick={() => setFallbackSize(s.key)}
                  disabled={detectLoading}
                  style={{
                    padding: '3px 10px', fontSize: '12px', borderRadius: 'var(--radius)', cursor: detectLoading ? 'not-allowed' : 'pointer',
                    color: fallbackSize === s.key ? '#fff' : 'var(--text)',
                    background: fallbackSize === s.key ? 'var(--blue, #3b82f6)' : 'var(--bg2)',
                    border: '1px solid var(--border)',
                    opacity: detectLoading ? 0.6 : 1,
                  }}
                  title={`探测失败时用约 ${s.tokens.toLocaleString()} tokens 复测`}
                >{s.label}</button>
              ))}
              {detectResult && detectModelLabel && (
                <button
                  onClick={() => void runDetect(detectModelLabel, fallbackSize)}
                  disabled={detectLoading}
                  style={{ ...btnGhost, padding: '4px 10px', opacity: detectLoading ? 0.6 : 1 }}
                >重新测试</button>
              )}
            </div>
            <button onClick={() => setDetectResult(null)} disabled={detectLoading} style={btnGhost}>关闭</button>
          </div>
        </div>
      </Modal>

      {/* 渠道模型编辑态 */}
      <ModelEditorModal
        open={editingModel !== null}
        row={editingModel?.row ?? null}
        isNew={editingModel?.isNew ?? false}
        onClose={() => setEditingModel(null)}
        onSave={(draft) => {
          const compact = compactProviderModelRow(draft)
          if (editingModel?.isNew) {
            setModels((prev) => [...prev, compact])
          } else if (editingModel && editingModel.index >= 0) {
            setModels((prev) => prev.map((item, i) => i === editingModel.index ? compact : item))
          }
          setEditingModel(null)
        }}
      />
    </Modal>
  )
}

const PROTOCOL_OPTIONS = [
  { value: 'openai', label: 'OpenAI' },
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'responses', label: 'Responses' },
  { value: 'gemini', label: 'Gemini' },
]

// 各协议的默认路径。来源：providers/custom.py 与各内置 provider 的 setdefault 默认值。
// 注意：gemini 的聊天地址是按 {model}:generateContent 动态拼接的（见 gemini_proto.py），
// 没有固定 chat_path，故留空；其余协议四个路径均预填，避免空值依赖后端补。
const PROTOCOL_DEFAULT_PATHS: Record<string, { chat_path: string; models_path: string; image_path: string; video_path: string }> = {
  openai: { chat_path: '/v1/chat/completions', models_path: '/v1/models', image_path: '/v1/images/generations', video_path: '/v1/videos/generations' },
  anthropic: { chat_path: '/v1/messages', models_path: '/v1/models', image_path: '/v1/images/generations', video_path: '/v1/videos/generations' },
  responses: { chat_path: '/v1/responses', models_path: '/v1/models', image_path: '/v1/images/generations', video_path: '/v1/videos/generations' },
  gemini: { chat_path: '', models_path: '/v1beta/models', image_path: '/v1/images/generations', video_path: '/v1/videos/generations' },
}

function getProtocolDefaultPaths(protocol: string | null | undefined) {
  return PROTOCOL_DEFAULT_PATHS[safeString(protocol).toLowerCase()] || PROTOCOL_DEFAULT_PATHS.openai
}

// 判断某路径值是否"等同于空或某协议的默认值"——切换协议时，仅当当前值是旧协议默认或空时才自动套用新协议默认，避免覆盖用户自定义。
function isPathDefaultOrEmpty(value: string | null | undefined, key: 'chat_path' | 'models_path' | 'image_path' | 'video_path'): boolean {
  const v = safeString(value).trim()
  if (!v) return true
  for (const def of Object.values(PROTOCOL_DEFAULT_PATHS)) {
    if (safeString(def[key]).trim() === v) return true
  }
  return false
}

const CLIENT_PRESET_OPTIONS = [
  { value: 'none', label: '无 (none)' },
  { value: 'claude-code', label: 'Claude Code' },
  { value: 'codex-cli', label: 'Codex CLI' },
  { value: 'opencode', label: 'OpenCode' },
  { value: 'cursor', label: 'Cursor' },
  { value: 'cline', label: 'Cline' },
  { value: 'roo-code', label: 'Roo Code' },
  { value: 'gemini-cli', label: 'Gemini CLI' },
]

// category: 1 = CustomProvider 继承（可改超时/定时更新/客户端伪装/兼容模式）
// category: 2 = BaseProvider 直接继承（可改超时/定时更新）
const BUILTIN_TYPE_OPTIONS = [
  { value: '', label: '自定义', category: 0 },
  { value: 'hhhl', label: 'HHHL', category: 1 },
  { value: 'kimi-ai', label: 'Kimi AI', category: 1 },
  { value: 'cloudflare', label: 'Cloudflare Workers AI', category: 1 },
  { value: 'edgeone-ai', label: 'EdgeOne AI', category: 1 },
  { value: 'copilot', label: 'GitHub Copilot', category: 1 },
  { value: 'codex', label: 'OpenAI Codex', category: 1 },
  { value: 'atomcode', label: 'Atomcode (AtomGit)', category: 1 },
  { value: 'codebuddy', label: 'CodeBuddy (Tencent)', category: 1 },
  { value: 'qwen', label: '通义千问', category: 2 },
  { value: 'xiaomi', label: '小米 AI', category: 2 },
  { value: 'eaichat', label: '中国电信 EAI', category: 2 },
  { value: 'jiekou', label: 'Jiekou AI', category: 2 },
  { value: 'zenmux', label: 'Zenmux AI', category: 2 },
  { value: 'puter', label: 'Puter AI', category: 2 },
  { value: 'gemini', label: 'Google Gemini', category: 2 },
  { value: 'tabbit', label: 'Tabbit AI', category: 2 },
  { value: 'mimocode-free', label: 'MiMoCode Free', category: 2 },
  { value: 'qoder', label: 'Qoder AI', category: 2 },
]

// 判断渠道类别：0=自定义，1=CustomProvider继承，2=BaseProvider继承
function getProviderCategory(builtinType: string): number {
  if (!builtinType) return 0
  return BUILTIN_TYPE_OPTIONS.find((o) => o.value === builtinType)?.category ?? 0
}

// 下拉菜单图标
const BUILTIN_ICONS: Record<string, React.ReactNode> = {
  'hhhl': <><circle cx="12" cy="12" r="10"/><path d="M8 14s1.5 2 4 2 4-2 4-2"/><line x1="9" y1="9" x2="9.01" y2="9"/><line x1="15" y1="9" x2="15.01" y2="9"/></>,
  'kimi-ai': <><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></>,
  'cloudflare': <><path d="M18 10h-1.26A8 8 0 109 20h9a5 5 0 000-10z"/></>,
  'edgeone-ai': <><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 014 10 15.3 15.3 0 01-4 10 15.3 15.3 0 01-4-10 15.3 15.3 0 014-10z"/></>,
  'mimocode-free': <><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></>,
  'copilot': <><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></>,
  'codex': <><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></>,
  'atomcode': <><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/></>,
  'codebuddy': <><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></>,
  'qwen': <><path d="M4 19.5A2.5 2.5 0 016.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 014 19.5v-15A2.5 2.5 0 016.5 2z"/></>,
  'xiaomi': <><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M9 9h6v6H9z"/></>,
  'gemini': <><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></>,
  'qoder': <><path d="M12 2l3 6 6 1-4.5 4 1 6L12 16l-5.5 3 1-6L3 9l6-1z"/></>,
  '__default': <><rect x="2" y="2" width="20" height="20" rx="3"/><path d="M7 7h10M7 12h10M7 17h6"/></>,
}
const BUILTIN_COLORS: Record<string, string> = {
  'hhhl': '#f43f5e',
  'kimi-ai': '#3b82f6',
  'cloudflare': '#f59e0b',
  'edgeone-ai': '#06b6d4',
  'mimocode-free': '#8b5cf6',
  'copilot': '#10b981',
  'codex': '#10b981',
  'atomcode': '#6366f1',
  'codebuddy': '#0ea5e9',
  'qwen': '#ec4899',
  'xiaomi': '#f97316',
  'gemini': '#a78bfa',
  'qoder': '#22c55e',
}

// 下拉菜单项组件
function DropdownItem({ icon, label, color, badge, onClick }: {
  icon: React.ReactNode
  label: string
  color: string
  badge?: string
  onClick: () => void
}) {
  const [hovered, setHovered] = useState(false)
  return (
    <div
      onClick={onClick}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      style={{
        padding: '7px 12px',
        cursor: 'pointer',
        fontSize: '13px',
        color: 'var(--text)',
        display: 'flex',
        alignItems: 'center',
        gap: '10px',
        background: hovered ? 'var(--bg2, #f5f5f5)' : 'transparent',
        transition: 'background 0.1s',
      }}
    >
      <span style={{ width: 18, height: 18, display: 'inline-flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0 }}>
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">{icon}</svg>
      </span>
      <span style={{ flex: 1 }}>{label}</span>
      {badge && <span style={{ fontSize: '11px', color: 'var(--text2)', background: 'var(--bg2)', padding: '1px 6px', borderRadius: '10px' }}>{badge}</span>}
    </div>
  )
}

// ==================== 快捷添加弹窗 ====================

function QuickAddModal({
  open,
  onClose,
  onDetected,
}: {
  open: boolean
  onClose: () => void
  onDetected: (preset: { base_url: string; accounts: Array<{ api_key?: string; password?: string; username?: string }>; remark: string }) => void
}) {
  const [raw, setRaw] = useState('')
  const [detecting, setDetecting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open) {
      setRaw('')
      setDetecting(false)
      setError(null)
    }
  }, [open])

  const handleDetect = async () => {
    if (!raw.trim()) return
    setDetecting(true)
    setError(null)
    try {
      const result = await detectCustomProvider(raw.trim())
      const duplicates = result.duplicate_providers as Array<Record<string, string>> | undefined
      if (duplicates && duplicates.length > 0) {
        setError(`已存在相同地址的渠道: ${duplicates.map((d) => d.remark || d.name).join(', ')}`)
        return
      }
      onDetected({
        base_url: String(result.base_url || ''),
        accounts: (result.accounts as Array<Record<string, string>> || []).map((a) => ({
          api_key: a.password || a.api_key || a.key,
          username: a.username,
        })),
        remark: String(result.remark || ''),
      })
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '识别失败')
    } finally {
      setDetecting(false)
    }
  }

  return (
    <Modal open={open} title="快捷添加" onClose={onClose} maxWidth={720}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        <div style={{ fontSize: '13px', color: 'var(--text2)', lineHeight: 1.6 }}>
          粘贴上游地址和 API Key，自动识别并创建渠道。支持以下格式：
          <div style={{ marginTop: '6px', padding: '8px 12px', background: 'var(--bg2)', borderRadius: 'var(--radius)', fontFamily: 'var(--fontM)', fontSize: '12px', whiteSpace: 'pre-wrap' }}>
{`• URL + API Key（每行一个）
   https://api.example.com
   sk-xxx
   sk-yyy

• JSON 对象
   {"url":"https://...","key":"sk-..."}

• JSON 数组（批量导入）
   [{"url":"https://...","key":"sk-..."}]`}
          </div>
        </div>
        <div>
          <textarea
            value={raw}
            onChange={(e) => setRaw(e.target.value)}
            placeholder={'https://api.example.com\nsk-xxx\nsk-yyy'}
            style={{ ...inputStyle, minHeight: '120px', resize: 'vertical', fontFamily: 'var(--fontM)', fontSize: '13px' }}
          />
        </div>
        {error && (
          <div style={{ padding: '10px 14px', background: 'rgba(251, 113, 133, 0.1)', border: '1px solid var(--red)', borderRadius: 'var(--radius)', fontSize: '13px', color: 'var(--red)' }}>
            {error}
          </div>
        )}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px' }}>
          <button onClick={onClose} disabled={detecting} style={btnGhost}>取消</button>
          <button onClick={() => void handleDetect()} disabled={detecting || !raw.trim()} style={btnPrimary}>
            {detecting ? '识别中...' : '识别'}
          </button>
        </div>
      </div>
    </Modal>
  )
}

function CreateCustomProviderModal({
  open,
  onClose,
  onCreated,
  initialBuiltinType = '',
  presetData,
}: {
  open: boolean
  onClose: () => void
  onCreated: () => void
  initialBuiltinType?: string
  presetData?: { base_url?: string; accounts?: Array<{ api_key?: string; username?: string }>; remark?: string; protocol?: string | null; chat_path?: string | null; models_path?: string | null; image_path?: string | null; video_path?: string | null; timeout?: number; client_preset?: string; upstream_stream?: boolean; auto_update_models?: boolean; account_priority?: number; account_weight?: number; models?: string[] } | null
}) {
  const category: number = getProviderCategory(initialBuiltinType)
  const builtinLabel = BUILTIN_TYPE_OPTIONS.find((o) => o.value === initialBuiltinType)?.label || initialBuiltinType

  type CreateAccount = { username: string; api_key: string; account_id: string; proxy: string; priority: number; weight: number }
  const emptyAccount = (): CreateAccount => ({ username: '', api_key: '', account_id: '', proxy: '', priority: 0, weight: 1 })

  const [form, setForm] = useState({
    remark: '',
    protocol: 'openai',
    base_url: '',
    chat_path: '/v1/chat/completions',
    models_path: '/v1/models',
    image_path: '/v1/images/generations',
    video_path: '/v1/videos/generations',
    timeout: 600,
    client_preset: 'none',
    upstream_stream: true,
    auto_update_models: true,
    account_priority: 0,
    account_weight: 0,
  })
  const [accounts, setAccounts] = useState<CreateAccount[]>([emptyAccount()])
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [modelRows, setModelRows] = useState<ProviderModelEntry[]>([])
  const [upstreamSelectMode, setUpstreamSelectMode] = useState(false)
  const [upstreamDraftModels, setUpstreamDraftModels] = useState<ProviderModelEntry[]>([])
  const [upstreamSelected, setUpstreamSelected] = useState<Set<string>>(new Set())
  const [upstreamSearch, setUpstreamSearch] = useState('')
  const [loadingPreview, setLoadingPreview] = useState(false)
  const [showAdvanced, setShowAdvanced] = useState(true)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [activeTab, setActiveTab] = useState<'basic' | 'config' | 'models' | 'accounts'>('basic')
  const [editingModel, setEditingModel] = useState<{ row: ProviderModelEntry; index: number; isNew: boolean } | null>(null)

  const defaultForm = {
    remark: '', protocol: 'openai', base_url: '',
    chat_path: '/v1/chat/completions', models_path: '/v1/models', image_path: '/v1/images/generations', video_path: '/v1/videos/generations',
    timeout: 600, client_preset: 'none', upstream_stream: true, auto_update_models: true,
    account_priority: 0, account_weight: 0,
  }

  useEffect(() => {
    if (!open) {
      setForm(defaultForm)
      setAccounts([emptyAccount()])
      setError(null)
      setSaving(false)
      setModelRows([])
      setUpstreamSelectMode(false)
      setUpstreamDraftModels([])
      setUpstreamSelected(new Set())
      setUpstreamSearch('')
      setLoadingPreview(false)
      setShowAdvanced(false)
      setActiveTab('basic')
    } else if (presetData) {
      const proto = presetData.protocol || 'openai'
      const defs = getProtocolDefaultPaths(proto)
      setForm({
        ...defaultForm,
        remark: presetData.remark || '',
        base_url: presetData.base_url || '',
        protocol: proto,
        chat_path: presetData.chat_path || defs.chat_path,
        models_path: presetData.models_path || defs.models_path,
        image_path: presetData.image_path || defs.image_path,
        video_path: presetData.video_path || defs.video_path,
        timeout: presetData.timeout ?? 600,
        client_preset: presetData.client_preset || 'none',
        upstream_stream: presetData.upstream_stream ?? true,
        auto_update_models: presetData.auto_update_models ?? true,
        account_priority: presetData.account_priority ?? 0,
        account_weight: presetData.account_weight ?? 0,
      })
      setAccounts(presetData.accounts?.map((a) => ({ username: a.username || '', api_key: a.api_key || '', account_id: a.username || '', proxy: '', priority: 0, weight: 1 })) || [emptyAccount()])
      setModelRows((presetData.models || []).map((model) => buildUpstreamModelRow(model)))
    } else if (initialBuiltinType) {
      const opt = BUILTIN_TYPE_OPTIONS.find((o) => o.value === initialBuiltinType)
      if (opt) {
        setForm({ ...defaultForm, remark: opt.label || initialBuiltinType })
      }
    }
  }, [open])

  // 加载代理池列表
  useEffect(() => {
    if (open) {
      getProxies().then(setProxies).catch(() => setProxies([]))
    }
  }, [open])

  const updateForm = (patch: Partial<typeof form>) => setForm((p) => ({ ...p, ...patch }))

  // 切换协议：仅当路径为空或为某协议默认值时，才自动套用新协议的默认路径，避免覆盖用户自定义。
  const changeProtocol = (next: string) => setForm((p) => {
    const defs = getProtocolDefaultPaths(next)
    const apply = (key: 'chat_path' | 'models_path' | 'image_path' | 'video_path') =>
      isPathDefaultOrEmpty(p[key], key) ? defs[key] : p[key]
    return {
      ...p,
      protocol: next,
      chat_path: apply('chat_path'),
      models_path: apply('models_path'),
      image_path: apply('image_path'),
      video_path: apply('video_path'),
    }
  })

  const toggleStyle = (active: boolean): React.CSSProperties => ({
    ...btnPrimary,
    background: active ? 'var(--green)' : 'var(--text2)',
    borderColor: active ? 'var(--green)' : 'var(--text2)',
    padding: '5px 12px',
  })

  const handleFetchModels = async () => {
    if (!form.base_url.trim() || !form.protocol) return
    const firstKey = accounts.find((a) => a.api_key.trim())?.api_key.trim()
    setLoadingPreview(true)
    setError(null)
    try {
      const data = await previewCustomProviderModels({
        protocol: form.protocol,
        base_url: form.base_url.trim(),
        accounts: firstKey ? [{ api_key: firstKey }] : [],
      })
      const upstreamItems = Array.isArray(data.upstream_models) ? data.upstream_models : []
      const fallbackItems = Array.isArray(data.models) ? data.models : []
      const list = (upstreamItems.length > 0 ? upstreamItems : fallbackItems)
        .map((item) => buildUpstreamModelRow(item))
        .filter((item) => safeString(item.upstream_model_id).trim())
      if (list.length === 0) {
        window.alert('上游返回了 0 个模型')
        return
      }
      // 默认只勾选当前列表中已存在的上游模型
      const existingKeys = new Set(modelRows.map((m) => safeString(m.upstream_model_id).trim()).filter(Boolean))
      const selectedKeys = new Set(
        list
          .map((item, index) => ({ key: modelDraftKey(item, index), upstream: safeString(item.upstream_model_id).trim() }))
          .filter(({ upstream }) => existingKeys.has(upstream))
          .map(({ key }) => key)
      )
      setUpstreamDraftModels(list)
      setUpstreamSelected(selectedKeys)
      setUpstreamSearch('')
      setUpstreamSelectMode(true)
    } catch (err) {
      window.alert(err instanceof Error ? err.message : '拉取上游模型失败')
    } finally {
      setLoadingPreview(false)
    }
  }

  const handleSave = async () => {
    if (!form.remark.trim()) {
      setError('渠道名称不能为空')
      return
    }
    // 自定义渠道需要 base_url
    if (category === 0 && !form.base_url.trim()) {
      setError('渠道地址不能为空')
      return
    }
    setSaving(true)
    setError(null)
    try {
      await createCustomProvider({
        builtin_type: initialBuiltinType || undefined,
        remark: form.remark.trim(),
        ...(category === 0 ? {
          protocol: form.protocol,
          base_url: form.base_url.trim(),
          chat_path: form.chat_path.trim() || undefined,
          models_path: form.models_path.trim() || undefined,
          image_path: form.image_path.trim() || undefined,
          video_path: form.video_path.trim() || undefined,
          upstream_stream: form.upstream_stream,
        } : {}),
        timeout: form.timeout,
        auto_update_models: form.auto_update_models,
        ...(category !== 2 ? { client_preset: form.client_preset } : {}),
        account_priority: form.account_priority,
        account_weight: form.account_weight,
        accounts: (() => {
          const saveAuthMode = getChannelAuthMode(initialBuiltinType, initialBuiltinType)
          if (saveAuthMode === 'device_auth') return []
          const hasCred = (a: CreateAccount) => a.api_key.trim() || (saveAuthMode === 'cloudflare' && a.username.trim()) || (saveAuthMode === 'manual_values' && a.username.trim())
          return accounts.filter(hasCred).map((a, i) => {
            const username = a.username.trim() || `key-${i + 1}`
            const base: Record<string, unknown> = {
              username,
              ...(a.proxy.trim() ? { proxy: a.proxy.trim() } : {}),
              priority: a.priority,
              weight: a.weight,
            }
            if (saveAuthMode === 'password_login') {
              base.password = a.api_key.trim()
            } else if (saveAuthMode === 'cloudflare') {
              base.api_key = a.api_key.trim()
              base.account_id = a.username.trim()
            } else {
              base.api_key = a.api_key.trim()
            }
            return base
          })
        })(),
        models: modelRows.map((row) => compactProviderModelRow(row)).filter((row) => row.upstream_model_id),
      })
      await onCreated()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建渠道失败')
    } finally {
      setSaving(false)
    }
  }

  const modalTitle = category > 0 ? `新增渠道 · ${builtinLabel}` : '新增渠道'
  const upstreamVisibleEntries = upstreamDraftModels
    .map((row, index) => ({ row, index }))
    .filter(({ row }) => modelMatchesSearch(row, upstreamSearch))
  const upstreamVisibleKeys = upstreamVisibleEntries.map(({ row, index }) => modelDraftKey(row, index))
  const upstreamVisibleSelectedCount = upstreamVisibleKeys.filter((key) => upstreamSelected.has(key)).length
  const confirmUpstreamSelection = () => {
    setModelRows(upstreamDraftModels
      .filter((row, index) => upstreamSelected.has(modelDraftKey(row, index)))
      .map((row) => compactProviderModelRow(row))
      .filter((row) => row.upstream_model_id))
    setUpstreamSelectMode(false)
    setUpstreamDraftModels([])
    setUpstreamSelected(new Set())
    setUpstreamSearch('')
  }
  const cancelUpstreamSelection = () => {
    setUpstreamSelectMode(false)
    setUpstreamDraftModels([])
    setUpstreamSelected(new Set())
    setUpstreamSearch('')
  }
  const setVisibleUpstreamSelection = (checked: boolean) => {
    setUpstreamSelected((prev) => {
      const next = new Set(prev)
      upstreamVisibleKeys.forEach((key) => checked ? next.add(key) : next.delete(key))
      return next
    })
  }

  const tabs: Array<{ key: 'basic' | 'config' | 'models' | 'accounts'; label: string }> = [
    { key: 'basic', label: '基础配置' },
    { key: 'config', label: '渠道配置' },
    { key: 'models', label: '模型列表' },
    { key: 'accounts', label: '账号管理' },
  ]

  return (
    <Modal open={open} title={`${modalTitle} - ${tabs.find((t) => t.key === activeTab)?.label ?? ''}`} onClose={onClose} maxWidth={1180}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        {/* tab bar */}
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', borderBottom: '1px solid var(--border)', paddingBottom: '12px' }}>
          {tabs.map((tab) => (
            <button
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              style={{
                ...btnGhost,
                borderColor: activeTab === tab.key ? 'var(--blue)' : 'var(--border)',
                color: activeTab === tab.key ? 'var(--blue)' : 'var(--text)',
                background: activeTab === tab.key ? 'var(--tint)' : 'transparent',
              }}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {/* 基础配置 */}
        {activeTab === 'basic' && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            <div>
              <label style={labelStyle}>渠道名称 *</label>
              <input value={form.remark} onChange={(e) => updateForm({ remark: e.target.value })} placeholder="给渠道起个名字" style={inputStyle} />
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: '12px' }}>
              <div>
                <label style={labelStyle}>账号优先级</label>
                <input type="number" value={String(form.account_priority)} onChange={(e) => updateForm({ account_priority: Number(e.target.value) || 0 })} style={inputStyle} />
              </div>
              <div>
                <label style={labelStyle}>账号权重</label>
                <input type="number" value={String(form.account_weight)} onChange={(e) => updateForm({ account_weight: Number(e.target.value) || 0 })} style={inputStyle} />
              </div>
            </div>
          </div>
        )}

        {/* 渠道配置 — 自定义渠道显示完整字段，内置渠道只显示可修改字段 */}
        {activeTab === 'config' && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
            <SectionBlock title={category > 0 ? '渠道配置（协议类参数只读）' : '协议配置'}>
              {category === 0 ? (
                <>
                  <div style={grid2Style}>
                    <div>
                      <label style={labelStyle}>渠道地址 *</label>
                      <input value={form.base_url} onChange={(e) => updateForm({ base_url: e.target.value })} placeholder="https://api.openai.com" style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>协议</label>
                      <select value={form.protocol} onChange={(e) => changeProtocol(e.target.value)} style={selectStyle}>
                        {PROTOCOL_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>{opt.label}</option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label style={labelStyle}>超时（秒）</label>
                      <input type="number" value={String(form.timeout)} onChange={(e) => updateForm({ timeout: e.target.value === '' ? 600 : Number(e.target.value) })} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>客户端伪装</label>
                      <select value={form.client_preset} onChange={(e) => updateForm({ client_preset: e.target.value })} style={selectStyle}>
                        {CLIENT_PRESET_OPTIONS.map((opt) => (
                          <option key={opt.value} value={opt.value}>{opt.label}</option>
                        ))}
                      </select>
                    </div>
                  </div>
                  <div onClick={() => setShowAdvanced((v) => !v)} style={{ cursor: 'pointer', fontSize: '12px', color: 'var(--blue)', marginTop: '4px', userSelect: 'none' }}>
                    {showAdvanced ? '▾ 收起路径配置' : '▸ 路径配置'}
                  </div>
                  {showAdvanced && (
                    <div style={grid2Style}>
                      <div><label style={labelStyle}>聊天路径</label><input value={form.chat_path} onChange={(e) => updateForm({ chat_path: e.target.value })} placeholder="/v1/chat/completions" style={inputStyle} /></div>
                      <div><label style={labelStyle}>模型列表路径</label><input value={form.models_path} onChange={(e) => updateForm({ models_path: e.target.value })} placeholder="/v1/models" style={inputStyle} /></div>
                      <div><label style={labelStyle}>图片生成路径</label><input value={form.image_path} onChange={(e) => updateForm({ image_path: e.target.value })} placeholder="留空使用默认" style={inputStyle} /></div>
                      <div><label style={labelStyle}>视频生成路径</label><input value={form.video_path} onChange={(e) => updateForm({ video_path: e.target.value })} placeholder="留空使用默认" style={inputStyle} /></div>
                    </div>
                  )}
                  <div style={{ ...panelStyle, display: 'flex', gap: '16px', flexWrap: 'wrap', marginTop: '4px' }}>
                    <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>流式转发</span>
                    <button onClick={() => updateForm({ upstream_stream: !form.upstream_stream })} style={toggleStyle(form.upstream_stream)}>{form.upstream_stream ? '开' : '关'}</button>
                  </div>
                </>
              ) : (
                <>
                  <div style={grid2Style}>
                    <div>
                      <label style={labelStyle}>超时（秒）</label>
                      <input type="number" value={String(form.timeout)} onChange={(e) => updateForm({ timeout: e.target.value === '' ? 600 : Number(e.target.value) })} style={inputStyle} />
                    </div>
                    {category === 1 && (
                      <div>
                        <label style={labelStyle}>客户端伪装</label>
                        <select value={form.client_preset} onChange={(e) => updateForm({ client_preset: e.target.value })} style={selectStyle}>
                          {CLIENT_PRESET_OPTIONS.map((opt) => (
                            <option key={opt.value} value={opt.value}>{opt.label}</option>
                          ))}
                        </select>
                      </div>
                    )}
                  </div>
                </>
              )}
            </SectionBlock>
          </div>
        )}

        {/* 模型列表 */}
        {activeTab === 'models' && (
          upstreamSelectMode ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <div style={{ ...panelStyle, display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
                <input value={upstreamSearch} onChange={(e) => setUpstreamSearch(e.target.value)} placeholder="搜索上游模型 / 模型 ID" style={{ ...inputStyle, flex: '1 1 260px' }} />
                <button onClick={() => setVisibleUpstreamSelection(true)} disabled={upstreamVisibleKeys.length === 0} style={btnGhost}>全选</button>
                <button onClick={() => setVisibleUpstreamSelection(false)} disabled={upstreamVisibleKeys.length === 0} style={btnGhost}>全取消</button>
                <span style={{ fontSize: '13px', color: 'var(--text2)', marginLeft: 'auto' }}>已选 {upstreamSelected.size} / {upstreamDraftModels.length}，当前筛选 {upstreamVisibleSelectedCount} / {upstreamVisibleKeys.length}</span>
                <button onClick={confirmUpstreamSelection} style={btnPrimary}>确认</button>
                <button onClick={cancelUpstreamSelection} style={btnGhost}>取消</button>
              </div>
              <ProviderModelTable
                entries={upstreamVisibleEntries}
                emptyText="没有匹配的上游模型"
                selectable
                selected={upstreamSelected}
                onToggleSelected={(key, checked) => setUpstreamSelected((prev) => {
                  const next = new Set(prev)
                  if (checked) next.add(key)
                  else next.delete(key)
                  return next
                })}
                onDeleteRow={(_, index) => {
                  const key = modelDraftKey(upstreamDraftModels[index], index)
                  setUpstreamDraftModels((prev) => prev.filter((__, i) => i !== index))
                  setUpstreamSelected((prev) => {
                    const next = new Set(prev)
                    next.delete(key)
                    return next
                  })
                }}
              />
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
                <button onClick={() => setEditingModel({ row: buildModelRow(), index: -1, isNew: true })} style={btnPrimary}>新增模型</button>
                <button onClick={() => void handleFetchModels()} disabled={loadingPreview || (category === 0 && !form.base_url.trim())} style={btnGhost}>
                  {loadingPreview ? '拉取中...' : '拉取上游模型'}
                </button>
                <label style={{ display: 'flex', alignItems: 'center', gap: '4px', fontSize: '12px', color: 'var(--text2)', cursor: 'pointer', marginLeft: 'auto' }}>
                  <input type="checkbox" checked={form.auto_update_models} onChange={(e) => updateForm({ auto_update_models: e.target.checked })} />
                  定时更新
                </label>
                <span style={{ fontSize: '13px', color: 'var(--text2)' }}>共 {modelRows.length} 个模型</span>
              </div>
              <ProviderModelTable
                entries={modelRows.map((row, index) => ({ row, index }))}
                emptyText={loadingPreview ? '正在拉取模型...' : '点击「拉取上游模型」获取可用模型列表，或手动新增模型'}
                onEditRow={(row, index) => setEditingModel({ row, index, isNew: false })}
                onDeleteRow={(_, index) => setModelRows((prev) => prev.filter((__, i) => i !== index))}
              />
            </div>
          )
        )}

        {/* 账号管理 */}
        {activeTab === 'accounts' && (() => {
          const createAuthMode = getChannelAuthMode(initialBuiltinType, initialBuiltinType)
          const createWebsiteUrl = PROVIDER_WEBSITE_URLS[initialBuiltinType]
          const createDocGuide = PROVIDER_DOC_GUIDE[initialBuiltinType]

          // 凭证字段标签随渠道类型变化
          const credLabel =
            createAuthMode === 'cloudflare' ? 'API Token'
            : createAuthMode === 'password_login' ? '登录密码'
            : 'API Key'
          const credPlaceholder =
            createAuthMode === 'cloudflare' ? 'Cloudflare API Token'
            : createAuthMode === 'password_login' ? '登录密码'
            : 'sk-...'
          // 用户名标签
          const usernameLabel =
            createAuthMode === 'cloudflare' ? 'Account ID'
            : createAuthMode === 'password_login' ? '用户名 / 邮箱'
            : '账户名（Key 标识）'
          const usernamePlaceholder =
            createAuthMode === 'cloudflare' ? 'Cloudflare Account ID'
            : createAuthMode === 'password_login' ? '登录用户名 / 邮箱'
            : '留空自动生成（如 key-1）'

          return (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
              {/* Cloudflare：文档指引 */}
              {createAuthMode === 'cloudflare' && createDocGuide && (
                <div style={{ padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', display: 'flex', flexDirection: 'column', gap: '6px' }}>
                  <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>如何获取参数</div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)' }}>{createDocGuide}</div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)' }}>文档地址待补充</div>
                </div>
              )}

              {/* 用户名密码渠道：打开网站 */}
              {createAuthMode === 'password_login' && createWebsiteUrl && (
                <div style={{ padding: '12px 14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', display: 'flex', gap: '8px', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap' }}>
                  <div>
                    <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>获取登录凭据</div>
                    <div style={{ fontSize: '12px', color: 'var(--text2)', marginTop: '3px' }}>点击打开渠道官网登录后，填写下方用户名 / 密码。</div>
                  </div>
                  <button onClick={() => window.open(createWebsiteUrl, '_blank', 'noopener')} style={btnGhost}>打开网站 ↗</button>
                </div>
              )}

              {/* device_code 渠道：创建时不录入账号 */}
              {createAuthMode === 'device_auth' ? (
                <div style={{ padding: '16px 14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', display: 'flex', flexDirection: 'column', gap: '6px' }}>
                  <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)' }}>账号授权</div>
                  <div style={{ fontSize: '12px', color: 'var(--text2)' }}>该渠道通过网页授权获取凭据。请先创建渠道，创建完成后进入渠道详情的「账号」页点击「开始授权」完成登录。</div>
                </div>
              ) : (
                <SectionBlock title="账号管理" action={
                  <button onClick={() => setAccounts((prev) => [...prev, emptyAccount()])} style={btnGhost}>添加账号</button>
                }>
                  {accounts.length === 0 ? (
                    <div style={{ ...panelStyle, color: 'var(--text2)', textAlign: 'center', fontSize: '13px' }}>点击「添加账号」添加 {credLabel}</div>
                  ) : (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
                      {accounts.map((acc, idx) => (
                        <div key={idx} style={{ ...panelStyle, display: 'flex', flexDirection: 'column', gap: '8px' }}>
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                            <span style={{ fontSize: '12px', fontWeight: 600, color: 'var(--text2)' }}>账号 {idx + 1}</span>
                            <button onClick={() => setAccounts((prev) => prev.filter((_, i) => i !== idx))} style={{ ...btnGhost, padding: '2px 8px', fontSize: '12px', color: 'var(--red)' }}>删除</button>
                          </div>
                          <div style={grid2Style}>
                            <div>
                              <label style={labelStyle}>{usernameLabel}</label>
                              <input
                                value={acc.username}
                                onChange={(e) => setAccounts((prev) => prev.map((a, i) => i === idx ? { ...a, username: e.target.value } : a))}
                                placeholder={usernamePlaceholder}
                                style={inputStyle}
                              />
                            </div>
                            <div>
                              <label style={labelStyle}>{credLabel}</label>
                              <input
                                value={acc.api_key}
                                onChange={(e) => setAccounts((prev) => prev.map((a, i) => i === idx ? { ...a, api_key: e.target.value } : a))}
                                placeholder={credPlaceholder}
                                type="password"
                                style={inputStyle}
                              />
                            </div>
                            <div>
                              <label style={labelStyle}>代理</label>
                              <select
                                value={acc.proxy}
                                onChange={(e) => setAccounts((prev) => prev.map((a, i) => i === idx ? { ...a, proxy: e.target.value } : a))}
                                style={selectStyle}
                              >
                                <option value="">不使用代理</option>
                                {proxies.map((proxy) => (
                                  <option key={proxy.id} value={proxy.id}>{proxy.name || proxy.id}</option>
                                ))}
                              </select>
                            </div>
                            <div>
                              <label style={labelStyle}>优先级</label>
                              <input
                                type="number"
                                value={String(acc.priority)}
                                onChange={(e) => setAccounts((prev) => prev.map((a, i) => i === idx ? { ...a, priority: Number(e.target.value) || 0 } : a))}
                                style={inputStyle}
                              />
                            </div>
                            <div>
                              <label style={labelStyle}>权重</label>
                              <input
                                type="number"
                                value={String(acc.weight)}
                                onChange={(e) => setAccounts((prev) => prev.map((a, i) => i === idx ? { ...a, weight: Number(e.target.value) || 1 } : a))}
                                style={inputStyle}
                              />
                            </div>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </SectionBlock>
              )}
            </div>
          )
        })()}

        {error && <div style={{ padding: '10px 14px', background: 'rgba(251, 113, 133, 0.1)', border: '1px solid var(--red)', borderRadius: 'var(--radius)', fontSize: '13px', color: 'var(--red)' }}>{error}</div>}

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', borderTop: '1px solid var(--border)', paddingTop: '16px' }}>
          <button onClick={onClose} disabled={saving} style={btnGhost}>取消</button>
          <button onClick={() => void handleSave()} disabled={saving || !form.remark.trim()} style={btnPrimary}>{saving ? '创建中...' : '创建渠道'}</button>
        </div>
      </div>

      {/* 渠道模型编辑态 */}
      <ModelEditorModal
        open={editingModel !== null}
        row={editingModel?.row ?? null}
        isNew={editingModel?.isNew ?? false}
        onClose={() => setEditingModel(null)}
        onSave={(draft) => {
          const compact = compactProviderModelRow(draft)
          if (editingModel?.isNew) {
            setModelRows((prev) => [...prev, compact])
          } else if (editingModel && editingModel.index >= 0) {
            setModelRows((prev) => prev.map((item, i) => i === editingModel.index ? compact : item))
          }
          setEditingModel(null)
        }}
      />
    </Modal>
  )
}

function ProviderCard({
  provider,
  isLoading,
  onToggle,
  onDelete,
  onDetail,
  onCopy,
}: {
  provider: ProviderSummary
  isLoading: boolean
  onToggle: (id: string, enabled: boolean) => void
  onDelete: (id: string) => void
  onDetail: (provider: ProviderSummary) => void
  onCopy: (provider: ProviderSummary) => void
}) {
  const status = getProviderStatus(provider)
  const statusColor = getStatusColor(status)
  const title = provider.remark || '未命名渠道'

  const accountStats = [
    { label: '账号', value: provider.account_count ?? 0, tone: 'default' as const },
    { label: '已认证', value: provider.auth_account_count ?? 0, tone: 'green' as const },
    { label: '冻结', value: provider.cooldown_account_count ?? 0, tone: 'yellow' as const },
    { label: '停用', value: provider.disabled_account_count ?? 0, tone: (provider.disabled_account_count ?? 0) > 0 ? ('red' as const) : ('muted' as const) },
  ]

  return (
    <div
      style={{
        background: 'var(--surface)',
        border: '1px solid var(--border)',
        borderRadius: 'var(--radiusL)',
        boxShadow: 'var(--shadow)',
        overflow: 'hidden',
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      <div
        style={{
          padding: '18px 20px',
          borderBottom: '1px solid var(--border)',
          background: 'linear-gradient(135deg, var(--surface2) 0%, var(--surface) 100%)',
        }}
      >
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '12px' }}>
          <div style={{ minWidth: 0 }}>
            <div
              style={{
                fontSize: '16px',
                fontWeight: 750,
                color: status === 'disabled' || status === 'error' ? 'var(--text2)' : 'var(--textH)',
                marginBottom: '4px',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {title}
              {status === 'disabled' && (
                <span style={{ fontSize: '12px', color: 'var(--red)', fontWeight: 500, marginLeft: '8px' }}>已禁用</span>
              )}
            </div>
          </div>
          <StatusTag label={getStatusLabel(status)} color={statusColor} />
        </div>
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center', marginTop: '10px' }}>
          <span style={{ ...tagBase, fontSize: '12px' }}>
            {formatProviderType(provider)}
          </span>
          {!provider.custom_channel && provider.builtin_type && (
            <BuiltinTypeTag builtinType={provider.builtin_type} />
          )}
          {provider.base_url && (
            <a
              href={provider.base_url}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => e.stopPropagation()}
              title={provider.base_url}
              onMouseEnter={(e) => {
                e.currentTarget.style.color = 'var(--accent)'
                e.currentTarget.style.textDecoration = 'underline'
              }}
              onMouseLeave={(e) => {
                e.currentTarget.style.color = 'var(--text2)'
                e.currentTarget.style.textDecoration = 'none'
              }}
              style={{
                fontSize: '13px',
                color: 'var(--text2)',
                fontFamily: 'var(--fontM)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                minWidth: 0,
                textDecoration: 'none',
                cursor: 'pointer',
                transition: 'color 0.15s ease',
              }}
            >
              {provider.base_url}
            </a>
          )}
        </div>
      </div>

      <div style={{ padding: '16px 20px', display: 'flex', flexDirection: 'column', gap: '12px', flex: 1 }}>
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(4, 1fr)',
            gap: '8px',
            padding: '12px',
            background: 'var(--bg2)',
            borderRadius: 'var(--radius)',
            border: '1px solid var(--border)',
          }}
        >
          {accountStats.map((stat) => (
            <div key={stat.label} style={{ textAlign: 'center' }}>
              <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '2px' }}>{stat.label}</div>
              <div style={{ fontSize: '16px', fontWeight: 700, color: stat.tone === 'default' ? 'var(--textH)' : stat.tone === 'muted' ? 'var(--text2)' : `var(--${stat.tone})` }}>
                {formatNumber(stat.value)}
              </div>
            </div>
          ))}
        </div>
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            fontSize: '12px',
            color: 'var(--text2)',
          }}
        >
          <span>模型 {formatNumber(getProviderModelsCount(provider))}</span>
          <span>更新 {formatTime(getProviderUpdatedAt(provider))}</span>
        </div>
      </div>

      <div
        style={{
          padding: '14px 20px',
          borderTop: '1px solid var(--border)',
          background: 'var(--bg2)',
          display: 'flex',
          gap: '8px',
          flexWrap: 'wrap',
          alignItems: 'center',
        }}
      >
        <button onClick={() => onDetail(provider)} disabled={isLoading} style={{ ...btnGhost, color: 'var(--blue)', borderColor: 'var(--blue)', flex: 1, minWidth: '52px' }}>
          详情
        </button>
        <button onClick={() => onCopy(provider)} disabled={isLoading} style={{ ...btnGhost, flex: 1, minWidth: '52px' }}>
          复制
        </button>
        <button
          onClick={() => onToggle(provider.id, provider.enabled)}
          disabled={isLoading}
          style={{
            ...btnPrimary,
            background: provider.enabled ? 'transparent' : 'var(--blue)',
            color: provider.enabled ? 'var(--blue)' : '#fff',
            flex: 1,
            minWidth: '52px',
          }}
        >
          {provider.enabled ? '禁用' : '启用'}
        </button>
        <button onClick={() => onDelete(provider.id)} disabled={isLoading} style={{ ...btnDanger, flex: 1, minWidth: '52px' }}>
          删除
        </button>
      </div>
    </div>
  )
}

export function Channels() {
  const [searchParams, setSearchParams] = useSearchParams()
  const providerParam = searchParams.get('provider') ?? ''
  const [providers, setProviders] = useState<ProviderSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [actionLoading, setActionLoading] = useState<Record<string, boolean>>({})
  const [search, setSearch] = useState(providerParam)
  const [statusFilter, setStatusFilter] = useState<'all' | 'enabled' | 'disabled' | 'frozen' | 'authenticated' | 'unauthenticated'>('all')
  const [typeFilter, setTypeFilter] = useState<'all' | 'custom' | 'builtin'>('all')
  const [viewFilter, setViewFilter] = useState<ProviderViewFilter>('all')
  const [modelFilter, setModelFilter] = useState('')
  const [modalProvider, setModalProvider] = useState<ProviderSummary | null>(null)
  const [modalInitialTab, setModalInitialTab] = useState<ProviderTab>('overview')
  const [createModalOpen, setCreateModalOpen] = useState(false)
  const [initialBuiltinType, setInitialBuiltinType] = useState('')
  const [builtinProviders, setBuiltinProviders] = useState<BuiltinProviderInfo[]>([])
  const [addDropdownOpen, setAddDropdownOpen] = useState(false)
  const [quickAddOpen, setQuickAddOpen] = useState(false)
  const [quickAddPreset, setQuickAddPreset] = useState<{ base_url?: string; accounts?: Array<{ api_key?: string; username?: string }>; remark?: string; protocol?: string | null; chat_path?: string | null; models_path?: string | null; image_path?: string | null; video_path?: string | null; timeout?: number; client_preset?: string; upstream_stream?: boolean; auto_update_models?: boolean; account_priority?: number; account_weight?: number; models?: string[] } | null>(null)
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [lastRefreshTime, setLastRefreshTime] = useState<Date | null>(null)

  // 接收来自模型元数据 provider 标签的 ?provider=<name>，立即应用到搜索过滤并高亮匹配渠道
  useEffect(() => {
    if (providerParam) {
      setSearch(providerParam)
    }
  }, [providerParam])

  const loadProviders = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getProviders()
      setProviders(data)
      setLastRefreshTime(new Date())
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取渠道列表失败')
      setProviders([])
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadProviders()
  }, [loadProviders])

  // 自动刷新
  useEffect(() => {
    if (!autoRefresh) return
    const id = setInterval(() => void loadProviders(), 15_000)
    return () => clearInterval(id)
  }, [autoRefresh, loadProviders])

  // 加载可用的内置渠道类型
  const loadBuiltinProviders = useCallback(async () => {
    try {
      const data = await getBuiltinProviders()
      setBuiltinProviders(data)
    } catch {
      // 静默失败
    }
  }, [])

  useEffect(() => {
    void loadBuiltinProviders()
  }, [loadBuiltinProviders])

  // 选择内置渠道类型 → 打开预填表单
  const handleSelectBuiltin = useCallback(
    (builtinType: string) => {
      setAddDropdownOpen(false)
      setInitialBuiltinType(builtinType)
      setCreateModalOpen(true)
    },
    [],
  )

  useEffect(() => {
    const provider = searchParams.get('provider')?.trim()
    if (!provider) return
    setSearch(provider)
    setModelFilter('')
    setStatusFilter('all')
    setTypeFilter('all')
    setViewFilter('all')
  }, [searchParams])

  const handleToggleEnabled = useCallback(
    async (id: string, currentEnabled: boolean) => {
      setActionLoading((prev) => ({ ...prev, [id]: true }))
      try {
        await updateProviderEnabled(id, !currentEnabled)
        await loadProviders()
      } catch (err) {
        setError(
          err instanceof Error
            ? `${!currentEnabled ? '启用' : '禁用'}渠道失败: ${err.message}`
            : `${!currentEnabled ? '启用' : '禁用'}渠道失败`,
        )
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev }
          delete next[id]
          return next
        })
      }
    },
    [loadProviders],
  )

  const deleteProviderConfirmed = useCallback(
    async (id: string) => {
      setActionLoading((prev) => ({ ...prev, [id]: true }))
      try {
        await deleteProvider(id)
        await loadProviders()
      } catch (err) {
        setError(
          err instanceof Error ? `删除渠道失败: ${err.message}` : '删除渠道失败',
        )
        throw err
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev }
          delete next[id]
          return next
        })
      }
    },
    [loadProviders],
  )

  const handleDelete = useCallback(
    async (id: string) => {
      const provider = providers.find((p) => p.id === id)
      const label = provider?.remark || id
      if (!window.confirm(`确定删除渠道 ${label}？`)) return
      await deleteProviderConfirmed(id)
    },
    [deleteProviderConfirmed, providers],
  )

  // 复制渠道：打开新增弹框并预填配置，用户点击创建才真正落库
  const handleCopy = useCallback(
    async (provider: ProviderSummary) => {
      const id = provider.id
      setActionLoading((prev) => ({ ...prev, [id]: true }))
      try {
        const [detail, accounts] = await Promise.all([getProviderDetail(id), getProviderAccounts(id).catch(() => [] as ProviderAccount[])])
        setQuickAddPreset({
          remark: `${detail.remark || '未命名渠道'} (副本)`,
          protocol: detail.protocol,
          base_url: detail.base_url || '',
          chat_path: detail.chat_path,
          models_path: detail.models_path,
          image_path: detail.image_path,
          video_path: detail.video_path,
          timeout: detail.timeout,
          client_preset: detail.client_preset,
          upstream_stream: detail.upstream_stream,
          auto_update_models: detail.auto_update_models,
          account_priority: detail.account_priority,
          account_weight: detail.account_weight,
          accounts: accounts.map((a) => ({ api_key: safeString(a.password ?? a.api_key ?? a.key), username: safeString(a.username) })),
          models: detail.models ?? [],
        })
        setInitialBuiltinType('')
        setCreateModalOpen(true)
      } catch (err) {
        setError(err instanceof Error ? `复制渠道失败: ${err.message}` : '复制渠道失败')
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev }
          delete next[id]
          return next
        })
      }
    },
    [],
  )

  const openProviderModal = (provider: ProviderSummary, tab: ProviderTab) => {
    setModalProvider(provider)
    setModalInitialTab(tab)
  }

  const closeProviderModal = () => {
    setModalProvider(null)
    setModalInitialTab('overview')
  }

  const matchesStatusFilter = (p: ProviderSummary, filter: typeof statusFilter) => {
    if (filter === 'all') return true
    if (filter === 'enabled') return p.enabled
    if (filter === 'disabled') return !p.enabled
    if (filter === 'frozen') return (p.cooldown_account_count ?? 0) > 0
    if (filter === 'authenticated') return (p.auth_account_count ?? 0) > 0
    if (filter === 'unauthenticated') return (p.enabled_account_count ?? 0) > 0 && (p.auth_account_count ?? 0) === 0
    return true
  }

  const matchesViewFilter = (p: ProviderSummary, filter: ProviderViewFilter) => {
    if (filter === 'all') return true
    if (filter === 'custom') return p.custom_channel
    if (filter === 'builtin') return !p.custom_channel
    const protocol = (p.protocol || '').toLowerCase()
    if (filter === 'openai') return protocol === 'openai'
    if (filter === 'qwen') return protocol === 'qwen'
    if (filter === 'hhhl') return protocol === 'hhhl'
    if (filter === 'cloudflare') return protocol === 'cloudflare'
    if (filter === 'gemini') return protocol === 'gemini'
    if (filter === 'other') return protocol.length > 0 && !['openai', 'qwen', 'hhhl', 'cloudflare', 'gemini'].includes(protocol)
    return true
  }

  const filteredProviders = useMemo(() => {
    let result = providers

    if (search.trim()) {
      const query = search.toLowerCase()
      result = result.filter((p) => {
        const haystack = `${p.id} ${p.remark || ''} ${p.base_url || ''} ${p.protocol || ''}`.toLowerCase()
        return haystack.includes(query)
      })
    }

    if (modelFilter.trim()) {
      const query = modelFilter.toLowerCase()
      result = result.filter((p) => Array.isArray(p.models) && p.models.some((m) => String(m).toLowerCase().includes(query)))
    }

    result = result.filter((p) => matchesStatusFilter(p, statusFilter))
    result = result.filter((p) => matchesViewFilter(p, viewFilter))

    if (typeFilter !== 'all') {
      result = result.filter((p) => p.type === typeFilter)
    }

    return result
  }, [providers, search, modelFilter, statusFilter, typeFilter, viewFilter])

  const summary = useMemo(() => {
    const totalProviders = providers.length
    const enabledProviders = providers.filter((p) => p.enabled).length
    const disabledProviders = totalProviders - enabledProviders
    const totalAccounts = providers.reduce((sum, p) => sum + (p.account_count ?? 0), 0)
    const authAccounts = providers.reduce((sum, p) => sum + (p.auth_account_count ?? 0), 0)
    const cooldownAccounts = providers.reduce((sum, p) => sum + (p.cooldown_account_count ?? 0), 0)
    const totalModels = providers.reduce((sum, p) => sum + getProviderModelsCount(p), 0)

    return {
      totalProviders,
      enabledProviders,
      disabledProviders,
      totalAccounts,
      authAccounts,
      cooldownAccounts,
      totalModels,
    }
  }, [providers])

  const activeProviderQuery = searchParams.get('provider')?.trim() || ''
  const hasActiveFilter = search || modelFilter || statusFilter !== 'all' || typeFilter !== 'all' || viewFilter !== 'all' || providerParam

  // 点击外部关闭下拉菜单
  useEffect(() => {
    if (!addDropdownOpen) return
    const close = () => setAddDropdownOpen(false)
    document.addEventListener('click', close, { once: true })
    return () => document.removeEventListener('click', close)
  }, [addDropdownOpen])

  return (
    <AdminPage
      title="渠道管理"
      description="配置和管理模型服务渠道"
      actions={
        <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
          <div style={{ position: 'relative', display: 'inline-block' }}>
            <div style={{ display: 'flex' }}>
              <button
                onClick={() => setQuickAddOpen(true)}
                style={{ ...btnPrimary, borderTopRightRadius: 0, borderBottomRightRadius: 0, display: 'flex', alignItems: 'center', gap: '5px' }}
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg>
                快捷添加
              </button>
              <button
                onClick={(e) => { e.stopPropagation(); setAddDropdownOpen((v) => !v) }}
                style={{
                  ...btnPrimary,
                  borderTopLeftRadius: 0,
                  borderBottomLeftRadius: 0,
                  borderLeft: '1px solid rgba(255,255,255,0.2)',
                  paddingLeft: '6px',
                  paddingRight: '6px',
                }}
              >
                ▾
              </button>
            </div>
            {addDropdownOpen && (
              <div
                onClick={(e) => e.stopPropagation()}
                style={{
                  position: 'absolute',
                  top: '100%',
                  right: 0,
                  marginTop: '4px',
                  background: 'var(--surface, #fff)',
                  border: '1px solid var(--border)',
                  borderRadius: 'var(--radius)',
                  boxShadow: '0 8px 24px rgba(0,0,0,0.14)',
                  minWidth: '200px',
                  zIndex: 100,
                  padding: '4px 0',
                  maxHeight: '360px',
                  overflowY: 'auto',
                }}
              >
                {/* 自定义渠道 */}
                <DropdownItem
                  icon={<><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M12 8v8M8 12h8"/></>}
                  label="自定义渠道"
                  color="var(--blue)"
                  onClick={() => { setAddDropdownOpen(false); setInitialBuiltinType(''); setCreateModalOpen(true) }}
                />
                {/* 非自定义渠道列表 */}
                {builtinProviders.length > 0 && (
                  <>
                    <div style={{ height: 1, background: 'var(--border)', margin: '4px 8px' }} />
                    <div style={{ padding: '6px 12px 2px', fontSize: '11px', color: 'var(--text2)', fontWeight: 600, letterSpacing: '0.04em' }}>内置渠道</div>
                    {builtinProviders.map((bp) => (
                      <DropdownItem
                        key={bp.name}
                        icon={BUILTIN_ICONS[bp.name] || BUILTIN_ICONS.__default}
                        label={bp.remark}
                        color={BUILTIN_COLORS[bp.name] || 'var(--text2)'}
                        badge={bp.created ? '已添加' : undefined}
                        onClick={() => handleSelectBuiltin(bp.name)}
                      />
                    ))}
                  </>
                )}
              </div>
            )}
          </div>
          <button
            onClick={() => void loadProviders()}
            disabled={loading}
            style={{
              ...btnGhost,
              cursor: loading ? 'not-allowed' : 'pointer',
              opacity: loading ? 0.6 : 1,
              display: 'flex',
              alignItems: 'center',
              gap: '4px',
            }}
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0114.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0020.49 15"/></svg>
            {loading ? '刷新中...' : '刷新'}
          </button>
          <button
            onClick={() => setAutoRefresh((v) => !v)}
            style={{
              ...btnGhost,
              background: autoRefresh ? 'var(--tint)' : 'transparent',
              borderColor: autoRefresh ? 'var(--blue)' : 'var(--border)',
              color: autoRefresh ? 'var(--blue)' : 'var(--text2)',
              display: 'flex',
              alignItems: 'center',
              gap: '4px',
              fontSize: '12px',
            }}
            title={autoRefresh ? '暂停自动刷新' : '开启自动刷新'}
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
            {autoRefresh ? '自动' : '手动'}
          </button>
          {lastRefreshTime && (
            <span style={{ fontSize: '11px', color: 'var(--text2)' }}>
              {lastRefreshTime.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })}
            </span>
          )}
        </div>
      }
    >
      <SectionCard
        title="渠道列表"
        description="当前已配置的所有服务渠道"
        toolbar={
          <span style={{ fontSize: '12px', color: 'var(--text2)' }}>
            模型 {formatNumber(summary.totalModels)} · 显示 {filteredProviders.length} / {providers.length}{activeProviderQuery ? ` · provider: ${activeProviderQuery}` : ''}
          </span>
        }
      >
        <div
          style={{
            display: 'flex',
            gap: '10px',
            flexWrap: 'wrap',
            marginBottom: '18px',
            padding: '12px 14px',
            background: 'var(--bg2)',
            borderRadius: 'var(--radius)',
            border: '1px solid var(--border)',
            alignItems: 'center',
            justifyContent: 'space-between',
          }}
        >
          <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap', alignItems: 'center' }}>
            <input
              type="text"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value)
                if (providerParam) setSearchParams((current) => {
                  const next = new URLSearchParams(current)
                  next.delete('provider')
                  return next
                }, { replace: true })
              }}
              placeholder="搜索名称 / 备注 / 渠道地址 / 协议"
              style={{ ...inputStyle, width: '360px', minWidth: '320px' }}
            />
            <input
              type="text"
              value={modelFilter}
              onChange={(e) => setModelFilter(e.target.value)}
              placeholder="模型包含..."
              style={{ ...inputStyle, width: '160px', minWidth: '160px' }}
            />
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as typeof statusFilter)}
              style={{ ...selectStyle, width: '120px', minWidth: '120px' }}
            >
              <option value="all">全部状态</option>
              <option value="enabled">已启用</option>
              <option value="disabled">已禁用</option>
              <option value="frozen">冻结</option>
              <option value="authenticated">已认证</option>
              <option value="unauthenticated">未认证</option>
            </select>
            <select
              value={typeFilter}
              onChange={(e) => setTypeFilter(e.target.value as typeof typeFilter)}
              style={{ ...selectStyle, width: '120px', minWidth: '120px' }}
            >
              <option value="all">全部类型</option>
              <option value="custom">自定义</option>
              <option value="builtin">内置</option>
            </select>
            <select
              value={viewFilter}
              onChange={(e) => setViewFilter(e.target.value as ProviderViewFilter)}
              style={{ ...selectStyle, width: '140px', minWidth: '140px' }}
            >
              <option value="all">全部视图</option>
              <option value="custom">只看自定义</option>
              <option value="builtin">只看内置</option>
              <option value="openai">OpenAI</option>
              <option value="qwen">Qwen</option>
              <option value="hhhl">HHHL</option>
              <option value="cloudflare">Cloudflare</option>
              <option value="gemini">Gemini</option>
              <option value="other">其他协议</option>
            </select>
            {activeProviderQuery && (
              <span style={{ ...tagBase, borderColor: 'var(--blue)', color: 'var(--blue)', background: 'var(--tint)' }}>
                来自模型元数据: {activeProviderQuery}
              </span>
            )}
            {hasActiveFilter && (
              <button
                onClick={() => {
                  setSearch('')
                  setModelFilter('')
                  setStatusFilter('all')
                  setTypeFilter('all')
                  setViewFilter('all')
                  if (providerParam) setSearchParams((current) => {
                    const next = new URLSearchParams(current)
                    next.delete('provider')
                    return next
                  }, { replace: true })
                }}
                style={btnGhost}
              >
                重置
              </button>
            )}
          </div>

          <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
            <span style={{ fontSize: '12px', color: 'var(--text2)', whiteSpace: 'nowrap' }}>
              总数 <b style={{ color: 'var(--text)' }}>{formatNumber(summary.totalProviders)}</b>
            </span>
            <span style={{ fontSize: '12px', color: 'var(--green)', whiteSpace: 'nowrap' }}>
              已启用 <b>{formatNumber(summary.enabledProviders)}</b>
            </span>
            <span style={{ fontSize: '12px', color: summary.disabledProviders > 0 ? 'var(--red)' : 'var(--text2)', whiteSpace: 'nowrap' }}>
              已禁用 <b>{formatNumber(summary.disabledProviders)}</b>
            </span>
            <span style={{ fontSize: '12px', color: 'var(--yellow)', whiteSpace: 'nowrap' }}>
              错误/冻结账号 <b>{formatNumber(summary.cooldownAccounts)}</b>
            </span>
          </div>
        </div>

        {loading && providers.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--text2)' }}>正在加载渠道数据...</div>
        ) : error && providers.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--red)' }}>
            <div style={{ marginBottom: '12px' }}>{error}</div>
            <button onClick={() => void loadProviders()} style={btnGhost}>
              重试
            </button>
          </div>
        ) : providers.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无渠道数据</div>
        ) : filteredProviders.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--text2)' }}>无匹配渠道</div>
        ) : (
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fill, minmax(380px, 1fr))',
              gap: '16px',
            }}
          >
            {filteredProviders.map((provider) => (
              <ProviderCard
                key={provider.id}
                provider={provider}
                isLoading={actionLoading[provider.id] ?? false}
                onToggle={handleToggleEnabled}
                onDelete={handleDelete}
                onDetail={(p) => openProviderModal(p, 'overview')}
                onCopy={handleCopy}
              />
            ))}
          </div>
        )}
      </SectionCard>

      <UnifiedProviderModal
        open={modalProvider !== null}
        provider={modalProvider}
        initialTab={modalInitialTab}
        onClose={closeProviderModal}
        onRefresh={loadProviders}
        onDelete={deleteProviderConfirmed}
      />

      <QuickAddModal
        open={quickAddOpen}
        onClose={() => setQuickAddOpen(false)}
        onDetected={(preset) => {
          setQuickAddPreset(preset)
          setInitialBuiltinType('')
          setCreateModalOpen(true)
        }}
      />

      <CreateCustomProviderModal
        open={createModalOpen}
        onClose={() => { setCreateModalOpen(false); setQuickAddPreset(null); setInitialBuiltinType('') }}
        onCreated={loadProviders}
        initialBuiltinType={initialBuiltinType}
        presetData={quickAddPreset}
      />
    </AdminPage>
  )
}
