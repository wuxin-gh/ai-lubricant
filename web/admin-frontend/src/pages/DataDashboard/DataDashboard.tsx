import { useCallback, useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Popover,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Spin,
  Table,
  Tooltip,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import type { Dayjs } from 'dayjs'
import dayjs from 'dayjs'
import {
  FieldTimeOutlined,
  ReloadOutlined,
  BarChartOutlined,
  LineChartOutlined,
  ThunderboltFilled,
  DatabaseFilled,
  StarFilled,
  CloudUploadOutlined,
  CloudDownloadOutlined,
  PercentageOutlined,
  CheckOutlined,
  CloseOutlined,
  BulbOutlined,
} from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
import { getDashboardStats } from '../../api/dashboard'
import { getProviders } from '../../api/providers'
import { getApiKeys } from '../../api/apiKeys'
import type { ApiKey, DashboardRankingItem, DashboardStats, ProviderLite } from '../../types/admin'
import { UsageChart } from '../shared/UsageCharts'
import {
  type ChartType,
  datetimeToUnix,
  formatDuration,
  formatPercent,
  formatTokenWithUnit,
  formatTokenScaled,
  type TimeUnit,
  autoGrain,
  presetToRange,
  rangeLabel,
  toDateTimeLocal,
} from '../shared/chartUtils'

interface QueryFilters {
  start: string
  end: string
  grain: 'hour' | 'day' | 'week'
  provider: string
  apiKey: string
  model: string
}

const PRESET_KEYS = ['today', '1d', '7d', '14d', '30d', '90d'] as const
type PresetKey = (typeof PRESET_KEYS)[number] | 'custom'

function defaultFilters(): QueryFilters {
  const { start, end } = presetToRange('today')
  return { start, end, grain: autoGrain(start, end), provider: '', apiKey: '', model: '' }
}

function getSelectedPreset(start: string, end: string): PresetKey {
  for (const key of PRESET_KEYS) {
    const preset = presetToRange(key)
    if (preset.start === start && preset.end === end) return key
  }
  return 'custom'
}

function MetricValue({ children }: { children: ReactNode }) {
  return (
    <div style={{ width: '100%', flex: 1, minHeight: 20, display: 'flex', alignItems: 'center', lineHeight: 1.1, fontSize: 18, fontWeight: 600, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
      {children}
    </div>
  )
}

function MetricTile({
  icon,
  iconColor,
  label,
  value,
  extra,
  inlineValue,
  valueGap,
  labelGap,
  valueColor,
}: {
  icon: ReactNode
  iconColor: string
  label: ReactNode
  value: ReactNode
  extra?: ReactNode
  inlineValue?: boolean
  valueGap?: number
  labelGap?: number
  valueColor?: string
}) {
  return (
    <Card size="small" styles={{ body: { padding: '8px 12px', minHeight: 64 } }} style={{ height: '100%' }}>
      <Space direction="vertical" size={2} style={{ width: '100%', height: '100%' }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, lineHeight: 1 }}>
          <Space size={labelGap ?? 4} align="center" style={{ lineHeight: 1 }}>
            <span style={{ color: iconColor, display: 'inline-flex', alignItems: 'center' }}>{icon}</span>
            <Typography.Text type="secondary" style={{ fontSize: 12, lineHeight: 1 }}>{label}</Typography.Text>
          </Space>
          {inlineValue ? (
            <span style={{ fontSize: 16, fontWeight: 600, lineHeight: 1, whiteSpace: 'nowrap', color: valueColor }}>{value}</span>
          ) : null}
        </div>
        {inlineValue ? null : <div style={{ marginTop: valueGap ?? 0, width: '100%', flex: 1, display: 'flex' }}><MetricValue><span style={{ color: valueColor }}>{value}</span></MetricValue></div>}
        {extra ? <div style={{ minHeight: 12 }}>{extra}</div> : null}
      </Space>
    </Card>
  )
}

type RankingMetric = 'tokens' | 'requests' | 'success_rate' | 'failure_rate' | 'avg_duration_ms' | 'cache_hit_rate'

type RankingRow = DashboardRankingItem & { displayName: string }

function RankingTable({
  title,
  rows,
  metric,
  timeUnit,
  nameOf,
  compact,
}: {
  title: string
  rows?: DashboardRankingItem[]
  metric: RankingMetric
  timeUnit: TimeUnit
  nameOf?: (name: string) => string
  compact?: boolean
}) {
  const data: RankingRow[] = (rows ?? []).map((row) => ({ ...row, displayName: nameOf ? nameOf(row.name) : row.name }))
  const valueOf = (row: DashboardRankingItem) => {
    if (metric === 'tokens') return formatTokenScaled(row.tokens ?? 0, timeUnit)
    if (metric === 'requests') return Number(row.success_requests ?? row.requests ?? 0).toLocaleString('zh-CN')
    if (metric === 'success_rate') return formatPercent(row.success_rate ?? 0)
    if (metric === 'failure_rate') return formatPercent(row.failure_rate ?? 0)
    if (metric === 'avg_duration_ms') return formatDuration(row.avg_duration_ms ?? 0)
    return formatPercent(row.cache_hit_rate ?? 0)
  }
  // 成功率/失败率/响应时间/缓存命中率：数值本身就是占比或派生指标，不再额外显示"占比"列。
  const showShare = metric === 'tokens' || metric === 'requests'
  const shareOf = (row: DashboardRankingItem) => metric === 'requests' ? row.request_share ?? 0 : row.token_share ?? 0
  const valueColumnTitle = metric === 'tokens' ? '总tokens'
    : metric === 'requests' ? '成功请求数'
    : metric === 'success_rate' ? '成功率'
    : metric === 'failure_rate' ? '失败率'
    : metric === 'avg_duration_ms' ? '平均响应'
    : '命中率'

  const columns: ColumnsType<RankingRow> = [
    { title: '#', width: 42, render: (_v, _r, index) => index + 1 },
    { title: '名称', dataIndex: 'displayName', ellipsis: true, render: (v) => v },
    { title: valueColumnTitle, width: 110, align: 'right' as const, render: (_v, row) => valueOf(row) },
  ]
  if (metric === 'avg_duration_ms') {
    // 响应最快榜的均值已过滤失败请求，请求数展示同口径的成功请求数。
    columns.push({
      title: '请求数',
      width: 90,
      align: 'right' as const,
      render: (_v, row) => Number(row.success_requests ?? row.requests ?? 0).toLocaleString('zh-CN'),
    })
  }
  if (metric === 'success_rate' || metric === 'failure_rate') {
    columns.push({
      title: '请求数',
      width: 90,
      align: 'right' as const,
      render: (_v, row) => Number(row.requests ?? 0).toLocaleString('zh-CN'),
    })
  }
  if (metric === 'cache_hit_rate') {
    columns.push({
      title: '输入tokens',
      width: 110,
      align: 'right' as const,
      render: (_v, row) => formatTokenScaled(row.prompt_tokens ?? 0, timeUnit),
    })
  }
  if (showShare) {
    columns.push({
      title: '占比',
      width: 120,
      render: (_v, row) => {
        const share = shareOf(row)
        return (
          <Space direction="vertical" size={0} style={{ width: '100%' }}>
            <Typography.Text style={{ fontSize: 12 }}>{formatPercent(share)}</Typography.Text>
            <Progress percent={share * 100} size="small" showInfo={false} />
          </Space>
        )
      },
    })
  }

  return (
    <Card size="small" title={title} styles={{ body: { padding: compact ? 8 : 12 } }}>
      <Table<RankingRow>
        size="small"
        rowKey={(row) => row.name}
        dataSource={data}
        pagination={false}
        columns={columns}
      />
    </Card>
  )
}

const RANK_MEDAL_COLORS = ['#f59e0b', '#94a3b8', '#d97706']

function MiniRanking({
  title,
  icon,
  iconColor,
  rows,
  metric,
  timeUnit,
  nameOf,
}: {
  title: string
  icon?: ReactNode
  iconColor?: string
  rows?: DashboardRankingItem[]
  metric: RankingMetric
  timeUnit: TimeUnit
  nameOf?: (name: string) => string
}) {
  const data = (rows ?? []).slice(0, 3)
  const valueOf = (row: DashboardRankingItem) => {
    if (metric === 'tokens') return formatTokenScaled(row.tokens ?? 0, timeUnit)
    if (metric === 'requests') return Number(row.success_requests ?? row.requests ?? 0).toLocaleString('zh-CN')
    if (metric === 'success_rate') return formatPercent(row.success_rate ?? 0)
    if (metric === 'failure_rate') return formatPercent(row.failure_rate ?? 0)
    if (metric === 'avg_duration_ms') return formatDuration(row.avg_duration_ms ?? 0)
    return formatPercent(row.cache_hit_rate ?? 0)
  }
  // 仅使用量/请求次数榜显示占比；其它派生指标本身即占比，不再叠加。
  const showShare = metric === 'tokens' || metric === 'requests'
  const shareOf = (row: DashboardRankingItem) => metric === 'requests' ? row.request_share ?? 0 : row.token_share ?? 0
  const cardTitle = icon ? (
    <Space size={6} align="center">
      <span style={{ color: iconColor, display: 'inline-flex', alignItems: 'center' }}>{icon}</span>
      <span>{title}</span>
    </Space>
  ) : title
  return (
    <Card size="small" title={cardTitle} styles={{ body: { padding: '8px 12px' } }}>
      {data.length === 0 ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>暂无数据</Typography.Text>
      ) : (
        <Space direction="vertical" size={4} style={{ width: '100%' }}>
          {data.map((row, index) => (
            <div key={row.name} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, fontSize: 13 }}>
              <Space size={6} align="center" style={{ overflow: 'hidden' }}>
                <Typography.Text style={{ flex: '0 0 auto', fontWeight: 700, color: RANK_MEDAL_COLORS[index] ?? '#94a3b8' }}>{index + 1}</Typography.Text>
                <Typography.Text ellipsis style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{nameOf ? nameOf(row.name) : row.name}</Typography.Text>
              </Space>
              <Space size={8} align="center" style={{ flex: '0 0 auto' }}>
                <Typography.Text style={{ fontWeight: 600, color: iconColor ?? '#0ea5e9' }}>{valueOf(row)}</Typography.Text>
                {showShare ? (
                  <Typography.Text style={{ fontSize: 12, minWidth: 44, textAlign: 'right', color: '#10b981' }}>{formatPercent(shareOf(row))}</Typography.Text>
                ) : null}
              </Space>
            </div>
          ))}
        </Space>
      )}
    </Card>
  )
}

export function DataDashboard() {
  const initialFilters = useMemo(() => defaultFilters(), [])
  const [queryFilters, setQueryFilters] = useState<QueryFilters>(initialFilters)
  const [providerDraft, setProviderDraft] = useState('')
  const [apiKeyDraft, setApiKeyDraft] = useState('')
  const [modelDraft, setModelDraft] = useState('')
  const [tempStart, setTempStart] = useState(initialFilters.start)
  const [tempEnd, setTempEnd] = useState(initialFilters.end)
  const [tempPreset, setTempPreset] = useState<PresetKey>('today')
  const [stats, setStats] = useState<DashboardStats | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [providers, setProviders] = useState<ProviderLite[]>([])
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])
  const [providerLoading, setProviderLoading] = useState(true)
  const [apiKeyLoading, setApiKeyLoading] = useState(true)
  const [chartType, setChartType] = useState<ChartType>('line')
  const [timeUnit, setTimeUnit] = useState<TimeUnit>('auto')
  const [timePopoverOpen, setTimePopoverOpen] = useState(false)
  const [datePanelOpen, setDatePanelOpen] = useState(false)

  const providerOptions = useMemo(() => providers.map((p) => ({ value: p.name, label: p.remark || p.name })).filter((item) => item.value).sort((a, b) => a.label.localeCompare(b.label, 'zh-Hans-CN')), [providers])
  const apiKeyOptions = useMemo(() => apiKeys.map((k) => ({ value: k.name, label: k.name })).filter((item) => item.value).sort((a, b) => a.label.localeCompare(b.label, 'zh-Hans-CN')), [apiKeys])
  const modelOptions = useMemo(() => {
    const sourceProviders = providerDraft ? providers.filter((p) => p.name === providerDraft) : providers
    return [...new Set(sourceProviders.flatMap((p) => p.models ?? []))].filter(Boolean).sort()
  }, [providerDraft, providers])

  const rangeFilters = useMemo(() => ({
    start: queryFilters.start,
    end: queryFilters.end,
    grain: queryFilters.grain,
  }), [queryFilters])

  const fetchStats = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getDashboardStats({
        start: datetimeToUnix(queryFilters.start),
        end: datetimeToUnix(queryFilters.end),
        grain: queryFilters.grain,
        section: 'all',
        provider: queryFilters.provider,
        api_key: queryFilters.apiKey,
        model: queryFilters.model,
      })
      setStats(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载仪表盘数据失败')
    } finally {
      setLoading(false)
    }
  }, [queryFilters])

  useEffect(() => { void fetchStats() }, [fetchStats])

  useEffect(() => {
    let cancelled = false
    async function loadOptions() {
      setProviderLoading(true)
      setApiKeyLoading(true)
      try {
        const [providerData, apiKeyData] = await Promise.all([
          getProviders({ lite: true }).catch(() => []),
          getApiKeys().catch(() => ({ enabled: false, keys: [] })),
        ])
        if (!cancelled) {
          setProviders(providerData)
          setApiKeys(apiKeyData.keys ?? [])
        }
      } finally {
        if (!cancelled) {
          setProviderLoading(false)
          setApiKeyLoading(false)
        }
      }
    }
    void loadOptions()
    return () => { cancelled = true }
  }, [])

  const summary = stats?.summary
  const totalTokens = summary?.total_tokens ?? 0
  const requests = summary?.requests ?? 0
  const inputTokens = summary?.prompt_tokens ?? 0
  const outputTokens = summary?.completion_tokens ?? 0
  const cacheRead = summary?.cached_tokens ?? 0
  const cacheWrite = summary?.cache_creation_tokens ?? 0
  const reasoningTokens = summary?.reasoning_tokens ?? 0
  const reasoningRate = summary?.reasoning_request_rate ?? 0
  const rankings = stats?.rankings
  const hasProviderFilter = Boolean(queryFilters.provider)
  const hasModelFilter = Boolean(queryFilters.model)
  const showRankings = !(hasProviderFilter && hasModelFilter)
  const showModelRankings = showRankings && !hasModelFilter
  const showProviderRankings = showRankings && !hasProviderFilter
  const providerRemarkByName = useMemo(() => Object.fromEntries(providers.map((p) => [p.name, p.remark || p.name])), [providers])
  const modelLabel = useCallback((name: string) => name, [])
  const providerLabel = useCallback((name: string) => providerRemarkByName[name] || name, [providerRemarkByName])
  const hitRate = inputTokens > 0 ? cacheRead / inputTokens : 0

  const updateProvider = useCallback((v: string | undefined) => {
    const provider = v ?? ''
    setProviderDraft(provider)
    setQueryFilters((cur) => {
      if (provider) {
        const keepModels = providers.find((p) => p.name === provider)?.models ?? []
        const model = cur.model && !keepModels.includes(cur.model) ? '' : cur.model
        setModelDraft(model)
        return { ...cur, provider, model }
      }
      return { ...cur, provider }
    })
  }, [providers])

  const updateApiKey = useCallback((v: string | undefined) => {
    setApiKeyDraft(v ?? '')
    setQueryFilters((cur) => ({ ...cur, apiKey: v ?? '' }))
  }, [])

  const updateModel = useCallback((v: string | undefined) => {
    setModelDraft(v ?? '')
    setQueryFilters((cur) => ({ ...cur, model: v ?? '' }))
  }, [])

  const refresh = useCallback(() => {
    setQueryFilters((cur) => ({ ...cur }))
  }, [])

  const openTimePopover = useCallback(() => {
    setTempStart(queryFilters.start)
    setTempEnd(queryFilters.end)
    setTempPreset(getSelectedPreset(queryFilters.start, queryFilters.end))
    setDatePanelOpen(false)
    setTimePopoverOpen(true)
  }, [queryFilters])

  const applyTime = useCallback(() => {
    const grain = autoGrain(tempStart, tempEnd)
    setQueryFilters((cur) => ({ ...cur, start: tempStart, end: tempEnd, grain }))
    setTimePopoverOpen(false)
  }, [tempEnd, tempStart])

  const currentTimeLabel = useMemo(() => {
    const preset = getSelectedPreset(queryFilters.start, queryFilters.end)
    return rangeLabel(queryFilters.start, queryFilters.end, preset)
  }, [queryFilters.end, queryFilters.start])

  const timePopoverContent = useMemo(() => (
    <Space direction="vertical" size={12} style={{ width: 380 }}>
      <Segmented
        block
        value={(tempPreset as string) === 'custom' ? '自定义' : tempPreset}
        onChange={(value) => {
          const raw = String(value)
          if (raw === '自定义') return
          const preset = raw as PresetKey
          if (preset === 'custom') return
          const { start, end } = presetToRange(preset)
          setTempStart(start)
          setTempEnd(end)
          setTempPreset(preset)
        }}
        options={[
          { label: '当天', value: 'today' },
          { label: '1d', value: '1d' },
          { label: '7d', value: '7d' },
          { label: '14d', value: '14d' },
          { label: '30d', value: '30d' },
          { label: '90d', value: '90d' },
        ]}
      />
      <Row gutter={12} align="stretch">
        <Col span={12}>
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            <div>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>开始时间</Typography.Text>
              <DatePicker
                showTime
                value={tempStart ? dayjs(tempStart) : null}
                onChange={(d: Dayjs | null) => {
                  if (!d) return
                  const nextStart = toDateTimeLocal(d.toDate())
                  setTempStart(nextStart)
                  setTempPreset(getSelectedPreset(nextStart, tempEnd))
                }}
                style={{ width: '100%' }}
              />
            </div>
            <div>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>结束时间</Typography.Text>
              <DatePicker
                showTime
                value={tempEnd ? dayjs(tempEnd) : null}
                onChange={(d: Dayjs | null) => {
                  if (!d) return
                  const nextEnd = toDateTimeLocal(d.toDate())
                  setTempEnd(nextEnd)
                  setTempPreset(getSelectedPreset(tempStart, nextEnd))
                }}
                style={{ width: '100%' }}
              />
            </div>
          </Space>
        </Col>
      </Row>
      <Space style={{ justifyContent: 'flex-end', width: '100%' }}>
        <Button icon={<CloseOutlined />} onClick={() => setTimePopoverOpen(false)}>取消</Button>
        <Button type="primary" icon={<CheckOutlined />} onClick={applyTime}>确认</Button>
      </Space>
    </Space>
  ), [applyTime, datePanelOpen, tempEnd, tempStart, tempPreset])

  if (loading && !stats) {
    return (
      <AdminPage>
        <div style={{ padding: 40, textAlign: 'center' }}><Spin /></div>
      </AdminPage>
    )
  }

  if (error) {
    return (
      <AdminPage>
        <Alert type="error" showIcon message="加载失败" description={error} action={<Button size="small" onClick={fetchStats}>重试</Button>} />
      </AdminPage>
    )
  }

  return (
    <AdminPage>
      {/* 第一排：使用统计标题 + 说明；渠道 / 图表类型 / 单位 / 时间 / 刷新在同一列 */}
      <Card size="small" styles={{ body: { padding: 16, minHeight: 116 } }}>
        <Row gutter={[16, 12]} align="middle" wrap={false}>
          <Col flex="auto">
            <Space direction="vertical" size={2}>
              <Typography.Title level={4} style={{ margin: 0 }}>使用统计</Typography.Title>
              <Typography.Text type="secondary" style={{ fontSize: 13 }}>查看 AI 模型的使用情况和成本统计</Typography.Text>
            </Space>
          </Col>
          <Col>
            <Card size="small" styles={{ body: { padding: 8, height: '100%' } }} style={{ height: '100%' }}>
              <Space size={6}>
                <Select
                  value={providerDraft || undefined}
                  onChange={updateProvider}
                  disabled={providerLoading}
                  allowClear
                  placeholder="全部渠道"
                  style={{ width: 150 }}
                  options={providerOptions.map((p) => ({ value: p.value, label: p.label }))}
                />
                <Select
                  value={apiKeyDraft || undefined}
                  onChange={updateApiKey}
                  disabled={apiKeyLoading}
                  allowClear
                  placeholder="全部 API Key"
                  style={{ width: 170 }}
                  options={apiKeyOptions.map((k) => ({ value: k.value, label: k.label }))}
                />
                <Select
                  value={modelDraft || undefined}
                  onChange={updateModel}
                  allowClear
                  placeholder="全部模型"
                  style={{ width: 150 }}
                  options={modelOptions.map((m) => ({ value: m, label: m }))}
                />
              </Space>
            </Card>
          </Col>
          <Col>
            <Card size="small" styles={{ body: { padding: 6, height: '100%' } }} style={{ height: '100%' }}>
              <Segmented
                value={chartType}
                onChange={(v) => setChartType(v as ChartType)}
                options={[
                  { label: '柱状图', value: 'bar', icon: <BarChartOutlined /> },
                  { label: '驼峰图', value: 'line', icon: <LineChartOutlined /> },
                ]}
              />
            </Card>
          </Col>
          <Col>
            <Card size="small" styles={{ body: { padding: 6, height: '100%' } }} style={{ height: '100%' }}>
              <Segmented
                value={timeUnit}
                onChange={(v) => setTimeUnit(v as TimeUnit)}
                options={[
                  { label: 'M', value: 'M' },
                  { label: '万', value: '万' },
                  { label: '亿', value: '亿' },
                  { label: 'auto', value: 'auto' },
                ]}
              />
            </Card>
          </Col>
          <Col>
            <Space size={8} style={{ height: '100%' }}>
              <Popover
                trigger="click"
                open={timePopoverOpen}
                onOpenChange={setTimePopoverOpen}
                placement="bottomRight"
                content={timePopoverContent}
              >
                <Button color="blue" variant="outlined" icon={<FieldTimeOutlined />} onClick={openTimePopover}>{currentTimeLabel}</Button>
              </Popover>
              <Button color="green" variant="solid" icon={<ReloadOutlined />} onClick={refresh} loading={loading}>刷新</Button>
            </Space>
          </Col>
        </Row>
      </Card>

      {/* 第二排：左卡片（真实消耗 + 关键指标 + 明细） + 右卡片（Top3 榜单） */}
      <Row gutter={[12, 12]} align="stretch">
        <Col xs={24} lg={16}>
          <Card size="small" styles={{ body: { padding: 16, height: '100%', display: 'flex', flexDirection: 'column' } }} style={{ height: '100%' }}>
            {/* 前两排：真实消耗跨两排在左（占约三卡片宽），右侧上排思考占比/缓存命中率，下排总请求数/平均响应 */}
            <Row gutter={[8, 8]} align="stretch" style={{ flex: 2 }}>
              <Col xs={24} md={13} lg={14}>
                {/* 真实消耗：左侧、无卡片边框，跨两排，icon 前置为独立小图标块 */}
                <div style={{ height: '100%', display: 'flex', alignItems: 'center', gap: 14, padding: '4px 4px' }}>
                  <div style={{ flex: '0 0 auto', width: 44, height: 44, borderRadius: 10, background: 'rgba(14,165,233,0.12)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                    <ThunderboltFilled style={{ color: '#0ea5e9', fontSize: 22 }} />
                  </div>
                  <div style={{ minWidth: 0 }}>
                    <Typography.Text type="secondary" style={{ fontSize: 13, lineHeight: 1, display: 'block' }}>真实消耗 Tokens</Typography.Text>
                    <Space size={6} align="baseline" style={{ lineHeight: 1.1, marginTop: 10 }}>
                      <Typography.Text style={{ fontSize: 34, fontWeight: 600, lineHeight: 1, color: '#0ea5e9' }}>{Math.round(totalTokens).toLocaleString('zh-CN')}</Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 11, fontWeight: 400, lineHeight: 1 }}>≈</Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 11, fontWeight: 400, lineHeight: 1 }}>{formatTokenWithUnit(totalTokens, timeUnit).split('≈')[1]?.trim()}</Typography.Text>
                    </Space>
                  </div>
                </div>
              </Col>
              <Col xs={24} md={11} lg={10}>
                <Row gutter={[8, 8]} align="stretch" style={{ height: '100%' }}>
                  {/* 第一排右侧：思考占比、缓存命中率 */}
                  <Col xs={12} lg={12}>
                    <MetricTile icon={<PercentageOutlined />} iconColor="#7c3aed" label="思考占比" inlineValue valueColor="#7c3aed" value={formatPercent(reasoningRate)}
                      extra={<Progress percent={reasoningRate * 100} size="small" showInfo={false} strokeColor="#8b5cf6" />} />
                  </Col>
                  <Col xs={12} lg={12}>
                    <MetricTile icon={<PercentageOutlined />} iconColor="#06b6d4" label="缓存命中率" inlineValue valueColor="#06b6d4" value={formatPercent(hitRate)}
                      extra={<Progress percent={hitRate * 100} size="small" showInfo={false} strokeColor="#22c55e" />} />
                  </Col>
                  {/* 第二排右侧：总请求数、平均响应 */}
                  <Col xs={12} lg={12}>
                    <Card size="small" styles={{ body: { padding: '8px 12px', height: '100%' } }} style={{ height: '100%' }}>
                      <Space direction="vertical" size={2} style={{ width: '100%', height: '100%', justifyContent: 'center' }}>
                        <Space size={4} align="center" style={{ lineHeight: 1 }}>
                          <ThunderboltFilled style={{ color: '#10b981' }} />
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>总请求数</Typography.Text>
                        </Space>
                        <Typography.Text style={{ fontSize: 18, fontWeight: 600, marginTop: 8, color: '#10b981' }}>{requests.toLocaleString('zh-CN')}</Typography.Text>
                      </Space>
                    </Card>
                  </Col>
                  <Col xs={12} lg={12}>
                    <MetricTile icon={<FieldTimeOutlined />} iconColor="#0ea5e9" label="平均响应" valueColor="#0ea5e9" value={formatDuration(summary?.avg_duration_ms ?? 0)} valueGap={8} />
                  </Col>
                </Row>
              </Col>
            </Row>
            {/* 第三排：输入 / 输出 / 缓存创建 / 缓存命中 / 思考（icon 与项名拉开间距、值加色） */}
            <Row gutter={[8, 8]} style={{ marginTop: 10, flex: 1 }} align="stretch">
              <Col xs={12} md={6} lg={5}><MetricTile icon={<CloudDownloadOutlined />} iconColor="#3b82f6" label="输入" valueColor="#3b82f6" value={formatTokenScaled(inputTokens, timeUnit)} valueGap={6} labelGap={8} /></Col>
              <Col xs={12} md={6} lg={5}><MetricTile icon={<CloudUploadOutlined />} iconColor="#10b981" label="输出" valueColor="#10b981" value={formatTokenScaled(outputTokens, timeUnit)} valueGap={6} labelGap={8} /></Col>
              <Col xs={12} md={6} lg={5}><MetricTile icon={<DatabaseFilled />} iconColor="#8b5cf6" label={<Tooltip title="缓存创建是输入 token 的明细，已经计入输入，不应再与输入相加。">缓存创建</Tooltip>} valueColor="#8b5cf6" value={formatTokenScaled(cacheWrite, timeUnit)} valueGap={6} labelGap={8} /></Col>
              <Col xs={12} md={6} lg={5}><MetricTile icon={<StarFilled />} iconColor="#f59e0b" label={<Tooltip title="缓存命中是输入 token 的明细，已经计入输入，不应再与输入相加。">缓存命中</Tooltip>} valueColor="#f59e0b" value={formatTokenScaled(cacheRead, timeUnit)} valueGap={6} labelGap={8} /></Col>
              <Col xs={12} md={6} lg={4}><MetricTile icon={<BulbOutlined />} iconColor="#a855f7" label="思考" valueColor="#a855f7" value={formatTokenScaled(reasoningTokens, timeUnit)} valueGap={6} labelGap={8} /></Col>
            </Row>
          </Card>
        </Col>
        <Col xs={24} lg={8}>
          <Space direction="vertical" size={12} style={{ width: '100%', height: '100%' }}>
            <MiniRanking title="模型 Top3" icon={<BarChartOutlined />} iconColor="#3b82f6" rows={rankings?.model_usage_top} metric="tokens" timeUnit={timeUnit} nameOf={modelLabel} />
            <MiniRanking title="渠道 Top3" icon={<DatabaseFilled />} iconColor="#8b5cf6" rows={rankings?.provider_usage_top} metric="tokens" timeUnit={timeUnit} nameOf={providerLabel} />
          </Space>
        </Col>
      </Row>

      <Card size="small" title="使用趋势">
        <UsageChart metric="tokenTrend" scope="summary" series={stats?.series ?? {}} filters={rangeFilters} chartType={chartType} />
      </Card>
      <Card size="small" title="请求次数">
        <UsageChart metric="calls" scope="summary" series={stats?.series ?? {}} filters={rangeFilters} chartType={chartType} />
      </Card>
      <Card size="small" title="失败率">
        <UsageChart metric="failureRate" scope="summary" series={stats?.series ?? {}} filters={rangeFilters} chartType={chartType} />
      </Card>
      <Card size="small" title="响应时间">
        <UsageChart metric="duration" scope="summary" series={stats?.series ?? {}} filters={rangeFilters} chartType={chartType} />
      </Card>

      {showRankings && (
        <Card size="small" title="排行榜">
          {showModelRankings && (
            <>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>模型排行榜</Typography.Text>
              <Row gutter={[12, 12]} style={{ marginTop: 6, marginBottom: 16 }}>
                <Col xs={24} lg={12}><RankingTable title="使用量前 10 模型" rows={rankings?.model_usage_top} metric="tokens" timeUnit={timeUnit} nameOf={modelLabel} /></Col>
                <Col xs={24} lg={12}><RankingTable title="请求次数前 10 模型" rows={rankings?.model_requests_top} metric="requests" timeUnit={timeUnit} nameOf={modelLabel} /></Col>
              </Row>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>模型指标排行</Typography.Text>
              <Row gutter={[12, 12]} style={{ marginTop: 6 }}>
                <Col xs={24} lg={8}><RankingTable title="响应最快前 10 模型" rows={rankings?.model_speed_top} metric="avg_duration_ms" timeUnit={timeUnit} nameOf={modelLabel} compact /></Col>
                <Col xs={24} lg={8}><RankingTable title="缓存命中率前 10 模型" rows={rankings?.model_cache_hit_top} metric="cache_hit_rate" timeUnit={timeUnit} nameOf={modelLabel} compact /></Col>
                <Col xs={24} lg={8}><RankingTable title="失败率前 10 模型" rows={rankings?.model_failure_rate_top} metric="failure_rate" timeUnit={timeUnit} nameOf={modelLabel} compact /></Col>
              </Row>
              {rankings?.custom_model_usage_top && rankings.custom_model_usage_top.length > 0 && (
                <>
                  <Typography.Text type="secondary" style={{ fontSize: 12, marginTop: 16, display: 'block' }}>自定义模型 / 模型组占用（次要）</Typography.Text>
                  <Row gutter={[12, 12]} style={{ marginTop: 6 }}>
                    <Col xs={24} lg={12}><RankingTable title="使用量前 10 自定义模型" rows={rankings.custom_model_usage_top} metric="tokens" timeUnit={timeUnit} nameOf={modelLabel} /></Col>
                  </Row>
                </>
              )}
            </>
          )}
          {showProviderRankings && (
            <>
              <Typography.Text type="secondary" style={{ fontSize: 12, marginTop: 24, display: 'block' }}>渠道排行榜</Typography.Text>
              <Row gutter={[12, 12]} style={{ marginTop: 6, marginBottom: 16 }}>
                <Col xs={24} lg={12}><RankingTable title="使用量前 10 渠道" rows={rankings?.provider_usage_top} metric="tokens" timeUnit={timeUnit} nameOf={providerLabel} /></Col>
                <Col xs={24} lg={12}><RankingTable title="请求次数前 10 渠道" rows={rankings?.provider_requests_top} metric="requests" timeUnit={timeUnit} nameOf={providerLabel} /></Col>
              </Row>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>渠道指标排行</Typography.Text>
              <Row gutter={[12, 12]} style={{ marginTop: 6 }}>
                <Col xs={24} lg={8}><RankingTable title="成功率前 10 渠道" rows={rankings?.provider_success_rate_top} metric="success_rate" timeUnit={timeUnit} nameOf={providerLabel} compact /></Col>
                <Col xs={24} lg={8}><RankingTable title="响应最快前 10 渠道" rows={rankings?.provider_speed_top} metric="avg_duration_ms" timeUnit={timeUnit} nameOf={providerLabel} compact /></Col>
                <Col xs={24} lg={8}><RankingTable title="缓存命中率前 10 渠道" rows={rankings?.provider_cache_hit_top} metric="cache_hit_rate" timeUnit={timeUnit} nameOf={providerLabel} compact /></Col>
              </Row>
              <Row gutter={[12, 12]} style={{ marginTop: 12 }}>
                <Col xs={24} lg={8}><RankingTable title="失败率前 10 渠道" rows={rankings?.provider_failure_rate_top} metric="failure_rate" timeUnit={timeUnit} nameOf={providerLabel} compact /></Col>
              </Row>
            </>
          )}
        </Card>
      )}
    </AdminPage>
  )
}
