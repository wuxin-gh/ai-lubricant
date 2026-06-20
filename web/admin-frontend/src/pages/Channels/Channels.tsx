import { useCallback, useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import {
  addProviderAccount,
  checkProviderAccounts,
  clearProviderAccountCooldown,
  createCustomProvider,
  deleteProvider,
  deleteProviderAccount,
  deleteProviderModel,
  detectCustomProvider,
  getAccountDailyUsage,
  getProviderAccounts,
  getProviderDetail,
  getProviderLimitPolicy,
  getProviderModels,
  getProviderRawConfig,
  getProviderUpstreamModels,
  getProviders,
  initProviderAccount,
  previewCustomProviderModels,
  refreshProviderModels,
  replaceProviderModels,
  runProviderHealthCheck,
  updateProviderAccount,
  updateProviderAccountSwitch,
  updateProviderClearConversation,
  updateProviderCustomConfig,
  updateProviderEnabled,
  updateProviderLimitPolicy,
} from '../../api/providers'
import type {
  AccountDailyUsageResponse,
  ProviderAccount,
  ProviderAccountPayload,
  ProviderBaseConfig,
  ProviderLimitFreezeRule,
  ProviderLimitPolicy,
  ProviderModelEntry,
  ProviderSummary,
} from '../../types/admin'
import {
  AdminPage,
  SectionCard,
} from '../shared/AdminPage'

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

function formatProviderType(provider: ProviderSummary): string {
  const parts = [provider.type === 'custom' ? '自定义' : '内置']
  if (provider.protocol) parts.push(provider.protocol)
  return parts.join(' / ')
}

type ProviderStatus = 'ok' | 'requesting' | 'cooldown' | 'error' | 'disabled'
type ProviderViewFilter = 'all' | 'custom' | 'builtin' | 'openai' | 'qwen' | 'hhhl' | 'cloudflare' | 'other'
type ProviderTab = 'basic' | 'config' | 'models' | 'limits' | 'accounts'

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
    cooldown: '冷却',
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

function buildModelRow(model?: ProviderModelEntry): ProviderModelEntry {
  return {
    upstream_model_id: safeString(model?.upstream_model_id || model?.id || model?.name),
    model_id: safeString(model?.model_id || model?.upstream_model_id || model?.id || model?.name),
    max_tokens: model?.max_tokens ?? null,
    account_tpm: model?.account_tpm ?? model?.tpm_per_account ?? null,
    thinking_mode: model?.thinking_mode ?? '',
    thinking_max_tokens: model?.thinking_max_tokens ?? model?.max_thinking_tokens ?? null,
    extra_config: parseJsonObject(stringifyJson(model?.extra_config ?? {}), {}),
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

function Modal({
  open,
  title,
  onClose,
  children,
  maxWidth = 640,
}: {
  open: boolean
  title: string
  onClose: () => void
  children: React.ReactNode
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
          overflowY: 'auto',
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
            position: 'sticky',
            top: 0,
            zIndex: 1,
          }}
        >
          <h2 style={{ margin: 0, fontSize: '17px', fontWeight: 750, color: 'var(--textH)' }}>
            {title}
          </h2>
          <button onClick={onClose} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>
            关闭
          </button>
        </div>
        <div style={{ padding: '24px' }}>{children}</div>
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

function InfoTag({
  label,
  value,
  tone = 'default',
}: {
  label: string
  value: string | number
  tone?: 'default' | 'green' | 'red' | 'yellow' | 'blue' | 'muted'
}) {
  const toneMap: Record<string, string> = {
    default: 'var(--text)',
    green: 'var(--green)',
    red: 'var(--red)',
    yellow: 'var(--yellow)',
    blue: 'var(--blue)',
    muted: 'var(--text2)',
  }
  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: '4px',
        padding: '10px 12px',
        background: 'var(--bg2)',
        borderRadius: 'var(--radius)',
        border: '1px solid var(--border)',
      }}
    >
      <span style={{ fontSize: '12px', fontWeight: 700, color: 'var(--text2)' }}>{label}</span>
      <span style={{ fontSize: '16px', fontWeight: 700, color: toneMap[tone] }}>{value}</span>
    </div>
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
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [isEditing, setIsEditing] = useState(false)
  const [editingUsername, setEditingUsername] = useState<string | null>(null)
  const [form, setForm] = useState<ProviderAccountPayload>({ username: '', switch: true, proxy: '' })
  const [usageModal, setUsageModal] = useState<{ username: string; usage: AccountDailyUsageResponse | null; loading: boolean; error: string | null } | null>(null)

  const loadAccounts = useCallback(async () => {
    if (!provider) return
    setLoading(true)
    setError(null)
    try {
      const [data, cfg] = await Promise.all([
        getProviderAccounts(provider.name),
        getProviderRawConfig(provider.name).catch(() => null),
      ])
      setAccounts(data)
      setRawConfig(cfg)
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
      setAccounts([])
      setRawConfig(null)
      setError(null)
      setIsEditing(false)
      setEditingUsername(null)
      setForm({ username: '', switch: true, proxy: '' })
      setUsageModal(null)
    }
  }, [active, loadAccounts])

  const configAccounts = Array.isArray(rawConfig?.accounts)
    ? rawConfig.accounts.filter((item): item is Record<string, unknown> => typeof item === 'object' && item !== null)
    : []

  const getConfigAccount = (username: string) => configAccounts.find((item) => safeString(item.username) === username)

  const startCreate = () => {
    setEditingUsername(null)
    setIsEditing(true)
    setForm({ username: '', password: '', api_key: '', proxy: '', switch: true, priority: 0, weight: 0, rpm_limit: 0, tpm_limit: 0, concurrent_limit: 0 })
  }

  const startEdit = (account: ProviderAccount) => {
    const raw = getConfigAccount(account.username)
    setEditingUsername(account.username)
    setIsEditing(true)
    setForm({
      username: account.username,
      password: safeString(raw?.password),
      api_key: safeString(raw?.api_key || raw?.key),
      key: safeString(raw?.key),
      proxy: raw?.proxy === null ? null : safeString(raw?.proxy),
      switch: account.switch,
      priority: account.priority,
      weight: account.weight,
      rpm_limit: account.rpm_limit,
      tpm_limit: account.tpm_limit,
      concurrent_limit: account.concurrent_limit,
    })
  }

  const backToList = () => {
    setIsEditing(false)
    setEditingUsername(null)
    setForm({ username: '', switch: true, proxy: '' })
  }

  const saveAccount = async () => {
    if (!provider || !form.username?.trim()) return
    setSaving(true)
    setError(null)
    try {
      const payload: ProviderAccountPayload = {
        username: form.username.trim(),
        password: form.password?.trim() || undefined,
        api_key: form.api_key?.trim() || undefined,
        key: form.key?.trim() || undefined,
        proxy: form.proxy === '' ? null : form.proxy ?? null,
        switch: form.switch !== false,
        priority: safeNumber(form.priority),
        weight: safeNumber(form.weight),
        rpm_limit: safeNumber(form.rpm_limit),
        tpm_limit: safeNumber(form.tpm_limit),
        concurrent_limit: safeNumber(form.concurrent_limit),
      }
      if (editingUsername) {
        await updateProviderAccount(provider.name, editingUsername, payload)
      } else {
        await addProviderAccount(provider.name, payload)
      }
      await loadAccounts()
      onRefresh?.()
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
      const usage = await getAccountDailyUsage(username, provider?.name)
      setUsageModal({ username, usage, loading: false, error: null })
    } catch (err) {
      setUsageModal({ username, usage: null, loading: false, error: err instanceof Error ? err.message : '加载每日用量失败' })
    }
  }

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

            <div style={{ ...panelStyle, display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <div style={grid2Style}>
                <div><label style={labelStyle}>用户名</label><input value={safeString(form.username)} onChange={(e) => setForm((prev) => ({ ...prev, username: e.target.value }))} style={inputStyle} disabled={!!editingUsername} /></div>
                <div><label style={labelStyle}>代理</label><input value={form.proxy === null ? '' : safeString(form.proxy)} onChange={(e) => setForm((prev) => ({ ...prev, proxy: e.target.value }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>密码</label><input value={safeString(form.password)} onChange={(e) => setForm((prev) => ({ ...prev, password: e.target.value }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>API Key</label><input value={safeString(form.api_key)} onChange={(e) => setForm((prev) => ({ ...prev, api_key: e.target.value }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>优先级</label><input value={safeString(form.priority)} onChange={(e) => setForm((prev) => ({ ...prev, priority: Number(e.target.value) }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>权重</label><input value={safeString(form.weight)} onChange={(e) => setForm((prev) => ({ ...prev, weight: Number(e.target.value) }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>RPM 限制</label><input value={safeString(form.rpm_limit)} onChange={(e) => setForm((prev) => ({ ...prev, rpm_limit: Number(e.target.value) }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>TPM 限制</label><input value={safeString(form.tpm_limit)} onChange={(e) => setForm((prev) => ({ ...prev, tpm_limit: Number(e.target.value) }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>并发限制</label><input value={safeString(form.concurrent_limit)} onChange={(e) => setForm((prev) => ({ ...prev, concurrent_limit: Number(e.target.value) }))} style={inputStyle} /></div>
                <div><label style={labelStyle}>默认 provider RPM</label><input value={displayString((rawConfig?.rate_limit as Record<string, unknown> | undefined)?.rpm_per_account ?? (rawConfig?.rate_limit as Record<string, unknown> | undefined)?.requests_per_minute_per_account)} disabled style={{ ...inputStyle, opacity: 0.7 }} /></div>
              </div>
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
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
              <button onClick={startCreate} style={btnPrimary}>新增账号</button>
              <button onClick={() => { void loadAccounts(); onRefresh?.() }} disabled={loading} style={btnGhost}>{loading ? '刷新中...' : '刷新'}</button>
              <button
                onClick={async () => {
                  if (!provider) return
                  setSaving(true)
                  try {
                    await checkProviderAccounts(provider.name)
                    await loadAccounts()
                    onRefresh?.()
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
              <span style={{ fontSize: '13px', color: 'var(--text2)', marginLeft: 'auto' }}>共 {accounts.length} 个账号</span>
            </div>

            <div style={{ overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '14px' }}>
                <thead style={{ background: 'var(--bg3)', position: 'sticky', top: 0 }}>
                  <tr>
                    <th style={{ padding: '8px 12px', textAlign: 'left', fontWeight: 600 }}>用户名</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>开关</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>认证</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>冷却</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>代理</th>
                    <th style={{ padding: '8px 12px', textAlign: 'right', fontWeight: 600 }}>优先级</th>
                    <th style={{ padding: '8px 12px', textAlign: 'right', fontWeight: 600 }}>权重</th>
                    <th style={{ padding: '8px 12px', textAlign: 'right', fontWeight: 600 }}>RPM</th>
                    <th style={{ padding: '8px 12px', textAlign: 'right', fontWeight: 600 }}>TPM</th>
                    <th style={{ padding: '8px 12px', textAlign: 'center', fontWeight: 600 }}>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {accounts.length === 0 ? (
                    <tr>
                      <td colSpan={10} style={{ padding: '24px', textAlign: 'center', color: 'var(--text2)' }}>
                        {loading ? '加载中...' : '暂无账号，点击上方按钮新增'}
                      </td>
                    </tr>
                  ) : (
                    accounts.map((a) => {
                      const proxyText = a.proxy === null || a.proxy === undefined || a.proxy === '' ? '—' : String(a.proxy)
                      return (
                        <tr key={a.username} style={{ borderBottom: '1px solid var(--border)' }}>
                          <td style={{ padding: '8px 12px', color: 'var(--text)' }}>{a.username}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <StatusTag label={a.switch ? '开' : '关'} color={a.switch ? 'var(--green)' : 'var(--text2)'} fill={a.switch} />
                          </td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <StatusTag label={a.auth ? '已认证' : a.auth === false ? '未认证' : '待检查'} color={a.auth ? 'var(--green)' : a.auth === false ? 'var(--yellow)' : 'var(--text2)'} />
                          </td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <StatusTag label={a.cooldown ? '冷却中' : '正常'} color={a.cooldown ? 'var(--yellow)' : 'var(--green)'} />
                          </td>
                          <td style={{ padding: '8px 12px', textAlign: 'center', color: 'var(--text2)', fontSize: '13px' }}>{proxyText}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'right', color: 'var(--text2)' }}>{a.priority}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'right', color: 'var(--text2)' }}>{a.weight}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'right', color: 'var(--text2)' }}>{formatNumber(a.rpm_limit)}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'right', color: 'var(--text2)' }}>{formatNumber(a.tpm_limit)}</td>
                          <td style={{ padding: '8px 12px', textAlign: 'center' }}>
                            <div style={{ display: 'flex', gap: '6px', justifyContent: 'center' }}>
                              <button onClick={() => startEdit(a)} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>编辑</button>
                              <button onClick={() => void updateProviderAccountSwitch(provider!.name, a.username, !a.switch).then(loadAccounts).then(() => onRefresh?.())} disabled={saving} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>{a.switch ? '禁用' : '启用'}</button>
                              <button onClick={() => void initProviderAccount(provider!.name, a.username).then(loadAccounts)} disabled={saving} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>认证</button>
                              <button onClick={() => void clearProviderAccountCooldown(provider!.name, a.username).then(loadAccounts)} disabled={saving} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>解冻</button>
                              <button onClick={() => void openUsage(a.username)} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>用量</button>
                              <button
                                onClick={async () => {
                                  if (!provider || !window.confirm(`确定删除账号 ${a.username} 吗？`)) return
                                  setSaving(true)
                                  try {
                                    await deleteProviderAccount(provider.name, a.username)
                                    await loadAccounts()
                                    onRefresh?.()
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
    </>
  )
}

function UnifiedProviderModal({
  open,
  provider,
  initialTab = 'basic',
  onClose,
  onRefresh,
}: {
  open: boolean
  provider: ProviderSummary | null
  initialTab?: ProviderTab
  onClose: () => void
  onRefresh?: () => void
}) {
  const [activeTab, setActiveTab] = useState<ProviderTab>(initialTab)

  // data state
  const [detail, setDetail] = useState<ProviderBaseConfig | null>(null)
  const [accounts, setAccounts] = useState<ProviderAccount[]>([])
  const [models, setModels] = useState<ProviderModelEntry[]>([])
  const [limitPolicy, setLimitPolicy] = useState<ProviderLimitPolicy | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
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
  const [upstreamModels, setUpstreamModels] = useState<string[]>([])
  const [loadingUpstreamModels, setLoadingUpstreamModels] = useState(false)
  const [upstreamFetchDone, setUpstreamFetchDone] = useState(false)

  const isCustom = provider?.custom_channel ?? false

  const loadData = useCallback(async () => {
    if (!provider) return
    setLoading(true)
    setError(null)
    try {
      const [base, accList, providerModels, policy] = await Promise.all([
        getProviderDetail(provider.name),
        getProviderAccounts(provider.name).catch(() => []),
        getProviderModels(provider.name).catch(() => []),
        getProviderLimitPolicy(provider.name).catch(() => defaultLimitPolicy(provider.name)),
      ])
      setDetail(base)
      setAccounts(accList)
      setModels(providerModels.length > 0 ? providerModels.map((item) => buildModelRow(item)) : base.models.map((m) => buildModelRow({ model_id: m, upstream_model_id: m } as ProviderModelEntry)))
      setLimitPolicy(policy)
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
      setAccounts([])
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
      setUpstreamModels([])
      setUpstreamFetchDone(false)
    }
  }, [open, initialTab, loadData])

  const handleSave = async () => {
    if (!provider || !detail || !limitPolicy) return
    setSaving(true)
    setError(null)
    try {
      if (enabled !== provider.enabled) {
        await updateProviderEnabled(provider.name, enabled)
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
        minimal_model_params: detail.minimal_model_params,
        balance: detail.balance ?? {},
        rate_limit: detail.rate_limit ?? {},
        health_check: { enabled: hcEnabled, interval_minutes: hcInterval, test_model: hcTestModel || undefined },
      }

      await updateProviderCustomConfig(provider.name, customPayload)
      await updateProviderClearConversation(provider.name, clearConvEnabled, clearConvHours)

      const nextModels = models
        .map((model) => ({
          upstream_model_id: safeString(model.upstream_model_id).trim(),
          model_id: safeString(model.model_id).trim() || safeString(model.upstream_model_id).trim(),
          max_tokens: model.max_tokens === null || model.max_tokens === undefined ? null : safeNumber(model.max_tokens),
          account_tpm: model.account_tpm === null || model.account_tpm === undefined ? null : safeNumber(model.account_tpm),
          thinking_mode: safeString(model.thinking_mode).trim() || null,
          thinking_max_tokens: model.thinking_max_tokens === null || model.thinking_max_tokens === undefined ? null : safeNumber(model.thinking_max_tokens),
          extra_config: parseJsonObject(stringifyJson(model.extra_config ?? {}), {}),
        }))
        .filter((model) => model.upstream_model_id)
      await replaceProviderModels(provider.name, nextModels)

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
      await updateProviderLimitPolicy(provider.name, nextPolicy)

      onRefresh?.()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const handleFetchUpstreamModels = async () => {
    if (!provider) return
    setLoadingUpstreamModels(true)
    setUpstreamFetchDone(false)
    try {
      const data = await getProviderUpstreamModels(provider.name)
      const list = Array.isArray(data.models) ? data.models.map(getModelDisplayName) : []
      setUpstreamModels(list)
      setUpstreamFetchDone(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : '拉取上游模型失败')
    } finally {
      setLoadingUpstreamModels(false)
    }
  }

  const handleRefreshModels = async () => {
    if (!provider) return
    setSaving(true)
    try {
      await refreshProviderModels(provider.name)
      const nextModels = await getProviderModels(provider.name)
      setModels(nextModels.map((item) => buildModelRow(item)))
      onRefresh?.()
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
      await runProviderHealthCheck(provider.name)
      window.alert('已触发健康检查，请稍后刷新查看认证状态')
    } catch (err) {
      setError(err instanceof Error ? err.message : '健康检查失败')
    } finally {
      setSaving(false)
    }
  }

  // compact input style for model table
  const inputCompact: React.CSSProperties = { ...inputStyle, padding: '3px 6px', fontSize: '13px', minHeight: 0 }
  const textareaCompact: React.CSSProperties = { ...textareaStyle, padding: '2px 6px', fontSize: '12px', minHeight: '28px', lineHeight: 1.3 }

  const tabs: Array<{ key: ProviderTab; label: string }> = [
    { key: 'basic', label: '基础配置' },
    { key: 'config', label: '渠道配置' },
    { key: 'models', label: '模型列表' },
    { key: 'limits', label: '冻结策略' },
    { key: 'accounts', label: '账号管理' },
  ]

  const title = provider ? `${provider.remark || provider.name}` : '渠道'

  return (
    <Modal open={open} title={`${title} - ${tabs.find((t) => t.key === activeTab)?.label ?? ''}`} onClose={onClose} maxWidth={1180}>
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
        ) : !detail || !limitPolicy ? (
          <div style={{ color: 'var(--red)', padding: '16px 0' }}>
            <div style={{ fontSize: '14px' }}>{error || '数据不可用'}</div>
            <button onClick={() => void loadData()} style={{ ...btnGhost, marginTop: '12px' }}>重试</button>
          </div>
        ) : (
          <>
            {/* 基础配置 */}
            {activeTab === 'basic' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
                <SectionBlock title="基础配置">
                  <div style={grid2Style}>
                    <InfoTag label="名称" value={detail.name} />
                    <div>
                      <label style={labelStyle}>备注</label>
                      <input value={remarkText} onChange={(e) => setRemarkText(e.target.value)} style={inputStyle} />
                    </div>
                  </div>
                  <div style={{ ...panelStyle, display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: '4px' }}>
                    <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>启用渠道</span>
                    <button onClick={() => setEnabled((v) => !v)} style={{ ...btnPrimary, background: enabled ? 'var(--green)' : 'var(--text2)', borderColor: enabled ? 'var(--green)' : 'var(--text2)' }}>{enabled ? '已启用' : '已禁用'}</button>
                  </div>
                </SectionBlock>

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
                <SectionBlock title="协议配置">
                  <div style={grid2Style}>
                    <div>
                      <label style={labelStyle}>上游地址</label>
                      <input value={safeString(detail.base_url)} onChange={(e) => setDetail((prev) => prev ? { ...prev, base_url: e.target.value } : prev)} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>协议</label>
                      <select value={safeString(detail.protocol) || 'openai'} onChange={(e) => setDetail((prev) => prev ? { ...prev, protocol: e.target.value } : prev)} style={selectStyle}>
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
                    <div>
                      <label style={labelStyle}>客户端预设</label>
                      <input value={safeString(detail.client_preset)} onChange={(e) => setDetail((prev) => prev ? { ...prev, client_preset: e.target.value } : prev)} style={inputStyle} />
                    </div>
                  </div>
                </SectionBlock>
                <SectionBlock title="默认账号配置">
                  <div style={grid2Style}>
                    <div>
                      <label style={labelStyle}>账号优先级</label>
                      <input type="number" value={String(detail.account_priority ?? 0)} onChange={(e) => setDetail((prev) => prev ? { ...prev, account_priority: e.target.value === '' ? 0 : Number(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                    <div>
                      <label style={labelStyle}>账号权重</label>
                      <input type="number" value={String(detail.account_weight ?? 0)} onChange={(e) => setDetail((prev) => prev ? { ...prev, account_weight: e.target.value === '' ? 0 : Number(e.target.value) } : prev)} style={inputStyle} />
                    </div>
                  </div>
                </SectionBlock>
              </div>
            )}

            {/* 模型列表 */}
            {activeTab === 'models' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
                <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }}>
                  <button onClick={() => setModels((prev) => [...prev, buildModelRow()])} style={btnPrimary}>新增模型</button>
                  <button onClick={() => void handleFetchUpstreamModels()} disabled={loadingUpstreamModels} style={btnGhost}>{loadingUpstreamModels ? '拉取中...' : '获取上游模型'}</button>
                  <button onClick={() => void handleRefreshModels()} disabled={saving} style={btnGhost}>刷新并重载</button>
                  <button onClick={() => setModels([])} disabled={saving} style={btnDanger}>清空列表</button>
                  <span style={{ fontSize: '13px', color: 'var(--text2)', marginLeft: 'auto' }}>共 {models.length} 个模型</span>
                </div>
                {upstreamFetchDone && upstreamModels.length === 0 && (
                  <div style={{ fontSize: '13px', color: 'var(--yellow)', padding: '8px 12px', background: 'rgba(251, 191, 36, 0.1)', borderRadius: 'var(--radius)' }}>上游返回了 0 个模型</div>
                )}
                {upstreamModels.length > 0 && (
                  <div style={{ ...panelStyle, display: 'flex', flexWrap: 'wrap', gap: '6px', maxHeight: '120px', overflow: 'auto' }}>
                    {upstreamModels.map((item) => (
                      <button key={item} onClick={() => setModels((prev) => [...prev, buildModelRow({ upstream_model_id: item, model_id: item })])} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px', color: 'var(--blue)', borderColor: 'var(--blue)' }}>{item}</button>
                    ))}
                  </div>
                )}
                <div style={{ maxHeight: '420px', overflow: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg2)' }}>
                  <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
                    <thead style={{ background: 'var(--bg3)', position: 'sticky', top: 0, zIndex: 1 }}>
                      <tr>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>上游模型</th>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>模型 ID</th>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>最大 Token</th>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>账号 TPM</th>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>思维模式 (可选)</th>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>思维上限 (可选)</th>
                        <th style={{ padding: '4px 8px', textAlign: 'left', whiteSpace: 'nowrap' }}>扩展配置</th>
                        <th style={{ padding: '4px 8px', textAlign: 'center' }}>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {models.length === 0 ? (
                        <tr><td colSpan={8} style={{ padding: '20px', textAlign: 'center', color: 'var(--text2)' }}>暂无模型，请新增或从上游获取</td></tr>
                      ) : models.map((model, index) => (
                        <tr key={`${model.upstream_model_id || 'new'}-${index}`} style={{ borderBottom: '1px solid var(--border)' }}>
                          <td style={{ padding: '2px 4px' }}><input value={safeString(model.upstream_model_id)} onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, upstream_model_id: e.target.value } : item))} style={inputCompact} /></td>
                          <td style={{ padding: '2px 4px' }}><input value={safeString(model.model_id)} onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, model_id: e.target.value } : item))} style={inputCompact} /></td>
                          <td style={{ padding: '2px 4px' }}><input value={safeString(model.max_tokens)} onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, max_tokens: e.target.value === '' ? null : Number(e.target.value) } : item))} style={inputCompact} /></td>
                          <td style={{ padding: '2px 4px' }}><input value={safeString(model.account_tpm)} onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, account_tpm: e.target.value === '' ? null : Number(e.target.value) } : item))} style={inputCompact} /></td>
                          <td style={{ padding: '2px 4px' }}><input value={safeString(model.thinking_mode)} placeholder="留空不启用" onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, thinking_mode: e.target.value } : item))} style={inputCompact} /></td>
                          <td style={{ padding: '2px 4px' }}><input value={safeString(model.thinking_max_tokens)} placeholder="可选" onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, thinking_max_tokens: e.target.value === '' ? null : Number(e.target.value) } : item))} style={inputCompact} /></td>
                          <td style={{ padding: '2px 4px', minWidth: '140px' }}><textarea value={stringifyJson(model.extra_config ?? {})} onChange={(e) => setModels((prev) => prev.map((item, i) => i === index ? { ...item, extra_config: parseJsonObject(e.target.value, {}) } : item))} style={textareaCompact} /></td>
                          <td style={{ padding: '2px 4px', textAlign: 'center' }}>
                            <button
                              onClick={async () => {
                                if (!provider || !safeString(model.upstream_model_id).trim()) {
                                  setModels((prev) => prev.filter((_, i) => i !== index))
                                  return
                                }
                                try {
                                  await deleteProviderModel(provider.name, safeString(model.upstream_model_id).trim())
                                  setModels((prev) => prev.filter((_, i) => i !== index))
                                } catch (err) {
                                  setError(err instanceof Error ? err.message : '删除模型失败')
                                }
                              }}
                              style={{ ...btnDanger, padding: '4px 10px' }}
                            >
                              删除
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {/* 限制策略 */}
            {activeTab === 'limits' && (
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

                <SectionBlock title="冻结策略" action={<button onClick={() => setFreezeRules((prev) => [...prev, { condition: 'status_code', key: '', operator: '==', value: '429', freeze_mode: 'fixed_duration', freeze_seconds: 60 }])} style={{ ...btnGhost, padding: '4px 10px', fontSize: '12px' }}>添加规则</button>}>
                  <div style={{ ...panelStyle, display: 'flex', flexDirection: 'column', gap: '10px' }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <span style={{ fontSize: '14px', fontWeight: 600, color: 'var(--text)' }}>启用冻结策略</span>
                      <button onClick={() => setFreezePolicyEnabled((v) => !v)} style={{ ...btnPrimary, padding: '5px 12px', background: freezePolicyEnabled ? 'var(--green)' : 'var(--text2)', borderColor: freezePolicyEnabled ? 'var(--green)' : 'var(--text2)' }}>{freezePolicyEnabled ? '开' : '关'}</button>
                    </div>
                    {freezeRules.length === 0 && (
                      <div style={{ fontSize: '13px', color: 'var(--text2)', textAlign: 'center', padding: '8px' }}>暂无冻结规则</div>
                    )}
                    {freezeRules.map((rule, idx) => (
                      <div key={idx} style={{ display: 'flex', flexDirection: 'column', gap: '8px', padding: '10px', background: 'var(--bg3)', borderRadius: 'var(--radius)', border: '1px solid var(--border)' }}>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <span style={{ fontSize: '13px', fontWeight: 600, color: 'var(--textH)' }}>规则 {idx + 1}</span>
                          <button onClick={() => setFreezeRules((prev) => prev.filter((_, i) => i !== idx))} style={{ ...btnDanger, padding: '3px 8px', fontSize: '12px' }}>删除</button>
                        </div>
                        <div style={grid2Style}>
                          <div>
                            <label style={labelStyle}>触发条件</label>
                            <select value={rule.condition} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, condition: e.target.value as ProviderLimitFreezeRule['condition'] } : item))} style={selectStyle}>
                              <option value="status_code">状态码</option>
                              <option value="headers">响应头</option>
                              <option value="exception">异常</option>
                            </select>
                          </div>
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
                          <div>
                            <label style={labelStyle}>匹配字段</label>
                            <input value={rule.key} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, key: e.target.value } : item))} placeholder="headers 条件时填 header 名" style={inputStyle} />
                          </div>
                          <div>
                            <label style={labelStyle}>匹配值</label>
                            <input value={rule.value} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, value: e.target.value } : item))} placeholder="如 429" style={inputStyle} />
                          </div>
                          <div>
                            <label style={labelStyle}>冻结方式</label>
                            <select value={rule.freeze_mode} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, freeze_mode: e.target.value as ProviderLimitFreezeRule['freeze_mode'] } : item))} style={selectStyle}>
                              <option value="fixed_duration">固定时长</option>
                              <option value="account_daily">账号每日限额</option>
                              <option value="account_model_daily">账号模型每日限额</option>
                              <option value="account_permanent">账号永久冻结</option>
                            </select>
                          </div>
                          {rule.freeze_mode === 'fixed_duration' && (
                            <div>
                              <label style={labelStyle}>冻结秒数</label>
                              <input type="number" value={String(rule.freeze_seconds)} onChange={(e) => setFreezeRules((prev) => prev.map((item, i) => i === idx ? { ...item, freeze_seconds: safeNumber(e.target.value, 60) } : item))} style={inputStyle} />
                            </div>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                </SectionBlock>
              </div>
            )}

            {/* 账号管理 */}
            {activeTab === 'accounts' && (
              <AccountsTab provider={provider} active={open && activeTab === 'accounts'} onRefresh={onRefresh} />
            )}
          </>
        )}

        {error && !loading && <div style={{ padding: '10px 14px', background: 'rgba(251, 113, 133, 0.1)', border: '1px solid var(--red)', borderRadius: 'var(--radius)', fontSize: '14px', color: 'var(--red)' }}>{error}</div>}

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', borderTop: '1px solid var(--border)', paddingTop: '16px' }}>
          <button onClick={() => { void loadData(); onRefresh?.() }} disabled={loading || saving} style={btnGhost}>{loading ? '刷新中...' : '刷新'}</button>
          <button onClick={onClose} disabled={saving} style={btnGhost}>取消</button>
          <button onClick={() => void handleSave()} disabled={saving || loading} style={btnPrimary}>{saving ? '保存中...' : '保存'}</button>
        </div>
      </div>
    </Modal>
  )
}

const PROTOCOL_OPTIONS = [
  { value: 'openai', label: 'OpenAI' },
  { value: 'qwen', label: 'Qwen' },
  { value: 'hhhl', label: 'HHHL' },
  { value: 'cloudflare', label: 'Cloudflare' },
  { value: 'gemini', label: 'Gemini' },
]

function CreateCustomProviderModal({
  open,
  onClose,
  onCreated,
}: {
  open: boolean
  onClose: () => void
  onCreated: () => void
}) {
  const [form, setForm] = useState({
    name: '',
    remark: '',
    protocol: 'openai',
    base_url: '',
    api_key: '',
  })
  const [saving, setSaving] = useState(false)
  const [detecting, setDetecting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [previewModels, setPreviewModels] = useState<string[]>([])
  const [selectedModels, setSelectedModels] = useState<Set<string>>(new Set())
  const [loadingPreview, setLoadingPreview] = useState(false)

  useEffect(() => {
    if (!open) {
      setForm({ name: '', remark: '', protocol: 'openai', base_url: '', api_key: '' })
      setError(null)
      setSaving(false)
      setDetecting(false)
      setPreviewModels([])
      setSelectedModels(new Set())
      setLoadingPreview(false)
    }
  }, [open])

  const handleDetect = async () => {
    if (!form.base_url.trim()) return
    setDetecting(true)
    setError(null)
    try {
      const result = await detectCustomProvider({ base_url: form.base_url.trim() })
      const detected = safeString(result.protocol || result.type).toLowerCase()
      if (detected && PROTOCOL_OPTIONS.some((opt) => opt.value === detected)) {
        setForm((prev) => ({ ...prev, protocol: detected }))
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '检测协议失败')
    } finally {
      setDetecting(false)
    }
  }

  const handleFetchModels = async () => {
    if (!form.base_url.trim() || !form.protocol) return
    setLoadingPreview(true)
    setError(null)
    try {
      const data = await previewCustomProviderModels({
        protocol: form.protocol,
        base_url: form.base_url.trim(),
        api_key: form.api_key.trim() || undefined,
      })
      const list = Array.isArray(data.models)
        ? data.models.map((m) => (typeof m === 'string' ? m : safeString(m.upstream_model_id || m.model_id || m.id || m.name)))
          .filter(Boolean)
        : []
      setPreviewModels(list)
      setSelectedModels(new Set(list))
    } catch (err) {
      setError(err instanceof Error ? err.message : '拉取上游模型失败')
    } finally {
      setLoadingPreview(false)
    }
  }

  const toggleModel = (model: string) => {
    setSelectedModels((prev) => {
      const next = new Set(prev)
      if (next.has(model)) next.delete(model)
      else next.add(model)
      return next
    })
  }

  const handleSave = async () => {
    if (!form.name.trim() || !form.base_url.trim()) {
      setError('渠道名称和上游地址不能为空')
      return
    }
    setSaving(true)
    setError(null)
    try {
      await createCustomProvider({
        name: form.name.trim(),
        remark: form.remark.trim() || undefined,
        protocol: form.protocol,
        base_url: form.base_url.trim(),
        accounts: form.api_key.trim() ? [{ api_key: form.api_key.trim() }] : [],
        models: Array.from(selectedModels),
      })
      await onCreated()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建渠道失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal open={open} title="新增自定义渠道" onClose={onClose} maxWidth={720}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
        <div style={grid2Style}>
          <div>
            <label style={labelStyle}>渠道名称 *</label>
            <input value={form.name} onChange={(e) => setForm((p) => ({ ...p, name: e.target.value }))} placeholder="例如 my-openai" style={inputStyle} />
          </div>
          <div>
            <label style={labelStyle}>备注</label>
            <input value={form.remark} onChange={(e) => setForm((p) => ({ ...p, remark: e.target.value }))} placeholder="可选备注" style={inputStyle} />
          </div>
        </div>

        <div style={grid2Style}>
          <div>
            <label style={labelStyle}>协议 *</label>
            <div style={{ display: 'flex', gap: '6px' }}>
              <select value={form.protocol} onChange={(e) => setForm((p) => ({ ...p, protocol: e.target.value }))} style={{ ...selectStyle, flex: 1 }}>
                {PROTOCOL_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>{opt.label}</option>
                ))}
              </select>
              <button onClick={() => void handleDetect()} disabled={detecting || !form.base_url.trim()} style={{ ...btnGhost, whiteSpace: 'nowrap' }}>
                {detecting ? '检测中...' : '自动检测'}
              </button>
            </div>
          </div>
        </div>

        <div>
          <label style={labelStyle}>上游地址 (base_url) *</label>
          <input value={form.base_url} onChange={(e) => setForm((p) => ({ ...p, base_url: e.target.value }))} placeholder="https://api.openai.com" style={inputStyle} />
        </div>

        <div>
          <label style={labelStyle}>初始账号 API Key</label>
          <input value={form.api_key} onChange={(e) => setForm((p) => ({ ...p, api_key: e.target.value }))} placeholder="sk-..." type="password" style={inputStyle} />
        </div>

        <SectionBlock title="模型选择" action={
          <button onClick={() => void handleFetchModels()} disabled={loadingPreview || !form.base_url.trim()} style={btnGhost}>
            {loadingPreview ? '拉取中...' : '拉取上游模型'}
          </button>
        }>
          {previewModels.length > 0 ? (
            <div style={{ ...panelStyle, maxHeight: '280px', overflow: 'auto', display: 'flex', flexDirection: 'column', gap: '4px' }}>
              <div style={{ display: 'flex', gap: '8px', marginBottom: '6px', fontSize: '12px', color: 'var(--text2)' }}>
                <button onClick={() => setSelectedModels(new Set(previewModels))} style={{ ...btnGhost, padding: '2px 8px', fontSize: '12px' }}>全选</button>
                <button onClick={() => setSelectedModels(new Set())} style={{ ...btnGhost, padding: '2px 8px', fontSize: '12px' }}>全不选</button>
                <span>已选 {selectedModels.size} / {previewModels.length}</span>
              </div>
              {previewModels.map((model) => (
                <label key={model} style={{ display: 'flex', alignItems: 'center', gap: '8px', padding: '4px 8px', cursor: 'pointer', borderRadius: 'var(--radius)', fontSize: '13px', color: 'var(--text)', background: selectedModels.has(model) ? 'var(--tint)' : 'transparent' }}>
                  <input type="checkbox" checked={selectedModels.has(model)} onChange={() => toggleModel(model)} />
                  <span style={{ fontFamily: 'var(--fontM)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{model}</span>
                </label>
              ))}
            </div>
          ) : (
            <div style={{ ...panelStyle, color: 'var(--text2)', textAlign: 'center', fontSize: '13px' }}>
              {loadingPreview ? '正在拉取模型...' : '点击「拉取上游模型」获取可用模型列表'}
            </div>
          )}
        </SectionBlock>

        {error && <div style={{ padding: '10px 14px', background: 'rgba(251, 113, 133, 0.1)', border: '1px solid var(--red)', borderRadius: 'var(--radius)', fontSize: '13px', color: 'var(--red)' }}>{error}</div>}

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px' }}>
          <button onClick={onClose} disabled={saving} style={btnGhost}>取消</button>
          <button onClick={() => void handleSave()} disabled={saving || !form.name.trim() || !form.base_url.trim()} style={btnPrimary}>{saving ? '创建中...' : '创建渠道'}</button>
        </div>
      </div>
    </Modal>
  )
}

function ProviderCard({
  provider,
  isLoading,
  onToggle,
  onDelete,
  onDetail,
}: {
  provider: ProviderSummary
  isLoading: boolean
  onToggle: (name: string, enabled: boolean) => void
  onDelete: (name: string) => void
  onDetail: (provider: ProviderSummary) => void
}) {
  const status = getProviderStatus(provider)
  const statusColor = getStatusColor(status)
  const title = provider.remark || provider.name

  const accountStats = [
    { label: '账号', value: provider.account_count ?? 0, tone: 'default' as const },
    { label: '已认证', value: provider.auth_account_count ?? 0, tone: 'green' as const },
    { label: '冷却', value: provider.cooldown_account_count ?? 0, tone: 'yellow' as const },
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
            {provider.remark && (
              <div style={{ fontSize: '12px', color: 'var(--text2)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {provider.name}
              </div>
            )}
          </div>
          <StatusTag label={getStatusLabel(status)} color={statusColor} />
        </div>
        <div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center', marginTop: '10px' }}>
          <span style={{ ...tagBase, fontSize: '12px' }}>
            {formatProviderType(provider)}
          </span>
          {provider.base_url && (
            <span
              style={{
                fontSize: '13px',
                color: 'var(--text2)',
                fontFamily: 'var(--fontM)',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                minWidth: 0,
              }}
            >
              {provider.base_url}
            </span>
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
        <button
          onClick={() => onToggle(provider.name, provider.enabled)}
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
        <button onClick={() => onDelete(provider.name)} disabled={isLoading} style={{ ...btnDanger, flex: 1, minWidth: '52px' }}>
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
  const [statusFilter, setStatusFilter] = useState<'all' | 'enabled' | 'disabled'>('all')
  const [typeFilter, setTypeFilter] = useState<'all' | 'custom' | 'builtin'>('all')
  const [viewFilter, setViewFilter] = useState<ProviderViewFilter>('all')
  const [modelFilter, setModelFilter] = useState('')
  const [modalProvider, setModalProvider] = useState<ProviderSummary | null>(null)
  const [modalInitialTab, setModalInitialTab] = useState<ProviderTab>('overview')
  const [createModalOpen, setCreateModalOpen] = useState(false)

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
    async (name: string, currentEnabled: boolean) => {
      setActionLoading((prev) => ({ ...prev, [name]: true }))
      try {
        await updateProviderEnabled(name, !currentEnabled)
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
          delete next[name]
          return next
        })
      }
    },
    [loadProviders],
  )

  const handleDelete = useCallback(
    async (name: string) => {
      const provider = providers.find((p) => p.name === name)
      const label = provider?.remark ? `${provider.remark} (${name})` : name
      if (!window.confirm(`确定删除渠道 ${label}？`)) return

      setActionLoading((prev) => ({ ...prev, [name]: true }))
      try {
        await deleteProvider(name)
        await loadProviders()
      } catch (err) {
        setError(
          err instanceof Error ? `删除渠道失败: ${err.message}` : '删除渠道失败',
        )
      } finally {
        setActionLoading((prev) => {
          const next = { ...prev }
          delete next[name]
          return next
        })
      }
    },
    [loadProviders, providers],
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
    if (filter === 'other') return protocol.length > 0 && !['openai', 'qwen', 'hhhl', 'cloudflare'].includes(protocol)
    return true
  }

  const filteredProviders = useMemo(() => {
    let result = providers

    if (search.trim()) {
      const query = search.toLowerCase()
      result = result.filter((p) => {
        const haystack = `${p.name} ${p.remark || ''} ${p.base_url || ''} ${p.protocol || ''}`.toLowerCase()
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

  return (
    <AdminPage
      title="渠道管理"
      description="配置和管理模型服务渠道"
      actions={
        <div style={{ display: 'flex', gap: '8px' }}>
          <button
            onClick={() => setCreateModalOpen(true)}
            style={btnPrimary}
          >
            新增自定义渠道
          </button>
          <button
            onClick={() => void loadProviders()}
            disabled={loading}
            style={{
              ...btnGhost,
              cursor: loading ? 'not-allowed' : 'pointer',
              opacity: loading ? 0.6 : 1,
            }}
          >
            {loading ? '刷新中...' : '刷新'}
          </button>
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
              placeholder="搜索名称 / 备注 / 上游地址 / 协议"
              style={{ ...inputStyle, width: '220px', minWidth: '220px' }}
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
              错误/冷却账号 <b>{formatNumber(summary.cooldownAccounts)}</b>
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
                key={provider.name}
                provider={provider}
                isLoading={actionLoading[provider.name] ?? false}
                onToggle={handleToggleEnabled}
                onDelete={handleDelete}
                onDetail={(p) => openProviderModal(p, 'overview')}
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
      />

      <CreateCustomProviderModal
        open={createModalOpen}
        onClose={() => setCreateModalOpen(false)}
        onCreated={loadProviders}
      />
    </AdminPage>
  )
}
