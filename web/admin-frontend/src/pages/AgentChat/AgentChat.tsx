import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { AdminPage } from '../shared/AdminPage'
import {
  listConversations,
  createConversation,
  getConversation,
  deleteConversation,
  sendMessageStream,
  abortConversation,
  listScheduledTasks,
  createScheduledTask,
  deleteScheduledTask,
  runScheduledTask,
  toggleScheduledTask,
  listAgents,
  createAgent,
  updateAgent,
  deleteAgent,
  toggleAgent,
  type AgentConversation,
  type AgentInstance,
  type CreateAgentPayload,
  type UpdateAgentPayload,
  type ScheduledTask,
} from '../../api/agent'
import { AgentEditorForm } from '../Agents/AgentEditorForm'

// ── 类型 ──────────────────────────────────────────────────────────────

interface ToolCallDisplay {
  name: string
  args: unknown
  result?: unknown
  status: 'running' | 'done'
}

interface DisplayMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  status: 'pending' | 'streaming' | 'done' | 'error'
  error?: string
  toolCalls: ToolCallDisplay[]
}

// ── 工具函数 ──────────────────────────────────────────────────────────

const renderMarkdownLite = (content: string) => {
  const parts = content.split(/```([\s\S]*?)```/g)
  return parts.map((part, index) => {
    if (index % 2 === 1) {
      const firstLineBreak = part.indexOf('\n')
      const hasLanguage = firstLineBreak > 0 && !part.slice(0, firstLineBreak).includes(' ')
      const code = hasLanguage ? part.slice(firstLineBreak + 1) : part
      const language = hasLanguage ? part.slice(0, firstLineBreak).trim() : ''
      return (
        <pre className="ac-codeBlock" key={index}>
          {language && <span className="ac-codeLang">{language}</span>}
          <code>{code}</code>
        </pre>
      )
    }
    return <span key={index}>{part}</span>
  })
}

const formatTime = (s: string) => {
  if (!s) return ''
  const d = new Date(s)
  const now = new Date()
  const isToday = d.toDateString() === now.toDateString()
  const time = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
  return isToday ? time : `${d.getMonth() + 1}/${d.getDate()} ${time}`
}

const truncate = (s: string, len: number) => s.length > len ? s.slice(0, len) + '...' : s

// ── 子组件：工具调用卡片 ──────────────────────────────────────────────

function ToolCallCard({ tc }: { tc: ToolCallDisplay }) {
  const [expanded, setExpanded] = useState(false)
  const argsStr = typeof tc.args === 'string' ? tc.args : JSON.stringify(tc.args, null, 2)
  const resultStr = tc.result != null ? (typeof tc.result === 'string' ? tc.result : JSON.stringify(tc.result, null, 2)) : ''
  const truncatedArgs = argsStr.length > 200 && !expanded ? argsStr.slice(0, 200) + '...' : argsStr
  const truncatedResult = resultStr.length > 500 && !expanded ? resultStr.slice(0, 500) + '...' : resultStr

  return (
    <div className="ac-toolCard">
      <div className="ac-toolHeader" onClick={() => setExpanded(!expanded)}>
        <span className={`ac-toolIcon ${tc.status === 'running' ? 'ac-toolSpin' : ''}`}>
          {tc.status === 'running' ? '⟳' : '✓'}
        </span>
        <span className="ac-toolName">{tc.name}</span>
        <span className="ac-toolToggle">{expanded ? '▾' : '▸'}</span>
      </div>
      {expanded && (
        <div className="ac-toolBody">
          <div className="ac-toolSection">
            <span className="ac-toolLabel">参数</span>
            <pre className="ac-toolPre">{truncatedArgs}</pre>
          </div>
          {resultStr && (
            <div className="ac-toolSection">
              <span className="ac-toolLabel">结果</span>
              <pre className="ac-toolPre">{truncatedResult}</pre>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ── 子组件：消息气泡 ──────────────────────────────────────────────────

function MessageBubble({ msg }: { msg: DisplayMessage }) {
  const isUser = msg.role === 'user'
  return (
    <div className={`ac-bubble ${isUser ? 'ac-bubbleUser' : 'ac-bubbleAssistant'}`}>
      <div className="ac-bubbleRole">{isUser ? '你' : 'Agent'}</div>
      {msg.toolCalls.length > 0 && (
        <div className="ac-toolCalls">
          {msg.toolCalls.map((tc, i) => <ToolCallCard key={i} tc={tc} />)}
        </div>
      )}
      {msg.content && <div className="ac-bubbleContent">{renderMarkdownLite(msg.content)}</div>}
      {msg.status === 'streaming' && !msg.content && msg.toolCalls.length === 0 && (
        <div className="ac-typing"><span /><span /><span /></div>
      )}
      {msg.status === 'error' && msg.error && (
        <div className="ac-bubbleError">{msg.error}</div>
      )}
      {msg.status === 'pending' && (
        <div className="ac-bubbleStatus">等待中...</div>
      )}
    </div>
  )
}

// ── 子组件：对话列表项 ────────────────────────────────────────────────

function ConversationItem({
  conv, isActive, onSelect, onDelete,
}: {
  conv: AgentConversation
  isActive: boolean
  onSelect: () => void
  onDelete: () => void
}) {
  return (
    <div className={`ac-convItem ${isActive ? 'ac-convItemActive' : ''}`} onClick={onSelect}>
      <div className="ac-convTitle">{conv.title}</div>
      <div className="ac-convTime">{formatTime(conv.updated_at)}</div>
      <button
        className="ac-convDelete"
        title="删除对话"
        onClick={(e) => { e.stopPropagation(); onDelete() }}
      >×</button>
    </div>
  )
}

// ── 子组件：定时任务弹框 ──────────────────────────────────────────────

function SchedulerDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [tasks, setTasks] = useState<ScheduledTask[]>([])
  const [loading, setLoading] = useState(false)
  const [showForm, setShowForm] = useState(false)
  const [formName, setFormName] = useState('')
  const [formCron, setFormCron] = useState('0 * * * *')
  const [formPrompt, setFormPrompt] = useState('')
  const [formEnabled, setFormEnabled] = useState(true)
  const [runningId, setRunningId] = useState<number | null>(null)
  const [toast, setToast] = useState('')

  const loadTasks = async () => {
    setLoading(true)
    try {
      const result = await listScheduledTasks()
      setTasks(Array.isArray(result) ? result : [])
    } catch {
      setTasks([])
    }
    setLoading(false)
  }

  useEffect(() => {
    if (open) loadTasks()
  }, [open])

  if (!open) return null

  const handleCreate = async () => {
    if (!formName.trim() || !formCron.trim() || !formPrompt.trim()) return
    try {
      await createScheduledTask({ name: formName, cron_expression: formCron, task_prompt: formPrompt, enabled: formEnabled })
      setFormName(''); setFormCron('0 * * * *'); setFormPrompt(''); setFormEnabled(true)
      setShowForm(false)
      await loadTasks()
    } catch { /* */ }
  }

  const handleDelete = async (id: number) => {
    if (!confirm('确认删除该定时任务？')) return
    try { await deleteScheduledTask(id); await loadTasks() } catch { /* */ }
  }

  const handleToggle = async (id: number) => {
    try { await toggleScheduledTask(id); await loadTasks() } catch { /* */ }
  }

  const handleRun = async (id: number) => {
    setRunningId(id)
    try {
      await runScheduledTask(id)
      setToast('已触发执行')
      setTimeout(() => setToast(''), 2000)
    } catch {
      setToast('触发失败')
      setTimeout(() => setToast(''), 2000)
    }
    setRunningId(null)
  }

  return (
    <div className="ac-overlay" onClick={onClose}>
      <div className="ac-dialog" onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true">
        <div className="ac-dialogHeader">
          <h3>定时任务管理</h3>
          <button className="ac-dialogClose" onClick={onClose}>×</button>
        </div>

        <div className="ac-dialogBody">
          {toast && <div className="ac-toast">{toast}</div>}

          {loading ? (
            <div className="ac-dialogEmpty">加载中...</div>
          ) : tasks.length === 0 && !showForm ? (
            <div className="ac-dialogEmpty">暂无定时任务</div>
          ) : (
            <div className="ac-taskList">
              {tasks.map((t) => (
                <div key={t.id} className={`ac-taskRow ${!t.enabled ? 'ac-taskDisabled' : ''}`}>
                  <div className="ac-taskInfo">
                    <div className="ac-taskName">{t.name}</div>
                    <div className="ac-taskMeta">
                      <code className="ac-taskCron">{t.cron_expression}</code>
                      {t.last_run_at && <span className="ac-taskLast">上次: {formatTime(t.last_run_at)}</span>}
                    </div>
                    {t.last_result && (
                      <pre className="ac-taskResult">{truncate(t.last_result, 200)}</pre>
                    )}
                  </div>
                  <div className="ac-taskActions">
                    <button className="ac-taskBtn" onClick={() => handleRun(t.id)} disabled={runningId === t.id || !t.enabled}>
                      {runningId === t.id ? '...' : '▶'}
                    </button>
                    <button className="ac-taskBtn" onClick={() => handleToggle(t.id)} title={t.enabled ? '禁用' : '启用'}>
                      {t.enabled ? '🟢' : '⚪'}
                    </button>
                    <button className="ac-taskBtn ac-taskBtnDanger" onClick={() => handleDelete(t.id)}>🗑</button>
                  </div>
                </div>
              ))}
            </div>
          )}

          {showForm && (
            <div className="ac-taskForm">
              <div className="ac-formRow">
                <label>名称</label>
                <input value={formName} onChange={(e) => setFormName(e.target.value)} placeholder="任务名称" />
              </div>
              <div className="ac-formRow">
                <label>Cron 表达式</label>
                <input value={formCron} onChange={(e) => setFormCron(e.target.value)} placeholder="0 * * * *" />
                <small>例: <code>0 9 * * *</code> 每天9点, <code>*/30 * * * *</code> 每30分钟</small>
              </div>
              <div className="ac-formRow">
                <label>任务 Prompt</label>
                <textarea value={formPrompt} onChange={(e) => setFormPrompt(e.target.value)} rows={4} placeholder="Agent 执行时的提示词..." />
              </div>
              <div className="ac-formRow ac-formCheck">
                <label>
                  <input type="checkbox" checked={formEnabled} onChange={(e) => setFormEnabled(e.target.checked)} />
                  立即启用
                </label>
              </div>
              <div className="ac-formActions">
                <button className="ac-formCancel" onClick={() => setShowForm(false)}>取消</button>
                <button className="ac-formSubmit" onClick={handleCreate} disabled={!formName.trim() || !formCron.trim() || !formPrompt.trim()}>创建</button>
              </div>
            </div>
          )}
        </div>

        {!showForm && (
          <div className="ac-dialogFooter">
            <button className="ac-addTaskBtn" onClick={() => setShowForm(true)}>+ 新建定时任务</button>
          </div>
        )}
      </div>
    </div>
  )
}

function AgentSettingsDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [loading, setLoading] = useState(false)
  const [editingAgent, setEditingAgent] = useState<AgentInstance | null>(null)
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState('')

  const load = async () => {
    setLoading(true)
    setError('')
    try {
      const list = await listAgents()
      setAgents(Array.isArray(list) ? list : [])
      // 若当前编辑的 Agent 仍存在，刷新其引用以保持右侧表单与最新状态一致
      if (editingAgent) {
        const fresh = (Array.isArray(list) ? list : []).find(a => a.id === editingAgent.id)
        if (fresh) setEditingAgent(fresh)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 Agent 失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (open) {
      void load()
      // 打开时默认选中第一个，方便直接编辑
      if (!editingAgent && !creating) setCreating(true)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  const handleSave = async (payload: CreateAgentPayload | UpdateAgentPayload, isEdit: boolean) => {
    if (isEdit && editingAgent) {
      const updated = await updateAgent(editingAgent.id, payload as UpdateAgentPayload)
      await load()
      setCreating(false)
      setEditingAgent(updated)
    } else {
      const created = await createAgent(payload as CreateAgentPayload)
      await load()
      setCreating(false)
      setEditingAgent(created)
    }
  }

  const handleSelect = (agent: AgentInstance) => {
    setEditingAgent(agent)
    setCreating(false)
  }

  const handleNew = () => {
    setCreating(true)
    setEditingAgent(null)
  }

  const handleDelete = async (agent: AgentInstance) => {
    if (agent.id === 1) return
    if (!confirm('确认删除该 Agent？')) return
    try {
      await deleteAgent(agent.id)
      if (editingAgent?.id === agent.id) setEditingAgent(null)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败')
    }
  }

  const handleToggle = async (agent: AgentInstance) => {
    try {
      await toggleAgent(agent.id)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换状态失败')
    }
  }

  if (!open) return null

  const showEditor = creating || editingAgent

  return (
    <div className="ac-dialogOverlay" onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div className="ac-settingsDialog ac-settingsMasterDetail">
        <div className="ac-dialogHead">
          <h3>Agent 设置</h3>
          <button onClick={onClose}>✕</button>
        </div>
        {error && <div className="ac-dialogError">{error}</div>}
        <div className="ac-masterDetailBody">
          {/* 左侧：Agent 列表 */}
          <aside className="ac-managerList">
            <div className="ac-agentManagerHead">
              <span>Agent 列表</span>
              <button className="ac-addTaskBtn" onClick={handleNew}>+ 新建</button>
            </div>
            <div className="ac-agentList">
              {loading && agents.length === 0 ? (
                <div className="ac-dialogEmpty">加载中...</div>
              ) : agents.length === 0 ? (
                <div className="ac-dialogEmpty">暂无 Agent</div>
              ) : (
                agents.map((agent) => {
                  const active = !creating && editingAgent?.id === agent.id
                  return (
                    <div
                      key={agent.id}
                      className={`ac-agentItem ${active ? 'ac-agentItemActive' : ''}`}
                      onClick={() => handleSelect(agent)}
                    >
                      <div className="ac-agentItemMain">
                        <b>{agent.display_name || agent.name}</b>
                        <p>{agent.description || agent.model || '-'}</p>
                        <span className={`ac-agentBadge ${agent.enabled ? 'on' : 'off'}`}>{agent.enabled ? '启用' : '禁用'}</span>
                      </div>
                      <div className="ac-agentActions" onClick={(e) => e.stopPropagation()}>
                        <button onClick={() => handleToggle(agent)}>{agent.enabled ? '禁用' : '启用'}</button>
                        <button disabled={agent.id === 1} onClick={() => handleDelete(agent)}>删除</button>
                      </div>
                    </div>
                  )
                })
              )}
            </div>
          </aside>

          {/* 右侧：编辑器 */}
          <section className="ac-editorPane">
            {showEditor ? (
              <AgentEditorForm
                key={creating ? 'new' : editingAgent?.id}
                agent={editingAgent}
                onSave={handleSave}
                onCancel={creating ? () => { setCreating(false); setEditingAgent(null) } : undefined}
              />
            ) : (
              <div className="ac-dialogEmpty">从左侧选择一个 Agent 进行编辑，或点击「+ 新建」</div>
            )}
          </section>
        </div>
      </div>
    </div>
  )
}

// ── 主组件 ────────────────────────────────────────────────────────────

export function AgentChat() {
  const [conversations, setConversations] = useState<AgentConversation[]>([])
  const [activeConvId, setActiveConvId] = useState<string | null>(null)
  const [activeConv, setActiveConv] = useState<AgentConversation | null>(null)
  const [messages, setMessages] = useState<DisplayMessage[]>([])
  const [input, setInput] = useState('')
  const [loading, setLoading] = useState(false)
  const [schedulerOpen, setSchedulerOpen] = useState(false)
  const [isDraft, setIsDraft] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  // Agent 切换
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const messagesEndRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)

  // 当前选中的 Agent（用于创建对话时携带 model / system_prompt）
  const selectedAgent = agents.find(a => a.id === selectedAgentId) || null

  // 加载对话列表
  const loadConversations = async () => {
    try {
      const list = await listConversations()
      setConversations(Array.isArray(list) ? list : [])
    } catch {
      setConversations([])
    }
  }

  useEffect(() => { loadConversations() }, [])

  // 加载 Agent 列表（仅启用的）
  const loadAgents = async () => {
    try {
      const list = await listAgents()
      const enabled = (Array.isArray(list) ? list : []).filter(a => a.enabled)
      setAgents(enabled)
      // 默认选中第一个；已有的选择若已禁用则清空
      setSelectedAgentId(prev => {
        if (prev && enabled.some(a => a.id === prev)) return prev
        return enabled[0]?.id ?? null
      })
    } catch {
      setAgents([])
      setSelectedAgentId(null)
    }
  }

  useEffect(() => { loadAgents() }, [])

  // 加载对话详情
  useEffect(() => {
    if (!activeConvId) {
      setActiveConv(null)
      setMessages([])
      return
    }
    const load = async () => {
      try {
        const { conversation, messages: msgs } = await getConversation(activeConvId)
        setActiveConv(conversation)
        setMessages(msgs.map((m) => ({
          id: String(m.id),
          role: m.role as 'user' | 'assistant',
          content: m.content,
          status: m.status as DisplayMessage['status'],
          error: m.error || undefined,
          toolCalls: (m.tool_calls as ToolCallDisplay[] || []),
        })))
      } catch {
        setActiveConv(null)
        setMessages([])
      }
    }
    load()
  }, [activeConvId])

  // 自动滚动到底部
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages])

  // 新建对话：仅切换到草稿态，不调用服务端；首次发送时才创建
  const handleNewConversation = () => {
    setActiveConvId(null)
    setActiveConv(null)
    setMessages([])
    setInput('')
    setIsDraft(true)
  }

  // 删除对话
  const handleDeleteConversation = async (id: string) => {
    if (!confirm('确认删除该对话？')) return
    try {
      await deleteConversation(id)
      setConversations((prev) => prev.filter((c) => c.id !== id))
      if (activeConvId === id) setActiveConvId(null)
    } catch { /* */ }
  }

  // 发送消息
  const handleSend = async () => {
    const text = input.trim()
    if (!text || loading) return

    let convId = activeConvId
    if (!convId || isDraft) {
      try {
        // 新对话时携带当前选中 Agent 的 model 与 system_prompt，
        // 未选择 Agent 则保持空，由后端使用默认值。
        const conv = await createConversation({
          model: selectedAgent?.model,
          system_prompt: selectedAgent?.system_prompt,
        })
        convId = conv.id
        setIsDraft(false)
        setActiveConvId(conv.id)
        setActiveConv(conv)
        setConversations((prev) => [conv, ...prev])
      } catch {
        return
      }
    }

    setInput('')
    const userMsg: DisplayMessage = {
      id: `user-${Date.now()}`,
      role: 'user',
      content: text,
      status: 'done',
      toolCalls: [],
    }
    const assistantMsg: DisplayMessage = {
      id: `assistant-${Date.now()}`,
      role: 'assistant',
      content: '',
      status: 'streaming',
      toolCalls: [],
    }
    setMessages((prev) => [...prev, userMsg, assistantMsg])
    setLoading(true)

    const { response, abort } = sendMessageStream(convId, text)
    abortRef.current = { abort } as unknown as AbortController

    try {
      const resp = await response
      if (!resp.ok) {
        const errText = await resp.text() || `HTTP ${resp.status}`
        throw new Error(errText)
      }

      const reader = resp.body?.getReader()
      if (!reader) throw new Error('浏览器不支持读取流式响应')
      const decoder = new TextDecoder()
      let buffer = ''

      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() || ''

        for (const line of lines) {
          if (!line.startsWith('data: ')) continue
          try {
            const event = JSON.parse(line.slice(6))
            setMessages((prev) => {
              const updated = [...prev]
              const last = updated[updated.length - 1]
              if (!last || last.role !== 'assistant') return updated

              if (event.type === 'content') {
                last.content += event.text
              } else if (event.type === 'tool_call') {
                last.toolCalls.push({ name: event.name, args: event.args, status: 'running' })
              } else if (event.type === 'tool_result') {
                const tc = last.toolCalls.find((t) => t.name === event.name && t.status === 'running')
                if (tc) { tc.result = event.data; tc.status = 'done' }
              } else if (event.type === 'done') {
                if (event.data && !last.content) last.content = event.data
                last.status = 'done'
              } else if (event.type === 'error') {
                last.status = 'error'
                last.error = event.message
              }
              return updated
            })
          } catch { /* skip malformed events */ }
        }
      }

      // 确保最终状态
      setMessages((prev) => {
        const updated = [...prev]
        const last = updated[updated.length - 1]
        if (last?.role === 'assistant' && last.status === 'streaming') {
          last.status = 'done'
        }
        return updated
      })

      // 刷新对话列表（标题可能已更新）
      loadConversations()
    } catch (err: unknown) {
      const isAbort = err instanceof DOMException && err.name === 'AbortError'
      setMessages((prev) => {
        const updated = [...prev]
        const last = updated[updated.length - 1]
        if (last?.role === 'assistant') {
          last.status = 'error'
          last.error = isAbort ? '已中止' : err instanceof Error ? err.message : '发送失败'
        }
        return updated
      })
    }
    setLoading(false)
    abortRef.current = null
  }

  const handleAbort = async () => {
    abortRef.current?.abort()
    if (activeConvId) {
      try { await abortConversation(activeConvId) } catch { /* */ }
    }
  }

  const handleInput = (value: string) => {
    setInput(value)
    requestAnimationFrame(() => {
      if (!inputRef.current) return
      inputRef.current.style.height = '48px'
      inputRef.current.style.height = `${Math.min(inputRef.current.scrollHeight, 200)}px`
    })
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault()
      void handleSend()
    }
  }

  return (
    <AdminPage
      title="Agent 对话"
      description="与 Agent 进行多轮对话，支持工具调用"
      actions={
        <>
          <div className="ac-agentSelector">
            <span className="ac-agentSelectorLabel">Agent</span>
            <select
              className="ac-agentSelect"
              value={selectedAgentId ?? ''}
              onChange={(e) => setSelectedAgentId(e.target.value ? Number(e.target.value) : null)}
              disabled={agents.length === 0 || loading}
              title={selectedAgent ? `${selectedAgent.display_name || selectedAgent.name} · ${selectedAgent.model}` : '暂无可用 Agent'}
            >
              {agents.length === 0 ? (
                <option value="">暂无可用 Agent</option>
              ) : (
                agents.map(a => (
                  <option key={a.id} value={a.id}>
                    {a.display_name || a.name} · {a.model}
                  </option>
                ))
              )}
            </select>
          </div>
          <button className="ac-schedulerBtn" onClick={() => setSettingsOpen(true)}>
            ⚙ 设置
          </button>
          <button className="ac-schedulerBtn" onClick={() => setSchedulerOpen(true)}>
            🕐 定时任务
          </button>
        </>
      }
    >
      <style>{agentChatStyles}</style>
      <div className="ac-shell">
        {/* 左侧对话列表 */}
        <aside className="ac-sidebar">
          <button className="ac-newConvBtn" onClick={handleNewConversation}>+ 新建对话</button>
          <div className="ac-convList">
            {conversations.length === 0 ? (
              <div className="ac-convEmpty">暂无对话</div>
            ) : (
              conversations.map((c) => (
                <ConversationItem
                  key={c.id}
                  conv={c}
                  isActive={c.id === activeConvId}
                  onSelect={() => setActiveConvId(c.id)}
                  onDelete={() => handleDeleteConversation(c.id)}
                />
              ))
            )}
          </div>
        </aside>

        {/* 右侧聊天区域 */}
        <section className="ac-chatArea">
          <div className="ac-chatHeader">
            <span className="ac-chatTitle">{activeConv?.title || (isDraft ? '新对话（草稿）' : '新建对话开始')}</span>
            {selectedAgent && !activeConv?.model && (
              <span className="ac-chatAgent" title={selectedAgent.system_prompt}>
                {(selectedAgent.display_name || selectedAgent.name)}
              </span>
            )}
            {activeConv?.model && <span className="ac-chatModel">{activeConv.model}</span>}
            <span className="ac-chatCount">{messages.length} 条消息</span>
          </div>

          <div className="ac-messages">
            {messages.map((msg) => <MessageBubble key={msg.id} msg={msg} />)}
            <div ref={messagesEndRef} />
          </div>

          <div className="ac-inputBar">
                <div className="ac-inputWrap">
                  <textarea
                    ref={inputRef}
                    className="ac-inputTextarea"
                    value={input}
                    onChange={(e) => handleInput(e.target.value)}
                    onKeyDown={handleKeyDown}
                    placeholder="输入消息… Ctrl/Cmd + Enter 发送"
                    rows={1}
                    disabled={loading}
                  />
                </div>
                {loading ? (
                  <button className="ac-stopBtn" onClick={handleAbort}>停止</button>
                ) : (
                  <button className="ac-sendBtn" onClick={handleSend} disabled={!input.trim()}>发送</button>
                )}
              </div>
        </section>
      </div>

      <SchedulerDialog open={schedulerOpen} onClose={() => setSchedulerOpen(false)} />
      <AgentSettingsDialog
        open={settingsOpen}
        onClose={() => { setSettingsOpen(false); void loadAgents() }}
      />
    </AdminPage>
  )
}

// ── 样式 ──────────────────────────────────────────────────────────────

const agentChatStyles = `
/* ── Shell ── */
.ac-shell {
  display: flex;
  min-height: calc(100vh - 180px);
  overflow: hidden;
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
  box-shadow: var(--shadow);
}

/* ── Scheduler Button ── */
.ac-schedulerBtn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 16px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  cursor: pointer;
  transition: all 0.15s;
}
.ac-schedulerBtn:hover {
  background: var(--hover);
  border-color: var(--blue);
  color: var(--blue);
}

/* ── Agent Selector (切换 Agent) ── */
.ac-agentSelector {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 6px 4px 12px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  transition: border-color 0.15s;
}
.ac-agentSelector:focus-within {
  border-color: var(--blue);
}
.ac-agentSelectorLabel {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text2);
}
.ac-agentSelect {
  appearance: none;
  -webkit-appearance: none;
  background: transparent;
  border: none;
  outline: none;
  padding: 6px 24px 6px 4px;
  font-size: 13px;
  font-weight: 600;
  color: var(--textH);
  cursor: pointer;
  background-image: linear-gradient(45deg, transparent 50%, var(--text2) 50%),
                    linear-gradient(135deg, var(--text2) 50%, transparent 50%);
  background-position: calc(100% - 14px) 50%, calc(100% - 9px) 50%;
  background-size: 5px 5px, 5px 5px;
  background-repeat: no-repeat;
}
.ac-agentSelect:disabled { opacity: 0.5; cursor: not-allowed; }
.ac-agentSelect option {
  background: var(--surface);
  color: var(--text);
}
.ac-chatAgent {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--blue) 12%, transparent);
  color: var(--blue);
  font-weight: 700;
}

/* ── Sidebar ── */
.ac-sidebar {
  width: 280px;
  flex: 0 0 280px;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border-right: 1px solid var(--border);
}
.ac-newConvBtn {
  margin: 14px 14px 0;
  padding: 10px 14px;
  font-size: 13px;
  font-weight: 700;
  color: #fff;
  background: var(--blue);
  border: none;
  border-radius: var(--radius);
  cursor: pointer;
  transition: opacity 0.15s;
}
.ac-newConvBtn:hover { opacity: 0.85; }
.ac-convList {
  flex: 1;
  overflow-y: auto;
  padding: 10px 8px;
}
.ac-convEmpty {
  padding: 32px 14px;
  text-align: center;
  color: var(--text3, var(--text2));
  font-size: 13px;
}
.ac-convItem {
  position: relative;
  padding: 10px 12px;
  margin-bottom: 4px;
  border-radius: var(--radius);
  cursor: pointer;
  transition: background 0.12s;
}
.ac-convItem:hover { background: var(--hover); }
.ac-convItemActive {
  background: color-mix(in srgb, var(--blue) 10%, var(--surface));
  border-left: 3px solid var(--blue);
  padding-left: 9px;
}
.ac-convTitle {
  font-size: 13px;
  font-weight: 600;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  padding-right: 20px;
}
.ac-convTime {
  font-size: 11px;
  color: var(--text3, var(--text2));
  margin-top: 3px;
}
.ac-convDelete {
  position: absolute;
  top: 8px;
  right: 8px;
  width: 20px;
  height: 20px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  color: var(--text3, var(--text2));
  background: none;
  border: none;
  border-radius: 4px;
  cursor: pointer;
  opacity: 0;
  transition: opacity 0.15s, color 0.15s;
}
.ac-convItem:hover .ac-convDelete { opacity: 1; }
.ac-convDelete:hover { color: var(--red); }

/* ── Chat Area ── */
.ac-chatArea {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.ac-chatHeader {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 14px 20px;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
}
.ac-chatTitle {
  font-size: 15px;
  font-weight: 700;
  color: var(--textH);
}
.ac-chatModel {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--violet, #8b5cf6) 12%, transparent);
  color: var(--violet, #8b5cf6);
  font-weight: 700;
}
.ac-chatCount {
  margin-left: auto;
  font-size: 12px;
  color: var(--text3, var(--text2));
}

/* ── Messages ── */
.ac-messages {
  flex: 1;
  overflow-y: auto;
  padding: 20px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.ac-bubble {
  max-width: 85%;
  padding: 12px 16px;
  border-radius: var(--radiusL);
  line-height: 1.6;
  font-size: 14px;
  word-break: break-word;
}
.ac-bubbleUser {
  align-self: flex-end;
  background: var(--blue);
  color: #fff;
  border-bottom-right-radius: 4px;
}
.ac-bubbleAssistant {
  align-self: flex-start;
  background: var(--surface);
  border: 1px solid var(--border);
  border-bottom-left-radius: 4px;
}
.ac-bubbleRole {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  margin-bottom: 6px;
  opacity: 0.6;
}
.ac-bubbleContent {
  white-space: pre-wrap;
}
.ac-bubbleContent .ac-codeBlock {
  display: block;
  margin: 8px 0;
  padding: 12px 14px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow-x: auto;
  font-size: 12px;
  line-height: 1.5;
}
.ac-bubbleContent .ac-codeLang {
  display: block;
  font-size: 10px;
  color: var(--text3, var(--text2));
  margin-bottom: 4px;
  font-weight: 700;
  text-transform: uppercase;
}
.ac-bubbleError {
  margin-top: 8px;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--red);
  background: color-mix(in srgb, var(--red) 10%, transparent);
  border-radius: var(--radius);
}
.ac-bubbleStatus {
  font-size: 12px;
  color: var(--text3, var(--text2));
}
.ac-typing {
  display: flex;
  gap: 4px;
  padding: 4px 0;
}
.ac-typing span {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text3, var(--text2));
  animation: ac-bounce 1.4s infinite both;
}
.ac-typing span:nth-child(2) { animation-delay: 0.16s; }
.ac-typing span:nth-child(3) { animation-delay: 0.32s; }
@keyframes ac-bounce {
  0%, 80%, 100% { transform: translateY(0); }
  40% { transform: translateY(-6px); }
}

/* ── Tool Calls ── */
.ac-toolCalls {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 8px;
}
.ac-toolCard {
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
  background: var(--bg);
}
.ac-toolHeader {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
  color: var(--text);
}
.ac-toolHeader:hover { background: var(--hover); }
.ac-toolIcon {
  font-size: 12px;
  color: var(--green);
}
.ac-toolSpin {
  color: var(--blue);
  animation: ac-spin 1s linear infinite;
}
@keyframes ac-spin { to { transform: rotate(360deg); } }
.ac-toolName {
  font-family: var(--font-mono, monospace);
  font-size: 12px;
  color: var(--violet, #8b5cf6);
}
.ac-toolToggle {
  margin-left: auto;
  color: var(--text3, var(--text2));
  font-size: 10px;
}
.ac-toolBody {
  border-top: 1px solid var(--border);
  padding: 8px 12px;
}
.ac-toolSection {
  margin-bottom: 6px;
}
.ac-toolSection:last-child { margin-bottom: 0; }
.ac-toolLabel {
  display: block;
  font-size: 10px;
  font-weight: 700;
  color: var(--text3, var(--text2));
  text-transform: uppercase;
  letter-spacing: 0.08em;
  margin-bottom: 4px;
}
.ac-toolPre {
  margin: 0;
  padding: 8px 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 4px;
  font-size: 11px;
  line-height: 1.4;
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-all;
  font-family: var(--font-mono, monospace);
}

/* ── Input Bar ── */
.ac-inputBar {
  display: flex;
  align-items: flex-end;
  gap: 10px;
  padding: 14px 20px;
  background: var(--surface);
  border-top: 1px solid var(--border);
}
.ac-inputWrap {
  flex: 1;
}
.ac-inputTextarea {
  width: 100%;
  box-sizing: border-box;
  padding: 12px 14px;
  resize: none;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg);
  color: var(--text);
  font-size: 14px;
  font-family: inherit;
  line-height: 1.5;
  min-height: 48px;
  max-height: 200px;
  outline: none;
  transition: border-color 0.15s;
}
.ac-inputTextarea:focus {
  border-color: var(--blue);
}
.ac-sendBtn, .ac-stopBtn {
  padding: 12px 24px;
  font-size: 14px;
  font-weight: 700;
  border: none;
  border-radius: var(--radius);
  cursor: pointer;
  transition: opacity 0.15s;
  flex-shrink: 0;
}
.ac-sendBtn {
  color: #fff;
  background: var(--blue);
}
.ac-sendBtn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.ac-sendBtn:not(:disabled):hover { opacity: 0.85; }
.ac-stopBtn {
  color: #fff;
  background: var(--red);
}
.ac-stopBtn:hover { opacity: 0.85; }

/* ── Empty State ── */
.ac-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 16px;
  color: var(--text3, var(--text2));
}
.ac-emptyBadge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 64px;
  height: 64px;
  border-radius: 50%;
  font-size: 24px;
  font-weight: 800;
  color: var(--violet, #8b5cf6);
  background: color-mix(in srgb, var(--violet, #8b5cf6) 12%, transparent);
}
.ac-empty p {
  font-size: 14px;
  margin: 0;
}

/* ── Scheduler Dialog ── */
.ac-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  background: rgba(0, 0, 0, 0.5);
  backdrop-filter: blur(4px);
  display: flex;
  align-items: center;
  justify-content: center;
}
.ac-dialog {
  width: 620px;
  max-width: 90vw;
  max-height: 80vh;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
  box-shadow: var(--shadow);
  overflow: hidden;
}
.ac-dialogHeader {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 18px 22px;
  border-bottom: 1px solid var(--border);
}
.ac-dialogHeader h3 {
  margin: 0;
  font-size: 18px;
  font-weight: 700;
  color: var(--textH);
}
.ac-dialogClose {
  width: 32px;
  height: 32px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  color: var(--text2);
  background: none;
  border: none;
  border-radius: var(--radius);
  cursor: pointer;
}
.ac-dialogClose:hover {
  background: var(--hover);
  color: var(--text);
}
.ac-dialogBody {
  flex: 1;
  overflow-y: auto;
  padding: 18px 22px;
}
.ac-dialogEmpty {
  padding: 40px 0;
  text-align: center;
  color: var(--text3, var(--text2));
  font-size: 14px;
}
/* Agent 设置弹层：复用调度弹层的遮罩规则 */
.ac-dialogOverlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  background: rgba(0, 0, 0, 0.5);
  backdrop-filter: blur(4px);
  display: flex;
  align-items: center;
  justify-content: center;
}
.ac-settingsDialog {
  width: min(1180px, 96vw);
  max-height: 88vh;
  overflow: hidden;
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
  box-shadow: var(--shadow);
}
.ac-settingsMasterDetail {
  display: flex;
  flex-direction: column;
}
.ac-dialogOverlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  background: rgba(0, 0, 0, 0.5);
  backdrop-filter: blur(4px);
  display: flex;
  align-items: center;
  justify-content: center;
}
.ac-masterDetailBody {
  display: grid;
  grid-template-columns: 320px minmax(0, 1fr);
  min-height: 70vh;
  border-top: 1px solid var(--border);
}
.ac-managerList {
  display: flex;
  flex-direction: column;
  border-right: 1px solid var(--border);
  background: var(--surface);
  min-height: 0;
}
.ac-editorPane {
  min-width: 0;
  overflow: auto;
  background: var(--bg2);
  padding: 18px;
}
.ac-agentList {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 0 18px 18px;
  overflow: auto;
}
.ac-agentItem {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 14px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}
.ac-agentItemActive {
  border-color: var(--blue);
  background: color-mix(in srgb, var(--blue) 10%, var(--bg));
}
.ac-agentItemMain { min-width: 0; }
.ac-agentItemMain b { display: block; color: var(--textH); margin-bottom: 4px; }
.ac-agentItemMain p { margin: 0; font-size: 12px; color: var(--text2); }
.ac-agentBadge {
  display: inline-flex;
  align-items: center;
  margin-top: 8px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
}
.ac-agentBadge.on {
  color: var(--green);
  background: color-mix(in srgb, var(--green) 12%, transparent);
}
.ac-agentBadge.off {
  color: var(--red);
  background: color-mix(in srgb, var(--red) 12%, transparent);
}
.ac-agentActions { display: flex; gap: 6px; flex-shrink: 0; }
.ac-agentActions button {
  padding: 4px 10px;
  font-size: 12px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  border-radius: var(--radius);
  cursor: pointer;
}
.ac-agentActions button:hover { color: var(--blue); border-color: var(--blue); }
.ac-agentActions button:disabled { opacity: 0.5; cursor: not-allowed; }
.ac-dialogHead {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 16px 18px;
  background: var(--surface);
}
.ac-dialogHead h3 { margin: 0; color: var(--textH); font-size: 16px; }
.ac-dialogHead button {
  background: none;
  border: none;
  color: var(--text2);
  font-size: 18px;
  cursor: pointer;
}
.ac-dialogError {
  margin: 12px;
  padding: 8px 12px;
  border-radius: var(--radius);
  background: color-mix(in srgb, var(--red) 10%, transparent);
  border: 1px solid var(--red);
  color: var(--red);
  font-size: 13px;
}
.ac-agentManagerHead {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 14px 18px;
  font-weight: 700;
  color: var(--text);
}
.ac-agentManagerHead button { width: auto; padding: 6px 14px; font-size: 13px; }
.ac-dialogFooter {
  padding: 14px 22px;
  border-top: 1px solid var(--border);
}

/* Inline Agent Editor */
.agentEditorForm {
  display: flex;
  flex-direction: column;
  gap: 16px;
  color: var(--text);
}
.agentEditorHeader {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: flex-start;
  padding: 16px 18px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
}
.agentEditorHeader h4 { margin: 0 0 4px; color: var(--textH); font-size: 16px; }
.agentEditorHeader p { margin: 0; color: var(--text2); font-size: 12px; line-height: 1.5; }
.agentEditorActionsTop { display: flex; gap: 8px; flex-shrink: 0; }
.agentPrimaryBtn,
.agentSecondaryBtn {
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 8px 14px;
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;
}
.agentPrimaryBtn {
  color: #fff;
  background: var(--blue);
  border-color: var(--blue);
}
.agentPrimaryBtn:disabled { opacity: 0.6; cursor: not-allowed; }
.agentSecondaryBtn {
  color: var(--text);
  background: var(--surface);
}
.agentEditorTabs {
  display: flex;
  gap: 6px;
  padding-bottom: 2px;
  border-bottom: 1px solid var(--border);
}
.agentEditorTabs button {
  background: transparent;
  border: none;
  border-bottom: 2px solid transparent;
  padding: 10px 12px;
  color: var(--text2);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}
.agentEditorTabs button.active {
  color: var(--blue);
  border-bottom-color: var(--blue);
}
.agentEditorBody {
  background: var(--bg2);
  border: 1px solid var(--border);
  border-radius: var(--radiusL);
  padding: 18px;
}
.agentEditorError {
  padding: 10px 12px;
  border-radius: var(--radius);
  border: 1px solid var(--red);
  background: color-mix(in srgb, var(--red) 10%, transparent);
  color: var(--red);
  font-size: 13px;
}
.agentFormGrid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 20px;
}
.agentField { margin-bottom: 14px; }
.agentField label {
  display: block;
  font-size: 13px;
  font-weight: 700;
  color: var(--text2);
  margin-bottom: 6px;
}
.agentField input,
.agentField textarea,
.agentField select {
  width: 100%;
  box-sizing: border-box;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
  color: var(--text);
  padding: 10px 12px;
  font-size: 13px;
  outline: none;
}
.agentField textarea { min-height: 110px; resize: vertical; }
.agentField small {
  display: block;
  margin-top: 4px;
  font-size: 11px;
  color: var(--text3, var(--text2));
  line-height: 1.4;
}
.agentCheck {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  font-size: 13px;
  color: var(--text);
}
.agentCheck input[type="checkbox"] {
  width: auto;
  accent-color: var(--blue);
}
.modelUsageCard,
.agentInfoBox,
.agentReadonlyPath {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
  color: var(--text2);
  line-height: 1.6;
}
.modelMetaLine,
.agentStatsInline,
.pathPills,
.toolPills {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}
.modelMetaLine span,
.agentStatsInline span,
.pathPills span,
.toolPills span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--blue) 10%, transparent);
  color: var(--text);
  font-size: 11px;
}
.agentStatsInline b {
  color: var(--textH);
}


/* ── Task List ── */
.ac-taskList {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.ac-taskRow {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 14px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}
.ac-taskDisabled { opacity: 0.55; }
.ac-taskInfo { flex: 1; min-width: 0; }
.ac-taskName {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
}
.ac-taskMeta {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 4px;
  font-size: 12px;
  color: var(--text2);
}
.ac-taskCron {
  font-family: var(--font-mono, monospace);
  font-size: 11px;
  padding: 2px 6px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 4px;
}
.ac-taskLast {
  font-size: 11px;
  color: var(--text3, var(--text2));
}
.ac-taskResult {
  margin: 6px 0 0;
  padding: 6px 8px;
  font-size: 11px;
  line-height: 1.4;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 4px;
  white-space: pre-wrap;
  word-break: break-all;
  font-family: var(--font-mono, monospace);
  max-height: 120px;
  overflow-y: auto;
}
.ac-taskActions {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
}
.ac-taskBtn {
  width: 32px;
  height: 32px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  cursor: pointer;
  transition: all 0.12s;
}
.ac-taskBtn:hover { background: var(--hover); }
.ac-taskBtn:disabled { opacity: 0.4; cursor: not-allowed; }
.ac-taskBtnDanger:hover { color: var(--red); border-color: var(--red); }

/* ── Task Form ── */
.ac-taskForm {
  margin-top: 14px;
  padding: 16px;
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}
.ac-formRow {
  margin-bottom: 14px;
}
.ac-formRow:last-of-type { margin-bottom: 0; }
.ac-formRow label {
  display: block;
  font-size: 12px;
  font-weight: 700;
  color: var(--text2);
  margin-bottom: 6px;
}
.ac-formRow input,
.ac-formRow textarea {
  width: 100%;
  box-sizing: border-box;
  padding: 8px 12px;
  font-size: 13px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
  color: var(--text);
  font-family: inherit;
  outline: none;
  transition: border-color 0.15s;
}
.ac-formRow input:focus,
.ac-formRow textarea:focus {
  border-color: var(--blue);
}
.ac-formRow textarea {
  resize: vertical;
  font-family: inherit;
  line-height: 1.5;
}
.ac-formRow small {
  display: block;
  margin-top: 4px;
  font-size: 11px;
  color: var(--text3, var(--text2));
}
.ac-formCheck label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
}
.ac-formCheck input[type="checkbox"] {
  width: auto;
  accent-color: var(--blue);
}
.ac-formActions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 14px;
}
.ac-formCancel {
  padding: 8px 16px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text2);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  cursor: pointer;
}
.ac-formCancel:hover { background: var(--hover); }
.ac-formSubmit {
  padding: 8px 16px;
  font-size: 13px;
  font-weight: 700;
  color: #fff;
  background: var(--blue);
  border: none;
  border-radius: var(--radius);
  cursor: pointer;
}
.ac-formSubmit:disabled { opacity: 0.5; cursor: not-allowed; }
.ac-formSubmit:not(:disabled):hover { opacity: 0.85; }
.ac-addTaskBtn {
  width: 100%;
  padding: 10px;
  font-size: 13px;
  font-weight: 700;
  color: var(--blue);
  background: color-mix(in srgb, var(--blue) 8%, transparent);
  border: 1px dashed color-mix(in srgb, var(--blue) 40%, var(--border));
  border-radius: var(--radius);
  cursor: pointer;
  transition: all 0.15s;
}
.ac-addTaskBtn:hover {
  background: color-mix(in srgb, var(--blue) 15%, transparent);
}

/* ── Toast ── */
.ac-toast {
  display: inline-block;
  margin-bottom: 12px;
  padding: 6px 14px;
  font-size: 12px;
  font-weight: 600;
  color: var(--green);
  background: color-mix(in srgb, var(--green) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--green) 30%, var(--border));
  border-radius: var(--radius);
}

/* ── Responsive ── */
@media (max-width: 840px) {
  .ac-shell { flex-direction: column; }
  .ac-sidebar {
    width: 100%;
    flex: 0 0 auto;
    max-height: 200px;
    border-right: none;
    border-bottom: 1px solid var(--border);
  }
  .ac-convList {
    display: flex;
    overflow-x: auto;
    overflow-y: hidden;
    padding: 8px;
    gap: 8px;
  }
  .ac-convItem {
    flex: 0 0 200px;
    margin-bottom: 0;
  }
  .ac-bubble { max-width: 95%; }
}
`
