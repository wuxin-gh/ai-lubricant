import { useEffect, useState, type CSSProperties } from 'react'
import { AdminPage, SectionCard } from '../shared/AdminPage'
import { getProviders } from '../../api/providers'
import type { ProviderSummary } from '../../types/admin'

interface ModelInfo {
  name: string
  providers: string[]
}

export function UsageGuide() {
  const [models, setModels] = useState<ModelInfo[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    getProviders()
      .then((providers: ProviderSummary[]) => {
        if (cancelled) return
        const modelMap = new Map<string, string[]>()
        for (const p of providers) {
          for (const m of p.models ?? []) {
            const existing = modelMap.get(m)
            if (existing) {
              if (!existing.includes(p.name)) {
                existing.push(p.name)
              }
            } else {
              modelMap.set(m, [p.name])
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

  const subHeading: CSSProperties = {
    fontSize: '15px',
    fontWeight: 700,
    color: 'var(--textH)',
    margin: '0 0 10px 0',
  }

  const codeBlock: CSSProperties = {
    fontFamily: 'var(--fontM)',
    background: 'var(--bg)',
    padding: '12px',
    borderRadius: 'var(--radius)',
    overflowX: 'auto',
    border: '1px solid var(--border)',
    fontSize: '13px',
    lineHeight: '1.6',
    color: 'var(--text)',
    margin: '0 0 16px 0',
    whiteSpace: 'pre',
  }

  const noteStyle: CSSProperties = {
    fontSize: '13px',
    color: 'var(--text2)',
    padding: '8px 12px',
    background: 'var(--surface2)',
    borderRadius: 'var(--radius)',
    border: '1px solid var(--border)',
    margin: '0 0 16px 0',
    lineHeight: '1.6',
  }

  const tableStyle: CSSProperties = {
    width: '100%',
    borderCollapse: 'collapse',
    fontSize: '13px',
    margin: '0 0 16px 0',
  }

  const thStyle: CSSProperties = {
    textAlign: 'left',
    padding: '8px 12px',
    fontWeight: 700,
    color: 'var(--textH)',
    background: 'var(--surface2)',
    borderBottom: '1px solid var(--border)',
    fontSize: '12px',
    textTransform: 'uppercase',
    letterSpacing: '0.5px',
  }

  const tdStyle: CSSProperties = {
    padding: '8px 12px',
    color: 'var(--text)',
    borderBottom: '1px solid var(--border)',
  }

  const monoTd: CSSProperties = {
    padding: '8px 12px',
    color: 'var(--text)',
    borderBottom: '1px solid var(--border)',
    fontFamily: 'var(--fontM)',
    fontSize: '12px',
  }

  const inlineCode: CSSProperties = {
    fontFamily: 'var(--fontM)',
    fontSize: '12px',
    background: 'var(--surface2)',
    padding: '2px 6px',
    borderRadius: '4px',
    border: '1px solid var(--border)',
  }

  const modelTag: CSSProperties = {
    display: 'inline-flex',
    flexDirection: 'column',
    padding: '6px 14px',
    borderRadius: '999px',
    background: 'var(--surface2)',
    border: '1px solid var(--border)',
    margin: '4px',
  }

  const modelTagName: CSSProperties = {
    fontWeight: 600,
    fontSize: '13px',
    color: 'var(--textH)',
  }

  const modelTagProvider: CSSProperties = {
    fontSize: '11px',
    color: 'var(--text2)',
    marginTop: '2px',
  }

  const endpointRows = [
    { method: 'GET', path: '/v1/models', desc: '可用模型列表' },
    { method: 'POST', path: '/v1/chat/completions', desc: 'OpenAI 兼容聊天接口' },
    { method: 'POST', path: '/v1/messages', desc: 'Anthropic 兼容消息接口' },
  ]

  const openaiParams = [
    { param: 'model', type: 'string', desc: '模型ID，从 /v1/models 获取' },
    { param: 'messages', type: 'array', desc: '消息数组，[{role, content}]' },
    { param: 'stream', type: 'boolean', desc: '是否流式返回，默认 false' },
    { param: 'temperature', type: 'number', desc: '采样温度，0-2，默认 0.7' },
    { param: 'max_tokens', type: 'number', desc: '最大输出 token 数' },
    { param: 'tools', type: 'array', desc: '工具定义数组' },
  ]

  const anthropicParams = [
    { param: 'model', type: 'string', desc: '模型ID' },
    { param: 'messages', type: 'array', desc: '消息数组' },
    { param: 'max_tokens', type: 'number', desc: '最大输出 token 数' },
    { param: 'stream', type: 'boolean', desc: '是否流式返回' },
    { param: 'system', type: 'string', desc: '系统提示词' },
    { param: 'tools', type: 'array', desc: '工具定义数组' },
  ]

  return (
    <AdminPage
      title="使用指南"
      description="API 接口文档和调用示例，帮助客户端快速接入服务"
    >
      {/* ===== API 端点表格 ===== */}
      <SectionCard title="API 端点" description="服务提供的 API 端点概览">
        <div style={noteStyle}>
          以下示例中的基础地址为 <code style={inlineCode}>http://localhost:8000</code>，请替换为您实际部署的服务地址。API Key 请在「API Keys」页面创建和管理。
        </div>
        <table style={tableStyle}>
          <thead>
            <tr>
              <th style={thStyle}>方法</th>
              <th style={thStyle}>路径</th>
              <th style={thStyle}>说明</th>
            </tr>
          </thead>
          <tbody>
            {endpointRows.map((row) => (
              <tr key={row.path}>
                <td style={tdStyle}>
                  <span style={{
                    fontWeight: 700,
                    color: row.method === 'GET' ? 'var(--green)' : 'var(--blue)',
                  }}>
                    {row.method}
                  </span>
                </td>
                <td style={monoTd}>{row.path}</td>
                <td style={tdStyle}>{row.desc}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </SectionCard>

      {/* ===== OpenAI Chat Completions ===== */}
      <SectionCard title="OpenAI Chat Completions" description="OpenAI 兼容聊天接口使用说明">
        <h3 style={subHeading}>鉴权方式</h3>
        <pre style={codeBlock}>Authorization: Bearer YOUR_API_KEY</pre>

        <h3 style={subHeading}>核心参数</h3>
        <table style={tableStyle}>
          <thead>
            <tr>
              <th style={thStyle}>参数</th>
              <th style={thStyle}>类型</th>
              <th style={thStyle}>说明</th>
            </tr>
          </thead>
          <tbody>
            {openaiParams.map((p) => (
              <tr key={p.param}>
                <td style={monoTd}>{p.param}</td>
                <td style={monoTd}>{p.type}</td>
                <td style={tdStyle}>{p.desc}</td>
              </tr>
            ))}
          </tbody>
        </table>

        <h3 style={subHeading}>curl 示例</h3>
        <pre style={codeBlock}>{`curl http://localhost:8000/v1/chat/completions \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer YOUR_API_KEY" \\
  -d '{
    "model": "qwen-plus",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'`}</pre>

        <h3 style={subHeading}>Python SDK 示例</h3>
        <pre style={codeBlock}>{`from openai import OpenAI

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
        print(chunk.choices[0].delta.content, end="")`}</pre>
      </SectionCard>

      {/* ===== Anthropic Messages ===== */}
      <SectionCard title="Anthropic Messages" description="Anthropic 兼容消息接口使用说明">
        <h3 style={subHeading}>鉴权方式</h3>
        <pre style={codeBlock}>x-api-key: YOUR_API_KEY</pre>

        <h3 style={subHeading}>核心参数</h3>
        <table style={tableStyle}>
          <thead>
            <tr>
              <th style={thStyle}>参数</th>
              <th style={thStyle}>类型</th>
              <th style={thStyle}>说明</th>
            </tr>
          </thead>
          <tbody>
            {anthropicParams.map((p) => (
              <tr key={p.param}>
                <td style={monoTd}>{p.param}</td>
                <td style={monoTd}>{p.type}</td>
                <td style={tdStyle}>{p.desc}</td>
              </tr>
            ))}
          </tbody>
        </table>

        <h3 style={subHeading}>curl 示例</h3>
        <pre style={codeBlock}>{`curl http://localhost:8000/v1/messages \\
  -H "Content-Type: application/json" \\
  -H "x-api-key: YOUR_API_KEY" \\
  -d '{
    "model": "qwen-plus",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "你好"}]
  }'`}</pre>
      </SectionCard>

      {/* ===== 可用模型列表 ===== */}
      <SectionCard title="可用模型" description="当前服务支持的模型列表（动态获取）">
        {loading && (
          <div style={{ fontSize: '14px', color: 'var(--text2)' }}>
            正在加载模型列表...
          </div>
        )}
        {error && (
          <div style={{ fontSize: '14px', color: 'var(--red)' }}>
            加载失败：{error}
          </div>
        )}
        {!loading && !error && models.length === 0 && (
          <div style={{ fontSize: '14px', color: 'var(--text2)' }}>
            暂无可用模型
          </div>
        )}
        {!loading && !error && models.length > 0 && (
          <div style={{ display: 'flex', flexWrap: 'wrap', margin: '-4px' }}>
            {models.map((m) => (
              <span key={m.name} style={modelTag}>
                <span style={modelTagName}>{m.name}</span>
                <span style={modelTagProvider}>{m.providers.join(', ')}</span>
              </span>
            ))}
          </div>
        )}
      </SectionCard>
    </AdminPage>
  )
}
