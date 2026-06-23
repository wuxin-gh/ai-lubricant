import { useCallback, useEffect, useState } from 'react'
import type { CSSProperties } from 'react'
import { AdminPage, SectionCard, StatGrid, StatCard, SimpleTable } from '../shared/AdminPage'
import { getSecurityConfig, updateSecurityConfig, getSecurityEvents, getSecurityStats, getSecurityNotifications, markNotificationRead, markAllNotificationsRead } from '../../api/security'
import type { SecurityConfig, SecurityEvent, SecurityStats, Notification } from '../../types/admin'

// ── 样式 ──────────────────────────────────────────────────

const s = {
  toggle: (active: boolean): CSSProperties => ({
    position: 'relative',
    width: 42,
    height: 24,
    borderRadius: 12,
    border: 'none',
    cursor: 'pointer',
    background: active ? 'var(--green)' : 'var(--border)',
    transition: 'background 0.2s',
    flexShrink: 0,
  }),
  toggleDot: (active: boolean): CSSProperties => ({
    position: 'absolute',
    top: 3,
    left: active ? 21 : 3,
    width: 18,
    height: 18,
    borderRadius: '50%',
    background: '#fff',
    transition: 'left 0.2s',
    boxShadow: '0 1px 3px rgba(0,0,0,0.2)',
  }),
  toggleRow: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '10px 0', borderBottom: '1px solid var(--border)' } as CSSProperties,
  toggleLabel: { display: 'flex', flexDirection: 'column', gap: 2 } as CSSProperties,
  toggleName: { color: 'var(--textH)', fontSize: 14, fontWeight: 500 } as CSSProperties,
  toggleDesc: { color: 'var(--text2)', fontSize: 12 } as CSSProperties,
  filterBar: { display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' as const } as CSSProperties,
  select: { background: 'var(--bg)', color: 'var(--text)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '6px 10px', fontSize: 13, outline: 'none' } as CSSProperties,
  btn: (variant: 'primary' | 'ghost' = 'ghost'): CSSProperties => ({
    padding: '6px 14px',
    borderRadius: 'var(--radius)',
    border: variant === 'primary' ? 'none' : '1px solid var(--border)',
    background: variant === 'primary' ? 'var(--blue)' : 'transparent',
    color: variant === 'primary' ? '#fff' : 'var(--text)',
    cursor: 'pointer',
    fontSize: 13,
    fontWeight: 500,
  }),
  badge: (severity: string): CSSProperties => {
    const colors: Record<string, string> = { high: 'var(--red)', warn: 'var(--yellow)', info: 'var(--blue)' }
    return {
      display: 'inline-block',
      padding: '2px 8px',
      borderRadius: 10,
      fontSize: 11,
      fontWeight: 600,
      background: colors[severity] || 'var(--border)',
      color: '#fff',
    }
  },
  toast: { position: 'fixed' as const, bottom: 24, right: 24, background: 'var(--green)', color: '#fff', padding: '10px 20px', borderRadius: 'var(--radius)', fontSize: 14, zIndex: 9999, boxShadow: 'var(--shadow)' },
  pagination: { display: 'flex', alignItems: 'center', gap: 10, justifyContent: 'flex-end', marginTop: 12 } as CSSProperties,
  input: { background: 'var(--bg)', color: 'var(--text)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '6px 10px', fontSize: 13, outline: 'none', width: 160 } as CSSProperties,
}

// ── 工具函数 ──────────────────────────────────────────────

function severityLabel(sev: string) {
  const map: Record<string, string> = { high: '高危', warn: '警告', info: '信息' }
  return map[sev] || sev
}

function tagLabel(tag: string) {
  const map: Record<string, string> = {
    'secret:anthropic-key': 'Anthropic Key 泄露',
    'secret:openai-key': 'OpenAI Key 泄露',
    'secret:aws-akid': 'AWS Key 泄露',
    'secret:github-pat': 'GitHub Token 泄露',
    'secret:bearer-token': 'Bearer Token 泄露',
    'secret:google-key': 'Google Key 泄露',
    'secret:slack-token': 'Slack Token 泄露',
    'secret:stripe-key': 'Stripe Key 泄露',
    'secret:aws-secret': 'AWS Secret 泄露',
    'injection:instruction-override': '指令覆盖注入',
    'injection:role-override': '角色注入',
    'injection:exfiltration': '数据外泄指令',
    'injection:hidden-chars': '隐藏字符',
    'input:empty-messages': '空消息',
    'input:message-too-large': '消息过大',
    'input:too-many-messages': '消息过多',
    'input:invalid-role': '无效 Role',
  }
  return map[tag] || tag
}

function formatTime(iso: string) {
  if (!iso) return '-'
  try {
    const d = new Date(iso)
    return d.toLocaleString('zh-CN', { hour12: false })
  } catch {
    return iso
  }
}

function formatNotifTime(value: unknown): string {
  if (!value) return '-'
  if (typeof value === 'number') {
    // unix timestamp (seconds)
    const d = new Date(value * 1000)
    return d.toLocaleString('zh-CN', { hour12: false })
  }
  if (typeof value === 'string') {
    try {
      const d = new Date(value)
      return d.toLocaleString('zh-CN', { hour12: false })
    } catch {
      return value
    }
  }
  return String(value)
}

// ── 安全配置面板 ──────────────────────────────────────────

function ConfigPanel({ config, onSaved }: { config: SecurityConfig; onSaved: (c: SecurityConfig) => void }) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(config)
  const [saving, setSaving] = useState(false)

  useEffect(() => { setDraft(config) }, [config])

  function toggle(key: keyof SecurityConfig) {
    setDraft(prev => ({ ...prev, [key]: !prev[key] }))
  }

  function toggleDetector(key: keyof SecurityConfig['detectors']) {
    setDraft(prev => ({ ...prev, detectors: { ...prev.detectors, [key]: !prev.detectors[key] } }))
  }

  async function handleSave() {
    setSaving(true)
    try {
      const res = await updateSecurityConfig(draft)
      if (res.ok) {
        onSaved(draft)
        setEditing(false)
      }
    } finally {
      setSaving(false)
    }
  }

  const Toggle = ({ active, onClick }: { active: boolean; onClick: () => void }) => (
    <button type="button" style={s.toggle(active)} onClick={onClick} disabled={!editing}>
      <span style={s.toggleDot(active)} />
    </button>
  )

  return (
    <SectionCard
      title="安全策略"
      description="配置请求安全扫描、凭据遮蔽和各检测器开关"
      toolbar={
        editing ? (
          <div style={{ display: 'flex', gap: 8 }}>
            <button style={s.btn('ghost')} onClick={() => { setDraft(config); setEditing(false) }}>取消</button>
            <button style={s.btn('primary')} onClick={handleSave} disabled={saving}>{saving ? '保存中...' : '保存'}</button>
          </div>
        ) : (
          <button style={s.btn('ghost')} onClick={() => setEditing(true)}>编辑</button>
        )
      }
    >
      {/* 总开关 */}
      <div style={s.toggleRow}>
        <div style={s.toggleLabel}>
          <span style={s.toggleName}>安全模块</span>
          <span style={s.toggleDesc}>总开关：启用后对所有请求执行安全扫描</span>
        </div>
        <Toggle active={draft.enabled} onClick={() => toggle('enabled')} />
      </div>
      <div style={s.toggleRow}>
        <div style={s.toggleLabel}>
          <span style={s.toggleName}>高危阻断</span>
          <span style={s.toggleDesc}>检测到高危风险时直接拒绝请求（HTTP 400）</span>
        </div>
        <Toggle active={draft.block_on_high} onClick={() => toggle('block_on_high')} />
      </div>
      <div style={s.toggleRow}>
        <div style={s.toggleLabel}>
          <span style={s.toggleName}>凭据遮蔽</span>
          <span style={s.toggleDesc}>转发请求前将真实密钥替换为假值，防止上游 provider 看到真实凭据</span>
        </div>
        <Toggle active={draft.masking_enabled} onClick={() => toggle('masking_enabled')} />
      </div>

      {/* 检测器开关 */}
      <div style={{ marginTop: 16, marginBottom: 8, color: 'var(--text2)', fontSize: 12, fontWeight: 600, textTransform: 'uppercase', letterSpacing: 1 }}>
        检测器
      </div>
      <div style={s.toggleRow}>
        <div style={s.toggleLabel}>
          <span style={s.toggleName}>凭据泄露检测</span>
          <span style={s.toggleDesc}>扫描请求中是否包含 API Key、Bearer Token 等敏感凭据</span>
        </div>
        <Toggle active={draft.detectors.credential_leak} onClick={() => toggleDetector('credential_leak')} />
      </div>
      <div style={s.toggleRow}>
        <div style={s.toggleLabel}>
          <span style={s.toggleName}>提示注入检测</span>
          <span style={s.toggleDesc}>检测指令覆盖、角色注入、数据外泄指令等注入攻击</span>
        </div>
        <Toggle active={draft.detectors.prompt_injection} onClick={() => toggleDetector('prompt_injection')} />
      </div>
      <div style={{ ...s.toggleRow, borderBottom: 'none' }}>
        <div style={s.toggleLabel}>
          <span style={s.toggleName}>输入校验</span>
          <span style={s.toggleDesc}>校验消息大小、数量和 role 合法性</span>
        </div>
        <Toggle active={draft.detectors.input_validation} onClick={() => toggleDetector('input_validation')} />
      </div>

      {/* 输入限制 */}
      <div style={{ marginTop: 16, marginBottom: 8, color: 'var(--text2)', fontSize: 12, fontWeight: 600, textTransform: 'uppercase', letterSpacing: 1 }}>
        输入限制
      </div>
      <div style={{ display: 'flex', gap: 24, padding: '10px 0' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          <span style={{ color: 'var(--text2)', fontSize: 12 }}>单条消息最大字节</span>
          {editing ? (
            <input type="number" style={{ ...s.input, width: 120 }} value={draft.input_limits.max_message_size_bytes}
              onChange={e => setDraft(prev => ({ ...prev, input_limits: { ...prev.input_limits, max_message_size_bytes: Number(e.target.value) } }))} />
          ) : (
            <span style={{ color: 'var(--textH)', fontSize: 14, fontWeight: 500 }}>{(draft.input_limits.max_message_size_bytes / 1024).toFixed(0)} KB</span>
          )}
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          <span style={{ color: 'var(--text2)', fontSize: 12 }}>最大消息条数</span>
          {editing ? (
            <input type="number" style={{ ...s.input, width: 120 }} value={draft.input_limits.max_messages}
              onChange={e => setDraft(prev => ({ ...prev, input_limits: { ...prev.input_limits, max_messages: Number(e.target.value) } }))} />
          ) : (
            <span style={{ color: 'var(--textH)', fontSize: 14, fontWeight: 500 }}>{draft.input_limits.max_messages}</span>
          )}
        </div>
      </div>
    </SectionCard>
  )
}

// ── 安全事件表格 ──────────────────────────────────────────

function EventsPanel() {
  const [events, setEvents] = useState<SecurityEvent[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [pageSize] = useState(20)
  const [severityFilter, setSeverityFilter] = useState('')
  const [loading, setLoading] = useState(false)

  const fetchEvents = useCallback(async () => {
    setLoading(true)
    try {
      const res = await getSecurityEvents({ page, page_size: pageSize, severity: severityFilter || undefined })
      setEvents(res.items)
      setTotal(res.total)
    } finally {
      setLoading(false)
    }
  }, [page, pageSize, severityFilter])

  useEffect(() => { fetchEvents() }, [fetchEvents])

  const columns = [
    {
      key: 'event_time', label: '时间', width: '160px',
      render: (v: unknown) => <span style={{ fontSize: 12, color: 'var(--text2)' }}>{formatTime(v as string)}</span>,
    },
    {
      key: 'severity', label: '级别', width: '80px',
      render: (v: unknown) => <span style={s.badge(v as string)}>{severityLabel(v as string)}</span>,
    },
    {
      key: 'tag', label: '类型', width: '180px',
      render: (v: unknown) => <span style={{ color: 'var(--textH)', fontSize: 13 }}>{tagLabel(v as string)}</span>,
    },
    {
      key: 'model', label: '模型', width: '140px',
      render: (v: unknown) => <span style={{ color: 'var(--text2)', fontSize: 12 }}>{(v as string) || '-'}</span>,
    },
    {
      key: 'api_key', label: 'API Key', width: '120px',
      render: (v: unknown) => {
        const val = v as string
        if (!val) return <span style={{ color: 'var(--text2)' }}>-</span>
        return <span style={{ fontFamily: 'var(--fontM)', fontSize: 11, color: 'var(--text2)' }}>{val.slice(0, 8)}...</span>
      },
    },
    {
      key: 'detail', label: '详情',
      render: (_v: unknown, row: Record<string, unknown>) => {
        const detail = row.detail as Record<string, unknown> | undefined
        if (!detail) return '-'
        const preview = detail.prefix || detail.match_preview || detail.reason || detail.role || ''
        return <span style={{ fontSize: 12, color: 'var(--text2)', wordBreak: 'break-all' }}>{String(preview).slice(0, 60)}</span>
      },
    },
  ]

  const totalPages = Math.ceil(total / pageSize)

  return (
    <SectionCard
      title="安全事件"
      description={`最近检测到的安全风险事件（共 ${total} 条）`}
      toolbar={
        <div style={s.filterBar}>
          <select style={s.select} value={severityFilter} onChange={e => { setSeverityFilter(e.target.value); setPage(1) }}>
            <option value="">全部级别</option>
            <option value="high">高危</option>
            <option value="warn">警告</option>
            <option value="info">信息</option>
          </select>
          <button style={s.btn('ghost')} onClick={fetchEvents} disabled={loading}>
            {loading ? '加载中...' : '刷新'}
          </button>
        </div>
      }
    >
      <SimpleTable columns={columns} rows={events as unknown as Record<string, unknown>[]} emptyText="暂无安全事件" />
      {totalPages > 1 && (
        <div style={s.pagination}>
          <button style={s.btn('ghost')} disabled={page <= 1} onClick={() => setPage(p => p - 1)}>上一页</button>
          <span style={{ color: 'var(--text2)', fontSize: 13 }}>{page} / {totalPages}</span>
          <button style={s.btn('ghost')} disabled={page >= totalPages} onClick={() => setPage(p => p + 1)}>下一页</button>
        </div>
      )}
    </SectionCard>
  )
}

// ── 统计面板 ──────────────────────────────────────────────

function StatsPanel({ stats }: { stats: SecurityStats | null }) {
  if (!stats) return null

  const tagEntries = Object.entries(stats.by_tag || {})
    .map(([tag, count]) => ({ tag, count: Number(count) || 0 }))
    .sort((a, b) => b.count - a.count)
  const maxCount = tagEntries.reduce((m, e) => Math.max(m, e.count), 0)

  return (
    <>
      <SectionCard title="安全概览" description={`最近 ${stats.hours} 小时的安全事件统计`}>
        <StatGrid columns={4}>
          <StatCard label="事件总数" value={stats.total} tone="default" />
          <StatCard label="高危事件" value={stats.by_severity?.high || 0} tone="red" />
          <StatCard label="警告事件" value={stats.by_severity?.warn || 0} tone="yellow" />
          <StatCard label="信息事件" value={stats.by_severity?.info || 0} tone="blue" />
        </StatGrid>
      </SectionCard>
      <SectionCard title="规则命中分布" description={`最近 ${stats.hours} 小时按规则 tag 的命中次数（用于识别高频误杀规则）`}>
        {tagEntries.length === 0 ? (
          <div style={{ padding: '24px', textAlign: 'center', color: 'var(--text2)', fontSize: 13 }}>暂无命中数据</div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
            {tagEntries.map(({ tag, count }) => {
              const widthPct = maxCount > 0 ? Math.max(4, Math.round((count / maxCount) * 100)) : 0
              return (
                <div key={tag} style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
                  <span style={{ width: '180px', flexShrink: 0, color: 'var(--textH)', fontSize: 13 }}>{tagLabel(tag)}</span>
                  <div style={{ flex: 1, minWidth: 0, background: 'var(--bg)', borderRadius: 'var(--radius)', border: '1px solid var(--border)', height: '20px', overflow: 'hidden' }}>
                    <div style={{ width: `${widthPct}%`, height: '100%', background: 'linear-gradient(90deg, var(--blue), var(--tint))', borderRadius: 'var(--radius)' }} />
                  </div>
                  <span style={{ width: '56px', flexShrink: 0, textAlign: 'right', fontFamily: 'var(--fontM)', color: 'var(--text2)', fontSize: 13 }}>{count}</span>
                </div>
              )
            })}
          </div>
        )}
      </SectionCard>
    </>
  )
}

// ── 安全通知面板 ──────────────────────────────────────────

function NotificationsPanel() {
  const [notifications, setNotifications] = useState<Notification[]>([])
  const [total, setTotal] = useState(0)
  const [unreadCount, setUnreadCount] = useState(0)
  const [loading, setLoading] = useState(false)

  const fetchNotifications = useCallback(async () => {
    setLoading(true)
    try {
      const res = await getSecurityNotifications(1, 20)
      setNotifications(res.rows || [])
      setTotal(res.total || 0)
      setUnreadCount(res.unread_count || 0)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { fetchNotifications() }, [fetchNotifications])

  async function handleMarkRead(id: number) {
    await markNotificationRead(id)
    fetchNotifications()
  }

  async function handleMarkAllRead() {
    await markAllNotificationsRead()
    fetchNotifications()
  }

  const sevColor: Record<string, string> = { critical: '#dc2626', error: 'var(--red)', warning: 'var(--yellow)', info: 'var(--blue)' }

  return (
    <SectionCard
      title="安全通知"
      description={unreadCount > 0 ? `${unreadCount} 条未读通知` : `共 ${total} 条通知`}
      toolbar={
        unreadCount > 0 ? (
          <button style={s.btn('ghost')} onClick={handleMarkAllRead}>全部已读</button>
        ) : undefined
      }
    >
      {loading ? (
        <div style={{ color: 'var(--text2)', padding: 20, textAlign: 'center' }}>加载中...</div>
      ) : notifications.length === 0 ? (
        <div style={{ color: 'var(--text2)', padding: 20, textAlign: 'center' }}>暂无安全通知</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 0 }}>
          {notifications.map((n) => (
            <div
              key={n.id}
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: 12,
                padding: '12px 0',
                borderBottom: '1px solid var(--border)',
                opacity: n.status === 'read' ? 0.6 : 1,
              }}
            >
              <div style={{
                width: 8, height: 8, borderRadius: '50%', marginTop: 6, flexShrink: 0,
                background: n.status === 'unread' ? (sevColor[n.severity || ''] || 'var(--blue)') : 'transparent',
                border: n.status === 'unread' ? 'none' : '1px solid var(--border)',
              }} />
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span style={{ color: 'var(--textH)', fontSize: 13, fontWeight: 500 }}>{n.title || '安全通知'}</span>
                  {n.severity && <span style={s.badge(n.severity)}>{n.severity}</span>}
                </div>
                {n.message && <div style={{ color: 'var(--text2)', fontSize: 12, marginTop: 2 }}>{n.message}</div>}
                {n.created_at && <div style={{ color: 'var(--text2)', fontSize: 11, marginTop: 4 }}>{formatNotifTime(n.created_at)}</div>}
              </div>
              {n.status === 'unread' && (
                <button
                  style={{ ...s.btn('ghost'), fontSize: 11, padding: '3px 8px', flexShrink: 0 }}
                  onClick={() => handleMarkRead(n.id)}
                >
                  标记已读
                </button>
              )}
            </div>
          ))}
        </div>
      )}
    </SectionCard>
  )
}

// ── 主页面 ────────────────────────────────────────────────

export function Security() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [config, setConfig] = useState<SecurityConfig | null>(null)
  const [stats, setStats] = useState<SecurityStats | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  const fetchData = useCallback(async () => {
    try {
      setLoading(true)
      const [cfg, st] = await Promise.all([getSecurityConfig(), getSecurityStats(24)])
      setConfig(cfg)
      setStats(st)
      setError(null)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { fetchData() }, [fetchData])

  useEffect(() => {
    if (toast) {
      const t = setTimeout(() => setToast(null), 3000)
      return () => clearTimeout(t)
    }
  }, [toast])

  if (loading) {
    return <AdminPage title="安全中心" description="请求安全扫描、凭据遮蔽和风险检测"><div style={{ color: 'var(--text2)', padding: 40, textAlign: 'center' }}>加载中...</div></AdminPage>
  }

  if (error) {
    return (
      <AdminPage title="安全中心" description="请求安全扫描、凭据遮蔽和风险检测">
        <div style={{ color: 'var(--red)', padding: 40, textAlign: 'center' }}>{error}</div>
      </AdminPage>
    )
  }

  return (
    <AdminPage title="安全中心" description="请求安全扫描、凭据遮蔽和风险事件监控">
      <StatsPanel stats={stats} />
      {config && <ConfigPanel config={config} onSaved={(c) => { setConfig(c); setToast('安全配置已保存') }} />}
      <NotificationsPanel />
      <EventsPanel />
      {toast && <div style={s.toast}>{toast}</div>}
    </AdminPage>
  )
}
