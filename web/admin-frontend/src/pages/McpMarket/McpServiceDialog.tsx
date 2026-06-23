import { useState } from 'react'
import type { McpService, CreateMcpPayload, UpdateMcpPayload } from '../../api/mcp'

interface Props {
  service: McpService | null
  template?: McpService | null
  onClose: () => void
  onSave: (payload: CreateMcpPayload | UpdateMcpPayload, isEdit: boolean) => Promise<void>
}

export function McpServiceDialog({ service, template, onClose, onSave }: Props) {
  const draft = service || template || null
  const isEdit = !!service
  const isTemplateInstall = !service && !!template
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const [name, setName] = useState(draft?.name || '')
  const [displayName, setDisplayName] = useState(draft?.display_name || '')
  const [description, setDescription] = useState(draft?.description || '')
  const [category, setCategory] = useState(draft?.category || 'custom')
  const [transport, setTransport] = useState(draft?.transport || 'stdio')
  const [command, setCommand] = useState(draft?.command || '')
  const [url, setUrl] = useState(draft?.url || '')
  const [version, setVersion] = useState(draft?.version || '')
  const [author, setAuthor] = useState(draft?.author || '')
  const [docsUrl, setDocsUrl] = useState(draft?.docs_url || '')
  const [installCommand, setInstallCommand] = useState(draft?.install_command || '')
  const [envText, setEnvText] = useState(JSON.stringify(draft?.env_template || {}, null, 2))
  const [enabled, setEnabled] = useState(service?.enabled ?? true)

  const handleSave = async () => {
    if (!isEdit && !name.trim()) { setError('名称不能为空'); return }
    if (transport === 'stdio' && !command.trim()) { setError('stdio 模式需要填写启动命令'); return }
    if (transport === 'streamable-http' && !url.trim()) { setError('streamable-http 模式需要填写 URL'); return }

    let envTemplate: Record<string, string> = {}
    try {
      envTemplate = envText.trim() ? JSON.parse(envText) : {}
    } catch {
      setError('环境变量模板必须是合法 JSON，例如 {"GITHUB_TOKEN":"xxx"}')
      return
    }

    setSaving(true)
    setError('')
    try {
      const payload: CreateMcpPayload | UpdateMcpPayload = {
        display_name: displayName || name,
        description, category, transport, version, author,
        docs_url: docsUrl, install_command: installCommand,
        env_template: envTemplate,
        source: isTemplateInstall ? template?.source || 'catalog' : draft?.source || undefined,
        template: false,
        enabled,
      }
      if (transport === 'stdio') payload.command = command
      if (transport === 'streamable-http') payload.url = url
      if (!isEdit) payload.name = name.trim()
      await onSave(payload, isEdit)
      onClose()
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '保存失败')
    }
    setSaving(false)
  }

  const title = isEdit ? '编辑 MCP 服务' : isTemplateInstall ? `从市场安装：${template?.display_name || template?.name}` : '注册自定义 MCP 服务'

  return (
    <div style={overlay} onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div style={dialog}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 20 }}>
          <h2 style={{ margin: 0, fontSize: 18, color: '#e2e8f0' }}>{title}</h2>
          <button onClick={onClose} style={{ background: 'none', border: 'none', color: '#94a3b8', fontSize: 20, cursor: 'pointer' }}>x</button>
        </div>

        {isTemplateInstall && <div style={hintBox}>市场模板只会预填命令、文档和环境变量占位。安装后会成为你的自定义 MCP 服务，不会覆盖系统内置项。</div>}
        {error && <div style={{ color: '#ef4444', fontSize: 13, marginBottom: 12 }}>{error}</div>}

        <div style={formGrid}>
          {!isEdit && (
            <Field label="名称 *">
              <input value={name} onChange={e => setName(e.target.value)} style={input} placeholder="my-mcp" />
            </Field>
          )}
          <Field label="显示名">
            <input value={displayName} onChange={e => setDisplayName(e.target.value)} style={input} placeholder="我的 MCP" />
          </Field>
          <Field label="分类">
            <select value={category} onChange={e => setCategory(e.target.value)} style={input}>
              {['browser', 'search', 'file', 'code', 'media', 'custom'].map(c => <option key={c} value={c}>{c}</option>)}
            </select>
          </Field>
          <Field label="传输方式">
            <select value={transport} onChange={e => setTransport(e.target.value)} style={input}>
              <option value="stdio">stdio</option>
              <option value="streamable-http">streamable-http</option>
            </select>
          </Field>
          {transport === 'stdio' && (
            <Field label="启动命令 *" fullWidth hint="如：uvx cdp-bridge@latest 或 npx -y @modelcontextprotocol/server-github">
              <input value={command} onChange={e => setCommand(e.target.value)} style={input} />
            </Field>
          )}
          {transport === 'streamable-http' && (
            <Field label="服务 URL *" fullWidth>
              <input value={url} onChange={e => setUrl(e.target.value)} style={input} placeholder="http://localhost:8000/mcp" />
            </Field>
          )}
          <Field label="版本">
            <input value={version} onChange={e => setVersion(e.target.value)} style={input} placeholder="1.0.0" />
          </Field>
          <Field label="作者">
            <input value={author} onChange={e => setAuthor(e.target.value)} style={input} />
          </Field>
          <Field label="描述" fullWidth>
            <textarea value={description} onChange={e => setDescription(e.target.value)} style={{ ...input, minHeight: 70, resize: 'vertical' } as any} />
          </Field>
          <Field label="环境变量/参数模板" fullWidth hint="JSON 对象。市场模板里的 <your-xxx> 需要改成真实值。">
            <textarea value={envText} onChange={e => setEnvText(e.target.value)} style={{ ...input, minHeight: 92, resize: 'vertical', fontFamily: 'monospace' } as any} />
          </Field>
          <Field label="文档 URL" fullWidth>
            <input value={docsUrl} onChange={e => setDocsUrl(e.target.value)} style={input} placeholder="https://..." />
          </Field>
          <Field label="安装命令" fullWidth hint="如：pip install xxx / uvx xxx@latest / npx -y xxx">
            <input value={installCommand} onChange={e => setInstallCommand(e.target.value)} style={input} />
          </Field>
          <Field label="">
            <label style={checkboxLabel}>
              <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />
              安装后启用此服务
            </label>
          </Field>
        </div>

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, marginTop: 20, paddingTop: 16, borderTop: '1px solid #334155' }}>
          <button onClick={onClose} style={{ ...btnBase, background: '#374151', color: '#e2e8f0' }}>取消</button>
          <button onClick={handleSave} disabled={saving} style={{ ...btnBase, background: '#10b981', color: '#fff' }}>
            {saving ? '保存中...' : isEdit ? '保存' : isTemplateInstall ? '安装' : '注册'}
          </button>
        </div>
      </div>
    </div>
  )
}

function Field({ label, hint, fullWidth, children }: { label: string; hint?: string; fullWidth?: boolean; children: React.ReactNode }) {
  return (
    <div style={{ gridColumn: fullWidth ? '1 / -1' : undefined, marginBottom: 12 }}>
      {label && <label style={{ display: 'block', fontSize: 13, color: '#94a3b8', marginBottom: 4 }}>{label}</label>}
      {children}
      {hint && <div style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>{hint}</div>}
    </div>
  )
}

const overlay: React.CSSProperties = {
  position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.6)',
  display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000,
}

const dialog: React.CSSProperties = {
  background: '#0f172a', border: '1px solid #334155', borderRadius: 16,
  padding: 28, width: 720, maxWidth: '90vw', maxHeight: '90vh', overflow: 'auto',
}

const hintBox: React.CSSProperties = {
  background: 'rgba(59,130,246,0.12)', border: '1px solid rgba(59,130,246,0.25)',
  color: '#bfdbfe', borderRadius: 10, padding: '10px 12px', fontSize: 13, marginBottom: 14,
}

const formGrid: React.CSSProperties = {
  display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '0 20px',
}

const input: React.CSSProperties = {
  width: '100%', background: '#1e293b', border: '1px solid #334155', borderRadius: 6,
  padding: '8px 12px', fontSize: 13, color: '#e2e8f0', outline: 'none', boxSizing: 'border-box',
}

const checkboxLabel: React.CSSProperties = {
  display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, color: '#e2e8f0', cursor: 'pointer',
}

const btnBase: React.CSSProperties = {
  border: 'none', borderRadius: 8, padding: '8px 20px', fontSize: 14, cursor: 'pointer', fontWeight: 500,
}
