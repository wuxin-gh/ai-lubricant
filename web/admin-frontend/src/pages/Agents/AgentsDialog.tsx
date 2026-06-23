import { useState } from 'react'
import type { AgentInstance, CreateAgentPayload, UpdateAgentPayload } from '../../api/agent'

interface Props {
  agent: AgentInstance | null
  onClose: () => void
  onSave: (payload: CreateAgentPayload | UpdateAgentPayload, isEdit: boolean) => Promise<void>
}

const TABS = ['基础配置', '工具与 MCP', '安全', '记忆', '守护模式']

export function AgentsDialog({ agent, onClose, onSave }: Props) {
  const isEdit = !!agent
  const [tab, setTab] = useState(0)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  // Form state
  const [name, setName] = useState(agent?.name || '')
  const [displayName, setDisplayName] = useState(agent?.display_name || '')
  const [description, setDescription] = useState(agent?.description || '')
  const [apiKey, setApiKey] = useState('')
  const [model, setModel] = useState(agent?.model || 'gpt-4o')
  const [systemPrompt, setSystemPrompt] = useState(agent?.system_prompt || '')
  const [maxTurns, setMaxTurns] = useState(agent?.max_turns || 80)
  const [enabled, setEnabled] = useState(agent?.enabled ?? true)
  const [memoryEnabled, setMemoryEnabled] = useState(agent?.memory_enabled ?? true)
  const [skillAutoLearn, setSkillAutoLearn] = useState(agent?.skill_auto_learn ?? true)
  const [schedulerEnabled, setSchedulerEnabled] = useState(agent?.scheduler_enabled ?? false)
  const [workspaceRoot, setWorkspaceRoot] = useState(agent?.workspace_root || 'agent/workspace')
  const [allowedRoots, setAllowedRoots] = useState((agent?.allowed_roots || ['agent/workspace', 'agent/temp']).join(', '))
  const [deniedPatterns, setDeniedPatterns] = useState((agent?.denied_patterns || ['/etc/', '/var/', '.env']).join(', '))
  const [guardianEnabled, setGuardianEnabled] = useState(agent?.guardian_enabled ?? false)
  const [guardianInterval, setGuardianInterval] = useState(agent?.guardian_interval || 300)
  const [autonomousEnabled, setAutonomousEnabled] = useState(agent?.autonomous_enabled ?? false)

  const handleSave = async () => {
    if (!isEdit && !name.trim()) { setError('名称不能为空'); return }
    if (!isEdit && !apiKey.trim()) { setError('API Key 不能为空'); return }
    if (!model.trim()) { setError('模型不能为空'); return }

    setSaving(true)
    setError('')
    try {
      const payload: any = {
        display_name: displayName || name,
        description,
        model,
        system_prompt: systemPrompt,
        max_turns: maxTurns,
        enabled,
        memory_enabled: memoryEnabled,
        skill_auto_learn: skillAutoLearn,
        scheduler_enabled: schedulerEnabled,
        workspace_root: workspaceRoot,
        allowed_roots: allowedRoots.split(',').map(s => s.trim()).filter(Boolean),
        denied_patterns: deniedPatterns.split(',').map(s => s.trim()).filter(Boolean),
        guardian_enabled: guardianEnabled,
        guardian_interval: guardianInterval,
        autonomous_enabled: autonomousEnabled,
      }
      if (!isEdit) {
        payload.name = name
        payload.api_key = apiKey
      } else if (apiKey.trim()) {
        payload.api_key = apiKey
      }
      await onSave(payload, isEdit)
      onClose()
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '保存失败')
    }
    setSaving(false)
  }

  return (
    <div style={overlayStyle} onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div style={dialogStyle}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 20 }}>
          <h2 style={{ margin: 0, fontSize: 18, color: '#e2e8f0' }}>
            {isEdit ? `编辑 Agent: ${agent?.display_name || agent?.name}` : '新建 Agent'}
          </h2>
          <button onClick={onClose} style={{ background: 'none', border: 'none', color: '#94a3b8', fontSize: 20, cursor: 'pointer' }}>✕</button>
        </div>

        {/* Tabs */}
        <div style={{ display: 'flex', gap: 4, marginBottom: 20, borderBottom: '1px solid #334155', paddingBottom: 0 }}>
          {TABS.map((t, i) => (
            <button
              key={t}
              onClick={() => setTab(i)}
              style={{
                background: 'none', border: 'none', padding: '8px 16px', fontSize: 13, cursor: 'pointer',
                color: tab === i ? '#6366f1' : '#94a3b8',
                borderBottom: tab === i ? '2px solid #6366f1' : '2px solid transparent',
                fontWeight: tab === i ? 600 : 400,
              }}
            >
              {t}
            </button>
          ))}
        </div>

        {error && <div style={{ color: '#ef4444', fontSize: 13, marginBottom: 12 }}>{error}</div>}

        {/* Tab content */}
        <div style={{ minHeight: 300, maxHeight: '60vh', overflowY: 'auto' }}>
          {tab === 0 && (
            <div style={formGrid}>
              {!isEdit && (
                <Field label="名称 *" hint="唯一标识，创建后不可修改">
                  <input value={name} onChange={e => setName(e.target.value)} style={inputStyle} placeholder="my-agent" disabled={isEdit} />
                </Field>
              )}
              <Field label="显示名">
                <input value={displayName} onChange={e => setDisplayName(e.target.value)} style={inputStyle} placeholder="我的 Agent" />
              </Field>
              <Field label="描述">
                <input value={description} onChange={e => setDescription(e.target.value)} style={inputStyle} placeholder="用于代码审查的 Agent" />
              </Field>
              <Field label="API Key *">
                <input value={apiKey} onChange={e => setApiKey(e.target.value)} style={inputStyle} type="password" placeholder={isEdit ? "留空不修改" : "sk-..."} />
              </Field>
              <Field label="模型 *">
                <input value={model} onChange={e => setModel(e.target.value)} style={inputStyle} placeholder="gpt-4o" />
              </Field>
              <Field label="最大轮次">
                <input value={maxTurns} onChange={e => setMaxTurns(Number(e.target.value))} style={inputStyle} type="number" />
              </Field>
              <Field label="系统提示词" fullWidth>
                <textarea value={systemPrompt} onChange={e => setSystemPrompt(e.target.value)} style={{ ...inputStyle, minHeight: 100, resize: 'vertical' } as any} placeholder="You are a helpful assistant..." />
              </Field>
              <Field label="">
                <label style={checkboxLabel}>
                  <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />
                  启用此 Agent
                </label>
              </Field>
            </div>
          )}

          {tab === 1 && (
            <div style={formGrid}>
              <Field label="内置工具" fullWidth hint="所有内置工具默认启用，后续可在 Agent 配置中禁用特定工具">
                <div style={{ fontSize: 13, color: '#94a3b8', lineHeight: 1.8 }}>
                  {['code_run', 'file_read', 'file_write', 'file_patch', 'bbs_post', 'bbs_read',
                    'bbs_reply', 'bbs_claim_task', 'bbs_get_unread', 'memory_update', 'memory_query',
                    'scheduler_create', 'scheduler_list', 'scheduler_cancel', 'scheduler_run_now',
                    'ask_user', 'update_working_checkpoint'].map(t => (
                    <span key={t} style={{
                      display: 'inline-block', background: '#1e293b', border: '1px solid #334155',
                      borderRadius: 4, padding: '2px 8px', margin: '2px 4px', fontSize: 12, color: '#64748b',
                    }}>{t}</span>
                  ))}
                </div>
              </Field>
              <Field label="定时任务" fullWidth>
                <label style={checkboxLabel}>
                  <input type="checkbox" checked={schedulerEnabled} onChange={e => setSchedulerEnabled(e.target.checked)} />
                  启用定时任务调度
                </label>
              </Field>
              <Field label="MCP 服务" fullWidth hint="MCP 市场功能开发中，此处为预留配置">
                <div style={{ fontSize: 13, color: '#64748b', padding: 12, background: '#1e293b', borderRadius: 6, border: '1px solid #334155' }}>
                  MCP 市场功能即将上线，届时可在此配置 MCP 服务
                </div>
              </Field>
            </div>
          )}

          {tab === 2 && (
            <div style={formGrid}>
              <Field label="工作目录">
                <input value={workspaceRoot} onChange={e => setWorkspaceRoot(e.target.value)} style={inputStyle} />
              </Field>
              <Field label="允许路径" hint="逗号分隔">
                <input value={allowedRoots} onChange={e => setAllowedRoots(e.target.value)} style={inputStyle} />
              </Field>
              <Field label="禁止模式" hint="逗号分隔的正则表达式">
                <input value={deniedPatterns} onChange={e => setDeniedPatterns(e.target.value)} style={inputStyle} />
              </Field>
            </div>
          )}

          {tab === 3 && (
            <div style={formGrid}>
              <Field label="">
                <label style={checkboxLabel}>
                  <input type="checkbox" checked={memoryEnabled} onChange={e => setMemoryEnabled(e.target.checked)} />
                  启用记忆系统
                </label>
              </Field>
              <Field label="">
                <label style={checkboxLabel}>
                  <input type="checkbox" checked={skillAutoLearn} onChange={e => setSkillAutoLearn(e.target.checked)} />
                  自动学习技能
                </label>
              </Field>
              {agent?.stats && (
                <Field label="记忆统计" fullWidth>
                  <div style={{ display: 'flex', gap: 24, fontSize: 13, color: '#94a3b8' }}>
                    <span>L1 洞察: <b style={{ color: '#e2e8f0' }}>{agent.stats.insights}</b> 条</span>
                    <span>L2 事实: <b style={{ color: '#e2e8f0' }}>{agent.stats.facts}</b> 条</span>
                    <span>L3 技能: <b style={{ color: '#e2e8f0' }}>{agent.stats.skills}</b> 个</span>
                  </div>
                </Field>
              )}
            </div>
          )}

          {tab === 4 && (
            <div style={formGrid}>
              <Field label="">
                <label style={checkboxLabel}>
                  <input type="checkbox" checked={guardianEnabled} onChange={e => setGuardianEnabled(e.target.checked)} />
                  启用守护模式
                </label>
              </Field>
              <Field label="检查间隔（秒）">
                <input value={guardianInterval} onChange={e => setGuardianInterval(Number(e.target.value))} style={inputStyle} type="number" />
              </Field>
              <Field label="">
                <label style={checkboxLabel}>
                  <input type="checkbox" checked={autonomousEnabled} onChange={e => setAutonomousEnabled(e.target.checked)} />
                  用户离开后自主运行
                </label>
              </Field>
            </div>
          )}
        </div>

        {/* Actions */}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, marginTop: 20, paddingTop: 16, borderTop: '1px solid #334155' }}>
          <button onClick={onClose} style={{ ...btnBase, background: '#374151', color: '#e2e8f0' }}>取消</button>
          <button onClick={handleSave} disabled={saving} style={{ ...btnBase, background: '#6366f1', color: '#fff' }}>
            {saving ? '保存中...' : isEdit ? '保存' : '创建'}
          </button>
        </div>
      </div>
    </div>
  )
}

// ── Helper components ──

function Field({ label, hint, fullWidth, children }: { label: string; hint?: string; fullWidth?: boolean; children: React.ReactNode }) {
  return (
    <div style={{ gridColumn: fullWidth ? '1 / -1' : undefined, marginBottom: 12 }}>
      {label && <label style={{ display: 'block', fontSize: 13, color: '#94a3b8', marginBottom: 4 }}>{label}</label>}
      {children}
      {hint && <div style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>{hint}</div>}
    </div>
  )
}

// ── Styles ──

const overlayStyle: React.CSSProperties = {
  position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.6)',
  display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000,
}

const dialogStyle: React.CSSProperties = {
  background: '#0f172a', border: '1px solid #334155', borderRadius: 16,
  padding: 28, width: 680, maxWidth: '90vw', maxHeight: '90vh', overflow: 'auto',
}

const formGrid: React.CSSProperties = {
  display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0 20px',
}

const inputStyle: React.CSSProperties = {
  width: '100%', background: '#1e293b', border: '1px solid #334155', borderRadius: 6,
  padding: '8px 12px', fontSize: 13, color: '#e2e8f0', outline: 'none', boxSizing: 'border-box',
}

const checkboxLabel: React.CSSProperties = {
  display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, color: '#e2e8f0', cursor: 'pointer',
}

const btnBase: React.CSSProperties = {
  border: 'none', borderRadius: 8, padding: '8px 20px', fontSize: 14, cursor: 'pointer', fontWeight: 500,
}
