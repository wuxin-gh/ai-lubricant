import { useState, useEffect, useCallback, useMemo } from 'react'
import { Alert, Button, Card, Col, DatePicker, Row, Segmented, Select, Space, Spin, Statistic, Tabs, Typography } from 'antd'
import dayjs, { type Dayjs } from 'dayjs'
import { AdminPage } from '../shared/AdminPage'
import { getDashboardStats } from '../../api/dashboard'
import { getProviders } from '../../api/providers'
import { getApiKeys } from '../../api/apiKeys'
import type { ApiKey, DashboardStats, ProviderSummary } from '../../types/admin'
import { UsageChart } from '../shared/UsageCharts'
import {
  type ChartType,
  type Grain,
  type RangeFilters,
  datetimeToUnix,
  formatCount,
  toDateTimeLocal,
} from '../shared/chartUtils'

interface QueryFilters extends RangeFilters {
  provider: string
  model: string
}

function defaultFilters(): QueryFilters {
  const end = new Date()
  const start = new Date(end.getTime() - 24 * 60 * 60 * 1000)
  return {
    start: toDateTimeLocal(start),
    end: toDateTimeLocal(end),
    grain: 'hour',
    provider: '',
    model: '',
  }
}

function emptySeries(stats: DashboardStats | null | undefined) {
  return stats?.series ?? {}
}

function ChartTypeSwitch({ value, onChange }: { value: ChartType; onChange: (value: ChartType) => void }) {
  return (
    <Segmented
      size="small"
      value={value}
      onChange={(v) => onChange(v as ChartType)}
      options={[
        { label: '柱状图', value: 'bar' },
        { label: '折线图', value: 'line' },
      ]}
    />
  )
}

function MetricGrid({ stats, filters, scope, chartType }: { stats: DashboardStats | null; filters: RangeFilters; scope: 'summary' | 'provider' | 'api_key'; chartType: ChartType }) {
  const series = emptySeries(stats)
  return (
    <Row gutter={[12, 12]}>
      <Col xs={24} xl={12}>
        <UsageChart title="区间 Token 消耗" metric="token" scope={scope} series={series} filters={filters} chartType={chartType} />
      </Col>
      <Col xs={24} xl={12}>
        <UsageChart title="区间请求次数" metric="calls" scope={scope} series={series} filters={filters} chartType={chartType} />
      </Col>
      <Col xs={24} xl={12}>
        <UsageChart title="区间模型消耗" metric="modelToken" scope={scope} series={series} filters={filters} chartType={chartType} />
      </Col>
      <Col xs={24} xl={12}>
        <UsageChart title="区间成功 / 失败" metric="successFail" scope={scope} series={series} filters={filters} chartType={chartType} />
      </Col>
      <Col xs={24}>
        <UsageChart title="区间响应耗时" metric="duration" scope={scope} series={series} filters={filters} chartType={chartType} />
      </Col>
    </Row>
  )
}

export function DataDashboard() {
  const initialFilters = useMemo(() => defaultFilters(), [])
  const [draftFilters, setDraftFilters] = useState<QueryFilters>(initialFilters)
  const [queryFilters, setQueryFilters] = useState<QueryFilters>(initialFilters)
  const [providers, setProviders] = useState<ProviderSummary[]>([])
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])
  const [loading, setLoading] = useState(true)
  const [providerLoading, setProviderLoading] = useState(true)
  const [apiKeyLoading, setApiKeyLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [stats, setStats] = useState<DashboardStats | null>(null)
  const [providerStats, setProviderStats] = useState<DashboardStats | null>(null)
  const [apiKeyStats, setApiKeyStats] = useState<DashboardStats | null>(null)
  const [providerStatsLoading, setProviderStatsLoading] = useState(false)
  const [apiKeyStatsLoading, setApiKeyStatsLoading] = useState(false)
  const [selectedProvider, setSelectedProvider] = useState('')
  const [selectedApiKey, setSelectedApiKey] = useState('')
  const [summaryChartType, setSummaryChartType] = useState<ChartType>('bar')
  const [providerChartType, setProviderChartType] = useState<ChartType>('bar')
  const [apiKeyChartType, setApiKeyChartType] = useState<ChartType>('bar')

  const rangeFilters: RangeFilters = useMemo(() => ({
    start: queryFilters.start,
    end: queryFilters.end,
    grain: queryFilters.grain,
  }), [queryFilters.start, queryFilters.end, queryFilters.grain])

  const fetchStats = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getDashboardStats({
        start: datetimeToUnix(queryFilters.start),
        end: datetimeToUnix(queryFilters.end),
        grain: queryFilters.grain,
        section: 'all',
        model: queryFilters.model,
      })
      setStats(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载仪表盘数据失败')
    } finally {
      setLoading(false)
    }
  }, [queryFilters])

  const fetchProviderStats = useCallback(async () => {
    if (!selectedProvider) {
      setProviderStats(null)
      return
    }
    setProviderStatsLoading(true)
    try {
      const data = await getDashboardStats({
        start: datetimeToUnix(queryFilters.start),
        end: datetimeToUnix(queryFilters.end),
        grain: queryFilters.grain,
        section: 'all',
        provider: selectedProvider,
        model: queryFilters.model,
      })
      setProviderStats(data)
    } catch {
      setProviderStats(null)
    } finally {
      setProviderStatsLoading(false)
    }
  }, [queryFilters, selectedProvider])

  const fetchApiKeyStats = useCallback(async () => {
    if (!selectedApiKey) {
      setApiKeyStats(null)
      return
    }
    setApiKeyStatsLoading(true)
    try {
      const data = await getDashboardStats({
        start: datetimeToUnix(queryFilters.start),
        end: datetimeToUnix(queryFilters.end),
        grain: queryFilters.grain,
        section: 'all',
        api_key: selectedApiKey,
        model: queryFilters.model,
      })
      setApiKeyStats(data)
    } catch {
      setApiKeyStats(null)
    } finally {
      setApiKeyStatsLoading(false)
    }
  }, [queryFilters, selectedApiKey])

  useEffect(() => { void fetchStats() }, [fetchStats])
  useEffect(() => { void fetchProviderStats() }, [fetchProviderStats])
  useEffect(() => { void fetchApiKeyStats() }, [fetchApiKeyStats])

  useEffect(() => {
    let cancelled = false
    async function loadOptions() {
      setProviderLoading(true)
      setApiKeyLoading(true)
      try {
        const [providerData, apiKeyData] = await Promise.all([
          getProviders().catch(() => []),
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

  const providerOptions = useMemo(() => providers.map((provider) => provider.name).filter(Boolean).sort(), [providers])
  const apiKeyOptions = useMemo(() => apiKeys.map((key) => key.name).filter(Boolean).sort(), [apiKeys])
  const modelOptions = useMemo(() => {
    const sourceProviders = draftFilters.provider
      ? providers.filter((provider) => provider.name === draftFilters.provider)
      : providers
    return [...new Set(sourceProviders.flatMap((provider) => provider.models ?? []))].filter(Boolean).sort()
  }, [draftFilters.provider, providers])

  const summary = stats?.summary

  const updateDraft = (patch: Partial<QueryFilters>) => {
    setDraftFilters((current) => ({ ...current, ...patch }))
  }

  const handleProviderChange = (provider: string) => {
    const nextProvider = provider
    const models = nextProvider
      ? providers.find((item) => item.name === nextProvider)?.models ?? []
      : providers.flatMap((item) => item.models ?? [])
    updateDraft({
      provider: nextProvider,
      model: models.includes(draftFilters.model) ? draftFilters.model : '',
    })
    setSelectedProvider(nextProvider)
  }

  const applyFilters = () => {
    setQueryFilters(draftFilters)
    if (draftFilters.provider) setSelectedProvider(draftFilters.provider)
  }

  const filterBar = (
    <Card size="small" title="筛选" extra={<Typography.Text type="secondary">按时间、颗粒、渠道和模型查询数据</Typography.Text>}>
      <Row gutter={[12, 12]} align="bottom">
        <Col xs={24} sm={12} lg={5}>
          <div style={{ marginBottom: 6 }}><Typography.Text type="secondary" style={{ fontSize: 12 }}>开始时间</Typography.Text></div>
          <DatePicker showTime value={draftFilters.start ? dayjs(draftFilters.start) : null} onChange={(d: Dayjs | null) => updateDraft({ start: d ? d.format('YYYY-MM-DDTHH:mm') : '' })} style={{ width: '100%' }} />
        </Col>
        <Col xs={24} sm={12} lg={5}>
          <div style={{ marginBottom: 6 }}><Typography.Text type="secondary" style={{ fontSize: 12 }}>结束时间</Typography.Text></div>
          <DatePicker showTime value={draftFilters.end ? dayjs(draftFilters.end) : null} onChange={(d: Dayjs | null) => updateDraft({ end: d ? d.format('YYYY-MM-DDTHH:mm') : '' })} style={{ width: '100%' }} />
        </Col>
        <Col xs={24} sm={12} lg={3}>
          <div style={{ marginBottom: 6 }}><Typography.Text type="secondary" style={{ fontSize: 12 }}>时间颗粒</Typography.Text></div>
          <Select value={draftFilters.grain} onChange={(v: Grain) => updateDraft({ grain: v })} style={{ width: '100%' }} options={[{ value: 'hour', label: '小时' }, { value: 'day', label: '天' }, { value: 'week', label: '周' }]} />
        </Col>
        <Col xs={24} sm={12} lg={4}>
          <div style={{ marginBottom: 6 }}><Typography.Text type="secondary" style={{ fontSize: 12 }}>渠道</Typography.Text></div>
          <Select value={draftFilters.provider || undefined} onChange={(v) => handleProviderChange(v ?? '')} disabled={providerLoading} style={{ width: '100%' }} allowClear placeholder="全部" options={providerOptions.map((provider) => ({ value: provider, label: provider }))} />
        </Col>
        <Col xs={24} sm={12} lg={5}>
          <div style={{ marginBottom: 6 }}><Typography.Text type="secondary" style={{ fontSize: 12 }}>模型</Typography.Text></div>
          <Select value={draftFilters.model || undefined} onChange={(v) => updateDraft({ model: v ?? '' })} disabled={providerLoading} style={{ width: '100%' }} allowClear placeholder="全部" showSearch options={modelOptions.map((model) => ({ value: model, label: model }))} />
        </Col>
        <Col xs={24} sm={12} lg={2}>
          <Button type="primary" loading={loading} onClick={applyFilters} block>查询</Button>
        </Col>
      </Row>
    </Card>
  )

  if (loading && !stats) {
    return (
      <AdminPage title="数据仪表盘" description="按汇总、渠道和 API Key 分层查看运行数据">
        {filterBar}
        <Card size="small" title="加载中" extra={<Typography.Text type="secondary">正在获取数据...</Typography.Text>}>
          <div style={{ padding: '40px', textAlign: 'center' }}><Spin /></div>
        </Card>
      </AdminPage>
    )
  }

  if (error) {
    return (
      <AdminPage title="数据仪表盘" description="按汇总、渠道和 API Key 分层查看运行数据">
        {filterBar}
        <Alert type="error" showIcon message="加载失败" description={error} action={<Button size="small" onClick={() => void fetchStats()}>重试</Button>} />
      </AdminPage>
    )
  }

  return (
    <AdminPage title="数据仪表盘" description="按汇总、渠道和 API Key 分层查看运行数据">
      {filterBar}

      <Row gutter={12}>
        <Col xs={24} md={8}>
          <Card size="small" style={{ borderLeft: '3px solid var(--blue)' }}>
            <Statistic title="请求与Token" value={`${formatCount(summary?.requests)} · ${formatCount(summary?.total_tokens)} tokens`} valueStyle={{ fontSize: 20 }} />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {`入 ${formatCount(summary?.prompt_tokens)} · 出 ${formatCount(summary?.completion_tokens)} · 读 ${formatCount(summary?.cached_tokens)} · 写 ${formatCount(summary?.cache_creation_tokens)}`}
            </Typography.Text>
          </Card>
        </Col>
        <Col xs={24} md={8}>
          <Card size="small" style={{ borderLeft: '3px solid var(--green)' }}>
            <Statistic title="平均TPM" value={formatCount(summary?.avg_tpm)} valueStyle={{ fontSize: 20 }} />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>每分钟平均 Token 消耗</Typography.Text>
          </Card>
        </Col>
        <Col xs={24} md={8}>
          <Card size="small" style={{ borderLeft: '3px solid var(--yellow)' }}>
            <Statistic title="平均耗时" value={`${((summary?.avg_duration_ms ?? 0) / 1000).toFixed(2)}s`} valueStyle={{ fontSize: 20 }} />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>{`错误 ${formatCount(summary?.error_count)} · 重试 ${formatCount(summary?.retry_count)}`}</Typography.Text>
          </Card>
        </Col>
      </Row>

      <Card size="small" title="数据分析">
        <Tabs
          items={[
            {
              key: 'summary',
              label: '汇总趋势',
              children: (
                <Space direction="vertical" size={12} style={{ width: '100%' }}>
                  <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                    <ChartTypeSwitch value={summaryChartType} onChange={setSummaryChartType} />
                  </div>
                  <MetricGrid stats={stats} filters={rangeFilters} scope="summary" chartType={summaryChartType} />
                </Space>
              ),
            },
            {
              key: 'provider',
              label: '渠道层级',
              children: (
                <Space direction="vertical" size={12} style={{ width: '100%' }}>
                  <Space wrap>
                    <Select value={selectedProvider || undefined} onChange={(v) => setSelectedProvider(v ?? '')} disabled={providerLoading} allowClear showSearch placeholder="选择渠道" style={{ minWidth: 220 }} options={providerOptions.map((provider) => ({ value: provider, label: provider }))} />
                    <ChartTypeSwitch value={providerChartType} onChange={setProviderChartType} />
                  </Space>
                  {!selectedProvider ? (
                    <Alert type="info" showIcon message="请选择一个渠道查看该渠道的分层统计。" />
                  ) : providerStatsLoading ? (
                    <div style={{ padding: 40, textAlign: 'center' }}><Spin /></div>
                  ) : (
                    <MetricGrid stats={providerStats} filters={rangeFilters} scope="provider" chartType={providerChartType} />
                  )}
                </Space>
              ),
            },
            {
              key: 'api-key',
              label: 'API Key 层级',
              children: (
                <Space direction="vertical" size={12} style={{ width: '100%' }}>
                  <Space wrap>
                    <Select value={selectedApiKey || undefined} onChange={(v) => setSelectedApiKey(v ?? '')} disabled={apiKeyLoading} allowClear showSearch placeholder="选择 API Key" style={{ minWidth: 220 }} options={apiKeyOptions.map((key) => ({ value: key, label: key }))} />
                    <ChartTypeSwitch value={apiKeyChartType} onChange={setApiKeyChartType} />
                  </Space>
                  {!selectedApiKey ? (
                    <Alert type="info" showIcon message="请选择一个 API Key 查看该 Key 的分层统计。" />
                  ) : apiKeyStatsLoading ? (
                    <div style={{ padding: 40, textAlign: 'center' }}><Spin /></div>
                  ) : (
                    <MetricGrid stats={apiKeyStats} filters={rangeFilters} scope="api_key" chartType={apiKeyChartType} />
                  )}
                </Space>
              ),
            },
          ]}
        />
      </Card>
    </AdminPage>
  )
}
