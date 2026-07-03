import { useMemo } from 'react'
import { Column, Line } from '@ant-design/charts'
import { Empty, Typography } from 'antd'
import type { DashboardSeriesItem } from '../../types/admin'
import {
  type ChartType,
  type RangeFilters,
  colorOf,
  deriveSuccessFail,
  formatValue,
  projectSeries,
} from './chartUtils'

export type MetricType = 'token' | 'calls' | 'modelToken' | 'successFail' | 'duration'
export type ScopeType = 'summary' | 'provider' | 'api_key'

interface UsageChartProps {
  metric: MetricType
  scope: ScopeType
  series: Record<string, DashboardSeriesItem[]>
  filters: RangeFilters
  chartType: ChartType
  title?: string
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
  const { data, names, decimals, unit, tooltip } = useMemo(() => {
    // 根据 metric+scope 决定用哪些 series key，以及绘制选项
    let sourceRows: DashboardSeriesItem[] = []
    let keepSeries = true
    let average = false
    let singleName = 'total'
    let scale = 1
    let decimals = 0
    let unit = ''
    let tooltip = ''

    switch (metric) {
      case 'token': {
        // 板块1汇总：model_token_distribution 求和成单线
        // 板块2/3渠道/Key：provider_token_distribution（单渠道）或 model_token_distribution（单 Key）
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
        // 板块1汇总：model_call_distribution 求和
        // 板块2/3：provider_call_distribution（单渠道）或 model_call_distribution（单 Key）
        if (scope === 'summary') {
          sourceRows = series.model_call_distribution ?? []
          keepSeries = false
          singleName = '请求次数'
        } else if (scope === 'provider') {
          sourceRows = series.provider_call_distribution ?? []
          keepSeries = false
          singleName = '请求次数'
        } else {
          sourceRows = series.model_call_distribution ?? []
          keepSeries = false
          singleName = '请求次数'
        }
        break
      }
      case 'modelToken': {
        // 板块1汇总 和 板块2/3：都用 model_token_distribution，保留模型多序列
        sourceRows = series.model_token_distribution ?? []
        keepSeries = true
        break
      }
      case 'successFail': {
        // 成功/失败推导：provider_call_distribution − exception_distribution
        const callRows = series.provider_call_distribution ?? []
        const exceptionRows = series.exception_distribution ?? []
        const derived = deriveSuccessFail(callRows, exceptionRows, filters)
        return { data: derived.data, names: derived.names, max: derived.max, decimals, unit, tooltip }
      }
      case 'duration': {
        // 板块1汇总：model_response_average 取平均；板块2/3：provider_response_average 或 model_response_average
        if (scope === 'summary') {
          sourceRows = series.model_response_average ?? []
        } else if (scope === 'provider') {
          sourceRows = series.provider_response_average ?? []
        } else {
          sourceRows = series.model_response_average ?? []
        }
        keepSeries = false
        singleName = '平均耗时'
        average = true
        scale = 1 / 1000 // ms → s
        decimals = 2
        unit = 's'
        break
      }
    }

    const projected = projectSeries(sourceRows, filters, { keepSeries, average, singleName, scale })
    return { data: projected.data, names: projected.names, max: projected.max, decimals, unit, tooltip }
  }, [metric, scope, series, filters])

  const config = useMemo(() => {
    const base = {
      data,
      xField: 'label',
      yField: 'value',
      seriesField: 'series',
      autoFit: true,
      height: 300,
      color: ({ series }: { series: string }) => colorOf(series),
      axis: {
        x: { title: false, labelAutoHide: true, labelAutoRotate: false },
        y: {
          title: false,
          labelFormatter: (value: number) => `${formatValue(Number(value), decimals)}${unit}`,
        },
      },
      legend: names.length > 1 ? { position: 'top' as const } : false,
      tooltip: {
        title: 'label',
        items: [
          (datum: { series: string; value: number }) => ({
            name: datum.series,
            value: `${formatValue(datum.value, decimals)}${unit}`,
          }),
        ],
      },
    }

    if (chartType === 'line') {
      return { ...base, smooth: true }
    }
    // bar
    return { ...base, isStack: names.length > 1 }
  }, [data, names, decimals, unit, chartType])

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
          background: 'var(--bg)',
          border: '1px solid var(--border)',
          borderRadius: 'var(--radius)',
          padding: 12,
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
