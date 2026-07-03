import { useState, useEffect, useCallback, useMemo } from 'react'
import { AdminPage, StatGrid, StatCard } from '../shared/AdminPage'
import { McpServiceDialog } from './McpServiceDialog'
import {
  listMcpServices, listMcpCatalog, deleteMcpService, startMcpService, stopMcpService,
  testMcpService, getMcpServiceTools, listMcpEnvVars, saveMcpEnvVars, getMcpClientConfig,
  type McpService, type CreateMcpPayload, type UpdateMcpPayload, type McpTool, type McpEnvVar, type McpClientConfig,
} from '../../api/mcp'

const CATEGORIES = ['全部', 'browser', 'search', 'file', 'code', 'media', 'custom'] as const

const SOURCE_LABELS: Record<string, { label: string; color: string }> = {
  system: { label: '系统内置', color: '#38bdf8' },
  official: { label: '官方', color: '#22d3ee' },
  smithery: { label: 'Smithery', color: '#a78bfa' },
  'mcp.so': { label: 'mcp.so', color: '#f59e0b' },
  community: { label: '社区', color: '#94a3b8' },
  catalog: { label: '内置目录', color: '#818cf8' },
}

type Tab = 'installed' | 'catalog'

export function McpMarket() {
  const [tab, setTab] = useState<Tab>('installed')
  const [services, setServices] = useState<McpService[]>([])
  const [catalog, setCatalog] = useState<McpService[]>([])
  const [loading, setLoading] = useState(true)
  const [filter, setFilter] = useState<typeof CATEGORIES[number]>('全部')
  const [sourceFilter, setSourceFilter] = useState<string>('全部')

  const [dialogOpen, setDialogOpen] = useState(false)
  const [editing, setEditing] = useState<McpService | null>(null)
  const [installing, setInstalling] = useState<McpService | null>(null)
  const [detailService, setDetailService] = useState<McpService | null>(null)
  const [detailTools, setDetailTools] = useState<McpTool[]>([])
  const [testing, setTesting] = useState<number | null>(null)
  const [manage, setManage] = useState<McpService | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [svc, cat] = await Promise.all([listMcpServices().catch(() => []), listMcpCatalog().catch(() => [])])
      setServices(svc)
      setCatalog(cat)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { load() }, [load])

  const installedNames = useMemo(() => new Set(services.map(s => s.name)), [services])

  const filteredInstalled = useMemo(() => {
    if (filter === '全部') return services
    return services.filter(s => s.category === filter)
  }, [services, filter])

  const filteredCatalog = useMemo(() => {
    let items = catalog
    if (sourceFilter !== '全部') items = items.filter(s => (s.source || 'catalog') === sourceFilter)
    if (filter !== '全部') items = items.filter(s => s.category === filter)
    return items
  }, [catalog, filter, sourceFilter])

  const sourceOptions = useMemo(() => {
    const set = new Set<string>()
    catalog.forEach(s => set.add(s.source || 'catalog'))
    return ['全部', ...Array.from(set)]
  }, [catalog])

  const handleCreate = () => { setEditing(null); setInstalling(null); setDialogOpen(true) }

  const handleInstallFromCatalog = (svc: McpService) => { setEditing(null); setInstalling(svc); setDialogOpen(true) }
  const handleEdit = (svc: McpService) => { setEditing(svc); setInstalling(null); setDialogOpen(true) }

  const handleSave = async (payload: CreateMcpPayload | UpdateMcpPayload, isEdit: boolean) => {
    if (isEdit && editing) {
      await (await import('../../api/mcp')).updateMcpService(editing.id, payload as UpdateMcpPayload)
    } else {
      await (await import('../../api/mcp')).createMcpService({ ...(payload as CreateMcpPayload), template: false })
    }
    await load()
    if (!isEdit) setTab('installed')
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
      setDetailTools(tools)
    } catch {
      setDetailTools([])
    }
  }

  const handleManage = (svc: McpService) => { setManage(svc) }

  const handleDelete = async (id: number, builtin: boolean) => {
    if (builtin) { alert('内置服务不可删除'); return }
    if (!confirm('删除此 MCP 服务？')) return
    await deleteMcpService(id)
    await load()
  }

  const enabledCount = services.filter(s => s.enabled).length
  const builtinCount = services.filter(s => s.builtin && !s.template).length
  const installedCount = services.length - builtinCount

  return (
    <AdminPage
      title="MCP 市场"
      description="浏览和管理 MCP（Model Context Protocol）服务。Agent 通过 MCP 接入外部能力：浏览器、文件系统、数据库、搜索、代码工具，自定义 MCP 也能一键接入。"
      actions={
        <button onClick={handleCreate} style={btn('#10b981')}>+ 注册自定义 MCP</button>
      }
    >
      {/* 统计 */}
      <StatGrid columns={4}>
        <StatCard label="内置已部署" value={builtinCount} tone="blue" />
        <StatCard label="我的自定义" value={installedCount} tone="yellow" />
        <StatCard label="已启用" value={enabledCount} tone="green" />
        <StatCard label="市场可安装" value={catalog.length} tone="default" />
      </StatGrid>

      {/* Tab 切换 */}
      <div style={tabBar}>
        <TabButton active={tab === 'installed'} onClick={() => setTab('installed')}>已安装（{services.length}）</TabButton>
        <TabButton active={tab === 'catalog'} onClick={() => setTab('catalog')}>市场可安装（{catalog.length}）</TabButton>
      </div>

      {/* 分类筛选 */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 16, flexWrap: 'wrap', alignItems: 'center' }}>
        {CATEGORIES.map(c => (
          <FilterButton key={c} active={filter === c} onClick={() => setFilter(c)}>
            {categoryLabel(c)}
          </FilterButton>
        ))}
        {tab === 'catalog' && (
          <>
            <span style={{ width: 1, height: 22, background: '#334155', margin: '0 4px' }} />
            {sourceOptions.map(src => (
              <FilterButton key={src} active={sourceFilter === src} onClick={() => setSourceFilter(src)}>
                {src === '全部' ? '全部来源' : (SOURCE_LABELS[src]?.label || src)}
              </FilterButton>
            ))}
          </>
        )}
      </div>

      {loading ? (
        <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>加载中...</div>
      ) : tab === 'installed' ? (
        <InstalledGrid
          services={filteredInstalled}
          detailService={detailService}
          detailTools={detailTools}
          testing={testing}
          onShowTools={handleShowTools}
          onTest={handleTest}
          onEdit={handleEdit}
          onManage={handleManage}
          onDelete={handleDelete}
          onCloseDetail={() => setDetailService(null)}
        />
      ) : filteredCatalog.length === 0 ? (
        <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8' }}>该来源/分类下没有可选模板</div>
      ) : (
        <CatalogGrid
          items={filteredCatalog}
          installedNames={installedNames}
          onInstall={handleInstallFromCatalog}
        />
      )}

      {/* 注册/编辑/安装 dialog */}
      <McpServiceDialog
        service={editing}
        template={installing}
        open={dialogOpen}
        onClose={() => { setDialogOpen(false); setEditing(null); setInstalling(null) }}
        onSave={handleSave}
      />

      {/* MCP 管理 dialog：启停 / 环境变量 / 客户端连接配置 */}
      <McpManageDialog
        service={manage}
        onClose={() => setManage(null)}
        onChanged={load}
      />
    </AdminPage>
  )
}

// =============================================================================
// 子组件：已安装卡片网格
// =============================================================================

function InstalledGrid({
  services, detailService, detailTools, testing,
  onShowTools, onTest, onEdit, onManage, onDelete, onCloseDetail,
}: {
  services: McpService[]
  detailService: McpService | null
  detailTools: McpTool[]
  testing: number | null
  onShowTools: (svc: McpService) => void
  onTest: (id: number) => void
  onEdit: (svc: McpService) => void
  onManage: (svc: McpService) => void
  onDelete: (id: number, builtin: boolean) => void
  onCloseDetail: () => void
}) {
  if (services.length === 0) {
    return (
      <div style={{ padding: 40, textAlign: 'center', color: '#94a3b8', background: '#1e293b', borderRadius: 12, border: '1px dashed #334155' }}>
        你还没有安装任何 MCP 服务。
        <br />
        点右上角「+ 注册自定义 MCP」或在「市场可安装」里挑一个。
      </div>
    )
  }
  return (
    <>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: 16 }}>
        {services.map(svc => (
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
                  <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{svc.display_name || svc.name}</span>
                  {svc.builtin && <span style={{ fontSize: 10, padding: '1px 6px', borderRadius: 8, background: 'rgba(99,102,241,0.2)', color: '#818cf8' }}>内置</span>}
                  {svc.source === 'system' && <span style={{ fontSize: 10, padding: '1px 6px', borderRadius: 8, background: 'rgba(56,189,248,0.15)', color: '#38bdf8' }}>系统</span>}
                  {!svc.enabled && <span style={{ fontSize: 10, padding: '1px 6px', borderRadius: 8, background: 'rgba(148,163,184,0.15)', color: '#94a3b8' }}>已停用</span>}
                </div>
                <div style={{ fontSize: 12, color: '#64748b', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {svc.version && <span>v{svc.version}</span>}
                  {svc.author && <span> · {svc.author}</span>}
                  <span> · {svc.transport}</span>
                </div>
              </div>
            </div>

            <div style={{ fontSize: 13, color: '#94a3b8', marginBottom: 12, lineHeight: 1.45, minHeight: 38, maxHeight: 56, overflow: 'hidden' }}>
              {svc.description || '暂无描述'}
            </div>

            <div style={{ display: 'flex', gap: 12, marginBottom: 12, fontSize: 12, color: '#64748b' }}>
              <span>传输: <b style={{ color: '#e2e8f0' }}>{svc.transport}</b></span>
              <span>工具: <b style={{ color: '#e2e8f0' }}>{svc.tools_cache?.length || 0}</b></span>
              <span>状态: <b style={{ color: runtimeStatusColor(svc.runtime_status) }}>{runtimeStatusLabel(svc.runtime_status)}</b></span>
              {svc.source && svc.source !== 'official' && <span>来源: <b style={{ color: '#e2e8f0' }}>{SOURCE_LABELS[svc.source]?.label || svc.source}</b></span>}
            </div>

            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
              <button onClick={() => onManage(svc)} style={btnSm('#0ea5e9')}>管理</button>
              <button onClick={() => onShowTools(svc)} style={btnSm('#3b82f6')}>查看工具</button>
              <button onClick={() => onTest(svc.id)} disabled={testing === svc.id} style={btnSm('#10b981')}>
                {testing === svc.id ? '测试中...' : '测试连接'}
              </button>
              <button onClick={() => onEdit(svc)} style={btnSm('#6366f1')}>编辑</button>
              {!svc.builtin && (
                <button onClick={() => onDelete(svc.id, svc.builtin)} style={btnSm('#ef4444')}>删除</button>
              )}
            </div>
          </div>
        ))}
      </div>

      {detailService && (
        <div style={overlay} onClick={(e) => e.target === e.currentTarget && onCloseDetail()}>
          <div style={{ ...card, width: 640, maxWidth: '92vw' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
              <h3 style={{ margin: 0, color: '#e2e8f0', fontSize: 16 }}>{detailService.display_name} — 提供的工具</h3>
              <button onClick={onCloseDetail} style={{ background: 'none', border: 'none', color: '#94a3b8', cursor: 'pointer', fontSize: 18 }}>✕</button>
            </div>
            {detailTools.length === 0 ? (
              <div style={{ padding: 24, textAlign: 'center', color: '#64748b', background: '#0f172a', borderRadius: 8 }}>
                暂无工具数据。先点「测试连接」激活服务再来查看。
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {detailTools.map(t => (
                  <div key={t.name} style={{ padding: '10px 12px', background: '#0f172a', borderRadius: 8, border: '1px solid #334155' }}>
                    <div style={{ fontFamily: 'monospace', color: '#e2e8f0', fontSize: 13, marginBottom: 4 }}>
                      {detailService.name}__{t.name}
                    </div>
                    <div style={{ fontSize: 12, color: '#94a3b8' }}>{t.description || '（无描述）'}</div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}
    </>
  )
}

// =============================================================================
// 子组件：市场可安装卡片网格
// =============================================================================

function CatalogGrid({ items, installedNames, onInstall }: {
  items: McpService[]
  installedNames: Set<string>
  onInstall: (svc: McpService) => void
}) {
  const grouped = useMemo(() => {
    const map = new Map<string, McpService[]>()
    items.forEach(s => {
      const src = s.source || 'catalog'
      if (!map.has(src)) map.set(src, [])
      map.get(src)!.push(s)
    })
    return Array.from(map.entries())
  }, [items])

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 22 }}>
      {grouped.map(([src, list]) => {
        const meta = SOURCE_LABELS[src] || { label: src, color: '#94a3b8' }
        return (
          <div key={src}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
              <span style={{
                fontSize: 12, fontWeight: 600, padding: '3px 10px', borderRadius: 999,
                background: `${meta.color}26`, color: meta.color, border: `1px solid ${meta.color}55`,
              }}>
                {meta.label}
              </span>
              <span style={{ fontSize: 12, color: '#64748b' }}>{list.length} 个服务</span>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: 14 }}>
              {list.map(svc => {
                const installed = installedNames.has(svc.name)
                return (
                  <div key={svc.id} style={{ ...card, opacity: installed ? 0.7 : 1, borderStyle: installed ? 'dashed' : 'solid' }}>
                    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, marginBottom: 10 }}>
                      <div style={{
                        width: 38, height: 38, borderRadius: 10, background: '#1e3a8a',
                        display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 18,
                      }}>
                        {categoryEmoji(svc.category)}
                      </div>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ fontWeight: 600, fontSize: 14, color: '#e2e8f0', display: 'flex', alignItems: 'center', gap: 6 }}>
                          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{svc.display_name || svc.name}</span>
                          {installed && <span style={{ fontSize: 10, padding: '1px 6px', borderRadius: 8, background: 'rgba(16,185,129,0.15)', color: '#10b981' }}>已安装</span>}
                        </div>
                        <div style={{ fontSize: 11, color: '#64748b' }}>{svc.version && <span>v{svc.version}</span>}{svc.author && <span> · {svc.author}</span>}</div>
                      </div>
                    </div>

                    <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 10, lineHeight: 1.45, minHeight: 50, maxHeight: 64, overflow: 'hidden' }}>
                      {svc.description || '暂无描述'}
                    </div>

                    {svc.docs_url && (
                      <a href={svc.docs_url} target="_blank" rel="noreferrer" style={{ fontSize: 11, color: '#818cf8', marginBottom: 10, display: 'inline-block' }}>
                        文档 ↗
                      </a>
                    )}

                    <div style={{ display: 'flex', gap: 6, marginTop: 'auto' }}>
                      <button
                        onClick={() => !installed && onInstall(svc)}
                        disabled={installed}
                        style={{ ...(installed ? btnSm('#475569') : btnSm('#10b981')), cursor: installed ? 'not-allowed' : 'pointer' }}
                      >
                        {installed ? '已安装' : '一键安装'}
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        )
      })}
    </div>
  )
}

// =============================================================================
// 子组件：MCP 管理弹层
// =============================================================================

function McpManageDialog({ service, onClose, onChanged }: {
  service: McpService | null
  onClose: () => void
  onChanged: () => void
}) {
  const [envVars, setEnvVars] = useState<McpEnvVar[]>([])
  const [clientConfig, setClientConfig] = useState<McpClientConfig | null>(null)
  const [tools, setTools] = useState<McpTool[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!service) return
    setError(null)
    setEnvVars([])
    setClientConfig(null)
    setTools([])
    Promise.all([
      listMcpEnvVars(service.id).then(setEnvVars).catch(() => setEnvVars([])),
      getMcpClientConfig(service.id).then(setClientConfig).catch(() => setClientConfig(null)),
      getMcpServiceTools(service.id).then(setTools).catch(() => setTools([])),
    ])
  }, [service])

  if (!service) return null

  const updateEnv = (idx: number, patch: Partial<McpEnvVar>) => {
    setEnvVars(vars => vars.map((v, i) => i === idx ? { ...v, ...patch } : v))
  }

  const saveEnv = async () => {
    setBusy(true); setError(null)
    try {
      const saved = await saveMcpEnvVars(service.id, envVars.filter(v => v.key.trim()))
      setEnvVars(saved)
      alert('环境变量已保存')
    } catch (e: any) {
      setError(e?.message || '保存环境变量失败')
    } finally { setBusy(false) }
  }

  const start = async () => {
    setBusy(true); setError(null)
    try {
      await startMcpService(service.id)
      await onChanged()
      alert('MCP 已启动')
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '启动失败')
    } finally { setBusy(false) }
  }

  const stop = async () => {
    setBusy(true); setError(null)
    try {
      await stopMcpService(service.id)
      await onChanged()
      alert('MCP 已关闭')
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '关闭失败')
    } finally { setBusy(false) }
  }

  const copyConfig = async () => {
    if (!clientConfig) return
    const text = JSON.stringify(clientConfig.configs.claude_desktop || clientConfig.configs.generic, null, 2)
    await navigator.clipboard.writeText(text)
    alert('客户端配置已复制')
  }

  return (
    <div style={overlay} onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div style={{ ...card, width: 820, maxWidth: '94vw', maxHeight: '90vh', overflow: 'auto' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 16 }}>
          <div>
            <h3 style={{ margin: 0, color: '#e2e8f0', fontSize: 17 }}>{service.display_name || service.name} — MCP 管理</h3>
            <div style={{ fontSize: 12, color: '#94a3b8', marginTop: 4 }}>
              状态: <b style={{ color: runtimeStatusColor(service.runtime_status) }}>{runtimeStatusLabel(service.runtime_status)}</b>
              {service.runtime_last_error ? <span style={{ color: '#ef4444' }}> · {service.runtime_last_error}</span> : null}
            </div>
          </div>
          <button onClick={onClose} style={{ background: 'none', border: 'none', color: '#94a3b8', cursor: 'pointer', fontSize: 18 }}>✕</button>
        </div>

        {error && <div style={{ padding: 10, background: 'rgba(239,68,68,0.12)', border: '1px solid rgba(239,68,68,0.35)', color: '#fecaca', borderRadius: 8, marginBottom: 12 }}>{error}</div>}

        <div style={{ display: 'flex', gap: 8, marginBottom: 18, flexWrap: 'wrap' }}>
          <button disabled={busy} onClick={start} style={btnSm('#22c55e')}>启动</button>
          <button disabled={busy} onClick={stop} style={btnSm('#f59e0b')}>关闭</button>
          <button disabled={busy} onClick={copyConfig} style={btnSm('#3b82f6')}>复制客户端配置</button>
        </div>

        <div style={manageSection}>
          <h4 style={manageTitle}>环境变量</h4>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {envVars.map((v, idx) => (
              <div key={idx} style={{ display: 'grid', gridTemplateColumns: '1fr 1.4fr 90px 1.2fr 34px', gap: 8 }}>
                <input value={v.key} placeholder="KEY" onChange={e => updateEnv(idx, { key: e.target.value })} style={inputStyle} />
                <input value={v.value} placeholder={v.masked ? '已脱敏，留空保存会清空' : 'value'} type={v.secret ? 'password' : 'text'} onChange={e => updateEnv(idx, { value: e.target.value, masked: false })} style={inputStyle} />
                <label style={{ color: '#94a3b8', fontSize: 12, display: 'flex', alignItems: 'center', gap: 5 }}>
                  <input type="checkbox" checked={v.secret} onChange={e => updateEnv(idx, { secret: e.target.checked })} /> secret
                </label>
                <input value={v.description || ''} placeholder="说明" onChange={e => updateEnv(idx, { description: e.target.value })} style={inputStyle} />
                <button onClick={() => setEnvVars(vars => vars.filter((_, i) => i !== idx))} style={btnSm('#ef4444')}>×</button>
              </div>
            ))}
          </div>
          <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
            <button onClick={() => setEnvVars(vars => [...vars, { key: '', value: '', secret: false, description: '' }])} style={btnSm('#475569')}>+ 添加变量</button>
            <button disabled={busy} onClick={saveEnv} style={btnSm('#10b981')}>保存环境变量</button>
          </div>
        </div>

        <div style={manageSection}>
          <h4 style={manageTitle}>第三方客户端连接配置</h4>
          <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 8 }}>SSE URL</div>
          <pre style={codeBlock}>{clientConfig?.sse_url || '加载中...'}</pre>
          <div style={{ fontSize: 12, color: '#94a3b8', margin: '10px 0 8px' }}>Claude Desktop / Cursor 配置片段</div>
          <pre style={codeBlock}>{clientConfig ? JSON.stringify(clientConfig.configs.claude_desktop, null, 2) : '加载中...'}</pre>
        </div>

        <div style={manageSection}>
          <h4 style={manageTitle}>工具列表</h4>
          {tools.length === 0 ? <div style={{ color: '#64748b', fontSize: 13 }}>暂无工具数据。启动后刷新可查看。</div> : (
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))', gap: 8 }}>
              {tools.map(t => <div key={t.name} style={{ background: '#0f172a', border: '1px solid #334155', borderRadius: 8, padding: 10 }}>
                <div style={{ color: '#e2e8f0', fontFamily: 'monospace', fontSize: 12 }}>{t.name}</div>
                <div style={{ color: '#94a3b8', fontSize: 12, marginTop: 4 }}>{t.description || '（无描述）'}</div>
              </div>)}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

// =============================================================================
// 小组件
// =============================================================================

function TabButton({ active, children, onClick }: { active: boolean; children: React.ReactNode; onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      style={{
        padding: '8px 16px', fontSize: 14, fontWeight: 500,
        background: active ? '#1e293b' : 'transparent', color: active ? '#10b981' : '#94a3b8',
        border: 'none', borderBottom: active ? '2px solid #10b981' : '2px solid transparent',
        cursor: 'pointer',
      }}
    >
      {children}
    </button>
  )
}

function FilterButton({ active, children, onClick }: { active: boolean; children: React.ReactNode; onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      style={{
        background: active ? '#10b981' : '#1e293b',
        color: active ? '#fff' : '#94a3b8',
        border: '1px solid #334155', borderRadius: 8,
        padding: '5px 12px', fontSize: 12, cursor: 'pointer',
      }}
    >
      {children}
    </button>
  )
}

function categoryEmoji(cat: string): string {
  const map: Record<string, string> = {
    browser: '🌐', search: '🔍', file: '📁', code: '💻', media: '🖼️', custom: '🧩',
  }
  return map[cat] || '🧩'
}

function categoryLabel(c: typeof CATEGORIES[number]): string {
  return ({
    '全部': '全部', browser: '浏览器', search: '搜索', file: '文件', code: '代码', media: '媒体', custom: '自定义',
  } as Record<string, string>)[c] || c
}

function runtimeStatusLabel(status?: string | null): string {
  return ({ loaded: '运行中', stopped: '已停止', error: '异常', restarting: '重启中' } as Record<string, string>)[status || ''] || '未启动'
}

function runtimeStatusColor(status?: string | null): string {
  return ({ loaded: '#22c55e', stopped: '#94a3b8', error: '#ef4444', restarting: '#f59e0b' } as Record<string, string>)[status || ''] || '#94a3b8'
}

// =============================================================================
// 样式
// =============================================================================

const card: React.CSSProperties = {
  background: '#1e293b', border: '1px solid #334155', borderRadius: 12, padding: 18,
  display: 'flex', flexDirection: 'column',
}

const overlay: React.CSSProperties = {
  position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.6)',
  display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000,
}

const tabBar: React.CSSProperties = {
  display: 'flex', gap: 4, borderBottom: '1px solid #334155', marginBottom: 18, marginTop: 18,
}

const manageSection: React.CSSProperties = {
  background: '#111827', border: '1px solid #334155', borderRadius: 10, padding: 14, marginTop: 14,
}

const manageTitle: React.CSSProperties = {
  margin: '0 0 10px', color: '#e2e8f0', fontSize: 14,
}

const inputStyle: React.CSSProperties = {
  background: '#0f172a', border: '1px solid #334155', borderRadius: 6, padding: '7px 9px', color: '#e2e8f0', fontSize: 12,
}

const codeBlock: React.CSSProperties = {
  margin: 0, padding: 12, background: '#0f172a', border: '1px solid #334155', borderRadius: 8,
  color: '#cbd5e1', fontSize: 12, overflow: 'auto', whiteSpace: 'pre-wrap', fontFamily: 'monospace',
}

function btn(bg: string): React.CSSProperties {
  return { background: bg, color: '#fff', border: 'none', borderRadius: 8, padding: '8px 16px', fontSize: 14, cursor: 'pointer', fontWeight: 500 }
}

function btnSm(bg: string): React.CSSProperties {
  return { background: bg, color: '#fff', border: 'none', borderRadius: 6, padding: '4px 10px', fontSize: 12, cursor: 'pointer' }
}
