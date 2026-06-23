import { useState, useEffect, useCallback } from 'react'
import type { CSSProperties } from 'react'
import {
  getNotifications,
  getNotificationSummary,
  markAllNotificationsRead,
  markNotificationRead,
} from '../../api/dashboard'
import type { Notification, NotificationSummary } from '../../api/dashboard'
import styles from './NotificationsDialog.module.css'

const severityOptions = [
  { value: '', label: '全部级别' },
  { value: 'critical', label: '严重' },
  { value: 'warning', label: '警告' },
  { value: 'info', label: '信息' },
]

const statusOptions = [
  { value: '', label: '全部状态' },
  { value: 'unread', label: '未读' },
  { value: 'read', label: '已读' },
]

function severityTag(s: string): { label: string; style: CSSProperties } {
  switch (s) {
    case 'critical':
      return { label: '严重', style: { background: 'rgba(251,113,133,0.15)', color: 'var(--red)' } }
    case 'warning':
      return { label: '警告', style: { background: 'rgba(251,191,36,0.15)', color: 'var(--yellow)' } }
    default:
      return { label: s || '信息', style: { background: 'var(--tint)', color: 'var(--blue)' } }
  }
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

  const fetchData = useCallback(async (p: number) => {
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
  }, [severity, status])

  useEffect(() => {
    if (open) {
      setPage(1)
      void fetchData(1)
    }
  }, [open, fetchData])

  const handleMarkAllRead = async () => {
    try {
      await markAllNotificationsRead()
      void fetchData(page)
    } catch {
      // ignore
    }
  }

  const handleMarkRead = async (id: number) => {
    try {
      await markNotificationRead(id)
      setItems((prev) =>
        prev.map((item) => (item.id === id ? { ...item, status: 'read' } : item))
      )
      setUnreadCount((prev) => Math.max(0, prev - 1))
    } catch {
      // ignore
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / pageSize))

  if (!open) return null

  return (
    <div className={styles.overlay} onClick={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <div className={styles.dialog} onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true">
        {/* Header */}
        <div className={styles.header}>
          <div className={styles.headerLeft}>
            <h2 className={styles.title}>通知中心</h2>
            {unreadCount > 0 && <span className={styles.badge}>{unreadCount}</span>}
          </div>
          <div className={styles.headerRight}>
            {unreadCount > 0 && (
              <button type="button" className={styles.markAllBtn} onClick={handleMarkAllRead}>
                全部已读
              </button>
            )}
            <button type="button" className={styles.closeBtn} onClick={onClose}>关闭</button>
          </div>
        </div>

        {/* Filters */}
        <div className={styles.filters}>
          <select value={severity} onChange={(e) => { setSeverity(e.target.value); setPage(1) }} className={styles.filterSelect}>
            {severityOptions.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
          </select>
          <select value={status} onChange={(e) => { setStatus(e.target.value); setPage(1) }} className={styles.filterSelect}>
            {statusOptions.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
          </select>
          <span className={styles.totalText}>共 {total} 条</span>
        </div>

        {/* Content */}
        <div className={styles.content}>
          {loading && <div className={styles.empty}>加载中...</div>}
          {error && <div className={styles.error}>{error}</div>}
          {!loading && !error && items.length === 0 && <div className={styles.empty}>暂无通知</div>}
          {items.map((item) => {
            const sev = severityTag(item.severity)
            const isUnread = item.status === 'unread'
            const isExpanded = expandedId === item.id
            return (
              <div
                key={item.id}
                className={`${styles.item} ${isUnread ? styles.itemUnread : ''}`}
                onClick={() => setExpandedId(isExpanded ? null : item.id)}
              >
                <div className={styles.itemHeader}>
                  <div className={styles.itemLeft}>
                    {isUnread && <span className={styles.unreadDot} />}
                    <span className={styles.severityTag} style={sev.style}>{sev.label}</span>
                    <span className={styles.itemTitle}>{item.title}</span>
                  </div>
                  <div className={styles.itemRight}>
                    <span className={styles.itemTime}>{timeAgo(item.created_at)}</span>
                    {isUnread && (
                      <button
                        type="button"
                        className={styles.readBtn}
                        onClick={(e) => { e.stopPropagation(); void handleMarkRead(item.id) }}
                      >
                        标已读
                      </button>
                    )}
                  </div>
                </div>
                {isExpanded && item.body && (
                  <div className={styles.itemBody}>{item.body}</div>
                )}
              </div>
            )
          })}
        </div>

        {/* Pagination */}
        {totalPages > 1 && (
          <div className={styles.pagination}>
            <button disabled={page <= 1} onClick={() => { setPage(page - 1); void fetchData(page - 1) }} className={styles.pageBtn}>上一页</button>
            <span className={styles.pageInfo}>{page} / {totalPages}</span>
            <button disabled={page >= totalPages} onClick={() => { setPage(page + 1); void fetchData(page + 1) }} className={styles.pageBtn}>下一页</button>
          </div>
        )}
      </div>
    </div>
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
