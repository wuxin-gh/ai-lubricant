import { useMemo } from 'react'
import { Column, Line } from '@ant-design/charts'
import { Empty, Typography } from 'antd'
import type { DashboardSeriesItem } from '../../types/admin'
import {
  type ChartType,
  type RangeFilters,
  alignBucket,
  buildBuckets,
  colorOf,
  deriveSuccessFail,
  formatValue,
  projectSeries,
} from './chartUtils'

export type MetricType = 'token' | 'calls' | 'modelToken' | 'successFail' | 'duration' | 'tokenTrend' | 'failureRate'
export type ScopeType = 'summary' | 'provider' | 'api_key'

interface UsageChartProps {
  metric: MetricType
  scope: ScopeType
  series: Record<string, DashboardSeriesItem[]>
  filters: RangeFilters
  chartType: ChartType
  title?: string
}

const TOKEN_TREND_SERIES: Array<{ key: string; name: string; color: string }> = [
  { key: 'model_input_distribution', name: '输入', color: '#3b82f6' },
  { key: 'model_output_distribution', name: '输出', color: '#10b981' },
  { key: 'model_cache_write_distribution', name: '创建', color: '#8b5cf6' },
]

function tokenTrendColor(name: string): string {
  return TOKEN_TREND_SERIES.find((item) => item.name === name)?.color ?? colorOf(name)
}

function buildTokenTrend(series: Record<string, DashboardSeriesItem[]>, filters: RangeFilters) {
  return TOKEN_TREND_SERIES.map((item) => {
    const rows = series[item.key] ?? []
    const projected = projectSeries(rows, filters, { keepSeries: false, singleName: item.name })
    return { ...item, data: projected.data, max: projected.max }
  })
}

function buildFailureRate(callRows: DashboardSeriesItem[], failRows: DashboardSeriesItem[], filters: RangeFilters) {
  const columns = buildBuckets(new Date(filters.start).getTime() / 1000, new Date(filters.end).getTime() / 1000, filters.grain)
  const callByBucket = new Map<number, number>()
  const failByBucket = new Map<number, number>()

  callRows.forEach((item) => {
    const bucket = alignBucket(Number(item.bucket || 0), filters.grain)
    callByBucket.set(bucket, (callByBucket.get(bucket) ?? 0) + Math.max(0, Number(item.value || 0)))
  })
  failRows.forEach((item) => {
    const bucket = alignBucket(Number(item.bucket || 0), filters.grain)
    failByBucket.set(bucket, (failByBucket.get(bucket) ?? 0) + Math.max(0, Number(item.value || 0)))
  })

  const data = columns.map((column) => {
    const total = callByBucket.get(column.bucket) ?? 0
    const fail = failByBucket.get(column.bucket) ?? 0
    return { label: column.label, series: '失败率', value: total > 0 ? (fail / total) * 100 : 0 }
  })
  return { data, names: ['失败率'], max: Math.max(1, ...data.map((item) => item.value)) }
}

/**
 * 统一图表组件 - 支持板块1汇总、板块2渠道、板块3 API Key。
 * - metric: 要绘制的指标类型
 * - scope: 数据来源（汇总、单渠道、单 API Key）
 * - series: 后端 dashboard_stats 返回的 series 对象
 * - filters: 时间范围和颗粒
 * - chartType: 柱状图或折线图
 */
export function UsageChart({ metric, scope, series, filters, chartType, title }: UsageChartProps) {
  const { data, names, decimals, unit, tooltip, fixedColor } = useMemo(() => {
    let sourceRows: DashboardSeriesItem[] = []
    let keepSeries = true
    let average = false
    let singleName = 'total'
    let scale = 1
    let decimals = 0
    let unit = ''
    let tooltip = ''
    let fixedColor: ((name: string) => string) | undefined

    switch (metric) {
      case 'tokenTrend': {
        const projected = buildTokenTrend(series, filters)
        return { data: projected.flatMap((item) => item.data), names: TOKEN_TREND_SERIES.map((item) => item.name), max: Math.max(1, ...projected.map((item) => item.max)), decimals, unit, tooltip, fixedColor: tokenTrendColor }
      }
      case 'failureRate': {
        const projected = buildFailureRate(series.model_call_distribution ?? [], series.model_failure_distribution ?? [], filters)
        decimals = 2
        unit = '%'
        tooltip = '失败率 = 失败请求数 / 总请求数，失败口径沿用 error_count。'
        return { data: projected.data, names: projected.names, max: projected.max, decimals, unit, tooltip, fixedColor: undefined }
      }
      case 'token': {
        if (scope === 'summary') {
          sourceRows = series.model_token_distribution ?? []
          keepSeries = false
          singleName = 'Token消耗'
        } else if (scope === 'provider') {
          sourceRows = series.provider_token_distribution ?? []
          keepSeries = false
          singleName = 'Token消耗'
        } else {
          sourceRows = series.model_token_distribution ?? []
          keepSeries = false
          singleName = 'Token消耗'
        }
        break
      }
      case 'calls': {
        sourceRows = series.model_call_distribution ?? series.provider_call_distribution ?? []
        keepSeries = false
        singleName = '请求次数'
        break
      }
      case 'modelToken': {
        sourceRows = series.model_token_distribution ?? []
        keepSeries = true
        break
      }
      case 'successFail': {
        const callRows = series.model_call_distribution ?? series.provider_call_distribution ?? []
        const exceptionRows = series.model_failure_distribution ?? series.exception_distribution ?? []
        const derived = deriveSuccessFail(callRows, exceptionRows, filters)
        return { data: derived.data, names: derived.names, max: derived.max, decimals, unit, tooltip, fixedColor }
      }
      case 'duration': {
        sourceRows = series.model_response_average ?? series.provider_response_average ?? []
        keepSeries = false
        singleName = '平均耗时'
        average = true
        scale = 1 / 1000
        decimals = 2
        unit = 's'
        break
      }
    }

    const projected = projectSeries(sourceRows, filters, { keepSeries, average, singleName, scale })
    return { data: projected.data, names: projected.names, max: projected.max, decimals, unit, tooltip, fixedColor }
  }, [metric, scope, series, filters])

  const config = useMemo(() => {
    const colorFn = fixedColor ?? ((name: string) => colorOf(name))
    const palette = names.map((n) => colorFn(n))
    const tooltipItems = [
      (d: { series: string; value: number }) => ({
        name: d.series,
        value: `${formatValue(Number(d.value ?? 0), decimals)}${unit}`,
        color: colorFn(d.series),
      }),
    ]
    const base = {
      data,
      xField: 'label',
      yField: 'value',
      colorField: 'series',
      stack: chartType === 'bar' && names.length > 1,
      autoFit: true,
      height: 300,
      scale: { color: { range: palette } },
      axis: {
        x: { title: false, labelAutoHide: false, labelAutoRotate: true },
        y: {
          title: false,
          labelFormatter: (value: number) => `${formatValue(Number(value), decimals)}${unit}`,
        },
      },
      legend: names.length > 1 ? {
        position: 'bottom' as const,
        itemName: { formatter: (name: string) => name },
        marker: { style: { fill: (name: string) => colorFn(name) } },
      } : false,
      tooltip: {
        title: 'label',
        shared: true,
        items: tooltipItems,
      },
    }

    if (chartType === 'line') {
      return {
        ...base,
        smooth: true,
        point: false,
      }
    }
    return base
  }, [data, names, decimals, unit, chartType, fixedColor])

  const ChartComponent = chartType === 'line' ? Line : Column

  return (
    <div style={{ width: '100%' }}>
      {title && (
        <Typography.Text strong style={{ display: 'block', marginBottom: 8, fontSize: 14 }}>
          {title}
        </Typography.Text>
      )}
      {tooltip && (
        <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 8, fontSize: 12 }}>
          {tooltip}
        </Typography.Text>
      )}
      <div
        style={{
          border: '1px solid var(--border)',
          borderRadius: 'var(--radius)',
          padding: 12,
          background: '#fff',
        }}
      >
        {data.length === 0 ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无数据" />
        ) : (
          <ChartComponent {...config} />
        )}
      </div>
    </div>
  )
}
