import { useState, useEffect, useCallback, useMemo } from 'react'
import { Button, Card, Checkbox, Empty, Input, Modal, Segmented, Space, Switch, Table, Tabs, Tag, Tooltip, Typography, message } from 'antd'
import { AdminPage, StatGrid, StatCard } from '../shared/AdminPage'
import { McpServiceDialog } from './McpServiceDialog'
import {
  listMcpServices, listMcpCatalog, deleteMcpService,
  testMcpService, getMcpServiceTools, listMcpEnvVars, saveMcpEnvVars, getMcpClientConfig,
  listMcpUsers, createMcpUser, updateMcpUser, deleteMcpUser, rotateMcpUserToken,
  getServiceUsers, setServiceUsers, setServiceAuthEnabled,
  listMcpServiceManifests, reloadMcpService, getMcpServiceClients,
  getMcpServiceSop, saveMcpServiceSop, getSessionGrants, setSessionGrants,
  type McpService, type CreateMcpPayload, type UpdateMcpPayload,
  type McpTool, type McpEnvVar, type McpClientConfig, type McpUser,
  type McpServiceManifest, type McpServiceManifestEntry, type McpManifestAction,
  type McpConfigField,
  type McpServiceClients, type McpClientContext, type McpSessionGrant, type McpSopFile,
} from '../../api/mcp'

const { Text, Paragraph, Title } = Typography

const CATEGORIES = ['全部', 'browser', 'search', 'file', 'code', 'media', 'custom'] as const

const SOURCE_LABELS: Record<string, { label: string; color: string }> = {
  system: { label: '系统内置', color: '#38bdf8' },
  official: { label: '官方', color: '#22d3ee' },
  smithery: { label: 'Smithery', color: '#a78bfa' },
  'mcp.so': { label: 'mcp.so', color: '#f59e0b' },
  community: { label: '社区', color: '#94a3b8' },
  catalog: { label: '内置目录', color: '#818cf8' },
}

type TopTab = 'installed' | 'catalog'

export function McpMarket() {
  const [tab, setTab] = useState<TopTab>('installed')
  const [services, setServices] = useState<McpService[]>([])
  const [catalog, setCatalog] = useState<McpService[]>([])
  const [manifests, setManifests] = useState<Record<string, McpServiceManifest>>({})
  const [loading, setLoading] = useState(true)
  const [filter, setFilter] = useState<string>('全部')
  const [sourceFilter, setSourceFilter] = useState<string>('全部')

  const [dialogOpen, setDialogOpen] = useState(false)
  const [editing, setEditing] = useState<McpService | null>(null)
  const [installing, setInstalling] = useState<McpService | null>(null)
  const [testing, setTesting] = useState<number | null>(null)
  const [manage, setManage] = useState<McpService | null>(null)
  const [managePanel, setManagePanel] = useState<string>('')

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [svc, cat, mans] = await Promise.all([
        listMcpServices().catch(() => []),
        listMcpCatalog().catch(() => []),
        listMcpServiceManifests().catch(() => [] as McpServiceManifestEntry[]),
      ])
      setServices(svc)
      setCatalog(cat)
      const map: Record<string, McpServiceManifest> = {}
      mans.forEach((m) => { if (m?.service?.name && m?.manifest) map[m.service.name] = m.manifest })
      setManifests(map)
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
      message[result.ok ? 'success' : 'error'](result.ok ? `连接成功: ${result.message}` : `连接失败: ${result.error}`)
    } catch (e: any) {
      message.error(`测试失败: ${e?.message}`)
    }
    setTesting(null)
  }

  const handleManage = (svc: McpService, panel: string = '') => {
    setManage(svc)
    setManagePanel(panel)
  }

  const handleDelete = async (id: number, removable: boolean) => {
    if (!removable) { message.warning('该服务不可删除（内置默认安装）'); return }
    Modal.confirm({
      title: '删除 MCP 服务？',
      content: '删除后不可恢复，相关配置与授权关系也会清除。',
      okText: '删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => { await deleteMcpService(id); await load() },
    })
  }

  const enabledCount = services.filter(s => s.enabled).length
  const builtinCount = services.filter(s => s.builtin && !s.template).length
  const installedCount = services.length - builtinCount

  const categorySegs = CATEGORIES.map(c => ({ label: categoryLabel(c), value: c }))
  const sourceSegs = sourceOptions.map(src => ({ label: src === '全部' ? '全部来源' : (SOURCE_LABELS[src]?.label || src), value: src }))

  return (
    <AdminPage
      title="MCP 市场"
      description="浏览和管理 MCP（Model Context Protocol）服务。Agent 通过 MCP 接入外部能力：浏览器、文件系统、数据库、搜索、代码工具，自定义 MCP 也能一键接入。"
      actions={<Button type="primary" onClick={handleCreate}>+ 注册自定义 MCP</Button>}
    >
      {/* 统计 */}
      <StatGrid columns={4}>
        <StatCard label="内置已部署" value={builtinCount} tone="blue" />
        <StatCard label="我的自定义" value={installedCount} tone="yellow" />
        <StatCard label="已启用" value={enabledCount} tone="green" />
        <StatCard label="市场可安装" value={catalog.length} tone="default" />
      </StatGrid>

      {/* Tab 切换 */}
      <Tabs
        activeKey={tab}
        onChange={(k) => setTab(k as TopTab)}
        style={{ marginTop: 4 }}
        items={[
          { key: 'installed', label: `已安装（${services.length}）` },
          { key: 'catalog', label: `市场可安装（${catalog.length}）` },
        ]}
      />

      {/* 分类筛选 */}
      <Space wrap size={[8, 8]} style={{ marginBottom: 16 }}>
        <Segmented options={categorySegs} value={filter} onChange={(v) => setFilter(v as string)} />
        {tab === 'catalog' && (
          <>
            <span style={{ width: 1, height: 22, background: 'var(--border)', display: 'inline-block' }} />
            <Segmented options={sourceSegs} value={sourceFilter} onChange={(v) => setSourceFilter(v as string)} />
          </>
        )}
      </Space>

      {loading ? (
        <Empty description="加载中..." />
      ) : tab === 'installed' ? (
        <InstalledGrid
          services={filteredInstalled}
          manifests={manifests}
          testing={testing}
          onTest={handleTest}
          onEdit={handleEdit}
          onManage={handleManage}
          onDelete={handleDelete}
          onChanged={load}
        />
      ) : filteredCatalog.length === 0 ? (
        <Empty description="该来源/分类下没有可选模板" />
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

      {/* MCP 管理 dialog（manifest 驱动） */}
      <McpManageDialog
        service={manage}
        manifest={manage ? manifests[manage.name] : undefined}
        initialPanel={managePanel}
        onClose={() => { setManage(null); setManagePanel('') }}
        onChanged={load}
      />
    </AdminPage>
  )
}

// =============================================================================
// 子组件：已安装卡片网格（manifest 驱动卡片按钮）
// =============================================================================

// 卡片右上角只读状态徽标：内置服务常驻运行，不可启停；仅展示运行态。
function CardStatusBadge({ service }: { service: McpService }) {
  const label = runtimeStatusLabel(service.runtime_status)
  const color = runtimeStatusColor(service.runtime_status)
  return (
    <Tooltip title={service.builtin ? `内置服务常驻运行 · ${label}` : label}>
      <Space size={6} style={{ alignItems: 'center' }}>
        <span style={{ width: 8, height: 8, borderRadius: '50%', background: color, display: 'inline-block' }} />
        <Text style={{ fontSize: 12, color }}>{label}</Text>
      </Space>
    </Tooltip>
  )
}

function InstalledGrid({
  services, manifests, testing,
  onTest, onEdit, onManage, onDelete, onChanged,
}: {
  services: McpService[]
  manifests: Record<string, McpServiceManifest>
  testing: number | null
  onTest: (id: number) => void
  onEdit: (svc: McpService) => void
  onManage: (svc: McpService, panel: string) => void
  onDelete: (id: number, removable: boolean) => void
  onChanged: () => void
}) {
  if (services.length === 0) {
    return (
      <Card>
        <Empty description={<>你还没有安装任何 MCP 服务。点右上角「+ 注册自定义 MCP」或在「市场可安装」里挑一个。</>} />
      </Card>
    )
  }
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: 16 }}>
      {services.map(svc => {
        const m = manifests[svc.name]
        const removable = m?.builtin_rules?.removable ?? true
        const editableFields = new Set(m?.builtin_rules?.editable_fields ?? [
          'display_name', 'description', 'enabled', 'command', 'args', 'transport', 'url', 'env_template',
        ])
        const canEdit = editableFields.size > 0
        return (
          <Card key={svc.id} size="small" styles={{ body: { padding: 16, display: 'flex', flexDirection: 'column', height: '100%' } }}>
            <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, marginBottom: 12 }}>
              <div style={{
                width: 40, height: 40, borderRadius: 10,
                background: svc.builtin ? 'linear-gradient(135deg, #6366f1, #8b5cf6)' : 'var(--bg3)',
                display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 20,
              }}>
                {m?.icon || categoryEmoji(svc.category)}
              </div>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                  <Text strong style={{ fontSize: 15, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {m?.display_name || svc.display_name || svc.name}
                  </Text>
                  {svc.builtin && <Tag color="purple" bordered={false}>内置</Tag>}
                  {svc.source === 'system' && <Tag color="blue" bordered={false}>系统</Tag>}
                </div>
                <Text type="secondary" style={{ fontSize: 12, display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {svc.version && <span>v{svc.version}</span>}
                  {svc.author && <span> · {svc.author}</span>}
                  {!svc.builtin && <span> · {svc.transport}</span>}
                </Text>
              </div>
              {/* 右上角只读状态徽标：内置服务常驻、不可启停；自定义服务展示当前运行态 */}
              <CardStatusBadge service={svc} />
            </div>

            <Paragraph type="secondary" style={{ fontSize: 13, marginBottom: 12, lineHeight: 1.45, minHeight: 38, maxHeight: 56, overflow: 'hidden' }}>
              {m?.description || svc.description || '暂无描述'}
            </Paragraph>

            <div style={{ display: 'flex', gap: 12, marginBottom: 12, fontSize: 12, color: 'var(--text2)' }}>
              {!svc.builtin && <span>传输: <Text strong style={{ fontSize: 12 }}>{svc.transport}</Text></span>}
              <span>工具: <Text strong style={{ fontSize: 12 }}>{svc.tools_cache?.length || 0}</Text></span>
              <span>状态: <Text strong style={{ color: runtimeStatusColor(svc.runtime_status), fontSize: 12 }}>{runtimeStatusLabel(svc.runtime_status)}</Text></span>
            </div>

            {/* 卡片底部按钮：来自 manifest.home_actions（无 manifest 走默认） */}
            <Space wrap size={[6, 6]} style={{ marginTop: 'auto' }}>
              {(m?.home_actions || DEFAULT_HOME_ACTIONS).map(action => (
                <Button
                  key={action.id}
                  size="small"
                  onClick={() => onManage(svc, action.panel)}
                  title={action.label}
                >
                  {action.icon ? `${action.icon} ` : ''}{action.label}
                </Button>
              ))}
              {/* 自定义服务允许测试连接/编辑/删除；内置按 manifest 规则收敛 */}
              {!svc.builtin && (
                <>
                  <Button size="small" type="primary" loading={testing === svc.id} onClick={() => onTest(svc.id)}>
                    {testing === svc.id ? '测试中' : '测试连接'}
                  </Button>
                  {canEdit && <Button size="small" onClick={() => onEdit(svc)}>编辑</Button>}
                  {removable && <Button size="small" danger onClick={() => onDelete(svc.id, removable)}>删除</Button>}
                </>
              )}
            </Space>
          </Card>
        )
      })}
    </div>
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
    <Space direction="vertical" size={22} style={{ width: '100%' }}>
      {grouped.map(([src, list]) => {
        const meta = SOURCE_LABELS[src] || { label: src, color: 'var(--text2)' }
        return (
          <div key={src}>
            <Space align="center" size={10} style={{ marginBottom: 10 }}>
              <Tag color={meta.color} bordered={false} style={{ fontWeight: 600 }}>{meta.label}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>{list.length} 个服务</Text>
            </Space>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(320px, 1fr))', gap: 14 }}>
              {list.map(svc => {
                const installed = installedNames.has(svc.name)
                return (
                  <Card
                    key={svc.id}
                    size="small"
                    style={{ opacity: installed ? 0.7 : 1 }}
                    styles={{ body: { padding: 16, display: 'flex', flexDirection: 'column', height: '100%' } }}
                  >
                    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, marginBottom: 10 }}>
                      <div style={{
                        width: 38, height: 38, borderRadius: 10, background: 'var(--bg3)',
                        display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 18,
                      }}>
                        {categoryEmoji(svc.category)}
                      </div>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                          <Text strong style={{ fontSize: 14, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{svc.display_name || svc.name}</Text>
                          {installed && <Tag color="green" bordered={false}>已安装</Tag>}
                        </div>
                        <Text type="secondary" style={{ fontSize: 11 }}>{svc.version && <span>v{svc.version}</span>}{svc.author && <span> · {svc.author}</span>}</Text>
                      </div>
                    </div>

                    <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 10, lineHeight: 1.45, minHeight: 50, maxHeight: 64, overflow: 'hidden' }}>
                      {svc.description || '暂无描述'}
                    </Paragraph>

                    {svc.docs_url && (
                      <a href={svc.docs_url} target="_blank" rel="noreferrer" style={{ fontSize: 11, marginBottom: 10, display: 'inline-block' }}>
                        文档 ↗
                      </a>
                    )}

                    <div style={{ marginTop: 'auto' }}>
                      <Button
                        size="small"
                        type="primary"
                        disabled={installed}
                        onClick={() => !installed && onInstall(svc)}
                      >
                        {installed ? '已安装' : '一键安装'}
                      </Button>
                    </div>
                  </Card>
                )
              })}
            </div>
          </div>
        )
      })}
    </Space>
  )
}

// =============================================================================
// 子组件：MCP 管理弹层（manifest 驱动 panel + 使用说明/附件/SOP 通用 tab）
// =============================================================================

function McpManageDialog({ service, manifest, initialPanel, onClose, onChanged }: {
  service: McpService | null
  manifest: McpServiceManifest | undefined
  initialPanel?: string
  onClose: () => void
  onChanged: () => void
}) {
  const panels = manifest?.panels || DEFAULT_PANELS
  const actions = manifest?.home_actions || DEFAULT_HOME_ACTIONS
  const [activePanel, setActivePanel] = useState<string>('')
  const hasSop = !!service?.builtin && !!service?.name && BUILTIN_WITH_SOP.has(service.name)
  const hasAssets = !!(manifest?.assets && manifest.assets.length > 0)
  const hasHelp = !!manifest?.help
  const agentConfigFields = manifest?.agent_config?.fields ?? []
  const hasAgentConfig = agentConfigFields.length > 0

  // 打开新服务时，默认选中第一个面板
  useEffect(() => {
    const validPanels = buildPanelOrder(actions, { hasHelp, hasAssets, hasSop, hasAgentConfig })
    if (initialPanel && validPanels.includes(initialPanel)) setActivePanel(initialPanel)
    else if (validPanels.length > 0) setActivePanel(validPanels[0])
    else setActivePanel('')
  }, [service?.id, initialPanel, actions, hasHelp, hasAssets, hasSop, hasAgentConfig])

  if (!service) return null

  // 合并通用 tab（使用说明 / 附件 / SOP）与 manifest 驱动的功能 tab
  const tabItems: Array<{ key: string; label: React.ReactNode; children: React.ReactNode }> = []
  if (hasHelp) {
    tabItems.push({
      key: '__help',
      label: '📖 使用说明',
      children: <HelpContent help={manifest!.help!} assets={manifest?.assets} />,
    })
  }
  if (hasAssets) {
    tabItems.push({
      key: '__assets',
      label: '📦 附件',
      children: <AssetsContent assets={manifest!.assets!} />,
    })
  }
  if (hasSop) {
    tabItems.push({
      key: '__sop',
      label: '📝 SOP',
      children: <SopPanel serviceName={service.name} />,
    })
  }
  if (hasAgentConfig) {
    tabItems.push({
      key: '__agent_config',
      label: '🤖 Agent 可配置项',
      children: <AgentConfigFieldsPanel fields={agentConfigFields} />,
    })
  }
  actions.forEach(action => {
    const def = panels?.[action.panel]
    if (!def) return
    tabItems.push({
      key: action.panel,
      label: `${action.icon ? `${action.icon} ` : ''}${action.label}`,
      children: (
        <ManifestPanel
          service={service}
          panelId={action.panel}
          panel={def}
          title={action.label || action.panel}
          onChanged={onChanged}
        />
      ),
    })
  })

  return (
    <Modal
      open
      title={manifest?.display_name || service.display_name || service.name}
      onCancel={onClose}
      footer={null}
      width={920}
      styles={{ body: { maxHeight: '78vh', overflow: 'auto' } }}
      destroyOnClose
    >
      <Tabs
        activeKey={activePanel}
        onChange={setActivePanel}
        items={tabItems}
        destroyInactiveTabPane
      />
    </Modal>
  )
}

// 把通用 tab 排在前面，得到完整 panel 顺序，供默认选中判断
function buildPanelOrder(actions: McpManifestAction[], opts: { hasHelp: boolean; hasAssets: boolean; hasSop: boolean; hasAgentConfig: boolean }): string[] {
  const order: string[] = []
  if (opts.hasHelp) order.push('__help')
  if (opts.hasAssets) order.push('__assets')
  if (opts.hasSop) order.push('__sop')
  if (opts.hasAgentConfig) order.push('__agent_config')
  actions.forEach(a => order.push(a.panel))
  return order
}

// =============================================================================
// 子组件：Agent 可配置项（只读，展示 manifest.agent_config.fields）
// 说明：声明面在市场展示，填值面在 Agent 编辑器动态渲染同一份 schema。
// =============================================================================

function AgentConfigFieldsPanel({ fields }: { fields: McpConfigField[] }) {
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text type="secondary" style={{ fontSize: 12 }}>
        下列字段是本服务在被 Agent 调用时可配置的参数。Agent 编辑器会按此 schema 渲染表单，
        填入的值会被注入到工具描述，供 LLM 在调用时参考。
      </Text>
      <Table<McpConfigField>
        rowKey="key"
        size="small"
        pagination={false}
        dataSource={fields}
        columns={[
          { title: '字段 (key)', dataIndex: 'key', width: 180, render: (v: string) => <Text code>{v}</Text> },
          { title: '展示名', dataIndex: 'label', width: 160 },
          {
            title: '类型',
            dataIndex: 'type',
            width: 110,
            render: (t: string, row) => row.enum && row.enum.length > 0 ? `${t} (枚举)` : t,
          },
          {
            title: '默认',
            dataIndex: 'default',
            width: 160,
            render: (v: unknown) => v === null || v === undefined || v === '' ? <Text type="secondary">-</Text> : (
              <Text code style={{ fontSize: 12 }}>{String(v)}</Text>
            ),
          },
          {
            title: '必填 / 密钥',
            width: 110,
            render: (_, row) => (
              <Space size={4}>
                {row.required ? <Tag color="red" bordered={false}>必填</Tag> : <Tag bordered={false}>可选</Tag>}
                {row.secret ? <Tag color="purple" bordered={false}>secret</Tag> : null}
              </Space>
            ),
          },
          {
            title: '说明',
            dataIndex: 'description',
            render: (v: string, row) => v ? v : (row.enum && row.enum.length > 0 ? (
              <Space size={4} wrap>
                {row.enum.map((opt) => <Tag key={String(opt)} bordered={false}>{String(opt)}</Tag>)}
              </Space>
            ) : '-'),
          },
        ]}
      />
    </Space>
  )
}

// =============================================================================
// 子组件：按 panel.kind 渲染只读/可编辑面板
// =============================================================================

function ManifestPanel({ service, panelId, panel, title, onChanged }: {
  service: McpService
  panelId: string
  panel: NonNullable<McpServiceManifest['panels']>[string]
  title: string
  onChanged: () => void
}) {
  if (panel.kind === 'info') return <InfoPanel service={service} />
  if (panel.kind === 'env') return <EnvPanel service={service} onChanged={onChanged} />
  if (panel.kind === 'tools') return <ToolsPanel service={service} />
  if (panel.kind === 'config') return <ConfigPanel service={service} copyable={panel.copyable} />
  if (panel.kind === 'users') return <UsersPanelWrapper service={service} reloadAfterSave={panel.reload_after_save} onChanged={onChanged} />
  if (panel.kind === 'clients') return <ClientsPanel service={service} />
  return (
    <Empty description={`未知面板类型：${panel.kind}（${title} / ${panelId}）`} />
  )
}

function InfoPanel({ service }: { service: McpService }) {
  const rows: Array<[string, React.ReactNode]> = [
    ['名称', service.name],
    ['显示名', service.display_name || '-'],
    ['描述', service.description || '-'],
    ['分类', service.category || '-'],
    ['传输方式', service.transport],
    ['命令', service.command || '-'],
    ['版本', service.version || '-'],
    ['作者', service.author || '-'],
    ['文档', service.docs_url || '-'],
    ['来源', service.source || '-'],
    ['内置', service.builtin ? '是' : '否'],
    ['启用', service.enabled ? '是' : '否'],
    ['运行状态', <Text key="rs" strong style={{ color: runtimeStatusColor(service.runtime_status) }}>{runtimeStatusLabel(service.runtime_status)}</Text>],
  ]
  return (
    <Card size="small" styles={{ body: { padding: 0 } }}>
      <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
        <tbody>
          {rows.map(([k, v]) => (
            <tr key={k}>
              <td style={{ padding: '7px 10px', color: 'var(--text2)', width: 120, borderBottom: '1px solid var(--border)', verticalAlign: 'top' }}>{k}</td>
              <td style={{ padding: '7px 10px', color: 'var(--text)', borderBottom: '1px solid var(--border)', wordBreak: 'break-all' }}>{v}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  )
}

function EnvPanel({ service, onChanged }: { service: McpService; onChanged: () => void }) {
  const [envVars, setEnvVars] = useState<McpEnvVar[]>([])
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    listMcpEnvVars(service.id).then(setEnvVars).catch(() => setEnvVars([]))
  }, [service.id])

  const updateEnv = (idx: number, patch: Partial<McpEnvVar>) => {
    setEnvVars(vars => vars.map((v, i) => i === idx ? { ...v, ...patch } : v))
  }

  const saveEnv = async () => {
    setBusy(true)
    try {
      const saved = await saveMcpEnvVars(service.id, envVars.filter(v => v.key.trim()))
      setEnvVars(saved)
      await reloadMcpService(service.id).catch(() => {})
      await onChanged()
      message.success('环境变量已保存，服务已热重载')
    } catch (e: any) {
      message.error(e?.message || '保存环境变量失败')
    } finally { setBusy(false) }
  }

  return (
    <div>
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        {envVars.map((v, idx) => (
          <div key={idx} style={{ display: 'grid', gridTemplateColumns: '1fr 1.4fr 90px 1.2fr auto', gap: 8, alignItems: 'center' }}>
            <Input size="small" value={v.key} placeholder="KEY" onChange={e => updateEnv(idx, { key: e.target.value })} />
            <Input size="small" value={v.value} placeholder={v.masked ? '已脱敏，留空保存会清空' : 'value'} type={v.secret ? 'password' : 'text'} onChange={e => updateEnv(idx, { value: e.target.value, masked: false })} />
            <Checkbox checked={v.secret} onChange={e => updateEnv(idx, { secret: e.target.checked })}>secret</Checkbox>
            <Input size="small" value={v.description || ''} placeholder="说明" onChange={e => updateEnv(idx, { description: e.target.value })} />
            <Button size="small" danger onClick={() => setEnvVars(vars => vars.filter((_, i) => i !== idx))}>×</Button>
          </div>
        ))}
      </Space>
      <Space size={8} style={{ marginTop: 12 }}>
        <Button size="small" onClick={() => setEnvVars(vars => [...vars, { key: '', value: '', secret: false, description: '' }])}>+ 添加变量</Button>
        <Button size="small" type="primary" loading={busy} onClick={saveEnv}>保存并热重载</Button>
      </Space>
    </div>
  )
}

function ToolsPanel({ service }: { service: McpService }) {
  const [tools, setTools] = useState<McpTool[]>([])
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    setLoading(true)
    getMcpServiceTools(service.id).then(setTools).catch(() => setTools([])).finally(() => setLoading(false))
  }, [service.id])

  if (loading) return <Empty description="加载中..." />
  if (tools.length === 0) return <Empty description="暂无工具数据。启动后刷新可查看。" />
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))', gap: 8 }}>
      {tools.map(t => (
        <Card key={t.name} size="small">
          <Text code style={{ fontSize: 12 }}>{t.name}</Text>
          <div style={{ color: 'var(--text2)', fontSize: 12, marginTop: 4 }}>{t.description || '（无描述）'}</div>
        </Card>
      ))}
    </div>
  )
}

function ConfigPanel({ service, copyable }: { service: McpService; copyable?: boolean }) {
  const [config, setConfig] = useState<McpClientConfig | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    getMcpClientConfig(service.id).then(setConfig).catch(e => { setConfig(null); setError(e?.message || '加载配置失败') })
  }, [service.id])

  const copyText = async (text: string, ok = '已复制') => {
    await navigator.clipboard.writeText(text)
    message.success(ok)
  }

  const copyTemplate = async () => {
    if (!config) return
    await copyText(JSON.stringify(config.configs.claude_desktop || config.configs.generic, null, 2), '配置模板已复制（请把 <TOKEN> 替换为用户 token）')
  }

  const authEnabled = !!config?.auth_enabled
  const users = config?.users || []

  return (
    <div>
      {error && <Text type="danger">{error}</Text>}

      {config?.ws_session_url && (
        <>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', margin: '0 0 4px' }}>
            <Text type="secondary" style={{ fontSize: 12 }}>浏览器扩展 WebSocket 地址（填入扩展 popup 的 Bridge 地址）</Text>
            <Button size="small" onClick={() => copyText(config.ws_session_url!, '扩展 WS 地址已复制')}>复制</Button>
          </div>
          <pre style={codeBlock}>{config.ws_session_url}</pre>
        </>
      )}

      <Text type="secondary" style={{ fontSize: 12 }}>SSE URL{authEnabled ? '（需带 token 参数）' : ''}</Text>
      <pre style={codeBlock}>{config?.sse_url || '加载中...'}</pre>

      {authEnabled && config?.token_template && (
        <>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', margin: '10px 0 4px' }}>
            <Text type="secondary" style={{ fontSize: 12 }}>参数化模板（把 &lt;TOKEN&gt; 换成 MCP 用户 token）</Text>
            <Button size="small" onClick={() => copyText(config.token_template!, '模板 URL 已复制')}>复制模板</Button>
          </div>
          <pre style={codeBlock}>{config.token_template}</pre>
          <Text type="warning" style={{ fontSize: 11, display: 'block' }}>
            鉴权已开启：连接必须带 ?token=&lt;用户token&gt;。cdp-bridge 还需把同一 token 填入 Chrome 扩展 popup，才能进入同一会话池。
          </Text>
        </>
      )}
      {!authEnabled && (
        <Text type="secondary" style={{ fontSize: 11, display: 'block', marginTop: 4 }}>
          该服务未开启鉴权，任何人可连接。建议在「用户管理」里开启访问控制。
        </Text>
      )}

      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', margin: '14px 0 8px' }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          Claude Desktop / Cursor 配置片段{authEnabled ? '（模板，含 <TOKEN> 占位）' : ''}
        </Text>
        {copyable && config && (
          <Button size="small" onClick={copyTemplate}>复制配置</Button>
        )}
      </div>
      <pre style={codeBlock}>{config ? JSON.stringify(config.configs.claude_desktop, null, 2) : '加载中...'}</pre>

      {authEnabled && (
        <Card size="small" title="按用户即用配置" style={{ marginTop: 14 }}>
          {users.length === 0 ? (
            <Empty description="暂无已授权用户。请到「用户管理」开启访问控制并授权用户。" />
          ) : (
            <Space direction="vertical" size={10} style={{ width: '100%' }}>
              {users.map(u => (
                <div key={u.user_id} style={{ borderBottom: '1px solid var(--border)', paddingBottom: 8 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                    <Space size={8}>
                      <Text strong style={{ fontSize: 13 }}>{u.name}</Text>
                      <Text type="secondary" style={{ fontSize: 11 }} code>{u.token}</Text>
                    </Space>
                    <Space size={6}>
                      <Button size="small" onClick={() => copyText(u.sse_url, `${u.name} 的 SSE URL 已复制`)}>复制 URL</Button>
                      <Button size="small" type="primary" onClick={() => copyText(JSON.stringify(u.configs.claude_desktop || u.configs.generic, null, 2), `${u.name} 的配置已复制`)}>复制配置</Button>
                    </Space>
                  </div>
                  <pre style={{ ...codeBlock, marginTop: 4, marginBottom: 0 }}>{u.sse_url}</pre>
                </div>
              ))}
            </Space>
          )}
        </Card>
      )}
    </div>
  )
}

function ClientsPanel({ service }: { service: McpService }) {
  const serviceName = service.name
  const isCdp = serviceName === 'cdp-bridge'
  const [data, setData] = useState<McpServiceClients | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  // CDP 会话控制权分配（仅 cdp-bridge）
  const [users, setUsers] = useState<McpUser[]>([])
  const [grants, setGrants] = useState<McpSessionGrant[]>([])
  const [grantsBusy, setGrantsBusy] = useState(false)

  const reload = useCallback(() => {
    setLoading(true); setError(null)
    getMcpServiceClients(serviceName)
      .then(setData)
      .catch(e => setError(e?.message || '加载客户端列表失败'))
      .finally(() => setLoading(false))
  }, [serviceName])

  const loadGrants = useCallback(async () => {
    if (!isCdp) return
    try {
      const g = await getSessionGrants(service.id)
      setGrants(g.grants || [])
    } catch {
      setGrants([])
    }
  }, [service.id, isCdp])

  useEffect(() => {
    reload()
    const t = setInterval(reload, 5000)
    return () => clearInterval(t)
  }, [reload])

  useEffect(() => {
    if (!isCdp) return
    listMcpUsers().then(setUsers).catch(() => setUsers([]))
    loadGrants()
  }, [isCdp, loadGrants])

  const contexts = data?.contexts || []

  // 所有活跃会话扁平化：{id, title, url, user_name}
  const allSessions = useMemo(() => {
    const out: Array<{ id: string; title: string; url: string; user_name?: string | null }> = []
    contexts.forEach((ctx: McpClientContext) => {
      ctx.sessions.forEach(s => {
        out.push({ id: s.id, title: s.title || '(无标题)', url: s.url, user_name: ctx.user_name })
      })
    })
    return out
  }, [contexts])

  const grantedSessionsForUser = (userId: number): string[] =>
    grants.filter(g => g.user_id === userId).map(g => g.session_id)

  const toggleGrant = (userId: number, sessionId: string, checked: boolean) => {
    setGrants(prev => {
      const without = prev.filter(g => !(g.session_id === sessionId))
      if (checked) return [...without, { session_id: sessionId, user_id: userId }]
      return without
    })
  }

  const saveGrants = async () => {
    setGrantsBusy(true)
    try {
      await setSessionGrants(service.id, grants)
      await reloadMcpService(service.id).catch(() => {})
      await loadGrants()
      message.success('会话控制权已保存，服务已热重载')
    } catch (e: any) {
      message.error(e?.response?.data?.detail || e?.message || '保存会话分配失败')
    } finally { setGrantsBusy(false) }
  }

  const grantCard = isCdp ? (
    <Card
      size="small"
      title="会话控制权"
      style={{ marginTop: 12 }}
      extra={<Button size="small" type="primary" loading={grantsBusy} onClick={saveGrants}>保存分配</Button>}
    >
      <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 10 }}>
        当前活跃的 Chrome 扩展标签页（会话）来自各用户会话池。勾选表示把该会话的控制权也授予指定用户（被授权用户用自己的 token 即可控制该会话）。
        {allSessions.length === 0 && ' 当前没有活跃会话，连接扩展后刷新。'}
      </Paragraph>
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        {users.filter(u => u.enabled).map(u => {
          const granted = grantedSessionsForUser(u.id)
          return (
            <div key={u.id} style={{ borderBottom: '1px solid var(--border)', paddingBottom: 8 }}>
              <Text strong style={{ fontSize: 13 }}>{u.name}</Text>
              <Text type="secondary" style={{ fontSize: 11, marginLeft: 8 }}>已控制 {granted.length} 个会话</Text>
              <div style={{ marginTop: 6 }}>
                {allSessions.length === 0 ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>暂无活跃会话</Text>
                ) : (
                  <Space wrap size={[6, 6]}>
                    {allSessions.map(s => (
                      <Checkbox
                        key={s.id}
                        checked={granted.includes(s.id)}
                        onChange={e => toggleGrant(u.id, s.id, e.target.checked)}
                      >
                        <Text style={{ fontSize: 12 }}>{s.title}</Text>
                        <Text type="secondary" style={{ fontSize: 11, marginLeft: 4 }}>(池主: {s.user_name || '-'})</Text>
                      </Checkbox>
                    ))}
                  </Space>
                )}
              </div>
            </div>
          )
        })}
        {users.filter(u => u.enabled).length === 0 && (
          <Empty description="暂无已启用的 MCP 用户" />
        )}
      </Space>
    </Card>
  ) : null

  if (loading && !data) return <Empty description="加载中..." />
  if (error) return <Text type="danger">{error}</Text>

  if (contexts.length === 0) {
    return (
      <div>
        <Empty description={data?.note || '当前没有活跃客户端。'} />
        <div style={{ marginTop: 12, textAlign: 'right' }}>
          <Button size="small" onClick={() => { reload(); loadGrants() }}>手动刷新</Button>
        </div>
        {grantCard}
      </div>
    )
  }

  return (
    <div>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>活跃 token 上下文：{contexts.length} · 每 5 秒自动刷新</Text>
        <Button size="small" onClick={() => { reload(); loadGrants() }}>手动刷新</Button>
      </div>
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        {contexts.map((ctx: McpClientContext, idx) => (
          <Card key={idx} size="small">
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
              <Space size={8}>
                <Text strong style={{ fontSize: 13 }}>{ctx.user_name || '(未关联用户)'}</Text>
                <Text type="secondary" style={{ fontSize: 11 }} code>{ctx.token}</Text>
                {(() => {
                  const u = users.find(x => x.name === ctx.user_name)
                  if (!u) return null
                  return <Tag color={u.chat_enabled ? 'green' : 'default'} bordered={false}>{u.chat_enabled ? '对话开' : '对话关'}</Tag>
                })()}
              </Space>
              <Text style={{ fontSize: 11, color: ctx.active_count > 0 ? 'var(--green)' : 'var(--text2)' }}>
                活跃会话 {ctx.active_count}/{ctx.sessions.length}
              </Text>
            </div>
            {ctx.sessions.length === 0 ? (
              <Text type="secondary" style={{ fontSize: 12 }}>无会话</Text>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                {ctx.sessions.map(s => (
                  <div key={s.id} style={{ display: 'grid', gridTemplateColumns: '60px 1fr', gap: 8, fontSize: 12, padding: '4px 0', borderBottom: '1px solid var(--border)' }}>
                    <Tag color={s.active ? 'green' : 'default'} bordered={false} style={{ width: 'fit-content' }}>{s.active ? '活跃' : '断开'}</Tag>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{s.title || '(无标题)'}</div>
                      <Text type="secondary" style={{ fontSize: 11, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', display: 'block' }}>{s.url}</Text>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>
        ))}
      </Space>
      {grantCard}
    </div>
  )
}

// Manifest 的 users 面板：全服务统一的用户管理 + 访问控制（鉴权开关 + 授权用户）
function UsersPanelWrapper({ service, reloadAfterSave, onChanged }: { service: McpService; reloadAfterSave?: boolean; onChanged: () => void }) {
  const [users, setUsers] = useState<McpUser[]>([])
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)

  // 访问控制：鉴权开关 + 本服务授权用户
  const [authEnabled, setAuthEnabled] = useState(true)
  const [authorizedUserIds, setAuthorizedUserIds] = useState<number[]>([])
  const [authBusy, setAuthBusy] = useState(false)

  const loadUsers = useCallback(async () => {
    setUsers(await listMcpUsers())
  }, [])

  const loadAccess = useCallback(async () => {
    try {
      const su = await getServiceUsers(service.id)
      setAuthorizedUserIds(su.user_ids)
      setAuthEnabled(su.auth_enabled)
    } catch {
      setAuthorizedUserIds([])
    }
  }, [service.id])

  const reloadServiceIfNeeded = async () => {
    if (reloadAfterSave) await reloadMcpService(service.id).catch(() => {})
    await onChanged()
  }

  useEffect(() => { loadUsers().catch(() => setUsers([])) }, [loadUsers])
  useEffect(() => { loadAccess() }, [loadAccess])

  const toggleAuthUser = (userId: number, checked: boolean) => {
    setAuthorizedUserIds(ids => checked ? Array.from(new Set([...ids, userId])) : ids.filter(id => id !== userId))
  }

  const saveAuth = async () => {
    setAuthBusy(true)
    try {
      await setServiceAuthEnabled(service.id, authEnabled)
      await setServiceUsers(service.id, authorizedUserIds)
      if (reloadAfterSave) await reloadMcpService(service.id).catch(() => {})
      await onChanged()
      message.success(reloadAfterSave ? '访问控制已保存，服务已热重载生效' : '访问控制已保存')
    } catch (e: any) {
      message.error(e?.response?.data?.detail || e?.message || '保存访问控制失败')
    } finally { setAuthBusy(false) }
  }

  const handleCreate = async () => {
    const trimmed = name.trim()
    if (!trimmed) { message.error('用户名不能为空'); return }
    setBusy(true)
    try {
      const created = await createMcpUser({ name: trimmed, description: description.trim(), token: token.trim() || undefined })
      setName(''); setDescription(''); setToken('')
      await loadUsers()
      await reloadServiceIfNeeded()
      if (created.token && !created.masked) {
        await navigator.clipboard.writeText(created.token)
        message.success('MCP 用户已创建，完整 token 已复制到剪贴板')
      } else {
        message.success('MCP 用户已创建')
      }
    } catch (e: any) {
      message.error(e?.response?.data?.detail || e?.message || '创建 MCP 用户失败')
    } finally { setBusy(false) }
  }

  const handleUpdate = async (u: McpUser, patch: Partial<McpUser>) => {
    setBusy(true)
    try {
      await updateMcpUser(u.id, patch)
      await loadUsers()
      await reloadServiceIfNeeded()
    } catch (e: any) {
      message.error(e?.response?.data?.detail || e?.message || '更新 MCP 用户失败')
    } finally { setBusy(false) }
  }

  const handleRotate = async (u: McpUser) => {
    Modal.confirm({
      title: `重置 ${u.name} 的 token？`,
      content: '旧 token 会立即失效。',
      okText: '重置',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        setBusy(true)
        try {
          const updated = await rotateMcpUserToken(u.id)
          await navigator.clipboard.writeText(updated.token)
          await loadUsers()
          await reloadServiceIfNeeded()
          message.success('新 token 已复制到剪贴板')
        } catch (e: any) {
          message.error(e?.response?.data?.detail || e?.message || '重置 token 失败')
        } finally { setBusy(false) }
      },
    })
  }

  const handleDelete = async (u: McpUser) => {
    Modal.confirm({
      title: `删除 MCP 用户 ${u.name}？`,
      content: '该用户的所有服务授权与会话分配也会删除。',
      okText: '删除',
      okType: 'danger',
      cancelText: '取消',
      onOk: async () => {
        setBusy(true)
        try {
          await deleteMcpUser(u.id)
          await loadUsers()
          await loadAccess()
          await reloadServiceIfNeeded()
        } catch (e: any) {
          message.error(e?.response?.data?.detail || e?.message || '删除 MCP 用户失败')
        } finally { setBusy(false) }
      },
    })
  }

  return (
    <div>
      <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 10 }}>
        一个用户对应一个 token，token 是连接本服务的凭证。开启访问控制后，只有被授权的用户 token 才能连接。
      </Paragraph>

      <Card size="small" title="访问控制" style={{ marginBottom: 12 }}
        extra={<Button size="small" type="primary" loading={authBusy} onClick={saveAuth}>{reloadAfterSave ? '保存并热重载' : '保存访问控制'}</Button>}
      >
        <Space align="center" size={12} style={{ marginBottom: authEnabled ? 12 : 0 }}>
          <Text type="secondary">启用访问控制</Text>
          <Switch checked={authEnabled} onChange={setAuthEnabled} />
          <Text type="secondary" style={{ fontSize: 11 }}>
            {authEnabled ? '仅已授权 MCP 用户可连接此服务' : '任何人可连接此服务（对外开放）'}
          </Text>
        </Space>
        {authEnabled && (
          <>
            <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 8 }}>允许的 MCP 用户（多选。留空=没有用户可连接）</Text>
            <Space direction="vertical" size={6} style={{ width: '100%', maxHeight: 240, overflow: 'auto' }}>
              {users.filter(u => u.enabled).map(u => (
                <Checkbox
                  key={u.id}
                  checked={authorizedUserIds.includes(u.id)}
                  onChange={e => toggleAuthUser(u.id, e.target.checked)}
                >
                  <Space size={8}>
                    <span>{u.name}</span>
                    <Text type="secondary" style={{ fontSize: 11 }} code>{u.token}</Text>
                  </Space>
                </Checkbox>
              ))}
              {users.filter(u => u.enabled).length === 0 && (
                <Text type="secondary" style={{ fontSize: 12 }}>暂无已启用的 MCP 用户。请先在下方创建。</Text>
              )}
            </Space>
          </>
        )}
      </Card>

      <Card size="small" title="新建 MCP 用户" style={{ marginBottom: 12 }}>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1.4fr 1.4fr auto', gap: 8 }}>
          <Input value={name} placeholder="用户名称，如 alice" onChange={e => setName(e.target.value)} />
          <Input value={description} placeholder="说明" onChange={e => setDescription(e.target.value)} />
          <Input value={token} placeholder="自定义 token（留空自动生成）" onChange={e => setToken(e.target.value)} />
          <Button type="primary" loading={busy} onClick={handleCreate}>创建</Button>
        </div>
      </Card>

      <Card size="small" title="用户列表" style={{ marginBottom: 12 }}>
        {users.length === 0 ? (
          <Empty description="暂无 MCP 用户" />
        ) : (
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            {users.map(u => (
              <div key={u.id} style={{ display: 'grid', gridTemplateColumns: '1fr 1.2fr 1.4fr 70px auto auto auto auto', gap: 8, alignItems: 'center' }}>
                <Input size="small" value={u.name} onChange={e => setUsers(list => list.map(x => x.id === u.id ? { ...x, name: e.target.value } : x))} />
                <Input size="small" value={u.description || ''} placeholder="说明" onChange={e => setUsers(list => list.map(x => x.id === u.id ? { ...x, description: e.target.value } : x))} />
                <Text code style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{u.token}</Text>
                <Tag color={u.enabled ? 'green' : 'default'} bordered={false}>{u.enabled ? '启用' : '停用'}</Tag>
                <Button size="small" loading={busy} onClick={() => handleUpdate(u, { name: u.name, description: u.description })}>保存</Button>
                <Button size="small" loading={busy} onClick={() => handleUpdate(u, { enabled: !u.enabled })}>{u.enabled ? '停用' : '启用'}</Button>
                <Button size="small" type={u.chat_enabled ? 'primary' : 'default'} loading={busy} onClick={() => handleUpdate(u, { chat_enabled: !u.chat_enabled })}>{u.chat_enabled ? '对话开' : '对话关'}</Button>
                <Space size={6}>
                  <Button size="small" loading={busy} onClick={() => handleRotate(u)}>重置</Button>
                  <Button size="small" danger loading={busy} onClick={() => handleDelete(u)}>删除</Button>
                </Space>
              </div>
            ))}
          </Space>
        )}
      </Card>
    </div>
  )
}

// =============================================================================
// 使用说明 / 附件 / SOP 通用 tab 内容
// =============================================================================

function HelpContent({ help, assets }: { help: NonNullable<McpServiceManifest['help']>; assets?: McpServiceManifest['assets'] }) {
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Title level={5} style={{ margin: 0 }}>{help.title || '使用说明'}</Title>
      {(help.sections || []).map((section, idx) => (
        <Card key={idx} size="small">
          <Text strong style={{ fontSize: 14, display: 'block', marginBottom: 8 }}>{section.heading}</Text>
          <div style={{ fontSize: 13, lineHeight: 1.6, color: 'var(--text2)', whiteSpace: 'pre-wrap' }}>
            {renderInlineLinks(section.body, assets)}
          </div>
        </Card>
      ))}
    </Space>
  )
}

// 解析 [text](target) 内联链接：
//   asset:<id>  → 该附件的下载地址（target=_blank 下载）
//   chrome://、edge://、about:// 等 → 浏览器禁止网页直接打开，点击复制到剪贴板
//   http(s)/ws(s):// → 普通外链
const LINK_RE = /\[([^\]]+)\]\(([^)]+)\)/g

function renderInlineLinks(body: string, assets?: McpServiceManifest['assets']): React.ReactNode[] {
  const out: React.ReactNode[] = []
  let last = 0
  let m: RegExpExecArray | null
  LINK_RE.lastIndex = 0
  while ((m = LINK_RE.exec(body)) !== null) {
    if (m.index > last) out.push(body.slice(last, m.index))
    out.push(<HelpLink key={`${m.index}-${m[1]}`} text={m[1]} target={m[2]} assets={assets} />)
    last = m.index + m[0].length
  }
  if (last < body.length) out.push(body.slice(last))
  return out
}

function HelpLink({ text, target, assets }: { text: string; target: string; assets?: McpServiceManifest['assets'] }) {
  // 附件下载链接：asset:<id> → 解析为后端注入的 download_url
  if (target.startsWith('asset:')) {
    const id = target.slice('asset:'.length)
    const asset = assets?.find(a => a.id === id)
    if (asset?.download_url) {
      return (
        <a href={asset.download_url} target="_blank" rel="noreferrer" download style={{ color: 'var(--primary)', textDecoration: 'underline' }}>
          {text}
        </a>
      )
    }
    return <Text code style={{ fontSize: 12 }}>{text}</Text>
  }
  // 普通外链 / 浏览器内部地址（chrome:// 等）：新标签打开
  return (
    <a href={target} target="_blank" rel="noreferrer" style={{ color: 'var(--primary)', textDecoration: 'underline' }}>
      {text}
    </a>
  )
}

function AssetsContent({ assets }: { assets: NonNullable<McpServiceManifest['assets']> }) {
  return (
    <div>
      <Space align="center" size={8} style={{ marginBottom: 10 }}>
        <Text strong>附件下载</Text>
        <Text type="secondary" style={{ fontSize: 11 }}>{assets.length} 个文件</Text>
      </Space>
      <Space wrap size={[8, 8]}>
        {assets.map(asset => (
          <a
            key={asset.id}
            href={asset.download_url || '#'}
            target="_blank"
            rel="noreferrer"
            style={{ textDecoration: 'none' }}
          >
            <Card size="small" style={{ minWidth: 200 }}>
              <Text strong style={{ fontSize: 12 }}>{asset.label}</Text>
              <div><Text type="secondary" style={{ fontSize: 11 }} code>{asset.file_name}</Text></div>
              {asset.description && <Text type="secondary" style={{ fontSize: 11 }}>{asset.description}</Text>}
            </Card>
          </a>
        ))}
      </Space>
    </div>
  )
}

function SopPanel({ serviceName }: { serviceName: string }) {
  const [files, setFiles] = useState<McpSopFile[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true); setError(null)
    try {
      const data = await getMcpServiceSop(serviceName)
      setFiles(data.files || [])
    } catch (e: any) {
      setError(e?.message || '加载 SOP 失败')
    } finally { setLoading(false) }
  }, [serviceName])

  useEffect(() => { load() }, [load])

  const update = (name: string, content: string) => {
    setFiles(list => list.map(f => f.name === name ? { ...f, content } : f))
  }

  const save = async () => {
    setSaving(true)
    try {
      await saveMcpServiceSop(serviceName, files)
      message.success('SOP 已保存')
      await load()
    } catch (e: any) {
      message.error(e?.response?.data?.detail || e?.message || '保存 SOP 失败')
    } finally { setSaving(false) }
  }

  if (loading) return <Empty description="加载中..." />
  if (error) return <Text type="danger">{error}</Text>
  if (files.length === 0) return <Empty description="该服务暂无 SOP 文件。" />

  return (
    <div>
      <Space align="center" size={8} style={{ marginBottom: 12 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>直接编辑源文件，保存即写回磁盘（仅支持覆盖已存在的 .md）。</Text>
        <Button size="small" type="primary" loading={saving} onClick={save}>保存全部</Button>
      </Space>
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        {files.map(f => (
          <Card key={f.name} size="small" title={<Text code>{f.name}</Text>}>
            <Input.TextArea
              value={f.content}
              onChange={e => update(f.name, e.target.value)}
              autoSize={{ minRows: 8, maxRows: 24 }}
              style={{ fontFamily: 'var(--fontM)' }}
            />
          </Card>
        ))}
      </Space>
    </div>
  )
}

// =============================================================================
// 小工具
// =============================================================================

function categoryEmoji(cat: string): string {
  const map: Record<string, string> = {
    browser: '🌐', search: '🔍', file: '📁', code: '💻', media: '🖼️', custom: '🧩',
  }
  return map[cat] || '🧩'
}

function categoryLabel(c: string): string {
  return ({
    '全部': '全部', browser: '浏览器', search: '搜索', file: '文件', code: '代码', media: '媒体', custom: '自定义',
  } as Record<string, string>)[c] || c
}

function runtimeStatusLabel(status?: string | null): string {
  return ({ loaded: '运行中', stopped: '已停止', error: '异常', restarting: '重启中' } as Record<string, string>)[status || ''] || '未启动'
}

function runtimeStatusColor(status?: string | null): string {
  return ({ loaded: 'var(--green)', stopped: 'var(--text2)', error: 'var(--red)', restarting: 'var(--yellow)' } as Record<string, string>)[status || ''] || 'var(--text2)'
}

// 默认 home_actions（自定义 MCP 无 manifest 时使用）
const DEFAULT_HOME_ACTIONS: McpManifestAction[] = [
  { id: 'info', label: '基础信息', icon: '📋', panel: 'info' },
  { id: 'env', label: '环境变量', icon: '🔧', panel: 'env' },
  { id: 'users', label: '用户管理', icon: '👤', panel: 'users' },
  { id: 'config', label: '连接配置', icon: '🔗', panel: 'config' },
  { id: 'tools', label: '工具列表', icon: '🛠', panel: 'tools' },
]

const DEFAULT_PANELS: NonNullable<McpServiceManifest['panels']> = {
  info: { kind: 'info', read_only: false },
  env: { kind: 'env', read_only: false },
  users: { kind: 'users', read_only: false, reload_after_save: true },
  config: { kind: 'config', read_only: true, copyable: true },
  tools: { kind: 'tools', read_only: true },
}

// 内置服务里拥有 sop/ 目录的名单（前端据此决定是否显示 SOP tab）。
// 与后端 _BUILTIN_MANIFEST_DIRS + sop 目录保持一致。
const BUILTIN_WITH_SOP = new Set<string>(['cdp-bridge'])

// 代码块样式（pre 无法直接用 AntD 组件，保持与全局变量一致的配色）
const codeBlock: React.CSSProperties = {
  margin: 0, padding: 12, background: 'var(--bg2)', border: '1px solid var(--border)', borderRadius: 8,
  color: 'var(--text)', fontSize: 12, overflow: 'auto', whiteSpace: 'pre-wrap', fontFamily: 'var(--fontM)',
}
