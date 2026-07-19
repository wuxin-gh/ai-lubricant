import { useEffect, useState } from 'react'
import { Alert, Card, Empty, Skeleton, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { AdminPage } from '../shared/AdminPage'
import { getProviders } from '../../api/providers'
import type { ProviderLite } from '../../types/admin'

interface ModelInfo {
  name: string
  providers: string[]
}

interface ParamRow {
  param: string
  type: string
  desc: string
}

interface EndpointRow {
  method: 'GET' | 'POST'
  path: string
  desc: string
}

const ENDPOINTS: EndpointRow[] = [
  { method: 'GET', path: '/v1/models', desc: '可用模型列表' },
  { method: 'POST', path: '/v1/chat/completions', desc: 'OpenAI 兼容聊天接口' },
  { method: 'POST', path: '/v1/messages', desc: 'Anthropic 兼容消息接口' },
]

const OPENAI_PARAMS: ParamRow[] = [
  { param: 'model', type: 'string', desc: '模型ID，从 /v1/models 获取' },
  { param: 'messages', type: 'array', desc: '消息数组，[{role, content}]' },
  { param: 'stream', type: 'boolean', desc: '是否流式返回，默认 false' },
  { param: 'temperature', type: 'number', desc: '采样温度，0-2，默认 0.7' },
  { param: 'max_tokens', type: 'number', desc: '最大输出 token 数' },
  { param: 'tools', type: 'array', desc: '工具定义数组' },
]

const ANTHROPIC_PARAMS: ParamRow[] = [
  { param: 'model', type: 'string', desc: '模型ID' },
  { param: 'messages', type: 'array', desc: '消息数组' },
  { param: 'max_tokens', type: 'number', desc: '最大输出 token 数' },
  { param: 'stream', type: 'boolean', desc: '是否流式返回' },
  { param: 'system', type: 'string', desc: '系统提示词' },
  { param: 'tools', type: 'array', desc: '工具定义数组' },
]

function CodeBlock({ children }: { children: string }) {
  return (
    <Typography.Paragraph
      copyable={{ text: children }}
      style={{ marginBottom: 16 }}
    >
      <pre
        style={{
          fontFamily: 'var(--fontM)',
          background: 'var(--bg)',
          padding: 12,
          borderRadius: 'var(--radius)',
          overflowX: 'auto',
          border: '1px solid var(--border)',
          fontSize: 13,
          lineHeight: 1.6,
          color: 'var(--text)',
          margin: 0,
          whiteSpace: 'pre',
        }}
      >
        {children}
      </pre>
    </Typography.Paragraph>
  )
}

function SubHeading({ children }: { children: React.ReactNode }) {
  return (
    <Typography.Title level={5} style={{ margin: '16px 0 8px' }}>
      {children}
    </Typography.Title>
  )
}

function ParamTable({ rows }: { rows: ParamRow[] }) {
  const columns: ColumnsType<ParamRow> = [
    { title: '参数', dataIndex: 'param', width: 200, render: (v: string) => <Typography.Text code>{v}</Typography.Text> },
    { title: '类型', dataIndex: 'type', width: 140, render: (v: string) => <Typography.Text code>{v}</Typography.Text> },
    { title: '说明', dataIndex: 'desc' },
  ]
  return <Table<ParamRow> rowKey="param" columns={columns} dataSource={rows} pagination={false} size="small" />
}

function EndpointTable({ rows }: { rows: EndpointRow[] }) {
  const columns: ColumnsType<EndpointRow> = [
    {
      title: '方法',
      dataIndex: 'method',
      width: 100,
      render: (v: EndpointRow['method']) => (
        <Tag color={v === 'GET' ? 'green' : 'blue'}>{v}</Tag>
      ),
    },
    { title: '路径', dataIndex: 'path', width: 320, render: (v: string) => <Typography.Text code>{v}</Typography.Text> },
    { title: '说明', dataIndex: 'desc' },
  ]
  return <Table<EndpointRow> rowKey="path" columns={columns} dataSource={rows} pagination={false} size="small" />
}

export function UsageGuide() {
  const [models, setModels] = useState<ModelInfo[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    getProviders({ lite: true })
      .then((providers: ProviderLite[]) => {
        if (cancelled) return
        const modelMap = new Map<string, string[]>()
        for (const provider of providers) {
          for (const model of provider.models ?? []) {
            const existing = modelMap.get(model)
            if (existing) {
              if (!existing.includes(provider.name)) existing.push(provider.name)
            } else {
              modelMap.set(model, [provider.name])
            }
          }
        }
        const result: ModelInfo[] = Array.from(modelMap.entries())
          .map(([name, provs]) => ({ name, providers: provs }))
          .sort((a, b) => a.name.localeCompare(b.name))
        setModels(result)
        setError(null)
      })
      .catch((err: unknown) => {
        if (cancelled) return
        setError(err instanceof Error ? err.message : '加载模型列表失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [])

  return (
    <AdminPage title="使用指南" description="API 接口文档和调用示例，帮助客户端快速接入服务">
      <Card size="small" title="API 端点" styles={{ body: { paddingTop: 12 } }}>
        <Alert
          type="info"
          showIcon
          message="基础地址为 http://localhost:8000，请替换为您实际部署的服务地址。API Key 请在「API Keys」页面创建和管理。"
          style={{ marginBottom: 12 }}
        />
        <EndpointTable rows={ENDPOINTS} />
      </Card>

      <Card size="small" title="OpenAI Chat Completions" styles={{ body: { paddingTop: 12 } }}>
        <SubHeading>鉴权方式</SubHeading>
        <CodeBlock>{`Authorization: Bearer YOUR_API_KEY`}</CodeBlock>

        <SubHeading>核心参数</SubHeading>
        <ParamTable rows={OPENAI_PARAMS} />

        <SubHeading>curl 示例</SubHeading>
        <CodeBlock>{`curl http://localhost:8000/v1/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer YOUR_API_KEY" \\
  -d '{
    "model": "qwen-plus",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'`}</CodeBlock>

        <SubHeading>Python SDK 示例</SubHeading>
        <CodeBlock>{`from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="YOUR_API_KEY"
)

response = client.chat.completions.create(
    model="qwen-plus",
    messages=[{"role": "user", "content": "你好"}],
    stream=True
)
for chunk in response:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")`}</CodeBlock>
      </Card>

      <Card size="small" title="Anthropic Messages" styles={{ body: { paddingTop: 12 } }}>
        <SubHeading>鉴权方式</SubHeading>
        <CodeBlock>{`x-api-key: YOUR_API_KEY`}</CodeBlock>

        <SubHeading>核心参数</SubHeading>
        <ParamTable rows={ANTHROPIC_PARAMS} />

        <SubHeading>curl 示例</SubHeading>
        <CodeBlock>{`curl http://localhost:8000/v1/messages \\
  -H "Content-Type: application/json" \\
  -H "x-api-key: YOUR_API_KEY" \\
  -d '{
    "model": "qwen-plus",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好"}]
  }'`}</CodeBlock>
      </Card>

      <Card size="small" title="可用模型" extra={<Typography.Text type="secondary">当前服务支持的模型列表（动态获取）</Typography.Text>}>
        {loading ? (
          <Skeleton active paragraph={{ rows: 2 }} />
        ) : error ? (
          <Alert type="error" showIcon message={`加载失败：${error}`} />
        ) : models.length === 0 ? (
          <Empty description="暂无可用模型" image={Empty.PRESENTED_IMAGE_SIMPLE} />
        ) : (
          <Space wrap size={[8, 8]}>
            {models.map((m) => (
              <Tag key={m.name} style={{ padding: '4px 10px', margin: 0 }}>
                <div style={{ fontWeight: 600, fontSize: 13 }}>{m.name}</div>
                <div style={{ fontSize: 11, color: 'var(--text2)', marginTop: 2 }}>{m.providers.join(', ')}</div>
              </Tag>
            ))}
          </Space>
        )}
      </Card>
    </AdminPage>
  )
}
