import { type KeyboardEvent, type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Slider,
  Space,
  Switch,
  Typography,
} from 'antd'
import {
  ClearOutlined,
  HistoryOutlined,
  MessageOutlined,
  PictureOutlined,
  SendOutlined,
  SettingOutlined,
  SoundOutlined,
  VideoCameraOutlined,
} from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
import { getProviders } from '../../api/providers'
import { getApiKeys } from '../../api/apiKeys'
import { getModelMetadata } from '../../api/modelMetadata'
import { getToken } from '../../api/client'
import type { ApiKey } from '../../types/admin'
import {
  appendChatMessage,
  createChatConversation,
  deleteChatConversation,
  getChatConversation,
  listChatConversations,
  updateChatConversation,
  type ChatConversation,
  type ChatMediaItem,
  type ChatMode,
  type ChatSettings,
} from '../../api/chat'

// ── 类型 ──────────────────────────────────────────────────────────────────

type MessageRole = 'user' | 'assistant' | 'system'
type MessageStatus = 'pending' | 'streaming' | 'done' | 'error'
type TestMode = ChatMode

interface TokenUsage {
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
}

interface MediaItem {
  type: 'image' | 'video' | 'audio'
  url?: string
  b64?: string
  mimeType?: string
}

interface ChatMessage {
  id: string
  role: MessageRole
  content: string
  status: MessageStatus
  usage?: TokenUsage
  error?: string
  media?: MediaItem[]
}

interface RequestMessage {
  role: MessageRole
  content: string
}

interface ChatCompletionChunk {
  choices?: Array<{ delta?: { content?: string } }>
  usage?: TokenUsage
  error?: { message?: string }
}

interface ChatCompletionResponse {
  choices?: Array<{ message?: { content?: string } }>
  usage?: TokenUsage
  error?: { message?: string }
}

// ── 常量 ──────────────────────────────────────────────────────────────────

const MODE_OPTIONS: { value: TestMode; label: string; icon: ReactNode }[] = [
  { value: 'chat', label: '对话', icon: <MessageOutlined /> },
  { value: 'image', label: '图片', icon: <PictureOutlined /> },
  { value: 'video', label: '视频', icon: <VideoCameraOutlined /> },
  { value: 'tts', label: '语音', icon: <SoundOutlined /> },
]

const IMAGE_SIZES = ['1024x1024', '1024x1536', '1536x1024', '1792x1024', '1024x1792', '512x512', '256x256']
const VIDEO_SIZES = ['1280x720', '1920x1080', '720x1280', '1080x1920', '1024x1024']
const TTS_VOICES = ['alloy', 'echo', 'fable', 'onyx', 'nova', 'shimmer', 'ash', 'ballad', 'coral', 'sage', 'verse']
const TTS_FORMATS = ['mp3', 'opus', 'aac', 'flac', 'wav', 'pcm']
const MODALITY_MAP: Record<TestMode, string> = { chat: 'text', image: 'image', video: 'video', tts: 'audio' }

const DEFAULT_SETTINGS: ChatSettings = {
  mode: 'chat',
  model: '',
  apiKey: '',
  temperature: 0.7,
  maxTokens: 4096,
  stream: true,
  systemPrompt: '',
  imageSize: '1024x1024',
  imageN: 1,
  videoSize: '1280x720',
  videoSeconds: 8,
  ttsVoice: 'alloy',
  ttsFormat: 'mp3',
  ttsSpeed: 1.0,
}

// ── 工具函数 ──────────────────────────────────────────────────────────────

const makeId = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`

const maskApiKey = (key: string) => {
  if (key.length <= 10) return key
  return `${key.slice(0, 6)}…${key.slice(-4)}`
}

const formatTime = (value?: string) => {
  if (!value) return ''
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return ''
  const now = new Date()
  const sameDay = d.toDateString() === now.toDateString()
  return sameDay
    ? d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
    : d.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
}

const renderMarkdownLite = (content: string): ReactNode[] => {
  const parts = content.split(/```([\s\S]*?)```/g)
  return parts.map((part, index) => {
    if (index % 2 === 1) {
      const firstLineBreak = part.indexOf('\n')
      const hasLanguage = firstLineBreak > 0 && !part.slice(0, firstLineBreak).includes(' ')
      const code = hasLanguage ? part.slice(firstLineBreak + 1) : part
      const language = hasLanguage ? part.slice(0, firstLineBreak).trim() : ''
      return (
        <pre className="tm-codeBlock" key={`${index}-${part.slice(0, 8)}`}>
          {language && <span className="tm-codeLang">{language}</span>}
          <code>{code}</code>
        </pre>
      )
    }
    return (
      <span className="tm-contentText" key={`${index}-${part.slice(0, 8)}`}>
        {part}
      </span>
    )
  })
}

const toPersistableMedia = (items?: MediaItem[] | null): ChatMediaItem[] | null => {
  if (!items || items.length === 0) return null
  // blob: URL 是会话内临时对象，落库无意义；只存可回放的 url/b64
  const keep = items
    .map((item) => ({
      type: item.type,
      url: item.url && !item.url.startsWith('blob:') ? item.url : undefined,
      b64: item.b64,
      mimeType: item.mimeType,
    }))
    .filter((item) => item.url || item.b64)
  return keep.length > 0 ? keep : null
}

// ── 子组件 ────────────────────────────────────────────────────────────────

function StatusDot({ status }: { status: MessageStatus }) {
  return <span className={`tm-statusDot tm-status-${status}`} aria-label={status} />
}

const statusLabel: Record<MessageStatus, string> = {
  pending: '等待响应',
  streaming: '生成中',
  done: '完成',
  error: '出错',
}

function MediaGallery({ items }: { items: MediaItem[] }) {
  return (
    <div className="tm-mediaGallery">
      {items.map((item, i) => {
        if (item.type === 'image') {
          const src = item.url || (item.b64 ? `data:${item.mimeType || 'image/png'};base64,${item.b64}` : '')
          return src ? (
            <a key={i} href={item.url || src} target="_blank" rel="noopener noreferrer" className="tm-mediaLink">
              <img src={src} alt={`生成图片 ${i + 1}`} className="tm-mediaImage" />
            </a>
          ) : null
        }
        if (item.type === 'video') {
          return item.url ? (
            <video key={i} controls className="tm-mediaVideo">
              <source src={item.url} />
            </video>
          ) : null
        }
        if (item.type === 'audio') {
          const src = item.url || (item.b64 ? `data:${item.mimeType || 'audio/mpeg'};base64,${item.b64}` : '')
          return src ? (
            <audio key={i} controls className="tm-mediaAudio" style={{ width: '100%' }}>
              <source src={src} />
            </audio>
          ) : null
        }
        return null
      })}
    </div>
  )
}

function MessageBubble({ message }: { message: ChatMessage }) {
  const roleLabel: Record<MessageRole, string> = { user: '用户', assistant: '助手', system: '系统' }
  const showStatusText = message.status === 'pending' || message.status === 'streaming' || message.status === 'error'
  const hasMedia = message.media && message.media.length > 0

  return (
    <div className={`tm-messageRow tm-messageRow-${message.role}`}>
      <article className={`tm-messageBubble tm-message-${message.role}`}>
        <div className="tm-messageMeta">
          <span className="tm-roleLabel">{roleLabel[message.role]}</span>
          <StatusDot status={message.status} />
          {showStatusText && (
            <span className={`tm-statusText tm-statusText-${message.status}`}>
              {statusLabel[message.status]}
            </span>
          )}
        </div>
        {hasMedia && <MediaGallery items={message.media!} />}
        <div className="tm-messageContent">
          {message.content ? (
            renderMarkdownLite(message.content)
          ) : message.status === 'pending' ? (
            <span className="tm-waiting">
              <span className="tm-waitingDots">
                <span className="tm-waitingDot" />
                <span className="tm-waitingDot" />
                <span className="tm-waitingDot" />
              </span>
              <span className="tm-muted">等待响应</span>
            </span>
          ) : hasMedia ? null : (
            <span className="tm-muted">（无内容）</span>
          )}
        </div>
        {message.error && (
          <div className="tm-errorText">
            <span className="tm-errorLabel">错误</span>
            <span className="tm-errorBody">{message.error}</span>
          </div>
        )}
        {message.role === 'assistant' && message.usage && (
          <div className="tm-usageText">
            <span className="tm-usagePill">输入 {message.usage.prompt_tokens}</span>
            <span className="tm-usagePill">输出 {message.usage.completion_tokens}</span>
            <span className="tm-usagePill tm-usageTotal">总计 {message.usage.total_tokens}</span>
          </div>
        )}
      </article>
    </div>
  )
}

function ConversationItem({
  conv, isActive, onSelect, onDelete,
}: {
  conv: ChatConversation
  isActive: boolean
  onSelect: () => void
  onDelete: () => void
}) {
  return (
    <div className={`tm-convItem ${isActive ? 'tm-convItemActive' : ''}`} onClick={onSelect}>
      <div className="tm-convTitle">{conv.title || '新对话'}</div>
      <div className="tm-convTime">{formatTime(conv.updated_at)}</div>
      <button
        className="tm-convDelete"
        title="删除对话"
        onClick={(e) => { e.stopPropagation(); onDelete() }}
      >×</button>
    </div>
  )
}

interface ChatSettingsModalProps {
  open: boolean
  onClose: () => void
  loadError: string | null
  mode: TestMode
  setMode: (value: TestMode) => void
  modelSearch: string
  setModelSearch: (value: string) => void
  filteredModels: string[]
  modelOptions: Array<{ label: string; value: string }>
  listLoading: boolean
  model: string
  setModel: (value: string) => void
  apiKey: string
  apiKeyOptions: Array<{ label: string; value: string; disabled?: boolean }>
  setApiKey: (value: string) => void
  temperature: number
  setTemperature: (value: number) => void
  maxTokens: number
  setMaxTokens: (value: number) => void
  stream: boolean
  setStream: (value: boolean) => void
  systemPrompt: string
  setSystemPrompt: (value: string) => void
  imageSize: string
  setImageSize: (value: string) => void
  imageN: number
  setImageN: (value: number) => void
  videoSize: string
  setVideoSize: (value: string) => void
  videoSeconds: number
  setVideoSeconds: (value: number) => void
  ttsVoice: string
  setTtsVoice: (value: string) => void
  ttsFormat: string
  setTtsFormat: (value: string) => void
  ttsSpeed: number
  setTtsSpeed: (value: number) => void
  onNewConversation: () => void
}

function ChatSettingsModal(props: ChatSettingsModalProps) {
  const {
    open, onClose, loadError, mode, setMode, modelSearch, setModelSearch,
    filteredModels, modelOptions, listLoading, model, setModel,
    apiKey, apiKeyOptions, setApiKey,
    temperature, setTemperature, maxTokens, setMaxTokens, stream, setStream, systemPrompt, setSystemPrompt,
    imageSize, setImageSize, imageN, setImageN,
    videoSize, setVideoSize, videoSeconds, setVideoSeconds,
    ttsVoice, setTtsVoice, ttsFormat, setTtsFormat, ttsSpeed, setTtsSpeed,
    onNewConversation,
  } = props

  return (
    <Modal
      title="聊天设置"
      open={open}
      onCancel={onClose}
      footer={null}
      width={560}
      destroyOnClose={false}
      className="tm-settingsModal"
    >
      <div className="tm-settingsPanel tm-settingsPanelModal">
        {loadError && <Alert type="error" showIcon message={loadError} style={{ marginBottom: 8 }} />}

        <Segmented
          block
          value={mode}
          onChange={(v) => setMode(v as TestMode)}
          options={MODE_OPTIONS.map((o) => ({
            label: <Space size={2}><span style={{ display: 'inline-flex' }}>{o.icon}</span>{o.label}</Space>,
            value: o.value,
          }))}
        />

        <div className="tm-field">
          <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>模型搜索</Typography.Text>
          <Input
            value={modelSearch}
            onChange={(e) => setModelSearch(e.target.value)}
            placeholder="输入模型名过滤..."
            allowClear
          />
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            {listLoading
              ? '加载中…'
              : `${MODE_OPTIONS.find((o) => o.value === mode)?.label}模式可用 ${filteredModels.length} 个模型`}
          </Typography.Text>
        </div>

        <div className="tm-field">
          <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>模型</Typography.Text>
          <Select
            showSearch
            value={model || undefined}
            options={modelOptions}
            loading={listLoading}
            disabled={listLoading || filteredModels.length === 0}
            placeholder={listLoading ? '加载中...' : filteredModels.length === 0 ? '暂无可用模型' : '选择模型'}
            onChange={(v: string) => setModel(v)}
            style={{ width: '100%' }}
          />
        </div>

        <div className="tm-field">
          <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>API Key</Typography.Text>
          <Select
            value={apiKey}
            options={apiKeyOptions}
            onChange={(v: string) => setApiKey(v)}
            style={{ width: '100%' }}
          />
        </div>

        {mode === 'chat' && (
          <>
            <div className="tm-fieldGrid">
              <div className="tm-field">
                <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>Temperature</Typography.Text>
                <InputNumber min={0} max={2} step={0.1} value={temperature} onChange={(v) => setTemperature(Number(v ?? 0))} style={{ width: '100%' }} />
              </div>
              <div className="tm-field">
                <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>Max Tokens</Typography.Text>
                <InputNumber min={1} step={1} value={maxTokens} onChange={(v) => setMaxTokens(Number(v ?? 1))} style={{ width: '100%' }} />
              </div>
            </div>
            <div className="tm-toggle">
              <Switch checked={stream} onChange={setStream} />
              <span className="tm-toggleText">
                <span className="tm-toggleLabel">流式输出</span>
                <small className="tm-fieldHint">SSE 实时返回 vs 一次性 JSON</small>
              </span>
            </div>
            <details className="tm-systemBox">
              <summary>系统提示词（可选）</summary>
              <Input.TextArea
                className="tm-systemTextarea"
                value={systemPrompt}
                onChange={(e) => setSystemPrompt(e.target.value)}
                placeholder="例如：你是一个严谨、简洁的助手。"
                rows={4}
                autoSize={{ minRows: 4 }}
              />
            </details>
          </>
        )}

        {mode === 'image' && (
          <div className="tm-fieldGrid">
            <div className="tm-field">
              <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>尺寸</Typography.Text>
              <Select value={imageSize} onChange={setImageSize} options={IMAGE_SIZES.map((s) => ({ label: s, value: s }))} style={{ width: '100%' }} />
            </div>
            <div className="tm-field">
              <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>数量</Typography.Text>
              <InputNumber min={1} max={10} value={imageN} onChange={(v) => setImageN(Number(v ?? 1))} style={{ width: '100%' }} />
            </div>
          </div>
        )}

        {mode === 'video' && (
          <div className="tm-fieldGrid">
            <div className="tm-field">
              <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>尺寸</Typography.Text>
              <Select value={videoSize} onChange={setVideoSize} options={VIDEO_SIZES.map((s) => ({ label: s, value: s }))} style={{ width: '100%' }} />
            </div>
            <div className="tm-field">
              <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>时长（秒）</Typography.Text>
              <InputNumber min={1} max={60} value={videoSeconds} onChange={(v) => setVideoSeconds(Number(v ?? 1))} style={{ width: '100%' }} />
            </div>
          </div>
        )}

        {mode === 'tts' && (
          <>
            <div className="tm-fieldGrid">
              <div className="tm-field">
                <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>声音</Typography.Text>
                <Select value={ttsVoice} onChange={setTtsVoice} options={TTS_VOICES.map((v) => ({ label: v, value: v }))} style={{ width: '100%' }} />
              </div>
              <div className="tm-field">
                <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>格式</Typography.Text>
                <Select value={ttsFormat} onChange={setTtsFormat} options={TTS_FORMATS.map((f) => ({ label: f, value: f }))} style={{ width: '100%' }} />
              </div>
            </div>
            <div className="tm-field">
              <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>语速: {ttsSpeed.toFixed(1)}x</Typography.Text>
              <Slider min={0.25} max={4.0} step={0.25} value={ttsSpeed} onChange={(v) => setTtsSpeed(Number(v))} />
            </div>
          </>
        )}

        <Button icon={<ClearOutlined />} block onClick={onNewConversation}>
          新建对话
        </Button>
      </div>
    </Modal>
  )
}

// ── 主组件 ────────────────────────────────────────────────────────────────

export function TestModel() {
  // 数据
  const [allModels, setAllModels] = useState<string[]>([])
  const [modelMetadata, setModelMetadata] = useState<Map<string, string[]>>(new Map())
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])
  const [listLoading, setListLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  // 模式与参数
  const [mode, setMode] = useState<TestMode>('chat')
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [modelSearch, setModelSearch] = useState('')
  const [temperature, setTemperature] = useState(0.7)
  const [maxTokens, setMaxTokens] = useState(4096)
  const [stream, setStream] = useState(true)
  const [systemPrompt, setSystemPrompt] = useState('')
  const [imageSize, setImageSize] = useState('1024x1024')
  const [imageN, setImageN] = useState(1)
  const [videoSize, setVideoSize] = useState('1280x720')
  const [videoSeconds, setVideoSeconds] = useState(8)
  const [ttsVoice, setTtsVoice] = useState('alloy')
  const [ttsFormat, setTtsFormat] = useState('mp3')
  const [ttsSpeed, setTtsSpeed] = useState(1.0)

  // 对话历史
  const [conversations, setConversations] = useState<ChatConversation[]>([])
  const [activeConvId, setActiveConvId] = useState<string | null>(null)
  const [isDraft, setIsDraft] = useState(true)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [loading, setLoading] = useState(false)

  const abortRef = useRef<AbortController | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)
  const messagesRef = useRef<ChatMessage[]>([])
  const settingsSaveTimerRef = useRef<number | null>(null)
  const settingsRef = useRef<ChatSettings>({ ...DEFAULT_SETTINGS })

  const setLiveMessages = (updater: ChatMessage[] | ((cur: ChatMessage[]) => ChatMessage[])) => {
    const next = typeof updater === 'function'
      ? (updater as (cur: ChatMessage[]) => ChatMessage[])(messagesRef.current)
      : updater
    messagesRef.current = next
    setMessages(next)
  }

  const settingsSnapshot = (): ChatSettings => ({ ...settingsRef.current })

  const applySettings = (next: ChatSettings) => {
    settingsRef.current = next
    setMode(next.mode || 'chat')
    setModel(next.model || '')
    setApiKey(next.apiKey || '')
    setTemperature(Number(next.temperature ?? 0.7))
    setMaxTokens(Number(next.maxTokens ?? 4096))
    setStream(Boolean(next.stream ?? true))
    setSystemPrompt(next.systemPrompt || '')
    setImageSize(next.imageSize || '1024x1024')
    setImageN(Number(next.imageN ?? 1))
    setVideoSize(next.videoSize || '1280x720')
    setVideoSeconds(Number(next.videoSeconds ?? 8))
    setTtsVoice(next.ttsVoice || 'alloy')
    setTtsFormat(next.ttsFormat || 'mp3')
    setTtsSpeed(Number(next.ttsSpeed ?? 1.0))
  }

  const persistSettings = (next: ChatSettings) => {
    if (!activeConvId || isDraft) return
    if (settingsSaveTimerRef.current) window.clearTimeout(settingsSaveTimerRef.current)
    settingsSaveTimerRef.current = window.setTimeout(() => {
      void updateChatConversation(activeConvId, {
        model: next.model,
        system_prompt: next.systemPrompt,
        chat_settings: next,
      }).then((conv) => {
        setConversations((prev) => prev.map((c) => (c.id === conv.id ? conv : c)))
      }).catch(() => {})
    }, 350)
  }

  const updateSettings = (patch: Partial<ChatSettings>) => {
    const next = { ...settingsRef.current, ...patch }
    applySettings(next)
    persistSettings(next)
  }

  // 按 modality 过滤模型
  const filteredModels = useMemo(() => {
    const requiredModality = MODALITY_MAP[mode]
    let models = allModels
    if (modelMetadata.size > 0) {
      models = allModels.filter((m) => {
        const modalities = modelMetadata.get(m)
        if (!modalities) return mode === 'chat'
        return modalities.includes(requiredModality)
      })
    }
    const query = modelSearch.trim().toLowerCase()
    if (query) models = models.filter((item) => item.toLowerCase().includes(query))
    return models
  }, [allModels, modelMetadata, mode, modelSearch])

  const modelOptions = useMemo(
    () => filteredModels.map((m) => ({ label: m, value: m })),
    [filteredModels],
  )

  const apiKeyOptions = useMemo(
    () => [
      { label: '不指定', value: '' },
      ...apiKeys.map((k) => ({
        label: `${k.name || `Key #${k.id}`} · ${maskApiKey(k.key)}${k.disabled ? '（停用）' : ''}`,
        value: k.key,
        disabled: k.disabled,
      })),
    ],
    [apiKeys],
  )

  // 汇总当前对话的 Token 使用量（口径：total=输入+输出）
  const usageTotals = useMemo(() => {
    return messages.reduce(
      (acc, m) => {
        if (m.usage) {
          acc.prompt += m.usage.prompt_tokens || 0
          acc.completion += m.usage.completion_tokens || 0
          acc.total += m.usage.total_tokens || 0
        }
        return acc
      },
      { prompt: 0, completion: 0, total: 0 },
    )
  }, [messages])

  const loadConversations = async () => {
    try {
      const list = await listChatConversations()
      setConversations(Array.isArray(list) ? list : [])
    } catch {
      setConversations([])
    }
  }

  // 加载模型、元数据、API Keys
  useEffect(() => {
    let cancelled = false
    setListLoading(true)

    Promise.all([getProviders(), getApiKeys(), getModelMetadata()])
      .then(([providers, keyConfig, metadata]) => {
        if (cancelled) return
        const allModelNames = providers.flatMap((p) => p.models ?? [])
        const uniqueModels = Array.from(new Set(allModelNames)).sort((a, b) => a.localeCompare(b))
        setAllModels(uniqueModels)

        const metaMap = new Map<string, string[]>()
        for (const entry of metadata.models ?? []) {
          const id = entry.model_id || entry.id || entry.name
          if (id && entry.output_modalities) {
            metaMap.set(String(id), entry.output_modalities)
          }
        }
        setModelMetadata(metaMap)

        const resolvedKeys: ApiKey[] = Array.isArray(keyConfig)
          ? keyConfig
          : (keyConfig as { keys?: ApiKey[] })?.keys ?? []
        setApiKeys(resolvedKeys)
        setModel((current) => current || uniqueModels[0] || '')
        setLoadError(null)
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setLoadError(err instanceof Error ? err.message : '加载数据失败')
      })
      .finally(() => {
        if (!cancelled) setListLoading(false)
      })

    return () => { cancelled = true }
  }, [])

  useEffect(() => { void loadConversations() }, [])

  useEffect(() => {
    settingsRef.current = {
      mode, model, apiKey, temperature, maxTokens, stream, systemPrompt,
      imageSize, imageN, videoSize, videoSeconds, ttsVoice, ttsFormat, ttsSpeed,
    }
  }, [mode, model, apiKey, temperature, maxTokens, stream, systemPrompt, imageSize, imageN, videoSize, videoSeconds, ttsVoice, ttsFormat, ttsSpeed])

  useEffect(() => {
    if (filteredModels.length > 0 && !filteredModels.includes(model)) {
      setModel(filteredModels[0])
    }
  }, [filteredModels, model])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages])

  useEffect(() => {
    return () => {
      abortRef.current?.abort()
      if (settingsSaveTimerRef.current) window.clearTimeout(settingsSaveTimerRef.current)
    }
  }, [])

  const updateMessage = (id: string, updater: (m: ChatMessage) => ChatMessage) => {
    setLiveMessages((cur) => cur.map((m) => (m.id === id ? updater(m) : m)))
  }

  const restoreSettings = (settings?: ChatSettings | null) => {
    if (!settings) return
    applySettings({
      ...DEFAULT_SETTINGS,
      ...settings,
      mode: settings.mode || 'chat',
      model: settings.model || '',
      apiKey: settings.apiKey || '',
      temperature: Number(settings.temperature ?? 0.7),
      maxTokens: Number(settings.maxTokens ?? 4096),
      stream: Boolean(settings.stream ?? true),
      systemPrompt: settings.systemPrompt || '',
      imageSize: settings.imageSize || '1024x1024',
      imageN: Number(settings.imageN ?? 1),
      videoSize: settings.videoSize || '1280x720',
      videoSeconds: Number(settings.videoSeconds ?? 8),
      ttsVoice: settings.ttsVoice || 'alloy',
      ttsFormat: settings.ttsFormat || 'mp3',
      ttsSpeed: Number(settings.ttsSpeed ?? 1.0),
    })
  }

  const toDisplayMessages = (rows: Array<{
    id: number
    role: string
    content: string
    status?: string
    error?: string | null
    media?: MediaItem[] | null
  }>): ChatMessage[] => (
    rows
      .filter((m) => m.role === 'user' || m.role === 'assistant' || m.role === 'system')
      .map((m) => ({
        id: String(m.id),
        role: m.role as MessageRole,
        content: m.content || '',
        status: (m.status as MessageStatus) || 'done',
        error: m.error || undefined,
        media: Array.isArray(m.media) ? m.media : undefined,
      }))
  )

  const loadConversation = async (convId: string) => {
    abortRef.current?.abort()
    try {
      const { conversation, messages: rows } = await getChatConversation(convId)
      setActiveConvId(convId)
      setIsDraft(false)
      setConversations((prev) => prev.map((c) => (c.id === conversation.id ? conversation : c)))
      restoreSettings(conversation.chat_settings)
      setLiveMessages(toDisplayMessages(rows))
      setInput('')
    } catch {
      setActiveConvId(null)
      setIsDraft(true)
      setLiveMessages([])
    }
  }

  const handleNewConversation = () => {
    abortRef.current?.abort()
    setActiveConvId(null)
    setIsDraft(true)
    setLiveMessages([])
    setInput('')
  }

  const handleDeleteConversation = async (id: string) => {
    if (!confirm('确认删除该对话？')) return
    try {
      await deleteChatConversation(id)
      setConversations((prev) => prev.filter((c) => c.id !== id))
      if (activeConvId === id) handleNewConversation()
    } catch {
      // ignore
    }
  }

  const getAuthHeaders = (): HeadersInit => {
    const token = getToken()
    const headers: HeadersInit = { 'Content-Type': 'application/json' }
    if (token) headers['Authorization'] = `Bearer ${token}`
    if (apiKey) headers['x-api-key'] = apiKey
    return headers
  }

  const buildRequestMessages = (userText: string): RequestMessage[] => {
    const req: RequestMessage[] = []
    if (systemPrompt.trim()) req.push({ role: 'system', content: systemPrompt.trim() })
    messagesRef.current
      .filter((m) => m.role !== 'system' && m.status !== 'error')
      .forEach((m) => req.push({ role: m.role, content: m.content }))
    req.push({ role: 'user', content: userText })
    return req
  }

  const handleSseLine = (line: string, assistantId: string): boolean => {
    const trimmed = line.trim()
    if (!trimmed.startsWith('data:')) return false
    const data = trimmed.slice(5).trim()
    if (!data || data === '[DONE]') return data === '[DONE]'
    try {
      const chunk: ChatCompletionChunk = JSON.parse(data)
      const delta = chunk.choices?.[0]?.delta?.content ?? ''
      if (delta) updateMessage(assistantId, (m) => ({ ...m, content: m.content + delta, status: 'streaming' }))
      if (chunk.usage) updateMessage(assistantId, (m) => ({ ...m, usage: chunk.usage }))
      if (chunk.error?.message) throw new Error(chunk.error.message)
    } catch (err) {
      if (err instanceof SyntaxError) return false
      const msg = err instanceof Error ? err.message : '解析失败'
      updateMessage(assistantId, (m) => ({ ...m, status: 'error', error: msg }))
      throw err
    }
    return false
  }

  const readStreamingResponse = async (response: Response, assistantId: string) => {
    const reader = response.body?.getReader()
    if (!reader) throw new Error('浏览器不支持读取流式响应')
    const decoder = new TextDecoder()
    let buffer = ''
    let done = false
    while (!done) {
      const { done: d, value } = await reader.read()
      buffer += decoder.decode(value, { stream: !d })
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''
      for (const line of lines) {
        if (handleSseLine(line, assistantId)) done = true
      }
      if (d) break
    }
    if (buffer.trim()) handleSseLine(buffer, assistantId)
  }

  const ensureConversation = async (): Promise<string> => {
    if (activeConvId && !isDraft) return activeConvId
    const settings = settingsSnapshot()
    const conv = await createChatConversation({
      title: '新对话',
      system_prompt: systemPrompt,
      model,
      chat_settings: settings,
    })
    setActiveConvId(conv.id)
    setIsDraft(false)
    setConversations((prev) => [conv, ...prev])
    return conv.id
  }

  const persistRound = async (
    convId: string,
    userText: string,
    assistantId: string,
  ) => {
    await appendChatMessage(convId, { role: 'user', content: userText, status: 'done' }).catch(() => {})
    const finalAssistant = messagesRef.current.find((m) => m.id === assistantId)
    if (finalAssistant) {
      await appendChatMessage(convId, {
        role: 'assistant',
        content: finalAssistant.content,
        status: finalAssistant.status,
        error: finalAssistant.error || null,
        media: toPersistableMedia(finalAssistant.media),
      }).catch(() => {})
    }
    await updateChatConversation(convId, {
      model,
      system_prompt: systemPrompt,
      chat_settings: settingsSnapshot(),
    }).catch(() => {})
    await loadConversations()
  }

  const sendChat = async (userText: string) => {
    const requestMessages = buildRequestMessages(userText)
    const assistantId = makeId()
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: userText, status: 'done' }
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending' }
    const convId = await ensureConversation()

    setLiveMessages((cur) => [...cur, userMsg, assistantMsg])
    setInput('')
    setLoading(true)

    const abortController = new AbortController()
    abortRef.current = abortController

    try {
      const response = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers: getAuthHeaders(),
        body: JSON.stringify({ model, messages: requestMessages, stream, temperature, max_tokens: maxTokens }),
        signal: abortController.signal,
      })
      if (!response.ok) throw new Error(await response.text() || `HTTP ${response.status}`)

      updateMessage(assistantId, (m) => ({ ...m, status: stream ? 'streaming' : 'pending' }))

      if (stream) {
        await readStreamingResponse(response, assistantId)
      } else {
        const data: ChatCompletionResponse = await response.json()
        if (data.error?.message) throw new Error(data.error.message)
        updateMessage(assistantId, (m) => ({ ...m, content: data.choices?.[0]?.message?.content ?? '', usage: data.usage }))
      }
      updateMessage(assistantId, (m) => ({ ...m, status: 'done' }))
    } catch (err: unknown) {
      const isAbort = err instanceof DOMException && err.name === 'AbortError'
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'error',
        error: isAbort ? '已中止' : err instanceof Error ? err.message : '发送失败',
      }))
    } finally {
      await persistRound(convId, userText, assistantId)
      abortRef.current = null
      setLoading(false)
    }
  }

  const sendImage = async (prompt: string) => {
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: prompt, status: 'done' }
    const assistantId = makeId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending', media: [] }
    const convId = await ensureConversation()
    setLiveMessages((cur) => [...cur, userMsg, assistantMsg])
    setInput('')
    setLoading(true)

    try {
      const response = await fetch('/v1/images/generations', {
        method: 'POST',
        headers: getAuthHeaders(),
        body: JSON.stringify({ model, prompt, size: imageSize, n: imageN, response_format: 'url' }),
      })
      if (!response.ok) throw new Error(await response.text() || `HTTP ${response.status}`)
      const data = await response.json()
      if (data.error?.message) throw new Error(data.error.message)

      const images: MediaItem[] = (data.data || []).map((item: Record<string, unknown>) => ({
        type: 'image' as const,
        url: item.url as string | undefined,
        b64: item.b64_json as string | undefined,
        mimeType: 'image/png',
      }))
      updateMessage(assistantId, (m) => ({ ...m, status: 'done', media: images, content: `已生成 ${images.length} 张图片` }))
    } catch (err: unknown) {
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'error',
        error: err instanceof Error ? err.message : '图片生成失败',
      }))
    } finally {
      await persistRound(convId, prompt, assistantId)
      setLoading(false)
    }
  }

  const sendVideo = async (prompt: string) => {
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: prompt, status: 'done' }
    const assistantId = makeId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending', media: [] }
    const convId = await ensureConversation()
    setLiveMessages((cur) => [...cur, userMsg, assistantMsg])
    setInput('')
    setLoading(true)

    try {
      const response = await fetch('/v1/videos/generations', {
        method: 'POST',
        headers: getAuthHeaders(),
        body: JSON.stringify({ model, prompt, size: videoSize, seconds: videoSeconds, n: 1, response_format: 'url' }),
      })
      if (!response.ok) throw new Error(await response.text() || `HTTP ${response.status}`)
      const data = await response.json()
      if (data.error?.message) throw new Error(data.error.message)

      const videos: MediaItem[] = (data.data || []).map((item: Record<string, unknown>) => ({
        type: 'video' as const,
        url: (item.url || item.video) as string | undefined,
      }))
      updateMessage(assistantId, (m) => ({ ...m, status: 'done', media: videos, content: videos.length ? '视频生成完成' : '（无视频数据）' }))
    } catch (err: unknown) {
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'error',
        error: err instanceof Error ? err.message : '视频生成失败',
      }))
    } finally {
      await persistRound(convId, prompt, assistantId)
      setLoading(false)
    }
  }

  const sendTTS = async (text: string) => {
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: text, status: 'done' }
    const assistantId = makeId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending', media: [] }
    const convId = await ensureConversation()
    setLiveMessages((cur) => [...cur, userMsg, assistantMsg])
    setInput('')
    setLoading(true)

    try {
      const response = await fetch('/v1/audio/speech', {
        method: 'POST',
        headers: getAuthHeaders(),
        body: JSON.stringify({ model, input: text, voice: ttsVoice, response_format: ttsFormat, speed: ttsSpeed }),
      })
      if (!response.ok) {
        const errText = await response.text()
        throw new Error(errText || `HTTP ${response.status}`)
      }

      const blob = await response.blob()
      // 同步把音频转 base64 以便落库；同时用 blob URL 立刻播放
      const arrayBuffer = await blob.arrayBuffer()
      const bytes = new Uint8Array(arrayBuffer)
      let binary = ''
      const chunk = 0x8000
      for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
      }
      const b64 = btoa(binary)
      const mime = `audio/${ttsFormat}`
      const url = URL.createObjectURL(blob)
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'done',
        media: [{ type: 'audio', url, b64, mimeType: mime }],
        content: `语音生成完成 (${ttsVoice}, ${ttsFormat})`,
      }))
    } catch (err: unknown) {
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'error',
        error: err instanceof Error ? err.message : '语音生成失败',
      }))
    } finally {
      await persistRound(convId, text, assistantId)
      setLoading(false)
    }
  }

  const sendMessage = async () => {
    const text = input.trim()
    if (!text || loading || !model) return

    const token = getToken()
    if (!token) {
      setLiveMessages((cur) => [...cur, {
        id: makeId(), role: 'system', content: '未找到管理员登录凭据，请重新登录后再测试。',
        status: 'error', error: 'Authorization token missing',
      }])
      return
    }

    if (mode === 'image') return sendImage(text)
    if (mode === 'video') return sendVideo(text)
    if (mode === 'tts') return sendTTS(text)
    return sendChat(text)
  }

  const abortStreaming = () => { abortRef.current?.abort() }

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault()
      void sendMessage()
    }
  }

  const inputPlaceholder: Record<TestMode, string> = {
    chat: '输入测试消息… Ctrl/Cmd + Enter 发送，Enter 换行',
    image: '描述你想生成的图片…',
    video: '描述你想生成的视频…',
    tts: '输入要转为语音的文本…',
  }

  const systemPreviewMessage: ChatMessage | null = mode === 'chat' && systemPrompt.trim()
    ? { id: 'system-preview', role: 'system', content: systemPrompt.trim(), status: 'done' }
    : null

  return (
    <AdminPage contentStyle={{}}>
      <style>{testModelStyles}</style>
      <div className="tm-shell">
        <div className="tm-cardHead">
          <div className="tm-cardHeadMain">
            <MessageOutlined className="tm-cardHeadIcon" />
            <div className="tm-cardHeadText">
              <h2>聊天</h2>
              <p>基于真实接口的多模态测试台，历史自动持久化到后端。</p>
            </div>
          </div>
          <div className="tm-cardHeadMeta">
            <span className="tm-kicker">{MODE_OPTIONS.find((o) => o.value === mode)?.label}模式</span>
            <span className="tm-cardHeadModel">{model || '请选择模型'}</span>
            {mode === 'chat' && (
              <span className={`tm-statPill ${stream ? 'tm-modeStream' : 'tm-modeJson'}`}>
                {stream ? '流式 SSE' : '一次性 JSON'}
              </span>
            )}
            {loading && (
              <span className="tm-statPill tm-modeActive">
                <span className="tm-liveDot" /> 请求中
              </span>
            )}
          </div>
        </div>

        <div className="tm-shellBody">
        <aside className={`tm-convSidebar${sidebarCollapsed ? ' tm-convSidebarCollapsed' : ''}`}>
          {!sidebarCollapsed && (
            <>
              <div className="tm-sidebarHead">
                <button className="tm-newConvBtn" onClick={handleNewConversation}>+ 新建对话</button>
              </div>
              <div className="tm-convList">
                {conversations.length === 0 ? (
                  <div className="tm-convEmpty">暂无对话</div>
                ) : (
                  conversations.map((c) => (
                    <ConversationItem
                      key={c.id}
                      conv={c}
                      isActive={c.id === activeConvId}
                      onSelect={() => void loadConversation(c.id)}
                      onDelete={() => void handleDeleteConversation(c.id)}
                    />
                  ))
                )}
              </div>
            </>
          )}
        </aside>

        <section className="tm-chatPanel">
          <div className="tm-messageList">
            {systemPreviewMessage && <MessageBubble message={systemPreviewMessage} />}
            {messages.length === 0 && !systemPreviewMessage && (
              <div className="tm-emptyState">
                <div className="tm-emptyBadge">Chat</div>
                <strong>
                  {mode === 'chat' && '从一条真实提问开始，验证模型表现'}
                  {mode === 'image' && '描述你想生成的图片'}
                  {mode === 'video' && '描述你想生成的视频'}
                  {mode === 'tts' && '输入文本，转换为语音'}
                </strong>
                <p>
                  {mode === 'chat' && '支持流式输出、中途停止、Token 统计、后端对话历史，以及 API Key / 参数切换后的快速复测。'}
                  {mode === 'image' && '选择支持图片生成的模型，输入 prompt 即可生成图片。'}
                  {mode === 'video' && '选择支持视频生成的模型，输入 prompt 即可生成视频片段。'}
                  {mode === 'tts' && '选择支持语音合成的模型，输入文本即可生成语音。'}
                </p>
                <div className="tm-emptyHints">
                  <span className="tm-emptyHint">模型：{model || '未选择'}</span>
                  <span className="tm-emptyHint">模式：{MODE_OPTIONS.find((o) => o.value === mode)?.label}</span>
                </div>
              </div>
            )}
            {messages.map((msg) => <MessageBubble key={msg.id} message={msg} />)}
            <div ref={bottomRef} />
          </div>

          <div className="tm-inputBar">
            <div className="tm-composer">
              <textarea
                ref={inputRef}
                className="tm-inputTextarea"
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={loading ? '正在等待响应…' : inputPlaceholder[mode]}
                disabled={loading}
                rows={1}
              />
            </div>
            <div className="tm-inputToolbar">
              <div className="tm-toolbarLeft">
                <button
                  className={`tm-actionBtn${sidebarCollapsed ? '' : ' tm-actionBtnActive'}`}
                  onClick={() => setSidebarCollapsed((v) => !v)}
                  title={sidebarCollapsed ? '显示对话历史' : '隐藏对话历史'}
                >
                  <HistoryOutlined /> {sidebarCollapsed ? '显示历史' : '隐藏历史'}
                </button>
              </div>
              <div className="tm-toolbarRight">
                <span className="tm-usageMeter" title="本对话累计 Token 使用量（total=输入+输出）">
                  <span className="tm-usageSeg">输入 {usageTotals.prompt}</span>
                  <span className="tm-usageSeg">输出 {usageTotals.completion}</span>
                  <span className="tm-usageSeg tm-usageSegTotal">总计 {usageTotals.total}</span>
                </span>
                <button className="tm-actionBtn" onClick={() => setSettingsOpen(true)}>
                  <SettingOutlined /> 设置
                </button>
                {loading ? (
                  <button
                    type="button"
                    className="tm-actionBtn tm-actionBtnStop"
                    onClick={abortStreaming}
                    title="停止"
                  >
                    <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" stroke="none"><rect x="6" y="6" width="12" height="12" rx="2" /></svg>
                    停止
                  </button>
                ) : (
                  <button
                    type="button"
                    className="tm-actionBtn tm-actionBtnSend"
                    disabled={!input.trim() || !model}
                    onClick={() => void sendMessage()}
                    title={mode === 'chat' ? '发送' : '生成'}
                  >
                    <SendOutlined /> {mode === 'chat' ? '发送' : '生成'}
                  </button>
                )}
              </div>
            </div>
          </div>
        </section>
        </div>
      </div>

      <ChatSettingsModal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        loadError={loadError}
        mode={mode}
        setMode={(v) => updateSettings({ mode: v })}
        modelSearch={modelSearch}
        setModelSearch={setModelSearch}
        filteredModels={filteredModels}
        modelOptions={modelOptions}
        listLoading={listLoading}
        model={model}
        setModel={(v) => updateSettings({ model: v })}
        apiKey={apiKey}
        apiKeyOptions={apiKeyOptions}
        setApiKey={(v) => updateSettings({ apiKey: v })}
        temperature={temperature}
        setTemperature={(v) => updateSettings({ temperature: v })}
        maxTokens={maxTokens}
        setMaxTokens={(v) => updateSettings({ maxTokens: v })}
        stream={stream}
        setStream={(v) => updateSettings({ stream: v })}
        systemPrompt={systemPrompt}
        setSystemPrompt={(v) => updateSettings({ systemPrompt: v })}
        imageSize={imageSize}
        setImageSize={(v) => updateSettings({ imageSize: v })}
        imageN={imageN}
        setImageN={(v) => updateSettings({ imageN: v })}
        videoSize={videoSize}
        setVideoSize={(v) => updateSettings({ videoSize: v })}
        videoSeconds={videoSeconds}
        setVideoSeconds={(v) => updateSettings({ videoSeconds: v })}
        ttsVoice={ttsVoice}
        setTtsVoice={(v) => updateSettings({ ttsVoice: v })}
        ttsFormat={ttsFormat}
        setTtsFormat={(v) => updateSettings({ ttsFormat: v })}
        ttsSpeed={ttsSpeed}
        setTtsSpeed={(v) => updateSettings({ ttsSpeed: v })}
        onNewConversation={handleNewConversation}
      />
    </AdminPage>
  )
}

// ── 样式 ──────────────────────────────────────────────────────────────────

const testModelStyles = `
.tm-shell {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
  box-shadow: var(--shadow);
}

.tm-cardHead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 16px 22px;
  border-bottom: 1px solid var(--border);
  background: color-mix(in srgb, var(--surface) 92%, transparent);
}

.tm-cardHeadMain {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.tm-cardHeadIcon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  flex: 0 0 auto;
  color: var(--blue);
  font-size: 18px;
  background: color-mix(in srgb, var(--blue) 12%, var(--surface2));
  border: 1px solid color-mix(in srgb, var(--blue) 24%, var(--border));
  border-radius: 12px;
}

.tm-cardHeadText { min-width: 0; }

.tm-cardHeadText h2 {
  margin: 0;
  color: var(--textH);
  font-size: 18px;
  line-height: 1.2;
}

.tm-cardHeadText p {
  margin: 3px 0 0;
  color: var(--text2);
  font-size: 12px;
  line-height: 1.4;
}

.tm-cardHeadMeta {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.tm-cardHeadModel {
  color: var(--textH);
  font-size: 13px;
  font-weight: 800;
  font-family: var(--fontM);
}

.tm-shellBody {
  display: flex;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
}

.tm-settingsPanel {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.tm-settingsPanelModal {
  width: auto;
  padding: 4px 0 0;
  overflow: visible;
}

.tm-convSidebar {
  width: 280px;
  flex: 0 0 280px;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background:
    linear-gradient(180deg, color-mix(in srgb, var(--surface) 94%, white 6%), var(--surface)),
    var(--surface);
  border-right: 1px solid var(--border);
}

.tm-convSidebarCollapsed {
  width: 0;
  flex-basis: 0;
  border-right: 0;
  overflow: hidden;
}

.tm-sidebarHead {
  padding: 14px;
  border-bottom: 1px solid var(--border);
}

.tm-newConvBtn {
  width: 100%;
  height: 38px;
  color: #fff;
  background: var(--blue);
  border: 1px solid var(--blue);
  border-radius: 999px;
  font-weight: 800;
  cursor: pointer;
  box-shadow: 0 12px 22px color-mix(in srgb, var(--blue) 22%, transparent);
}

.tm-convList {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 10px;
}

.tm-convEmpty {
  padding: 18px 12px;
  color: var(--text2);
  text-align: center;
  font-size: 13px;
}

.tm-convItem {
  position: relative;
  padding: 12px 34px 12px 12px;
  border: 1px solid transparent;
  border-radius: 14px;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}

.tm-convItem:hover,
.tm-convItemActive {
  background: color-mix(in srgb, var(--blue) 8%, var(--surface2));
  border-color: color-mix(in srgb, var(--blue) 24%, var(--border));
}

.tm-convTitle {
  color: var(--textH);
  font-size: 13px;
  font-weight: 800;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tm-convTime {
  margin-top: 4px;
  color: var(--text2);
  font-size: 11px;
}

.tm-convDelete {
  position: absolute;
  top: 9px;
  right: 9px;
  width: 22px;
  height: 22px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--text2);
  background: transparent;
  border: 0;
  border-radius: 999px;
  cursor: pointer;
  opacity: 0;
}

.tm-convItem:hover .tm-convDelete { opacity: 1; }
.tm-convDelete:hover { color: var(--red); background: color-mix(in srgb, var(--red) 10%, transparent); }

.tm-kicker {
  color: var(--blue);
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.12em;
  text-transform: uppercase;
}

.tm-field {
  display: flex;
  flex-direction: column;
  gap: 7px;
  color: var(--text2);
  font-size: 12px;
  font-weight: 750;
  letter-spacing: 0.03em;
}

.tm-fieldHint {
  color: var(--text3, var(--text2));
  font-size: 11px;
  line-height: 1.5;
  font-weight: 600;
  letter-spacing: normal;
}

.tm-fieldGrid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}

.tm-systemTextarea {
  min-height: 100px;
  padding: 11px 12px;
  resize: vertical;
  border-width: 1px 0 0;
  border-radius: 0;
}

.tm-toggle {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px 14px;
  color: var(--text);
  background: color-mix(in srgb, var(--surface2) 86%, transparent);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}

.tm-toggleText {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.tm-toggleLabel {
  font-size: 14px;
  font-weight: 750;
}

.tm-systemBox {
  color: var(--text2);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface2);
  overflow: hidden;
}

.tm-systemBox summary {
  cursor: pointer;
  padding: 11px 12px;
  color: var(--text);
  font-size: 13px;
  font-weight: 750;
}

.tm-chatPanel {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background:
    radial-gradient(circle at 20% 0%, var(--tint), transparent 30%),
    linear-gradient(180deg, var(--bg2), var(--bg));
}

.tm-actionBtn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 34px;
  padding: 7px 14px;
  color: var(--text);
  background: var(--surface2);
  border: 1px solid var(--border);
  border-radius: 999px;
  cursor: pointer;
  font-size: 13px;
  font-weight: 800;
  transition: color 0.15s ease, border-color 0.15s ease, background 0.15s ease;
}

.tm-actionBtn:hover:not(:disabled) {
  color: var(--blue);
  border-color: color-mix(in srgb, var(--blue) 35%, var(--border));
}

.tm-actionBtn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.tm-actionBtnActive {
  color: var(--blue);
  background: color-mix(in srgb, var(--blue) 10%, var(--surface2));
  border-color: color-mix(in srgb, var(--blue) 35%, var(--border));
}

.tm-actionBtnSend {
  color: #fff;
  background: var(--blue);
  border-color: var(--blue);
  box-shadow: 0 8px 18px color-mix(in srgb, var(--blue) 22%, transparent);
}

.tm-actionBtnSend:hover:not(:disabled) {
  color: #fff;
  filter: brightness(1.05);
}

.tm-actionBtnStop {
  color: #fff;
  background: var(--red);
  border-color: var(--red);
}

.tm-actionBtnStop:hover:not(:disabled) {
  color: #fff;
  filter: brightness(1.05);
}

.tm-statPill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  color: var(--text2);
  background: var(--surface2);
  border: 1px solid var(--border);
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
}

.tm-modeStream {
  background: color-mix(in srgb, var(--blue) 10%, var(--surface2));
  border-color: color-mix(in srgb, var(--blue) 35%, var(--border));
}

.tm-modeJson {
  background: color-mix(in srgb, var(--yellow) 16%, var(--surface2));
  border-color: color-mix(in srgb, var(--yellow) 32%, var(--border));
}

.tm-modeActive {
  color: var(--blue);
  background: color-mix(in srgb, var(--blue) 12%, var(--surface2));
  border-color: color-mix(in srgb, var(--blue) 40%, var(--border));
}

.tm-liveDot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  background: currentColor;
  animation: tm-pulse 1s ease-in-out infinite;
}

.tm-messageList {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 24px 20px;
}

.tm-emptyState {
  margin: auto;
  max-width: 480px;
  padding: 30px;
  text-align: center;
  color: var(--text2);
  background: color-mix(in srgb, var(--surface) 92%, transparent);
  border: 1px dashed color-mix(in srgb, var(--blue) 20%, var(--border));
  border-radius: 24px;
  box-shadow: 0 20px 40px rgba(0, 0, 0, 0.08);
}

.tm-emptyBadge {
  display: inline-flex;
  align-items: center;
  padding: 6px 10px;
  color: var(--blue);
  background: color-mix(in srgb, var(--blue) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--blue) 18%, var(--border));
  border-radius: 999px;
  font-size: 11px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.12em;
}

.tm-emptyState strong {
  display: block;
  margin-top: 14px;
  color: var(--textH);
  font-size: 22px;
  line-height: 1.3;
}

.tm-emptyState p {
  margin: 10px 0 0;
  font-size: 13px;
  line-height: 1.7;
}

.tm-emptyHints {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 10px;
  margin-top: 18px;
}

.tm-emptyHint {
  padding: 8px 10px;
  color: var(--text);
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
}

.tm-messageRow { display: flex; }
.tm-messageRow-user { justify-content: flex-end; }
.tm-messageRow-assistant { justify-content: flex-start; }
.tm-messageRow-system { justify-content: center; }

.tm-messageBubble {
  max-width: min(760px, 86%);
  padding: 14px 16px;
  border-radius: 18px;
  color: var(--text);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.12);
}

.tm-message-user {
  background: var(--tint);
  border: 1px solid color-mix(in srgb, var(--blue) 55%, var(--border));
  border-bottom-right-radius: 6px;
}

.tm-message-assistant {
  background: color-mix(in srgb, var(--surface2) 92%, transparent);
  border: 1px solid var(--border);
  border-bottom-left-radius: 6px;
}

.tm-message-system {
  max-width: min(680px, 92%);
  background: color-mix(in srgb, var(--text2) 12%, var(--surface2));
  border: 1px solid var(--border);
  border-radius: 999px;
  text-align: center;
}

.tm-messageMeta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.tm-roleLabel {
  color: var(--textH);
  font-size: 12px;
  font-weight: 850;
}

.tm-statusDot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
  display: inline-block;
  flex: 0 0 auto;
}

.tm-statusText {
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 800;
}

.tm-statusText-pending { color: color-mix(in srgb, var(--yellow) 68%, black); background: color-mix(in srgb, var(--yellow) 18%, transparent); }
.tm-statusText-streaming { color: var(--blue); background: color-mix(in srgb, var(--blue) 12%, transparent); }
.tm-statusText-error { color: var(--red); background: color-mix(in srgb, var(--red) 12%, transparent); }

.tm-status-pending { background: var(--yellow); }
.tm-status-streaming { background: var(--blue); animation: tm-pulse 1s ease-in-out infinite; }
.tm-status-done { background: var(--green); }
.tm-status-error { background: var(--red); }

.tm-messageContent {
  font-size: 14px;
  line-height: 1.72;
  overflow-wrap: anywhere;
}

.tm-contentText { white-space: pre-wrap; }
.tm-muted { color: var(--text2); }

.tm-waiting { display: inline-flex; align-items: center; gap: 10px; }
.tm-waitingDots { display: inline-flex; gap: 5px; }

.tm-waitingDot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--blue);
  animation: tm-bounce 1.1s infinite ease-in-out;
}

.tm-waitingDot:nth-child(2) { animation-delay: 0.12s; }
.tm-waitingDot:nth-child(3) { animation-delay: 0.24s; }

.tm-errorText {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-top: 10px;
  padding: 10px 12px;
  color: var(--red);
  font-size: 13px;
  white-space: pre-wrap;
  background: color-mix(in srgb, var(--red) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--red) 22%, var(--border));
  border-radius: 12px;
}

.tm-errorLabel { font-size: 11px; font-weight: 850; letter-spacing: 0.08em; text-transform: uppercase; }
.tm-errorBody { color: var(--text); }

.tm-usageText {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  font-size: 12px;
  font-family: var(--fontM);
}

.tm-usagePill {
  padding: 5px 8px;
  color: var(--text2);
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: 999px;
}

.tm-usageTotal {
  color: var(--textH);
  border-color: color-mix(in srgb, var(--blue) 25%, var(--border));
}

.tm-mediaGallery {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.tm-mediaLink {
  display: inline-block;
  border-radius: var(--radius);
  overflow: hidden;
  border: 1px solid var(--border);
}

.tm-mediaImage {
  display: block;
  max-width: 320px;
  max-height: 320px;
  object-fit: contain;
  border-radius: var(--radius);
}

.tm-mediaVideo {
  max-width: 480px;
  max-height: 360px;
  border-radius: var(--radius);
  border: 1px solid var(--border);
}

.tm-mediaAudio {
  min-width: 280px;
}

.tm-inputBar {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px;
  background: color-mix(in srgb, var(--surface) 92%, transparent);
  border-top: 1px solid var(--border);
}

.tm-composer { min-width: 0; }

.tm-inputToolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.tm-toolbarLeft,
.tm-toolbarRight {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tm-usageMeter {
  display: inline-flex;
  align-items: center;
  height: 34px;
  padding: 0 4px;
  color: var(--text2);
  background: var(--surface2);
  border: 1px solid var(--border);
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  font-family: var(--fontM);
}

.tm-usageSeg {
  display: inline-flex;
  align-items: center;
  padding: 0 8px;
  border-right: 1px solid var(--border);
}

.tm-usageSeg:last-child { border-right: 0; }

.tm-usageSegTotal { color: var(--textH); font-weight: 800; }

.tm-inputTextarea {
  min-height: 48px;
  max-height: 200px;
  padding: 12px 14px;
  resize: none;
  line-height: 1.55;
  width: 100%;
  box-sizing: border-box;
  color: var(--text);
  background: color-mix(in srgb, var(--bg) 90%, white 10%);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  outline: none;
  font: inherit;
}

.tm-inputTextarea:focus {
  border-color: var(--blue);
  box-shadow: 0 0 0 3px var(--tint);
}

.tm-codeBlock {
  position: relative;
  margin: 10px 0;
  padding: 10px;
  overflow-x: auto;
  color: var(--textH);
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: 8px;
  font-family: var(--fontM);
  font-size: 13px;
  line-height: 1.55;
  text-align: left;
}

.tm-codeBlock code { white-space: pre; }

.tm-codeLang {
  display: block;
  margin-bottom: 6px;
  color: var(--blue);
  font-size: 11px;
  font-weight: 800;
}

@keyframes tm-pulse {
  0%, 100% { box-shadow: 0 0 0 0 var(--tint); opacity: 1; }
  50% { box-shadow: 0 0 0 6px var(--tint); opacity: 0.72; }
}

@keyframes tm-bounce {
  0%, 80%, 100% { transform: translateY(0); opacity: 0.45; }
  40% { transform: translateY(-3px); opacity: 1; }
}

@media (max-width: 840px) {
  .tm-shellBody { flex-direction: column; }

  .tm-convSidebar {
    width: auto;
    flex-basis: auto;
    border-right: 0;
    border-bottom: 1px solid var(--border);
  }

  .tm-chatPanel { min-height: 640px; }

  .tm-cardHeadMeta { justify-content: flex-start; }
  .tm-messageBubble { max-width: 94%; }
}
`
