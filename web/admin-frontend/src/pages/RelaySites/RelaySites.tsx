import { useCallback, useEffect, useMemo, useState } from 'react'
import { Alert, Button, Card, Col, Row, Statistic, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { ReloadOutlined } from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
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

function formatBalance(lastBalance: Record<string, unknown> | undefined): string {
  if (!lastBalance) return '—'
  if (!lastBalance.ok) return '获取失败'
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

  const columns: ColumnsType<RelaySite> = useMemo(
    () => [
      {
        title: 'ID',
        dataIndex: 'id',
        width: 80,
      },
      {
        title: '站点名称',
        key: 'name',
        width: 220,
        render: (_, row) => (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            <Typography.Text strong>{row.name}</Typography.Text>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>{row.framework || '—'}</Typography.Text>
          </div>
        ),
      },
      {
        title: 'Base URL',
        dataIndex: 'base_url',
        render: (url: string) => <Typography.Text code style={{ fontSize: 12 }}>{url}</Typography.Text>,
      },
      {
        title: '余额',
        key: 'last_balance',
        width: 100,
        render: (_, row) => formatBalance(row.last_balance),
      },
      {
        title: '状态',
        key: 'enabled',
        width: 80,
        render: (_, row) => (
          <Tag color={row.enabled ? 'success' : 'error'}>{row.enabled ? '启用' : '禁用'}</Tag>
        ),
      },
      {
        title: '账号',
        key: 'accounts',
        width: 80,
        render: (_, row) => String(row.accounts?.length ?? 0),
      },
      {
        title: 'API Key',
        key: 'api_keys',
        width: 90,
        render: (_, row) => String(row.api_keys?.length ?? 0),
      },
      {
        title: '创建时间',
        key: 'created_at',
        width: 170,
        render: (_, row) => formatTime(row.created_at),
      },
    ],
    [],
  )

  return (
    <AdminPage
      title="中转站点"
      description="管理分布式中转节点和代理服务器"
      actions={
        <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void loadSites()}>
          刷新
        </Button>
      }
    >
      <Row gutter={12}>
        <Col span={6}><Card size="small"><Statistic title="站点总数" value={totalSites} valueStyle={{ color: 'var(--blue)' }} /></Card></Col>
        <Col span={6}><Card size="small"><Statistic title="启用站点" value={enabledSites} valueStyle={{ color: 'var(--green)' }} /></Card></Col>
        <Col span={6}><Card size="small"><Statistic title="账号总数" value={totalAccounts} /></Card></Col>
        <Col span={6}><Card size="small"><Statistic title="API Key 总数" value={totalApiKeys} valueStyle={{ color: 'var(--yellow)' }} /></Card></Col>
      </Row>

      <Card title="站点列表" extra={<Typography.Text type="secondary">共 {totalSites} 个站点</Typography.Text>}>
        {error && sites.length === 0 ? (
          <Alert
            type="error"
            showIcon
            message={error}
            action={<Button size="small" onClick={() => void loadSites()}>重试</Button>}
          />
        ) : (
          <Table<RelaySite>
            rowKey="id"
            columns={columns}
            dataSource={sites}
            loading={loading}
            pagination={false}
            scroll={{ x: 'max-content' }}
            locale={{ emptyText: '暂无中转站数据' }}
          />
        )}
      </Card>
    </AdminPage>
  )
}
