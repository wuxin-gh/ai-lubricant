import { useState, useEffect, useCallback, useMemo } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Progress,
  Row,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
import {
  addApiKey,
  deleteApiKey,
  getApiKeyUsage,
  getApiKeys,
  toggleApiKeyDisabled,
  toggleApiKeysEnabled,
  updateApiKey,
} from '../../api/apiKeys'
import { getProviders } from '../../api/providers'
import type { ApiKey, ApiKeyConfig, ApiKeyUsageItem, ProviderLite } from '../../types/admin'

interface KeyFormValues {
  name: string
  requestsPerMinute?: number | null
  requestsPer5h?: number | null
  requestsPerDay?: number | null
  requestsPerWeek?: number | null
  tokensPerMinute?: number | null
  tokensPerDay?: number | null
  tokensPerWeek?: number | null
  concurrentRequests?: number | null
  whitelist?: string[]
  blacklist?: string[]
  modelWhitelist?: string[]
  modelBlacklist?: string[]
  selectionStrategy?: string
}

const SELECTION_STRATEGY_OPTIONS: { value: string; label: string }[] = [
  { value: 'intelligent', label: '智能选择（推荐）' },
  { value: 'fast_intelligent', label: '快速智能选择' },
  { value: 'sequential', label: '顺序（按优先级依次尝试）' },
  { value: 'random_member', label: '成员随机（按自定义模型成员随机）' },
  { value: 'model_random', label: '模型随机' },
  { value: 'random_all', label: '全局随机（所有可用渠道随机）' },
]

const DEFAULT_SELECTION_STRATEGY = 'intelligent'

const USAGE_METRICS: { key: string; label: string }[] = [
  { key: 'rpm', label: 'RPM' },
  { key: 'rp5h', label: '5H' },
  { key: 'rpd', label: 'RPD' },
  { key: 'rpw', label: 'RPW' },
  { key: 'tpm', label: 'TPM' },
  { key: 'tpd', label: 'TPD' },
  { key: 'tpw', label: 'TPW' },
  { key: 'concurrent', label: '并发' },
]

function maskKey(key: string): string {
  if (!key) return '-'
  if (key.length <= 12) return '****'
  return `${key.slice(0, 8)}****${key.slice(-4)}`
}

function formatNum(n: number): string {
  return n.toLocaleString()
}

function valueFromRateLimit(rateLimit: Record<string, unknown>, keys: string[]): number | undefined {
  for (const key of keys) {
    const value = rateLimit[key]
    if (typeof value === 'number') return value
    const parsed = Number(value)
    if (Number.isFinite(parsed) && parsed > 0) return parsed
  }
  return undefined
}

function keyToFormData(key: ApiKey): KeyFormValues {
  const rl = key.rate_limit || {}
  return {
    name: key.name,
    requestsPerMinute: valueFromRateLimit(rl, ['requests_per_minute', 'rpm']),
    requestsPer5h: valueFromRateLimit(rl, ['requests_per_5h', 'requests_per_5_hours']),
    requestsPerDay: valueFromRateLimit(rl, ['requests_per_day', 'rpd']),
    requestsPerWeek: valueFromRateLimit(rl, ['requests_per_week', 'rpw']),
    tokensPerMinute: valueFromRateLimit(rl, ['tokens_per_minute', 'tpm']),
    tokensPerDay: valueFromRateLimit(rl, ['tokens_per_day', 'tpd']),
    tokensPerWeek: valueFromRateLimit(rl, ['tokens_per_week', 'tpw']),
    concurrentRequests: valueFromRateLimit(rl, ['concurrent_requests', 'concurrent']),
    whitelist: key.provider_whitelist,
    blacklist: key.provider_blacklist,
    modelWhitelist: key.model_whitelist,
    modelBlacklist: key.model_blacklist,
    selectionStrategy: key.selection_strategy || DEFAULT_SELECTION_STRATEGY,
  }
}

function addPositiveNumber(target: Record<string, number>, key: string, value?: number | null) {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) target[key] = value
}

function formDataToPayload(data: KeyFormValues): Record<string, unknown> {
  const rateLimit: Record<string, number> = {}
  addPositiveNumber(rateLimit, 'requests_per_minute', data.requestsPerMinute)
  addPositiveNumber(rateLimit, 'requests_per_5h', data.requestsPer5h)
  addPositiveNumber(rateLimit, 'requests_per_day', data.requestsPerDay)
  addPositiveNumber(rateLimit, 'requests_per_week', data.requestsPerWeek)
  addPositiveNumber(rateLimit, 'tokens_per_minute', data.tokensPerMinute)
  addPositiveNumber(rateLimit, 'tokens_per_day', data.tokensPerDay)
  addPositiveNumber(rateLimit, 'tokens_per_week', data.tokensPerWeek)
  addPositiveNumber(rateLimit, 'concurrent_requests', data.concurrentRequests)

  return {
    name: data.name.trim(),
    rate_limit: rateLimit,
    provider_whitelist: data.whitelist || [],
    provider_blacklist: data.blacklist || [],
    model_whitelist: (data.modelWhitelist || []).map((m) => m.trim()).filter(Boolean),
    model_blacklist: (data.modelBlacklist || []).map((m) => m.trim()).filter(Boolean),
    selection_strategy: data.selectionStrategy || DEFAULT_SELECTION_STRATEGY,
  }
}

function UsageMetric({ label, used, limit }: { label: string; used: number; limit: number }) {
  const percent = limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0
  const status = percent > 90 ? 'exception' : percent > 60 ? 'active' : 'success'
  return (
    <Space size={6} style={{ minWidth: 150 }}>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {label}
      </Typography.Text>
      <Typography.Text style={{ fontFamily: 'var(--fontM)', fontSize: 12 }}>
        {formatNum(used)}/{limit > 0 ? formatNum(limit) : '∞'}
      </Typography.Text>
      {limit > 0 ? (
        <Progress percent={percent} showInfo={false} size="small" status={status} style={{ width: 54 }} />
      ) : null}
    </Space>
  )
}

function KeyModal({
  open,
  editingKey,
  saving,
  error,
  newKey,
  allChannels,
  allModels,
  onSave,
  onClose,
}: {
  open: boolean
  editingKey: ApiKey | null
  saving: boolean
  error: string | null
  newKey: string | null
  allChannels: string[]
  allModels: string[]
  onSave: (data: KeyFormValues) => void
  onClose: () => void
}) {
  const [form] = Form.useForm<KeyFormValues>()
  const isEdit = editingKey !== null
  const showSuccess = newKey !== null

  useEffect(() => {
    if (!open) return
    form.setFieldsValue(
      editingKey
        ? keyToFormData(editingKey)
        : { name: '', whitelist: [], blacklist: [], modelWhitelist: [], modelBlacklist: [], selectionStrategy: DEFAULT_SELECTION_STRATEGY },
    )
  }, [open, editingKey, form])

  return (
    <Modal
      title={showSuccess ? '密钥创建成功' : isEdit ? '编辑密钥' : '新建密钥'}
      open={open}
      onCancel={onClose}
      footer={null}
      destroyOnClose
      maskClosable={!saving}
      width={680}
    >
      {showSuccess ? (
        <Space direction="vertical" size={16} style={{ width: '100%' }}>
          <Alert type="success" showIcon message="请立即复制并妥善保存以下密钥，此后将无法再次查看完整内容。" />
          <Typography.Paragraph copyable code style={{ wordBreak: 'break-all', margin: 0 }}>
            {newKey}
          </Typography.Paragraph>
          <div style={{ textAlign: 'right' }}>
            <Button type="primary" onClick={onClose}>
              关闭
            </Button>
          </div>
        </Space>
      ) : (
        <Form<KeyFormValues> form={form} layout="vertical" onFinish={onSave} disabled={saving}>
          <Form.Item label="名称" name="name" rules={[{ required: true, message: '请输入名称' }]}>
            <Input autoFocus placeholder="例如：生产环境密钥" />
          </Form.Item>

          <Card size="small" title="速率限制" styles={{ body: { paddingBottom: 4 } }}>
            <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 12 }}>
              留空表示不限制，填 0 也视为不限制。
            </Typography.Paragraph>
            <Row gutter={12}>
              <Col span={12}><Form.Item label="每分钟请求数" name="requestsPerMinute"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="每分钟 Token 数" name="tokensPerMinute"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="每 5 小时请求数" name="requestsPer5h"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="每日 Token 数" name="tokensPerDay"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="每日请求数" name="requestsPerDay"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="每周 Token 数" name="tokensPerWeek"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="每周请求数" name="requestsPerWeek"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
              <Col span={12}><Form.Item label="并发请求数" name="concurrentRequests"><InputNumber min={0} placeholder="不限" style={{ width: '100%' }} /></Form.Item></Col>
            </Row>
          </Card>

          <Form.Item label="渠道白名单" name="whitelist" style={{ marginTop: 16 }}>
            <Select mode="multiple" allowClear placeholder="留空表示允许所有渠道" options={allChannels.map((name) => ({ label: name, value: name }))} />
          </Form.Item>
          <Form.Item label="渠道黑名单" name="blacklist">
            <Select mode="multiple" allowClear placeholder="留空表示不屏蔽任何渠道" options={allChannels.map((name) => ({ label: name, value: name }))} />
          </Form.Item>

          <Form.Item label="选择策略" name="selectionStrategy" extra="决定命中多个可用渠道时如何挑选">
            <Select options={SELECTION_STRATEGY_OPTIONS} placeholder="默认：顺序" />
          </Form.Item>
          <Form.Item label="模型白名单" name="modelWhitelist" extra="留空表示允许所有模型；填写后仅允许调用列出的模型名（含自定义模型名/别名）">
            <Select mode="tags" allowClear placeholder="输入模型名后回车，可多个" options={allModels.map((name) => ({ label: name, value: name }))} />
          </Form.Item>
          <Form.Item label="模型黑名单" name="modelBlacklist" extra="留空表示不屏蔽任何模型">
            <Select mode="tags" allowClear placeholder="输入模型名后回车，可多个" options={allModels.map((name) => ({ label: name, value: name }))} />
          </Form.Item>

          {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}

          <Form.Item style={{ marginBottom: 0, textAlign: 'right' }}>
            <Space>
              <Button onClick={onClose} disabled={saving}>取消</Button>
              <Button type="primary" htmlType="submit" loading={saving}>{isEdit ? '保存修改' : '创建密钥'}</Button>
            </Space>
          </Form.Item>
        </Form>
      )}
    </Modal>
  )
}

export function ApiKeys() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [config, setConfig] = useState<ApiKeyConfig | null>(null)
  const [usage, setUsage] = useState<ApiKeyUsageItem[]>([])
  const [providers, setProviders] = useState<ProviderLite[]>([])
  const [modalOpen, setModalOpen] = useState(false)
  const [editingKey, setEditingKey] = useState<ApiKey | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)
  const [newKey, setNewKey] = useState<string | null>(null)
  const [togglingId, setTogglingId] = useState<number | null>(null)
  const [deletingId, setDeletingId] = useState<number | null>(null)
  const [togglingGlobal, setTogglingGlobal] = useState(false)

  const allChannelNames = useMemo(() => providers.map((p) => p.name).filter(Boolean).sort(), [providers])
  const allModelNames = useMemo(() => {
    const set = new Set<string>()
    providers.forEach((p) => (p.models || []).forEach((m) => { if (m) set.add(m) }))
    return Array.from(set).sort()
  }, [providers])

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [configData, usageData, providersData] = await Promise.all([
        getApiKeys(),
        getApiKeyUsage(),
        getProviders({ lite: true }).catch(() => []),
      ])
      setConfig(configData)
      setUsage(usageData)
      setProviders(providersData)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void fetchData() }, [fetchData])

  const handleCreate = () => {
    setEditingKey(null)
    setModalError(null)
    setNewKey(null)
    setModalOpen(true)
  }

  const handleEdit = (key: ApiKey) => {
    setEditingKey(key)
    setModalError(null)
    setNewKey(null)
    setModalOpen(true)
  }

  const handleSave = async (data: KeyFormValues) => {
    setSaving(true)
    setModalError(null)
    try {
      const payload = formDataToPayload(data)
      if (editingKey) {
        await updateApiKey(editingKey.id, payload)
        setModalOpen(false)
        message.success('密钥已更新')
      } else {
        const result = await addApiKey(payload)
        setNewKey(result.key.key)
        message.success('密钥已创建')
      }
      await fetchData()
    } catch (err) {
      setModalError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (id: number) => {
    setDeletingId(id)
    try {
      await deleteApiKey(id)
      message.success('密钥已删除')
      await fetchData()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '删除失败')
    } finally {
      setDeletingId(null)
    }
  }

  const handleToggle = async (key: ApiKey) => {
    setTogglingId(key.id)
    try {
      await toggleApiKeyDisabled(key.id, !key.disabled)
      message.success(key.disabled ? '密钥已启用' : '密钥已停用')
      await fetchData()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '切换状态失败')
    } finally {
      setTogglingId(null)
    }
  }

  const handleToggleGlobal = async (enabled: boolean) => {
    setTogglingGlobal(true)
    try {
      await toggleApiKeysEnabled(enabled)
      message.success(enabled ? 'API Key 认证已启用' : 'API Key 认证已关闭')
      await fetchData()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '切换总开关失败')
    } finally {
      setTogglingGlobal(false)
    }
  }

  const usageMap = useMemo(() => {
    const map = new Map<number, ApiKeyUsageItem>()
    usage.forEach((item) => map.set(item.id, item))
    return map
  }, [usage])

  const columns: ColumnsType<ApiKey> = [
    {
      title: '密钥',
      dataIndex: 'name',
      fixed: 'left',
      render: (_, keyObj) => (
        <Space direction="vertical" size={3}>
          <Space wrap>
            <Typography.Text strong delete={keyObj.disabled}>{keyObj.name}</Typography.Text>
            <Tag color={keyObj.disabled ? 'default' : 'success'}>{keyObj.disabled ? '已停用' : '启用'}</Tag>
          </Space>
          <Typography.Text code copyable={{ text: keyObj.key }}>
            {maskKey(keyObj.key)}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: '用量 / 限制',
      width: 360,
      render: (_, keyObj) => {
        const u = usageMap.get(keyObj.id)?.usage
        const metrics = USAGE_METRICS.flatMap((m) => {
          const used = Number(u?.[`${m.key}_used`] || 0)
          const limit = Number(u?.[`${m.key}_limit`] || 0)
          return used > 0 || limit > 0 ? [{ label: m.label, used, limit }] : []
        })
        return metrics.length > 0 ? (
          <Space wrap size={[8, 6]}>
            {metrics.map((m) => <UsageMetric key={m.label} {...m} />)}
          </Space>
        ) : (
          <Typography.Text type="secondary">暂无用量</Typography.Text>
        )
      },
    },
    {
      title: '渠道限制',
      width: 260,
      render: (_, keyObj) => {
        const whitelist = keyObj.provider_whitelist || []
        const blacklist = keyObj.provider_blacklist || []
        if (whitelist.length === 0 && blacklist.length === 0) return <Typography.Text type="secondary">无限制</Typography.Text>
        return (
          <Space direction="vertical" size={4}>
            {whitelist.length > 0 ? <div><Typography.Text type="secondary">白名单：</Typography.Text>{whitelist.map((name) => <Tag color="green" key={name}>{name}</Tag>)}</div> : null}
            {blacklist.length > 0 ? <div><Typography.Text type="secondary">黑名单：</Typography.Text>{blacklist.map((name) => <Tag color="red" key={name}>{name}</Tag>)}</div> : null}
          </Space>
        )
      },
    },
    {
      title: '模型与策略',
      width: 260,
      render: (_, keyObj) => {
        const whitelist = keyObj.model_whitelist || []
        const blacklist = keyObj.model_blacklist || []
        const strategy = SELECTION_STRATEGY_OPTIONS.find((o) => o.value === keyObj.selection_strategy)
        return (
          <Space direction="vertical" size={4}>
            <div><Typography.Text type="secondary">策略：</Typography.Text><Tag color="blue">{strategy?.label ?? keyObj.selection_strategy ?? DEFAULT_SELECTION_STRATEGY}</Tag></div>
            {whitelist.length > 0 ? <div><Typography.Text type="secondary">白名单：</Typography.Text>{whitelist.map((name) => <Tag color="green" key={name}>{name}</Tag>)}</div> : null}
            {blacklist.length > 0 ? <div><Typography.Text type="secondary">黑名单：</Typography.Text>{blacklist.map((name) => <Tag color="red" key={name}>{name}</Tag>)}</div> : null}
            {whitelist.length === 0 && blacklist.length === 0 ? <Typography.Text type="secondary">模型不限制</Typography.Text> : null}
          </Space>
        )
      },
    },
    {
      title: '操作',
      width: 220,
      fixed: 'right',
      render: (_, keyObj) => (
        <Space wrap>
          <Switch checked={!keyObj.disabled} loading={togglingId === keyObj.id} onChange={() => void handleToggle(keyObj)} size="small" />
          <Button size="small" onClick={() => handleEdit(keyObj)}>编辑</Button>
          <Popconfirm
            title="确认删除该密钥？"
            description="删除后无法恢复。"
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true, loading: deletingId === keyObj.id }}
            onConfirm={() => void handleDelete(keyObj.id)}
          >
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  const keys = config?.keys ?? []

  return (
    <AdminPage
      title="API Keys"
      description="管理 OpenAI 兼容接口的访问密钥"
      actions={
        <>
          <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void fetchData()}>刷新数据</Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={handleCreate}>新建密钥</Button>
        </>
      }
    >
      {error ? <Alert type="error" showIcon message="加载失败" description={error} action={<Button onClick={() => void fetchData()}>重试</Button>} /> : null}

      <Card
        title="密钥列表"
        extra={
          <Space wrap>
            <Typography.Text type="secondary">共 {keys.length} 个密钥</Typography.Text>
            <Typography.Text type="secondary">认证总开关</Typography.Text>
            <Switch checked={!!config?.enabled} loading={togglingGlobal} onChange={handleToggleGlobal} />
          </Space>
        }
      >
        <Spin spinning={loading && !config}>
          <Table<ApiKey>
            rowKey="id"
            columns={columns}
            dataSource={keys}
            loading={loading && !config}
            pagination={false}
            scroll={{ x: 'max-content' }}
            locale={{ emptyText: '暂无 API Key，点击「新建密钥」创建' }}
          />
        </Spin>
      </Card>

      <Card title="安全策略">
        <Descriptions column={1} size="small">
          <Descriptions.Item label="Key 认证">
            <Tag color={config?.enabled ? 'green' : 'default'}>{config?.enabled ? '已启用' : '未启用'}</Tag>
          </Descriptions.Item>
          <Descriptions.Item label="默认权限">仅允许调用 chat 与 models 接口</Descriptions.Item>
          <Descriptions.Item label="轮换建议">生产 Key 每 30 天轮换一次</Descriptions.Item>
          <Descriptions.Item label="泄露处理">停用后立即拒绝新请求</Descriptions.Item>
          <Descriptions.Item label="审计记录">记录来源、模型、Token 用量与响应状态</Descriptions.Item>
        </Descriptions>
      </Card>

      <KeyModal
        open={modalOpen}
        editingKey={editingKey}
        saving={saving}
        error={modalError}
        newKey={newKey}
        allChannels={allChannelNames}
        allModels={allModelNames}
        onSave={handleSave}
        onClose={() => setModalOpen(false)}
      />
    </AdminPage>
  )
}
