import { useState, useEffect, useCallback, type CSSProperties } from 'react'
import {
  Alert,
  Button,
  Empty,
  Input,
  Modal,
  Select,
  Space,
  Switch,
  Tag,
  Tooltip,
  message,
} from 'antd'
import { CopyOutlined, EditOutlined, QuestionCircleOutlined } from '@ant-design/icons'
import { AdminPage, SectionCard, StatCard, StatGrid } from '../shared/AdminPage'
import {
  createModelGroup,
  deleteModelGroup,
  getModelRoutingWithFallback,
  updateModelGroup,
} from '../../api/modelRouting'
import type { ModelRoutingResponse } from '../../types/admin'

// ==================== Draft 类型 ====================

interface GroupDraft extends Record<string, unknown> {
  name: string
  remark: string
  enabled: boolean
  aliases: string[]
  models: string[]
  provider_whitelist: string[]
  provider_blacklist: string[]
  backup_model_group: string
  response_model: string
  metadata_model: string
}

type GroupModalState =
  | { mode: 'create'; draft: GroupDraft }
  | { mode: 'edit'; originalName: string; draft: GroupDraft }

// ==================== 工具函数 ====================

function textValue(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function boolValue(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : []
}

function numberValue(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string') {
    const parsed = Number(value)
    if (Number.isFinite(parsed)) return parsed
    const time = Date.parse(value)
    if (Number.isFinite(time)) return time
  }
  return fallback
}

function groupDraftFromRaw(name?: string, raw?: Record<string, unknown>): GroupDraft {
  if (!raw) {
    return {
      name: name ?? '',
      remark: '',
      enabled: true,
      aliases: [],
      models: [],
      provider_whitelist: [],
      provider_blacklist: [],
      backup_model_group: '',
      response_model: '',
      metadata_model: '',
    }
  }

  return {
    name: textValue(raw.name) || name || '',
    remark: textValue(raw.remark),
    enabled: boolValue(raw.enabled, true),
    aliases: stringList(raw.aliases),
    models: stringList(raw.models),
    provider_whitelist: stringList(raw.provider_whitelist),
    provider_blacklist: stringList(raw.provider_blacklist),
    backup_model_group: textValue(raw.backup_model_group || raw.backup_group),
    response_model: textValue(raw.response_model),
    metadata_model: textValue(raw.metadata_model),
  }
}

function groupPayload(draft: GroupDraft): Record<string, unknown> {
  return {
    name: draft.name.trim(),
    remark: draft.remark.trim(),
    enabled: draft.enabled,
    aliases: draft.aliases.map((s) => s.trim()).filter(Boolean),
    models: draft.models.map((model) => model.trim()).filter(Boolean),
    provider_whitelist: draft.provider_whitelist.map((s) => s.trim()).filter(Boolean),
    provider_blacklist: draft.provider_blacklist.map((s) => s.trim()).filter(Boolean),
    backup_model_group: draft.backup_model_group.trim() || null,
    response_model: draft.response_model.trim(),
    metadata_model: draft.metadata_model.trim() || null,
  }
}

function modelName(raw: Record<string, unknown>): string {
  return textValue(raw.model_id || raw.id || raw.name || raw.upstream_model_id)
}

function providerFilterSummary(record: Record<string, unknown>): string {
  const whitelist = stringList(record.provider_whitelist)
  const blacklist = stringList(record.provider_blacklist)
  if (whitelist.length) return `白名单：${whitelist.join(', ')}`
  if (blacklist.length) return `黑名单：${blacklist.join(', ')}`
  return '不限制渠道'
}

// 渠道白/黑名单搜索：同时按内部 name 与备注 remark 过滤，避免输入备注名时过滤不到
function providerFilterOption(input: string, option?: unknown): boolean {
  const keyword = String(input ?? '').trim().toLowerCase()
  if (!keyword) return true
  const opt = (option ?? {}) as { value?: string; label?: string }
  const value = String(opt.value ?? '').toLowerCase()
  const label = String(opt.label ?? '').toLowerCase()
  return value.includes(keyword) || label.includes(keyword)
}

// ==================== 样式 ====================

const gridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(280px, 1fr))',
  gap: '14px',
}

const cardStyle: CSSProperties = {
  position: 'relative',
  overflow: 'hidden',
  padding: '18px',
  background: 'linear-gradient(145deg, var(--surface2), var(--bg2))',
  border: '1px solid var(--border)',
  borderRadius: 'calc(var(--radius) + 4px)',
  boxShadow: 'var(--shadow)',
}

const iconBtnStyle: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '4px',
  padding: '2px 8px',
  border: 'none',
  background: 'transparent',
  color: 'var(--text2)',
  cursor: 'pointer',
  fontSize: '12px',
  borderRadius: '4px',
  transition: 'color 0.2s, background 0.2s',
}

// ==================== 通用小组件 ====================

const fieldLabelStyle: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: '6px',
  fontSize: '13px',
  fontWeight: 700,
  color: 'var(--textH)',
  marginBottom: '6px',
}

function FieldLabel({ label, hint }: { label: string; hint?: string }) {
  return (
    <div style={fieldLabelStyle}>
      <span>{label}</span>
      {hint ? (
        <Tooltip title={hint}>
          <QuestionCircleOutlined style={{ color: 'var(--text3)', cursor: 'help', fontSize: '12px' }} />
        </Tooltip>
      ) : null}
    </div>
  )
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column' }}>
      <FieldLabel label={label} hint={hint} />
      {children}
    </div>
  )
}

function TextLine({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
      <span style={{ fontSize: '11px', fontWeight: 800, color: 'var(--text2)' }}>
        {label}
      </span>
      <span style={{ fontSize: '13px', color: 'var(--text)' }}>{value || '—'}</span>
    </div>
  )
}

function ModalShell({ title, error, saving, onClose, onSave, children }: {
  title: string
  error: string | null
  saving: boolean
  onClose: () => void
  onSave: () => void
  children: React.ReactNode
}) {
  return (
    <Modal
      open
      title={title}
      onCancel={onClose}
      onOk={onSave}
      confirmLoading={saving}
      okText="保存当前项"
      cancelText="取消"
      width={980}
      styles={{ body: { maxHeight: '72vh', overflow: 'auto' } }}
      destroyOnHidden
    >
      <Space direction="vertical" size={18} style={{ width: '100%' }}>
        {error ? <Alert type="error" showIcon message={error} /> : null}
        {children}
      </Space>
    </Modal>
  )
}

// ==================== 主组件 ====================

export function ModelRouting() {
  const [data, setData] = useState<ModelRoutingResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [groupModal, setGroupModal] = useState<GroupModalState | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)

  const loadData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const result = await getModelRoutingWithFallback()
      setData(result)
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取自定义模型配置失败')
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadData()
  }, [loadData])

  const groups = data?.model_groups.groups ?? {}
  // 按创建时间升序排序（后端 list_model_groups 已 ORDER BY created_at ASC，但前端聚合后仍需稳定排序）
  const groupEntries = Object.entries(groups)
    .map(([name, raw]) => ({
      name,
      group: raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {},
      createdAt: numberValue((raw as Record<string, unknown> | undefined)?.created_at, 0),
    }))
    .sort((a, b) => a.createdAt - b.createdAt || a.name.localeCompare(b.name))

  const providers = data?.providers ?? []
  // 选择模型只能是真实模型：过滤掉自定义模型（type === "model_group"）条目
  const modelOptions = data?.models
    .filter((m) => m.type !== 'model_group')
    .map(modelName)
    .filter(Boolean) ?? []
  const groupOptions = groupEntries.map(({ name }) => name).filter(Boolean)
  const providerOptions = providers.map((p) => ({ value: p.name, label: p.remark || p.name }))

  const setGroupDraft = (updater: (draft: GroupDraft) => GroupDraft) => {
    setGroupModal((current) => (current ? { ...current, draft: updater(current.draft) } : current))
  }

  const openGroup = (name?: string, raw?: Record<string, unknown>) => {
    setModalError(null)
    const draft = groupDraftFromRaw(name, raw)
    if (name && raw) setGroupModal({ mode: 'edit', originalName: name, draft })
    else setGroupModal({ mode: 'create', draft })
  }

  const afterMutation = async (messageText: string) => {
    message.success(messageText)
    await loadData()
  }

  const saveGroup = async () => {
    if (!groupModal) return
    const payload = groupPayload(groupModal.draft)
    const name = textValue(payload.name)
    const models = Array.isArray(payload.models) ? payload.models : []
    if (!name) {
      setModalError('自定义模型名称不能为空')
      return
    }
    if (!models.length) {
      setModalError('至少需要一个模型')
      return
    }
    setSaving(true)
    setModalError(null)
    try {
      if (groupModal.mode === 'create') await createModelGroup(payload)
      else await updateModelGroup(groupModal.originalName, payload)
      setGroupModal(null)
      await afterMutation('自定义模型已保存')
    } catch (err) {
      setModalError(err instanceof Error ? err.message : '保存自定义模型失败')
    } finally {
      setSaving(false)
    }
  }

  const toggleGroup = async (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    setSaving(true)
    try {
      await updateModelGroup(name, groupPayload({ ...draft, enabled: !draft.enabled }))
      await afterMutation(draft.enabled ? '自定义模型已禁用' : '自定义模型已启用')
    } finally {
      setSaving(false)
    }
  }

  const removeGroup = async (name: string) => {
    if (!window.confirm(`确认删除自定义模型 ${name}？`)) return
    await deleteModelGroup(name)
    await afterMutation('自定义模型已删除')
  }

  const copyGroup = async (name: string, raw: Record<string, unknown>) => {
    const newName = window.prompt('请输入新自定义模型名称', `${name}-copy`)
    const trimmed = newName?.trim() ?? ''
    if (!trimmed) {
      window.alert('名称不能为空')
      return
    }
    if (Object.prototype.hasOwnProperty.call(groups, trimmed)) {
      window.alert('名称已存在')
      return
    }
    const draft = { ...groupDraftFromRaw(name, raw), name: trimmed }
    await createModelGroup(groupPayload(draft))
    await afterMutation('自定义模型已复制')
  }

  // ==================== 卡片渲染 ====================

  const renderGroupCard = (name: string, raw: Record<string, unknown>) => {
    const draft = groupDraftFromRaw(name, raw)
    const title = draft.remark || name
    const aliasTags = draft.aliases
    return (
      <article key={name} style={cardStyle}>
        <div style={{ display: 'flex', justifyContent: 'space-between', gap: '12px', marginBottom: '12px' }}>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '6px' }}>
            <h3 style={{ margin: 0, color: 'var(--textH)', fontSize: '18px' }}>{title}</h3>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px', alignItems: 'center' }}>
              <Tag color="green">{name}</Tag>
              {aliasTags.length ? aliasTags.map((alias) => (
                <Tag key={alias} color="purple">{alias}</Tag>
              )) : null}
            </div>
          </div>
          <Switch checked={draft.enabled} loading={saving} onChange={() => void toggleGroup(name, raw)} checkedChildren="启用" unCheckedChildren="禁用" />
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
          <div>
            <div style={{ fontSize: '11px', fontWeight: 800, color: 'var(--text2)', marginBottom: '6px' }}>模型列表</div>
            {draft.models.length ? (
              <Space wrap size={4}>
                {draft.models.map((model) => (
                  <Tag key={model} color="blue">{model}</Tag>
                ))}
              </Space>
            ) : (
              <span style={{ fontSize: '13px', color: 'var(--text3)' }}>暂无模型</span>
            )}
          </div>
          <TextLine label="渠道过滤" value={providerFilterSummary(raw)} />
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: '6px', marginBottom: '4px' }}>
              <span style={{ fontSize: '11px', fontWeight: 800, color: 'var(--text2)' }}>备用自定义模型</span>
              <Tooltip title="主组所有成员全部不可用时，按此备用自定义模型继续兜底；留空则直接返回错误。">
                <QuestionCircleOutlined style={{ color: 'var(--text3)', cursor: 'help', fontSize: '11px' }} />
              </Tooltip>
            </div>
            <span style={{ fontSize: '13px', color: 'var(--text)' }}>{draft.backup_model_group || '无（直接报错）'}</span>
          </div>
        </div>
        {draft.response_model ? (
          <div style={{ marginTop: '12px' }}>
            <Tag color="geekblue">返回模型名：{draft.response_model}</Tag>
          </div>
        ) : null}
        <div style={{ marginTop: draft.response_model ? '8px' : '12px' }}>
          <Tag color={draft.metadata_model ? 'cyan' : 'default'}>
            元数据：{draft.metadata_model || '最小值'}
          </Tag>
        </div>
        <Space wrap size={4} style={{ marginTop: '16px' }}>
          <button style={iconBtnStyle} onClick={() => openGroup(name, raw)}><EditOutlined /> 详情</button>
          <button style={iconBtnStyle} onClick={() => void copyGroup(name, raw)}><CopyOutlined /> 复制</button>
          <button style={{ ...iconBtnStyle, color: 'var(--red)' }} onClick={() => void removeGroup(name)}>删除</button>
        </Space>
      </article>
    )
  }

  // ==================== 自定义模型详情弹框 ====================

  const renderGroupModal = () => {
    if (!groupModal) return null
    const draft = groupModal.draft
    return (
      <ModalShell title={groupModal.mode === 'create' ? '新增自定义模型' : '自定义模型详情'} error={modalError} saving={saving} onClose={() => setGroupModal(null)} onSave={() => void saveGroup()}>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '14px' }}>
          <Field label="自定义模型 ID" hint="允许与真实模型或其他自定义模型重名，重名时按创建时间优先解析">
            <Input value={draft.name} readOnly={groupModal.mode === 'edit'} onChange={(event) => setGroupDraft((current) => ({ ...current, name: event.target.value }))} />
          </Field>
          <Field label="备注">
            <Input value={draft.remark} onChange={(event) => setGroupDraft((current) => ({ ...current, remark: event.target.value }))} />
          </Field>
          <Field label="别名" hint="别名同样可作为请求入口，重名按创建时间优先；输入后回车添加为一个标签">
            <Select
              mode="tags"
              value={draft.aliases}
              onChange={(values) => setGroupDraft((current) => ({ ...current, aliases: values.map((v) => String(v).trim()).filter(Boolean) }))}
              placeholder="输入别名后回车，可多个"
              style={{ width: '100%' }}
            />
          </Field>
        </div>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(320px, 1fr))', gap: '14px' }}>
          <Field label="渠道白名单" hint="只在所选渠道中调用该自定义模型，留空表示不限制">
            <Select
              mode="multiple"
              value={draft.provider_whitelist}
              onChange={(values) => setGroupDraft((current) => ({ ...current, provider_whitelist: values }))}
              placeholder="不限制（留空）"
              options={providerOptions}
              filterOption={providerFilterOption}
              style={{ width: '100%' }}
            />
          </Field>
          <Field label="渠道黑名单" hint="排除所选渠道，留空表示不限制">
            <Select
              mode="multiple"
              value={draft.provider_blacklist}
              onChange={(values) => setGroupDraft((current) => ({ ...current, provider_blacklist: values }))}
              placeholder="不限制（留空）"
              options={providerOptions}
              filterOption={providerFilterOption}
              style={{ width: '100%' }}
            />
          </Field>
          <Field label="备用自定义模型" hint="主组所有成员全部不可用时，按此备用自定义模型继续兜底；留空则直接返回错误">
            <Select
              showSearch
              allowClear
              value={draft.backup_model_group || undefined}
              onChange={(value) => setGroupDraft((current) => ({ ...current, backup_model_group: value ?? '' }))}
              placeholder="无（主组全部不可用时直接报错）"
              options={groupOptions.map((name) => ({ value: name, label: name }))}
              style={{ width: '100%' }}
            />
          </Field>
          <Field label="返回模型名" hint="覆盖对外返回的模型名字段，留空表示按请求名原样返回">
            <Input value={draft.response_model} onChange={(event) => setGroupDraft((current) => ({ ...current, response_model: event.target.value }))} placeholder="留空 = 请求名原样返回" />
          </Field>
          <Field label="模型元数据" hint="选择一个真实模型，该自定义模型对外暴露的元数据（max_tokens、上下文、模态等）采用所选模型的元数据；留空则按成员最小值自动合成">
            <Select
              showSearch
              allowClear
              value={draft.metadata_model || undefined}
              onChange={(value) => setGroupDraft((current) => ({ ...current, metadata_model: value ?? '' }))}
              placeholder="留空 = 按成员最小值自动合成"
              options={modelOptions.map((m) => ({ value: m, label: m }))}
              style={{ width: '100%' }}
            />
          </Field>
        </div>
        <div>
          <Field label="选择模型" hint="只能选择真实模型（模型广场中的模型），不支持选择其他自定义模型或别名">
            <Select
              mode="multiple"
              showSearch
              value={draft.models}
              onChange={(values) => setGroupDraft((current) => ({ ...current, models: values }))}
              placeholder="从列表选择真实模型"
              options={modelOptions.map((m) => ({ value: m, label: m }))}
              style={{ width: '100%' }}
            />
          </Field>
        </div>
      </ModalShell>
    )
  }

  // ==================== 页面渲染 ====================

  return (
    <>
      <AdminPage
        title="自定义模型"
        description="以卡片管理自定义模型；支持别名、渠道过滤与备用模型；保存、启停、删除都只作用于当前项。"
        actions={
          <Space wrap>
            <Button type="primary" onClick={() => openGroup()}>新增自定义模型</Button>
            <Button onClick={() => void loadData()} disabled={loading}>{loading ? '刷新中...' : '刷新'}</Button>
          </Space>
        }
      >
        <StatGrid columns={2}>
          <StatCard label="自定义模型数" value={groupEntries.length} tone="default" />
          <StatCard label="启用的自定义模型" value={groupEntries.filter(({ group }) => boolValue(group.enabled, true)).length} tone="green" />
        </StatGrid>

        {loading && !data ? (
          <SectionCard title="加载中" description="正在获取自定义模型数据...">
            <Empty description="正在加载自定义模型数据..." />
          </SectionCard>
        ) : error && !data ? (
          <SectionCard title="加载失败" description="无法获取自定义模型数据">
            <Alert type="error" showIcon message={error} action={<Button onClick={() => void loadData()}>重试</Button>} />
          </SectionCard>
        ) : !data ? (
          <SectionCard title="暂无数据">
            <Empty description="暂无自定义模型数据" />
          </SectionCard>
        ) : (
          <SectionCard title="自定义模型" description="每个自定义模型独立编辑、复制、启停和删除；按创建时间排序" toolbar={<span style={{ fontSize: '12px', color: 'var(--text2)' }}>共 {groupEntries.length} 个</span>}>
            {groupEntries.length ? <div style={gridStyle}>{groupEntries.map(({ name, group }) => renderGroupCard(name, group))}</div> : <div style={{ padding: '24px 0', color: 'var(--text2)' }}>暂无自定义模型，点击"新增自定义模型"创建。</div>}
          </SectionCard>
        )}
      </AdminPage>

      {renderGroupModal()}
    </>
  )
}
