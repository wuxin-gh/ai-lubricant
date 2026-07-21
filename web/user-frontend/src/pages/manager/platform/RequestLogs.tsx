import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import dayjs, { type Dayjs } from 'dayjs'
import {
  Check,
  ChevronsUpDown,
  Copy,
  Eraser,
  RefreshCw,
  Search,
  X,
} from 'lucide-react'
import { toast } from 'sonner'
import { AdminPage } from '@/components/manager/platform-page'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from '@/components/ui/accordion'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Spinner } from '@/components/ui/spinner'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { cn } from '@/lib/utils'
import { getRequestLogDetail, getRequestLogs } from '@admin/api/logs'
import type { RequestLogQuery } from '@admin/api/logs'
import { getProviders } from '@admin/api/providers'
import { getApiKeys } from '@admin/api/apiKeys'
import { UnifiedProviderModal } from '@admin/pages/Channels/Channels'
import type {
  ApiKey,
  ProviderLite,
  RequestLog,
  RequestLogAttempt,
  RequestLogDetail,
  RequestLogSecurityEvent,
} from '@admin/types/admin'

// ==================== 常量 ====================

const PAGE_SIZE_OPTIONS = [10, 20, 50, 100]

const CLIENT_TYPE_OPTIONS = ['Claude', 'Codex', 'Cursor', 'Cline', 'Roo', 'Gemini']

// Radix Select 禁止空字符串值，用哨兵表示「全部」，回传时映射回 ''
const ALL = '__all__'

// 结束时间统一为「当前 + 2 小时」，覆盖时钟漂移与短时未来日志
function presetEnd(): Dayjs {
  return dayjs().add(2, 'hour')
}

const RANGE_PRESETS: { label: string; value: () => [Dayjs, Dayjs] }[] = [
  { label: '1h', value: () => [dayjs().subtract(1, 'hour'), presetEnd()] },
  { label: '6h', value: () => [dayjs().subtract(6, 'hour'), presetEnd()] },
  { label: '24h', value: () => [dayjs().subtract(24, 'hour'), presetEnd()] },
  { label: '今天', value: () => [dayjs().startOf('day'), presetEnd()] },
]

const STATUS_OPTIONS: { value: string; label: string }[] = [
  { value: 'success', label: '成功' },
  { value: 'failed', label: '失败' },
  { value: 'error', label: '异常' },
  { value: 'cancelled', label: '已取消' },
  { value: 'requesting', label: '请求中' },
  { value: 'security_blocked', label: '安全拦截' },
  { value: 'empty_non_stream', label: '空响应' },
]

// ==================== 工具函数 ====================

function fromDayjs(d: Dayjs | null): number | null {
  if (!d || !d.isValid()) return null
  return d.unix()
}

/** 把 Dayjs 转为 <input type="datetime-local"> 需要的 `YYYY-MM-DDTHH:mm` 字符串。 */
function toDateTimeLocal(d: Dayjs): string {
  return d.format('YYYY-MM-DDTHH:mm')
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

// ==================== 通用视图原子 ====================

type TagColor =
  | 'success'
  | 'warning'
  | 'processing'
  | 'error'
  | 'danger'
  | 'orange'
  | 'green'
  | 'default'

const TAG_TONE: Record<TagColor, string> = {
  success: 'border-green-500/40 text-green-600 dark:text-green-400',
  green: 'border-green-500/40 text-green-600 dark:text-green-400',
  warning: 'border-yellow-500/40 text-yellow-600 dark:text-yellow-500',
  orange: 'border-orange-500/40 text-orange-600 dark:text-orange-400',
  processing: 'border-blue-500/40 text-blue-600 dark:text-blue-400',
  error: 'border-red-500/40 text-red-600 dark:text-red-400',
  danger: 'border-red-500/40 text-red-600 dark:text-red-400',
  default: '',
}

function ColorTag({
  color = 'default',
  children,
  className,
}: {
  color?: TagColor
  children: ReactNode
  className?: string
}) {
  return (
    <Badge variant="outline" className={cn('font-normal', TAG_TONE[color], className)}>
      {children}
    </Badge>
  )
}

function Muted({ children, className }: { children: ReactNode; className?: string }) {
  return <span className={cn('text-muted-foreground', className)}>{children}</span>
}

/** 可搜索、可清空的单选下拉（对齐 antd Select showSearch allowClear）。 */
function SearchSelect({
  value,
  onChange,
  options,
  placeholder,
  width,
  allowClear = true,
}: {
  value: string
  onChange: (v: string) => void
  options: { label: string; value: string }[]
  placeholder?: string
  width?: number
  allowClear?: boolean
}) {
  const [open, setOpen] = useState(false)
  const selected = options.find((o) => o.value === value)
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          className="h-9 justify-between font-normal"
          style={{ width }}
        >
          <span className={cn('truncate', !selected && 'text-muted-foreground')}>
            {selected ? selected.label : placeholder}
          </span>
          <span className="ml-1 flex items-center gap-1">
            {allowClear && value ? (
              <span
                role="button"
                tabIndex={-1}
                aria-label="清除"
                className="opacity-60 hover:opacity-100"
                onClick={(e) => {
                  e.stopPropagation()
                  onChange('')
                }}
              >
                <X className="size-3.5" />
              </span>
            ) : null}
            <ChevronsUpDown className="size-3.5 opacity-50" />
          </span>
        </Button>
      </PopoverTrigger>
      <PopoverContent className="p-0" style={{ width }} align="start">
        <Command>
          <CommandInput placeholder={placeholder} />
          <CommandList>
            <CommandEmpty>无匹配</CommandEmpty>
            <CommandGroup>
              {options.map((o) => (
                <CommandItem
                  key={o.value}
                  value={o.label}
                  onSelect={() => {
                    onChange(o.value)
                    setOpen(false)
                  }}
                >
                  <Check
                    className={cn(
                      'mr-2 size-4',
                      value === o.value ? 'opacity-100' : 'opacity-0',
                    )}
                  />
                  <span className="truncate">{o.label}</span>
                </CommandItem>
              ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}

function FilterField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1">
      <span className="text-[13px] font-bold text-muted-foreground">{label}</span>
      {children}
    </div>
  )
}

// ==================== 状态 / Tag 工具 ====================

function statusTag(log: RequestLog | RequestLogDetail) {
  if (log.success) return <ColorTag color="success">成功</ColorTag>
  if (log.status === 'security_blocked') return <ColorTag color="warning">安全拦截</ColorTag>
  if (log.status === 'cancelled') return <ColorTag color="warning">已取消</ColorTag>
  if (log.status === 'empty_non_stream') return <ColorTag color="warning">空响应</ColorTag>
  if (log.status === 'requesting') return <ColorTag color="processing">请求中</ColorTag>
  return <ColorTag color="error">失败</ColorTag>
}

function severityColor(severity?: string): TagColor {
  if (severity === 'high') return 'error'
  if (severity === 'warn') return 'warning'
  if (severity === 'info') return 'processing'
  return 'default'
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
    return <JsonPrimitive name={name} value="null" color={JSON_SYNTAX_COLORS.nullish} />
  }
  if (typeof data === 'boolean') {
    return (
      <JsonPrimitive name={name} value={String(data)} color={JSON_SYNTAX_COLORS.boolean} />
    )
  }
  if (typeof data === 'number') {
    return (
      <JsonPrimitive name={name} value={String(data)} color={JSON_SYNTAX_COLORS.number} />
    )
  }
  if (typeof data === 'string') {
    return (
      <JsonPrimitive name={name} value={`"${data}"`} color={JSON_SYNTAX_COLORS.string} />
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
        <span style={{ color: JSON_SYNTAX_COLORS.brace, marginRight: 4, fontSize: 10 }}>
          {open ? '▼' : '▶'}
        </span>
        <span style={{ color: JSON_SYNTAX_COLORS.brace }}>
          {open ? openBrace : `${openBrace}${entries.length}${closeBrace}`}
        </span>
      </span>
      {open && (
        <div style={{ marginLeft: 16, borderLeft: '1px solid var(--border)', paddingLeft: 8 }}>
          {entries.map(([k, v]) => (
            <JsonNode key={k} data={v} name={isArray ? undefined : k} depth={depth + 1} />
          ))}
          <div style={{ color: JSON_SYNTAX_COLORS.brace }}>{closeBrace}</div>
        </div>
      )}
    </div>
  )
}

function JsonView({ data }: { data: unknown }) {
  if (data === null || data === undefined) {
    return <Muted>无</Muted>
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
    return <Muted>无</Muted>
  }
  return (
    <div style={{ maxHeight: 400, overflow: 'auto' }}>
      <JsonNode data={data} depth={0} />
    </div>
  )
}

function RawStringValueView({ text }: { text: string }) {
  if (!text.trim()) return <Muted>空</Muted>
  return (
    <code
      className="block rounded bg-muted px-2 py-1 text-[13px]"
      style={{ whiteSpace: 'pre-wrap', maxHeight: 400, overflow: 'auto' }}
    >
      {text}
    </code>
  )
}

function RawValueView({ value }: { value: unknown }) {
  if (value === null || value === undefined) {
    return <Muted>无</Muted>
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

function ContentBlockView({ block, index }: { block: unknown; index: number }) {
  if (typeof block === 'string') {
    return (
      <div className="mb-2">
        <div className="mb-1 flex items-center gap-1">
          <ColorTag>{index + 1}</ColorTag>
          <ColorTag color="processing">text</ColorTag>
        </div>
        <code className="block rounded bg-muted px-2 py-1 text-[13px]" style={{ whiteSpace: 'pre-wrap' }}>
          {block}
        </code>
      </div>
    )
  }

  if (!block || typeof block !== 'object') {
    return (
      <div className="mb-2">
        <div className="mb-1 flex items-center gap-1">
          <ColorTag>{index + 1}</ColorTag>
          <ColorTag>value</ColorTag>
        </div>
        <code className="block rounded bg-muted px-2 py-1 text-[13px]" style={{ whiteSpace: 'pre-wrap' }}>
          {String(block)}
        </code>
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
      <div className="mb-2">
        <div className="mb-1 flex items-center gap-1">
          <ColorTag>{index + 1}</ColorTag>
          <ColorTag color="processing">text</ColorTag>
        </div>
        <code className="block rounded bg-muted px-2 py-1 text-[13px]" style={{ whiteSpace: 'pre-wrap' }}>
          {text}
        </code>
      </div>
    )
  }

  if (record.type === 'tool_use') {
    return (
      <div className="mb-2">
        <div className="mb-1 flex flex-wrap items-center gap-1">
          <ColorTag>{index + 1}</ColorTag>
          <ColorTag color="processing">tool_use</ColorTag>
          <ColorTag>{String(record.name || 'tool')}</ColorTag>
          {record.id !== undefined && <ColorTag>{String(record.id)}</ColorTag>}
        </div>
        <JsonView data={record.input ?? record} />
      </div>
    )
  }

  if (record.type === 'tool_result') {
    const content = Array.isArray(record.content) ? record.content : [record.content]
    return (
      <div className="mb-2">
        <div className="mb-1 flex flex-wrap items-center gap-1">
          <ColorTag>{index + 1}</ColorTag>
          <ColorTag color={record.is_error ? 'error' : 'processing'}>tool_result</ColorTag>
          {record.tool_use_id !== undefined && <ColorTag>{String(record.tool_use_id)}</ColorTag>}
        </div>
        <div className="flex flex-col gap-1.5">
          {content.map((item, itemIndex) => (
            <ContentBlockView key={itemIndex} block={item} index={itemIndex} />
          ))}
        </div>
      </div>
    )
  }

  return (
    <div className="mb-2">
      <div className="mb-1 flex items-center gap-1">
        <ColorTag>{index + 1}</ColorTag>
        <ColorTag>{String(record.type || 'object')}</ColorTag>
      </div>
      <JsonView data={record} />
    </div>
  )
}

function MessagesView({ messages }: { messages: unknown }) {
  if (!Array.isArray(messages) || messages.length === 0) {
    return <Muted>无</Muted>
  }

  return (
    <Accordion type="multiple" className="w-full">
      {messages.map((message, index) => {
        const record =
          message && typeof message === 'object'
            ? (message as Record<string, unknown>)
            : {}
        const parts = Array.isArray(record.content) ? record.content : [record.content]
        const preview = parts
          .map((part) => (typeof part === 'string' ? part : JSON.stringify(part)))
          .join(' ')
          .replace(/\s+/g, ' ')
          .slice(0, 120)

        return (
          <AccordionItem key={index} value={String(index)}>
            <AccordionTrigger className="py-2">
              <span className="flex flex-wrap items-center gap-2 text-left">
                <span className="font-bold" style={{ color: 'var(--blue)' }}>
                  #{index + 1}
                </span>
                <span className="font-bold">{String(record.role || 'unknown')}</span>
                <Muted>{parts.length} 段</Muted>
                {preview && <Muted className="truncate">{preview}</Muted>}
              </span>
            </AccordionTrigger>
            <AccordionContent>
              <div className="flex flex-col gap-1.5">
                {parts.map((part, partIndex) => (
                  <ContentBlockView key={partIndex} block={part} index={partIndex} />
                ))}
              </div>
            </AccordionContent>
          </AccordionItem>
        )
      })}
    </Accordion>
  )
}

// ==================== 安全事件 / 重试记录展示 ====================

function securityReasonText(detail: Record<string, unknown>): string {
  if (!detail) return ''
  if (typeof detail.prefix === 'string' && detail.prefix) return `命中的凭据前缀: ${detail.prefix}***`
  if (typeof detail.match_preview === 'string' && detail.match_preview) return `触发片段: ${detail.match_preview}`
  if (typeof detail.reason === 'string' && detail.reason) return detail.reason
  if (typeof detail.role === 'string' && detail.role) return `命中角色: ${detail.role}`
  const flat = Object.entries(detail)
    .map(([k, v]) => `${k}: ${String(v)}`)
    .join(', ')
  return flat
}

function SecurityEventsView({ events }: { events: RequestLogSecurityEvent[] }) {
  if (!events.length) {
    return <Muted>无安全事件</Muted>
  }

  return (
    <div className="flex flex-col gap-2.5">
      {events.map((event) => {
        const detail =
          event.detail && typeof event.detail === 'object'
            ? (event.detail as Record<string, unknown>)
            : {}
        const matchPreview =
          typeof detail.match_preview === 'string' ? detail.match_preview : ''
        const role = typeof detail.role === 'string' ? detail.role : ''
        const sourceIp = event.source_ip || '-'
        const time = event.event_time
          ? new Date(event.event_time * 1000).toLocaleString()
          : '-'
        const reasonText = securityReasonText(detail)

        return (
          <Card key={event.id} size="sm" className="p-3 shadow-none">
            <div className="mb-2 flex flex-wrap items-center gap-1.5">
              <ColorTag color={severityColor(event.severity)}>{event.severity || 'info'}</ColorTag>
              <ColorTag color="processing">{event.tag || '-'}</ColorTag>
              <Muted className="text-xs">事件 ID #{event.id}</Muted>
              <Muted className="text-xs">· {time}</Muted>
              {event.request_id && <Muted className="text-xs">· 请求 {event.request_id}</Muted>}
              {event.model && <Muted className="text-xs">· 模型 {event.model}</Muted>}
              <Muted className="text-xs">· 来源 IP {sourceIp}</Muted>
              {role && <ColorTag>{role}</ColorTag>}
            </div>
            {reasonText && !matchPreview && (
              <div className="mb-1.5">
                <Muted className="mr-1.5">拦截原因：</Muted>
                <span className="text-yellow-600 dark:text-yellow-500">{reasonText}</span>
              </div>
            )}
            {matchPreview && (
              <div className="mb-1.5">
                <Muted className="mr-1.5">触发片段：</Muted>
                <code className="rounded bg-muted px-1 text-red-600 dark:text-red-400">
                  {matchPreview}
                </code>
              </div>
            )}
            {Object.keys(detail).length > 0 && (
              <Accordion type="multiple" className="w-full">
                <AccordionItem value="detail" className="border-b-0">
                  <AccordionTrigger className="py-1.5">
                    <Muted className="text-xs">完整 detail</Muted>
                  </AccordionTrigger>
                  <AccordionContent>
                    <JsonView data={detail} />
                  </AccordionContent>
                </AccordionItem>
              </Accordion>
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
    return <Muted>无重试记录</Muted>
  }

  return (
    <div className="flex flex-col gap-2">
      {[...attempts]
        .sort((a, b) => (a.attempt_no || a.time || 0) - (b.attempt_no || b.time || 0))
        .map((attempt, index) => {
          const ok = !!attempt.success
          const status = ok ? '成功' : attempt.status || '失败'
          const totalTokens =
            (attempt.prompt_tokens || 0) + (attempt.completion_tokens || 0)

          return (
            <Card key={attempt.id || index} size="sm" className="p-3 shadow-none">
              <div className="mb-1.5 flex flex-wrap items-center gap-2">
                {index > 0 && <Muted>→</Muted>}
                <ColorTag color="processing">Attempt {attempt.attempt_no ?? index + 1}</ColorTag>
                {attempt.id === currentLogId ? (
                  <ColorTag>DB #{attempt.id}</ColorTag>
                ) : (
                  <Button
                    size="sm"
                    variant="link"
                    className="h-auto p-0"
                    onClick={() => onNavigate(attempt.id)}
                  >
                    DB #{attempt.id}
                  </Button>
                )}
                <ColorTag color={ok ? 'success' : 'error'}>{status}</ColorTag>
                <ColorTag>
                  {attempt.provider_name || '-'} / {attempt.account_username || '-'} /{' '}
                  {attempt.model || '-'}
                </ColorTag>
                {attempt.archived && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <span>
                        <ColorTag>已归档</ColorTag>
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>该 attempt 已归档，仅保留元数据，正文为空</TooltipContent>
                  </Tooltip>
                )}
                {attempt.payload_truncated && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <span>
                        <ColorTag color="orange">正文省略</ColorTag>
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>写入队列压力下正文被剥离，仅保留元数据</TooltipContent>
                  </Tooltip>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <Muted>用时 {formatSeconds(attempt.duration_ms)}</Muted>
                <Muted>· TTFT {formatSeconds(attempt.first_token_ms)}</Muted>
                <Muted>
                  · Token {totalTokens}（入 {attempt.prompt_tokens || 0} / 出{' '}
                  {attempt.completion_tokens || 0}）
                </Muted>
                {(attempt.cached_tokens || 0) > 0 && <ColorTag>缓存读 {attempt.cached_tokens}</ColorTag>}
                {(attempt.cache_creation_tokens || 0) > 0 && (
                  <ColorTag color="warning">缓存写 {attempt.cache_creation_tokens}</ColorTag>
                )}
              </div>
              {!ok && attempt.error_preview && (
                <div className="mt-1.5 break-words text-red-600 dark:text-red-400">
                  {formatLogError(attempt.error_preview)}
                </div>
              )}
            </Card>
          )
        })}
    </div>
  )
}

// ==================== 详情弹窗 ====================

function CopyButton({ text, label = '复制' }: { text: string; label?: string }) {
  if (!text) return null
  return (
    <Button
      size="sm"
      variant="outline"
      onClick={(e) => {
        e.stopPropagation()
        void navigator.clipboard
          .writeText(text)
          .then(() => toast.success('已复制'))
          .catch(() => toast.error('复制失败'))
      }}
    >
      <Copy className="size-3.5" />
      {label}
    </Button>
  )
}

/** 详情基础信息网格（对齐 antd Descriptions bordered column=3）。 */
function InfoGrid({ items }: { items: { key: string; label: ReactNode; children: ReactNode }[] }) {
  return (
    <div className="grid grid-cols-1 overflow-hidden rounded-md border sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
      {items.map((item) => (
        <div key={item.key} className="flex flex-col gap-1 border-b border-r p-2.5 last:border-r">
          <span className="text-xs text-muted-foreground">{item.label}</span>
          <div className="text-[13px]">{item.children}</div>
        </div>
      ))}
    </div>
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

  const baseInfoItems = detail
    ? [
        { key: 'id', label: '日志 ID', children: `#${detail.id ?? logId}` },
        {
          key: 'request_id',
          label: '请求 ID',
          children: <code className="rounded bg-muted px-1">{detail.request_id || '-'}</code>,
        },
        {
          key: 'attempt',
          label: '尝试序号',
          children: (() => {
            const totalAttempts = (detail.attempts?.length ?? 0) + 1
            const no = detail.attempt_no ?? 1
            return (
              <span className="flex flex-wrap items-center gap-1">
                <code className="rounded bg-muted px-1">
                  第 {no} / {totalAttempts} 次
                </code>
                {totalAttempts > 1 && <ColorTag color="warning">共 {totalAttempts} 次</ColorTag>}
                {detail.payload_truncated && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <span>
                        <ColorTag color="orange">正文省略</ColorTag>
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>
                      该条日志因写入队列压力被剥离正文（请求/响应体、请求头），仅保留元数据
                    </TooltipContent>
                  </Tooltip>
                )}
              </span>
            )
          })(),
        },
        {
          key: 'provider',
          label: '渠道',
          children: <ColorTag color="processing">{detail.provider_name || '-'}</ColorTag>,
        },
        { key: 'account', label: '账号', children: <ColorTag>{detail.account_username || '-'}</ColorTag> },
        { key: 'client', label: '客户端', children: <ColorTag>{clientTypeLabel(detail.client_type)}</ColorTag> },
        {
          key: 'session',
          label: '会话 ID',
          children: <code className="rounded bg-muted px-1">{detail.session_id || '-'}</code>,
        },
        {
          key: 'model',
          label: '模型',
          children:
            detail.actual_model &&
            detail.actual_model !== (detail.requested_model || detail.model) ? (
              <span>
                <span className="block text-muted-foreground line-through">
                  {detail.requested_model || detail.model || '-'}
                </span>
                <span style={{ color: 'var(--blue)' }}>→ {detail.actual_model}</span>
              </span>
            ) : (
              <span style={{ color: 'var(--blue)' }}>
                {detail.requested_model || detail.model || '-'}
              </span>
            ),
        },
        {
          key: 'upstream_model',
          label: '上游返回模型',
          children: detail.upstream_returned_model ? (
            <code className="rounded bg-muted px-1" style={{ color: 'var(--blue)' }}>
              {detail.upstream_returned_model}
            </code>
          ) : (
            '-'
          ),
        },
        {
          key: 'endpoint',
          label: '客户端请求路径',
          children: <code className="rounded bg-muted px-1">{detail.endpoint || '-'}</code>,
        },
        {
          key: 'router_path',
          label: '渠道请求路径',
          children: <code className="rounded bg-muted px-1">{detail.router_request_path || '-'}</code>,
        },
        { key: 'api_key', label: 'API Key', children: detail.api_key_name || '-' },
        {
          key: 'duration',
          label: '耗时 / 首字',
          children: (
            <span className="flex flex-wrap items-center gap-1">
              <span>
                渠道 {formatSeconds(detail.duration_ms)} / TTFT{' '}
                {formatSeconds(detail.first_token_ms)}
              </span>
              <ColorTag color={(detail.route_duration_ms || 0) > 1000 ? 'warning' : 'default'}>
                选路 {formatSeconds(detail.route_duration_ms)}
              </ColorTag>
              {detail.routing_redis_degraded && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span>
                      <ColorTag color="error">Redis 降级</ColorTag>
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>
                    {`Redis 选路已降级${detail.redis_timeout_stage ? `：${detail.redis_timeout_stage}` : ''}`}
                  </TooltipContent>
                </Tooltip>
              )}
            </span>
          ),
        },
        {
          key: 'routing_timing',
          label: '选路分段',
          children: (
            <span className="flex flex-wrap items-center gap-1">
              <ColorTag>候选 {formatSeconds(detail.candidate_collect_ms)}</ColorTag>
              <ColorTag>策略 {formatSeconds(detail.strategy_select_ms)}</ColorTag>
              <ColorTag>预占 {formatSeconds(detail.account_reserve_ms)}</ColorTag>
            </span>
          ),
        },
        {
          key: 'routing_detail',
          label: '候选准备细分',
          children: (
            <span className="flex flex-wrap items-center gap-1">
              <ColorTag>组判断 {formatSeconds(detail.routing_detail?.model_group_check_ms)}</ColorTag>
              <ColorTag>策略配置 {formatSeconds(detail.routing_detail?.strategy_config_ms)}</ColorTag>
              <ColorTag>组成员 {formatSeconds(detail.routing_detail?.candidate_group_members_ms)}</ColorTag>
              <ColorTag>元数据 {formatSeconds(detail.routing_detail?.candidate_metadata_ms)}</ColorTag>
              <ColorTag>渠道过滤 {formatSeconds(detail.routing_detail?.provider_filter_ms)}</ColorTag>
              <ColorTag>模型 TPM 内存 {formatSeconds(detail.routing_detail?.candidate_tpm_check_ms)}</ColorTag>
              <ColorTag>能力检查 {formatSeconds(detail.routing_detail?.candidate_operation_check_ms)}</ColorTag>
              <ColorTag>流量因子 {formatSeconds(detail.routing_detail?.candidate_volume_factor_ms)}</ColorTag>
              <ColorTag>候选扫描 {formatSeconds(detail.routing_detail?.candidate_scan_ms)}</ColorTag>
            </span>
          ),
        },
        {
          key: 'stream',
          label: '流式',
          children: detail.stream ? (
            <ColorTag color="processing">是</ColorTag>
          ) : (
            <ColorTag>否</ColorTag>
          ),
        },
        {
          key: 'tokens',
          label: 'Token',
          children: (
            <span className="flex flex-wrap items-center gap-1">
              <ColorTag color="processing">输入 {detail.prompt_tokens || 0}</ColorTag>
              <ColorTag color="processing">输出 {detail.completion_tokens || 0}</ColorTag>
              {(detail.cached_tokens || 0) > 0 && <ColorTag>缓存读 {detail.cached_tokens}</ColorTag>}
              {(detail.cache_creation_tokens || 0) > 0 && (
                <ColorTag color="warning">缓存写入 {detail.cache_creation_tokens}</ColorTag>
              )}
            </span>
          ),
        },
        { key: 'status', label: '结果', children: statusTag(detail) },
        {
          key: 'upstream_status',
          label: '上游状态',
          children: <code className="rounded bg-muted px-1">{detail.upstream_status || '-'}</code>,
        },
      ]
    : []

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
          extra: <CopyButton text={jsonToCopyText(requestBody.messages)} />,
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
          extra: null,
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
          extra: null,
          children:
            detail.security_events && detail.security_events.length > 0 ? (
              <SecurityEventsView events={detail.security_events} />
            ) : (
              <Muted>无安全事件</Muted>
            ),
        },
      ]
    : []

  const defaultPanels =
    detail &&
    ((detail.security_events?.length ?? 0) > 0 || detail.status === 'security_blocked')
      ? ['security']
      : []

  return (
    <Dialog open onOpenChange={(o) => (!o ? onClose() : undefined)}>
      <DialogContent
        className="w-[92vw] max-w-[1400px] gap-4 overflow-y-auto sm:max-w-[1400px]"
        style={{ maxHeight: '92vh' }}
      >
        <DialogHeader>
          <DialogTitle>请求详情 #{logId}</DialogTitle>
        </DialogHeader>

        {loading && (
          <div className="flex justify-center py-10">
            <Spinner className="size-6" />
          </div>
        )}
        {error && (
          <Alert variant="destructive">
            <AlertTitle>加载详情失败</AlertTitle>
            <AlertDescription>
              <div className="flex flex-col gap-2">
                <span>{error}</span>
                <Button size="sm" variant="outline" onClick={() => setReloadKey((k) => k + 1)}>
                  重试
                </Button>
              </div>
            </AlertDescription>
          </Alert>
        )}
        {detail && (
          <>
            {detail.archived && (
              <Alert>
                <AlertTitle>该日志已归档，仅保留元数据</AlertTitle>
                <AlertDescription>
                  归档日志不再保留请求/响应体与请求头等大字段内容，下方 body 相关面板为空。
                </AlertDescription>
              </Alert>
            )}
            <InfoGrid items={baseInfoItems} />
            <Accordion type="multiple" defaultValue={defaultPanels} className="w-full">
              {panelItems.map((panel) => (
                <AccordionItem key={panel.key} value={panel.key}>
                  <div className="flex items-center justify-between gap-2">
                    <AccordionTrigger className="flex-1 py-2.5">{panel.label}</AccordionTrigger>
                    {panel.extra ? <div className="shrink-0">{panel.extra}</div> : null}
                  </div>
                  <AccordionContent>
                    <div className="max-h-[400px] overflow-y-auto">{panel.children}</div>
                  </AccordionContent>
                </AccordionItem>
              ))}
            </Accordion>
          </>
        )}
      </DialogContent>
    </Dialog>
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
  const [data, setData] = useState<{ total: number; rows: RequestLog[] } | null>(null)
  const [detailId, setDetailId] = useState<number | null>(null)
  const [editingProvider, setEditingProvider] = useState<ProviderLite | null>(null)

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

  const providerNameMap = useMemo(() => {
    const map = new Map<string, string>()
    providers.forEach((p) => {
      const label = (p.remark && p.remark.trim()) || (p as { name?: string }).name || p.id
      if (p.id) map.set(p.id, label)
    })
    return map
  }, [providers])

  const allModels = useMemo(() => {
    const modelSet = new Set<string>()
    providers.forEach((provider) => {
      ;(provider.models || []).forEach((model) => modelSet.add(model))
    })
    return Array.from(modelSet).sort()
  }, [providers])

  const buildQuery = useCallback(
    (targetPage: number, targetPageSize: number): RequestLogQuery => {
      const query: RequestLogQuery = {
        limit: targetPageSize,
        offset: (targetPage - 1) * targetPageSize,
        start_time: appliedFilters.start_time,
        end_time: appliedFilters.end_time,
      }
      if (appliedFilters.provider_name) query.provider_name = appliedFilters.provider_name
      if (appliedFilters.model) query.model = appliedFilters.model
      if (appliedFilters.client_type) query.client_type = appliedFilters.client_type
      if (appliedFilters.session_id) query.session_id = appliedFilters.session_id
      if (appliedFilters.api_key_name) query.api_key_name = appliedFilters.api_key_name
      if (appliedFilters.source && appliedFilters.source !== 'live')
        query.source = appliedFilters.source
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
        const result = await getRequestLogs(buildQuery(targetPage, targetPageSize))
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

  const handleQuery = () => {
    const start = fromDayjs(range[0])
    const end = fromDayjs(range[1])
    if (start === null || end === null || start > end) {
      toast.warning('请选择有效时间范围')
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
  const totalPages = Math.max(1, Math.ceil(total / pageSize))

  return (
    <AdminPage title="请求日志" description="查看所有 API 请求的详细记录和状态" contentStyle={{ gap: 16 }}>
      {/* 筛选栏 */}
      <Card size="sm" className="shrink-0 p-4 shadow-none">
        <div className="flex flex-wrap items-end gap-3">
          <FilterField label="时间范围">
            <div className="flex flex-wrap items-center gap-2">
              <Input
                type="datetime-local"
                className="h-9 w-[190px]"
                value={toDateTimeLocal(range[0])}
                onChange={(e) => {
                  const d = dayjs(e.target.value)
                  if (d.isValid()) setRange([d, range[1]])
                }}
              />
              <span className="text-muted-foreground">~</span>
              <Input
                type="datetime-local"
                className="h-9 w-[190px]"
                value={toDateTimeLocal(range[1])}
                onChange={(e) => {
                  const d = dayjs(e.target.value)
                  if (d.isValid()) setRange([range[0], d])
                }}
              />
              <div className="flex items-center gap-1">
                {RANGE_PRESETS.map((preset) => (
                  <Button
                    key={preset.label}
                    size="sm"
                    variant="outline"
                    onClick={() => setRange(preset.value())}
                  >
                    {preset.label}
                  </Button>
                ))}
              </div>
            </div>
          </FilterField>

          <FilterField label="渠道">
            <SearchSelect
              value={providerFilter}
              onChange={setProviderFilter}
              placeholder="输入或选择渠道"
              width={160}
              options={providers.map((p) => ({
                label: p.remark || p.name || p.id,
                value: p.id,
              }))}
            />
          </FilterField>

          <FilterField label="模型">
            <SearchSelect
              value={modelFilter}
              onChange={setModelFilter}
              placeholder="输入或选择模型"
              width={180}
              options={allModels.map((m) => ({ label: m, value: m }))}
            />
          </FilterField>

          <FilterField label="客户端">
            <SearchSelect
              value={clientTypeFilter}
              onChange={setClientTypeFilter}
              placeholder="全部"
              width={130}
              options={CLIENT_TYPE_OPTIONS.map((c) => ({ label: c, value: c }))}
            />
          </FilterField>

          <FilterField label="API Key">
            <SearchSelect
              value={apiKeyFilter}
              onChange={setApiKeyFilter}
              placeholder="输入或选择 Key"
              width={150}
              options={apiKeys.map((k) => ({ label: k.name, value: k.name }))}
            />
          </FilterField>

          <FilterField label="会话 ID">
            <Input
              placeholder="模糊匹配"
              className="h-9 w-[180px]"
              value={sessionIdFilter}
              onChange={(e) => setSessionIdFilter(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') handleQuery()
              }}
            />
          </FilterField>

          <FilterField label="状态">
            <Select
              value={statusFilter || ALL}
              onValueChange={(v) => setStatusFilter(v === ALL ? '' : v)}
            >
              <SelectTrigger className="h-9 w-[120px]">
                <SelectValue placeholder="全部" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL}>全部</SelectItem>
                {STATUS_OPTIONS.map((opt) => (
                  <SelectItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FilterField>

          <FilterField label="数据源">
            <Select
              value={sourceFilter}
              onValueChange={(v) => setSourceFilter(v as 'live' | 'archive' | 'all')}
            >
              <SelectTrigger className="h-9 w-[120px]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="live">实时日志</SelectItem>
                <SelectItem value="archive">归档日志</SelectItem>
                <SelectItem value="all">全部</SelectItem>
              </SelectContent>
            </Select>
          </FilterField>

          <Button onClick={handleQuery} disabled={loading}>
            {loading ? <Spinner className="size-4" /> : <Search className="size-4" />}
            查询
          </Button>

          <Button variant="outline" onClick={handleReset} disabled={loading}>
            <Eraser className="size-4" />
            重置
          </Button>
        </div>
      </Card>

      {/* 错误提示 */}
      {error && (
        <Alert variant="destructive">
          <AlertTitle>加载失败</AlertTitle>
          <AlertDescription>
            <div className="flex flex-col gap-2">
              <span>{error}</span>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void fetchData(page, pageSize)}
              >
                <RefreshCw className="size-4" />
                重试
              </Button>
            </div>
          </AlertDescription>
        </Alert>
      )}

      {/* 数据表格 */}
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <div className="min-h-0 flex-1 overflow-auto rounded-md border">
          <Table>
            <TableHeader className="sticky top-0 z-10 bg-background">
              <TableRow>
                <TableHead className="w-[76px] text-center">ID</TableHead>
                <TableHead className="w-[138px] text-center">时间</TableHead>
                <TableHead className="w-[110px] text-center">客户端 / 会话ID</TableHead>
                <TableHead className="w-[122px] text-center">渠道 / 账号</TableHead>
                <TableHead className="w-[92px] text-center">API Key</TableHead>
                <TableHead className="w-[180px] text-center">模型</TableHead>
                <TableHead className="w-[105px] text-center">用时 / 首字</TableHead>
                <TableHead className="w-[135px] text-center">输入 / 输出</TableHead>
                <TableHead className="w-[100px] text-center">尝试</TableHead>
                <TableHead className="w-[82px] text-center">结果</TableHead>
                <TableHead className="w-[140px] text-center">异常内容</TableHead>
                <TableHead className="w-[70px] text-center">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={12} className="h-24 text-center text-muted-foreground">
                    {loading ? '加载中...' : '暂无日志'}
                  </TableCell>
                </TableRow>
              ) : (
                rows.map((record) => {
                  const providerId = record.provider_name || ''
                  const providerDisplay = providerNameMap.get(providerId) || providerId || '-'
                  const requestedModel = record.requested_model || record.model || '-'
                  const actualModel = record.actual_model || record.model || ''
                  const hasDiff = !!actualModel && actualModel !== requestedModel
                  const ttft =
                    record.stream && record.success && record.first_token_ms != null
                      ? formatSeconds(record.first_token_ms)
                      : '-'
                  const totalTokens =
                    (record.prompt_tokens || 0) +
                    (record.completion_tokens || 0) +
                    (record.cached_tokens || 0) +
                    (record.cache_creation_tokens || 0)
                  const errorText = formatLogError(record.error_preview)
                  const displayErrorText =
                    errorText.length > 30 ? `${errorText.slice(0, 30)}...` : errorText
                  const attemptNo = record.attempt_no ?? 1

                  return (
                    <TableRow key={record.id}>
                      <TableCell className="text-center">
                        <code className="text-muted-foreground">{record.id}</code>
                      </TableCell>
                      <TableCell className="text-center text-[13px]">
                        {new Date(record.time * 1000).toLocaleString()}
                      </TableCell>
                      <TableCell className="text-center">
                        <div className="flex flex-col items-center gap-0.5">
                          <ColorTag>{clientTypeLabel(record.client_type)}</ColorTag>
                          {record.session_id && (
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <code className="block max-w-[90px] truncate text-[11px] text-muted-foreground">
                                  {record.session_id}
                                </code>
                              </TooltipTrigger>
                              <TooltipContent>{record.session_id}</TooltipContent>
                            </Tooltip>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-center">
                        <div
                          className="flex cursor-pointer flex-col items-center gap-0.5"
                          onClick={() => {
                            const p = providers.find((it) => it.id === record.provider_name)
                            if (p) setEditingProvider(p)
                          }}
                        >
                          <span
                            className="font-bold underline"
                            style={{ color: 'var(--blue)' }}
                          >
                            {providerDisplay}
                          </span>
                          <Muted className="text-[13px]">{record.account_username || '-'}</Muted>
                        </div>
                      </TableCell>
                      <TableCell className="text-center text-[13px]">
                        {record.api_key_name || '-'}
                      </TableCell>
                      <TableCell className="text-center">
                        <div className="flex flex-col items-center gap-0.5">
                          <code
                            className={cn('break-words', hasDiff && 'text-muted-foreground line-through opacity-70')}
                            style={hasDiff ? undefined : { color: 'var(--blue)' }}
                          >
                            {requestedModel}
                          </code>
                          {hasDiff && (
                            <code className="break-words font-bold" style={{ color: 'var(--blue)' }}>
                              {actualModel}
                            </code>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-center">
                        <div className="flex flex-col items-center gap-0.5">
                          <div>
                            <span className="font-bold">{formatSeconds(record.duration_ms)}</span>
                            <Muted className="ml-1">/ {ttft}</Muted>
                            {record.stream && <ColorTag color="processing" className="ml-1">流</ColorTag>}
                          </div>
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <span>
                                <ColorTag color={(record.route_duration_ms || 0) > 1000 ? 'warning' : 'default'}>
                                  选路 {formatSeconds(record.route_duration_ms)}
                                </ColorTag>
                              </span>
                            </TooltipTrigger>
                            <TooltipContent>
                              {`候选 ${formatSeconds(record.candidate_collect_ms)} / 策略 ${formatSeconds(record.strategy_select_ms)} / 预占 ${formatSeconds(record.account_reserve_ms)}`}
                            </TooltipContent>
                          </Tooltip>
                          {record.routing_redis_degraded && <ColorTag color="error">Redis 降级</ColorTag>}
                        </div>
                      </TableCell>
                      <TableCell className="text-center">
                        {!totalTokens ? (
                          <Muted>-</Muted>
                        ) : (
                          <div className="flex flex-col items-center gap-0.5">
                            <div className="flex flex-wrap items-center justify-center gap-1">
                              <ColorTag color="processing">入 {record.prompt_tokens || 0}</ColorTag>
                              <ColorTag color="processing">出 {record.completion_tokens || 0}</ColorTag>
                            </div>
                            <div className="flex flex-wrap items-center justify-center gap-1">
                              {(record.cached_tokens || 0) > 0 && <ColorTag>缓存读 {record.cached_tokens}</ColorTag>}
                              {(record.cache_creation_tokens || 0) > 0 && (
                                <ColorTag color="warning">写 {record.cache_creation_tokens}</ColorTag>
                              )}
                            </div>
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="text-center">
                        <div className="flex flex-col items-center gap-0.5">
                          <ColorTag color={attemptNo > 1 ? 'warning' : 'default'}>第 {attemptNo} 次</ColorTag>
                          {record.payload_truncated && (
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <span>
                                  <ColorTag color="orange">正文省略</ColorTag>
                                </span>
                              </TooltipTrigger>
                              <TooltipContent>写入队列压力下正文被剥离，仅保留元数据</TooltipContent>
                            </Tooltip>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-center">{statusTag(record)}</TableCell>
                      <TableCell className="text-center">
                        {!errorText ? (
                          <Muted>-</Muted>
                        ) : (
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <span
                                className={cn(
                                  'block break-words text-[13px]',
                                  record.status === 'security_blocked'
                                    ? 'text-yellow-600 dark:text-yellow-500'
                                    : 'text-red-600 dark:text-red-400',
                                )}
                                style={{
                                  display: '-webkit-box',
                                  WebkitLineClamp: 2,
                                  WebkitBoxOrient: 'vertical',
                                  overflow: 'hidden',
                                  maxHeight: 42,
                                }}
                              >
                                {displayErrorText}
                              </span>
                            </TooltipTrigger>
                            <TooltipContent className="max-w-[400px] break-words">{errorText}</TooltipContent>
                          </Tooltip>
                        )}
                      </TableCell>
                      <TableCell className="text-center">
                        <Button size="sm" variant="outline" onClick={() => setDetailId(record.id)}>
                          详情
                        </Button>
                      </TableCell>
                    </TableRow>
                  )
                })
              )}
            </TableBody>
          </Table>
        </div>

        {/* 分页 */}
        <div className="flex shrink-0 items-center justify-end gap-3 pt-3">
          <Muted className="text-[13px]">共 {total} 条</Muted>
          <Select
            value={String(pageSize)}
            onValueChange={(v) => {
              setPageSize(Number(v))
              setPage(1)
            }}
          >
            <SelectTrigger className="h-8 w-[110px]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PAGE_SIZE_OPTIONS.map((size) => (
                <SelectItem key={size} value={String(size)}>
                  {size} 条/页
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <div className="flex items-center gap-1">
            <Button
              size="sm"
              variant="outline"
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
            >
              上一页
            </Button>
            <span className="px-2 text-[13px]">
              {page} / {totalPages}
            </span>
            <Button
              size="sm"
              variant="outline"
              disabled={page >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
            >
              下一页
            </Button>
          </div>
        </div>
      </div>

      {/* 详情弹窗 */}
      {detailId !== null && (
        <DetailModal logId={detailId} onClose={() => setDetailId(null)} onNavigate={setDetailId} />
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

export default RequestLogs
