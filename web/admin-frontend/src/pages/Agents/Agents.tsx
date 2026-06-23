import { useState, useEffect, useCallback } from 'react'
import { AdminPage, StatGrid, StatCard } from '../shared/AdminPage'
import { AgentsDialog } from './AgentsDialog'
import {
  listAgents, createAgent, updateAgent, deleteAgent, toggleAgent,
  type AgentInstance, type CreateAgentPayload, type UpdateAgentPayload,
} from '../../api/agent'

export function Agents() {
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [loading, setLoading] = useState(true)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editingAgent, setEditingAgent] = useState<AgentInstance | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const data = await listAgents()
      // Load stats for each agent
      const withStats = await Promise.all(
        data.map(async (a) => {
          try {
            const detail = await (await import('../../api/agent')).getAgent(a.id)
            return { ...a, stats: detail.stats }
          } catch { return a }
        })
      )
      setAgents(withStats)
    } catch { setAgents([]) }
    setLoading(false)
  }, [])

  useEffect(() => { load() }, [load])

  const handleCreate = () => {
    setEditingAgent(null)
    setDialogOpen(true)
  }

  const handleEdit = (agent: AgentInstance) => {
    setEditingAgent(agent)
    setDialogOpen(true)
  }

  const handleSave = async (payload: CreateAgentPayload | UpdateAgentPayload, isEdit: boolean) => {
    if (isEdit && editingAgent) {
      await updateAgent(editingAgent.id, payload as UpdateAgentPayload)
    } else {
      await createAgent(payload as CreateAgentPayload)
    }
    await load()
  }

  const handleDelete = async (id: number) => {
    if (!confirm('Delete this agent? All associated data will be removed.')) return
    await deleteAgent(id)
    await load()
  }

  const handleToggle = async (id: number) => {
    await toggleAgent(id)
    await load()
  }

  const totalConversations = agents.reduce((s, a) => s + (a.stats?.conversations || 0), 0)
  const totalInsights = agents.reduce((s, a) => s + (a.stats?.insights || 0), 0)
  const enabledCount = agents.filter(a => a.enabled).length

  return (
    <AdminPage
      title="Agent 管理"
      description="管理和配置你的 AI Agent 实例"
      actions={
        <button onClick={handleCreate} style={btnStyle('#6366f1')}>+ 新建 Agent</button>
      }
    >
      <StatGrid columns={4}>
        <StatCard label="总 Agent" value={agents.length} tone="blue" />
        <StatCard label="已启用" value={enabledCount} tone="green" />
        <StatCard label="总对话" value={totalConversations} tone="default" />
        <StatCard label="总记忆条目" value={totalInsights} tone="yellow" />
      </StatGrid>

      {loading ? (
        <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>加载中...</div>
      ) : agents.length === 0 ? (
        <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>
          暂无 Agent，点击上方按钮创建
        </div>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(340px, 1fr))', gap: 16 }}>
          {agents.map(agent => (
            <div key={agent.id} style={cardStyle}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 12 }}>
                <div style={{
                  width: 36, height: 36, borderRadius: 8,
                  background: agent.enabled ? 'linear-gradient(135deg, #6366f1, #8b5cf6)' : '#374151',
                  display: 'flex', alignItems: 'center', justifyContent: 'center',
                  fontSize: 18, color: '#fff',
                }}>
                  {agent.display_name?.[0] || agent.name[0]}
                </div>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontWeight: 600, fontSize: 15, color: '#e2e8f0', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {agent.display_name || agent.name}
                  </div>
                  <div style={{ fontSize: 12, color: '#64748b' }}>{agent.model}</div>
                </div>
                <span style={{
                  fontSize: 11, padding: '2px 8px', borderRadius: 10,
                  background: agent.enabled ? 'rgba(34,197,94,0.15)' : 'rgba(239,68,68,0.15)',
                  color: agent.enabled ? '#22c55e' : '#ef4444',
                }}>
                  {agent.enabled ? '启用' : '禁用'}
                </span>
              </div>

              {agent.description && (
                <div style={{ fontSize: 13, color: '#94a3b8', marginBottom: 12, lineHeight: 1.4, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {agent.description}
                </div>
              )}

              <div style={{ display: 'flex', gap: 16, marginBottom: 12, fontSize: 12, color: '#64748b' }}>
                <span>对话: <b style={{ color: '#e2e8f0' }}>{agent.stats?.conversations || 0}</b></span>
                <span>记忆: <b style={{ color: '#e2e8f0' }}>{agent.stats?.insights || 0}</b></span>
                <span>技能: <b style={{ color: '#e2e8f0' }}>{agent.stats?.skills || 0}</b></span>
                <span>定时: <b style={{ color: '#e2e8f0' }}>{agent.stats?.scheduled_tasks || 0}</b></span>
              </div>

              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                <button onClick={() => handleEdit(agent)} style={btnSmall('#6366f1')}>编辑</button>
                <button onClick={() => handleToggle(agent.id)} style={btnSmall(agent.enabled ? '#f59e0b' : '#22c55e')}>
                  {agent.enabled ? '禁用' : '启用'}
                </button>
                <button onClick={() => handleDelete(agent.id)} style={btnSmall('#ef4444')} disabled={agent.id === 1}>
                  删除
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {dialogOpen && (
        <AgentsDialog
          agent={editingAgent}
          onClose={() => setDialogOpen(false)}
          onSave={handleSave}
        />
      )}
    </AdminPage>
  )
}

// ── Inline styles ──

const cardStyle: React.CSSProperties = {
  background: '#1e293b',
  border: '1px solid #334155',
  borderRadius: 12,
  padding: 20,
}

function btnStyle(bg: string): React.CSSProperties {
  return {
    background: bg, color: '#fff', border: 'none', borderRadius: 8,
    padding: '8px 16px', fontSize: 14, cursor: 'pointer', fontWeight: 500,
  }
}

function btnSmall(bg: string): React.CSSProperties {
  return {
    background: bg, color: '#fff', border: 'none', borderRadius: 6,
    padding: '4px 12px', fontSize: 12, cursor: 'pointer',
  }
}
