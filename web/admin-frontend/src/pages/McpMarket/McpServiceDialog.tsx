import { useState } from 'react'
import {
  Alert,
  Col,
  Form,
  Input,
  Modal,
  Row,
  Select,
  Switch,
  message,
} from 'antd'
import type { CreateMcpPayload, McpService, UpdateMcpPayload } from '../../api/mcp'

interface Props {
  service: McpService | null
  template?: McpService | null
  open?: boolean
  onClose: () => void
  onSave: (payload: CreateMcpPayload | UpdateMcpPayload, isEdit: boolean) => Promise<void>
}

const CATEGORY_OPTIONS = [
  { value: 'browser', label: '浏览器' },
  { value: 'search', label: '搜索' },
  { value: 'file', label: '文件' },
  { value: 'code', label: '代码' },
  { value: 'media', label: '媒体' },
  { value: 'custom', label: '自定义' },
]

const TRANSPORT_OPTIONS = [
  { value: 'stdio', label: 'stdio' },
  { value: 'streamable-http', label: 'streamable-http' },
]

export function McpServiceDialog({ service, template, open, onClose, onSave }: Props) {
  const draft = service || template || null
  const isOpen = open ?? (!!service || !!template)
  const isEdit = !!service
  const isTemplateInstall = !service && !!template
  const [saving, setSaving] = useState(false)
  const [form] = Form.useForm()
  const [errorText, setErrorText] = useState<string | null>(null)

  const title = isEdit
    ? '编辑 MCP 服务'
    : isTemplateInstall
      ? `从市场安装：${template?.display_name || template?.name}`
      : '注册自定义 MCP 服务'

  const handleOk = async () => {
    setErrorText(null)
    let values: Record<string, unknown>
    try {
      values = await form.validateFields()
    } catch {
      return
    }

    const name = String(values.name || '').trim()
    if (!isEdit && !name) {
      setErrorText('名称不能为空')
      return
    }
    const transport = String(values.transport || 'stdio')
    if (transport === 'stdio' && !String(values.command || '').trim()) {
      setErrorText('stdio 模式需要填写启动命令')
      return
    }
    if (transport === 'streamable-http' && !String(values.url || '').trim()) {
      setErrorText('streamable-http 模式需要填写 URL')
      return
    }

    const envTemplate: Record<string, string> = {}

    setSaving(true)
    try {
      if (isEdit) {
        const payload: UpdateMcpPayload = {
          display_name: (values.display_name as string) || service?.display_name || service?.name || '',
          description: (values.description as string) || '',
          category: values.category as string,
          transport,
          version: (values.version as string) || '',
          author: (values.author as string) || '',
          docs_url: (values.docs_url as string) || '',
          env_template: envTemplate,
          source: draft?.source || undefined,
          template: false,
          enabled: !!values.enabled,
        }
        if (transport === 'stdio') payload.command = (values.command as string) || ''
        if (transport === 'streamable-http') payload.url = (values.url as string) || ''
        await onSave(payload, isEdit)
      } else {
        const payload: CreateMcpPayload = {
          name,
          display_name: (values.display_name as string) || name,
          description: (values.description as string) || '',
          category: values.category as string,
          transport,
          version: (values.version as string) || '',
          author: (values.author as string) || '',
          docs_url: (values.docs_url as string) || '',
          env_template: envTemplate,
          source: isTemplateInstall ? template?.source || 'catalog' : draft?.source || undefined,
          template: false,
          enabled: !!values.enabled,
        }
        if (transport === 'stdio') payload.command = (values.command as string) || ''
        if (transport === 'streamable-http') payload.url = (values.url as string) || ''
        await onSave(payload, isEdit)
      }
      message.success(isEdit ? '保存成功' : '安装成功')
      onClose()
    } catch (err: unknown) {
      const anyErr = err as { response?: { data?: { detail?: string } }; message?: string }
      setErrorText(anyErr?.response?.data?.detail || anyErr?.message || '保存失败')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      title={title}
      open={isOpen}
      onCancel={onClose}
      onOk={handleOk}
      confirmLoading={saving}
      okText={isEdit ? '保存' : isTemplateInstall ? '安装' : '注册'}
      cancelText="取消"
      maskClosable={!saving}
      width={720}
      destroyOnClose
    >
      {isTemplateInstall ? (
        <Alert
          type="info"
          showIcon
          message="市场模板只会预填命令、文档和环境变量占位。安装后会成为你的自定义 MCP 服务，不会覆盖系统内置项。"
          style={{ marginBottom: 16 }}
        />
      ) : null}

      {errorText ? (
        <Alert
          type="error"
          showIcon
          message={errorText}
          style={{ marginBottom: 16 }}
        />
      ) : null}

      <Form
        form={form}
        layout="vertical"
        initialValues={{
          name: draft?.name || '',
          display_name: draft?.display_name || '',
          description: draft?.description || '',
          category: draft?.category || 'custom',
          transport: draft?.transport || 'stdio',
          command: draft?.command || '',
          url: draft?.url || '',
          version: draft?.version || '',
          author: draft?.author || '',
          docs_url: draft?.docs_url || '',
          env_template: JSON.stringify(draft?.env_template || {}, null, 2),
          enabled: service?.enabled ?? true,
        }}
        disabled={saving}
        style={{ marginTop: 8 }}
      >
        {!isEdit ? (
          <Row gutter={16}>
            <Col span={12}>
              <Form.Item
                label="名称"
                name="name"
                rules={[{ required: true, message: '请输入名称' }]}
              >
                <Input placeholder="my-mcp" />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="显示名" name="display_name">
                <Input placeholder="我的 MCP" />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="分类" name="category">
                <Select options={CATEGORY_OPTIONS} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="传输方式" name="transport">
                <Select options={TRANSPORT_OPTIONS} />
              </Form.Item>
            </Col>
          </Row>
        ) : (
          <Row gutter={16}>
            <Col span={12}>
              <Form.Item label="显示名" name="display_name">
                <Input placeholder={service?.name} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="分类" name="category">
                <Select options={CATEGORY_OPTIONS} />
              </Form.Item>
            </Col>
            {/* 内置服务在进程内加载，无传输协议，隐藏传输方式 */}
            {!service?.builtin && (
              <Col span={12}>
                <Form.Item label="传输方式" name="transport">
                  <Select options={TRANSPORT_OPTIONS} />
                </Form.Item>
              </Col>
            )}
            <Col span={12}>
              <Form.Item label="版本" name="version">
                <Input placeholder="1.0.0" />
              </Form.Item>
            </Col>
          </Row>
        )}

        <Form.Item shouldUpdate={(prev, next) => prev.transport !== next.transport} noStyle>
          {({ getFieldValue }) => {
            if (service?.builtin) return null
            const transport = getFieldValue('transport') || 'stdio'
            if (transport === 'stdio') {
              return (
                <Form.Item
                  label="启动命令"
                  name="command"
                  extra={isEdit ? null : <span style={{ fontSize: 11, color: '#8c8c8c' }}>如：npx -y @modelcontextprotocol/server-github 或 python -m your_mcp_server</span>}
                  rules={[{ required: isEdit ? false : true, message: 'stdio 模式需要填写启动命令' }]}
                >
                  <Input />
                </Form.Item>
              )
            }
            return (
              <Form.Item
                label="服务 URL"
                name="url"
                rules={[{ required: isEdit ? false : true, message: 'streamable-http 模式需要填写 URL' }]}
              >
                <Input placeholder="http://localhost:8000/mcp" />
              </Form.Item>
            )
          }}
        </Form.Item>

        {!isEdit ? (
          <Row gutter={16}>
            <Col span={12}>
              <Form.Item label="版本" name="version">
                <Input placeholder="1.0.0" />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item label="作者" name="author">
                <Input />
              </Form.Item>
            </Col>
          </Row>
        ) : (
          <Form.Item label="作者" name="author">
            <Input />
          </Form.Item>
        )}

        <Form.Item label="描述" name="description">
          <Input.TextArea rows={3} />
        </Form.Item>

        <Alert
          type="info"
          showIcon
          message="环境变量已拆分为独立配置。保存服务后，请在 MCP 卡片的「管理」里配置 key/value/secret。"
          style={{ marginBottom: 16 }}
        />

        <Form.Item label="文档 URL" name="docs_url">
          <Input placeholder="https://..." />
        </Form.Item>

        <Form.Item label="启用" name="enabled" valuePropName="checked">
          <Switch />
        </Form.Item>
      </Form>
    </Modal>
  )
}
