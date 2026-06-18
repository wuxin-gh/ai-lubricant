import { useState, useEffect, useCallback, useMemo } from 'react'
import { AdminPage, SectionCard, StatGrid } from '../shared/AdminPage'
import { getDashboardStats } from '../../api/dashboard'
import { getProviders } from '../../api/providers'
import type { DashboardSeriesItem, DashboardStats, ProviderSummary } from '../../types/admin'

type Grain = 'hour' | 'day' | 'week'
type ChartKey =
  | 'provider_token_distribution'
  | 'provider_call_distribution'
  | 'model_call_distribution'
  | 'model_token_distribution'
  | 'exception_distribution'
  | 'provider_response_average'
  | 'model_response_average'

interface QueryFilters {
  start: string
  end: string
  grain: Grain
  provider: string
  model: string
}

interface BucketColumn {
  bucket: number
  label: string
  showLabel: boolean
  values: Map<string, number>
  total: number
}

const CHARTS: Array<{ key: ChartKey; label: string }> = [
  { key: 'provider_token_distribution', label: '渠道Token消耗' },
  { key: 'provider_call_distribution', label: '渠道调用次数' },
  { key: 'model_call_distribution', label: '模型调用次数' },
  { key: 'model_token_distribution', label: '模型Token消耗' },
  { key: 'exception_distribution', label: '异常问题分布' },
  { key: 'provider_response_average', label: '渠道响应耗时' },
  { key: 'model_response_average', label: '模型响应耗时' },
]

const SERIES_COLORS = [
  'var(--blue)',
  'var(--green)',
  'var(--yellow)',
  'var(--red)',
  '#8b5cf6',
  '#06b6d4',
  '#f97316',
  '#14b8a6',
  '#ec4899',
  '#84cc16',
]

function toDateTimeLocal(date: Date): string {
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  const hour = String(date.getHours()).padStart(2, '0')
  const minute = String(date.getMinutes()).padStart(2, '0')
  return `${year}-${month}-${day}T${hour}:${minute}`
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

function datetimeToUnix(value: string): number {
  const date = new Date(value)
  return Math.floor(date.getTime() / 1000)
}

function formatCount(value: number | undefined | null): string {
  const n = Number(value ?? 0)
  const abs = Math.abs(n)
  if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1).replace(/\.0$/, '')}M`
  if (abs >= 1_000) return `${(n / 1_000).toFixed(abs >= 10_000 ? 0 : 1).replace(/\.0$/, '')}K`
  return String(Math.round(n))
}

function formatValue(value: number, decimals = 0): string {
  if (decimals > 0) return value.toFixed(decimals).replace(/\.0+$/, '')
  return formatCount(value)
}

function colorOf(name: string): string {
  let hash = 0
  for (const ch of name) {
    hash = ((hash << 5) - hash + ch.charCodeAt(0)) | 0
  }
  return SERIES_COLORS[Math.abs(hash) % SERIES_COLORS.length]
}

function alignBucket(timestamp: number, grain: Grain): number {
  const date = new Date(timestamp * 1000)
  if (grain === 'week') {
    date.setHours(0, 0, 0, 0)
    date.setDate(date.getDate() - ((date.getDay() + 6) % 7))
  } else if (grain === 'day') {
    date.setHours(0, 0, 0, 0)
  } else {
    date.setMinutes(0, 0, 0)
  }
  return Math.floor(date.getTime() / 1000)
}

function bucketLabel(bucket: number, grain: Grain): string {
  const date = new Date(bucket * 1000)
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  if (grain === 'week') return `${date.getMonth() + 1}/${date.getDate()}周`
  if (grain === 'day') return `${date.getMonth() + 1}/${date.getDate()}`
  return `${month}/${day} ${String(date.getHours()).padStart(2, '0')}:00`
}

function buildBuckets(start: number, end: number, grain: Grain): BucketColumn[] {
  const step = grain === 'week' ? 7 * 86_400 : grain === 'day' ? 86_400 : 3_600
  const first = alignBucket(start, grain)
  const last = alignBucket(end, grain)
  const buckets: number[] = []
  for (let bucket = first; bucket <= last; bucket += step) buckets.push(bucket)
  const labelStep = buckets.length > 8 ? Math.ceil(buckets.length / 8) : 1
  return buckets.map((bucket, index) => ({
    bucket,
    label: bucketLabel(bucket, grain),
    showLabel: index % labelStep === 0 || index === buckets.length - 1,
    values: new Map<string, number>(),
    total: 0,
  }))
}

function seriesName(item: DashboardSeriesItem, chart: ChartKey): string {
  if (chart === 'exception_distribution') {
    return `${item.name || 'unknown'} · ${item.problem || 'unknown'}`
  }
  return item.name || 'unknown'
}

function cardStyle(tone: 'blue' | 'green' | 'yellow') {
  const color = tone === 'blue' ? 'var(--blue)' : tone === 'green' ? 'var(--green)' : 'var(--yellow)'
  return {
    padding: '18px',
    border: '1px solid var(--border)',
    borderLeft: `3px solid ${color}`,
    borderRadius: 'var(--radius)',
    background: 'var(--bg2)',
    boxShadow: 'var(--shadow)',
  }
}

function fieldStyle() {
  return {
    padding: '8px 10px',
    fontSize: '13px',
    border: '1px solid var(--border)',
    borderRadius: 'var(--radius)',
    background: 'var(--bg3)',
    color: 'var(--text)',
  }
}

function buttonStyle(active = false, disabled = false) {
  return {
    padding: active ? '8px 14px' : '7px 13px',
    fontSize: '13px',
    fontWeight: 600,
    border: '1px solid var(--border)',
    borderRadius: 'var(--radius)',
    background: active ? 'var(--blue)' : disabled ? 'var(--bg2)' : 'var(--bg3)',
    color: active ? 'var(--bg)' : disabled ? 'var(--text2)' : 'var(--text)',
    cursor: disabled ? 'not-allowed' : 'pointer',
    opacity: disabled ? 0.6 : 1,
  }
}

function SummaryCard({ label, value, subText, tone }: { label: string; value: string; subText: string; tone: 'blue' | 'green' | 'yellow' }) {
  return (
    <div style={cardStyle(tone)}>
      <div style={{ fontSize: '12px', color: 'var(--text2)', fontWeight: 600 }}>{label}</div>
      <div style={{ marginTop: '8px', fontSize: '28px', lineHeight: 1, fontWeight: 800, color: 'var(--text)' }}>
        {value}
      </div>
      <div style={{ marginTop: '10px', fontSize: '12px', color: 'var(--text2)', lineHeight: 1.6 }}>{subText}</div>
    </div>
  )
}

function StackedBarChart({
  rows,
  chart,
  filters,
  hiddenSeries,
  onToggleSeries,
  onSelectAll,
  onSelectNone,
}: {
  rows: DashboardSeriesItem[]
  chart: ChartKey
  filters: QueryFilters
  hiddenSeries: string[]
  onToggleSeries: (name: string, checked: boolean) => void
  onSelectAll: () => void
  onSelectNone: (names: string[]) => void
}) {
  const isResponseChart = chart.includes('response')
  const start = datetimeToUnix(filters.start)
  const end = datetimeToUnix(filters.end)
  const hidden = useMemo(() => new Set(hiddenSeries), [hiddenSeries])

  const { buckets, names, max } = useMemo(() => {
    const columns = buildBuckets(start, end, filters.grain)
    const columnByBucket = new Map(columns.map((column) => [column.bucket, column]))
    const allNames = new Set<string>()

    rows.forEach((item) => {
      const bucket = alignBucket(Number(item.bucket || 0), filters.grain)
      const column = columnByBucket.get(bucket)
      if (!column) return
      const name = seriesName(item, chart)
      const value = Math.max(0, Number(item.value || 0) / (isResponseChart ? 1000 : 1))
      allNames.add(name)
      column.values.set(name, (column.values.get(name) ?? 0) + value)
    })

    columns.forEach((column) => {
      column.total = [...column.values.entries()].reduce((sum, [name, value]) => sum + (hidden.has(name) ? 0 : value), 0)
    })

    const visibleTotals = columns.map((column) => column.total)
    return {
      buckets: columns,
      names: [...allNames].sort((a, b) => a.localeCompare(b)),
      max: Math.max(1, ...visibleTotals),
    }
  }, [chart, filters.grain, hidden, isResponseChart, rows, start, end])

  const visibleNames = names.filter((name) => !hidden.has(name))
  const decimals = isResponseChart ? 2 : 0

  return (
    <>
      <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: '8px', color: 'var(--text2)', fontSize: '12px' }}>
        <span>最大值</span>
        <strong style={{ color: 'var(--text)' }}>{formatValue(max, decimals)}{isResponseChart ? 's' : ''}</strong>
      </div>
      <div style={{ overflowX: 'auto', background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '12px' }}>
        <div style={{ minWidth: `${Math.max(520, buckets.length * 42)}px` }}>
          <div style={{ height: '170px', display: 'grid', gridTemplateColumns: `repeat(${Math.max(1, buckets.length)}, minmax(28px, 1fr))`, alignItems: 'end', gap: '10px' }}>
            {buckets.map((bucket) => {
              const total = visibleNames.reduce((sum, name) => sum + (bucket.values.get(name) ?? 0), 0)
              const title = total > 0
                ? `${bucket.label}\n${visibleNames.map((name) => `${name}: ${formatValue(bucket.values.get(name) ?? 0, decimals)}${isResponseChart ? 's' : ''}`).join('\n')}`
                : `${bucket.label}\n暂无非 0 数据`
              return (
                <div key={bucket.bucket} style={{ height: '154px', display: 'flex', alignItems: 'end', justifyContent: 'center' }} title={title}>
                  <div style={{ width: '100%', maxWidth: '34px', height: '154px', display: 'flex', flexDirection: 'column-reverse', justifyContent: 'flex-start', borderRadius: '5px 5px 0 0', overflow: 'hidden' }}>
                    {total <= 0 ? (
                      <div style={{ height: '3px', background: 'var(--text2)', opacity: 0.5, borderTop: '1px solid var(--bg3)' }} />
                    ) : (
                      visibleNames.map((name) => {
                        const value = bucket.values.get(name) ?? 0
                        if (value <= 0) return null
                        return (
                          <div
                            key={name}
                            style={{
                              height: `${Math.max(3, (value / max) * 150)}px`,
                              background: colorOf(name),
                              borderTop: '1px solid var(--bg)',
                            }}
                          />
                        )
                      })
                    )}
                  </div>
                </div>
              )
            })}
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: `repeat(${Math.max(1, buckets.length)}, minmax(28px, 1fr))`, gap: '10px', marginTop: '8px' }}>
            {buckets.map((bucket) => (
              <span key={bucket.bucket} title={bucket.label} style={{ minHeight: '30px', color: 'var(--text2)', fontSize: '11px', textAlign: 'center', whiteSpace: 'nowrap' }}>
                {bucket.showLabel ? bucket.label : ''}
              </span>
            ))}
          </div>
        </div>
      </div>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px', marginTop: '12px', alignItems: 'center' }}>
        <button type="button" onClick={onSelectAll} style={buttonStyle(false, names.length === 0)}>全选</button>
        <button type="button" onClick={() => onSelectNone(names)} style={buttonStyle(false, names.length === 0)}>全不选</button>
        {names.length === 0 ? (
          <span style={{ fontSize: '12px', color: 'var(--text2)' }}>暂无可切换序列</span>
        ) : (
          names.map((name) => (
            <label key={name} style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', padding: '5px 8px', border: '1px solid var(--border)', borderRadius: '999px', background: hidden.has(name) ? 'var(--bg)' : 'var(--bg3)', color: 'var(--text)', fontSize: '12px', cursor: 'pointer' }}>
              <input type="checkbox" checked={!hidden.has(name)} onChange={(event) => onToggleSeries(name, event.target.checked)} />
              <span style={{ width: '8px', height: '8px', borderRadius: '50%', background: colorOf(name), display: 'inline-block' }} />
              {name}
            </label>
          ))
        )}
      </div>
    </>
  )
}

export function DataDashboard() {
  const initialFilters = useMemo(() => defaultFilters(), [])
  const [draftFilters, setDraftFilters] = useState<QueryFilters>(initialFilters)
  const [queryFilters, setQueryFilters] = useState<QueryFilters>(initialFilters)
  const [providers, setProviders] = useState<ProviderSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [providerLoading, setProviderLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [stats, setStats] = useState<DashboardStats | null>(null)
  const [activeChart, setActiveChart] = useState<ChartKey>('provider_token_distribution')
  const [hiddenByChart, setHiddenByChart] = useState<Partial<Record<ChartKey, string[]>>>({})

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
        model: queryFilters.model,
      })
      setStats(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载仪表盘数据失败')
    } finally {
      setLoading(false)
    }
  }, [queryFilters])

  useEffect(() => {
    void fetchStats()
  }, [fetchStats])

  useEffect(() => {
    let cancelled = false
    async function loadProviders() {
      setProviderLoading(true)
      try {
        const data = await getProviders()
        if (!cancelled) setProviders(data)
      } catch {
        if (!cancelled) setProviders([])
      } finally {
        if (!cancelled) setProviderLoading(false)
      }
    }
    void loadProviders()
    return () => {
      cancelled = true
    }
  }, [])

  const providerOptions = useMemo(() => providers.map((provider) => provider.name).filter(Boolean).sort(), [providers])
  const modelOptions = useMemo(() => {
    const sourceProviders = draftFilters.provider
      ? providers.filter((provider) => provider.name === draftFilters.provider)
      : providers
    return [...new Set(sourceProviders.flatMap((provider) => provider.models ?? []))].filter(Boolean).sort()
  }, [draftFilters.provider, providers])

  const summary = stats?.summary
  const currentRows = stats?.series?.[activeChart] ?? []
  const hiddenSeries = hiddenByChart[activeChart] ?? []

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
  }

  const toggleSeries = (name: string, checked: boolean) => {
    setHiddenByChart((current) => {
      const hidden = new Set(current[activeChart] ?? [])
      if (checked) hidden.delete(name)
      else hidden.add(name)
      return { ...current, [activeChart]: [...hidden] }
    })
  }

  const selectAllSeries = () => {
    setHiddenByChart((current) => ({ ...current, [activeChart]: [] }))
  }

  const selectNoSeries = (names: string[]) => {
    setHiddenByChart((current) => ({ ...current, [activeChart]: names }))
  }

  const filterBar = (
    <SectionCard title="筛选" description="按时间、颗粒、渠道和模型查询数据">
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'end', gap: '12px' }}>
        <label style={{ display: 'grid', gap: '6px', fontSize: '12px', color: 'var(--text2)' }}>
          开始时间
          <input type="datetime-local" value={draftFilters.start} onChange={(event) => updateDraft({ start: event.target.value })} style={fieldStyle()} />
        </label>
        <label style={{ display: 'grid', gap: '6px', fontSize: '12px', color: 'var(--text2)' }}>
          结束时间
          <input type="datetime-local" value={draftFilters.end} onChange={(event) => updateDraft({ end: event.target.value })} style={fieldStyle()} />
        </label>
        <label style={{ display: 'grid', gap: '6px', fontSize: '12px', color: 'var(--text2)' }}>
          时间颗粒
          <select value={draftFilters.grain} onChange={(event) => updateDraft({ grain: event.target.value as Grain })} style={fieldStyle()}>
            <option value="hour">小时</option>
            <option value="day">天</option>
            <option value="week">周</option>
          </select>
        </label>
        <label style={{ display: 'grid', gap: '6px', fontSize: '12px', color: 'var(--text2)' }}>
          渠道
          <select value={draftFilters.provider} onChange={(event) => handleProviderChange(event.target.value)} disabled={providerLoading} style={{ ...fieldStyle(), minWidth: '150px' }}>
            <option value="">全部</option>
            {providerOptions.map((provider) => <option key={provider} value={provider}>{provider}</option>)}
          </select>
        </label>
        <label style={{ display: 'grid', gap: '6px', fontSize: '12px', color: 'var(--text2)' }}>
          模型
          <select value={draftFilters.model} onChange={(event) => updateDraft({ model: event.target.value })} disabled={providerLoading} style={{ ...fieldStyle(), minWidth: '180px' }}>
            <option value="">全部</option>
            {modelOptions.map((model) => <option key={model} value={model}>{model}</option>)}
          </select>
        </label>
        <button type="button" onClick={() => setQueryFilters(draftFilters)} disabled={loading} style={buttonStyle(true, loading)}>
          {loading ? '查询中...' : '查询'}
        </button>
      </div>
    </SectionCard>
  )

  if (loading && !stats) {
    return (
      <AdminPage title="数据仪表盘" description="查看系统运行数据和统计信息">
        {filterBar}
        <SectionCard title="加载中" description="正在获取数据...">
          <div style={{ padding: '40px', textAlign: 'center', color: 'var(--text2)' }}>加载中...</div>
        </SectionCard>
      </AdminPage>
    )
  }

  if (error) {
    return (
      <AdminPage title="数据仪表盘" description="查看系统运行数据和统计信息">
        {filterBar}
        <SectionCard title="加载失败" description="无法获取数据">
          <div style={{ padding: '20px', color: 'var(--red)' }}>
            <div style={{ fontSize: '14px', marginBottom: '8px' }}>错误信息：</div>
            <div style={{ fontSize: '13px', fontFamily: 'monospace' }}>{error}</div>
            <button type="button" onClick={() => void fetchStats()} style={{ ...buttonStyle(false), marginTop: '14px' }}>重试</button>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  return (
    <AdminPage title="数据仪表盘" description="查看系统运行数据和统计信息">
      {filterBar}

      <StatGrid columns={3}>
        <SummaryCard
          label="请求与Token"
          value={`${formatCount(summary?.requests)} · ${formatCount(summary?.total_tokens)} tokens`}
          subText={`入 ${formatCount(summary?.prompt_tokens)} · 出 ${formatCount(summary?.completion_tokens)} · 读 ${formatCount(summary?.cached_tokens)} · 写 ${formatCount(summary?.cache_creation_tokens)}`}
          tone="blue"
        />
        <SummaryCard label="平均TPM" value={formatCount(summary?.avg_tpm)} subText="每分钟平均 Token 消耗" tone="green" />
        <SummaryCard
          label="平均耗时"
          value={`${((summary?.avg_duration_ms ?? 0) / 1000).toFixed(2)}s`}
          subText={`错误 ${formatCount(summary?.error_count)} · 重试 ${formatCount(summary?.retry_count)}`}
          tone="yellow"
        />
      </StatGrid>

      <SectionCard title="数据分析" description={`粒度：${stats?.grain ?? queryFilters.grain}，纯 CSS 堆叠柱状图`}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '8px', marginBottom: '14px' }}>
          {CHARTS.map((chart) => (
            <button key={chart.key} type="button" onClick={() => setActiveChart(chart.key)} style={buttonStyle(activeChart === chart.key)}>
              {chart.label}
            </button>
          ))}
        </div>
        <StackedBarChart
          rows={currentRows}
          chart={activeChart}
          filters={queryFilters}
          hiddenSeries={hiddenSeries}
          onToggleSeries={toggleSeries}
          onSelectAll={selectAllSeries}
          onSelectNone={selectNoSeries}
        />
      </SectionCard>
    </AdminPage>
  )
}
