import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Collapse,
  DatePicker,
  Descriptions,
  Input,
  Modal,
  Pagination,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  ClearOutlined,
  CopyOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import dayjs, { type Dayjs } from 'dayjs'
import { AdminPage } from '../shared/AdminPage'
import { getRequestLogDetail, getRequestLogs } from '../../api/logs'
import type { RequestLogQuery } from '../../api/logs'
import { getProviders } from '../../api/providers'
import { getApiKeys } from '../../api/apiKeys'
import { UnifiedProviderModal } from '../Channels/Channels'
import type {
  ApiKey,
  ProviderLite,
  RequestLog,
  RequestLogAttempt,
  RequestLogDetail,
  RequestLogSecurityEvent,
} from '../../types/admin'

// ==================== 常量 ====================

const PAGE_SIZE_OPTIONS = [10, 20, 50, 100]

const STATUS_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '全部' },
  { value: 'success', label: '成功' },
  { value: 'failed', label: '失败' },
  { value: 'error', label: '异常' },
  { value: 'cancelled', label: '已取消' },
  { value: 'requesting', label: '请求中' },
  { value: 'security_blocked', label: '安全拦截' },
  { value: 'empty_non_stream', label: '空响应' },
]

const CLIENT_TYPE_OPTIONS = ['Claude', 'Codex', 'Cursor', 'Cline', 'Roo', 'Gemini']

// 结束时间统一为「当前 + 2 小时」，覆盖时钟漂移与短时未来日志
function presetEnd(): Dayjs {
  return dayjs().add(2, 'hour')
}

const RANGE_PRESETS: {
  label: string
  value: () => [Dayjs, Dayjs]
}[] = [
  { label: '1h', value: () => [dayjs().subtract(1, 'hour'), presetEnd()] },
  { label: '6h', value: () => [dayjs().subtract(6, 'hour'), presetEnd()] },
  { label: '24h', value: () => [dayjs().subtract(24, 'hour'), presetEnd()] },
  {
    label: '今天',
    value: () => [dayjs().startOf('day'), presetEnd()],
  },
]

const DATE_FORMAT = 'YYYY-MM-DD HH:mm'

// ==================== 工具函数 ====================

function fromDayjs(d: Dayjs | null): number | null {
  if (!d || !d.isValid()) return null
  return d.unix()
}

function clientTypeLabel(type: string | null): string {
  const t = String(type || 'unknown').toLowerCase()
  if (t.includes('claude')) return 'Claude'
  if (t.includes('codex')) return 'Codex'
  if (t.includes('cursor')) return 'Cursor'
  if (t.includes('cline')) return 'Cline'
  if (t.includes('roo')) return 'Roo'
  if (t.includes('gemini')) return 'Gemini'
  if (t === 'unknown' || !t) return '-'
  return type || '-'
}

function formatSeconds(ms: number | null | undefined): string {
  if (ms == null) return '-'
  return `${(ms / 1000).toFixed(2)}s`
}

function formatLogError(raw: unknown): string {
  if (raw === null || raw === undefined) return ''
  let text: string
  if (typeof raw === 'string') {
    text = raw
  } else {
    try {
      text = JSON.stringify(raw)
    } catch {
      text = String(raw)
    }
  }

  let statusPrefix = ''
  const match = text.match(/^\s*(\d{3})\s*:\s*/)
  if (match) {
    statusPrefix = `[${match[1]}] `
    text = text.slice(match[0].length)
  }

  const unwrap = (value: unknown, depth: number): unknown => {
    if (depth > 6) return value
    if (typeof value === 'string') {
      const trimmed = value.trim()
      if (
        (trimmed.startsWith('{') && trimmed.endsWith('}')) ||
        (trimmed.startsWith('[') && trimmed.endsWith(']'))
      ) {
        try {
          return unwrap(JSON.parse(trimmed), depth + 1)
        } catch {
          return value
        }
      }
      return value
    }
    if (Array.isArray(value)) return value.map((item) => unwrap(item, depth + 1))
    if (value && typeof value === 'object') {
      const out: Record<string, unknown> = {}
      const record = value as Record<string, unknown>
      Object.keys(record).forEach((key) => {
        out[key] = unwrap(record[key], depth + 1)
      })
      return out
    }
    return value
  }

  const parsed = unwrap(text, 0)
  const pickMessage = (value: unknown): string => {
    if (typeof value === 'string') return value
    if (!value || typeof value !== 'object') return ''
    const record = value as Record<string, unknown>
    if (record.error && typeof record.error === 'object') {
      const inner = pickMessage(record.error)
      if (inner) return inner
    }
    if (record.message !== undefined && record.message !== null) {
      if (typeof record.message === 'object') {
        const deeper = pickMessage(record.message)
        if (deeper) return deeper
      } else if (typeof record.message === 'string' && record.message) {
        const deeper = pickMessage(unwrap(record.message, 0))
        return deeper || record.message
      }
    }
    if (typeof record.detail === 'string' && record.detail) return record.detail
    if (typeof record.error === 'string') return record.error
    return ''
  }

  const resultMessage = pickMessage(parsed)
  if (resultMessage) return statusPrefix + resultMessage
  if (typeof parsed === 'string') return statusPrefix + parsed
  try {
    return statusPrefix + JSON.stringify(parsed)
  } catch {
    return statusPrefix + text
  }
}

function parseJsonObject(value: unknown): Record<string, unknown> {
  if (value === null || value === undefined) return {}
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value)
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
        ? (parsed as Record<string, unknown>)
        : {}
    } catch {
      return {}
    }
  }
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function parseJsonRaw(value: unknown): unknown {
  if (value === null || value === undefined) return null
  if (typeof value === 'string') {
    try {
      return JSON.parse(value)
    } catch {
      return value
    }
  }
  return value
}

function jsonToCopyText(data: unknown): string {
  if (data === null || data === undefined) return ''
  try {
    return JSON.stringify(data, null, 2)
  } catch {
    return String(data)
  }
}

function rawToCopyText(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (Array.isArray(value)) {
    return value
      .map((item) => (typeof item === 'string' ? item : jsonToCopyText(item)))
      .join('')
  }
  if (
    typeof value === 'object' &&
    Array.isArray((value as Record<string, unknown>).events)
  ) {
    const events = (value as Record<string, unknown>).events as unknown[]
    return events
      .map((item) => (typeof item === 'string' ? item : jsonToCopyText(item)))
      .join('')
  }
  return jsonToCopyText(value)
}

// ==================== 状态 / Tag 工具 ====================

function statusTag(log: RequestLog) {
  if (log.success) return <Tag color="success">成功</Tag>
  if (log.status === 'security_blocked') return <Tag color="warning">安全拦截</Tag>
  if (log.status === 'cancelled') return <Tag color="warning">已取消</Tag>
  if (log.status === 'empty_non_stream') return <Tag color="warning">空响应</Tag>
  if (log.status === 'requesting') return <Tag color="processing">请求中</Tag>
  return <Tag color="error">失败</Tag>
}

function severityColor(severity?: string): string | undefined {
  if (severity === 'high') return 'error'
  if (severity === 'warn') return 'warning'
  if (severity === 'info') return 'processing'
  return undefined
}

// ==================== JSON / 原始值展示 ====================

const JSON_SYNTAX_COLORS = {
  key: 'var(--blue)',
  string: 'var(--green)',
  number: 'var(--green)',
  boolean: 'var(--yellow)',
  nullish: 'var(--text2)',
  brace: 'var(--text2)',
}

function JsonPrimitive({
  name,
  value,
  color,
}: {
  name?: string
  value: string
  color: string
}) {
  return (
    <div style={{ fontFamily: 'var(--fontM)', fontSize: 13, lineHeight: 1.6 }}>
      {name !== undefined && (
        <span style={{ color: JSON_SYNTAX_COLORS.key }}>"{name}": </span>
      )}
      <span style={{ color }}>{value}</span>
    </div>
  )
}

function JsonNode({
  data,
  name,
  depth = 0,
}: {
  data: unknown
  name?: string
  depth?: number
}) {
  const [open, setOpen] = useState(depth < 1)

  if (data === null) {
    return (
      <JsonPrimitive name={name} value="null" color={JSON_SYNTAX_COLORS.nullish} />
    )
  }
  if (typeof data === 'boolean') {
    return (
      <JsonPrimitive
        name={name}
        value={String(data)}
        color={JSON_SYNTAX_COLORS.boolean}
      />
    )
  }
  if (typeof data === 'number') {
    return (
      <JsonPrimitive
        name={name}
        value={String(data)}
        color={JSON_SYNTAX_COLORS.number}
      />
    )
  }
  if (typeof data === 'string') {
    return (
      <JsonPrimitive
        name={name}
        value={`"${data}"`}
        color={JSON_SYNTAX_COLORS.string}
      />
    )
  }

  const isArray = Array.isArray(data)
  const entries = isArray
    ? (data as unknown[]).map((v, i) => [String(i), v] as const)
    : Object.entries(data as Record<string, unknown>)

  const openBrace = isArray ? '[' : '{'
  const closeBrace = isArray ? ']' : '}'

  if (entries.length === 0) {
    return (
      <div style={{ fontFamily: 'var(--fontM)', fontSize: 13, lineHeight: 1.6 }}>
        {name !== undefined && (
          <span style={{ color: JSON_SYNTAX_COLORS.key }}>"{name}": </span>
        )}
        <span style={{ color: JSON_SYNTAX_COLORS.brace }}>
          {openBrace}
          {closeBrace}
        </span>
      </div>
    )
  }

  return (
    <div style={{ fontFamily: 'var(--fontM)', fontSize: 13, lineHeight: 1.6 }}>
      <span
        onClick={() => setOpen((v) => !v)}
        style={{ cursor: 'pointer', userSelect: 'none' }}
      >
        {name !== undefined && (
          <span style={{ color: JSON_SYNTAX_COLORS.key }}>"{name}": </span>
        )}
        <span
          style={{ color: JSON_SYNTAX_COLORS.brace, marginRight: 4, fontSize: 10 }}
        >
          {open ? '▼' : '▶'}
        </span>
        <span style={{ color: JSON_SYNTAX_COLORS.brace }}>
          {open ? openBrace : `${openBrace}${entries.length}${closeBrace}`}
        </span>
      </span>
      {open && (
        <div
          style={{
            marginLeft: 16,
            borderLeft: '1px solid var(--border)',
            paddingLeft: 8,
          }}
        >
          {entries.map(([k, v]) => (
            <JsonNode
              key={k}
              data={v}
              name={isArray ? undefined : k}
              depth={depth + 1}
            />
          ))}
          <div style={{ color: JSON_SYNTAX_COLORS.brace }}>{closeBrace}</div>
        </div>
      )}
    </div>
  )
}

function JsonView({ data }: { data: unknown }) {
  if (data === null || data === undefined) {
    return <Typography.Text type="secondary">无</Typography.Text>
  }
  if (typeof data !== 'object') {
    return (
      <div style={{ maxHeight: 400, overflow: 'auto' }}>
        <JsonNode data={data} />
      </div>
    )
  }
  const text = JSON.stringify(data)
  if (!text || text === '{}') {
    return <Typography.Text type="secondary">无</Typography.Text>
  }
  return (
    <div style={{ maxHeight: 400, overflow: 'auto' }}>
      <JsonNode data={data} depth={0} />
    </div>
  )
}

function RawStringValueView({ text }: { text: string }) {
  if (!text.trim()) return <Typography.Text type="secondary">空</Typography.Text>
  return (
    <Typography.Text
      code
      style={{
        display: 'block',
        whiteSpace: 'pre-wrap',
        maxHeight: 400,
        overflow: 'auto',
        fontSize: 13,
      }}
    >
      {text}
    </Typography.Text>
  )
}

function RawValueView({ value }: { value: unknown }) {
  if (value === null || value === undefined) {
    return <Typography.Text type="secondary">无</Typography.Text>
  }
  if (typeof value === 'string') {
    return <RawStringValueView text={value} />
  }
  if (Array.isArray(value)) {
    if (value.every((item) => typeof item === 'string')) {
      return <RawStringValueView text={value.join('')} />
    }
    return (
      <div style={{ maxHeight: 400, overflow: 'auto' }}>
        <JsonNode data={value} depth={0} />
      </div>
    )
  }
  if (
    typeof value === 'object' &&
    Array.isArray((value as Record<string, unknown>).events)
  ) {
    const events = (value as Record<string, unknown>).events as unknown[]
    if (events.every((item) => typeof item === 'string')) {
      return <RawStringValueView text={events.join('')} />
    }
  }
  return (
    <div style={{ maxHeight: 400, overflow: 'auto' }}>
      <JsonNode data={value} depth={0} />
    </div>
  )
}

// ==================== 消息体 / 内容块展示 ====================

function ContentBlockView({
  block,
  index,
}: {
  block: unknown
  index: number
}) {
  if (typeof block === 'string') {
    return (
      <div style={{ marginBottom: 8 }}>
        <Space size={4} style={{ marginBottom: 4 }}>
          <Tag>{index + 1}</Tag>
          <Tag color="processing">text</Tag>
        </Space>
        <Typography.Text
          code
          style={{ display: 'block', whiteSpace: 'pre-wrap', fontSize: 13 }}
        >
          {block}
        </Typography.Text>
      </div>
    )
  }

  if (!block || typeof block !== 'object') {
    return (
      <div style={{ marginBottom: 8 }}>
        <Space size={4} style={{ marginBottom: 4 }}>
          <Tag>{index + 1}</Tag>
          <Tag>value</Tag>
        </Space>
        <Typography.Text
          code
          style={{ display: 'block', whiteSpace: 'pre-wrap', fontSize: 13 }}
        >
          {String(block)}
        </Typography.Text>
      </div>
    )
  }

  const record = block as Record<string, unknown>

  if (record.type === 'text') {
    const text =
      typeof record.text === 'string'
        ? record.text
        : typeof record.content === 'string'
          ? record.content
          : ''
    return (
      <div style={{ marginBottom: 8 }}>
        <Space size={4} style={{ marginBottom: 4 }}>
          <Tag>{index + 1}</Tag>
          <Tag color="processing">text</Tag>
        </Space>
        <Typography.Text
          code
          style={{ display: 'block', whiteSpace: 'pre-wrap', fontSize: 13 }}
        >
          {text}
        </Typography.Text>
      </div>
    )
  }

  if (record.type === 'tool_use') {
    return (
      <div style={{ marginBottom: 8 }}>
        <Space size={4} style={{ marginBottom: 4 }} wrap>
          <Tag>{index + 1}</Tag>
          <Tag color="processing">tool_use</Tag>
          <Tag>{String(record.name || 'tool')}</Tag>
          {record.id !== undefined && <Tag>{String(record.id)}</Tag>}
        </Space>
        <JsonView data={record.input ?? record} />
      </div>
    )
  }

  if (record.type === 'tool_result') {
    const content = Array.isArray(record.content)
      ? record.content
      : [record.content]
    return (
      <div style={{ marginBottom: 8 }}>
        <Space size={4} style={{ marginBottom: 4 }} wrap>
          <Tag>{index + 1}</Tag>
          <Tag color={record.is_error ? 'error' : 'processing'}>
            tool_result
          </Tag>
          {record.tool_use_id !== undefined && (
            <Tag>{String(record.tool_use_id)}</Tag>
          )}
        </Space>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {content.map((item, itemIndex) => (
            <ContentBlockView
              key={itemIndex}
              block={item}
              index={itemIndex}
            />
          ))}
        </div>
      </div>
    )
  }

  return (
    <div style={{ marginBottom: 8 }}>
      <Space size={4} style={{ marginBottom: 4 }}>
        <Tag>{index + 1}</Tag>
        <Tag>{String(record.type || 'object')}</Tag>
      </Space>
      <JsonView data={record} />
    </div>
  )
}

function MessagesView({ messages }: { messages: unknown }) {
  if (!Array.isArray(messages) || messages.length === 0) {
    return <Typography.Text type="secondary">无</Typography.Text>
  }

  return (
    <Collapse
      ghost
      size="small"
      items={messages.map((message, index) => {
        const record =
          message && typeof message === 'object'
            ? (message as Record<string, unknown>)
            : {}
        const parts = Array.isArray(record.content)
          ? record.content
          : [record.content]
        const preview = parts
          .map((part) => (typeof part === 'string' ? part : JSON.stringify(part)))
          .join(' ')
          .replace(/\s+/g, ' ')
          .slice(0, 120)

        return {
          key: String(index),
          label: (
            <Space size={8}>
              <Typography.Text strong style={{ color: 'var(--blue)' }}>
                #{index + 1}
              </Typography.Text>
              <Typography.Text strong>
                {String(record.role || 'unknown')}
              </Typography.Text>
              <Typography.Text type="secondary">
                {parts.length} 段
              </Typography.Text>
              {preview && (
                <Typography.Text type="secondary">{preview}</Typography.Text>
              )}
            </Space>
          ),
          children: (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {parts.map((part, partIndex) => (
                <ContentBlockView
                  key={partIndex}
                  block={part}
                  index={partIndex}
                />
              ))}
            </div>
          ),
        }
      })}
    />
  )
}

// ==================== 安全事件 / 重试记录展示 ====================

function securityReasonText(detail: Record<string, unknown>): string {
  if (!detail) return ''
  if (typeof detail.prefix === 'string' && detail.prefix) return `命中的凭据前缀: ${detail.prefix}***`
  if (typeof detail.match_preview === 'string' && detail.match_preview) return `触发片段: ${detail.match_preview}`
  if (typeof detail.reason === 'string' && detail.reason) return detail.reason
  if (typeof detail.role === 'string' && detail.role) return `命中角色: ${detail.role}`
  // 兜底：扁平化剩余键值，覆盖 {count,limit} / {index,size_bytes} 等明细
  const flat = Object.entries(detail)
    .map(([k, v]) => `${k}: ${String(v)}`)
    .join(', ')
  return flat
}

function SecurityEventsView({
  events,
}: {
  events: RequestLogSecurityEvent[]
}) {
  if (!events.length) {
    return <Typography.Text type="secondary">无安全事件</Typography.Text>
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      {events.map((event) => {
        const detail =
          event.detail && typeof event.detail === 'object'
            ? (event.detail as Record<string, unknown>)
            : {}
        const matchPreview =
          typeof detail.match_preview === 'string'
            ? detail.match_preview
            : ''
        const role = typeof detail.role === 'string' ? detail.role : ''
        const sourceIp = event.source_ip || '-'
        const time = event.event_time
          ? new Date(event.event_time * 1000).toLocaleString()
          : '-'
        const reasonText = securityReasonText(detail)

        return (
          <Card key={event.id} size="small">
            <Space size={6} wrap style={{ marginBottom: 8 }}>
              <Tag color={severityColor(event.severity)}>
                {event.severity || 'info'}
              </Tag>
              <Tag color="processing">{event.tag || '-'}</Tag>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                事件 ID #{event.id}
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                · {time}
              </Typography.Text>
              {event.request_id && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  · 请求 {event.request_id}
                </Typography.Text>
              )}
              {event.model && (
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  · 模型 {event.model}
                </Typography.Text>
              )}
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                · 来源 IP {sourceIp}
              </Typography.Text>
              {role && <Tag>{role}</Tag>}
            </Space>
            {reasonText && !matchPreview && (
              <div style={{ marginBottom: 6 }}>
                <Typography.Text type="secondary" style={{ marginRight: 6 }}>
                  拦截原因：
                </Typography.Text>
                <Typography.Text type="warning">{reasonText}</Typography.Text>
              </div>
            )}
            {matchPreview && (
              <div style={{ marginBottom: 6 }}>
                <Typography.Text type="secondary" style={{ marginRight: 6 }}>
                  触发片段：
                </Typography.Text>
                <Typography.Text code type="danger">
                  {matchPreview}
                </Typography.Text>
              </div>
            )}
            {Object.keys(detail).length > 0 && (
              <Collapse
                ghost
                size="small"
                items={[
                  {
                    key: 'detail',
                    label: (
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        完整 detail
                      </Typography.Text>
                    ),
                    children: <JsonView data={detail} />,
                  },
                ]}
              />
            )}
          </Card>
        )
      })}
    </div>
  )
}

function AttemptsView({
  attempts,
  currentLogId,
  onNavigate,
}: {
  attempts: RequestLogAttempt[]
  currentLogId: number
  onNavigate: (id: number) => void
}) {
  if (!attempts.length) {
    return <Typography.Text type="secondary">无重试记录</Typography.Text>
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      {[...attempts]
        .sort((a, b) => (a.attempt_no || a.time || 0) - (b.attempt_no || b.time || 0))
        .map((attempt, index) => {
          const ok = !!attempt.success
          const status = ok ? '成功' : attempt.status || '失败'
          const totalTokens =
            (attempt.prompt_tokens || 0) + (attempt.completion_tokens || 0)

          return (
            <Card key={attempt.id || index} size="small">
              <Space size={8} wrap style={{ marginBottom: 6 }}>
                {index > 0 && (
                  <Typography.Text type="secondary">→</Typography.Text>
                )}
                <Tag color="processing">
                  Attempt {attempt.attempt_no ?? index + 1}
                </Tag>
                {attempt.id === currentLogId ? (
                  <Tag>DB #{attempt.id}</Tag>
                ) : (
                  <Button
                    size="small"
                    type="link"
                    style={{ padding: 0 }}
                    onClick={() => onNavigate(attempt.id)}
                  >
                    DB #{attempt.id}
                  </Button>
                )}
                <Tag color={ok ? 'success' : 'error'}>{status}</Tag>
                <Tag>
                  {attempt.provider_name || '-'} /{' '}
                  {attempt.account_username || '-'} / {attempt.model || '-'}
                </Tag>
                {attempt.archived && (
                  <Tooltip title="该 attempt 已归档，仅保留元数据，正文为空">
                    <Tag>已归档</Tag>
                  </Tooltip>
                )}
                {attempt.payload_truncated && (
                  <Tooltip title="写入队列压力下正文被剥离，仅保留元数据">
                    <Tag color="orange">正文省略</Tag>
                  </Tooltip>
                )}
              </Space>
              <Space size={6} wrap>
                <Typography.Text type="secondary">
                  用时 {formatSeconds(attempt.duration_ms)}
                </Typography.Text>
                <Typography.Text type="secondary">
                  · TTFT {formatSeconds(attempt.first_token_ms)}
                </Typography.Text>
                <Typography.Text type="secondary">
                  · Token {totalTokens}（入 {attempt.prompt_tokens || 0} / 出{' '}
                  {attempt.completion_tokens || 0}）
                </Typography.Text>
                {(attempt.cached_tokens || 0) > 0 && (
                  <Tag>缓存读 {attempt.cached_tokens}</Tag>
                )}
                {(attempt.cache_creation_tokens || 0) > 0 && (
                  <Tag color="warning">
                    缓存写 {attempt.cache_creation_tokens}
                  </Tag>
                )}
              </Space>
              {!ok && attempt.error_preview && (
                <Typography.Text
                  type="danger"
                  style={{
                    display: 'block',
                    marginTop: 6,
                    wordBreak: 'break-word',
                  }}
                >
                  {formatLogError(attempt.error_preview)}
                </Typography.Text>
              )}
            </Card>
          )
        })}
    </div>
  )
}

// ==================== 详情弹窗 ====================

function CopyButton({
  text,
  label = '复制',
}: {
  text: string
  label?: string
}) {
  if (!text) return null
  return (
    <Button
      size="small"
      icon={<CopyOutlined />}
      onClick={(e) => {
        e.stopPropagation()
        void navigator.clipboard.writeText(text).then(() => {
          message.success('已复制')
        })
      }}
    >
      {label}
    </Button>
  )
}

function DetailModal({
  logId,
  onClose,
  onNavigate,
}: {
  logId: number
  onClose: () => void
  onNavigate: (id: number) => void
}) {
  const [detail, setDetail] = useState<RequestLogDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    setDetail(null)
    getRequestLogDetail(logId)
      .then((value) => {
        if (!cancelled) setDetail(value)
      })
      .catch((err) => {
        if (!cancelled)
          setError(err instanceof Error ? err.message : '加载详情失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [logId, reloadKey])

  const requestBody = detail ? parseJsonObject(detail.request_body) : {}
  const requestHeaders = detail ? parseJsonObject(detail.request_headers) : {}
  const routerRequestBody = detail
    ? parseJsonObject(detail.router_request_body)
    : {}
  const routerRequestHeaders = detail
    ? parseJsonObject(detail.router_request_headers)
    : {}
  const routerResponseBody = detail
    ? parseJsonRaw(detail.router_response_body)
    : null
  const responseBody = detail ? parseJsonRaw(detail.response_body) : null
  const responseHeaders = detail
    ? parseJsonObject(detail.response_headers)
    : {}

  // Descriptions 基础信息项
  const baseInfoItems = detail
    ? [
        { key: 'id', label: '日志 ID', children: `#${detail.id ?? logId}` },
        {
          key: 'request_id',
          label: '请求 ID',
          children: (
            <Typography.Text code>{detail.request_id || '-'}</Typography.Text>
          ),
        },
        {
          key: 'attempt',
          label: '尝试序号',
          children: (() => {
            const totalAttempts = (detail.attempts?.length ?? 0) + 1
            const no = detail.attempt_no ?? 1
            return (
              <Space size={4} wrap>
                <Typography.Text code>
                  第 {no} / {totalAttempts} 次
                </Typography.Text>
                {totalAttempts > 1 && (
                  <Tag color="warning">共 {totalAttempts} 次</Tag>
                )}
                {detail.payload_truncated && (
                  <Tooltip title="该条日志因写入队列压力被剥离正文（请求/响应体、请求头），仅保留元数据">
                    <Tag color="orange">正文省略</Tag>
                  </Tooltip>
                )}
              </Space>
            )
          })(),
        },
        {
          key: 'provider',
          label: '渠道',
          children: <Tag color="processing">{detail.provider_name || '-'}</Tag>,
        },
        {
          key: 'account',
          label: '账号',
          children: <Tag>{detail.account_username || '-'}</Tag>,
        },
        {
          key: 'client',
          label: '客户端',
          children: <Tag>{clientTypeLabel(detail.client_type)}</Tag>,
        },
        {
          key: 'session',
          label: '会话 ID',
          children: (
            <Typography.Text code>
              {detail.session_id || '-'}
            </Typography.Text>
          ),
        },
        {
          key: 'model',
          label: '模型',
          children:
            detail.actual_model &&
            detail.actual_model !== (detail.requested_model || detail.model) ? (
              <span>
                <Typography.Text
                  type="secondary"
                  delete
                  style={{ display: 'block' }}
                >
                  {detail.requested_model || detail.model || '-'}
                </Typography.Text>
                <Typography.Text style={{ color: 'var(--blue)' }}>
                  → {detail.actual_model}
                </Typography.Text>
              </span>
            ) : (
              <Typography.Text style={{ color: 'var(--blue)' }}>
                {detail.requested_model || detail.model || '-'}
              </Typography.Text>
            ),
        },
        {
          key: 'upstream_model',
          label: '上游返回模型',
          children: detail.upstream_returned_model ? (
            <Typography.Text code style={{ color: 'var(--blue)' }}>
              {detail.upstream_returned_model}
            </Typography.Text>
          ) : (
            '-'
          ),
        },
        {
          key: 'endpoint',
          label: '客户端请求路径',
          children: (
            <Typography.Text code>{detail.endpoint || '-'}</Typography.Text>
          ),
        },
        {
          key: 'router_path',
          label: '渠道请求路径',
          children: (
            <Typography.Text code>{detail.router_request_path || '-'}</Typography.Text>
          ),
        },
        { key: 'api_key', label: 'API Key', children: detail.api_key_name || '-' },
        {
          key: 'duration',
          label: '耗时 / 首字',
          children: (
            <Space size={4} wrap>
              <Typography.Text>
                渠道 {formatSeconds(detail.duration_ms)} / TTFT {formatSeconds(detail.first_token_ms)}
              </Typography.Text>
              <Tag color={(detail.route_duration_ms || 0) > 1000 ? 'warning' : 'default'}>
                选路 {formatSeconds(detail.route_duration_ms)}
              </Tag>
              {detail.routing_redis_degraded && (
                <Tooltip title={`Redis 选路已降级${detail.redis_timeout_stage ? `：${detail.redis_timeout_stage}` : ''}`}>
                  <Tag color="error">Redis 降级</Tag>
                </Tooltip>
              )}
            </Space>
          ),
        },
        {
          key: 'routing_timing',
          label: '选路分段',
          children: (
            <Space size={4} wrap>
              <Tag>候选 {formatSeconds(detail.candidate_collect_ms)}</Tag>
              <Tag>策略 {formatSeconds(detail.strategy_select_ms)}</Tag>
              <Tag>预占 {formatSeconds(detail.account_reserve_ms)}</Tag>
            </Space>
          ),
        },
        {
          key: 'routing_detail',
          label: '候选准备细分',
          children: (
            <Space size={4} wrap>
              <Tag>组判断 {formatSeconds(detail.routing_detail?.model_group_check_ms)}</Tag>
              <Tag>策略配置 {formatSeconds(detail.routing_detail?.strategy_config_ms)}</Tag>
              <Tag>组成员 {formatSeconds(detail.routing_detail?.candidate_group_members_ms)}</Tag>
              <Tag>元数据 {formatSeconds(detail.routing_detail?.candidate_metadata_ms)}</Tag>
              <Tag>渠道过滤 {formatSeconds(detail.routing_detail?.provider_filter_ms)}</Tag>
              <Tag>模型 TPM 内存 {formatSeconds(detail.routing_detail?.candidate_tpm_check_ms)}</Tag>
              <Tag>能力检查 {formatSeconds(detail.routing_detail?.candidate_operation_check_ms)}</Tag>
              <Tag>流量因子 {formatSeconds(detail.routing_detail?.candidate_volume_factor_ms)}</Tag>
              <Tag>候选扫描 {formatSeconds(detail.routing_detail?.candidate_scan_ms)}</Tag>
            </Space>
          ),
        },
        {
          key: 'stream',
          label: '流式',
          children: detail.stream ? (
            <Tag color="processing">是</Tag>
          ) : (
            <Tag>否</Tag>
          ),
        },
        {
          key: 'tokens',
          label: 'Token',
          children: (
            <Space size={4} wrap>
              <Tag color="processing">输入 {detail.prompt_tokens || 0}</Tag>
              <Tag color="processing">
                输出 {detail.completion_tokens || 0}
              </Tag>
              {(detail.cached_tokens || 0) > 0 && (
                <Tag>缓存读 {detail.cached_tokens}</Tag>
              )}
              {(detail.cache_creation_tokens || 0) > 0 && (
                <Tag color="warning">
                  缓存写入 {detail.cache_creation_tokens}
                </Tag>
              )}
            </Space>
          ),
        },
        { key: 'status', label: '结果', children: statusTag(detail) },
        {
          key: 'upstream_status',
          label: '上游状态',
          children: (
            <Typography.Text code>
              {detail.upstream_status || '-'}
            </Typography.Text>
          ),
        },
      ]
    : []

  // Collapse 面板项
  const panelItems = detail
    ? [
        {
          key: 'request',
          label: '请求参数',
          extra: <CopyButton text={jsonToCopyText(requestBody)} />,
          children: <JsonView data={requestBody} />,
        },
        {
          key: 'messages',
          label: `消息体${Array.isArray(requestBody.messages) ? ` (${requestBody.messages.length})` : ''}`,
          extra: (
            <CopyButton text={jsonToCopyText(requestBody.messages)} />
          ),
          children: <MessagesView messages={requestBody.messages} />,
        },
        {
          key: 'router_req',
          label: '渠道请求体',
          extra: <CopyButton text={jsonToCopyText(routerRequestBody)} />,
          children: <JsonView data={routerRequestBody} />,
        },
        {
          key: 'router_resp',
          label: '渠道响应体',
          extra: <CopyButton text={rawToCopyText(routerResponseBody)} />,
          children: <RawValueView value={routerResponseBody} />,
        },
        {
          key: 'response',
          label: '响应体',
          extra: <CopyButton text={rawToCopyText(responseBody)} />,
          children: <RawValueView value={responseBody} />,
        },
        {
          key: 'req_headers',
          label: '请求头',
          extra: <CopyButton text={jsonToCopyText(requestHeaders)} />,
          children: <JsonView data={requestHeaders} />,
        },
        {
          key: 'router_req_headers',
          label: '渠道请求头',
          extra: <CopyButton text={jsonToCopyText(routerRequestHeaders)} />,
          children: <JsonView data={routerRequestHeaders} />,
        },
        {
          key: 'resp_headers',
          label: '响应头',
          extra: <CopyButton text={jsonToCopyText(responseHeaders)} />,
          children: <JsonView data={responseHeaders} />,
        },
        {
          key: 'attempts',
          label: `重试记录${detail.attempts.length ? ` (${detail.attempts.length})` : ''}`,
          children: (
            <AttemptsView
              attempts={detail.attempts}
              currentLogId={logId}
              onNavigate={onNavigate}
            />
          ),
        },
        {
          key: 'security',
          label: `安全事件${detail.security_events?.length ? ` (${detail.security_events.length})` : ''}`,
          children:
            detail.security_events && detail.security_events.length > 0 ? (
              <SecurityEventsView events={detail.security_events} />
            ) : (
              <Typography.Text type="secondary">无安全事件</Typography.Text>
            ),
        },
      ]
    : []

  return (
    <Modal
      title={`请求详情 #${logId}`}
      open
      onCancel={onClose}
      footer={null}
      width={920}
      destroyOnClose
      styles={{ body: { maxHeight: 'calc(90vh - 120px)', overflowY: 'auto' } }}
    >
      {loading && (
        <div style={{ textAlign: 'center', padding: 40 }}>
          <Spin />
        </div>
      )}
      {error && (
        <Alert
          type="error"
          showIcon
          title="加载详情失败"
          description={error}
          action={
            <Button onClick={() => setReloadKey((k) => k + 1)}>重试</Button>
          }
          style={{ marginBottom: 16 }}
        />
      )}
      {detail && (
        <>
          {detail.archived && (
            <Alert
              type="warning"
              showIcon
              title="该日志已归档，仅保留元数据"
              description="归档日志不再保留请求/响应体与请求头等大字段内容，下方 body 相关面板为空。"
              style={{ marginBottom: 16 }}
            />
          )}
          <Descriptions
            bordered
            column={3}
            size="small"
            items={baseInfoItems}
            style={{ marginBottom: 16 }}
          />
          <Collapse
            items={panelItems}
            defaultActiveKey={
              (detail.security_events?.length ?? 0) > 0 ||
              detail.status === 'security_blocked'
                ? ['security']
                : undefined
            }
          />
        </>
      )}
    </Modal>
  )
}

// ==================== 主组件 ====================

export function RequestLogs() {
  const initialNow = useMemo(() => dayjs(), [])

  const [range, setRange] = useState<[Dayjs, Dayjs]>([
    initialNow.subtract(24, 'hour'),
    initialNow.add(2, 'hour'),
  ])
  const [providerFilter, setProviderFilter] = useState<string>('')
  const [modelFilter, setModelFilter] = useState<string>('')
  const [clientTypeFilter, setClientTypeFilter] = useState<string>('')
  const [sessionIdFilter, setSessionIdFilter] = useState<string>('')
  const [apiKeyFilter, setApiKeyFilter] = useState<string>('')
  const [statusFilter, setStatusFilter] = useState<string>('')
  // 数据源：live=实时日志(带 body) / archive=归档日志(无 body) / all=全部
  const [sourceFilter, setSourceFilter] = useState<'live' | 'archive' | 'all'>('live')
  const [appliedFilters, setAppliedFilters] = useState({
    start_time: initialNow.subtract(24, 'hour').unix(),
    end_time: initialNow.add(2, 'hour').unix(),
    provider_name: '',
    model: '',
    client_type: '',
    session_id: '',
    api_key_name: '',
    status: '',
    source: 'live' as 'live' | 'archive' | 'all',
  })

  const [providers, setProviders] = useState<ProviderLite[]>([])
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [data, setData] = useState<{
    total: number
    rows: RequestLog[]
  } | null>(null)
  const [detailId, setDetailId] = useState<number | null>(null)
  const [editingProvider, setEditingProvider] =
    useState<ProviderLite | null>(null)

  // 加载渠道列表
  useEffect(() => {
    let cancelled = false
    getProviders({ lite: true })
      .then((value) => {
        if (!cancelled) setProviders(value)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  // 加载 API Key 列表
  useEffect(() => {
    let cancelled = false
    getApiKeys()
      .then((value) => {
        if (!cancelled) setApiKeys(value.keys || [])
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  // 渠道名映射
  const providerNameMap = useMemo(() => {
    const map = new Map<string, string>()
    providers.forEach((p) => {
      const label =
        (p.remark && p.remark.trim()) ||
        (p as { name?: string }).name ||
        p.id
      if (p.id) map.set(p.id, label)
    })
    return map
  }, [providers])

  // 所有模型列表
  const allModels = useMemo(() => {
    const modelSet = new Set<string>()
    providers.forEach((provider) => {
      ;(provider.models || []).forEach((model) => modelSet.add(model))
    })
    return Array.from(modelSet).sort()
  }, [providers])

  // 查询函数
  const buildQuery = useCallback(
    (targetPage: number, targetPageSize: number): RequestLogQuery => {
      const query: RequestLogQuery = {
        limit: targetPageSize,
        offset: (targetPage - 1) * targetPageSize,
        start_time: appliedFilters.start_time,
        end_time: appliedFilters.end_time,
      }
      if (appliedFilters.provider_name)
        query.provider_name = appliedFilters.provider_name
      if (appliedFilters.model) query.model = appliedFilters.model
      if (appliedFilters.client_type) query.client_type = appliedFilters.client_type
      if (appliedFilters.session_id) query.session_id = appliedFilters.session_id
      if (appliedFilters.api_key_name)
        query.api_key_name = appliedFilters.api_key_name
      if (appliedFilters.source && appliedFilters.source !== 'live')
        query.source = appliedFilters.source
      // 状态筛选语义映射：成功/失败走布尔列 success，其余具体类型走 status 字段
      // 后端库里成功行 status='ok'、失败多为 status='error'，不存在 'success'/'failed' 这两个值
      const statusValue = appliedFilters.status
      if (statusValue === 'success') {
        query.success = true
      } else if (statusValue === 'failed') {
        query.success = false
      } else if (statusValue) {
        query.status = statusValue
      }
      return query
    },
    [appliedFilters],
  )

  const fetchData = useCallback(
    async (targetPage: number, targetPageSize: number) => {
      setLoading(true)
      setError(null)
      try {
        const result = await getRequestLogs(
          buildQuery(targetPage, targetPageSize),
        )
        const raw = result as unknown as {
          total?: number
          rows?: RequestLog[]
          items?: RequestLog[]
        }
        const rows = raw.rows ?? raw.items ?? []
        setData({ total: raw.total ?? rows.length, rows })
      } catch (err) {
        setError(err instanceof Error ? err.message : '加载数据失败')
      } finally {
        setLoading(false)
      }
    },
    [buildQuery],
  )

  useEffect(() => {
    void fetchData(page, pageSize)
  }, [fetchData, page, pageSize])

  // 执行查询
  const handleQuery = () => {
    const start = fromDayjs(range[0])
    const end = fromDayjs(range[1])
    if (start === null || end === null || start > end) {
      message.warning('请选择有效时间范围')
      return
    }
    setAppliedFilters({
      start_time: start,
      end_time: end,
      provider_name: providerFilter,
      model: modelFilter,
      client_type: clientTypeFilter,
      session_id: sessionIdFilter,
      api_key_name: apiKeyFilter,
      status: statusFilter,
      source: sourceFilter,
    })
    setPage(1)
  }

  // 重置筛选：清空所有筛选条件并恢复默认时间范围，立即重新查询
  const handleReset = () => {
    const now = dayjs()
    const start = now.subtract(24, 'hour')
    const end = now.add(2, 'hour')
    setRange([start, end])
    setProviderFilter('')
    setModelFilter('')
    setClientTypeFilter('')
    setSessionIdFilter('')
    setApiKeyFilter('')
    setStatusFilter('')
    setSourceFilter('live')
    setAppliedFilters({
      start_time: start.unix(),
      end_time: end.unix(),
      provider_name: '',
      model: '',
      client_type: '',
      session_id: '',
      api_key_name: '',
      status: '',
      source: 'live',
    })
    setPage(1)
  }

  const total = data?.total ?? 0
  const rows = data?.rows ?? []

  // antd Table 列定义
  const columns: ColumnsType<RequestLog> = [
    {
      title: 'ID',
      dataIndex: 'id',
      width: 76,
      align: 'center',
      render: (id: number) => (
        <Typography.Text code type="secondary">
          {id}
        </Typography.Text>
      ),
    },
    {
      title: '时间',
      dataIndex: 'time',
      width: 138,
      align: 'center',
      render: (time: number) => new Date(time * 1000).toLocaleString(),
    },
    {
      title: '客户端 / 会话ID',
      dataIndex: 'client_type',
      width: 110,
      align: 'center',
      render: (_: unknown, record: RequestLog) => (
        <div
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 3,
            alignItems: 'center',
          }}
        >
          <Tag>{clientTypeLabel(record.client_type)}</Tag>
          {record.session_id && (
            <Tooltip title={record.session_id}>
              <Typography.Text
                code
                type="secondary"
                style={{
                  fontSize: 11,
                  maxWidth: 90,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                  display: 'block',
                }}
              >
                {record.session_id}
              </Typography.Text>
            </Tooltip>
          )}
        </div>
      ),
    },
    {
      title: '渠道 / 账号',
      dataIndex: 'provider_name',
      width: 122,
      align: 'center',
      render: (_: unknown, record: RequestLog) => {
        const providerId = record.provider_name || ''
        const display = providerNameMap.get(providerId) || providerId || '-'
        return (
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 3,
              alignItems: 'center',
              cursor: 'pointer',
            }}
            onClick={() => {
              const p = providers.find((it) => it.id === record.provider_name)
              if (p) setEditingProvider(p)
            }}
          >
            <Typography.Text
              style={{
                color: 'var(--blue)',
                textDecoration: 'underline',
                fontWeight: 700,
              }}
            >
              {display}
            </Typography.Text>
            <Typography.Text type="secondary" style={{ fontSize: 13 }}>
              {record.account_username || '-'}
            </Typography.Text>
          </div>
        )
      },
    },
    {
      title: 'API Key',
      dataIndex: 'api_key_name',
      width: 92,
      align: 'center',
      render: (name: string) => name || '-',
    },
    {
      title: '模型',
      dataIndex: 'requested_model',
      width: 180,
      align: 'center',
      render: (_: unknown, record: RequestLog) => {
        const requestedModel =
          record.requested_model || record.model || '-'
        const actualModel = record.actual_model || record.model || ''
        const hasDiff = !!actualModel && actualModel !== requestedModel
        return (
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 3,
              alignItems: 'center',
            }}
          >
            <Typography.Text
              code
              delete={hasDiff}
              type={hasDiff ? 'secondary' : undefined}
              style={{
                color: hasDiff ? undefined : 'var(--blue)',
                wordBreak: 'break-word',
                opacity: hasDiff ? 0.7 : 1,
              }}
            >
              {requestedModel}
            </Typography.Text>
            {hasDiff && (
              <Typography.Text
                code
                strong
                style={{ color: 'var(--blue)', wordBreak: 'break-word' }}
              >
                {actualModel}
              </Typography.Text>
            )}
          </div>
        )
      },
    },
    {
      title: '用时 / 首字',
      width: 105,
      align: 'center',
      render: (_: unknown, record: RequestLog) => {
        const ttft =
          record.stream && record.success && record.first_token_ms != null
            ? formatSeconds(record.first_token_ms)
            : '-'
        return (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3, alignItems: 'center' }}>
            <div>
              <Typography.Text strong>
                {formatSeconds(record.duration_ms)}
              </Typography.Text>
              <Typography.Text type="secondary" style={{ marginLeft: 4 }}>
                / {ttft}
              </Typography.Text>
              {record.stream && (
                <Tag color="processing" style={{ marginLeft: 4 }}>
                  流
                </Tag>
              )}
            </div>
            <Tooltip
              title={`候选 ${formatSeconds(record.candidate_collect_ms)} / 策略 ${formatSeconds(record.strategy_select_ms)} / 预占 ${formatSeconds(record.account_reserve_ms)}`}
            >
              <Tag color={(record.route_duration_ms || 0) > 1000 ? 'warning' : 'default'}>
                选路 {formatSeconds(record.route_duration_ms)}
              </Tag>
            </Tooltip>
            {record.routing_redis_degraded && <Tag color="error">Redis 降级</Tag>}
          </div>
        )
      },
    },
    {
      title: '输入 / 输出',
      width: 135,
      align: 'center',
      render: (_: unknown, record: RequestLog) => {
        const totalTokens =
          (record.prompt_tokens || 0) +
          (record.completion_tokens || 0) +
          (record.cached_tokens || 0) +
          (record.cache_creation_tokens || 0)
        if (!totalTokens)
          return <Typography.Text type="secondary">-</Typography.Text>
        return (
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 3,
              alignItems: 'center',
            }}
          >
            <Space size={4} wrap>
              <Tag color="processing">入 {record.prompt_tokens || 0}</Tag>
              <Tag color="processing">
                出 {record.completion_tokens || 0}
              </Tag>
            </Space>
            <Space size={4} wrap>
              {(record.cached_tokens || 0) > 0 && (
                <Tag>缓存读 {record.cached_tokens}</Tag>
              )}
              {(record.cache_creation_tokens || 0) > 0 && (
                <Tag color="warning">
                  写 {record.cache_creation_tokens}
                </Tag>
              )}
            </Space>
          </div>
        )
      },
    },
    {
      title: '尝试',
      dataIndex: 'attempt_no',
      width: 100,
      align: 'center',
      render: (_: unknown, record: RequestLog) => {
        const no = record.attempt_no ?? 1
        return (
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 3,
              alignItems: 'center',
            }}
          >
            <Tag color={no > 1 ? 'warning' : 'default'}>第 {no} 次</Tag>
            {record.payload_truncated && (
              <Tooltip title="写入队列压力下正文被剥离，仅保留元数据">
                <Tag color="orange">正文省略</Tag>
              </Tooltip>
            )}
          </div>
        )
      },
    },
    {
      title: '结果',
      width: 82,
      align: 'center',
      render: (_: unknown, record: RequestLog) => statusTag(record),
    },
    {
      title: '异常内容',
      width: 140,
      align: 'center',
      render: (_: unknown, record: RequestLog) => {
        const errorText = formatLogError(record.error_preview)
        if (!errorText)
          return <Typography.Text type="secondary">-</Typography.Text>
        const displayErrorText =
          errorText.length > 30 ? `${errorText.slice(0, 30)}...` : errorText
        return (
          <Tooltip title={errorText}>
            <Typography.Text
              type={
                record.status === 'security_blocked' ? 'warning' : 'danger'
              }
              style={{
                display: '-webkit-box',
                WebkitLineClamp: 2,
                WebkitBoxOrient: 'vertical',
                overflow: 'hidden',
                wordBreak: 'break-word',
                fontSize: 13,
                lineHeight: '21px',
                maxHeight: 42,
                textAlign: 'center',
              }}
            >
              {displayErrorText}
            </Typography.Text>
          </Tooltip>
        )
      },
    },
    {
      title: '操作',
      width: 70,
      align: 'center',
      render: (_: unknown, record: RequestLog) => (
        <Button size="small" onClick={() => setDetailId(record.id)}>
          详情
        </Button>
      ),
    },
  ]

  return (
    <AdminPage
      title="请求日志"
      description="查看所有 API 请求的详细记录和状态"
      contentStyle={{ gap: 16 }}
    >
      {/* 筛选栏 */}
      <Card size="small" style={{ flex: '0 0 auto' }}>
        <div
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            gap: 12,
            alignItems: 'flex-end',
          }}
        >
          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              时间范围
            </Typography.Text>
            <DatePicker.RangePicker
              showTime={{ format: 'HH:mm' }}
              format={DATE_FORMAT}
              value={range}
              onChange={(dates) => {
                if (dates && dates[0] && dates[1]) {
                  setRange([dates[0], dates[1]])
                }
              }}
              presets={RANGE_PRESETS}
              style={{ width: 380 }}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              渠道
            </Typography.Text>
            <Select
              allowClear
              showSearch
              placeholder="输入或选择渠道"
              value={providerFilter || undefined}
              onChange={(val) => setProviderFilter(val || '')}
              style={{ width: 160 }}
              optionFilterProp="label"
              options={providers.map((p) => ({
                label: p.remark || p.name || p.id,
                value: p.id,
              }))}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              模型
            </Typography.Text>
            <Select
              allowClear
              showSearch
              placeholder="输入或选择模型"
              value={modelFilter || undefined}
              onChange={(val) => setModelFilter(val || '')}
              style={{ width: 180 }}
              optionFilterProp="label"
              options={allModels.map((m) => ({ label: m, value: m }))}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              客户端
            </Typography.Text>
            <Select
              allowClear
              showSearch
              placeholder="全部"
              value={clientTypeFilter || undefined}
              onChange={(val) => setClientTypeFilter(val || '')}
              style={{ width: 130 }}
              optionFilterProp="label"
              options={CLIENT_TYPE_OPTIONS.map((c) => ({ label: c, value: c }))}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              API Key
            </Typography.Text>
            <Select
              allowClear
              showSearch
              placeholder="输入或选择 Key"
              value={apiKeyFilter || undefined}
              onChange={(val) => setApiKeyFilter(val || '')}
              style={{ width: 150 }}
              optionFilterProp="label"
              options={apiKeys.map((k) => ({ label: k.name, value: k.name }))}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              会话 ID
            </Typography.Text>
            <Input
              allowClear
              placeholder="模糊匹配"
              value={sessionIdFilter}
              onChange={(e) => setSessionIdFilter(e.target.value)}
              onPressEnter={handleQuery}
              style={{ width: 180 }}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              状态
            </Typography.Text>
            <Select
              allowClear
              placeholder="全部"
              value={statusFilter || undefined}
              onChange={(val) => setStatusFilter(val || '')}
              style={{ width: 120 }}
              options={STATUS_OPTIONS.filter((opt) => opt.value).map((opt) => ({
                label: opt.label,
                value: opt.value,
              }))}
            />
          </div>

          <div>
            <Typography.Text
              type="secondary"
              style={{
                fontSize: 13,
                fontWeight: 700,
                display: 'block',
                marginBottom: 4,
              }}
            >
              数据源
            </Typography.Text>
            <Select
              value={sourceFilter}
              onChange={(val) => setSourceFilter(val)}
              style={{ width: 120 }}
              options={[
                { label: '实时日志', value: 'live' },
                { label: '归档日志', value: 'archive' },
                { label: '全部', value: 'all' },
              ]}
            />
          </div>

          <Button
            type="primary"
            icon={<SearchOutlined />}
            loading={loading}
            onClick={handleQuery}
          >
            查询
          </Button>

          <Button
            icon={<ClearOutlined />}
            onClick={handleReset}
            disabled={loading}
          >
            重置
          </Button>
        </div>
      </Card>

      {/* 错误提示 */}
      {error && (
        <Alert
          type="error"
          showIcon
          title="加载失败"
          description={error}
          action={
            <Button
              icon={<ReloadOutlined />}
              onClick={() => void fetchData(page, pageSize)}
            >
              重试
            </Button>
          }
        />
      )}

      {/* 数据表格 */}
      <div style={{ flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
        <div style={{ flex: 1, minHeight: 0, overflow: 'auto' }}>
          <Table<RequestLog>
            rowKey="id"
            columns={columns}
            dataSource={rows}
            loading={loading}
            scroll={{ x: 1600 }}
            size="small"
            pagination={false}
            locale={{ emptyText: loading ? '加载中...' : '暂无日志' }}
          />
        </div>
        <div style={{ flex: '0 0 auto', display: 'flex', justifyContent: 'flex-end', paddingTop: 12 }}>
          <Pagination
            current={page}
            pageSize={pageSize}
            total={total}
            showSizeChanger
            showTotal={(t) => `共 ${t} 条`}
            pageSizeOptions={PAGE_SIZE_OPTIONS}
            onChange={(p, ps) => {
              setPage(p)
              setPageSize(ps)
            }}
          />
        </div>
      </div>

      {/* 详情弹窗 */}
      {detailId !== null && (
        <DetailModal
          logId={detailId}
          onClose={() => setDetailId(null)}
          onNavigate={setDetailId}
        />
      )}

      {/* 渠道编辑弹窗 */}
      {editingProvider && (
        <UnifiedProviderModal
          open={!!editingProvider}
          provider={editingProvider}
          onClose={() => setEditingProvider(null)}
          onRefresh={() => {}}
        />
      )}
    </AdminPage>
  )
}
