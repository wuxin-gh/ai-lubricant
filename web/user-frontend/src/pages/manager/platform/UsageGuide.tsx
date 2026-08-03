/**
 * 使用指南（平台管理页）。
 * 从 admin-frontend 的 antd 版重写为 shadcn；数据层继续复用 `@/@admin-port/api/*`（纯 axios）。
 */
import { useEffect, useState } from 'react'
import { Check, Copy } from 'lucide-react'
import { toast } from 'sonner'
import { AdminPage, SectionCard, SimpleTable } from '@/components/manager/platform-page'
import type { SimpleTableColumn } from '@/components/manager/platform-page'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Empty, EmptyDescription, EmptyHeader } from '@/components/ui/empty'
import { Skeleton } from '@/components/ui/skeleton'
import { getProviders } from '@/@admin-port/api/providers'
import type { ProviderLite } from '@/@admin-port/types/admin'

interface ModelInfo {
  name: string
  providers: string[]
}

type ParamRow = {
  param: string
  type: string
  desc: string
}

type EndpointRow = {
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

function InlineCode({ children }: { children: React.ReactNode }) {
  return (
    <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{children}</code>
  )
}

function CodeBlock({ children }: { children: string }) {
  const [copied, setCopied] = useState(false)
  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(children)
      setCopied(true)
      toast.success('已复制')
      setTimeout(() => setCopied(false), 1500)
    } catch {
      toast.error('复制失败')
    }
  }
  return (
    <div className="relative mb-4">
      <pre className="overflow-x-auto rounded-md border bg-muted/50 p-3 font-mono text-[13px] leading-relaxed whitespace-pre">
        {children}
      </pre>
      <Button
        type="button"
        variant="ghost"
        size="icon-sm"
        className="absolute right-1.5 top-1.5"
        onClick={() => void handleCopy()}
        aria-label="复制"
      >
        {copied ? <Check className="text-green-600 dark:text-green-400" /> : <Copy />}
      </Button>
    </div>
  )
}

function SubHeading({ children }: { children: React.ReactNode }) {
  return <h5 className="mb-2 mt-4 text-sm font-semibold">{children}</h5>
}

function ParamTable({ rows }: { rows: ParamRow[] }) {
  const columns: SimpleTableColumn<ParamRow>[] = [
    { key: 'param', label: '参数', width: 200, render: (v) => <InlineCode>{v as string}</InlineCode> },
    { key: 'type', label: '类型', width: 140, render: (v) => <InlineCode>{v as string}</InlineCode> },
    { key: 'desc', label: '说明' },
  ]
  return <SimpleTable<ParamRow> rowKey="param" columns={columns} rows={rows} />
}

function EndpointTable({ rows }: { rows: EndpointRow[] }) {
  const columns: SimpleTableColumn<EndpointRow>[] = [
    {
      key: 'method',
      label: '方法',
      width: 100,
      render: (v) => (
        <Badge
          variant="outline"
          className={
            v === 'GET'
              ? 'text-green-600 dark:text-green-400'
              : 'text-blue-600 dark:text-blue-400'
          }
        >
          {v as string}
        </Badge>
      ),
    },
    { key: 'path', label: '路径', width: 320, render: (v) => <InlineCode>{v as string}</InlineCode> },
    { key: 'desc', label: '说明' },
  ]
  return <SimpleTable<EndpointRow> rowKey="path" columns={columns} rows={rows} />
}

export function UsageGuide() {
  return (
    <AdminPage title="使用指南" description="API 接口文档和调用示例，帮助客户端快速接入服务">
      <UsageGuideBody />
    </AdminPage>
  )
}

/**
 * 使用指南正文（不含 AdminPage 页壳）。
 * 供独立页 UsageGuide 与 API Keys 页的「使用方法」弹框共用。
 */
export function UsageGuideBody() {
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
    <div className="flex w-full flex-col gap-4">
      <SectionCard title="API 端点">
        <Alert className="mb-3">
          <AlertDescription>
            基础地址为 http://localhost:8000，请替换为您实际部署的服务地址。API Key 请在「API Keys」页面创建和管理。
          </AlertDescription>
        </Alert>
        <EndpointTable rows={ENDPOINTS} />
      </SectionCard>

      <SectionCard title="OpenAI Chat Completions">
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
      </SectionCard>

      <SectionCard title="Anthropic Messages">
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
      </SectionCard>

      <SectionCard
        title="可用模型"
        extra={<span className="text-sm text-muted-foreground">当前服务支持的模型列表（动态获取）</span>}
      >
        {loading ? (
          <div className="space-y-2">
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-4 w-full" />
            <Skeleton className="h-4 w-2/3" />
          </div>
        ) : error ? (
          <Alert variant="destructive">
            <AlertDescription>{`加载失败：${error}`}</AlertDescription>
          </Alert>
        ) : models.length === 0 ? (
          <Empty>
            <EmptyHeader>
              <EmptyDescription>暂无可用模型</EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : (
          <div className="flex flex-wrap gap-2">
            {models.map((m) => (
              <div key={m.name} className="rounded-md border px-2.5 py-1">
                <div className="text-[13px] font-semibold">{m.name}</div>
                <div className="mt-0.5 text-[11px] text-muted-foreground">{m.providers.join(', ')}</div>
              </div>
            ))}
          </div>
        )}
      </SectionCard>
    </div>
  )
}
