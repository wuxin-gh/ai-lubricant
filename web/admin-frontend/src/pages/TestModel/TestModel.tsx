import { type KeyboardEvent, type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import { AdminPage } from '../shared/AdminPage'
import { getProviders } from '../../api/providers'
import { getApiKeys } from '../../api/apiKeys'
import { getToken } from '../../api/client'
import type { ApiKey, ProviderSummary } from '../../types/admin'

type MessageRole = 'user' | 'assistant' | 'system'
type MessageStatus = 'pending' | 'streaming' | 'done' | 'error'

interface TokenUsage {
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
}

interface ChatMessage {
  id: string
  role: MessageRole
  content: string
  status: MessageStatus
  usage?: TokenUsage
  error?: string
}

interface RequestMessage {
  role: MessageRole
  content: string
}

interface ChatCompletionChunk {
  choices?: Array<{
    delta?: {
      content?: string
    }
  }>
  usage?: TokenUsage
  error?: {
    message?: string
  }
}

interface ChatCompletionResponse {
  choices?: Array<{
    message?: {
      content?: string
    }
  }>
  usage?: TokenUsage
  error?: {
    message?: string
  }
}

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

function StatusDot({ status }: { status: MessageStatus }) {
  return <span className={`tm-statusDot tm-status-${status}`} aria-label={status} />
}

const statusLabel: Record<MessageStatus, string> = {
  pending: '等待响应',
  streaming: '生成中',
  done: '完成',
  error: '出错',
}

function MessageBubble({ message }: { message: ChatMessage }) {
  const roleLabel: Record<MessageRole, string> = {
    user: '用户',
    assistant: '助手',
    system: '系统',
  }
  const showStatusText =
    message.status === 'pending' || message.status === 'streaming' || message.status === 'error'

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
          ) : (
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

export function TestModel() {
  const [models, setModels] = useState<string[]>([])
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [modelSearch, setModelSearch] = useState('')
  const [temperature, setTemperature] = useState(0.7)
  const [maxTokens, setMaxTokens] = useState(4096)
  const [stream, setStream] = useState(true)
  const [systemPrompt, setSystemPrompt] = useState('')
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [loading, setLoading] = useState(false)
  const [listLoading, setListLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)

  const filteredModels = useMemo(() => {
    const query = modelSearch.trim().toLowerCase()
    if (!query) return models
    return models.filter((item) => item.toLowerCase().includes(query))
  }, [modelSearch, models])

  useEffect(() => {
    let cancelled = false
    setListLoading(true)

    Promise.all([getProviders(), getApiKeys()])
      .then(([providers, keyConfig]: [ProviderSummary[], unknown]) => {
        if (cancelled) return
        const allModels = providers.flatMap((provider) => provider.models ?? [])
        const uniqueModels = Array.from(new Set(allModels)).sort((a, b) => a.localeCompare(b))
        setModels(uniqueModels)
        const resolvedKeys: ApiKey[] = Array.isArray(keyConfig)
          ? keyConfig
          : (keyConfig as { keys?: ApiKey[] })?.keys ?? []
        setApiKeys(resolvedKeys)
        setModel((current) => current || uniqueModels[0] || '')
        setLoadError(null)
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setLoadError(err instanceof Error ? err.message : '加载模型或 API Key 失败')
      })
      .finally(() => {
        if (!cancelled) setListLoading(false)
      })

    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages, systemPrompt])

  useEffect(() => {
    return () => {
      abortRef.current?.abort()
    }
  }, [])

  const updateAssistantMessage = (
    assistantId: string,
    updater: (message: ChatMessage) => ChatMessage,
  ) => {
    setMessages((current) =>
      current.map((message) => (message.id === assistantId ? updater(message) : message)),
    )
  }

  const buildRequestMessages = (userText: string): RequestMessage[] => {
    const requestMessages: RequestMessage[] = []
    if (systemPrompt.trim()) {
      requestMessages.push({ role: 'system', content: systemPrompt.trim() })
    }
    messages
      .filter((message) => message.role !== 'system' && message.status !== 'error')
      .forEach((message) => {
        requestMessages.push({ role: message.role, content: message.content })
      })
    requestMessages.push({ role: 'user', content: userText })
    return requestMessages
  }

  const appendAssistantContent = (assistantId: string, content: string) => {
    if (!content) return
    updateAssistantMessage(assistantId, (message) => ({
      ...message,
      content: message.content + content,
      status: 'streaming',
    }))
  }

  const handleSseLine = (line: string, assistantId: string): boolean => {
    const trimmed = line.trim()
    if (!trimmed.startsWith('data:')) return false

    const data = trimmed.slice(5).trim()
    if (!data) return false
    if (data === '[DONE]') return true

    try {
      const chunk: ChatCompletionChunk = JSON.parse(data)
      const delta = chunk.choices?.[0]?.delta?.content ?? ''
      appendAssistantContent(assistantId, delta)
      if (chunk.usage) {
        updateAssistantMessage(assistantId, (message) => ({ ...message, usage: chunk.usage }))
      }
      if (chunk.error?.message) {
        throw new Error(chunk.error.message)
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : '解析流式响应失败'
      updateAssistantMessage(assistantId, (current) => ({ ...current, status: 'error', error: message }))
      throw err
    }

    return false
  }

  const readStreamingResponse = async (response: Response, assistantId: string) => {
    const reader = response.body?.getReader()
    if (!reader) throw new Error('浏览器不支持读取流式响应')

    const decoder = new TextDecoder()
    let buffer = ''
    let doneMarkerSeen = false

    while (true) {
      const { done, value } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      const lines = buffer.split('\n')
      buffer = lines.pop() ?? ''

      for (const line of lines) {
        if (handleSseLine(line, assistantId)) {
          doneMarkerSeen = true
        }
      }

      if (done) break
      if (doneMarkerSeen) break
    }

    if (buffer.trim()) {
      handleSseLine(buffer, assistantId)
    }
  }

  const sendMessage = async () => {
    const userText = input.trim()
    if (!userText || loading || !model) return

    const token = getToken()
    if (!token) {
      setMessages((current) => [
        ...current,
        {
          id: makeId(),
          role: 'system',
          content: '未找到管理员登录凭据，请重新登录后再测试模型。',
          status: 'error',
          error: 'Authorization token missing',
        },
      ])
      return
    }

    const userMessage: ChatMessage = {
      id: makeId(),
      role: 'user',
      content: userText,
      status: 'done',
    }
    const assistantId = makeId()
    const assistantMessage: ChatMessage = {
      id: assistantId,
      role: 'assistant',
      content: '',
      status: 'pending',
    }

    const requestMessages = buildRequestMessages(userText)
    setMessages((current) => [...current, userMessage, assistantMessage])
    setInput('')
    setLoading(true)

    if (inputRef.current) {
      inputRef.current.style.height = '48px'
    }

    const abortController = new AbortController()
    abortRef.current = abortController

    try {
      const headers: HeadersInit = {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
      }
      if (apiKey) {
        headers['x-api-key'] = apiKey
      }

      const response = await fetch('/v1/chat/completions', {
        method: 'POST',
        headers,
        body: JSON.stringify({
          model,
          messages: requestMessages,
          stream,
          temperature,
          max_tokens: maxTokens,
        }),
        signal: abortController.signal,
      })

      if (!response.ok) {
        const errorText = await response.text()
        throw new Error(errorText || `请求失败：HTTP ${response.status}`)
      }

      updateAssistantMessage(assistantId, (message) => ({ ...message, status: stream ? 'streaming' : 'pending' }))

      if (stream) {
        await readStreamingResponse(response, assistantId)
      } else {
        const data: ChatCompletionResponse = await response.json()
        if (data.error?.message) throw new Error(data.error.message)
        updateAssistantMessage(assistantId, (message) => ({
          ...message,
          content: data.choices?.[0]?.message?.content ?? '',
          usage: data.usage,
        }))
      }

      updateAssistantMessage(assistantId, (message) => ({ ...message, status: 'done' }))
    } catch (err: unknown) {
      const isAbort = err instanceof DOMException && err.name === 'AbortError'
      const errorMessage = isAbort
        ? '已中止响应'
        : err instanceof Error
          ? err.message
          : '发送消息失败'
      updateAssistantMessage(assistantId, (message) => ({
        ...message,
        status: 'error',
        error: errorMessage,
      }))
    } finally {
      abortRef.current = null
      setLoading(false)
    }
  }

  const abortStreaming = () => {
    abortRef.current?.abort()
  }

  const clearConversation = () => {
    abortRef.current?.abort()
    setMessages([])
  }

  const handleInput = (value: string) => {
    setInput(value)
    requestAnimationFrame(() => {
      if (!inputRef.current) return
      inputRef.current.style.height = '48px'
      inputRef.current.style.height = `${Math.min(inputRef.current.scrollHeight, 200)}px`
    })
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault()
      void sendMessage()
    }
  }

  const systemPreviewMessage: ChatMessage | null = systemPrompt.trim()
    ? {
        id: 'system-preview',
        role: 'system',
        content: systemPrompt.trim(),
        status: 'done',
      }
    : null

  return (
    <AdminPage title="模型测试" description="以真实对话流测试模型、API Key、参数与 token 使用情况">
      <style>{testModelStyles}</style>
      <div className="tm-shell">
        <aside className="tm-settingsPanel">
          <div className="tm-panelHeader">
            <span className="tm-kicker">Chat Lab</span>
            <h2>测试设置</h2>
            <p>选择模型、凭据与生成参数，然后在右侧进行连续对话。</p>
          </div>

          {loadError && <div className="tm-loadError">{loadError}</div>}

          <label className="tm-field">
            <span>模型搜索</span>
            <input
              className="tm-control"
              value={modelSearch}
              onChange={(event) => setModelSearch(event.target.value)}
              placeholder="输入模型名过滤..."
            />
            <small className="tm-fieldHint">{listLoading ? '加载中…' : `共 ${models.length} 个可用模型`}</small>
          </label>

          <label className="tm-field">
            <span>选择模型</span>
            <select
              className="tm-control"
              value={model}
              disabled={listLoading || models.length === 0}
              onChange={(event) => setModel(event.target.value)}
            >
              {listLoading && <option value="">加载模型列表中...</option>}
              {!listLoading && models.length === 0 && <option value="">暂无可用模型</option>}
              {!listLoading &&
                filteredModels.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
            </select>
            <small className="tm-fieldHint">当前对话将始终发送到这里选中的模型。</small>
          </label>

          <label className="tm-field">
            <span>API Key</span>
            <select className="tm-control" value={apiKey} onChange={(event) => setApiKey(event.target.value)}>
              <option value="">不指定 API Key</option>
              {apiKeys.map((key) => (
                <option key={key.id} value={key.key} disabled={key.disabled}>
                  {key.name || `Key #${key.id}`} · {maskApiKey(key.key)}{key.disabled ? '（已停用）' : ''}
                </option>
              ))}
            </select>
            <small className="tm-fieldHint">
              留空时使用当前默认鉴权；指定后仅本次测试会话携带 x-api-key。
            </small>
          </label>

          <div className="tm-fieldGrid">
            <label className="tm-field">
              <span>Temperature</span>
              <input
                className="tm-control"
                type="number"
                min={0}
                max={2}
                step={0.1}
                value={temperature}
                onChange={(event) => setTemperature(Number(event.target.value))}
              />
              <small className="tm-fieldHint">数值越高，回答通常越发散。</small>
            </label>
            <label className="tm-field">
              <span>Max Tokens</span>
              <input
                className="tm-control"
                type="number"
                min={1}
                step={1}
                value={maxTokens}
                onChange={(event) => setMaxTokens(Number(event.target.value))}
              />
              <small className="tm-fieldHint">限制本轮输出长度上限。</small>
            </label>
          </div>

          <label className="tm-toggle">
            <input type="checkbox" checked={stream} onChange={(event) => setStream(event.target.checked)} />
            <span className="tm-toggleText">
              <span className="tm-toggleLabel">流式输出</span>
              <small className="tm-fieldHint">启用 SSE 实时逐字返回，关闭则等待完整 JSON 响应。</small>
            </span>
          </label>

          <details className="tm-systemBox">
            <summary>系统提示词（可选）</summary>
            <p className="tm-systemHint">用于固定助手语气、身份或输出约束，会在每轮请求中自动携带。</p>
            <textarea
              className="tm-systemTextarea"
              value={systemPrompt}
              onChange={(event) => setSystemPrompt(event.target.value)}
              placeholder="例如：你是一个严谨、简洁的助手。"
              rows={5}
            />
          </details>

          <button className="tm-secondaryButton" type="button" onClick={clearConversation}>
            清空对话
          </button>
        </aside>

        <section className="tm-chatPanel">
          <div className="tm-chatHeader">
            <div className="tm-chatHeaderMain">
              <span className="tm-kicker">Conversation</span>
              <h2>{model || '请选择模型'}</h2>
            </div>
            <div className="tm-chatStats">
              <span className="tm-statPill" title="消息数量">
                {messages.length} 条消息
              </span>
              <span
                className={`tm-statPill tm-modePill ${stream ? 'tm-modeStream' : 'tm-modeJson'}`}
                title="响应模式"
              >
                {stream ? '流式 SSE' : '一次性 JSON'}
              </span>
              {loading && (
                <span className="tm-statPill tm-modeActive" title="当前状态">
                  <span className="tm-liveDot" aria-hidden="true" />
                  请求中
                </span>
              )}
            </div>
          </div>

          <div className="tm-messageList">
            {systemPreviewMessage && <MessageBubble message={systemPreviewMessage} />}
            {messages.length === 0 && !systemPreviewMessage && (
              <div className="tm-emptyState">
                <div className="tm-emptyBadge">Conversation tester</div>
                <strong>从一条真实提问开始，验证模型表现</strong>
                <p>
                  右侧会保留完整上下文，支持流式输出、中途停止、Token 统计，以及 API Key / 参数切换后的快速复测。
                </p>
                <div className="tm-emptyHints">
                  <span className="tm-emptyHint">模型：{model || '未选择'}</span>
                  <span className="tm-emptyHint">模式：{stream ? '流式 SSE' : '一次性 JSON'}</span>
                  <span className="tm-emptyHint">系统提示词：{systemPrompt.trim() ? '已设置' : '未设置'}</span>
                </div>
              </div>
            )}
            {messages.map((message) => (
              <MessageBubble key={message.id} message={message} />
            ))}
            <div ref={bottomRef} />
          </div>

          <div className="tm-inputBar">
            <div className="tm-composer">
              <textarea
                ref={inputRef}
                className="tm-inputTextarea"
                value={input}
                onChange={(event) => handleInput(event.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={loading ? '正在等待模型响应，可随时中止…' : '输入测试消息… Ctrl/Cmd + Enter 发送，Enter 换行'}
                disabled={loading}
                rows={1}
              />
              <div className="tm-composerHint">
                <span>{loading ? (stream ? '模型正在流式返回内容' : '模型正在生成完整响应') : '支持连续多轮上下文测试'}</span>
                <span>{loading ? '如需切换参数，请先中止当前请求' : '快捷键：Ctrl / Cmd + Enter 发送'}</span>
              </div>
            </div>
            {loading ? (
              <button className="tm-dangerButton" type="button" onClick={abortStreaming}>
                停止生成
              </button>
            ) : (
              <button
                className="tm-primaryButton"
                type="button"
                disabled={!input.trim() || !model}
                onClick={() => void sendMessage()}
              >
                发送消息
              </button>
            )}
          </div>
        </section>
      </div>
    </AdminPage>
  )
}

const testModelStyles = `
.tm-shell {
  display: flex;
  min-height: calc(100vh - 180px);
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

.tm-control,
.tm-systemTextarea,
.tm-inputTextarea {
  width: 100%;
  box-sizing: border-box;
  color: var(--text);
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  outline: none;
  font: inherit;
  transition: border-color 0.14s, box-shadow 0.14s, background 0.14s, transform 0.14s;
}

.tm-control {
  height: 40px;
  padding: 8px 10px;
}

.tm-control:focus,
.tm-systemTextarea:focus,
.tm-inputTextarea:focus {
  border-color: var(--blue);
  box-shadow: 0 0 0 3px var(--tint);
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

.tm-toggle input {
  margin-top: 2px;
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

.tm-systemHint {
  margin: 0;
  padding: 0 12px 12px;
  color: var(--text2);
  font-size: 12px;
  line-height: 1.6;
}

.tm-systemTextarea {
  min-height: 120px;
  padding: 11px 12px;
  resize: vertical;
  border-width: 1px 0 0;
  border-radius: 0;
}

.tm-secondaryButton,
.tm-primaryButton,
.tm-dangerButton {
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 10px 14px;
  font-weight: 800;
  cursor: pointer;
  transition: transform 0.12s, filter 0.12s, background 0.12s, box-shadow 0.12s;
}

.tm-secondaryButton {
  margin-top: auto;
  color: var(--text);
  background: var(--surface2);
}

.tm-primaryButton {
  min-width: 124px;
  color: var(--bg);
  background: var(--blue);
  border-color: var(--blue);
  box-shadow: 0 10px 20px color-mix(in srgb, var(--blue) 28%, transparent);
}

.tm-dangerButton {
  min-width: 112px;
  color: var(--bg);
  background: var(--red);
  border-color: var(--red);
  box-shadow: 0 10px 18px color-mix(in srgb, var(--red) 24%, transparent);
}

.tm-secondaryButton:hover,
.tm-primaryButton:hover,
.tm-dangerButton:hover {
  transform: translateY(-1px);
  filter: brightness(1.05);
}

.tm-primaryButton:disabled {
  cursor: not-allowed;
  opacity: 0.45;
  transform: none;
  box-shadow: none;
}

.tm-chatPanel {
  flex: 1;
  min-width: 0;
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

.tm-chatHeaderMain {
  min-width: 0;
}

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

.tm-modePill {
  color: var(--textH);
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

.tm-messageRow {
  display: flex;
}

.tm-messageRow-user {
  justify-content: flex-end;
}

.tm-messageRow-assistant {
  justify-content: flex-start;
}

.tm-messageRow-system {
  justify-content: center;
}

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

.tm-statusText-pending {
  color: color-mix(in srgb, var(--yellow) 68%, black);
  background: color-mix(in srgb, var(--yellow) 18%, transparent);
}

.tm-statusText-streaming {
  color: var(--blue);
  background: color-mix(in srgb, var(--blue) 12%, transparent);
}

.tm-statusText-error {
  color: var(--red);
  background: color-mix(in srgb, var(--red) 12%, transparent);
}

.tm-status-pending {
  background: var(--yellow);
}

.tm-status-streaming {
  background: var(--blue);
  animation: tm-pulse 1s ease-in-out infinite;
}

.tm-status-done {
  background: var(--green);
}

.tm-status-error {
  background: var(--red);
}

.tm-messageContent {
  font-size: 14px;
  line-height: 1.72;
  overflow-wrap: anywhere;
}

.tm-contentText {
  white-space: pre-wrap;
}

.tm-muted {
  color: var(--text2);
}

.tm-waiting {
  display: inline-flex;
  align-items: center;
  gap: 10px;
}

.tm-waitingDots {
  display: inline-flex;
  gap: 5px;
}

.tm-waitingDot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--blue);
  animation: tm-bounce 1.1s infinite ease-in-out;
}

.tm-waitingDot:nth-child(2) {
  animation-delay: 0.12s;
}

.tm-waitingDot:nth-child(3) {
  animation-delay: 0.24s;
}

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

.tm-errorLabel {
  font-size: 11px;
  font-weight: 850;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}

.tm-errorBody {
  color: var(--text);
}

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

.tm-codeBlock code {
  white-space: pre;
}

.tm-codeLang {
  display: block;
  margin-bottom: 6px;
  color: var(--blue);
  font-size: 11px;
  font-weight: 800;
}

.tm-inputBar {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  padding: 16px;
  background: color-mix(in srgb, var(--surface) 92%, transparent);
  border-top: 1px solid var(--border);
}

.tm-composer {
  flex: 1;
  min-width: 0;
}

.tm-inputTextarea {
  min-height: 52px;
  max-height: 200px;
  padding: 14px 15px;
  resize: none;
  line-height: 1.55;
  background: color-mix(in srgb, var(--bg) 90%, white 10%);
}

.tm-composerHint {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  margin-top: 8px;
  color: var(--text2);
  font-size: 11px;
  line-height: 1.5;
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

  .tm-chatPanel {
    min-height: 640px;
  }

  .tm-chatHeader,
  .tm-inputBar,
  .tm-composerHint {
    flex-direction: column;
    align-items: stretch;
  }

  .tm-chatStats {
    justify-content: flex-start;
  }

  .tm-messageBubble {
    max-width: 94%;
  }
}
`
