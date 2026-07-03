import { type KeyboardEvent, type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Input,
  InputNumber,
  Segmented,
  Select,
  Slider,
  Space,
  Switch,
  Typography,
} from 'antd'
import {
  ClearOutlined,
  PauseCircleOutlined,
  PictureOutlined,
  SendOutlined,
  SoundOutlined,
  VideoCameraOutlined,
  MessageOutlined,
} from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
import { getProviders } from '../../api/providers'
import { getApiKeys } from '../../api/apiKeys'
import { getModelMetadata } from '../../api/modelMetadata'
import { getToken } from '../../api/client'
import type { ApiKey } from '../../types/admin'

// ── 类型 ──────────────────────────────────────────────────────────────────

type MessageRole = 'user' | 'assistant' | 'system'
type MessageStatus = 'pending' | 'streaming' | 'done' | 'error'
type TestMode = 'chat' | 'image' | 'video' | 'tts'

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

// ── 工具函数 ──────────────────────────────────────────────────────────────

const makeId = () => `${Date.now()}-${Math.random().toString(36).slice(2)}`

const maskApiKey = (key: string) => {
  if (key.length <= 10) return key
  return `${key.slice(0, 6)}…${key.slice(-4)}`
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
            <a key={i} href={item.url || '#'} target="_blank" rel="noopener noreferrer" className="tm-mediaLink">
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
          return item.url ? (
            <audio key={i} controls className="tm-mediaAudio" style={{ width: '100%' }}>
              <source src={item.url} />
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

// ── 主组件 ────────────────────────────────────────────────────────────────

export function TestModel() {
  // 数据
  const [allModels, setAllModels] = useState<string[]>([])
  const [modelMetadata, setModelMetadata] = useState<Map<string, string[]>>(new Map())
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])
  const [listLoading, setListLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  // 模式
  const [mode, setMode] = useState<TestMode>('chat')
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [modelSearch, setModelSearch] = useState('')

  // Chat 参数
  const [temperature, setTemperature] = useState(0.7)
  const [maxTokens, setMaxTokens] = useState(4096)
  const [stream, setStream] = useState(true)
  const [systemPrompt, setSystemPrompt] = useState('')

  // Image 参数
  const [imageSize, setImageSize] = useState('1024x1024')
  const [imageN, setImageN] = useState(1)

  // Video 参数
  const [videoSize, setVideoSize] = useState('1280x720')
  const [videoSeconds, setVideoSeconds] = useState(8)

  // TTS 参数
  const [ttsVoice, setTtsVoice] = useState('alloy')
  const [ttsFormat, setTtsFormat] = useState('mp3')
  const [ttsSpeed, setTtsSpeed] = useState(1.0)

  // 对话状态
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [loading, setLoading] = useState(false)

  const abortRef = useRef<AbortController | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)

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

  // 加载模型和 API Keys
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
            metaMap.set(id, entry.output_modalities)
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

  useEffect(() => {
    if (filteredModels.length > 0 && !filteredModels.includes(model)) {
      setModel(filteredModels[0])
    }
  }, [filteredModels, model])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages])

  useEffect(() => {
    return () => { abortRef.current?.abort() }
  }, [])

  const updateMessage = (id: string, updater: (m: ChatMessage) => ChatMessage) => {
    setMessages((cur) => cur.map((m) => (m.id === id ? updater(m) : m)))
  }

  const buildRequestMessages = (userText: string): RequestMessage[] => {
    const req: RequestMessage[] = []
    if (systemPrompt.trim()) req.push({ role: 'system', content: systemPrompt.trim() })
    messages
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

  const getAuthHeaders = (): HeadersInit => {
    const token = getToken()
    const headers: HeadersInit = { 'Content-Type': 'application/json' }
    if (token) headers['Authorization'] = `Bearer ${token}`
    if (apiKey) headers['x-api-key'] = apiKey
    return headers
  }

  const sendChat = async (userText: string) => {
    const requestMessages = buildRequestMessages(userText)
    const assistantId = makeId()
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: userText, status: 'done' }
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending' }
    setMessages((cur) => [...cur, userMsg, assistantMsg])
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
      abortRef.current = null
      setLoading(false)
    }
  }

  const sendImage = async (prompt: string) => {
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: prompt, status: 'done' }
    const assistantId = makeId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending', media: [] }
    setMessages((cur) => [...cur, userMsg, assistantMsg])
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
      setLoading(false)
    }
  }

  const sendVideo = async (prompt: string) => {
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: prompt, status: 'done' }
    const assistantId = makeId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending', media: [] }
    setMessages((cur) => [...cur, userMsg, assistantMsg])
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
      setLoading(false)
    }
  }

  const sendTTS = async (text: string) => {
    const userMsg: ChatMessage = { id: makeId(), role: 'user', content: text, status: 'done' }
    const assistantId = makeId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', status: 'pending', media: [] }
    setMessages((cur) => [...cur, userMsg, assistantMsg])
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
      const url = URL.createObjectURL(blob)
      const mime = `audio/${ttsFormat}`
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'done',
        media: [{ type: 'audio', url, mimeType: mime }],
        content: `语音生成完成 (${ttsVoice}, ${ttsFormat})`,
      }))
    } catch (err: unknown) {
      updateMessage(assistantId, (m) => ({
        ...m,
        status: 'error',
        error: err instanceof Error ? err.message : '语音生成失败',
      }))
    } finally {
      setLoading(false)
    }
  }

  const sendMessage = async () => {
    const text = input.trim()
    if (!text || loading || !model) return

    const token = getToken()
    if (!token) {
      setMessages((cur) => [...cur, {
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

  const clearConversation = () => {
    abortRef.current?.abort()
    setMessages([])
  }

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

  const inputLabel: Record<TestMode, string> = {
    chat: '消息',
    image: 'Prompt',
    video: 'Prompt',
    tts: '文本',
  }

  const systemPreviewMessage: ChatMessage | null = mode === 'chat' && systemPrompt.trim()
    ? { id: 'system-preview', role: 'system', content: systemPrompt.trim(), status: 'done' }
    : null

  return (
    <AdminPage title="操练场" description="测试对话、图片生成、视频生成与语音合成">
      <style>{testModelStyles}</style>
      <div className="tm-shell">
        <aside className="tm-settingsPanel">
          <div className="tm-panelHeader">
            <span className="tm-kicker">Playground</span>
            <h2>测试设置</h2>
          </div>

          {loadError && <Alert type="error" showIcon message={loadError} style={{ marginBottom: 8 }} />}

          {/* 模式切换 */}
          <Segmented
            block
            value={mode}
            onChange={(v) => setMode(v as TestMode)}
            options={MODE_OPTIONS.map((o) => ({ label: <Space size={2}><span style={{ display: 'inline-flex' }}>{o.icon}</span>{o.label}</Space>, value: o.value }))}
          />

          {/* 模型搜索 */}
          <div className="tm-field">
            <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>模型搜索</Typography.Text>
            <Input
              value={modelSearch}
              onChange={(e) => setModelSearch(e.target.value)}
              placeholder="输入模型名过滤..."
              allowClear
            />
            <Typography.Text type="secondary" style={{ fontSize: 11 }}>
              {listLoading ? '加载中…' : `${MODE_OPTIONS.find((o) => o.value === mode)?.label}模式可用 ${filteredModels.length} 个模型`}
            </Typography.Text>
          </div>

          {/* 模型选择 */}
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

          {/* API Key */}
          <div className="tm-field">
            <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 700 }}>API Key</Typography.Text>
            <Select
              value={apiKey}
              options={apiKeyOptions}
              onChange={(v: string) => setApiKey(v)}
              style={{ width: '100%' }}
            />
          </div>

          {/* Chat 参数 */}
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

          {/* Image 参数 */}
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

          {/* Video 参数 */}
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

          {/* TTS 参数 */}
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

          <Button icon={<ClearOutlined />} block onClick={clearConversation}>
            清空对话
          </Button>
        </aside>

        <section className="tm-chatPanel">
          <div className="tm-chatHeader">
            <div className="tm-chatHeaderMain">
              <span className="tm-kicker">{MODE_OPTIONS.find((o) => o.value === mode)?.label}模式</span>
              <h2>{model || '请选择模型'}</h2>
            </div>
            <div className="tm-chatStats">
              <span className="tm-statPill">{messages.length} 条消息</span>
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

          <div className="tm-messageList">
            {systemPreviewMessage && <MessageBubble message={systemPreviewMessage} />}
            {messages.length === 0 && !systemPreviewMessage && (
              <div className="tm-emptyState">
                <div className="tm-emptyBadge">Playground</div>
                <strong>
                  {mode === 'chat' && '从一条真实提问开始，验证模型表现'}
                  {mode === 'image' && '描述你想生成的图片'}
                  {mode === 'video' && '描述你想生成的视频'}
                  {mode === 'tts' && '输入文本，转换为语音'}
                </strong>
                <p>
                  {mode === 'chat' && '支持流式输出、中途停止、Token 统计，以及 API Key / 参数切换后的快速复测。'}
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
              <div className="tm-inputLabel">{inputLabel[mode]}</div>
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
            {loading ? (
              <Button danger type="primary" icon={<PauseCircleOutlined />} onClick={abortStreaming}>
                停止
              </Button>
            ) : (
              <Button
                type="primary"
                icon={<SendOutlined />}
                disabled={!input.trim() || !model}
                onClick={() => void sendMessage()}
              >
                {mode === 'chat' ? '发送' : '生成'}
              </Button>
            )}
          </div>
        </section>
      </div>
    </AdminPage>
  )
}

// ── 样式 ──────────────────────────────────────────────────────────────────

const testModelStyles = `
.tm-shell {
  display: flex;
  height: calc(100vh - 180px);
  overflow: hidden;
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
  box-shadow: var(--shadow);
}

.tm-settingsPanel {
  width: 320px;
  flex: 0 0 320px;
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 22px;
  background:
    linear-gradient(180deg, color-mix(in srgb, var(--surface) 92%, white 8%), var(--surface)),
    var(--surface);
  border-right: 1px solid var(--border);
  overflow-y: auto;
}

.tm-panelHeader h2,
.tm-chatHeader h2 {
  margin: 4px 0 6px;
  color: var(--textH);
  font-size: 20px;
  line-height: 1.2;
}

.tm-panelHeader p {
  margin: 0;
  color: var(--text2);
  font-size: 13px;
  line-height: 1.6;
}

.tm-kicker {
  color: var(--blue);
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.12em;
  text-transform: uppercase;
}

.tm-loadError {
  padding: 10px 12px;
  color: var(--red);
  background: color-mix(in srgb, var(--red) 12%, transparent);
  border: 1px solid color-mix(in srgb, var(--red) 45%, var(--border));
  border-radius: var(--radius);
  font-size: 13px;
}

/* ── 通用字段 ── */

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

.tm-toggle input { margin-top: 2px; }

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

/* ── 聊天面板 ── */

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

.tm-chatHeader {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 18px 20px;
  border-bottom: 1px solid var(--border);
  background: color-mix(in srgb, var(--surface) 88%, transparent);
}

.tm-chatHeaderMain { min-width: 0; }

.tm-chatStats {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: flex-end;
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

/* ── 消息气泡 ── */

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

/* ── 媒体展示 ── */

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

/* ── 输入区 ── */

.tm-inputBar {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  padding: 16px;
  background: color-mix(in srgb, var(--surface) 92%, transparent);
  border-top: 1px solid var(--border);
}

.tm-composer { flex: 1; min-width: 0; }

.tm-inputLabel {
  font-size: 11px;
  font-weight: 700;
  color: var(--text2);
  text-transform: uppercase;
  letter-spacing: 0.06em;
  margin-bottom: 6px;
}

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

/* ── 代码块 ── */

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

/* ── 动画 ── */

@keyframes tm-pulse {
  0%, 100% { box-shadow: 0 0 0 0 var(--tint); opacity: 1; }
  50% { box-shadow: 0 0 0 6px var(--tint); opacity: 0.72; }
}

@keyframes tm-bounce {
  0%, 80%, 100% { transform: translateY(0); opacity: 0.45; }
  40% { transform: translateY(-3px); opacity: 1; }
}

@media (max-width: 840px) {
  .tm-shell {
    flex-direction: column;
    min-height: auto;
  }

  .tm-settingsPanel {
    width: auto;
    flex-basis: auto;
    border-right: 0;
    border-bottom: 1px solid var(--border);
  }

  .tm-chatPanel { min-height: 640px; }

  .tm-chatHeader,
  .tm-inputBar {
    flex-direction: column;
    align-items: stretch;
  }

  .tm-chatStats { justify-content: flex-start; }
  .tm-messageBubble { max-width: 94%; }
}
`
