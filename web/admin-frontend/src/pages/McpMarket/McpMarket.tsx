import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { ArrowLeftOutlined } from '@ant-design/icons'
import { AutoComplete, Button, Card, Checkbox, Collapse, Descriptions, Empty, Form, Input, InputNumber, Modal, Segmented, Select, Space, Switch, Table, Tabs, Tag, Tooltip, Typography, message } from 'antd'
import { AdminPage, StatGrid, StatCard } from '../shared/AdminPage'
import { McpServiceDialog } from './McpServiceDialog'
import {
  listMcpServices, listMcpCatalog, deleteMcpService,
  testMcpService, getMcpServiceTools, listMcpEnvVars, saveMcpEnvVars, getMcpClientConfig,
  listMcpUsers, createMcpUser, updateMcpUser, deleteMcpUser, rotateMcpUserToken,
  getMcpMarketSettings, setMcpUserServices,
  listMcpServiceManifests, reloadMcpService,
  getMcpRuntimeSettings, updateMcpRuntimeSettings, restartMcpRuntime,
  getMcpServiceConfiguration, listMcpResource, createMcpResource, updateMcpResource, deleteMcpResource,
  rotateMcpResourceToken, revokeMcpResourceToken,
  queryMcpView, executeMcpAction,
  getMcpServiceSop, saveMcpServiceSop,
  type McpService, type CreateMcpPayload, type UpdateMcpPayload,
  type McpTool, type McpEnvVar, type McpClientConfig, type McpUser,
  type McpServiceManifest, type McpServiceManifestEntry, type McpManifestAction,
  type McpConfigField,
  type McpSopFile,
  type McpMarketSettings,
  type McpRuntimeSettings, type McpConfigurationContract, type McpResourceDefinition, type McpApplyResult,
  type McpViewDefinition, type McpActionDefinition, type McpReferenceOptions,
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
  const [settingsOpen, setSettingsOpen] = useState(false)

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
      message[result.ok ? 'success' : 'error'](result.ok ? `配置与可达性检查成功: ${result.message || '目标可访问'}` : `配置与可达性检查失败: ${result.error}`)
    } catch (e: any) {
      message.error(`测试失败: ${e?.message}`)
    }
    setTesting(null)
  }

  const handleRestartRuntime = async (onDone?: () => void) => {
    Modal.confirm({
      title: '重启整个 MCP 服务（127.0.0.1:8003）？',
      content: '将终止当前 MCP Runtime 子进程并重新拉起，期间所有 MCP 工具短暂不可用。若刚修改了端口，重启后以新端口生效。',
      okText: '重启',
      cancelText: '取消',
      onOk: async () => {
        try {
          const result = await restartMcpRuntime()
          message[result.ok ? 'success' : 'error'](result.ok ? `MCP 服务已重启 · ${result.display_host}:${result.port}` : `重启失败: ${result.error}`)
        } catch (e: any) {
          message.error(`重启失败: ${e?.message}`)
        } finally {
          await load()
          onDone?.()
        }
      },
    })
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
      actions={<Space><Button onClick={() => setSettingsOpen(true)}>⚙ MCP 设置</Button><Button type="primary" onClick={handleCreate}>+ 注册自定义 MCP</Button></Space>}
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

      <McpMarketSettings open={settingsOpen} onClose={() => setSettingsOpen(false)} onChanged={load} onRestartRuntime={handleRestartRuntime} />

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

function McpMarketSettings({ open, onClose, onChanged, onRestartRuntime }: {
  open: boolean
  onClose: () => void
  onChanged: () => void
  onRestartRuntime: (onDone?: () => void) => void
}) {
  const [settings, setSettings] = useState<McpMarketSettings | null>(null)
  const [loading, setLoading] = useState(false)
  const [busy, setBusy] = useState(false)
  const [editing, setEditing] = useState<McpUser | null | undefined>(undefined)
  const [runtimeSettings, setRuntimeSettings] = useState<McpRuntimeSettings>({ port: 8003, display_host: '127.0.0.1' })
  const [runtimeBusy, setRuntimeBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [market, runtime] = await Promise.all([getMcpMarketSettings(), getMcpRuntimeSettings()])
      setSettings(market)
      setRuntimeSettings(runtime)
    } catch (e: any) { message.error(e?.message || '加载 MCP 设置失败') }
    finally { setLoading(false) }
  }, [])

  useEffect(() => { if (open) load() }, [open, load])

  const saveRuntimeSettings = async () => {
    setRuntimeBusy(true)
    try {
      const saved = await updateMcpRuntimeSettings({ port: runtimeSettings.port, display_host: runtimeSettings.display_host })
      setRuntimeSettings(saved)
      message.success('MCP Runtime 设置已保存；端口修改需重启后生效')
    } catch (e: any) {
      message.error(e?.message || '保存 MCP Runtime 设置失败')
    } finally { setRuntimeBusy(false) }
  }

  const userServices = (userId: number) => settings?.users.find(user => user.id === userId)?.service_ids || []
  const saveUser = async (values: Record<string, unknown>) => {
    setBusy(true)
    try {
      const serviceIds = (values.service_ids as number[] | undefined) || []
      const payload = { name: String(values.name || '').trim(), description: String(values.description || ''), enabled: Boolean(values.enabled), chat_enabled: Boolean(values.chat_enabled) }
      if (editing) {
        await updateMcpUser(editing.id, payload)
        await setMcpUserServices(editing.id, serviceIds)
      } else {
        const created = await createMcpUser(payload)
        await setMcpUserServices(created.id, serviceIds)
        if (created.token && !created.masked) await navigator.clipboard.writeText(created.token)
        message.success('MCP 用户已创建，完整 token 已复制到剪贴板')
      }
      setEditing(undefined); await load(); await onChanged()
    } catch (e: any) { message.error(e?.message || '保存 MCP 用户失败') }
    finally { setBusy(false) }
  }

  const rotateToken = (user: McpUser) => Modal.confirm({
    title: `重置 ${user.name} 的 token？`, content: '旧 token 会立即失效，相关服务会自动热重载。', okType: 'danger',
    onOk: async () => {
      const updated = await rotateMcpUserToken(user.id)
      await navigator.clipboard.writeText(updated.token)
      message.success('新 token 已复制到剪贴板'); await load(); await onChanged()
    },
  })
  const removeUser = (user: McpUser) => Modal.confirm({
    title: `删除 MCP 用户 ${user.name}？`, content: '其所有服务授权和 CDP 客户端配置也会移除。', okType: 'danger',
    onOk: async () => { await deleteMcpUser(user.id); await load(); await onChanged() },
  })

  return <Modal open={open} title="MCP 设置" onCancel={onClose} footer={null} width={920} destroyOnClose>
    <Card size="small" title="MCP Runtime 服务" style={{ marginBottom: 16 }}>
      <Paragraph type="secondary">配置整个 MCP Runtime 服务。默认监听 127.0.0.1:8003；“连接显示 IP”仅用于连接配置中的 SSE / WebSocket 地址。</Paragraph>
      <Space wrap align="end">
        <div><Text type="secondary" style={{ display: 'block', marginBottom: 4 }}>运行端口</Text><Input type="number" min={1} max={65535} value={runtimeSettings.port} onChange={e => setRuntimeSettings(v => ({ ...v, port: Number(e.target.value) || 8003 }))} style={{ width: 140 }} /></div>
        <div><Text type="secondary" style={{ display: 'block', marginBottom: 4 }}>连接显示 IP</Text><Input value={runtimeSettings.display_host} onChange={e => setRuntimeSettings(v => ({ ...v, display_host: e.target.value }))} placeholder="127.0.0.1" style={{ width: 240 }} /></div>
        <Button type="primary" loading={runtimeBusy} onClick={saveRuntimeSettings}>保存 Runtime 设置</Button>
        <Button danger onClick={() => onRestartRuntime(load)}>↻ 重启整个 MCP 服务</Button>
      </Space>
      <Text code style={{ display: 'block', marginTop: 12 }}>{runtimeSettings.connection_base || `http://${runtimeSettings.display_host || '127.0.0.1'}:${runtimeSettings.port || 8003}`}</Text>
    </Card>
    <Paragraph type="secondary">MCP 用户在所有服务间共享。在此创建用户、管理 token，并分配每个用户可访问的 MCP 服务。</Paragraph>
    <Button type="primary" size="small" onClick={() => setEditing(null)} style={{ marginBottom: 12 }}>+ 创建 MCP 用户</Button>
    <Table size="small" loading={loading} rowKey="id" dataSource={settings?.users || []} pagination={false} columns={[
      { title: '用户', render: (_, user) => <><Text strong>{user.name}</Text><Text type="secondary" style={{ display: 'block', fontSize: 11 }}>{user.description || '-'}</Text></> },
      { title: '状态', width: 90, render: (_, user) => <Tag color={user.enabled ? 'green' : 'default'}>{user.enabled ? '启用' : '停用'}</Tag> },
      { title: '可访问 MCP', render: (_, user) => <Space wrap size={[4, 4]}>{userServices(user.id).map(id => { const svc = settings?.services.find(item => item.id === id); return <Tag key={id}>{svc?.display_name || id}</Tag> }) || '-'}</Space> },
      { title: '操作', width: 220, render: (_, user) => <Space size={4}><Button size="small" onClick={() => setEditing(user)}>编辑与授权</Button><Button size="small" onClick={() => rotateToken(user)}>重置 token</Button><Button size="small" danger onClick={() => removeUser(user)}>删除</Button></Space> },
    ]} />
    <Modal open={editing !== undefined} title={editing ? `编辑 ${editing.name}` : '创建 MCP 用户'} footer={null} onCancel={() => setEditing(undefined)} destroyOnClose>
      <Form layout="vertical" initialValues={editing ? { ...editing, service_ids: userServices(editing.id) } : { enabled: true, chat_enabled: false, service_ids: [] }} onFinish={saveUser}>
        <Form.Item name="name" label="用户名称" rules={[{ required: true }]}><Input /></Form.Item>
        <Form.Item name="description" label="说明"><Input /></Form.Item>
        <Form.Item name="enabled" label="启用" valuePropName="checked"><Switch /></Form.Item>
        <Form.Item name="chat_enabled" label="允许网页 Agent 对话" valuePropName="checked"><Switch /></Form.Item>
        <Form.Item name="service_ids" label="可访问 MCP 服务"><Select mode="multiple" options={(settings?.services || []).map(service => ({ value: service.id, label: `${service.display_name}${service.auth_enabled ? '' : '（无需鉴权）'}` }))} /></Form.Item>
        <Button htmlType="submit" type="primary" loading={busy}>保存</Button>
      </Form>
    </Modal>
  </Modal>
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
  onTest, onEdit, onManage, onDelete,
}: {
  services: McpService[]
  manifests: Record<string, McpServiceManifest>
  testing: number | null
  onTest: (id: number) => void
  onEdit: (svc: McpService) => void
  onManage: (svc: McpService, panel: string) => void
  onDelete: (id: number, removable: boolean) => void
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
                    {testing === svc.id ? '检查中' : '检查配置/可达性'}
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
  const [contract, setContract] = useState<McpConfigurationContract | null>(null)
  const hasSop = !!service?.builtin && !!service?.name && BUILTIN_WITH_SOP.has(service.name)
  const hasAssets = !!(manifest?.assets && manifest.assets.length > 0)
  const hasHelp = !!manifest?.help
  const agentConfigFields = manifest?.agent_config?.fields ?? []
  const hasAgentConfig = agentConfigFields.length > 0

  useEffect(() => {
    if (!service || Number(manifest?.schema || 1) < 2) { setContract(null); return }
    let cancelled = false
    getMcpServiceConfiguration(service.id)
      .then(value => { if (!cancelled) setContract(value) })
      .catch(e => { if (!cancelled) { setContract(null); message.error(e?.message || '加载配置契约失败') } })
    return () => { cancelled = true }
  }, [service?.id, manifest?.schema])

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
          contract={contract}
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
      width="90vw"
      style={{ maxWidth: 1400 }}
      styles={{ body: { maxHeight: '85vh', overflow: 'auto' } }}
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

function ManifestPanel({ service, panelId, panel, title, contract, onChanged }: {
  service: McpService
  panelId: string
  panel: NonNullable<McpServiceManifest['panels']>[string]
  title: string
  contract: McpConfigurationContract | null
  onChanged: () => void
}) {
  if (panel.kind === 'info') return <InfoPanel service={service} />
  if (panel.kind === 'env') return <EnvPanel service={service} onChanged={onChanged} />
  if (panel.kind === 'tools') return <ToolsPanel service={service} />
  if (panel.kind === 'config') return <ConfigPanel service={service} copyable={panel.copyable} />
  if (panel.kind === 'resource') return <ResourcePanel service={service} resources={panel.resources || []} contract={contract} onChanged={onChanged} />
  if (panel.kind === 'view') return <ConfigurationViewPanel service={service} viewKey={panel.view || ''} definition={contract?.views[panel.view || '']} renderer={panel.ui?.renderer} />
  if (panel.kind === 'action') return <ConfigurationActionPanel service={service} actionKey={panel.action || ''} definition={contract?.actions[panel.action || '']} renderer={panel.ui?.renderer} />
  return (
    <Empty description={`未知面板类型：${panel.kind}（${title} / ${panelId}）`} />
  )
}

function notifyApply(meta: { apply?: McpApplyResult | null } | undefined, successText: string) {
  const apply = meta?.apply
  if (!apply || apply.state === 'applied' || apply.ok === true) message.success(successText)
  else if (apply.state === 'failed') message.error(`${successText}，但 Runtime 应用失败：${apply.error || apply.message || '未知错误'}`)
  else message.warning(`${successText}，等待 Runtime 应用${apply.error || apply.message ? `：${apply.error || apply.message}` : ''}`)
}

function isRevisionConflict(error: any) {
  return error?.response?.status === 409
}

function ResourceFields({ definition, record, referenceOptions }: {
  definition: McpResourceDefinition
  record?: Record<string, any> | null
  referenceOptions?: McpReferenceOptions
}) {
  const order = definition.ui?.order || Object.keys(definition.schema.properties || {})
  const required = new Set(definition.schema.required || [])
  return <>{order.map(key => {
    const field = definition.schema.properties[key]
    if (!field || field.readOnly) return null
    const label = field.title || key
    const secretState = field['x-secret'] ? record?._secrets?.[key]?.state : undefined
    const labelNode = secretState ? <Space size={6}>{label}<Tag color={secretState === 'set' ? 'green' : 'default'} bordered={false}>{secretState === 'set' ? '已设置' : '未设置'}</Tag></Space> : label
    const rules = required.has(key) ? [{ required: !record || !field['x-secret'] || secretState !== 'set', message: `请填写${label}` }] : undefined
    if (field.type === 'boolean') return <Form.Item key={key} name={key} label={labelNode} valuePropName="checked"><Switch /></Form.Item>
    if (field['x-reference']) return <Form.Item key={key} name={key} label={labelNode} rules={rules}><Select showSearch optionFilterProp="label" options={referenceOptions?.[field['x-reference']] || []} placeholder={`请选择${label}`} /></Form.Item>
    if (Array.isArray(field.enum)) return <Form.Item key={key} name={key} label={labelNode} rules={rules}><Select options={field.enum.map(value => ({ value, label: String(value) }))} /></Form.Item>
    if (field.type === 'integer' || field.type === 'number') return <Form.Item key={key} name={key} label={labelNode} rules={rules}><InputNumber style={{ width: '100%' }} precision={field.type === 'integer' ? 0 : undefined} min={field.minimum} max={field.maximum} /></Form.Item>
    const input = field['x-secret'] ? <Input.Password autoComplete="new-password" placeholder={secretState === 'set' ? '已设置；留空保持不变' : undefined} /> : <Input />
    return <Form.Item key={key} name={key} label={labelNode} rules={rules}>{input}</Form.Item>
  })}</>
}

function CdpClientsCollection({ service, resourceKey, definition, sessionsViewKey, referenceOptions, onChanged }: {
  service: McpService; resourceKey: string; definition: McpResourceDefinition; sessionsViewKey?: string; referenceOptions?: McpReferenceOptions; onChanged: () => void
}) {
  const [rows, setRows] = useState<Record<string, any>[]>([])
  const users = (referenceOptions?.mcp_users || []).map(user => ({ user_id: Number(user.value), name: user.label }))
  const [sessions, setSessions] = useState<Array<{ user_id: number; clients: Array<{ client_id: string; connected: boolean; pages: unknown[] }> }>>([])
  const [loading, setLoading] = useState(false)
  const [editing, setEditing] = useState<Record<string, any> | null | undefined>(undefined)
  const [oneTimeToken, setOneTimeToken] = useState<{ name: string; token: string } | null>(null)
  const idField = definition.ui?.idField || 'id'

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [resource, view] = await Promise.all([
        listMcpResource(service.id, resourceKey),
        sessionsViewKey ? queryMcpView(service.id, sessionsViewKey).catch(() => null) : Promise.resolve(null),
      ])
      setRows(Array.isArray(resource.data) ? resource.data as Record<string, any>[] : [])
      const viewData = view?.data as { contexts?: typeof sessions } | undefined
      setSessions(viewData?.contexts || [])
    } catch (e: any) { message.error(e?.message || '加载 CDP 客户端失败') }
    finally { setLoading(false) }
  }, [service.id, resourceKey, sessionsViewKey])
  useEffect(() => { load() }, [load])

  const showToken = (row: Record<string, any>) => {
    if (typeof row.token === 'string' && row.token) setOneTimeToken({ name: String(row.name || 'CDP 客户端'), token: row.token })
  }
  const save = async (values: Record<string, unknown>) => {
    try {
      let result
      if (editing?.[idField] != null) result = await updateMcpResource(service.id, resourceKey, editing[idField], values, { expectedRevision: Number(editing.revision) || undefined })
      else result = await createMcpResource(service.id, resourceKey, values)
      if (!editing) showToken(result.data as Record<string, any>)
      setEditing(undefined); await load(); await onChanged()
      notifyApply(result.meta, editing ? 'CDP 客户端已保存' : 'CDP 客户端已创建')
    } catch (e: any) { if (isRevisionConflict(e)) await load(); message.error(isRevisionConflict(e) ? '配置已被其他操作修改，已刷新，请重试' : (e?.response?.data?.detail || e?.message || '保存 CDP 客户端失败')) }
  }
  const rotate = (row: Record<string, any>) => Modal.confirm({
    title: `轮换 ${row.name} 的 CDP token？`, content: '旧 token 会立即失效，已连接的扩展将断开。新 token 仅显示一次。', okType: 'danger',
    onOk: async () => { const result = await rotateMcpResourceToken(service.id, resourceKey, row[idField], Number(row.revision) || undefined); showToken(result.data as Record<string, any>); await load(); await onChanged(); notifyApply(result.meta, 'CDP token 已轮换') },
  })
  const remove = (row: Record<string, any>) => Modal.confirm({
    title: `删除 CDP 客户端 ${row.name}？`, content: '客户端 token 会立即失效，现有连接将断开。', okType: 'danger',
    onOk: async () => { const result = await deleteMcpResource(service.id, resourceKey, row[idField], { expectedRevision: Number(row.revision) || undefined }); await load(); await onChanged(); notifyApply(result.meta, 'CDP 客户端已删除') },
  })
  const revoke = (row: Record<string, any>) => Modal.confirm({
    title: `停用 ${row.name}？`, content: '客户端 token 会被撤销，现有连接将断开；如需恢复请重新轮换 token。', okType: 'danger',
    onOk: async () => { const result = await revokeMcpResourceToken(service.id, resourceKey, row[idField], Number(row.revision) || undefined); await load(); await onChanged(); notifyApply(result.meta, 'CDP 客户端已撤销') },
  })
  const userName = (id: unknown) => users.find(user => user.user_id === Number(id))?.name || `用户 #${id}`
  const runtimeClient = (row: Record<string, any>) => sessions.find(ctx => Number(ctx.user_id) === Number(row.user_id))?.clients?.find(client => String(client.client_id) === String(row.client_id))
  const formUsers = users.map(user => ({ value: user.user_id, label: user.name }))

  return <Card size="small" title={definition.title} extra={<Button size="small" type="primary" disabled={users.length === 0} onClick={() => setEditing(null)}>+ 创建客户端</Button>}>
    {users.length === 0 && <Paragraph type="warning">暂无已授权访问此服务的 MCP 用户。请先在右上角「MCP 设置」中授权用户。</Paragraph>}
    {rows.length === 0 ? <Empty description={loading ? '加载中...' : '暂无 CDP 客户端'} /> : <Collapse items={rows.map(row => {
      const live = runtimeClient(row); const pageCount = live?.pages?.length || 0; const connected = !!live?.connected
      return {
        key: String(row[idField]),
        label: <Space wrap size={[6, 4]}><Text strong>{String(row.name || row[idField])}</Text><Text type="secondary">{userName(row.user_id)}</Text><Tag color={connected ? 'green' : 'default'}>{connected ? '在线' : '离线'}</Tag><Text type="secondary">网页 {pageCount}</Text><Text code type="secondary">{String(row.token_hint || 'token 未设置')}</Text></Space>,
        children: <Space direction="vertical" style={{ width: '100%' }}><Descriptions size="small" column={2} items={[
          { key: 'alias', label: '别名', children: String(row.name || '-') }, { key: 'user', label: '所属用户', children: userName(row.user_id) },
          { key: 'client', label: '客户端 ID', children: <Text code>{String(row.client_id || '-')}</Text> }, { key: 'token', label: 'Token 状态', children: <Text code>{String(row.token_hint || '已撤销')}</Text> },
        ]} /><Space><Button size="small" onClick={() => setEditing(row)}>编辑</Button><Button size="small" onClick={() => rotate(row)}>轮换 token</Button>{row.token_hint && <Button size="small" danger onClick={() => revoke(row)}>撤销 token</Button>}<Button size="small" danger onClick={() => remove(row)}>删除</Button></Space></Space>,
      }
    })} />}
    <Modal open={editing !== undefined} title={editing ? `编辑 ${editing.name}` : '创建 CDP 客户端'} footer={null} onCancel={() => setEditing(undefined)} destroyOnClose>
      <Form layout="vertical" initialValues={editing || { enabled: true }} onFinish={save}><ResourceFields definition={definition} record={editing} referenceOptions={{ mcp_users: formUsers }} /><Button htmlType="submit" type="primary">保存</Button></Form>
    </Modal>
    <Modal open={!!oneTimeToken} title={`${oneTimeToken?.name || ''} 的 CDP token`} okText="我已保存" cancelButtonProps={{ style: { display: 'none' } }} onOk={() => setOneTimeToken(null)} closable={false} maskClosable={false}>
      <Paragraph type="warning">完整 token 仅显示这一次。请立即复制并安全保存，关闭后无法再次查看。</Paragraph>
      <Input.TextArea readOnly autoSize={{ minRows: 3, maxRows: 6 }} value={oneTimeToken?.token} />
      <Button type="primary" style={{ marginTop: 12 }} onClick={async () => { if (oneTimeToken?.token) { await navigator.clipboard.writeText(oneTimeToken.token); message.success('完整 CDP token 已复制') } }}>复制完整 token</Button>
    </Modal>
  </Card>
}

function ResourceCollection({ service, resourceKey, definition, parentId, onChanged }: {
  service: McpService; resourceKey: string; definition: McpResourceDefinition; parentId?: number; onChanged: () => void
}) {
  const [rows, setRows] = useState<Record<string, unknown>[]>([])
  const [loading, setLoading] = useState(false)
  const [editing, setEditing] = useState<Record<string, unknown> | null | undefined>(undefined)
  const idField = definition.ui?.idField || 'id'
  const columns = definition.ui?.columns || [definition.ui?.displayField || idField]
  const load = useCallback(async () => {
    setLoading(true)
    try { const result = await listMcpResource(service.id, resourceKey, parentId); setRows(Array.isArray(result.data) ? result.data : []) }
    catch (e: any) { message.error(e?.message || `加载${definition.title}失败`) }
    finally { setLoading(false) }
  }, [service.id, resourceKey, parentId, definition.title])
  useEffect(() => { load() }, [load])
  const save = async (values: Record<string, unknown>) => {
    try {
      let result
      if (editing && editing[idField] != null) result = await updateMcpResource(service.id, resourceKey, editing[idField] as string | number, values, { parentId, expectedRevision: Number(editing.revision) || undefined })
      else result = await createMcpResource(service.id, resourceKey, values, parentId)
      const value = await result
      setEditing(undefined); await load(); await onChanged()
      notifyApply(value.meta, `${definition.title}已保存`)
    } catch (e: any) { if (isRevisionConflict(e)) await load(); message.error(isRevisionConflict(e) ? '配置已被其他操作修改，已刷新，请重试' : (e?.message || `保存${definition.title}失败`)) }
  }
  const remove = (row: Record<string, unknown>) => Modal.confirm({
    title: `删除${definition.title}？`, okType: 'danger',
    onOk: async () => { const result = await deleteMcpResource(service.id, resourceKey, row[idField] as string | number, { parentId, expectedRevision: Number(row.revision) || undefined }); await load(); await onChanged(); notifyApply(result.meta, `${definition.title}已删除`) },
  })
  const actionColumn = definition.capabilities.some(capability => ['update', 'delete'].includes(capability)) ? [{
    title: '操作', width: 130,
    render: (_: unknown, row: Record<string, unknown>) => <Space>
      {definition.capabilities.includes('update') && <Button size="small" onClick={() => setEditing(row)}>编辑</Button>}
      {definition.capabilities.includes('delete') && <Button size="small" danger onClick={() => remove(row)}>删除</Button>}
    </Space>,
  }] : []
  return <Card size="small" title={definition.title} extra={definition.capabilities.includes('create') && <Button size="small" type="primary" onClick={() => setEditing(null)}>+ 添加</Button>}>
    <Table size="small" loading={loading} rowKey={row => String(row[idField])} pagination={false} dataSource={rows} columns={[
      ...columns.map(key => ({ title: definition.schema.properties[key]?.title || key, dataIndex: key, ellipsis: true, render: (value: unknown) => typeof value === 'boolean' ? <Tag color={value ? 'green' : 'default'}>{value ? '是' : '否'}</Tag> : String(value ?? '-') })),
      ...actionColumn,
    ]} />
    <Modal open={editing !== undefined} title={`${editing ? '编辑' : '添加'}${definition.title}`} footer={null} onCancel={() => setEditing(undefined)} destroyOnClose>
      <Form layout="vertical" initialValues={editing || Object.fromEntries(Object.entries(definition.schema.properties).filter(([, field]) => field.default !== undefined).map(([key, field]) => [key, field.default]))} onFinish={save}>
        <ResourceFields definition={definition} record={editing} />
        <Button htmlType="submit" type="primary">保存</Button>
      </Form>
    </Modal>
  </Card>
}

function resourceRenderer(definition: McpResourceDefinition) {
  return definition.ui?.renderer
}

function ResourcePanel({ service, resources, contract, onChanged }: { service: McpService; resources: string[]; contract: McpConfigurationContract | null; onChanged: () => void }) {
  const [parents, setParents] = useState<Record<string, unknown>[]>([])
  const [parentRevision, setParentRevision] = useState(0)
  const parentKey = resources.find(key => !contract?.resources[key]?.relation)
  useEffect(() => {
    if (!contract || !parentKey || contract.resources[parentKey]?.cardinality !== 'collection') return
    listMcpResource(service.id, parentKey).then(result => setParents(Array.isArray(result.data) ? result.data : [])).catch(() => setParents([]))
  }, [contract, parentKey, service.id, parentRevision])
  if (!contract) return <Empty description="加载配置契约中..." />
  return <Space direction="vertical" size={12} style={{ width: '100%' }}>{resources.map(key => {
    const definition = contract.resources[key]
    if (!definition) return <Empty key={key} description={`配置资源不存在：${key}`} />
    if (definition.cardinality === 'singleton') return <SingletonResourceForm key={key} service={service} resourceKey={key} definition={definition} onChanged={onChanged} />
    if (resourceRenderer(definition) === 'cdp_clients') {
      const sessionsViewKey = Object.entries(contract.views).find(([, view]) => view.ui?.renderer === 'cdp_sessions')?.[0]
      return <CdpClientsCollection key={key} service={service} resourceKey={key} definition={definition} sessionsViewKey={sessionsViewKey} referenceOptions={contract.reference_options} onChanged={onChanged} />
    }
    if (definition.relation?.parentResource) {
      const parentDefinition = contract.resources[definition.relation.parentResource]
      const parentIdField = parentDefinition?.ui?.idField || 'id'
      return parents.length === 0 ? <Empty key={key} description="请先创建上级配置" /> : <Collapse key={key} items={parents.map(parent => {
        const parentId = Number(parent[parentIdField])
        const parentLabel = String(parent[parentDefinition?.ui?.displayField || parentIdField] || parent[parentIdField])
        return { key: String(parentId), label: <Space><Text strong>{parentLabel}</Text><Text type="secondary">{definition.title}</Text></Space>, children: <ResourceCollection service={service} resourceKey={key} definition={definition} parentId={parentId} onChanged={onChanged} /> }
      })} />
    }
    return <ResourceCollection key={key} service={service} resourceKey={key} definition={definition} onChanged={async () => { setParentRevision(revision => revision + 1); await onChanged() }} />
  })}</Space>
}

function SingletonResourceForm({ service, resourceKey, definition, onChanged }: { service: McpService; resourceKey: string; definition: McpResourceDefinition; onChanged: () => void }) {
  const [value, setValue] = useState<Record<string, unknown>>({})
  const [form] = Form.useForm()
  const load = useCallback(async () => { const result = await listMcpResource(service.id, resourceKey); const next = (!Array.isArray(result.data) && result.data) || {}; setValue(next as Record<string, unknown>); form.setFieldsValue(next) }, [service.id, resourceKey, form])
  useEffect(() => { load().catch(e => message.error(e?.message || '加载配置失败')) }, [load])
  return <Card size="small" title={definition.title}><Form form={form} layout="vertical" initialValues={value} onFinish={async values => { const result = await updateMcpResource(service.id, resourceKey, 'singleton', values, { expectedRevision: Number(value.revision) || undefined }); await load(); await onChanged(); notifyApply(result.meta, `${definition.title}已保存`) }}><ResourceFields definition={definition} record={value} />{definition.capabilities.includes('update') && <Button htmlType="submit" type="primary">保存</Button>}</Form></Card>
}

function GenericViewPanel({ service, viewKey, definition }: { service: McpService; viewKey: string; definition?: McpViewDefinition }) {
  const [data, setData] = useState<unknown>(null)
  const [loading, setLoading] = useState(false)
  const load = useCallback(async () => {
    setLoading(true)
    try { setData((await queryMcpView(service.id, viewKey)).data) }
    catch (e: any) { message.error(e?.message || '加载视图失败') }
    finally { setLoading(false) }
  }, [service.id, viewKey])
  useEffect(() => { load() }, [load])
  return <Card size="small" title={definition?.title || viewKey} extra={<Button size="small" loading={loading} onClick={load}>刷新</Button>}><pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: 520, overflow: 'auto' }}>{JSON.stringify(data, null, 2)}</pre></Card>
}

function GenericActionPanel({ service, actionKey, definition }: { service: McpService; actionKey: string; definition?: McpActionDefinition }) {
  const [result, setResult] = useState<unknown>(null)
  const [loading, setLoading] = useState(false)
  const formDefinition: McpResourceDefinition = { title: definition?.title || actionKey, cardinality: 'singleton', binding: definition?.binding || '', capabilities: [], schema: definition?.inputSchema || { type: 'object', properties: {} } }
  return <Card size="small" title={definition?.title || actionKey}><Form layout="vertical" initialValues={Object.fromEntries(Object.entries(formDefinition.schema.properties).filter(([, field]) => field.default !== undefined).map(([key, field]) => [key, field.default]))} onFinish={async values => { setLoading(true); try { setResult((await executeMcpAction(service.id, actionKey, values)).data) } catch (e: any) { message.error(e?.message || '执行动作失败') } finally { setLoading(false) } }}><ResourceFields definition={formDefinition} /><Button htmlType="submit" type="primary" loading={loading}>执行</Button></Form>{result !== null && <pre style={{ marginTop: 16, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: 420, overflow: 'auto' }}>{JSON.stringify(result, null, 2)}</pre>}</Card>
}

function ConfigurationViewPanel({ service, viewKey, definition, renderer }: { service: McpService; viewKey: string; definition?: McpViewDefinition; renderer?: string }) {
  return viewKey && renderer === 'cdp_sessions' ? <ClientsPanel service={service} viewKey={viewKey} refreshSeconds={definition?.refresh?.interval_seconds} /> : viewKey ? <GenericViewPanel service={service} viewKey={viewKey} definition={definition} /> : <Empty description="视图配置缺少 view key" />
}

function ConfigurationActionPanel({ service, actionKey, definition, renderer }: { service: McpService; actionKey: string; definition?: McpActionDefinition; renderer?: string }) {
  const resources = definition?.ui?.resources || {}
  return renderer === 'mail_messages' ? <MailMessagesPanel service={service} actionKey={actionKey} accountsResource={resources.accounts || 'upstream_accounts'} addressesResource={resources.addresses || 'address_mappings'} /> : <GenericActionPanel service={service} actionKey={actionKey} definition={definition} />
}

// RFC 2047 encoded-word 解码，用于 MIME 头中的发件人名等显示值。
function decodeMimeEncodedWord(value: string): string {
  if (!value) return ''
  return value.replace(/=\?([^?]+)\?([bBqQ])\?([^?]*)\?=/g, (_m, charset: string, encoding: string, text: string) => {
    try {
      const enc = encoding.toLowerCase()
      let ascii = ''
      if (enc === 'b') {
        ascii = atob(text)
      } else {
        ascii = text.replace(/_/g, ' ').replace(/=([0-9A-Fa-f]{2})/g, (_h, hex: string) => String.fromCharCode(parseInt(hex, 16)))
      }
      const bytes = new Uint8Array(ascii.length)
      for (let i = 0; i < ascii.length; i++) bytes[i] = ascii.charCodeAt(i)
      return new TextDecoder(charset).decode(bytes)
    } catch {
      return text
    }
  })
}

// 从原始 MIME 中读取单个头字段值（处理折行续接）。
function readMimeHeader(raw: string, name: string): string {
  if (!raw) return ''
  const headerSection = raw.split(/\r?\n\r?\n/, 1)[0] || ''
  const lines = headerSection.split(/\r?\n/)
  for (let i = 0; i < lines.length; i++) {
    const m = lines[i].match(new RegExp(`^${name}:\\s*(.*)$`, 'i'))
    if (!m) continue
    let value = m[1]
    let j = i + 1
    while (j < lines.length && /^\s/.test(lines[j])) {
      value += ' ' + lines[j].trim()
      j++
    }
    return decodeMimeEncodedWord(value.trim())
  }
  return ''
}

// 提取发件人信息，优先使用上游已提供的字段，缺失时回退到 MIME 头解析。
function mailSender(row: Record<string, any>): { name: string; email: string } {
  const direct = row.from || row.sender || row.from_address
  if (direct && typeof direct === 'string') {
    const bracket = direct.match(/<([^>]+)>/)
    const email = bracket ? bracket[1] : (direct.match(/[\w.+-]+@[\w.-]+/) || [''])[0]
    const name = direct.replace(/<[^>]+>/, '').replace(/^"|"$/g, '').trim() || email
    return { name, email }
  }
  const value = readMimeHeader(row.raw_content || row.raw || '', 'From')
  if (!value) return { name: '', email: '' }
  const bracket = value.match(/<([^>]+)>/)
  const email = bracket ? bracket[1] : (value.match(/[\w.+-]+@[\w.-]+/) || [''])[0]
  const name = value.replace(/<[^>]+>/, '').replace(/^"|"$/g, '').trim() || email
  return { name, email }
}

// 提取发送时间，优先使用上游已提供的字段，缺失时回退到 MIME Date 头。
function formatMailDate(row: Record<string, any>): string {
  const direct = row.date || row.created_at || row.received_at || row.time
  const candidate = typeof direct === 'string' && direct ? direct : readMimeHeader(row.raw_content || row.raw || '', 'Date')
  if (!candidate) return '-'
  const d = new Date(candidate)
  if (isNaN(d.getTime())) return candidate
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

// 给邮件 HTML 注入 <base target="_blank">，使正文中的链接在新标签页打开而非导航 iframe 自身。
function withBaseTargetBlank(html: string): string {
  if (!html) return html
  if (/<head[^>]*>/i.test(html)) return html.replace(/<head[^>]*>/i, m => `${m}<base target="_blank">`)
  if (/<html[^>]*>/i.test(html)) return html.replace(/<html[^>]*>/i, m => `${m}<head><base target="_blank"></head>`)
  return `<base target="_blank">${html}`
}

function MailMessagesPanel({ service, actionKey, accountsResource, addressesResource }: { service: McpService; actionKey: string; accountsResource: string; addressesResource: string }) {
  const [configs, setConfigs] = useState<Record<string, any>[]>([])
  const [addresses, setAddresses] = useState<Record<string, any>[]>([])
  const [mailConfigId, setMailConfigId] = useState<number | undefined>()
  const [mailAddress, setMailAddress] = useState('')
  const [keyword, setKeyword] = useState('')
  const [page, setPage] = useState(1)
  const [messages, setMessages] = useState<Record<string, any>[]>([])
  const [loading, setLoading] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [viewing, setViewing] = useState<Record<string, any> | null>(null)
  const [bodyMode, setBodyMode] = useState<'raw' | 'html'>('html')
  const searchSequence = useRef(0)

  const loadConfigs = useCallback(async () => {
    try {
      const next = ((await listMcpResource(service.id, accountsResource)).data as unknown as Record<string, unknown>[])
      setConfigs(next)
      setMailConfigId(current => current || (typeof next[0]?.id === 'number' ? next[0].id : Number(next[0]?.id) || undefined))
    } catch (e: any) {
      message.error(e?.message || '加载邮箱服务失败')
    }
  }, [service.id, accountsResource])

  const loadAddresses = useCallback(async () => {
    if (!mailConfigId) { setAddresses([]); return }
    try {
      const next = ((await listMcpResource(service.id, addressesResource, mailConfigId)).data as unknown as Record<string, unknown>[])
      setAddresses(next)
    } catch (e: any) {
      message.error(e?.message || '加载邮箱地址失败')
    }
  }, [service.id, mailConfigId, addressesResource])

  const queryMessages = useCallback(async (nextPage = 1) => {
    if (!mailConfigId) { message.warning('请先选择邮箱服务'); return }
    const sequence = ++searchSequence.current
    setLoading(true)
    try {
      const params = { config_id: mailConfigId, address: mailAddress || undefined, keyword: keyword || undefined, limit: 20, offset: (nextPage - 1) * 20 }
      const data = (await executeMcpAction(service.id, actionKey, params)).data as unknown as { messages?: Record<string, unknown>[] }
      if (sequence !== searchSequence.current) return
      setMessages(data.messages || [])
      setPage(nextPage)
      setLoaded(true)
    } catch (e: any) {
      if (sequence !== searchSequence.current) return
      message.error(e?.message || '加载当前邮件失败')
    } finally {
      if (sequence === searchSequence.current) setLoading(false)
    }
  }, [service.id, actionKey, mailConfigId, mailAddress, keyword])

  useEffect(() => { loadConfigs() }, [loadConfigs])
  useEffect(() => { loadAddresses() }, [loadAddresses])
  // 选定邮箱服务后自动拉取第一页当前邮件（无需先填地址）。
  useEffect(() => {
    if (!mailConfigId) return
    setMailAddress(''); setKeyword(''); setMessages([]); setPage(1); setLoaded(false); setViewing(null)
    queryMessages(1)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mailConfigId])

  const viewingSender = viewing ? mailSender(viewing) : null
  const viewingDateLabel = viewing ? formatMailDate(viewing) : ''
  const viewingFromLabel = viewingSender
    ? viewingSender.email
      ? viewingSender.name && viewingSender.name !== viewingSender.email
        ? `${viewingSender.name} <${viewingSender.email}>`
        : viewingSender.email
      : '-'
    : '-'

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      {!viewing && (
        <Card size="small">
          <Space wrap>
            <Select
              style={{ minWidth: 220 }}
              placeholder="选择邮箱服务"
              value={mailConfigId}
              onChange={setMailConfigId}
              options={configs.map(config => ({ value: config.id, label: config.display_name }))}
            />
            <AutoComplete
              style={{ minWidth: 300 }}
              value={mailAddress}
              onChange={setMailAddress}
              allowClear
              placeholder="邮箱地址（留空查全部）"
              options={addresses.map(item => ({ value: item.address, label: item.address === item.source_address ? item.address : `${item.address}（来自 ${item.source_address}）` }))}
              filterOption={(input, option) => String(option?.value ?? '').toLowerCase().includes(input.toLowerCase())}
            >
              <Input onPressEnter={() => queryMessages(1)} />
            </AutoComplete>
            <Input value={keyword} onChange={e => setKeyword(e.target.value)} placeholder="关键词（可选）" style={{ width: 200 }} onPressEnter={() => queryMessages(1)} />
            <Button type="primary" loading={loading} onClick={() => queryMessages(1)}>搜索</Button>
          </Space>
        </Card>
      )}
      {viewing ? (
        <Card
          size="small"
          title={String(viewing.subject || viewing.title || '（无主题）')}
          styles={{ body: { padding: 12 } }}
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, height: 'calc(85vh - 130px)' }}>
            <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <Button size="small" icon={<ArrowLeftOutlined />} onClick={() => setViewing(null)} />
              <Space wrap size={[4, 4]}>
                {viewing.forwarded && <Tag color="purple">由 {viewing.forwarded_from} 转发至 {viewing.forwarded_to}</Tag>}
                <Tag color="blue">发件人：{viewingFromLabel}</Tag>
                <Tag>收件：{String(viewing.address || viewing.received_address || '-')}</Tag>
                <Tag>{viewingDateLabel}</Tag>
              </Space>
            </div>
            <div style={{ display: 'flex', justifyContent: 'flex-end', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
              <Segmented size="small" value={bodyMode} onChange={key => setBodyMode(key as 'raw' | 'html')} options={[{ label: '渲染 HTML', value: 'html' }, { label: '显示原文', value: 'raw' }]} />
            </div>
            <div style={{ flex: '1 1 auto', minHeight: 0, overflow: 'auto', border: '1px solid var(--border)' }}>
              {bodyMode === 'html'
                ? (viewing.html_content
                    ? <iframe title="邮件 HTML 预览" sandbox="allow-popups allow-popups-to-escape-sandbox" srcDoc={withBaseTargetBlank(viewing.html_content)} style={{ width: '100%', height: '100%', border: 'none' }} />
                    : <Empty style={{ padding: 24 }} description="邮件不含 HTML 正文，可切换「显示原文」查看" />)
                : <pre style={{ margin: 0, padding: 12, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{viewing.raw_content || viewing.raw || viewing.content || viewing.body || '（无原文内容）'}</pre>}
            </div>
          </div>
        </Card>
      ) : (
        <Card size="small" title="当前邮件">
          {messages.length === 0 ? <Empty description={loaded ? '没有邮件' : (loading ? '正在实时查询...' : '选择邮箱服务后自动加载当前邮件')} /> : <Table<Record<string, any>>
            size="small"
            rowKey={(row, index) => String(row.id || row.message_id || `${page}-${index}`)}
            pagination={false}
            dataSource={messages}
            tableLayout="fixed"
            scroll={{ x: 980, y: 420 }}
            columns={[
              { title: '发送者', width: 220, ellipsis: true, render: (_, row) => { const s = mailSender(row); const label = s.email ? (s.name && s.name !== s.email ? `${s.name} <${s.email}>` : s.email) : '-'; return <Tooltip title={label}><Text ellipsis style={{ display: 'block', maxWidth: 205 }}>{label}</Text></Tooltip> } },
              { title: '邮箱', width: 180, ellipsis: true, render: (_, row) => { const address = String(row.address || row.received_address || '-'); return <Tooltip title={<>{address}{row.forwarded && <div>由 {row.forwarded_from} 转发至 {row.forwarded_to}</div>}</>}><Text ellipsis style={{ display: 'block', maxWidth: 165 }}>{address}</Text></Tooltip> } },
              { title: '主题', width: 300, ellipsis: true, render: (_, row) => { const subject = String(row.subject || row.title || '（无主题）'); return <Tooltip title={subject}><Text ellipsis style={{ display: 'block', maxWidth: 285 }}>{subject}</Text></Tooltip> } },
              { title: '发送时间', width: 180, ellipsis: true, render: (_, row) => { const label = formatMailDate(row); return <Tooltip title={label}><Text ellipsis style={{ display: 'block', maxWidth: 165 }}>{label}</Text></Tooltip> } },
              { title: '操作', width: 80, fixed: 'right', render: (_, row) => <Button size="small" onClick={() => { setViewing(row); setBodyMode('html') }}>查看</Button> },
            ]}
          />}
          {messages.length > 0 && <Space style={{ marginTop: 12 }}><Button disabled={page <= 1 || loading} onClick={() => queryMessages(page - 1)}>上一页</Button><Text type="secondary">第 {page} 页</Text><Button disabled={messages.length < 20 || loading} onClick={() => queryMessages(page + 1)}>下一页</Button></Space>}
        </Card>
      )}
    </Space>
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
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async (refresh = false) => {
    setLoading(true); setError(null)
    try { setTools(await getMcpServiceTools(service.id, refresh)) }
    catch (e: any) { setTools([]); setError(e?.message || '加载工具失败') }
    finally { setLoading(false) }
  }, [service.id])

  useEffect(() => { load() }, [load])
  if (loading) return <Empty description="加载中..." />
  return (
    <div>
      <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 10 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>工具来自 MCP Runtime；刷新会覆盖本地缓存。</Text>
        <Button size="small" loading={loading} onClick={() => load(true)}>刷新工具</Button>
      </div>
      {error && <Text type="danger" style={{ display: 'block', marginBottom: 10 }}>{error}</Text>}
      {tools.length === 0 ? <Empty description="暂无工具数据。请确认 MCP Runtime 已启动后点击“刷新工具”。" /> : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(240px, 1fr))', gap: 8 }}>
          {tools.map(t => <Card key={t.name} size="small"><Text code style={{ fontSize: 12 }}>{t.name}</Text><div style={{ color: 'var(--text2)', fontSize: 12, marginTop: 4 }}>{t.description || '（无描述）'}</div></Card>)}
        </div>
      )}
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
    await copyText(JSON.stringify(config.configs.claude_desktop || config.configs.generic, null, 2), '配置模板已复制（请在客户端安全地提供 MCP 用户凭据）')
  }

  const authEnabled = !!config?.auth_enabled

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
            <Text type="secondary" style={{ fontSize: 12 }}>参数化模板（连接方需在本地安全注入 MCP 用户凭据）</Text>
            <Button size="small" onClick={() => copyText(config.token_template!, '模板 URL 已复制')}>复制模板</Button>
          </div>
          <pre style={codeBlock}>{config.token_template}</pre>
          <Text type="warning" style={{ fontSize: 11, display: 'block' }}>
            鉴权已开启：此页面只提供占位模板，不展示或拼接任何完整 MCP 用户 token。请由连接方在本地安全注入凭据。Chrome 扩展使用独立的 CDP 客户端 token，不是 MCP 用户 token。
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
        <Card size="small" title="已授权用户" style={{ marginTop: 14 }}>
          <Paragraph type="secondary" style={{ marginBottom: 8 }}>为避免管理页面泄露凭据，这里仅显示可连接用户身份；完整 MCP 用户 token 不会出现在连接配置中。</Paragraph>
          {(config?.users || []).length === 0 ? <Empty description="暂无已授权用户。请到右上角「MCP 设置」分配服务。" /> : <Space wrap>{(config?.users || []).map(user => <Tag key={user.user_id}>{user.name}</Tag>)}</Space>}
        </Card>
      )}
    </div>
  )
}

function ClientsPanel({ service, viewKey, refreshSeconds = 5 }: { service: McpService; viewKey: string; refreshSeconds?: number }) {
  type Page = { id: string; session_key?: string; page_id?: string; title?: string; url?: string; active?: boolean; status?: string; connected_at?: number; connect_at?: number; disconnect_at?: number }
  type Client = { client_id: string; name?: string; connected?: boolean; pages?: Page[]; active_count?: number }
  type Context = { user_id: number; clients?: Client[]; active_count?: number }
  const [data, setData] = useState<{ contexts?: Context[]; note?: string } | null>(null)
  const [users, setUsers] = useState<McpUser[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const reload = useCallback(() => {
    setLoading(true); setError(null)
    queryMcpView(service.id, viewKey)
      .then(result => setData(result.data as typeof data))
      .catch(e => setError(e?.message || '加载客户端列表失败'))
      .finally(() => setLoading(false))
  }, [service.id, viewKey])
  useEffect(() => { reload(); const timer = setInterval(reload, Math.max(1, refreshSeconds) * 1000); return () => clearInterval(timer) }, [reload, refreshSeconds])
  useEffect(() => { listMcpUsers().then(setUsers).catch(() => setUsers([])) }, [])

  const contexts = data?.contexts || []
  const clients = contexts.flatMap(context => (context.clients || []).map(client => ({ ...client, user_id: context.user_id })))
  const userName = (id: number) => users.find(user => user.id === Number(id))?.name || `用户 #${id}`
  const formatTime = (seconds?: number) => seconds ? new Date(seconds * 1000).toLocaleString() : '-'
  if (loading && !data) return <Empty description="加载中..." />
  if (error) return <Text type="danger">{error}</Text>

  return <div>
    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
      <Text type="secondary" style={{ fontSize: 12 }}>CDP 客户端 {clients.length} 个 · 每 {refreshSeconds} 秒自动刷新</Text>
      <Button size="small" loading={loading} onClick={reload}>手动刷新</Button>
    </div>
    {clients.length === 0 ? <Empty description={data?.note || '当前没有已连接或历史客户端。请先创建客户端并连接 Chrome 扩展。'} /> : <Collapse items={clients.map(client => {
      const pages = client.pages || []
      return {
        key: `${client.user_id}:${client.client_id}`,
        label: <Space wrap size={[6, 4]}><Text strong>{client.name || client.client_id}</Text><Text type="secondary">{userName(client.user_id)}</Text><Tag color={client.connected ? 'green' : 'default'}>{client.connected ? '在线' : '离线'}</Tag><Text type="secondary">网页 {pages.length}</Text></Space>,
        children: pages.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无网页" /> : <Collapse items={pages.map(page => ({
          key: page.id,
          label: <Space wrap size={[6, 4]}><Text strong ellipsis style={{ maxWidth: 360 }}>{page.title || '（无标题）'}</Text><Tag color={page.active ? 'green' : 'default'}>{page.active ? '已连接' : '已断开'}</Tag><Text type="secondary">Tab {page.page_id || page.id.split(':').pop()}</Text></Space>,
          children: <Descriptions size="small" bordered column={1} items={[
            { key: 'title', label: '页面标题', children: page.title || '（无标题）' },
            { key: 'url', label: '完整 URL', children: <Text copyable code style={{ overflowWrap: 'anywhere' }}>{page.url || '-'}</Text> },
            { key: 'tab', label: 'Tab ID', children: <Text code>{page.page_id || page.id.split(':').pop()}</Text> },
            { key: 'session', label: 'Session Key', children: <Text copyable code>{page.session_key || page.id}</Text> },
            { key: 'status', label: '状态', children: <Tag color={page.active ? 'green' : 'default'}>{page.status === 'connected' || page.active ? '已连接' : '已断开'}</Tag> },
            { key: 'connected', label: '连接时间', children: formatTime(page.connected_at || page.connect_at) },
          ]} />,
        }))} />,
      }
    })} />}
  </div>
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
  { id: 'config', label: '连接配置', icon: '🔗', panel: 'config' },
  { id: 'tools', label: '工具列表', icon: '🛠', panel: 'tools' },
]

const DEFAULT_PANELS: NonNullable<McpServiceManifest['panels']> = {
  info: { kind: 'info', read_only: false },
  env: { kind: 'env', read_only: false },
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
