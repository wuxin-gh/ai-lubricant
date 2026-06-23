import { useCallback, useEffect, useMemo, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { AdminPage } from '../shared/AdminPage'
import { getRequestLogDetail, getRequestLogs } from '../../api/logs'
import type { RequestLogQuery } from '../../api/logs'
import { getProviders } from '../../api/providers'
import { UnifiedProviderModal } from '../Channels/Channels'
import type { ProviderSummary, RequestLog, RequestLogAttempt, RequestLogDetail, RequestLogSecurityEvent } from '../../types/admin'

const PAGE_SIZE_OPTIONS = [10, 20, 50, 100]

// 状态筛选枚举：value 对齐后端 request_logs.status 字段；'' 表示不筛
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

function toDateTimeLocal(ts: number): string {
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function toDateTimeLocalMillis(ts: number): string {
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function fromDateTimeLocal(value: string): number | null {
  if (!value) return null
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return null
  return Math.floor(d.getTime() / 1000)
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

function formatSeconds(ms: number | null): string {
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
      if ((trimmed.startsWith('{') && trimmed.endsWith('}')) || (trimmed.startsWith('[') && trimmed.endsWith(']'))) {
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

  const message = pickMessage(parsed)
  if (message) return statusPrefix + message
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
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : {}
    } catch {
      return {}
    }
  }
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {}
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

const fieldStyle: CSSProperties = {
  padding: '6px 10px',
  fontSize: '15px',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  background: 'var(--bg3)',
  color: 'var(--textH)',
  outline: 'none',
  minWidth: 0,
}

const selectStyle: CSSProperties = {
  ...fieldStyle,
  cursor: 'pointer',
}

const quickButtonStyle: CSSProperties = {
  padding: '8px 14px',
  fontSize: '14px',
  fontWeight: 650,
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  background: 'var(--bg3)',
  color: 'var(--text2)',
  cursor: 'pointer',
  whiteSpace: 'nowrap',
  minHeight: '38px',
}

const quickGroupStyle: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  background: 'var(--bg2)',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  padding: '2px',
  gap: '2px',
  height: '38px',
}

const smallButtonStyle: CSSProperties = {
  padding: '3px 10px',
  fontSize: '14px',
  fontWeight: 650,
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  background: 'var(--bg3)',
  color: 'var(--text)',
  cursor: 'pointer',
}

function Tag({ children, tone }: { children: ReactNode; tone?: 'on' | 'err' | 'warn' }) {
  const background = tone === 'on'
    ? 'var(--tint)'
    : tone === 'err'
      ? 'rgba(251, 113, 133, 0.12)'
      : tone === 'warn'
        ? 'rgba(251, 191, 36, 0.12)'
        : 'rgba(105, 113, 128, 0.12)'
  const color = tone === 'on'
    ? 'var(--blue)'
    : tone === 'err'
      ? 'var(--red)'
      : tone === 'warn'
        ? 'var(--yellow)'
        : 'var(--text2)'

  return (
    <span
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: '4px',
        padding: '1px 6px',
        fontSize: '12px',
        borderRadius: 'var(--radius)',
        background,
        color,
        whiteSpace: 'nowrap',
      }}
    >
      {children}
    </span>
  )
}

function StatusBadge({ log }: { log: RequestLog }) {
  let label = '失败'
  let tone: 'on' | 'err' | 'warn' = 'err'
  let dot = 'var(--red)'

  if (log.success) {
    label = '成功'
    tone = 'on'
    dot = 'var(--green)'
  } else if (log.status === 'security_blocked') {
    label = '安全拦截'
    tone = 'warn'
    dot = 'var(--yellow)'
  } else if (log.status === 'cancelled') {
    label = '已取消'
    tone = 'warn'
    dot = 'var(--yellow)'
  } else if (log.status === 'empty_non_stream') {
    label = '空响应'
    tone = 'warn'
    dot = 'var(--yellow)'
  } else if (log.status === 'requesting') {
    label = '请求中'
    tone = 'warn'
    dot = 'var(--yellow)'
  }

  return (
    <Tag tone={tone}>
      <span style={{ width: '6px', height: '6px', borderRadius: '999px', background: dot }} />
      {label}
    </Tag>
  )
}

function severityTone(severity?: string): 'err' | 'warn' | 'on' | undefined {
  if (severity === 'high') return 'err'
  if (severity === 'warn') return 'warn'
  if (severity === 'info') return 'on'
  return undefined
}

function SecurityEventsView({ events }: { events: RequestLogSecurityEvent[] }) {
  if (!events.length) {
    return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无安全事件</span>
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
      {events.map((event) => {
        const detail = (event.detail && typeof event.detail === 'object') ? event.detail : {}
        const matchPreview = typeof detail.match_preview === 'string' ? detail.match_preview : ''
        const role = typeof detail.role === 'string' ? detail.role : ''
        const sourceIp = event.source_ip || '-'
        const time = event.event_time ? new Date(event.event_time * 1000).toLocaleString() : '-'
        return (
          <div
            key={event.id}
            style={{
              padding: '12px 14px',
              border: '1px solid var(--border)',
              borderRadius: 'var(--radius)',
              background: 'var(--surface2)',
            }}
          >
            <div style={{ display: 'flex', gap: '6px', flexWrap: 'wrap', marginBottom: '8px', alignItems: 'center' }}>
              <Tag tone={severityTone(event.severity)}>{event.severity || 'info'}</Tag>
              <Tag tone="on">{event.tag || '-'}</Tag>
              <span style={{ fontSize: '12px', color: 'var(--text2)' }}>事件 ID #{event.id}</span>
              <span style={{ fontSize: '12px', color: 'var(--text2)' }}>· {time}</span>
              {event.request_id && (
                <span style={{ fontSize: '12px', color: 'var(--text2)' }}>· 请求 {event.request_id}</span>
              )}
              {event.model && (
                <span style={{ fontSize: '12px', color: 'var(--text2)' }}>· 模型 {event.model}</span>
              )}
              <span style={{ fontSize: '12px', color: 'var(--text2)' }}>· 来源 IP {sourceIp}</span>
              {role && <Tag>{role}</Tag>}
            </div>
            {matchPreview && (
              <div style={{ fontSize: '13px', color: 'var(--text)', marginTop: '4px', marginBottom: '4px' }}>
                <span style={{ color: 'var(--text2)', marginRight: '6px' }}>触发片段：</span>
                <code
                  style={{
                    fontFamily: 'var(--fontM)',
                    background: 'var(--bg)',
                    padding: '2px 6px',
                    borderRadius: 'var(--radius)',
                    color: 'var(--red)',
                    wordBreak: 'break-all',
                  }}
                >
                  {matchPreview}
                </code>
              </div>
            )}
            {Object.keys(detail).length > 0 && (
              <details style={{ marginTop: '4px' }}>
                <summary style={{ fontSize: '12px', color: 'var(--text2)', cursor: 'pointer', userSelect: 'none' }}>完整 detail</summary>
                <pre
                  style={{
                    fontFamily: 'var(--fontM)',
                    fontSize: '13px',
                    background: 'var(--bg)',
                    padding: '10px',
                    borderRadius: 'var(--radius)',
                    border: '1px solid var(--border)',
                    margin: '6px 0 0 0',
                    whiteSpace: 'pre-wrap',
                    wordBreak: 'break-word',
                    color: 'var(--text)',
                  }}
                >
                  {JSON.stringify(detail, null, 2)}
                </pre>
              </details>
            )}
          </div>
        )
      })}
    </div>
  )
}

function KVRow({ label, value, mono, title }: { label: string; value: ReactNode; mono?: boolean; title?: string }) {
  return (
    <div style={{ display: 'flex', gap: '8px', alignItems: 'baseline', minWidth: 0 }}>
      <span style={{ fontSize: '14px', color: 'var(--text2)', fontWeight: 700, flexShrink: 0 }}>{label}</span>
      <span
        title={title}
        style={{
          minWidth: 0,
          overflow: 'hidden',
          textOverflow: 'ellipsis',
          whiteSpace: 'nowrap',
          fontSize: '15px',
          color: 'var(--text)',
          fontFamily: mono ? 'var(--fontM)' : undefined,
        }}
      >
        {value}
      </span>
    </div>
  )
}

function CopyButton({ text, label = '复制' }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false)
  const handleClick = async (event: React.MouseEvent<HTMLButtonElement>) => {
    event.preventDefault()
    event.stopPropagation()
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text)
      } else {
        const ta = document.createElement('textarea')
        ta.value = text
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select()
        document.execCommand('copy')
        document.body.removeChild(ta)
      }
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      // 复制失败时静默忽略
    }
  }
  return (
    <button
      onClick={handleClick}
      title="复制全部内容"
      style={{
        padding: '3px 10px',
        fontSize: '14px',
        fontWeight: 650,
        border: '1px solid var(--border)',
        borderRadius: 'var(--radius)',
        background: copied ? 'var(--green, #2ea043)' : 'var(--bg3)',
        color: copied ? '#fff' : 'var(--textH)',
        cursor: 'pointer',
        transition: 'background 0.15s, color 0.15s',
      }}
    >
      {copied ? '已复制' : label}
    </button>
  )
}

function CollapsibleSection({ title, children, open = false, copyText }: { title: string; children: ReactNode; open?: boolean; copyText?: string }) {
  return (
    <details
      open={open}
      style={{
        marginBottom: '12px',
        border: '1px solid var(--border)',
        borderRadius: 'var(--radius)',
        background: 'var(--bg3)',
        overflow: 'hidden',
      }}
    >
      <summary
        style={{
          padding: '10px 14px',
          fontSize: '15px',
          fontWeight: 750,
          color: 'var(--textH)',
          cursor: 'pointer',
          userSelect: 'none',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '8px',
        }}
      >
        <span>{title}</span>
        {copyText !== undefined && copyText !== '' && <CopyButton text={copyText} />}
      </summary>
      <div style={{ padding: '12px 14px', borderTop: '1px solid var(--border)', background: 'var(--surface)', maxHeight: '420px', overflowY: 'auto' }}>{children}</div>
    </details>
  )
}

function JsonView({ data }: { data: unknown }) {
  if (data === null || data === undefined) {
    return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无</span>
  }

  let text: string
  try {
    text = JSON.stringify(data, null, 2)
  } catch {
    text = String(data)
  }

  if (!text || text === '{}') return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无</span>
  return (
    <pre
      style={{
        whiteSpace: 'pre-wrap',
        margin: 0,
        fontFamily: 'var(--fontM)',
        fontSize: '14px',
        color: 'var(--text)',
        background: 'var(--bg)',
        padding: '12px',
        border: '1px solid var(--border)',
        borderRadius: 'var(--radius)',
        overflow: 'auto',
      }}
    >
      {text}
    </pre>
  )
}

function RawValueView({ value }: { value: unknown }) {
  if (value === null || value === undefined) {
    return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无</span>
  }

  let text: string
  if (typeof value === 'string') {
    text = value
  } else if (Array.isArray(value)) {
    text = value.map((item) => (typeof item === 'string' ? item : JSON.stringify(item, null, 2))).join('')
  } else if (typeof value === 'object' && Array.isArray((value as Record<string, unknown>).events)) {
    const events = (value as Record<string, unknown>).events as unknown[]
    text = events.map((item) => (typeof item === 'string' ? item : JSON.stringify(item, null, 2))).join('')
  } else {
    try {
      text = JSON.stringify(value, null, 2)
    } catch {
      text = String(value)
    }
  }

  if (!text.trim()) return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>空</span>
  return (
    <pre
      style={{
        whiteSpace: 'pre-wrap',
        margin: 0,
        fontFamily: 'var(--fontM)',
        fontSize: '14px',
        color: 'var(--text)',
        background: 'var(--bg)',
        padding: '12px',
        border: '1px solid var(--border)',
        borderRadius: 'var(--radius)',
        overflow: 'auto',
      }}
    >
      {text}
    </pre>
  )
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
    return value.map((item) => (typeof item === 'string' ? item : jsonToCopyText(item))).join('')
  }
  if (typeof value === 'object' && Array.isArray((value as Record<string, unknown>).events)) {
    const events = (value as Record<string, unknown>).events as unknown[]
    return events.map((item) => (typeof item === 'string' ? item : jsonToCopyText(item))).join('')
  }
  return jsonToCopyText(value)
}

function ContentBlockView({ block, index }: { block: unknown; index: number }) {
  if (typeof block === 'string') {
    return (
      <div style={{ padding: '8px', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
        <div style={{ display: 'flex', gap: '4px', marginBottom: '6px' }}><Tag>{index + 1}</Tag><Tag tone="on">text</Tag></div>
        <pre style={{ whiteSpace: 'pre-wrap', margin: 0, fontFamily: 'var(--fontM)', fontSize: '14px', color: 'var(--text)' }}>{block}</pre>
      </div>
    )
  }

  if (!block || typeof block !== 'object') {
    return (
      <div style={{ padding: '8px', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
        <div style={{ display: 'flex', gap: '4px', marginBottom: '6px' }}><Tag>{index + 1}</Tag><Tag>value</Tag></div>
        <pre style={{ whiteSpace: 'pre-wrap', margin: 0, fontFamily: 'var(--fontM)', fontSize: '14px', color: 'var(--text)' }}>{String(block)}</pre>
      </div>
    )
  }

  const record = block as Record<string, unknown>
  if (record.type === 'text') {
    const text = typeof record.text === 'string' ? record.text : typeof record.content === 'string' ? record.content : ''
    return (
      <div style={{ padding: '8px', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
        <div style={{ display: 'flex', gap: '4px', marginBottom: '6px' }}><Tag>{index + 1}</Tag><Tag tone="on">text</Tag></div>
        <pre style={{ whiteSpace: 'pre-wrap', margin: 0, fontFamily: 'var(--fontM)', fontSize: '14px', color: 'var(--text)' }}>{text}</pre>
      </div>
    )
  }

  if (record.type === 'tool_use') {
    return (
      <div style={{ padding: '8px', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
        <div style={{ display: 'flex', gap: '4px', marginBottom: '6px', flexWrap: 'wrap' }}>
          <Tag>{index + 1}</Tag><Tag tone="on">tool_use</Tag><Tag>{String(record.name || 'tool')}</Tag>
          {record.id !== undefined && <Tag>{String(record.id)}</Tag>}
        </div>
        <JsonView data={record.input ?? record} />
      </div>
    )
  }

  if (record.type === 'tool_result') {
    const content = Array.isArray(record.content) ? record.content : [record.content]
    return (
      <div style={{ padding: '8px', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
        <div style={{ display: 'flex', gap: '4px', marginBottom: '6px', flexWrap: 'wrap' }}>
          <Tag>{index + 1}</Tag><Tag tone={record.is_error ? 'err' : 'on'}>tool_result</Tag>
          {record.tool_use_id !== undefined && <Tag>{String(record.tool_use_id)}</Tag>}
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
          {content.map((item, itemIndex) => <ContentBlockView key={itemIndex} block={item} index={itemIndex} />)}
        </div>
      </div>
    )
  }

  return (
    <div style={{ padding: '8px', border: '1px solid var(--border)', borderRadius: 'var(--radius)' }}>
      <div style={{ display: 'flex', gap: '4px', marginBottom: '6px' }}><Tag>{index + 1}</Tag><Tag>{String(record.type || 'object')}</Tag></div>
      <JsonView data={record} />
    </div>
  )
}

function MessagesView({ messages }: { messages: unknown }) {
  if (!Array.isArray(messages) || messages.length === 0) {
    return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无</span>
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
      {messages.map((message, index) => {
        const record = message && typeof message === 'object' ? (message as Record<string, unknown>) : {}
        const parts = Array.isArray(record.content) ? record.content : [record.content]
        const preview = parts
          .map((part) => (typeof part === 'string' ? part : JSON.stringify(part)))
          .join(' ')
          .replace(/\s+/g, ' ')
          .slice(0, 120)

        return (
          <details
            key={index}
            style={{
              border: '1px solid var(--border)',
              borderRadius: 'var(--radius)',
              background: 'var(--bg3)',
              overflow: 'hidden',
            }}
          >
            <summary style={{ padding: '8px 12px', fontSize: '14px', cursor: 'pointer', userSelect: 'none' }}>
              <span style={{ color: 'var(--blue)', fontWeight: 750 }}>#{index + 1}</span>
              <span style={{ marginLeft: '8px', color: 'var(--text)', fontWeight: 700 }}>{String(record.role || 'unknown')}</span>
              <span style={{ marginLeft: '8px', color: 'var(--text2)' }}>{parts.length} 段</span>
              {preview && <span style={{ marginLeft: '12px', color: 'var(--text2)' }}>{preview}</span>}
            </summary>
            <div style={{ padding: '10px 12px', borderTop: '1px solid var(--border)', display: 'flex', flexDirection: 'column', gap: '6px' }}>
              {parts.map((part, partIndex) => <ContentBlockView key={partIndex} block={part} index={partIndex} />)}
            </div>
          </details>
        )
      })}
    </div>
  )
}

function AttemptsView({ attempts, currentLogId, onNavigate }: { attempts: RequestLogAttempt[]; currentLogId: number; onNavigate: (id: number) => void }) {
  if (!attempts.length) {
    return <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无重试记录</span>
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
      {[...attempts].sort((a, b) => (a.time || 0) - (b.time || 0)).map((attempt, index) => {
        const ok = !!attempt.success
        const status = ok ? '成功' : attempt.status || '失败'
        return (
          <div key={attempt.id || index} style={{ padding: '12px', borderRadius: '12px', background: 'var(--bg3)' }}>
            <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap', marginBottom: '6px' }}>
              {index > 0 && <span style={{ color: 'var(--text2)', marginRight: '2px' }}>→</span>}
              {attempt.id === currentLogId ? (
                <Tag>DB #{attempt.id}</Tag>
              ) : (
                <button onClick={() => onNavigate(attempt.id)} style={{ ...smallButtonStyle, padding: '1px 6px', fontFamily: 'var(--fontM)', fontSize: '13px' }}>
                  DB #{attempt.id}
                </button>
              )}
              <Tag tone={ok ? 'on' : 'err'}>{status}</Tag>
              <Tag>{attempt.provider_name || '-'} / {attempt.account_username || '-'} / {attempt.model || '-'}</Tag>
            </div>
            <div style={{ fontSize: '14px', color: 'var(--text2)', display: 'flex', flexWrap: 'wrap', gap: '6px', alignItems: 'center' }}>
              <span>用时 {formatSeconds(attempt.duration_ms)}</span>
              <span>· TTFT {formatSeconds(attempt.first_token_ms)}</span>
              <span>· Token {(attempt.prompt_tokens || 0) + (attempt.completion_tokens || 0)}（入 {attempt.prompt_tokens || 0} / 出 {attempt.completion_tokens || 0}）</span>
              {(attempt.cached_tokens || 0) > 0 && <Tag>缓存读 {attempt.cached_tokens}</Tag>}
              {(attempt.cache_creation_tokens || 0) > 0 && <Tag tone="warn">缓存写 {attempt.cache_creation_tokens}</Tag>}
            </div>
            {!ok && attempt.error_preview && (
              <div style={{ fontSize: '14px', color: 'var(--red)', marginTop: '6px', wordBreak: 'break-word' }}>{formatLogError(attempt.error_preview)}</div>
            )}
          </div>
        )
      })}
    </div>
  )
}

function Pagination({ page, totalPages, onPageChange }: { page: number; totalPages: number; onPageChange: (page: number) => void }) {
  const pageItems: (number | 'ellipsis')[] = []
  for (let i = 1; i <= totalPages; i += 1) {
    if (i === 1 || i === totalPages || (i >= page - 1 && i <= page + 1)) {
      pageItems.push(i)
    } else if (pageItems[pageItems.length - 1] !== 'ellipsis') {
      pageItems.push('ellipsis')
    }
  }

  const pageButtonStyle = (active = false, disabled = false): CSSProperties => ({
    padding: '4px 10px',
    fontSize: '14px',
    fontWeight: active ? 750 : 650,
    border: '1px solid var(--border)',
    borderRadius: 'var(--radius)',
    background: active ? 'var(--blue)' : 'var(--bg3)',
    color: active ? '#fff' : 'var(--text)',
    cursor: disabled ? 'not-allowed' : 'pointer',
    opacity: disabled ? 0.5 : 1,
  })

  return (
    <div style={{ display: 'flex', gap: '4px', alignItems: 'center', flexWrap: 'wrap' }}>
      <button disabled={page <= 1} onClick={() => onPageChange(page - 1)} style={pageButtonStyle(false, page <= 1)}>上一页</button>
      {pageItems.map((item, index) => item === 'ellipsis' ? (
        <span key={`ellipsis-${index}`} style={{ padding: '0 4px', color: 'var(--text2)' }}>...</span>
      ) : (
        <button key={item} onClick={() => onPageChange(item)} style={pageButtonStyle(item === page)}>{item}</button>
      ))}
      <button disabled={page >= totalPages} onClick={() => onPageChange(page + 1)} style={pageButtonStyle(false, page >= totalPages)}>下一页</button>
    </div>
  )
}

function RequestLogRow({ log, onDetail, onChannelClick, providerNameMap }: { log: RequestLog; onDetail: () => void; onChannelClick?: (providerName: string) => void; providerNameMap?: Map<string, string> }) {
  const requestedModel = log.requested_model || log.model || '-'
  const actualModel = log.actual_model || log.model || ''
  const hasModelDiff = !!actualModel && actualModel !== requestedModel
  const ttft = log.stream && log.success && log.first_token_ms != null ? formatSeconds(log.first_token_ms) : '-'
  const totalTokens = (log.prompt_tokens || 0) + (log.completion_tokens || 0) + (log.cached_tokens || 0) + (log.cache_creation_tokens || 0)
  const errorText = formatLogError(log.error_preview)
  const requestPath = log.endpoint || log.request_id || '-'
  const providerId = log.provider_name || ''
  const providerDisplay = (providerNameMap?.get(providerId) || providerId) || '-'

  return (
    <tr style={{ fontSize: '15px', borderBottom: '1px solid var(--border)' }}>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle', fontFamily: 'var(--fontM)', color: 'var(--text2)' }}>{log.id}</td>
      <td style={{ padding: '6px 8px', whiteSpace: 'nowrap', textAlign: 'center', verticalAlign: 'middle' }}>{new Date(log.time * 1000).toLocaleString()}</td>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle' }}><Tag>{clientTypeLabel(log.client_type)}</Tag></td>
      <td
        style={{ padding: '6px 8px', verticalAlign: 'middle', cursor: 'pointer' }}
        onClick={() => onChannelClick?.(log.provider_name)}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: '3px', alignItems: 'flex-start' }}>
          <span title={providerId} style={{ fontSize: '14px', fontWeight: 700, color: 'var(--blue)', textDecoration: 'underline' }}>{providerDisplay}</span>
          <span style={{ fontSize: '13px', color: 'var(--text2)' }}>{log.account_username || '-'}</span>
        </div>
      </td>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle' }}>{log.api_key_name || '-'}</td>
      <td style={{ padding: '6px 8px', fontFamily: 'var(--fontM)', verticalAlign: 'middle' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '3px', alignItems: 'flex-start' }}>
          <span style={{ color: hasModelDiff ? 'var(--text2)' : 'var(--blue)', fontWeight: hasModelDiff ? 500 : 500, wordBreak: 'break-word', textDecoration: hasModelDiff ? 'line-through' : 'none', opacity: hasModelDiff ? 0.7 : 1 }}>{requestedModel}</span>
          {hasModelDiff && (
            <div style={{ display: 'inline-flex', alignItems: 'center', gap: '4px', color: 'var(--blue)', fontSize: '13px', fontWeight: 700, flexWrap: 'wrap' }}>
              <span>→</span>
              <span style={{ wordBreak: 'break-word' }}>{actualModel}</span>
            </div>
          )}
        </div>
      </td>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle' }}>
        <div>
          <span style={{ fontWeight: 650 }}>{formatSeconds(log.duration_ms)}</span>
          <span style={{ color: 'var(--text2)', fontSize: '13px', marginLeft: '4px' }}>/ {ttft}</span>
          {log.stream && <span style={{ marginLeft: '4px' }}><Tag tone="on">流</Tag></span>}
        </div>
      </td>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle' }}>
        {!totalTokens ? <span style={{ color: 'var(--text2)', fontSize: '13px' }}>-</span> : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '3px', alignItems: 'center' }}>
            <div style={{ display: 'flex', gap: '4px', flexWrap: 'wrap', justifyContent: 'center' }}>
              <Tag tone="on">入 {log.prompt_tokens || 0}</Tag>
              <Tag tone="on">出 {log.completion_tokens || 0}</Tag>
            </div>
            <div style={{ display: 'flex', gap: '4px', flexWrap: 'wrap', justifyContent: 'center' }}>
              {(log.cached_tokens || 0) > 0 && <Tag>缓存读 {log.cached_tokens}</Tag>}
              {(log.cache_creation_tokens || 0) > 0 && <Tag tone="warn">写 {log.cache_creation_tokens}</Tag>}
            </div>
          </div>
        )}
      </td>
      <td style={{ padding: '6px 8px', verticalAlign: 'middle' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', alignItems: 'flex-start' }}>
          <span title={requestPath} style={{ fontFamily: 'var(--fontM)', fontSize: '12px', color: 'var(--text2)', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{requestPath}</span>
          <div style={{ display: 'flex', gap: '4px', flexWrap: 'wrap', alignItems: 'center' }}>
            <span title={log.request_id || '-'} style={{ fontFamily: 'var(--fontM)', fontSize: '12px', maxWidth: '120px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{log.request_id || '-'}</span>
            {log.parent_log_id != null && <Tag tone="on">父 #{log.parent_log_id}</Tag>}
          </div>
        </div>
      </td>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle' }}><StatusBadge log={log} /></td>
      <td style={{ padding: '6px 8px', verticalAlign: 'middle' }}>
        {errorText ? (
          <div
            title={errorText}
            style={{
              fontSize: '13px',
              lineHeight: 1.45,
              color: log.status === 'security_blocked' ? 'var(--yellow)' : 'var(--red)',
              width: '196px',
              maxWidth: '196px',
              display: '-webkit-box',
              WebkitLineClamp: 3,
              WebkitBoxOrient: 'vertical',
              overflow: 'hidden',
              whiteSpace: 'normal',
              wordBreak: 'break-word',
              textAlign: 'left',
            }}
          >
            {errorText}
          </div>
        ) : <span style={{ color: 'var(--text2)', fontSize: '13px' }}>-</span>}
      </td>
      <td style={{ padding: '6px 8px', textAlign: 'center', verticalAlign: 'middle' }}><button onClick={onDetail} style={smallButtonStyle}>详情</button></td>
    </tr>
  )
}

function DetailModal({ logId, onClose, onNavigate }: { logId: number; onClose: () => void; onNavigate: (id: number) => void }) {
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
        if (!cancelled) setError(err instanceof Error ? err.message : '加载详情失败')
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
  const routerRequestBody = detail ? parseJsonObject(detail.router_request_body) : {}
  const routerRequestHeaders = detail ? parseJsonObject(detail.router_request_headers) : {}
  const routerResponseBody = detail ? parseJsonRaw(detail.router_response_body) : null
  const responseBody = detail ? parseJsonRaw(detail.response_body) : null
  const responseHeaders = detail ? parseJsonObject(detail.response_headers) : {}

  return (
    <div
      onClick={onClose}
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 9999,
        display: 'flex',
        alignItems: 'flex-start',
        justifyContent: 'center',
        overflowY: 'auto',
        padding: '24px',
        background: 'rgba(0,0,0,0.5)',
        backdropFilter: 'blur(4px)',
        WebkitBackdropFilter: 'blur(4px)',
      }}
    >
      <div
        onClick={(event) => event.stopPropagation()}
        style={{
          width: '100%',
          maxWidth: '920px',
          maxHeight: '90vh',
          margin: 'auto',
          display: 'flex',
          flexDirection: 'column',
          background: 'var(--surface)',
          border: '1px solid var(--border)',
          borderRadius: 'var(--radiusL)',
          boxShadow: 'var(--shadow)',
          overflow: 'hidden',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '12px', padding: '16px 20px', borderBottom: '1px solid var(--border)', position: 'sticky', top: 0, background: 'var(--surface)', zIndex: 1, flexShrink: 0 }}>
          <h3 style={{ margin: 0, fontSize: '18px', fontWeight: 800, color: 'var(--textH)' }}>请求详情 #{logId}</h3>
          <button
            onClick={onClose}
            aria-label="关闭"
            style={{
              width: '32px',
              height: '32px',
              border: '1px solid var(--border)',
              borderRadius: 'var(--radius)',
              background: 'var(--bg3)',
              color: 'var(--text2)',
              fontSize: '20px',
              lineHeight: 1,
              cursor: 'pointer',
            }}
          >
            ×
          </button>
        </div>

        <div style={{ overflowY: 'auto', padding: '20px' }}>
          {loading && <div style={{ padding: '40px', textAlign: 'center', color: 'var(--text2)' }}>加载中...</div>}
          {error && (
            <div style={{ padding: '20px', color: 'var(--red)', textAlign: 'center' }}>
              {error}
              <button onClick={() => setReloadKey((key) => key + 1)} style={{ ...smallButtonStyle, marginLeft: '12px' }}>重试</button>
            </div>
          )}
          {detail && (
            <>
              <div style={{ marginBottom: '18px', padding: '14px 16px', border: '1px solid var(--border)', borderRadius: 'var(--radiusL)', background: 'var(--bg3)' }}>
                <div style={{ fontSize: '13px', fontWeight: 800, letterSpacing: '0.08em', textTransform: 'uppercase', color: 'var(--text2)', marginBottom: '12px' }}>基础信息</div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '12px' }}>
                  <KVRow label="ID" value={`#${detail.id ?? logId}`} mono />
                  <KVRow label="request_id" value={detail.request_id || '-'} mono title={detail.request_id || undefined} />
                  <KVRow
                    label="parent_log_id"
                    value={detail.parent_log_id != null ? (
                      <button onClick={() => onNavigate(detail.parent_log_id as number)} style={{ ...smallButtonStyle, padding: '1px 8px', fontFamily: 'var(--fontM)' }}>#{detail.parent_log_id}</button>
                    ) : <span style={{ color: 'var(--text2)' }}>顶层</span>}
                  />
                  <KVRow label="provider" value={<Tag tone="on">{detail.provider_name || '-'}</Tag>} />
                  <KVRow label="account" value={<Tag>{detail.account_username || '-'}</Tag>} />
                  <KVRow label="client_type" value={<Tag>{clientTypeLabel(detail.client_type)}</Tag>} />
                  <KVRow
                    label="model"
                    value={detail.actual_model && detail.actual_model !== (detail.requested_model || detail.model) ? (
                      <span style={{ display: 'inline-flex', flexDirection: 'column', gap: '1px' }}>
                        <span style={{ color: 'var(--text2)', textDecoration: 'line-through', opacity: 0.7 }}>{detail.requested_model || detail.model || '-'}</span>
                        <span style={{ color: 'var(--blue)' }}>→ {detail.actual_model}</span>
                      </span>
                    ) : (
                      <span style={{ color: 'var(--blue)' }}>{detail.requested_model || detail.model || '-'}</span>
                    )}
                  />
                  <KVRow label="upstream_returned_model" value={detail.upstream_returned_model ? <span style={{ color: 'var(--blue)' }}>{detail.upstream_returned_model}</span> : '-'} mono />
                  <KVRow label="endpoint" value={detail.endpoint || '-'} mono title={detail.endpoint || undefined} />
                  <KVRow label="api_key" value={detail.api_key_name || '-'} />
                  <KVRow label="duration/TTFT" value={`${formatSeconds(detail.duration_ms)} / ${formatSeconds(detail.first_token_ms)}`} />
                  <KVRow label="stream" value={detail.stream ? <Tag tone="on">是</Tag> : <Tag>否</Tag>} />
                  <KVRow
                    label="tokens"
                    value={(
                      <span style={{ display: 'inline-flex', gap: '4px', flexWrap: 'wrap' }}>
                        <Tag tone="on">输入 {detail.prompt_tokens || 0}</Tag>
                        <Tag tone="on">输出 {detail.completion_tokens || 0}</Tag>
                        {(detail.cached_tokens || 0) > 0 && <Tag>缓存读 {detail.cached_tokens}</Tag>}
                        {(detail.cache_creation_tokens || 0) > 0 && <Tag tone="warn">缓存写入 {detail.cache_creation_tokens}</Tag>}
                      </span>
                    )}
                  />
                  <KVRow label="status" value={<StatusBadge log={detail} />} />
                  <KVRow label="upstream_status" value={detail.upstream_status || '-'} mono />
                </div>
              </div>

              <CollapsibleSection title="请求参数" copyText={jsonToCopyText(requestBody)}><JsonView data={requestBody} /></CollapsibleSection>
              <CollapsibleSection title={`消息体${Array.isArray(requestBody.messages) ? ` (${requestBody.messages.length})` : ''}`} copyText={jsonToCopyText(requestBody.messages)}><MessagesView messages={requestBody.messages} /></CollapsibleSection>
              <CollapsibleSection title="渠道请求体" copyText={jsonToCopyText(routerRequestBody)}><JsonView data={routerRequestBody} /></CollapsibleSection>
              <CollapsibleSection title="渠道响应体" copyText={rawToCopyText(routerResponseBody)}><RawValueView value={routerResponseBody} /></CollapsibleSection>
              <CollapsibleSection title="响应体" copyText={rawToCopyText(responseBody)}><RawValueView value={responseBody} /></CollapsibleSection>
              <CollapsibleSection title="请求头" copyText={jsonToCopyText(requestHeaders)}><JsonView data={requestHeaders} /></CollapsibleSection>
              <CollapsibleSection title="渠道请求头" copyText={jsonToCopyText(routerRequestHeaders)}><JsonView data={routerRequestHeaders} /></CollapsibleSection>
              <CollapsibleSection title="响应头" copyText={jsonToCopyText(responseHeaders)}><JsonView data={responseHeaders} /></CollapsibleSection>
              <CollapsibleSection title={`重试记录${detail.attempts.length ? ` (${detail.attempts.length})` : ''}`}><AttemptsView attempts={detail.attempts} currentLogId={logId} onNavigate={onNavigate} /></CollapsibleSection>
              <CollapsibleSection
                title={`安全事件${detail.security_events?.length ? ` (${detail.security_events.length})` : ''}`}
                open={(detail.security_events?.length ?? 0) > 0 || detail.status === 'security_blocked'}
              >
                {detail.security_events && detail.security_events.length > 0 ? (
                  <SecurityEventsView events={detail.security_events} />
                ) : (
                  <span style={{ color: 'var(--text2)', fontSize: '14px' }}>无安全事件</span>
                )}
              </CollapsibleSection>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

export function RequestLogs() {
  const initialNow = useMemo(() => Math.floor(Date.now() / 1000), [])
  const [startInput, setStartInput] = useState(() => toDateTimeLocal(initialNow - 86400))
  // 默认结束时间比当前时间晚 2 小时，便于覆盖时钟漂移和短时未来日志
  const [endInput, setEndInput] = useState(() => toDateTimeLocalMillis(Date.now() + 2 * 3600 * 1000))
  const [providerFilter, setProviderFilter] = useState('')
  const [modelFilter, setModelFilter] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [appliedFilters, setAppliedFilters] = useState<{
    start_time: number
    end_time: number
    provider_name: string
    model: string
    status: string
  }>(() => ({
    start_time: initialNow - 86400,
    end_time: initialNow,
    provider_name: '',
    model: '',
    status: '',
  }))
  const [providers, setProviders] = useState<ProviderSummary[]>([])
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [data, setData] = useState<{ total: number; rows: RequestLog[] } | null>(null)
  const [detailId, setDetailId] = useState<number | null>(null)
  const [editingProvider, setEditingProvider] = useState<ProviderSummary | null>(null)

  useEffect(() => {
    let cancelled = false
    getProviders()
      .then((value) => {
        if (!cancelled) setProviders(value)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  const providerNameMap = useMemo(() => {
    const map = new Map<string, string>()
    providers.forEach((provider) => map.set(provider.id, provider.remark || provider.id))
    return map
  }, [providers])

  const allModels = useMemo(() => {
    const modelSet = new Set<string>()
    providers.forEach((provider) => {
      ;(provider.models || []).forEach((model) => modelSet.add(model))
    })
    return Array.from(modelSet).sort()
  }, [providers])

  const providerNameMap = useMemo(() => {
    const map = new Map<string, string>()
    providers.forEach((p) => {
      const label = (p.remark && p.remark.trim()) || (p as { name?: string }).name || p.id
      if (p.id) map.set(p.id, label)
    })
    return map
  }, [providers])

  const buildQuery = useCallback((targetPage: number, targetPageSize: number): RequestLogQuery => {
    const query: RequestLogQuery = {
      limit: targetPageSize,
      offset: (targetPage - 1) * targetPageSize,
      start_time: appliedFilters.start_time,
      end_time: appliedFilters.end_time,
    }
    if (appliedFilters.provider_name) query.provider_name = appliedFilters.provider_name
    if (appliedFilters.model) query.model = appliedFilters.model
    if (appliedFilters.status) query.status = appliedFilters.status
    return query
  }, [appliedFilters])

  const fetchData = useCallback(async (targetPage: number, targetPageSize: number) => {
    setLoading(true)
    setError(null)
    try {
      const result = await getRequestLogs(buildQuery(targetPage, targetPageSize))
      const raw = result as unknown as { total?: number; rows?: RequestLog[]; items?: RequestLog[] }
      const rows = raw.rows ?? raw.items ?? []
      setData({ total: raw.total ?? rows.length, rows })
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [buildQuery])

  useEffect(() => {
    fetchData(page, pageSize)
  }, [fetchData, page, pageSize])

  const applyQuickRange = (shortcut: '1h' | '6h' | '24h' | 'today') => {
    const now = Math.floor(Date.now() / 1000)
    let start = now - 86400
    // 结束时间统一为「当前+2小时」，便于覆盖时钟漂移和短时未来日志
    const end = now + 2 * 3600
    if (shortcut === '1h') start = now - 3600
    if (shortcut === '6h') start = now - 6 * 3600
    if (shortcut === '24h') start = now - 86400
    if (shortcut === 'today') {
      const d = new Date()
      start = Math.floor(new Date(d.getFullYear(), d.getMonth(), d.getDate(), 0, 0, 0).getTime() / 1000)
    }
    setStartInput(toDateTimeLocal(start))
    setEndInput(toDateTimeLocal(end))
  }

  const handleQuery = () => {
    const start = fromDateTimeLocal(startInput)
    const end = fromDateTimeLocal(endInput)
    if (start === null || end === null || start > end) {
      setError('请选择有效时间范围')
      return
    }
    setAppliedFilters({
      start_time: start,
      end_time: end,
      provider_name: providerFilter,
      model: modelFilter,
      status: statusFilter,
    })
    setPage(1)
  }

  const total = data?.total ?? 0
  const rows = data?.rows ?? []
  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  const startIdx = total > 0 ? (page - 1) * pageSize + 1 : 0
  const endIdx = Math.min(page * pageSize, total)

  return (
    <AdminPage title="请求日志" description="查看所有 API 请求的详细记录和状态">
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          gap: '8px',
          padding: '12px',
          background: 'var(--surface)',
          border: '1px solid var(--border)',
          borderRadius: 'var(--radiusL)',
          alignItems: 'flex-end',
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
          <label style={{ fontSize: '13px', color: 'var(--text2)', fontWeight: 700 }}>开始时间</label>
          <input type="datetime-local" value={startInput} onChange={(event) => setStartInput(event.target.value)} style={fieldStyle} />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
          <label style={{ fontSize: '13px', color: 'var(--text2)', fontWeight: 700 }}>结束时间</label>
          <input type="datetime-local" value={endInput} onChange={(event) => setEndInput(event.target.value)} style={fieldStyle} />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
          <label style={{ fontSize: '13px', color: 'var(--text2)', fontWeight: 700 }}>快捷</label>
          <div style={quickGroupStyle}>
            <button onClick={() => applyQuickRange('1h')} style={quickButtonStyle}>1h</button>
            <button onClick={() => applyQuickRange('6h')} style={quickButtonStyle}>6h</button>
            <button onClick={() => applyQuickRange('24h')} style={quickButtonStyle}>24h</button>
            <button onClick={() => applyQuickRange('today')} style={quickButtonStyle}>今天</button>
          </div>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', minWidth: '160px' }}>
          <label style={{ fontSize: '13px', color: 'var(--text2)', fontWeight: 700 }}>渠道</label>
          <input
            list="rl-provider-options"
            value={providerFilter}
            placeholder="输入或选择渠道"
            onChange={(event) => setProviderFilter(event.target.value)}
            style={fieldStyle}
          />
          <datalist id="rl-provider-options">
            {providers.map((provider) => (
              <option key={provider.id} value={provider.id}>{provider.remark || '未命名渠道'}</option>
            ))}
          </datalist>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', minWidth: '180px' }}>
          <label style={{ fontSize: '13px', color: 'var(--text2)', fontWeight: 700 }}>模型</label>
          <input
            list="rl-model-options"
            value={modelFilter}
            placeholder="输入或选择模型"
            onChange={(event) => setModelFilter(event.target.value)}
            style={fieldStyle}
          />
          <datalist id="rl-model-options">
            {allModels.map((model) => <option key={model} value={model} />)}
          </datalist>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px', minWidth: '120px' }}>
          <label style={{ fontSize: '13px', color: 'var(--text2)', fontWeight: 700 }}>状态</label>
          <select value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)} style={selectStyle}>
            {STATUS_OPTIONS.map((option) => (
              <option key={option.value || 'all'} value={option.value}>{option.label}</option>
            ))}
          </select>
        </div>
        <button
          onClick={handleQuery}
          disabled={loading}
          style={{
            padding: '7px 22px',
            fontSize: '15px',
            fontWeight: 750,
            border: 'none',
            borderRadius: 'var(--radius)',
            background: 'var(--blue)',
            color: '#fff',
            cursor: loading ? 'not-allowed' : 'pointer',
            opacity: loading ? 0.6 : 1,
          }}
        >
          {loading ? '查询中...' : '查询'}
        </button>
      </div>

      {error && (
        <div style={{ padding: '12px 16px', background: 'rgba(251, 113, 133, 0.10)', border: '1px solid var(--red)', borderRadius: 'var(--radius)', color: 'var(--red)', fontSize: '15px' }}>
          {error}
          <button onClick={() => fetchData(page, pageSize)} style={{ ...smallButtonStyle, marginLeft: '12px', color: 'var(--red)', borderColor: 'var(--red)' }}>重试</button>
        </div>
      )}

      <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--radiusL)', overflow: 'hidden' }}>
        <div style={{ overflowX: 'auto', maxHeight: 'calc(100vh - 340px)' }}>
          <table style={{ width: '100%', minWidth: '1410px', borderCollapse: 'collapse', tableLayout: 'fixed' }}>
            <colgroup>
              <col style={{ width: '60px' }} />
              <col style={{ width: '150px' }} />
              <col style={{ width: '82px' }} />
              <col style={{ width: '130px' }} />
              <col style={{ width: '110px' }} />
              <col style={{ width: '145px' }} />
              <col style={{ width: '105px' }} />
              <col style={{ width: '135px' }} />
              <col style={{ width: '150px' }} />
              <col style={{ width: '82px' }} />
              <col style={{ width: '196px' }} />
              <col style={{ width: '70px' }} />
            </colgroup>
            <thead>
              <tr style={{ fontSize: '14px', color: 'var(--text2)', textAlign: 'center', background: 'var(--bg3)' }}>
                <th style={{ padding: '7px 8px' }}>ID</th>
                <th style={{ padding: '7px 8px' }}>时间</th>
                <th style={{ padding: '7px 8px' }}>客户端</th>
                <th style={{ padding: '7px 8px' }}>渠道/账号</th>
                <th style={{ padding: '7px 8px' }}>API Key</th>
                <th style={{ padding: '7px 8px' }}>模型</th>
                <th style={{ padding: '7px 8px' }}>用时/首字</th>
                <th style={{ padding: '7px 8px' }}>输入/输出</th>
                <th style={{ padding: '7px 8px' }}>请求路径</th>
                <th style={{ padding: '7px 8px' }}>结果</th>
                <th style={{ padding: '7px 8px' }}>异常内容</th>
                <th style={{ padding: '7px 8px' }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={12} style={{ padding: '32px', textAlign: 'center', color: 'var(--text2)' }}>{loading ? '加载中...' : '暂无日志'}</td>
                </tr>
              ) : rows.map((row) => <RequestLogRow key={row.id} log={row} onDetail={() => setDetailId(row.id)} onChannelClick={(name) => { const p = providers.find((it) => it.id === name); if (p) setEditingProvider(p) }} providerNameMap={providerNameMap} />)}
            </tbody>
          </table>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '8px', padding: '10px 16px', borderTop: '1px solid var(--border)', background: 'var(--bg3)' }}>
          <span style={{ fontSize: '14px', color: 'var(--text2)' }}>显示 {startIdx}-{endIdx} / {total} 条</span>
          <Pagination page={page} totalPages={totalPages} onPageChange={setPage} />
          <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
            <span style={{ fontSize: '14px', color: 'var(--text2)' }}>每页</span>
            <select
              value={pageSize}
              onChange={(event) => {
                setPageSize(Number(event.target.value))
                setPage(1)
              }}
              style={{ padding: '3px 6px', fontSize: '14px', border: '1px solid var(--border)', borderRadius: 'var(--radius)', background: 'var(--bg3)', color: 'var(--textH)', cursor: 'pointer' }}
            >
              {PAGE_SIZE_OPTIONS.map((option) => <option key={option} value={option}>{option}</option>)}
            </select>
          </div>
        </div>
      </div>

      {detailId !== null && <DetailModal logId={detailId} onClose={() => setDetailId(null)} onNavigate={setDetailId} />}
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
