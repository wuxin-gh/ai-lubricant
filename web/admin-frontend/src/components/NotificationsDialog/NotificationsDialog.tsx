import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Empty,
  Modal,
  Select,
  Space,
  Spin,
  Tag,
  Typography,
  message,
} from 'antd'
import {
  getNotificationSummary,
  getNotifications,
  markAllNotificationsRead,
  markNotificationRead,
} from '../../api/dashboard'
import type { Notification, NotificationSummary } from '../../api/dashboard'

const SEVERITY_OPTIONS = [
  { value: '', label: '全部级别' },
  { value: 'critical', label: '严重' },
  { value: 'warning', label: '警告' },
  { value: 'info', label: '信息' },
]

const STATUS_OPTIONS = [
  { value: '', label: '全部状态' },
  { value: 'unread', label: '未读' },
  { value: 'read', label: '已读' },
]

function severityColor(s: string) {
  switch (s) {
    case 'critical':
      return 'red'
    case 'warning':
      return 'gold'
    default:
      return 'blue'
  }
}

function severityLabel(s: string) {
  if (s === 'critical') return '严重'
  if (s === 'warning') return '警告'
  return s || '信息'
}

function timeAgo(dateStr: string): string {
  if (!dateStr) return ''
  const diff = Date.now() - new Date(dateStr).getTime()
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
  return `${Math.floor(diff / 86_400_000)} 天前`
}

interface Props {
  open: boolean
  onClose: () => void
}

export function NotificationsDialog({ open, onClose }: Props) {
  const [items, setItems] = useState<Notification[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [unreadCount, setUnreadCount] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [severity, setSeverity] = useState('')
  const [status, setStatus] = useState('')
  const [expandedId, setExpandedId] = useState<number | null>(null)
  const pageSize = 15

  const fetchData = useCallback(
    async (p: number) => {
      setLoading(true)
      setError(null)
      try {
        const res = await getNotifications({
          page: p,
          page_size: pageSize,
          severity: severity || undefined,
          status: status || undefined,
        })
        setItems(res.items || [])
        setTotal(res.total || 0)
        setUnreadCount(res.unread_count || 0)
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载通知失败')
      } finally {
        setLoading(false)
      }
    },
    [severity, status],
  )

  useEffect(() => {
    if (open) {
      setPage(1)
      void fetchData(1)
    }
  }, [open, fetchData])

  useEffect(() => {
    if (!open) return
    void fetchData(page)
  }, [page, open, fetchData])

  const handleMarkAllRead = async () => {
    try {
      await markAllNotificationsRead()
      void fetchData(page)
      message.success('已标记全部为已读')
    } catch {
      message.error('操作失败')
    }
  }

  const handleMarkRead = async (id: number) => {
    try {
      await markNotificationRead(id)
      setItems((prev) =>
        prev.map((item) => (item.id === id ? { ...item, status: 'read' as const } : item)),
      )
      setUnreadCount((prev) => Math.max(0, prev - 1))
    } catch {
      message.error('标已读失败')
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / pageSize))

  const body = useMemo(() => {
    if (loading) {
      return (
        <div style={{ textAlign: 'center', padding: '40px 0' }}>
          <Spin />
        </div>
      )
    }
    if (error) return <Empty description={error} />
    if (items.length === 0) return <Empty description="暂无通知" />

    return (
      <Space direction="vertical" size={6} style={{ width: '100%' }}>
        {items.map((item) => {
          const isUnread = item.status === 'unread'
          const isExpanded = expandedId === item.id
          return (
            <div
              key={item.id}
              style={{
                border: '1px solid var(--border)',
                borderRadius: 6,
                padding: '10px 12px',
                background: isUnread ? 'rgba(96,165,250,0.06)' : 'transparent',
                cursor: 'pointer',
              }}
              onClick={() => setExpandedId(isExpanded ? null : item.id)}
            >
              <Space style={{ width: '100%', justifyContent: 'space-between' }}>
                <Space size={6}>
                  {isUnread ? <Badge status="processing" /> : null}
                  <Tag color={severityColor(item.severity)}>{severityLabel(item.severity)}</Tag>
                  <Typography.Text strong={isUnread}>{item.title}</Typography.Text>
                </Space>
                <Space size={8}>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {timeAgo(item.created_at)}
                  </Typography.Text>
                  {isUnread ? (
                    <Button
                      size="small"
                      type="link"
                      onClick={(e) => {
                        e.stopPropagation()
                        void handleMarkRead(item.id)
                      }}
                    >
                      标已读
                    </Button>
                  ) : null}
                </Space>
              </Space>
              {isExpanded && item.body ? (
                <div style={{ marginTop: 8, color: 'var(--text2)', fontSize: 13 }}>
                  {item.body}
                </div>
              ) : null}
            </div>
          )
        })}
      </Space>
    )
  }, [error, items, expandedId, loading])

  return (
    <Modal
      title={
        <Space>
          <span>通知中心</span>
          {unreadCount > 0 ? <Badge count={unreadCount} /> : null}
        </Space>
      }
      open={open}
      onCancel={onClose}
      footer={null}
      destroyOnClose
      width={620}
    >
      <Space style={{ marginBottom: 12, width: '100%', justifyContent: 'space-between' }} wrap>
        <Space wrap>
          <Select
            value={severity}
            options={SEVERITY_OPTIONS}
            onChange={(v) => {
              setSeverity(v)
              setPage(1)
            }}
            style={{ width: 130 }}
          />
          <Select
            value={status}
            options={STATUS_OPTIONS}
            onChange={(v) => {
              setStatus(v)
              setPage(1)
            }}
            style={{ width: 130 }}
          />
          <Typography.Text type="secondary">共 {total} 条</Typography.Text>
        </Space>
        {unreadCount > 0 ? (
          <Button size="small" onClick={handleMarkAllRead}>
            全部已读
          </Button>
        ) : null}
      </Space>

      <div style={{ maxHeight: '52vh', overflowY: 'auto', paddingRight: 4 }}>{body}</div>

      {totalPages > 1 ? (
        <Space
          style={{ width: '100%', justifyContent: 'center', marginTop: 14 }}
        >
          <Button size="small" disabled={page <= 1} onClick={() => setPage(page - 1)}>
            上一页
          </Button>
          <Typography.Text type="secondary">
            {page} / {totalPages}
          </Typography.Text>
          <Button
            size="small"
            disabled={page >= totalPages}
            onClick={() => setPage(page + 1)}
          >
            下一页
          </Button>
        </Space>
      ) : null}
    </Modal>
  )
}

/**
 * 获取未读通知数，用于在菜单项旁显示 badge
 */
export async function fetchUnreadCount(): Promise<number> {
  try {
    const summary: NotificationSummary = await getNotificationSummary()
    return summary.unread || 0
  } catch {
    return 0
  }
}
