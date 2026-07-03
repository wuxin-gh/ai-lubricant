import { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Form,
  Input,
  InputNumber,
  List,
  Modal,
  Pagination,
  Progress,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { AdminPage } from '../shared/AdminPage'
import {
  getSecurityConfig,
  getSecurityEvents,
  getSecurityNotifications,
  getSecurityRules,
  getSecurityStats,
  markAllNotificationsRead,
  markNotificationRead,
  testSecurityRules,
  updateSecurityConfig,
  updateSecurityRules,
} from '../../api/security'
import type {
  Notification,
  RuleTestMatch,
  SensitiveRule,
  SecurityConfig,
  SecurityEvent,
  SecurityStats,
} from '../../types/admin'

// ── 工具函数 ──────────────────────────────────────────────

function severityLabel(sev: string) {
  const map: Record<string, string> = { high: '高危', warn: '警告', info: '信息' }
  return map[sev] || sev
}

function severityColor(sev: string): string {
  if (sev === 'high') return 'red'
  if (sev === 'warn') return 'gold'
  if (sev === 'info') return 'blue'
  return 'default'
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

function formatTime(iso?: string) {
  if (!iso) return '-'
  try {
    return new Date(iso).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return iso
  }
}

function formatNotifTime(value: unknown): string {
  if (!value) return '-'
  if (typeof value === 'number') {
    return new Date(value * 1000).toLocaleString('zh-CN', { hour12: false })
  }
  if (typeof value === 'string') {
    try {
      return new Date(value).toLocaleString('zh-CN', { hour12: false })
    } catch {
      return value
    }
  }
  return String(value)
}

// ── 安全配置面板 ──────────────────────────────────────────

interface ToggleRowProps {
  title: string
  desc: string
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
}

function ToggleRow({ title, desc, checked, disabled, onChange }: ToggleRowProps) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '12px 0', borderBottom: '1px solid var(--border)' }}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 2, paddingRight: 12 }}>
        <Typography.Text>{title}</Typography.Text>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{desc}</Typography.Text>
      </div>
      <Switch checked={checked} disabled={disabled} onChange={onChange} />
    </div>
  )
}

function ConfigPanel({ config, onSaved }: { config: SecurityConfig; onSaved: (c: SecurityConfig) => void }) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(config)
  const [saving, setSaving] = useState(false)

  useEffect(() => { setDraft(config) }, [config])

  function toggle(key: keyof SecurityConfig) {
    setDraft((prev) => ({ ...prev, [key]: !prev[key] } as SecurityConfig))
  }

  function toggleDetector(key: keyof SecurityConfig['detectors']) {
    setDraft((prev) => ({ ...prev, detectors: { ...prev.detectors, [key]: !prev.detectors[key] } } as SecurityConfig))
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

  return (
    <Card
      size="small"
      title={<div><div style={{ fontSize: 15, fontWeight: 600 }}>安全策略</div><div style={{ fontSize: 12, color: 'var(--text2)' }}>配置请求安全扫描、凭据遮蔽和各检测器开关</div></div>}
      extra={
        editing ? (
          <Space>
            <Button size="small" onClick={() => { setDraft(config); setEditing(false) }}>取消</Button>
            <Button size="small" type="primary" loading={saving} onClick={handleSave}>保存</Button>
          </Space>
        ) : (
          <Button size="small" onClick={() => setEditing(true)}>编辑</Button>
        )
      }
    >
      <ToggleRow title="安全模块" desc="总开关：启用后对所有请求执行安全扫描" checked={draft.enabled} disabled={!editing} onChange={() => toggle('enabled')} />
      <ToggleRow title="高危阻断" desc="检测到高危风险时直接拒绝请求（HTTP 400）" checked={draft.block_on_high} disabled={!editing} onChange={() => toggle('block_on_high')} />
      <ToggleRow title="凭据遮蔽" desc="转发请求前将真实密钥替换为假值，防止上游 provider 看到真实凭据" checked={draft.masking_enabled} disabled={!editing} onChange={() => toggle('masking_enabled')} />

      <Typography.Text type="secondary" style={{ display: 'block', marginTop: 16, marginBottom: 4, fontSize: 12, fontWeight: 600, letterSpacing: 1 }}>
        检测器
      </Typography.Text>
      <ToggleRow title="凭据泄露检测" desc="扫描请求中是否包含 API Key、Bearer Token 等敏感凭据" checked={draft.detectors.credential_leak} disabled={!editing} onChange={() => toggleDetector('credential_leak')} />
      <ToggleRow title="提示注入检测" desc="检测指令覆盖、角色注入、数据外泄指令等注入攻击" checked={draft.detectors.prompt_injection} disabled={!editing} onChange={() => toggleDetector('prompt_injection')} />
      <ToggleRow title="输入校验" desc="校验消息大小、数量和 role 合法性" checked={draft.detectors.input_validation} disabled={!editing} onChange={() => toggleDetector('input_validation')} />

      <Typography.Text type="secondary" style={{ display: 'block', marginTop: 16, marginBottom: 8, fontSize: 12, fontWeight: 600, letterSpacing: 1 }}>
        输入限制
      </Typography.Text>
      <Space size={32}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>单条消息最大字节</Typography.Text>
          {editing ? (
            <InputNumber
              style={{ width: 140 }}
              value={draft.input_limits.max_message_size_bytes}
              min={0}
              onChange={(v) => setDraft((prev) => ({ ...prev, input_limits: { ...prev.input_limits, max_message_size_bytes: Number(v || 0) } } as SecurityConfig))}
            />
          ) : (
            <Typography.Text>{(draft.input_limits.max_message_size_bytes / 1024).toFixed(0)} KB</Typography.Text>
          )}
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>最大消息条数</Typography.Text>
          {editing ? (
            <InputNumber
              style={{ width: 140 }}
              value={draft.input_limits.max_messages}
              min={0}
              onChange={(v) => setDraft((prev) => ({ ...prev, input_limits: { ...prev.input_limits, max_messages: Number(v || 0) } } as SecurityConfig))}
            />
          ) : (
            <Typography.Text>{draft.input_limits.max_messages}</Typography.Text>
          )}
        </div>
      </Space>
    </Card>
  )
}

// ── 安全事件表格 ──────────────────────────────────────────

const SEVERITY_FILTER_OPTIONS = [
  { value: '', label: '全部级别' },
  { value: 'high', label: '高危' },
  { value: 'warn', label: '警告' },
  { value: 'info', label: '信息' },
]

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

  useEffect(() => { void fetchEvents() }, [fetchEvents])

  const columns: ColumnsType<SecurityEvent> = [
    {
      title: '时间',
      dataIndex: 'event_time',
      width: 160,
      render: (v: string) => <Typography.Text type="secondary" style={{ fontSize: 12 }}>{formatTime(v)}</Typography.Text>,
    },
    {
      title: '级别',
      dataIndex: 'severity',
      width: 80,
      render: (v: string) => <Tag color={severityColor(v)}>{severityLabel(v)}</Tag>,
    },
    {
      title: '类型',
      dataIndex: 'tag',
      width: 180,
      render: (v: string) => <Typography.Text>{tagLabel(v)}</Typography.Text>,
    },
    {
      title: '模型',
      dataIndex: 'model',
      width: 140,
      render: (v: string) => <Typography.Text type="secondary" style={{ fontSize: 12 }}>{v || '-'}</Typography.Text>,
    },
    {
      title: 'API Key',
      dataIndex: 'api_key',
      width: 120,
      render: (v: string) => v
        ? <Typography.Text code style={{ fontSize: 11 }}>{v.slice(0, 8)}…</Typography.Text>
        : <Typography.Text type="secondary">-</Typography.Text>,
    },
    {
      title: '详情',
      key: 'detail',
      render: (_, row) => {
        if (!row.detail || typeof row.detail !== 'object') return '-'
        // 优先取人类可读的脱敏字段
        const d = row.detail as Record<string, unknown>
        const preview =
          (typeof d.prefix === 'string' && `前缀: ${d.prefix}***`) ||
          (typeof d.match_preview === 'string' && `匹配: ${d.match_preview}`) ||
          (typeof d.reason === 'string' && d.reason) ||
          (typeof d.role === 'string' && `role: ${d.role}`) ||
          ''
        if (preview) {
          return <Typography.Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>{String(preview).slice(0, 80)}</Typography.Text>
        }
        // 兜底：扁平化展示剩余键值，避免 {count,limit} / {index,size_bytes} 类明细显示成空白
        const flat = Object.entries(d).map(([k, v]) => `${k}: ${String(v)}`).join(', ')
        return flat
          ? <Typography.Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>{flat.slice(0, 80)}</Typography.Text>
          : <Typography.Text type="secondary">-</Typography.Text>
      },
    },
  ]

  return (
    <Card
      size="small"
      title={<div><div style={{ fontSize: 15, fontWeight: 600 }}>安全事件</div><div style={{ fontSize: 12, color: 'var(--text2)' }}>最近检测到的安全风险事件（共 {total} 条）</div></div>}
      extra={
        <Space wrap>
          <Select
            value={severityFilter}
            options={SEVERITY_FILTER_OPTIONS}
            style={{ width: 130 }}
            onChange={(v) => { setSeverityFilter(v); setPage(1) }}
          />
          <Button size="small" loading={loading} onClick={() => void fetchEvents()}>刷新</Button>
        </Space>
      }
    >
      <Table<SecurityEvent>
        rowKey="id"
        columns={columns}
        dataSource={events}
        loading={loading}
        pagination={false}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: '暂无安全事件' }}
      />
      {total > pageSize ? (
        <Pagination
          style={{ marginTop: 12, textAlign: 'right' }}
          size="small"
          current={page}
          pageSize={pageSize}
          total={total}
          showSizeChanger={false}
          onChange={(p) => setPage(p)}
        />
      ) : null}
    </Card>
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
      <Card size="small" title={<div><div style={{ fontSize: 15, fontWeight: 600 }}>安全概览</div><div style={{ fontSize: 12, color: 'var(--text2)' }}>最近 {stats.hours} 小时的安全事件统计</div></div>}>
        <Row gutter={12}>
          <Col span={6}><Statistic title="事件总数" value={stats.total} /></Col>
          <Col span={6}><Statistic title="高危事件" value={stats.by_severity?.high || 0} valueStyle={{ color: 'var(--red)' }} /></Col>
          <Col span={6}><Statistic title="警告事件" value={stats.by_severity?.warn || 0} valueStyle={{ color: 'var(--yellow)' }} /></Col>
          <Col span={6}><Statistic title="信息事件" value={stats.by_severity?.info || 0} valueStyle={{ color: 'var(--blue)' }} /></Col>
        </Row>
      </Card>
      <Card size="small" title={<div><div style={{ fontSize: 15, fontWeight: 600 }}>规则命中分布</div><div style={{ fontSize: 12, color: 'var(--text2)' }}>最近 {stats.hours} 小时按规则 tag 的命中次数（用于识别高频误杀规则）</div></div>}>
        {tagEntries.length === 0 ? (
          <Empty description="暂无命中数据" image={Empty.PRESENTED_IMAGE_SIMPLE} />
        ) : (
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            {tagEntries.map(({ tag, count }) => {
              const percent = maxCount > 0 ? Math.max(4, Math.round((count / maxCount) * 100)) : 0
              return (
                <div key={tag} style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <Typography.Text style={{ width: 180, flexShrink: 0, fontSize: 13 }}>{tagLabel(tag)}</Typography.Text>
                  <Progress percent={percent} showInfo={false} style={{ flex: 1, minWidth: 0, margin: 0 }} strokeColor={{ from: 'var(--blue)', to: 'var(--tint)' }} />
                  <Typography.Text style={{ width: 56, flexShrink: 0, textAlign: 'right', fontFamily: 'var(--fontM)', fontSize: 13 }}>{count}</Typography.Text>
                </div>
              )
            })}
          </Space>
        )}
      </Card>
    </>
  )
}

// ── 安全通知面板 ──────────────────────────────────────────

const SEV_COLOR: Record<string, string> = { critical: 'red', error: 'red', warning: 'gold', info: 'blue' }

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

  useEffect(() => { void fetchNotifications() }, [fetchNotifications])

  async function handleMarkRead(id: number) {
    await markNotificationRead(id)
    void fetchNotifications()
  }

  async function handleMarkAllRead() {
    await markAllNotificationsRead()
    void fetchNotifications()
  }

  return (
    <Card
      size="small"
      title={
        <div>
          <div style={{ fontSize: 15, fontWeight: 600 }}>安全通知</div>
          <div style={{ fontSize: 12, color: 'var(--text2)' }}>{unreadCount > 0 ? `${unreadCount} 条未读通知` : `共 ${total} 条通知`}</div>
        </div>
      }
      extra={unreadCount > 0 ? <Button size="small" onClick={() => void handleMarkAllRead()}>全部已读</Button> : undefined}
    >
      <Spin spinning={loading}>
        {notifications.length === 0 ? (
          <Empty description="暂无安全通知" image={Empty.PRESENTED_IMAGE_SIMPLE} />
        ) : (
          <List
            dataSource={notifications}
            renderItem={(n) => (
              <List.Item
                style={{ opacity: n.status === 'read' ? 0.6 : 1, alignItems: 'flex-start' }}
                actions={
                  n.status === 'unread'
                    ? [<Button key="read" size="small" type="link" onClick={() => void handleMarkRead(n.id)}>标记已读</Button>]
                    : undefined
                }
              >
                <Space align="start" size={12}>
                  <span style={{
                    width: 8,
                    height: 8,
                    borderRadius: '50%',
                    marginTop: 6,
                    flexShrink: 0,
                    display: 'inline-block',
                    background: n.status === 'unread' ? (SEV_COLOR[n.severity || ''] || 'var(--blue)') : 'transparent',
                    border: n.status === 'unread' ? 'none' : '1px solid var(--border)',
                  }} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <Space size={8}>
                      <Typography.Text>{n.title || '安全通知'}</Typography.Text>
                      {n.severity ? <Tag color={SEV_COLOR[n.severity] || 'default'}>{n.severity}</Tag> : null}
                    </Space>
                    {n.message ? <div><Typography.Text type="secondary" style={{ fontSize: 12 }}>{n.message}</Typography.Text></div> : null}
                    {n.created_at ? <div><Typography.Text type="secondary" style={{ fontSize: 11 }}>{formatNotifTime(n.created_at)}</Typography.Text></div> : null}
                  </div>
                </Space>
              </List.Item>
            )}
          />
        )}
      </Spin>
    </Card>
  )
}

// ── 敏感数据规则面板 ──────────────────────────────────────

const RULE_SEVERITY_OPTIONS = [
  { value: 'high', label: '高危' },
  { value: 'warn', label: '警告' },
  { value: 'info', label: '信息' },
]

function makeEmptyRule(): SensitiveRule {
  return {
    id: '',
    label: '',
    pattern: '',
    ignorecase: false,
    severity: 'high',
    detect_enabled: true,
    mask_enabled: true,
    fake: '',
    group: null,
    enabled: true,
    builtin: false,
  }
}

function formatApiError(e: unknown): string {
  const err = e as {
    message?: string
    response?: { data?: { detail?: string; error?: string; errors?: Array<{ index?: number; id?: string; error?: string }> } }
  }
  const data = err.response?.data
  if (data?.errors?.length) {
    return data.errors.map((item) => {
      const pos = item.id || (item.index !== undefined ? `#${item.index + 1}` : '规则')
      return `${pos}: ${item.error || '校验失败'}`
    }).join('；')
  }
  return data?.detail || data?.error || err.message || '操作失败'
}

function normalizeFormRule(values: Partial<SensitiveRule>, builtin: boolean): SensitiveRule {
  return {
    id: String(values.id || '').trim(),
    label: String(values.label || '').trim(),
    pattern: String(values.pattern || ''),
    ignorecase: Boolean(values.ignorecase),
    severity: values.severity || 'high',
    detect_enabled: Boolean(values.detect_enabled),
    mask_enabled: Boolean(values.mask_enabled),
    fake: String(values.fake || ''),
    group: values.group === undefined || values.group === null ? null : Number(values.group),
    enabled: Boolean(values.enabled),
    builtin,
  }
}

function MatchesView({ matches }: { matches: RuleTestMatch[] }) {
  if (matches.length === 0) {
    return <Empty description="暂无命中" image={Empty.PRESENTED_IMAGE_SIMPLE} />
  }
  return (
    <Space direction="vertical" size={8} style={{ width: '100%' }}>
      {matches.map((m) => (
        <Card key={m.rule_id} size="small" title={<Space><Typography.Text>{m.label}</Typography.Text><Tag color={severityColor(m.severity)}>{severityLabel(m.severity)}</Tag><Typography.Text code>{m.rule_id}</Typography.Text></Space>}>
          <Space direction="vertical" size={6} style={{ width: '100%' }}>
            {m.fragments.map((f, idx) => (
              <div key={`${m.rule_id}-${idx}`} style={{ display: 'flex', gap: 8, alignItems: 'flex-start' }}>
                <Typography.Text type="secondary" style={{ width: 80, fontSize: 12 }}>{f.start}-{f.end}</Typography.Text>
                <Typography.Text code style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>{f.match}</Typography.Text>
              </div>
            ))}
          </Space>
        </Card>
      ))}
    </Space>
  )
}

function RulesPanel() {
  const [rules, setRules] = useState<SensitiveRule[]>([])
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [editorOpen, setEditorOpen] = useState(false)
  const [editingIndex, setEditingIndex] = useState<number | null>(null)
  const [testOpen, setTestOpen] = useState(false)
  const [testText, setTestText] = useState('')
  const [testMatches, setTestMatches] = useState<RuleTestMatch[]>([])
  const [testing, setTesting] = useState(false)
  const [editorSample, setEditorSample] = useState('')
  const [editorMatches, setEditorMatches] = useState<RuleTestMatch[]>([])
  const [form] = Form.useForm<SensitiveRule>()

  const fetchRules = useCallback(async () => {
    setLoading(true)
    try {
      const res = await getSecurityRules()
      setRules(res.rules || [])
    } catch (e) {
      message.error(formatApiError(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void fetchRules() }, [fetchRules])

  async function saveRules(next: SensitiveRule[], successText = '规则已保存') {
    setSaving(true)
    try {
      const res = await updateSecurityRules(next)
      setRules(res.rules || next)
      message.success(successText)
    } catch (e) {
      message.error(formatApiError(e))
      throw e
    } finally {
      setSaving(false)
    }
  }

  async function patchRule(index: number, patch: Partial<SensitiveRule>) {
    const prev = rules
    const next = rules.map((rule, i) => (i === index ? { ...rule, ...patch } : rule))
    setRules(next)
    try {
      await saveRules(next)
    } catch {
      setRules(prev)
    }
  }

  async function moveRule(index: number, delta: -1 | 1) {
    const target = index + delta
    if (target < 0 || target >= rules.length) return
    const next = [...rules]
    const current = next[index]
    next[index] = next[target]
    next[target] = current
    await saveRules(next, '规则顺序已保存')
  }

  function openAdd() {
    setEditingIndex(null)
    setEditorSample('')
    setEditorMatches([])
    form.setFieldsValue(makeEmptyRule())
    setEditorOpen(true)
  }

  function openEdit(index: number) {
    setEditingIndex(index)
    setEditorSample('')
    setEditorMatches([])
    form.setFieldsValue(rules[index])
    setEditorOpen(true)
  }

  async function handleEditorSave() {
    const values = await form.validateFields()
    const builtin = editingIndex === null ? false : Boolean(rules[editingIndex]?.builtin)
    const rule = normalizeFormRule(values, builtin)
    const dup = rules.some((item, idx) => item.id === rule.id && idx !== editingIndex)
    if (dup) {
      message.error(`id 重复: ${rule.id}`)
      return
    }
    const next = editingIndex === null
      ? [...rules, rule]
      : rules.map((item, idx) => (idx === editingIndex ? rule : item))
    await saveRules(next)
    setEditorOpen(false)
  }

  async function deleteRule(index: number) {
    const rule = rules[index]
    Modal.confirm({
      title: '删除敏感数据规则',
      content: `确定删除「${rule.label || rule.id}」吗？内置规则删除后也不会再参与检测/遮蔽。`,
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        const next = rules.filter((_, i) => i !== index)
        await saveRules(next, '规则已删除')
      },
    })
  }

  async function runTest() {
    if (!testText.trim()) {
      message.warning('请输入测试文本')
      return
    }
    setTesting(true)
    try {
      const res = await testSecurityRules(testText)
      setTestMatches(res.matches || [])
    } catch (e) {
      message.error(formatApiError(e))
    } finally {
      setTesting(false)
    }
  }

  async function runEditorTest() {
    if (!editorSample.trim()) {
      message.warning('请输入测试文本')
      return
    }
    const values = await form.validateFields()
    const builtin = editingIndex === null ? false : Boolean(rules[editingIndex]?.builtin)
    const rule = normalizeFormRule(values, builtin)
    setTesting(true)
    try {
      const res = await testSecurityRules(editorSample, rule)
      setEditorMatches(res.matches || [])
    } catch (e) {
      message.error(formatApiError(e))
    } finally {
      setTesting(false)
    }
  }

  const columns: ColumnsType<SensitiveRule> = [
    {
      title: '规则',
      key: 'rule',
      width: 220,
      render: (_, row) => (
        <Space direction="vertical" size={2}>
          <Space size={6} wrap>
            <Typography.Text strong>{row.label}</Typography.Text>
            {row.builtin ? <Tag color="blue">内置</Tag> : <Tag>自定义</Tag>}
          </Space>
          <Typography.Text code style={{ fontSize: 11 }}>{row.id}</Typography.Text>
        </Space>
      ),
    },
    {
      title: '正则',
      dataIndex: 'pattern',
      render: (v: string) => (
        <Tooltip title={<pre style={{ margin: 0, whiteSpace: 'pre-wrap' }}>{v}</pre>}>
          <Typography.Text code style={{ maxWidth: 360, display: 'inline-block', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis', verticalAlign: 'bottom' }}>{v}</Typography.Text>
        </Tooltip>
      ),
    },
    {
      title: '级别',
      dataIndex: 'severity',
      width: 80,
      render: (v: string) => <Tag color={severityColor(v)}>{severityLabel(v)}</Tag>,
    },
    {
      title: '检测',
      dataIndex: 'detect_enabled',
      width: 80,
      render: (v: boolean, _row, index) => <Switch size="small" checked={v} disabled={saving} onChange={(checked) => void patchRule(index, { detect_enabled: checked })} />,
    },
    {
      title: '遮蔽',
      dataIndex: 'mask_enabled',
      width: 80,
      render: (v: boolean, _row, index) => <Switch size="small" checked={v} disabled={saving} onChange={(checked) => void patchRule(index, { mask_enabled: checked })} />,
    },
    {
      title: '启用',
      dataIndex: 'enabled',
      width: 80,
      render: (v: boolean, _row, index) => <Switch size="small" checked={v} disabled={saving} onChange={(checked) => void patchRule(index, { enabled: checked })} />,
    },
    {
      title: '操作',
      key: 'actions',
      width: 210,
      render: (_, _row, index) => (
        <Space size={4} wrap>
          <Button size="small" type="link" onClick={() => openEdit(index)}>编辑</Button>
          <Button size="small" type="link" disabled={index === 0 || saving} onClick={() => void moveRule(index, -1)}>上移</Button>
          <Button size="small" type="link" disabled={index === rules.length - 1 || saving} onClick={() => void moveRule(index, 1)}>下移</Button>
          <Button size="small" type="link" danger onClick={() => void deleteRule(index)}>删除</Button>
        </Space>
      ),
    },
  ]

  return (
    <Card
      size="small"
      title={<div><div style={{ fontSize: 15, fontWeight: 600 }}>敏感数据规则</div><div style={{ fontSize: 12, color: 'var(--text2)' }}>统一管理凭据泄露检测与转发前遮蔽正则，规则顺序会影响遮蔽优先级</div></div>}
      extra={
        <Space wrap>
          <Button size="small" onClick={() => setTestOpen(true)}>测试规则</Button>
          <Button size="small" onClick={() => void fetchRules()} loading={loading}>刷新</Button>
          <Button size="small" type="primary" onClick={openAdd}>新增规则</Button>
        </Space>
      }
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="规则同时服务于敏感数据检测与凭据遮蔽；内置规则也可以编辑或删除。"
      />
      <Table<SensitiveRule>
        rowKey={(row, index) => `${row.id}-${index}`}
        columns={columns}
        dataSource={rules}
        loading={loading || saving}
        pagination={false}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: '暂无敏感数据规则' }}
      />

      <Modal
        title={editingIndex === null ? '新增敏感数据规则' : '编辑敏感数据规则'}
        open={editorOpen}
        width={760}
        onOk={() => void handleEditorSave()}
        onCancel={() => setEditorOpen(false)}
        confirmLoading={saving}
        okText="保存"
        cancelText="取消"
      >
        <Form<SensitiveRule> form={form} layout="vertical" initialValues={makeEmptyRule()}>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="id" label="规则 ID" rules={[{ required: true, message: '请输入规则 ID' }]}>
                <Input disabled={editingIndex !== null} placeholder="custom-secret" />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="label" label="名称" rules={[{ required: true, message: '请输入名称' }]}>
                <Input placeholder="自定义敏感数据" />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="pattern" label="正则表达式" rules={[{ required: true, message: '请输入正则表达式' }]}>
            <Input.TextArea rows={3} style={{ fontFamily: 'var(--fontM)' }} placeholder="secret-[A-Za-z0-9]{20,}" />
          </Form.Item>
          <Row gutter={12}>
            <Col span={8}>
              <Form.Item name="severity" label="风险级别" rules={[{ required: true }]}>
                <Select options={RULE_SEVERITY_OPTIONS} />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="group" label="遮蔽捕获组">
                <InputNumber min={0} style={{ width: '100%' }} placeholder="留空=整个匹配" />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="ignorecase" label="忽略大小写" valuePropName="checked">
                <Switch />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="fake" label="遮蔽替换值" rules={[{ required: true, message: '请输入遮蔽替换值' }]}>
            <Input placeholder="REDACTED_SECRET" />
          </Form.Item>
          <Space size={24} wrap>
            <Form.Item name="detect_enabled" label="参与检测" valuePropName="checked">
              <Switch />
            </Form.Item>
            <Form.Item name="mask_enabled" label="参与遮蔽" valuePropName="checked">
              <Switch />
            </Form.Item>
            <Form.Item name="enabled" label="总启用" valuePropName="checked">
              <Switch />
            </Form.Item>
          </Space>
          <Card size="small" title="测试当前规则" style={{ marginTop: 8 }} extra={<Button size="small" loading={testing} onClick={() => void runEditorTest()}>运行测试</Button>}>
            <Input.TextArea rows={3} value={editorSample} onChange={(e) => setEditorSample(e.target.value)} placeholder="输入一段示例文本，测试当前表单里的正则" />
            <div style={{ marginTop: 12 }}><MatchesView matches={editorMatches} /></div>
          </Card>
        </Form>
      </Modal>

      <Modal
        title="测试敏感数据规则"
        open={testOpen}
        width={820}
        onOk={() => void runTest()}
        onCancel={() => setTestOpen(false)}
        confirmLoading={testing}
        okText="运行测试"
        cancelText="关闭"
      >
        <Input.TextArea rows={5} value={testText} onChange={(e) => setTestText(e.target.value)} placeholder="输入示例文本，系统会用当前保存的全部规则进行匹配" />
        <div style={{ marginTop: 12 }}><MatchesView matches={testMatches} /></div>
      </Modal>
    </Card>
  )
}

// ── 主页面 ────────────────────────────────────────────────

export function Security() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [config, setConfig] = useState<SecurityConfig | null>(null)
  const [stats, setStats] = useState<SecurityStats | null>(null)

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

  useEffect(() => { void fetchData() }, [fetchData])

  if (loading) {
    return (
      <AdminPage title="安全中心" description="请求安全扫描、凭据遮蔽和风险检测">
        <div style={{ textAlign: 'center', padding: 40 }}><Spin /></div>
      </AdminPage>
    )
  }

  if (error) {
    return (
      <AdminPage title="安全中心" description="请求安全扫描、凭据遮蔽和风险检测">
        <Alert
          type="error"
          showIcon
          message="加载失败"
          description={error}
          action={<Button size="small" onClick={() => void fetchData()}>重试</Button>}
        />
      </AdminPage>
    )
  }

  return (
    <AdminPage title="安全中心" description="请求安全扫描、凭据遮蔽和风险事件监控">
      <StatsPanel stats={stats} />
      {config ? <ConfigPanel config={config} onSaved={(c) => { setConfig(c); message.success('安全配置已保存') }} /> : null}
      <RulesPanel />
      <NotificationsPanel />
      <EventsPanel />
    </AdminPage>
  )
}
