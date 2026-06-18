import { useState, useEffect } from 'react'
import {
  AdminPage,
  SectionCard,
  StatGrid,
  StatCard,
  InfoList,
  SimpleTable,
} from '../shared/AdminPage'
import { getStats, getMainConfig, getRecentLogs } from '../../api/dashboard'
import type { StatsResponse } from '../../api/dashboard'
import type { MainConfig, RecentLog } from '../../types/admin'

export function Dashboard() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [stats, setStats] = useState<StatsResponse | null>(null)
  const [config, setConfig] = useState<MainConfig | null>(null)
  const [logs, setLogs] = useState<RecentLog[]>([])

  const fetchData = async () => {
    setLoading(true)
    setError(null)
    try {
      const [statsData, configData, logsData] = await Promise.all([
        getStats(true),
        getMainConfig(),
        getRecentLogs(10),
      ])
      setStats(statsData)
      setConfig(configData)
      setLogs(logsData)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    fetchData()
  }, [])

  if (loading && !stats) {
    return (
      <AdminPage title="仪表盘" description="服务概览与系统状态">
        <SectionCard title="加载中" description="正在获取数据...">
          <div style={{ padding: '40px', textAlign: 'center', color: 'var(--text2)' }}>
            <div style={{ fontSize: '14px' }}>加载中...</div>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  if (error) {
    return (
      <AdminPage
        title="仪表盘"
        description="服务概览与系统状态"
        actions={
          <button
            onClick={fetchData}
            style={{
              padding: '8px 16px',
              fontSize: '13px',
              fontWeight: '600',
              border: '1px solid var(--border)',
              borderRadius: 'var(--radius)',
              background: 'var(--bg3)',
              color: 'var(--text)',
              cursor: 'pointer',
            }}
          >
            重试
          </button>
        }
      >
        <SectionCard title="加载失败" description="无法获取数据">
          <div style={{ padding: '20px', color: 'var(--red)' }}>
            <div style={{ fontSize: '14px', marginBottom: '8px' }}>错误信息：</div>
            <div style={{ fontSize: '13px', fontFamily: 'monospace' }}>{error}</div>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  const totalAccounts = stats?.providers.reduce((sum, p) => sum + p.total_accounts, 0) ?? 0
  const authOkAccounts = stats?.providers.reduce((sum, p) => sum + p.auth_ok, 0) ?? 0
  const cooldownAccounts = stats?.providers.reduce((sum, p) => sum + p.cooldown, 0) ?? 0
  const enabledProviders = stats?.providers.filter(p => p.name).length ?? 0

  const allModels = Array.from(
    new Set(stats?.providers.flatMap(p => p.name ? [p.name] : []) ?? [])
  )

  return (
    <AdminPage
      title="仪表盘"
      description="服务概览与系统状态"
      actions={
        <button
          onClick={fetchData}
          disabled={loading}
          style={{
            padding: '8px 16px',
            fontSize: '13px',
            fontWeight: '600',
            border: '1px solid var(--border)',
            borderRadius: 'var(--radius)',
            background: 'var(--bg3)',
            color: 'var(--text)',
            cursor: loading ? 'not-allowed' : 'pointer',
            opacity: loading ? 0.6 : 1,
          }}
        >
          {loading ? '刷新中...' : '刷新数据'}
        </button>
      }
    >
      <StatGrid columns={4}>
        <StatCard
          label="活跃渠道"
          value={enabledProviders}
          tone="blue"
        />
        <StatCard
          label="总账号数"
          value={totalAccounts}
          tone="default"
        />
        <StatCard
          label="认证成功"
          value={authOkAccounts}
          tone="green"
        />
        <StatCard
          label="冷却账号"
          value={cooldownAccounts}
          tone={cooldownAccounts > 0 ? 'yellow' : 'green'}
        />
      </StatGrid>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '18px' }}>
        <SectionCard title="系统信息" description="运行环境与版本">
          <InfoList
            items={[
              { label: '服务端口', value: config?.server?.port ?? '8000', tone: 'blue' },
              { label: '服务地址', value: config?.server?.host ?? '0.0.0.0', tone: 'default' },
              { label: '日志级别', value: config?.logging?.level ?? 'INFO', tone: 'default' },
              { label: 'Debug 模式', value: config?.system?.debug ? '已启用' : '已关闭', tone: config?.system?.debug ? 'yellow' : 'green' },
              { label: '可用模型数', value: stats?.models_count ?? 0, tone: 'blue' },
              { label: '总请求数', value: stats?.total_requests ?? 0, tone: 'default' },
            ]}
          />
        </SectionCard>

        <SectionCard title="配置概览" description="当前生效配置">
          <InfoList
            items={[
              { label: '账号总数', value: `${config?.accounts?.length ?? 0} 个`, tone: 'default' },
              { label: '最大重试', value: `${config?.retry?.max_retries ?? 3} 次`, tone: 'default' },
              { label: '冷却时间', value: `${config?.rate_limit?.cooldown_seconds ?? 0} 秒`, tone: 'default' },
              { label: '模型刷新', value: `${config?.model_refresh?.interval_minutes ?? 0} 分钟`, tone: 'default' },
              { label: '日志保留', value: `${config?.log_retention?.max_entries ?? 0} 条`, tone: 'default' },
              { label: 'API Keys', value: config?.api_keys?.enabled ? '已启用' : '未启用', tone: config?.api_keys?.enabled ? 'green' : 'muted' },
            ]}
          />
        </SectionCard>
      </div>

      <SectionCard
        title="渠道状态"
        description="各渠道账号概览"
        toolbar={
          <span style={{ fontSize: '12px', color: 'var(--text2)' }}>
            共 {stats?.providers.length ?? 0} 个渠道
          </span>
        }
      >
        {stats && stats.providers.length > 0 ? (
          <InfoList
            layout="vertical"
            items={stats.providers.map(provider => ({
              label: provider.name,
              value: (
                <span style={{ display: 'flex', alignItems: 'center', gap: '12px', fontSize: '13px' }}>
                  <span>
                    <span
                      style={{
                        display: 'inline-block',
                        width: '6px',
                        height: '6px',
                        borderRadius: '50%',
                        background: provider.auth_ok > 0 ? 'var(--green)' : 'var(--red)',
                        marginRight: '6px',
                      }}
                    />
                    总数: {provider.total_accounts}
                  </span>
                  <span style={{ color: 'var(--green)' }}>认证: {provider.auth_ok}</span>
                  {provider.cooldown > 0 && (
                    <span style={{ color: 'var(--yellow)' }}>冷却: {provider.cooldown}</span>
                  )}
                </span>
              ),
              tone: provider.auth_ok > 0 ? 'green' : 'red',
            }))}
          />
        ) : (
          <div style={{ padding: '20px', textAlign: 'center', color: 'var(--text2)' }}>
            暂无渠道数据
          </div>
        )}
      </SectionCard>

      <SectionCard
        title="可用模型"
        description="从所有渠道聚合的模型列表"
      >
        {allModels.length > 0 ? (
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              gap: '8px',
              padding: '4px 0',
            }}
          >
            {allModels.map((model) => (
              <span
                key={model}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: '6px',
                  padding: '6px 12px',
                  fontSize: '12px',
                  fontWeight: '600',
                  background: 'var(--tint)',
                  border: '1px solid var(--blue)',
                  borderRadius: '999px',
                  color: 'var(--blue)',
                }}
              >
                <span
                  style={{
                    width: '6px',
                    height: '6px',
                    borderRadius: '50%',
                    background: 'var(--green)',
                  }}
                />
                {model}
              </span>
            ))}
          </div>
        ) : (
          <div style={{ padding: '20px', textAlign: 'center', color: 'var(--text2)' }}>
            暂无模型数据
          </div>
        )}
      </SectionCard>

      <SectionCard
        title="最近请求"
        description="最近 10 条请求日志"
      >
        <SimpleTable
          columns={[
            {
              key: 'time',
              label: '时间',
              width: '140px',
              render: (value) => new Date((value as number) * 1000).toLocaleString('zh-CN'),
            },
            { key: 'api_key_name', label: 'API Key', width: '120px' },
            { key: 'model', label: '模型', width: '140px' },
            { key: 'endpoint', label: '端点', width: '120px' },
            {
              key: 'status',
              label: '状态',
              width: '100px',
              render: (value) => (
                <span style={{ color: value === 'success' ? 'var(--green)' : 'var(--red)' }}>
                  {value as string}
                </span>
              ),
            },
            {
              key: 'duration_ms',
              label: '耗时',
              width: '80px',
              render: (value) => (value ? `${value}ms` : '-'),
            },
            {
              key: 'total_tokens',
              label: 'Tokens',
              width: '80px',
              render: (value) => String(value ?? '-'),
            },
          ]}
          rows={logs}
          emptyText="暂无最近请求日志"
        />
      </SectionCard>
    </AdminPage>
  )
}
