import { useState, useEffect, useCallback } from 'react'
import { AdminPage, StatGrid, StatCard } from '../shared/AdminPage'
import { McpServiceDialog } from './McpServiceDialog'
import {
  listMcpServices, deleteMcpService, toggleMcpService, testMcpService, getMcpServiceTools,
  type McpService, type CreateMcpPayload, type UpdateMcpPayload,
} from '../../api/mcp'

const CATEGORIES = ['全部', 'browser', 'search', 'file', 'code', 'media', 'custom']

export function McpMarket() {
  const [services, setServices] = useState<McpService[]>([])
  const [loading, setLoading] = useState(true)
  const [filter, setFilter] = useState('全部')
  const [dialogOpen, setDialogOpen] = useState(false)
  const [editing, setEditing] = useState<McpService | null>(null)
  const [detailService, setDetailService] = useState<McpService | null>(null)
  const [detailTools, setDetailTools] = useState<string[]>([])
  const [testing, setTesting] = useState<number | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const data = await listMcpServices()
      setServices(data)
    } catch { setServices([]) }
    setLoading(false)
  }, [])

  useEffect(() => { load() }, [load])

  const filtered = filter === '全部' ? services : (Array.isArray(services) ? services : []).filter(s => s.category === filter)

  const handleCreate = () => { setEditing(null); setDialogOpen(true) }

  const handleSave = async (payload: CreateMcpPayload | UpdateMcpPayload, isEdit: boolean) => {
    if (isEdit && editing) {
      await (await import('../../api/mcp')).updateMcpService(editing.id, payload as UpdateMcpPayload)
    } else {
      await (await import('../../api/mcp')).createMcpService(payload as CreateMcpPayload)
    }
    await load()
  }

  const handleTest = async (id: number) => {
    setTesting(id)
    try {
      const result = await testMcpService(id)
      alert(result.ok ? `连接成功: ${result.message}` : `连接失败: ${result.error}`)
    } catch (e: any) {
      alert(`测试失败: ${e?.message}`)
    }
    setTesting(null)
  }

  const handleShowTools = async (svc: McpService) => {
    setDetailService(svc)
    setDetailTools([])
    try {
      const tools = await getMcpServiceTools(svc.id)
      setDetailTools(tools.map(t => t.name))
    } catch {
      setDetailTools([])
    }
  }

  const handleDelete = async (id: number, builtin: boolean) => {
    if (builtin) { alert('内置服务不可删除'); return }
    if (!confirm('删除此 MCP 服务？')) return
    await deleteMcpService(id)
    await load()
  }

  const enabledCount = services.filter(s => s.enabled).length
  const builtinCount = services.filter(s => s.builtin).length

  return (
    <AdminPage
      title="MCP 市场"
      description="管理和浏览可用的 MCP 服务，Agent 通过 MCP 协议接入外部能力"
      actions={
        <button onClick={handleCreate} style={btn('#10b981')}>+ 注册自定义 MCP</button>
      }
    >
      <StatGrid columns={4}>
        <StatCard label="总服务" value={services.length} tone="green" />
        <StatCard label="已启用" value={enabledCount} tone="green" />
        <StatCard label="内置" value={builtinCount} tone="blue" />
        <StatCard label="自定义" value={services.length - builtinCount} tone="yellow" />
      </StatGrid>

      {/* 分类筛选 */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 20, flexWrap: 'wrap' }}>
        {CATEGORIES.map(c => (
          <button
            key={c}
            onClick={() => setFilter(c)}
            style={{
              background: filter === c ? '#10b981' : '#1e293b',
              color: filter === c ? '#fff' : '#94a3b8',
              border: '1px solid #334155', borderRadius: 8,
              padding: '6px 14px', fontSize: 13, cursor: 'pointer',
            }}
          >
            {c === 'browser' ? '浏览器' : c === 'search' ? '搜索' : c === 'file' ? '文件' : c === 'code' ? '代码' : c === 'media' ? '媒体' : c === 'custom' ? '自定义' : '全部'}
          </button>
        ))}
      </div>

      {loading ? (
        <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>加载中...</div>
      ) : filtered.length === 0 ? (
        <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>暂无 MCP 服务</div>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(300px, 1fr))', gap: 16 }}>
          {filtered.map(svc => (
            <div key={svc.id} style={card}>
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, marginBottom: 12 }}>
                <div style={{
                  width: 40, height: 40, borderRadius: 10,
                  background: svc.builtin ? 'linear-gradient(135deg, #6366f1, #8b5cf6)' : '#374151',
                  display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 20,
                }}>
                  {categoryEmoji(svc.category)}
                </div>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontWeight: 600, fontSize: 15, color: '#e2e8f0', display: 'flex', alignItems: 'center', gap: 6 }}>
                    {svc.display_name || svc.name}
                    {svc.builtin && <span style={{ fontSize: 10, padding: '1px 6px', borderRadius: 8, background: 'rgba(99,102,241,0.2)', color: '#818cf8' }}>内置</span>}
                  </div>
                  <div style={{ fontSize: 12, color: '#64748b' }}>
                    {svc.version && <span>v{svc.version}</span>}
                    {svc.author && <span> · {svc.author}</span>}
                  </div>
                </div>
              </div>

              <div style={{ fontSize: 13, color: '#94a3b8', marginBottom: 12, lineHeight: 1.4, minHeight: 36, overflow: 'hidden' }}>
                {svc.description || '暂无描述'}
              </div>

              <div style={{ display: 'flex', gap: 12, marginBottom: 12, fontSize: 12, color: '#64748b' }}>
                <span>传输: <b style={{ color: '#e2e8f0' }}>{svc.transport}</b></span>
                <span>工具: <b style={{ color: '#e2e8f0' }}>{svc.tools_cache?.length || 0}</b></span>
              </div>

              <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                <button onClick={() => handleShowTools(svc)} style={btnSm('#3b82f6')}>查看工具</button>
                <button onClick={() => handleTest(svc.id)} disabled={testing === svc.id} style={btnSm('#10b981')}>
                  {testing === svc.id ? '测试中...' : '测试连接'}
                </button>
                <button onClick={() => { setEditing(svc); setDialogOpen(true) }} style={btnSm('#6366f1')}>编辑</button>
                <button onClick={() => toggleMcpService(svc.id).then(load)} style={btnSm(svc.enabled ? '#f59e0b' : '#22c55e')}>
                  {svc.enabled ? '禁用' : '启用'}
                </button>
                {!svc.builtin && (
                  <button onClick={() => handleDelete(svc.id, svc.builtin)} style={btnSm('#ef4444')}>删除</button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      {dialogOpen && (
        <McpServiceDialog
          service={editing}
          onClose={() => setDialogOpen(false)}
          onSave={handleSave}
        />
      )}

      {/* 工具详情弹窗 */}
      {detailService && (
        <div style={overlay} onClick={(e) => e.target === e.currentTarget && setDetailService(null)}>
          <div style={{ ...card, width: 480, maxWidth: '90vw' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
              <h3 style={{ margin: 0, color: '#e2e8f0', fontSize: 16 }}>{detailService.display_name} — 提供的工具</h3>
              <button onClick={() => setDetailService(null)} style={{ background: 'none', border: 'none', color: '#94a3b8', cursor: 'pointer', fontSize: 18 }}>✕</button>
            </div>
            {detailTools.length === 0 ? (
              <div style={{ padding: 20, textAlign: 'center', color: '#64748b' }}>暂无工具数据</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {detailTools.map(name => (
                  <div key={name} style={{ padding: '8px 12px', background: '#1e293b', borderRadius: 6, fontSize: 13, color: '#e2e8f0', fontFamily: 'monospace' }}>
                    {name}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </AdminPage>
  )
}

function categoryEmoji(cat: string): string {
  const map: Record<string, string> = {
    browser: '🌐', search: '🔍', file: '📁', code: '💻', media: '🖼️', custom: '🧩',
  }
  return map[cat] || '🧩'
}

// ── Styles ──

const card: React.CSSProperties = {
  background: '#1e293b', border: '1px solid #334155', borderRadius: 12, padding: 20,
}

const overlay: React.CSSProperties = {
  position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.6)',
  display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000,
}

function btn(bg: string): React.CSSProperties {
  return { background: bg, color: '#fff', border: 'none', borderRadius: 8, padding: '8px 16px', fontSize: 14, cursor: 'pointer', fontWeight: 500 }
}

function btnSm(bg: string): React.CSSProperties {
  return { background: bg, color: '#fff', border: 'none', borderRadius: 6, padding: '4px 10px', fontSize: 12, cursor: 'pointer' }
}
