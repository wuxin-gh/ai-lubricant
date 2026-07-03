import { useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  Input,
  Modal,
  Popconfirm,
  Row,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { AdminPage } from '../shared/AdminPage'
import {
  addProxy,
  deleteProxy,
  getProxies,
  updateProxies,
} from '../../api/proxyPool'
import type { ProxyEntry, ProxyInput } from '../../api/proxyPool'

interface ProxyFormValues {
  name: string
  url: string
  username?: string
  password?: string
}

interface ProxyRow {
  id: string
  name: string
  url: string
  protocol: string
  auth: boolean
}

function extractProtocol(url: string): string {
  const match = url.match(/^([a-z]+):\/\//i)
  return match ? match[1].toUpperCase() : 'HTTP'
}

export function ProxyPool() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [deleteLoadingId, setDeleteLoadingId] = useState<string | null>(null)

  const [modalOpen, setModalOpen] = useState(false)
  const [editingProxy, setEditingProxy] = useState<ProxyEntry | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)

  const [form] = Form.useForm<ProxyFormValues>()
  const isEdit = !!editingProxy

  const fetchData = async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getProxies()
      setProxies(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void fetchData()
  }, [])

  const openAddModal = () => {
    setEditingProxy(null)
    setModalError(null)
    setModalOpen(true)
    form.setFieldsValue({ name: '', url: '', username: '', password: '' })
  }

  const openEditModal = (proxy: ProxyEntry) => {
    setEditingProxy(proxy)
    setModalError(null)
    setModalOpen(true)
    form.setFieldsValue({
      name: proxy.name,
      url: proxy.url,
      username: proxy.username,
      password: proxy.password,
    })
  }

  const closeModal = () => {
    if (saving) return
    setModalOpen(false)
    setEditingProxy(null)
    setModalError(null)
  }

  const handleSubmit = async () => {
    setModalError(null)
    let values: ProxyFormValues
    try {
      values = await form.validateFields()
    } catch {
      return
    }

    const payload: ProxyInput = {
      name: values.name.trim(),
      url: values.url.trim(),
      username: (values.username || '').trim(),
      password: values.password || '',
    }

    setSaving(true)
    try {
      if (editingProxy) {
        const current = await getProxies()
        await updateProxies(
          current.map((proxy) =>
            proxy.id === editingProxy.id
              ? payload
              : {
                  name: proxy.name,
                  url: proxy.url,
                  username: proxy.username,
                  password: proxy.password,
                },
          ),
        )
        message.success('代理已更新')
      } else {
        await addProxy(payload)
        message.success('代理已添加')
      }
      await fetchData()
      setModalOpen(false)
      setEditingProxy(null)
    } catch (err) {
      const action = isEdit ? '保存' : '添加'
      setModalError(err instanceof Error ? `${action}代理失败: ${err.message}` : `${action}代理失败`)
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (row: ProxyRow) => {
    setDeleteLoadingId(row.id)
    try {
      await deleteProxy(row.id)
      message.success('代理已删除')
      await fetchData()
    } catch (err) {
      message.error(err instanceof Error ? `删除代理失败: ${err.message}` : '删除代理失败')
    } finally {
      setDeleteLoadingId(null)
    }
  }

  const rows: ProxyRow[] = useMemo(
    () =>
      proxies.map((p) => ({
        id: p.id,
        name: p.name,
        url: p.url,
        protocol: extractProtocol(p.url),
        auth: !!p.username,
      })),
    [proxies],
  )

  const authCount = rows.filter((r) => r.auth).length
  const noAuthCount = rows.length - authCount

  const columns: ColumnsType<ProxyRow> = [
    { title: '名称', dataIndex: 'name', width: 180 },
    {
      title: '端点',
      dataIndex: 'url',
      width: 360,
      render: (url: string) => <Typography.Text code>{url}</Typography.Text>,
    },
    {
      title: '协议',
      dataIndex: 'protocol',
      width: 90,
      render: (protocol: string) => <Tag color="blue">{protocol}</Tag>,
    },
    {
      title: '认证',
      dataIndex: 'auth',
      width: 110,
      render: (auth: boolean) => (
        <Tag color={auth ? 'success' : 'default'}>{auth ? '已配置' : '无认证'}</Tag>
      ),
    },
    {
      title: 'ID',
      dataIndex: 'id',
      width: 200,
      render: (id: string) => <Typography.Text type="secondary">{id}</Typography.Text>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 160,
      render: (_, row) => (
        <Space>
          <Button size="small" onClick={() => openEditModal(proxies.find((p) => p.id === row.id)!)}>
            编辑
          </Button>
          <Popconfirm
            title={`确定删除代理 ${row.name}？`}
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true, loading: deleteLoadingId === row.id }}
            onConfirm={() => void handleDelete(row)}
          >
            <Button size="small" danger>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  return (
    <AdminPage
      title="代理池"
      description="管理账号访问上游时的代理服务器"
      actions={
        <>
          <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void fetchData()}>
            刷新数据
          </Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={openAddModal}>
            添加代理
          </Button>
        </>
      }
    >
      {error ? (
        <Alert
          type="error"
          showIcon
          message="加载失败"
          description={error}
          action={
            <Button size="small" onClick={() => void fetchData()}>
              重试
            </Button>
          }
        />
      ) : null}

      <Row gutter={12}>
        <Col span={8}>
          <Card size="small"><Statistic title="代理总数" value={rows.length} valueStyle={{ color: 'var(--blue)' }} /></Card>
        </Col>
        <Col span={8}>
          <Card size="small"><Statistic title="需认证" value={authCount} valueStyle={{ color: 'var(--green)' }} /></Card>
        </Col>
        <Col span={8}>
          <Card size="small"><Statistic title="无认证" value={noAuthCount} valueStyle={{ color: 'var(--yellow)' }} /></Card>
        </Col>
      </Row>

      <Card
        title="代理列表"
        extra={<Typography.Text type="secondary">共 {rows.length} 个代理</Typography.Text>}
      >
        <Table<ProxyRow>
          rowKey="id"
          columns={columns}
          dataSource={rows}
          loading={loading}
          pagination={false}
          scroll={{ x: 'max-content' }}
          locale={{ emptyText: '暂无代理配置' }}
        />
      </Card>

      <Card title="配置说明" extra={<Typography.Text type="secondary">代理与账号的关联方式</Typography.Text>}>
        <Descriptions column={1} size="small">
          <Descriptions.Item label={<Typography.Text type="secondary">代理来源</Typography.Text>}>
            <Typography.Text>config.json → proxies</Typography.Text>
          </Descriptions.Item>
          <Descriptions.Item label={<Typography.Text type="secondary">账号绑定</Typography.Text>}>
            在账号配置中选择代理池中的代理
          </Descriptions.Item>
          <Descriptions.Item label={<Typography.Text type="secondary">认证方式</Typography.Text>}>
            用户名/密码自动拼入代理 URL
          </Descriptions.Item>
          <Descriptions.Item label={<Typography.Text type="secondary">协议支持</Typography.Text>}>
            HTTP / SOCKS5（由 URL scheme 决定）
          </Descriptions.Item>
        </Descriptions>
      </Card>

      <Modal
        title={isEdit ? '编辑代理' : '添加代理'}
        open={modalOpen}
        onCancel={closeModal}
        destroyOnClose
        maskClosable={!saving}
        onOk={handleSubmit}
        confirmLoading={saving}
        okText={isEdit ? '保存' : '添加代理'}
        cancelText="取消"
        width={640}
      >
        <Form<ProxyFormValues>
          form={form}
          layout="vertical"
          initialValues={{ name: '', url: '', username: '', password: '' }}
          disabled={saving}
          style={{ marginTop: 8 }}
        >
          <Form.Item
            label="名称"
            name="name"
            rules={[{ required: true, message: '请输入名称' }]}
          >
            <Input placeholder="如：本地代理1" autoFocus />
          </Form.Item>
          <Form.Item
            label="URL"
            name="url"
            rules={[{ required: true, message: '请输入 URL' }]}
          >
            <Input placeholder="http://127.0.0.1:7890" />
          </Form.Item>
          <Form.Item label="用户名" name="username">
            <Input placeholder="代理认证用户名（可选）" autoComplete="off" />
          </Form.Item>
          <Form.Item label="密码" name="password">
            <Input.Password
              placeholder="代理认证密码（可选）"
              autoComplete="new-password"
            />
          </Form.Item>
          {!isEdit ? (
            <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}>
              用户名/密码会在运行时自动拼入代理 URL；账号只能从代理池绑定代理。
            </Typography.Paragraph>
          ) : null}
          {modalError ? <Alert type="error" showIcon message={modalError} style={{ marginTop: 12 }} /> : null}
        </Form>
      </Modal>
    </AdminPage>
  )
}
