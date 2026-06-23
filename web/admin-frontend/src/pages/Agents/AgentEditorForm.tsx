import { useEffect, useMemo, useState } from 'react'
import type { AgentInstance, CreateAgentPayload, UpdateAgentPayload } from '../../api/agent'
import { getApiKeys } from '../../api/apiKeys'
import { getModelMetadata, type RuntimeModelEntry } from '../../api/modelMetadata'
import type { ApiKey } from '../../types/admin'

interface AgentEditorFormProps {
  agent: AgentInstance | null
  onSave: (payload: CreateAgentPayload | UpdateAgentPayload, isEdit: boolean) => Promise<void>
  onCancel?: () => void
}

const DEFAULT_DENIED_PATTERNS = ['/etc/', '/var/', '.env', '.git/', 'node_modules/']

function slugifyAgentName(value: string) {
  const slug = value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/^-+|-+$/g, '')
  return slug || 'agent'
}

function autoWorkspaceRoot(name: string) {
  return `agent/${slugifyAgentName(name)}-workspace`
}

function maskKey(value: string) {
  if (!value) return '—'
  if (value.length <= 8) return '****'
  return `${value.slice(0, 4)}****${value.slice(-4)}`
}

function modelUsage(model: RuntimeModelEntry | null) {
  if (!model) return '请选择一个模型，创建 Agent 时会使用该模型进行对话和工具调用。'
  const meta = model.metadata
  const parts: string[] = []
  if (meta?.function_calling) parts.push('支持函数调用，适合 Agent 工具调用场景')
  else parts.push('未标记函数调用能力，适合普通文本对话或需人工确认工具能力')
  const outputs = meta?.output_modalities || []
  if (outputs.includes('image')) parts.push('可用于图片生成/理解相关任务')
  if (outputs.includes('video')) parts.push('可用于视频生成/理解相关任务')
  if (meta?.auto_thinking) parts.push('支持自动思考')
  if (meta?.auto_search) parts.push('支持自动搜索')
  return parts.join('；')
}

export function AgentEditorForm({ agent, onSave, onCancel }: AgentEditorFormProps) {
  const isEdit = !!agent
  const [tab, setTab] = useState(0)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [modelLoading, setModelLoading] = useState(false)
  const [apiKeyLoading, setApiKeyLoading] = useState(false)
  const [models, setModels] = useState<RuntimeModelEntry[]>([])
  const [apiKeys, setApiKeys] = useState<ApiKey[]>([])

  const [name, setName] = useState(agent?.name || '')
  const [displayName, setDisplayName] = useState(agent?.display_name || '')
  const [description, setDescription] = useState(agent?.description || '')
  const [selectedApiKey, setSelectedApiKey] = useState('')
  const [model, setModel] = useState(agent?.model || '')
  const [systemPrompt, setSystemPrompt] = useState(agent?.system_prompt || '')
  const [maxTurns, setMaxTurns] = useState(agent?.max_turns || 80)
  const [enabled, setEnabled] = useState(agent?.enabled ?? true)
  const [memoryEnabled, setMemoryEnabled] = useState(agent?.memory_enabled ?? true)
  const [skillAutoLearn, setSkillAutoLearn] = useState(agent?.skill_auto_learn ?? true)
  const [schedulerEnabled, setSchedulerEnabled] = useState(agent?.scheduler_enabled ?? true)
  const [deniedPatterns, setDeniedPatterns] = useState((agent?.denied_patterns || DEFAULT_DENIED_PATTERNS).join(', '))
  const [guardianEnabled, setGuardianEnabled] = useState(agent?.guardian_enabled ?? false)
  const [guardianInterval, setGuardianInterval] = useState(agent?.guardian_interval || 300)
  const [autonomousEnabled, setAutonomousEnabled] = useState(agent?.autonomous_enabled ?? false)

  useEffect(() => {
    setTab(0)
    setError('')
    setName(agent?.name || '')
    setDisplayName(agent?.display_name || '')
    setDescription(agent?.description || '')
    setSelectedApiKey('')
    setModel(agent?.model || '')
    setSystemPrompt(agent?.system_prompt || '')
    setMaxTurns(agent?.max_turns || 80)
    setEnabled(agent?.enabled ?? true)
    setMemoryEnabled(agent?.memory_enabled ?? true)
    setSkillAutoLearn(agent?.skill_auto_learn ?? true)
    setSchedulerEnabled(agent?.scheduler_enabled ?? true)
    setDeniedPatterns((agent?.denied_patterns || DEFAULT_DENIED_PATTERNS).join(', '))
    setGuardianEnabled(agent?.guardian_enabled ?? false)
    setGuardianInterval(agent?.guardian_interval || 300)
    setAutonomousEnabled(agent?.autonomous_enabled ?? false)
  }, [agent])

  useEffect(() => {
    let cancelled = false
    setModelLoading(true)
    getModelMetadata()
      .then((data) => {
        if (cancelled) return
        const available = (data.runtime_models || [])
          .filter((item) => item.available !== false)
          .sort((a, b) => a.model_id.localeCompare(b.model_id))
        setModels(available)
        if (!model && available[0]?.model_id) setModel(available[0].model_id)
      })
      .catch(() => setModels([]))
      .finally(() => { if (!cancelled) setModelLoading(false) })
    return () => { cancelled = true }
  }, [])

  useEffect(() => {
    let cancelled = false
    setApiKeyLoading(true)
    getApiKeys()
      .then((data) => {
        if (cancelled) return
        const enabledKeys = (data.keys || []).filter((item) => !item.disabled)
        setApiKeys(enabledKeys)
        if (!isEdit && !selectedApiKey && enabledKeys[0]?.key) setSelectedApiKey(enabledKeys[0].key)
      })
      .catch(() => setApiKeys([]))
      .finally(() => { if (!cancelled) setApiKeyLoading(false) })
    return () => { cancelled = true }
  }, [isEdit])

  const selectedModel = useMemo(() => models.find((item) => item.model_id === model) || null, [models, model])
  const workspaceRoot = isEdit ? (agent?.workspace_root || autoWorkspaceRoot(agent?.name || 'agent')) : autoWorkspaceRoot(name)
  const allowedRoots = isEdit && agent?.allowed_roots?.length ? agent.allowed_roots : [workspaceRoot, `${workspaceRoot}/temp`]

  const handleSave = async () => {
    const cleanName = name.trim()
    if (!isEdit && !cleanName) { setError('名称不能为空'); return }
    if (!model.trim()) { setError('模型不能为空'); return }
    if (!isEdit && !selectedApiKey) { setError('请选择 API Key'); return }

    const denied = deniedPatterns.split(',').map(s => s.trim()).filter(Boolean)
    const basePayload = {
      display_name: displayName || cleanName || agent?.name,
      description,
      model,
      system_prompt: systemPrompt,
      max_turns: maxTurns,
      enabled,
      memory_enabled: memoryEnabled,
      skill_auto_learn: skillAutoLearn,
      scheduler_enabled: schedulerEnabled,
      denied_patterns: denied,
      guardian_enabled: guardianEnabled,
      guardian_interval: guardianInterval,
      autonomous_enabled: autonomousEnabled,
    }

    const payload: CreateAgentPayload | UpdateAgentPayload = isEdit
      ? {
          ...basePayload,
          ...(selectedApiKey ? { api_key: selectedApiKey } : {}),
        }
      : {
          ...basePayload,
          name: cleanName,
          api_key: selectedApiKey,
          workspace_root: autoWorkspaceRoot(cleanName),
          allowed_roots: [autoWorkspaceRoot(cleanName), `${autoWorkspaceRoot(cleanName)}/temp`],
        }

    setSaving(true)
    setError('')
    try {
      await onSave(payload, isEdit)
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '保存失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="agentEditorForm">
      <div className="agentEditorHeader">
        <div>
          <h4>{isEdit ? `编辑 ${agent?.display_name || agent?.name}` : '新建 Agent'}</h4>
          <p>{isEdit ? '修改 Agent 的模型、工具、记忆和调度配置' : '创建后工作目录会按 Agent 名称自动生成'}</p>
        </div>
        <div className="agentEditorActionsTop">
          {onCancel && <button className="agentSecondaryBtn" onClick={onCancel}>取消</button>}
          <button className="agentPrimaryBtn" onClick={handleSave} disabled={saving}>{saving ? '保存中...' : isEdit ? '保存' : '创建'}</button>
        </div>
      </div>

      <div className="agentEditorTabs">
        {['基础配置', '工具与 MCP', '安全', '记忆', '守护模式'].map((item, index) => (
          <button key={item} className={tab === index ? 'active' : ''} onClick={() => setTab(index)}>{item}</button>
        ))}
      </div>

      {error && <div className="agentEditorError">{error}</div>}

      <div className="agentEditorBody">
        {tab === 0 && (
          <div className="agentFormGrid">
            {!isEdit && (
              <Field label="名称 *" hint="唯一标识，创建后不可修改；工作目录会基于此名称自动生成">
                <input value={name} onChange={e => setName(e.target.value)} placeholder="my-agent" />
              </Field>
            )}
            <Field label="显示名">
              <input value={displayName} onChange={e => setDisplayName(e.target.value)} placeholder="我的 Agent" />
            </Field>
            <Field label="描述">
              <input value={description} onChange={e => setDescription(e.target.value)} placeholder="用于代码审查的 Agent" />
            </Field>
            <Field label="API Key *" hint={isEdit ? '默认保持当前 key 不变；选择新 key 后才会更新' : '来自本服务 API Keys'}>
              <select value={selectedApiKey} onChange={e => setSelectedApiKey(e.target.value)} disabled={apiKeyLoading}>
                {isEdit && <option value="">保持不变（当前：{agent?.api_key_masked || '****'}）</option>}
                {!isEdit && apiKeys.length === 0 && <option value="">暂无可用 API Key</option>}
                {apiKeys.map((item) => (
                  <option key={item.id} value={item.key}>{item.name || `Key #${item.id}`} · {maskKey(item.key)}</option>
                ))}
              </select>
            </Field>
            <Field label="模型 *" hint="来自模型广场中的运行时模型">
              <select value={model} onChange={e => setModel(e.target.value)} disabled={modelLoading}>
                {!model && <option value="">请选择模型</option>}
                {agent?.model && !models.some(item => item.model_id === agent.model) && <option value={agent.model}>{agent.model}（当前配置）</option>}
                {models.map((item) => (
                  <option key={item.model_id} value={item.model_id}>{item.model_id}{item.metadata?.owned_by ? ` · ${item.metadata.owned_by}` : ''}</option>
                ))}
              </select>
            </Field>
            <Field label="最大轮次">
              <input value={maxTurns} onChange={e => setMaxTurns(Number(e.target.value))} type="number" min={1} />
            </Field>
            <Field label="模型说明" fullWidth>
              <div className="modelUsageCard">
                <div>{modelUsage(selectedModel)}</div>
                <div className="modelMetaLine">
                  <span>供应商：{selectedModel?.metadata?.owned_by || selectedModel?.providers?.join(', ') || '-'}</span>
                  <span>工具调用：{selectedModel?.metadata?.function_calling ? '支持' : '未标记'}</span>
                  <span>上下文：{selectedModel?.metadata?.max_context_tokens || selectedModel?.metadata?.max_tokens || '-'}</span>
                  <span>输入：{selectedModel?.metadata?.input_modalities?.join('/') || '-'}</span>
                  <span>输出：{selectedModel?.metadata?.output_modalities?.join('/') || '-'}</span>
                </div>
              </div>
            </Field>
            <Field label="系统提示词" fullWidth>
              <textarea value={systemPrompt} onChange={e => setSystemPrompt(e.target.value)} rows={5} placeholder="You are a helpful assistant..." />
            </Field>
            <Field label="" fullWidth>
              <label className="agentCheck"><input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />启用此 Agent</label>
            </Field>
          </div>
        )}

        {tab === 1 && (
          <div className="agentFormGrid">
            <Field label="内置工具" fullWidth hint="所有内置工具默认启用，后续可在 Agent 配置中禁用特定工具">
              <div className="toolPills">
                {['code_run', 'file_read', 'file_write', 'file_patch', 'bbs_post', 'bbs_read', 'bbs_reply', 'bbs_claim_task', 'bbs_get_unread', 'memory_update', 'memory_query', 'scheduler_create', 'scheduler_list', 'scheduler_cancel', 'scheduler_run_now', 'ask_user', 'update_working_checkpoint'].map(t => <span key={t}>{t}</span>)}
              </div>
            </Field>
            <Field label="定时任务" fullWidth>
              <label className="agentCheck"><input type="checkbox" checked={schedulerEnabled} onChange={e => setSchedulerEnabled(e.target.checked)} />启用定时任务调度</label>
            </Field>
            <Field label="MCP 服务" fullWidth hint="MCP 市场功能开发中，此处为预留配置">
              <div className="agentInfoBox">MCP 市场功能即将上线，届时可在此配置 MCP 服务。</div>
            </Field>
          </div>
        )}

        {tab === 2 && (
          <div className="agentFormGrid">
            <Field label="工作目录" fullWidth hint="由系统自动生成，不需要用户输入或选择">
              <div className="agentReadonlyPath">{workspaceRoot}</div>
            </Field>
            <Field label="允许路径" fullWidth hint="随工作目录自动生成">
              <div className="pathPills">{allowedRoots.map(path => <span key={path}>{path}</span>)}</div>
            </Field>
            <Field label="禁止模式" fullWidth hint="逗号分隔的正则表达式">
              <input value={deniedPatterns} onChange={e => setDeniedPatterns(e.target.value)} />
            </Field>
          </div>
        )}

        {tab === 3 && (
          <div className="agentFormGrid">
            <Field label="" fullWidth><label className="agentCheck"><input type="checkbox" checked={memoryEnabled} onChange={e => setMemoryEnabled(e.target.checked)} />启用记忆系统</label></Field>
            <Field label="" fullWidth><label className="agentCheck"><input type="checkbox" checked={skillAutoLearn} onChange={e => setSkillAutoLearn(e.target.checked)} />自动学习技能</label></Field>
            {agent?.stats && (
              <Field label="记忆统计" fullWidth>
                <div className="agentStatsInline">
                  <span>L1 洞察 <b>{agent.stats.insights}</b></span>
                  <span>L2 事实 <b>{agent.stats.facts}</b></span>
                  <span>L3 技能 <b>{agent.stats.skills}</b></span>
                </div>
              </Field>
            )}
          </div>
        )}

        {tab === 4 && (
          <div className="agentFormGrid">
            <Field label="" fullWidth><label className="agentCheck"><input type="checkbox" checked={guardianEnabled} onChange={e => setGuardianEnabled(e.target.checked)} />启用守护模式</label></Field>
            <Field label="检查间隔（秒）"><input value={guardianInterval} onChange={e => setGuardianInterval(Number(e.target.value))} type="number" min={30} /></Field>
            <Field label="" fullWidth><label className="agentCheck"><input type="checkbox" checked={autonomousEnabled} onChange={e => setAutonomousEnabled(e.target.checked)} />用户离开后自主运行</label></Field>
          </div>
        )}
      </div>
    </div>
  )
}

function Field({ label, hint, fullWidth, children }: { label: string; hint?: string; fullWidth?: boolean; children: React.ReactNode }) {
  return (
    <div className="agentField" style={{ gridColumn: fullWidth ? '1 / -1' : undefined }}>
      {label && <label>{label}</label>}
      {children}
      {hint && <small>{hint}</small>}
    </div>
  )
}
