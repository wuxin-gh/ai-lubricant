import { useState, useEffect, useCallback } from 'react'
import { AdminPage, SectionCard, SimpleTable, StatCard, StatGrid } from '../shared/AdminPage'
import { getRelaySites } from '../../api/relaySites'
import type { RelaySite } from '../../types/admin'

function formatTime(ts: number | undefined): string {
  if (!ts) return '—'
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

function getStatusLabel(enabled: boolean | undefined): string {
  return enabled ? '启用' : '禁用'
}

function getStatusTone(enabled: boolean | undefined): 'green' | 'red' {
  return enabled ? 'green' : 'red'
}

function formatBalance(lastBalance: Record<string, unknown> | undefined): string {
  if (!lastBalance) return '—'
  const ok = lastBalance.ok
  if (!ok) return '获取失败'
  const data = lastBalance.data as Record<string, unknown> | undefined
  if (!data) return '—'
  const balance = data.balance
  if (typeof balance === 'number') return balance.toFixed(2)
  if (typeof balance === 'string') return balance
  return '—'
}

export function RelaySites() {
  const [sites, setSites] = useState<RelaySite[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const loadSites = useCallback(async () => {
    setLoading(true)
    setError(null)

    try {
      const data = await getRelaySites()
      setSites(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取中转站列表失败')
      setSites([])
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadSites()
  }, [loadSites])

  const totalSites = sites.length
  const enabledSites = sites.filter((site) => site.enabled).length
  const totalAccounts = sites.reduce((sum, site) => sum + (site.accounts?.length ?? 0), 0)
  const totalApiKeys = sites.reduce((sum, site) => sum + (site.api_keys?.length ?? 0), 0)

  return (
    <AdminPage
      title="中转站点"
      description="管理分布式中转节点和代理服务器"
      actions={
        <button
          onClick={() => void loadSites()}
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
          {loading ? '刷新中...' : '刷新'}
        </button>
      }
    >
      <StatGrid columns={4}>
        <StatCard label="站点总数" value={totalSites} tone="blue" />
        <StatCard label="启用站点" value={enabledSites} tone="green" />
        <StatCard label="账号总数" value={totalAccounts} tone="default" />
        <StatCard label="API Key 总数" value={totalApiKeys} tone="yellow" />
      </StatGrid>

      <SectionCard
        title="站点列表"
        description="当前部署的中转站点和健康状态"
        toolbar={
          <span style={{ fontSize: '12px', color: 'var(--text2)' }}>
            共 {totalSites} 个站点
          </span>
        }
      >
        {loading && sites.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--text2)' }}>正在加载中转站数据...</div>
        ) : error && sites.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--red)' }}>
            <div style={{ marginBottom: '12px' }}>{error}</div>
            <button
              onClick={() => void loadSites()}
              style={{
                padding: '6px 12px',
                fontSize: '13px',
                border: '1px solid var(--border)',
                borderRadius: 'var(--radius)',
                background: 'var(--bg3)',
                color: 'var(--text)',
                cursor: 'pointer',
              }}
            >
              重试
            </button>
          </div>
        ) : sites.length === 0 ? (
          <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无中转站数据</div>
        ) : (
          <SimpleTable<RelaySite>
            columns={[
              {
                key: 'id',
                label: 'ID',
                width: '80px',
                render: (value) => String(value),
              },
              {
                key: 'name',
                label: '站点名称',
                width: '180px',
                render: (_value, row) => (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
                    <span style={{ color: 'var(--textH)', fontWeight: 700 }}>{row.name}</span>
                    <span style={{ color: 'var(--text2)', fontSize: '12px' }}>
                      {row.framework || '—'}
                    </span>
                  </div>
                ),
              },
              {
                key: 'base_url',
                label: 'Base URL',
                render: (value) => (
                  <span style={{ fontFamily: 'monospace', fontSize: '12px' }}>{value as string}</span>
                ),
              },
              {
                key: 'last_balance',
                label: '余额',
                width: '100px',
                render: (_value, row) => formatBalance(row.last_balance),
              },
              {
                key: 'enabled',
                label: '状态',
                width: '80px',
                render: (_value, row) => (
                  <span style={{ color: `var(--${getStatusTone(row.enabled)})` }}>
                    {getStatusLabel(row.enabled)}
                  </span>
                ),
              },
              {
                key: 'accounts',
                label: '账号',
                width: '80px',
                render: (_value, row) => String(row.accounts?.length ?? 0),
              },
              {
                key: 'api_keys',
                label: 'API Key',
                width: '90px',
                render: (_value, row) => String(row.api_keys?.length ?? 0),
              },
              {
                key: 'created_at',
                label: '创建时间',
                width: '170px',
                render: (value) => formatTime(value as number),
              },
            ]}
            rows={sites}
            emptyText="暂无中转站数据"
          />
        )}
      </SectionCard>
    </AdminPage>
  )
}
