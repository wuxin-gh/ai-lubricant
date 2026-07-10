import { useState, useEffect, useCallback } from 'react'
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
import type { ColumnsType } from 'antd/es/table'
import {
  listLlmConfigs,
  createLlmConfig,
  updateLlmConfig,
  deleteLlmConfig,
  toggleLlmConfig,
} from '../../api/llmConfig'
import type { LlmConfig, CreateLlmConfigPayload } from '../../api/llmConfig'

interface LlmFormValues {
  name: string
  base_url: string
  chat_path: string
  api_key: string
  models: string[]
  protocol: string
  enabled: boolean
  timeout_seconds: number
  max_retries: number
}

function configToFormValues(cfg: LlmConfig): LlmFormValues {
  return {
    name: cfg.name,
    base_url: cfg.base_url,
    chat_path: cfg.chat_path || '/chat/completions',
    api_key: '',
    models: cfg.models || [],
    protocol: cfg.protocol || 'openai',
    enabled: cfg.enabled,
    timeout_seconds: cfg.timeout_seconds ?? 600,
    max_retries: cfg.max_retries ?? 2,
  }
}

function LlmModal({
  open,
  editing,
  saving,
  error,
  onSave,
  onClose,
}: {
  open: boolean
  editing: LlmConfig | null
  saving: boolean
  error: string | null
  onSave: (values: LlmFormValues) => void
  onClose: () => void
}) {
  const [form] = Form.useForm<LlmFormValues>()
  const isEdit = editing !== null

  useEffect(() => {
    if (!open) return
    form.setFieldsValue(
      editing
        ? configToFormValues(editing)
        : {
            name: '',
            base_url: '',
            chat_path: '/chat/completions',
            api_key: '',
            models: [],
            protocol: 'openai',
            enabled: true,
            timeout_seconds: 600,
            max_retries: 2,
          }
    )
  }, [open, editing, form])

  return (
    <Modal
      title={isEdit ? '编辑 LLM 配置' : '新建 LLM 配置'}
      open={open}
      onCancel={onClose}
      footer={null}
      destroyOnClose
      maskClosable={!saving}
      width={620}
    >
      <Form<LlmFormValues> form={form} layout="vertical" onFinish={onSave} disabled={saving}>
        <Form.Item label="名称" name="name" rules={[{ required: true, message: '请输入名称' }]}>
          <Input autoFocus placeholder="例如：我的 OpenAI" />
        </Form.Item>
        <Form.Item label="Base URL" name="base_url" rules={[{ required: true, message: '请输入 Base URL' }]}>
          <Input placeholder="https://api.openai.com/v1" />
        </Form.Item>
        <Form.Item label="请求路径" name="chat_path" rules={[{ required: true, message: '请输入路径' }]}>
          <Input placeholder="/chat/completions" />
        </Form.Item>
        <Space size={16} style={{ width: '100%' }}>
          <Form.Item
            label="请求超时（秒）"
            name="timeout_seconds"
            rules={[{ required: true, message: '请输入请求超时时间' }]}
            style={{ flex: 1 }}
          >
            <InputNumber min={1} max={3600} precision={0} style={{ width: '100%' }} placeholder="600" />
          </Form.Item>
          <Form.Item
            label="失败重试次数"
            name="max_retries"
            rules={[{ required: true, message: '请输入重试次数' }]}
            tooltip="Agent 侧独立重试次数；0 表示关闭重试"
            style={{ flex: 1 }}
          >
            <InputNumber min={0} max={10} precision={0} style={{ width: '100%' }} placeholder="2" />
          </Form.Item>
        </Space>
        <Form.Item
          label={isEdit ? 'API Key（留空表示不修改）' : 'API Key'}
          name="api_key"
          rules={isEdit ? [] : [{ required: true, message: '请输入 API Key' }]}
        >
          <Input.Password placeholder={isEdit && editing?.has_api_key ? '已设置，留空不修改' : 'sk-...'} />
        </Form.Item>
        <Form.Item label="模型列表" name="models" tooltip="该 LLM 支持的模型，agent 选择 model 时可参考">
          <Select mode="tags" placeholder="输入模型名回车添加，如 gpt-4o" tokenSeparators={[',', ' ']} />
        </Form.Item>
        <Form.Item label="协议" name="protocol">
          <Select
            options={[
              { label: 'OpenAI', value: 'openai' },
              { label: 'Anthropic（预留）', value: 'anthropic', disabled: true },
            ]}
          />
        </Form.Item>
        <Form.Item label="启用" name="enabled" valuePropName="checked">
          <Switch />
        </Form.Item>

        {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}

        <Form.Item style={{ marginBottom: 0, textAlign: 'right' }}>
          <Space>
            <Button onClick={onClose} disabled={saving}>取消</Button>
            <Button type="primary" htmlType="submit" loading={saving}>{isEdit ? '保存修改' : '创建'}</Button>
          </Space>
        </Form.Item>
      </Form>
    </Modal>
  )
}

export function LlmManage() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [configs, setConfigs] = useState<LlmConfig[]>([])
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<LlmConfig | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)
  const [togglingId, setTogglingId] = useState<number | null>(null)
  const [deletingId, setDeletingId] = useState<number | null>(null)

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await listLlmConfigs()
      setConfigs(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void fetchData() }, [fetchData])

  const handleCreate = () => {
    setEditing(null)
    setModalError(null)
    setModalOpen(true)
  }

  const handleEdit = (cfg: LlmConfig) => {
    setEditing(cfg)
    setModalError(null)
    setModalOpen(true)
  }

  const handleSave = async (values: LlmFormValues) => {
    setSaving(true)
    setModalError(null)
    try {
      if (editing) {
        const payload: Partial<CreateLlmConfigPayload> & { name: string } = {
          name: values.name.trim(),
          base_url: values.base_url.trim(),
          chat_path: values.chat_path.trim(),
          models: values.models,
          protocol: values.protocol,
          enabled: values.enabled,
          timeout_seconds: values.timeout_seconds,
          max_retries: values.max_retries,
        }
        if (values.api_key) payload.api_key = values.api_key
        await updateLlmConfig(editing.id, payload)
        message.success('LLM 配置已更新')
      } else {
        await createLlmConfig({
          name: values.name.trim(),
          base_url: values.base_url.trim(),
          chat_path: values.chat_path.trim(),
          api_key: values.api_key,
          models: values.models,
          protocol: values.protocol,
          enabled: values.enabled,
          timeout_seconds: values.timeout_seconds,
          max_retries: values.max_retries,
        })
        message.success('LLM 配置已创建')
      }
      setModalOpen(false)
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
      await deleteLlmConfig(id)
      message.success('LLM 配置已删除')
      await fetchData()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '删除失败')
    } finally {
      setDeletingId(null)
    }
  }

  const handleToggle = async (cfg: LlmConfig) => {
    setTogglingId(cfg.id)
    try {
      await toggleLlmConfig(cfg.id)
      await fetchData()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '切换状态失败')
    } finally {
      setTogglingId(null)
    }
  }

  const columns: ColumnsType<LlmConfig> = [
    {
      title: '名称',
      dataIndex: 'name',
      render: (_, cfg) => (
        <Space direction="vertical" size={2}>
          <Space wrap>
            <Typography.Text strong>{cfg.name}</Typography.Text>
            <Tag color={cfg.enabled ? 'success' : 'default'}>{cfg.enabled ? '启用' : '已停用'}</Tag>
            <Tag>{cfg.protocol}</Tag>
          </Space>
          <Typography.Text code style={{ fontSize: 12 }}>{cfg.base_url}{cfg.chat_path}</Typography.Text>
        </Space>
      ),
    },
    {
      title: 'API Key',
      width: 180,
      render: (_, cfg) => (
        <Typography.Text code>{cfg.has_api_key ? cfg.api_key_masked : '未设置'}</Typography.Text>
      ),
    },
    {
      title: '模型列表',
      render: (_, cfg) => {
        const models = cfg.models || []
        if (models.length === 0) return <Typography.Text type="secondary">未配置</Typography.Text>
        return (
          <Space wrap size={[4, 4]}>
            {models.map((m) => <Tag key={m}>{m}</Tag>)}
          </Space>
        )
      },
    },
    {
      title: '操作',
      width: 220,
      fixed: 'right',
      render: (_, cfg) => (
        <Space wrap>
          <Switch checked={cfg.enabled} loading={togglingId === cfg.id} onChange={() => void handleToggle(cfg)} size="small" />
          <Button size="small" onClick={() => handleEdit(cfg)}>编辑</Button>
          <Popconfirm
            title="确认删除该 LLM 配置？"
            description="已关联此配置的 agent 将回退到默认 LLM 配置。"
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true, loading: deletingId === cfg.id }}
            onConfirm={() => void handleDelete(cfg.id)}
          >
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  return (
    <AdminPage
      title="LLM 管理"
      description="管理 agent 服务专用的 LLM 配置（独立于主系统渠道）"
      actions={
        <>
          <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void fetchData()}>刷新数据</Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={handleCreate}>新建 LLM 配置</Button>
        </>
      }
    >
      {error ? <Alert type="error" showIcon message="加载失败" description={error} action={<Button onClick={() => void fetchData()}>重试</Button>} /> : null}

      <Card title="LLM 配置列表" extra={<Typography.Text type="secondary">共 {configs.length} 个配置</Typography.Text>}>
        <Spin spinning={loading}>
          <Table<LlmConfig>
            rowKey="id"
            columns={columns}
            dataSource={configs}
            loading={loading}
            pagination={false}
            scroll={{ x: 'max-content' }}
            locale={{ emptyText: '暂无 LLM 配置，点击「新建 LLM 配置」创建' }}
          />
        </Spin>
      </Card>

      <LlmModal
        open={modalOpen}
        editing={editing}
        saving={saving}
        error={modalError}
        onSave={handleSave}
        onClose={() => setModalOpen(false)}
      />
    </AdminPage>
  )
}
