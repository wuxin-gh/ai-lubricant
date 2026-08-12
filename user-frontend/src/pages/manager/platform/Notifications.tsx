/**
 * 通知中心页（shadcn 版）。
 * 取代原来的弹框形态，升级为独立的管理页。
 */
import { useCallback, useEffect, useState } from 'react'
import { Bell } from 'lucide-react'
import { AdminPage } from '@/components/manager/platform-page'
import { ManagerRefreshButton } from '@/components/manager/manager-header-actions'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Spinner } from '@/components/ui/spinner'
import { toast } from 'sonner'
import {
  getNotifications,
  getNotificationDetail,
  markAllNotificationsRead,
  markNotificationRead,
} from '@/@admin-port/api/dashboard'
import type { Notification } from '@/@admin-port/api/dashboard'
import { publishNotificationUnread } from '@/components/manager/notification-unread'
// 复用渠道页的渠道编辑弹框，就地打开（不跳转到渠道页）。
import { UnifiedProviderModal } from './Channels'

const PAGE_SIZE = 20

function severityClass(s: string) {
  if (s === 'critical') return 'bg-destructive text-destructive-foreground'
  if (s === 'error') return 'bg-orange-500/15 text-orange-700 dark:text-orange-400 border-orange-500/30'
  if (s === 'warning') return 'bg-yellow-500/15 text-yellow-700 dark:text-yellow-400 border-yellow-500/30'
  return 'bg-blue-500/15 text-blue-700 dark:text-blue-400 border-blue-500/30'
}

function severityLabel(s: string) {
  if (s === 'critical') return '严重'
  if (s === 'error') return '错误'
  if (s === 'warning') return '警告'
  return '信息'
}

/** 后端把时间序列化为 unix 秒（float）；这里统一转毫秒。 */
function toMillis(value: string | number | undefined | null): number {
  if (value == null || value === '') return 0
  if (typeof value === 'number') return value < 1e12 ? value * 1000 : value
  const asNum = Number(value)
  if (!Number.isNaN(asNum)) return asNum < 1e12 ? asNum * 1000 : asNum
  const parsed = new Date(value).getTime()
  return Number.isNaN(parsed) ? 0 : parsed
}

function timeAgo(value: string | number | undefined | null): string {
  const ms = toMillis(value)
  if (!ms) return ''
  const diff = Date.now() - ms
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
  return `${Math.floor(diff / 86_400_000)} 天前`
}

function formatTime(value: string | number | undefined | null): string {
  const ms = toMillis(value)
  if (!ms) return '-'
  return new Date(ms).toLocaleString()
}

export function Notifications() {
  const [items, setItems] = useState<Notification[]>([])
  const [total, setTotal] = useState(0)
  const [unreadCount, setUnreadCount] = useState(0)
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [severity, setSeverity] = useState('')
  const [status, setStatus] = useState('')
  const [expandedId, setExpandedId] = useState<number | null>(null)
  const [detailCache, setDetailCache] = useState<Record<number, Notification>>({})
  const [detailLoadingId, setDetailLoadingId] = useState<number | null>(null)
  // 就地打开的渠道编辑弹框：只保存渠道 id，弹框自行加载详情。
  const [editProviderId, setEditProviderId] = useState<string | null>(null)

  const fetchData = useCallback(
    async (p: number) => {
      setLoading(true)
      setError(null)
      try {
        const res = await getNotifications({
          page: p,
          page_size: PAGE_SIZE,
          severity: severity || undefined,
          status: status || undefined,
        })
        setItems(res.items ?? [])
        setTotal(res.total ?? 0)
        const nextUnread = res.unread_count ?? 0
        setUnreadCount(nextUnread)
        publishNotificationUnread(nextUnread)
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载通知失败')
      } finally {
        setLoading(false)
      }
    },
    [severity, status],
  )

  useEffect(() => {
    setPage(1)
    void fetchData(1)
  }, [severity, status, fetchData])

  useEffect(() => {
    void fetchData(page)
  }, [page, fetchData])

  const handleMarkAllRead = async () => {
    try {
      await markAllNotificationsRead()
      setUnreadCount(0)
      publishNotificationUnread(0)
      void fetchData(page)
      toast.success('已标记全部为已读')
    } catch {
      toast.error('操作失败')
    }
  }

  const handleMarkRead = async (id: number) => {
    try {
      await markNotificationRead(id)
      setItems((prev) =>
        prev.map((item) => (item.id === id ? { ...item, status: 'read' as const } : item)),
      )
      setUnreadCount((prev) => {
        const next = Math.max(0, prev - 1)
        publishNotificationUnread(next)
        return next
      })
    } catch {
      toast.error('标已读失败')
    }
  }

  // 展开时按需拉取单条详情（含 detail 长文本）；列表接口不返回 detail 以保持轻量。
  const handleToggleExpand = useCallback(
    async (id: number) => {
      if (expandedId === id) {
        setExpandedId(null)
        return
      }
      setExpandedId(id)
      if (detailCache[id]) return
      setDetailLoadingId(id)
      try {
        const full = await getNotificationDetail(id)
        setDetailCache((prev) => ({ ...prev, [id]: full }))
      } catch {
        toast.error('加载详情失败')
      } finally {
        setDetailLoadingId((prev) => (prev === id ? null : prev))
      }
    },
    [expandedId, detailCache],
  )

  // 点击「渠道」就地在通知中心打开该渠道的编辑弹框：渠道 id 即渠道名，直接传给弹框。
  const openChannelEditor = (providerName: string) => {
    setEditProviderId(providerName)
  }

  // 展开区：优先用 detailCache（含 detail 长文本 + 完整字段），否则回落到列表行。
  const renderDetail = (item: Notification) => {
    const full = detailCache[item.id] ?? item
    const loadingDetail = detailLoadingId === item.id && !detailCache[item.id]
    const infoRows: { label: string; value: React.ReactNode }[] = []
    if (full.source) infoRows.push({ label: '来源', value: full.source })
    if (full.kind) infoRows.push({ label: '类型', value: full.kind })
    if (full.provider_name) {
      // 「渠道」可点击：就地打开该渠道的编辑弹框（不跳转渠道页）。
      const providerName = full.provider_name
      infoRows.push({
        label: '渠道',
        value: (
          <button
            type="button"
            className="text-left text-primary underline-offset-2 hover:underline"
            onClick={(e) => {
              e.stopPropagation()
              openChannelEditor(providerName)
            }}
          >
            {providerName}
          </button>
        ),
      })
    }
    if (full.account_username) infoRows.push({ label: '账号', value: full.account_username })
    if (full.model) infoRows.push({ label: '模型', value: full.model })
    if ((full.occurrence_count ?? 0) > 1) {
      infoRows.push({ label: '出现次数', value: full.occurrence_count })
    }
    if (full.first_seen_at) infoRows.push({ label: '首次', value: formatTime(full.first_seen_at) })
    if (full.last_seen_at) infoRows.push({ label: '最近', value: formatTime(full.last_seen_at) })
    if (full.request_log_id) infoRows.push({ label: '请求日志', value: `#${full.request_log_id}` })
    const metaKeys = full.metadata ? Object.keys(full.metadata) : []

    return (
      <div
        className="mt-3 flex flex-col gap-3 border-t pt-3"
        onClick={(e) => e.stopPropagation()}
      >
        {loadingDetail ? (
          <div className="flex justify-center py-3">
            <Spinner className="size-4" />
          </div>
        ) : (
          <>
            {infoRows.length > 0 && (
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-3">
                {infoRows.map((r, i) => (
                  <div key={i} className="flex flex-col">
                    <dt className="text-muted-foreground">{r.label}</dt>
                    <dd className="break-all">{r.value}</dd>
                  </div>
                ))}
              </dl>
            )}
            {full.detail && (
              <div>
                <div className="mb-1 text-xs text-muted-foreground">详情</div>
                <pre className="max-h-64 overflow-y-auto whitespace-pre-wrap break-words rounded bg-muted/50 px-2.5 py-2 text-xs leading-relaxed">
                  {full.detail}
                </pre>
              </div>
            )}
            {metaKeys.length > 0 && (
              <div>
                <div className="mb-1 text-xs text-muted-foreground">元数据</div>
                <pre className="max-h-48 overflow-y-auto whitespace-pre-wrap break-words rounded bg-muted/50 px-2.5 py-2 text-xs leading-relaxed">
                  {JSON.stringify(full.metadata, null, 2)}
                </pre>
              </div>
            )}
            {!full.detail && metaKeys.length === 0 && infoRows.length === 0 && (
              <span className="text-xs text-muted-foreground">暂无更多详情</span>
            )}
          </>
        )}
      </div>
    )
  }

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE))

  return (
    <AdminPage
      title={
        <span className="flex items-center gap-2">
          通知中心
          {unreadCount > 0 && (
            <Badge variant="destructive" className="rounded-full px-1.5 text-xs">
              {unreadCount > 99 ? '99+' : unreadCount}
            </Badge>
          )}
        </span>
      }
      description="查看系统告警与运行通知"
      primaryActions={
        <>
          <ManagerRefreshButton loading={loading} onClick={() => void fetchData(page)} />
          {unreadCount > 0 && (
            <Button size="sm" onClick={() => void handleMarkAllRead()}>
              <Bell className="h-4 w-4" />
              全部已读
            </Button>
          )}
        </>
      }
    >
      {/* 筛选栏 */}
      <div className="flex flex-wrap items-center gap-3">
        <Select value={severity || '__all__'} onValueChange={(v) => setSeverity(v === '__all__' ? '' : v)}>
          <SelectTrigger className="h-9 w-[130px]">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">全部级别</SelectItem>
            <SelectItem value="critical">严重</SelectItem>
            <SelectItem value="error">错误</SelectItem>
            <SelectItem value="warning">警告</SelectItem>
            <SelectItem value="info">信息</SelectItem>
          </SelectContent>
        </Select>
        <Select value={status || '__all__'} onValueChange={(v) => setStatus(v === '__all__' ? '' : v)}>
          <SelectTrigger className="h-9 w-[130px]">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">全部状态</SelectItem>
            <SelectItem value="unread">未读</SelectItem>
            <SelectItem value="read">已读</SelectItem>
          </SelectContent>
        </Select>
        <span className="text-sm text-muted-foreground">共 {total} 条</span>
      </div>

      {/* 列表 */}
      {loading && items.length === 0 ? (
        <div className="flex justify-center py-16">
          <Spinner className="size-6" />
        </div>
      ) : error ? (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      ) : items.length === 0 ? (
        <div className="flex flex-col items-center justify-center py-16 text-muted-foreground">
          <Bell className="mb-3 size-10 opacity-30" />
          <span>暂无通知</span>
        </div>
      ) : (
        <>
          <div className="flex flex-col gap-2">
            {items.map((item) => {
              const isUnread = item.status === 'unread'
              const isExpanded = expandedId === item.id
              return (
                <div
                  key={item.id}
                  className={`cursor-pointer rounded-lg border px-4 py-3 transition-colors hover:bg-muted/50 ${isUnread ? 'border-blue-200 bg-blue-50/50 dark:border-blue-800/40 dark:bg-blue-950/20' : ''}`}
                  onClick={() => void handleToggleExpand(item.id)}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-2">
                      {isUnread && (
                        <span className="mt-0.5 size-2 shrink-0 rounded-full bg-blue-500" />
                      )}
                      <span
                        className={`inline-flex shrink-0 items-center rounded border px-1.5 py-0.5 text-xs font-medium ${severityClass(item.severity)}`}
                      >
                        {severityLabel(item.severity)}
                      </span>
                      <span className={`text-sm ${isUnread ? 'font-semibold' : ''}`}>
                        {item.title}
                      </span>
                      {(item.occurrence_count ?? 0) > 1 && (
                        <span className="rounded border px-1 text-xs text-muted-foreground">
                          ×{item.occurrence_count}
                        </span>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <span className="text-xs text-muted-foreground">{timeAgo(item.created_at)}</span>
                      {isUnread && (
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-6 px-2 text-xs"
                          onClick={(e) => {
                            e.stopPropagation()
                            void handleMarkRead(item.id)
                          }}
                        >
                          标已读
                        </Button>
                      )}
                    </div>
                  </div>
                  {item.message && (
                    <p className="mt-1 text-sm text-muted-foreground">{item.message}</p>
                  )}
                  {isExpanded && renderDetail(item)}
                </div>
              )
            })}
          </div>

          {/* 翻页 */}
          {totalPages > 1 && (
            <div className="flex items-center justify-center gap-3 pt-2">
              <Button
                size="sm"
                variant="outline"
                disabled={page <= 1}
                onClick={() => setPage((p) => p - 1)}
              >
                上一页
              </Button>
              <span className="text-sm text-muted-foreground">
                {page} / {totalPages}
              </span>
              <Button
                size="sm"
                variant="outline"
                disabled={page >= totalPages}
                onClick={() => setPage((p) => p + 1)}
              >
                下一页
              </Button>
            </div>
          )}
        </>
      )}

      {/* 渠道编辑弹框：就地打开，关闭后不影响通知列表态 */}
      <UnifiedProviderModal
        open={editProviderId !== null}
        providerId={editProviderId ?? undefined}
        initialTab="overview"
        onClose={() => setEditProviderId(null)}
      />
    </AdminPage>
  )
}
