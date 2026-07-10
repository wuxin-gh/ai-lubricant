import { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Button,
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
import type { ColumnsType } from 'antd/es/table'
import {
  listLlmConfigs,
  createLlmConfig,
  updateLlmConfig,
  deleteLlmConfig,
  toggleLlmConfig,
  fetchLlmConfigModels,
  createLlmModel,
  updateLlmModel,
  deleteLlmModel,
  toggleLlmModel,
} from '../../api/llmConfig'
import type { LlmConfig, LlmModel } from '../../api/llmConfig'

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

function currentOrigin() {
  if (typeof window === 'undefined') return ''
  return window.location.origin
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

function LlmConfigModal({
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
            base_url: currentOrigin(),
            chat_path: '/chat/completions',
            api_key: '',
            models: [],
            protocol: 'openai',
            enabled: true,
            timeout_seconds: 600,
            max_retries: 2,
          },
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
        <Form.Item label="初始模型列表" name="models" tooltip="批量录入该 LLM 支持的模型名；保存后可在下方模型库存中单独增删改">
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

interface ModelModalValues {
  model_name: string
  display_name: string
  enabled: boolean
}

function LlmModelModal({
  open,
  editing,
  saving,
  error,
  onSave,
  onClose,
}: {
  open: boolean
  editing: LlmModel | null
  saving: boolean
  error: string | null
  onSave: (values: ModelModalValues) => void
  onClose: () => void
}) {
  const [form] = Form.useForm<ModelModalValues>()
  const isEdit = editing !== null

  useEffect(() => {
    if (!open) return
    form.setFieldsValue(
      editing
        ? {
            model_name: editing.model_name,
            display_name: editing.display_name || '',
            enabled: editing.enabled,
          }
        : { model_name: '', display_name: '', enabled: true },
    )
  }, [open, editing, form])

  return (
    <Modal
      title={isEdit ? '编辑模型' : '新建模型'}
      open={open}
      onCancel={onClose}
      footer={null}
      destroyOnClose
      maskClosable={!saving}
      width={520}
    >
      <Form<ModelModalValues> form={form} layout="vertical" onFinish={onSave} disabled={saving}>
        <Form.Item label="模型名（上游实际模型 ID）" name="model_name" rules={[{ required: true, message: '请输入模型名' }]}>
          <Input autoFocus placeholder="gpt-4o" />
        </Form.Item>
        <Form.Item label="显示名（可选）" name="display_name">
          <Input placeholder="便于在「模型选择」中识别" />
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

export interface LlmConfigPanelProps {
  /** 配置或模型变化后回调，通知调用方刷新「模型选择」下拉 */
  onChanged?: () => void
}

export function LlmConfigPanel({ onChanged }: LlmConfigPanelProps) {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [configs, setConfigs] = useState<LlmConfig[]>([])

  const [configModalOpen, setConfigModalOpen] = useState(false)
  const [editingConfig, setEditingConfig] = useState<LlmConfig | null>(null)
  const [configSaving, setConfigSaving] = useState(false)
  const [configModalError, setConfigModalError] = useState<string | null>(null)
  const [togglingConfigId, setTogglingConfigId] = useState<number | null>(null)
  const [deletingConfigId, setDeletingConfigId] = useState<number | null>(null)

  const [modelModalOpen, setModelModalOpen] = useState(false)
  const [modelModalConfigId, setModelModalConfigId] = useState<number | null>(null)
  const [editingModel, setEditingModel] = useState<LlmModel | null>(null)
  const [modelSaving, setModelSaving] = useState(false)
  const [modelModalError, setModelModalError] = useState<string | null>(null)
  const [togglingModelId, setTogglingModelId] = useState<number | null>(null)
  const [deletingModelId, setDeletingModelId] = useState<number | null>(null)
  const [fetchingConfigId, setFetchingConfigId] = useState<number | null>(null)
  const [fetchedModalOpen, setFetchedModalOpen] = useState(false)
  const [fetchedConfigId, setFetchedConfigId] = useState<number | null>(null)
  const [fetchedModels, setFetchedModels] = useState<string[]>([])
  const [selectedFetchedModels, setSelectedFetchedModels] = useState<string[]>([])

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

  const notifyChanged = () => { onChanged?.() }

  const handleCreateConfig = () => {
    setEditingConfig(null)
    setConfigModalError(null)
    setConfigModalOpen(true)
  }

  const handleEditConfig = (cfg: LlmConfig) => {
    setEditingConfig(cfg)
    setConfigModalError(null)
    setConfigModalOpen(true)
  }

  const handleSaveConfig = async (values: LlmFormValues) => {
    setConfigSaving(true)
    setConfigModalError(null)
    try {
      if (editingConfig) {
        const payload: Partial<LlmFormValues> & { name: string } = {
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
        await updateLlmConfig(editingConfig.id, payload)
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
      setConfigModalOpen(false)
      await fetchData()
      notifyChanged()
    } catch (err) {
      setConfigModalError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setConfigSaving(false)
    }
  }

  const handleDeleteConfig = async (id: number) => {
    setDeletingConfigId(id)
    try {
      await deleteLlmConfig(id)
      message.success('LLM 配置已删除')
      await fetchData()
      notifyChanged()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '删除失败')
    } finally {
      setDeletingConfigId(null)
    }
  }

  const handleToggleConfig = async (cfg: LlmConfig) => {
    setTogglingConfigId(cfg.id)
    try {
      await toggleLlmConfig(cfg.id)
      await fetchData()
      notifyChanged()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '切换状态失败')
    } finally {
      setTogglingConfigId(null)
    }
  }

  const handleFetchModels = async (cfg: LlmConfig) => {
    setFetchingConfigId(cfg.id)
    try {
      const result = await fetchLlmConfigModels(cfg.id)
      const existing = new Set((cfg.model_items || []).map((m) => m.model_name))
      const fresh = (result.models || []).filter((name) => !existing.has(name))
      setFetchedConfigId(cfg.id)
      setFetchedModels(fresh)
      setSelectedFetchedModels(fresh)
      setFetchedModalOpen(true)
      if (fresh.length === 0) message.info('没有发现新的模型')
    } catch (err) {
      message.error(err instanceof Error ? err.message : '获取模型失败')
    } finally {
      setFetchingConfigId(null)
    }
  }

  const handleImportFetchedModels = async () => {
    if (fetchedConfigId == null) return
    try {
      for (const name of selectedFetchedModels) {
        await createLlmModel(fetchedConfigId, { model_name: name, display_name: name, enabled: true })
      }
      message.success(`已导入 ${selectedFetchedModels.length} 个模型`)
      setFetchedModalOpen(false)
      await fetchData()
      notifyChanged()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '导入模型失败')
    }
  }

  const handleAddModel = (configId: number) => {
    setModelModalConfigId(configId)
    setEditingModel(null)
    setModelModalError(null)
    setModelModalOpen(true)
  }

  const handleEditModel = (model: LlmModel) => {
    setModelModalConfigId(model.llm_config_id)
    setEditingModel(model)
    setModelModalError(null)
    setModelModalOpen(true)
  }

  const handleSaveModel = async (values: ModelModalValues) => {
    if (modelModalConfigId == null) return
    setModelSaving(true)
    setModelModalError(null)
    try {
      const trimmedName = values.model_name.trim()
      const display = values.display_name.trim() || trimmedName
      if (editingModel) {
        await updateLlmModel(editingModel.id, {
          model_name: trimmedName,
          display_name: display,
          enabled: values.enabled,
        })
        message.success('模型已更新')
      } else {
        await createLlmModel(modelModalConfigId, {
          model_name: trimmedName,
          display_name: display,
          enabled: values.enabled,
        })
        message.success('模型已创建')
      }
      setModelModalOpen(false)
      await fetchData()
      notifyChanged()
    } catch (err) {
      setModelModalError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setModelSaving(false)
    }
  }

  const handleDeleteModel = async (modelId: number) => {
    setDeletingModelId(modelId)
    try {
      await deleteLlmModel(modelId)
      message.success('模型已删除')
      await fetchData()
      notifyChanged()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '删除失败')
    } finally {
      setDeletingModelId(null)
    }
  }

  const handleToggleModel = async (model: LlmModel) => {
    setTogglingModelId(model.id)
    try {
      await toggleLlmModel(model.id)
      await fetchData()
      notifyChanged()
    } catch (err) {
      message.error(err instanceof Error ? err.message : '切换状态失败')
    } finally {
      setTogglingModelId(null)
    }
  }

  const configColumns: ColumnsType<LlmConfig> = [
    {
      title: '名称 / 接入',
      dataIndex: 'name',
      render: (_, cfg) => (
        <Space direction="vertical" size={2}>
          <Space wrap>
            <Typography.Text strong>{cfg.name}</Typography.Text>
            <Tag color={cfg.enabled ? 'success' : 'default'}>{cfg.enabled ? '启用' : '已停用'}</Tag>
            <Tag>{cfg.protocol}</Tag>
          </Space>
          <Typography.Text code style={{ fontSize: 12 }}>{cfg.base_url}{cfg.chat_path}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>API Key：{cfg.has_api_key ? cfg.api_key_masked : '未设置'}</Typography.Text>
        </Space>
      ),
    },
    {
      title: '模型库存',
      width: 360,
      render: (_, cfg) => {
        const models = cfg.model_items || []
        if (models.length === 0) {
          return <Typography.Text type="secondary">暂无模型，点击下方「添加模型」</Typography.Text>
        }
        return (
          <Space wrap size={[4, 4]}>
            {models.map((m) => (
              <Tag key={m.id} color={m.enabled ? 'blue' : 'default'}>
                {m.display_name || m.model_name}
                {!m.enabled ? '（停用）' : ''}
              </Tag>
            ))}
          </Space>
        )
      },
    },
    {
      title: '操作',
      width: 280,
      fixed: 'right',
      render: (_, cfg) => (
        <Space wrap>
          <Switch checked={cfg.enabled} loading={togglingConfigId === cfg.id} onChange={() => void handleToggleConfig(cfg)} size="small" />
          <Button size="small" onClick={() => handleEditConfig(cfg)}>编辑配置</Button>
          <Button size="small" loading={fetchingConfigId === cfg.id} onClick={() => void handleFetchModels(cfg)}>获取模型</Button>
          <Button size="small" type="dashed" onClick={() => handleAddModel(cfg.id)}>添加模型</Button>
          <Popconfirm
            title="确认删除该 LLM 配置？"
            description="其下模型库存会一并删除；已关联此配置的 agent 角色映射将置空。"
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true, loading: deletingConfigId === cfg.id }}
            onConfirm={() => void handleDeleteConfig(cfg.id)}
          >
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  const modelColumns: ColumnsType<LlmModel> = [
    { title: '模型名', dataIndex: 'model_name', render: (_, m) => (
      <Space direction="vertical" size={0}>
        <Typography.Text>{m.display_name || m.model_name}</Typography.Text>
        <Typography.Text code style={{ fontSize: 12 }}>{m.model_name}</Typography.Text>
      </Space>
    ) },
    {
      title: '启用',
      dataIndex: 'enabled',
      width: 90,
      render: (_, m) => (
        <Switch checked={m.enabled} loading={togglingModelId === m.id} onChange={() => void handleToggleModel(m)} size="small" />
      ),
    },
    {
      title: '操作',
      width: 150,
      render: (_, m) => (
        <Space>
          <Button size="small" onClick={() => handleEditModel(m)}>编辑</Button>
          <Popconfirm
            title="确认删除该模型？"
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true, loading: deletingModelId === m.id }}
            onConfirm={() => void handleDeleteModel(m.id)}
          >
            <Button size="small" danger>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <Alert
        type="info"
        showIcon
        message="LLM 配置与模型库存是全局共享的"
        description="这里维护的 LLM 接入配置和模型库存供所有 Agent 的「模型选择」使用。切换到「模型选择」Tab 为当前 Agent 指定主/子模型。"
      />

      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <Typography.Text type="secondary">共 {configs.length} 个 LLM 配置</Typography.Text>
        <Space>
          <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void fetchData()}>刷新</Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={handleCreateConfig}>新建 LLM 配置</Button>
        </Space>
      </div>

      {error ? <Alert type="error" showIcon message="加载失败" description={error} action={<Button onClick={() => void fetchData()}>重试</Button>} /> : null}

      <Spin spinning={loading}>
        <Table<LlmConfig>
          rowKey="id"
          columns={configColumns}
          dataSource={configs}
          loading={loading}
          pagination={false}
          scroll={{ x: 'max-content' }}
          expandable={{
            expandedRowRender: (cfg) => (
              <Table<LlmModel>
                rowKey="id"
                columns={modelColumns}
                dataSource={cfg.model_items || []}
                pagination={false}
                size="small"
                locale={{ emptyText: '该 LLM 下暂无模型' }}
              />
            ),
            rowExpandable: (cfg) => (cfg.model_items?.length ?? 0) > 0,
          }}
          locale={{ emptyText: '暂无 LLM 配置，点击「新建 LLM 配置」创建' }}
        />
      </Spin>

      <LlmConfigModal
        open={configModalOpen}
        editing={editingConfig}
        saving={configSaving}
        error={configModalError}
        onSave={handleSaveConfig}
        onClose={() => setConfigModalOpen(false)}
      />

      <LlmModelModal
        open={modelModalOpen}
        editing={editingModel}
        saving={modelSaving}
        error={modelModalError}
        onSave={handleSaveModel}
        onClose={() => setModelModalOpen(false)}
      />

      <Modal
        title="选择要导入的模型"
        open={fetchedModalOpen}
        onCancel={() => setFetchedModalOpen(false)}
        onOk={() => void handleImportFetchedModels()}
        okText="导入所选模型"
        cancelText="取消"
        okButtonProps={{ disabled: selectedFetchedModels.length === 0 }}
        width={620}
      >
        {fetchedModels.length === 0 ? (
          <Typography.Text type="secondary">没有可导入的新模型。</Typography.Text>
        ) : (
          <Select
            mode="multiple"
            value={selectedFetchedModels}
            onChange={setSelectedFetchedModels}
            options={fetchedModels.map((name) => ({ value: name, label: name }))}
            style={{ width: '100%' }}
            placeholder="选择模型"
          />
        )}
      </Modal>
    </div>
  )
}
