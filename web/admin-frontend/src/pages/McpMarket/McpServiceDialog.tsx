import { useState } from 'react'
import type { McpService, CreateMcpPayload, UpdateMcpPayload } from '../../api/mcp'

interface Props {
  service: McpService | null
  onClose: () => void
  onSave: (payload: CreateMcpPayload | UpdateMcpPayload, isEdit: boolean) => Promise<void>
}

export function McpServiceDialog({ service, onClose, onSave }: Props) {
  const isEdit = !!service
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const [name, setName] = useState(service?.name || '')
  const [displayName, setDisplayName] = useState(service?.display_name || '')
  const [description, setDescription] = useState(service?.description || '')
  const [category, setCategory] = useState(service?.category || 'custom')
  const [transport, setTransport] = useState(service?.transport || 'stdio')
  const [command, setCommand] = useState(service?.command || '')
  const [url, setUrl] = useState(service?.url || '')
  const [version, setVersion] = useState(service?.version || '')
  const [author, setAuthor] = useState(service?.author || '')
  const [docsUrl, setDocsUrl] = useState(service?.docs_url || '')
  const [installCommand, setInstallCommand] = useState(service?.install_command || '')
  const [enabled, setEnabled] = useState(service?.enabled ?? true)

  const handleSave = async () => {
    if (!isEdit && !name.trim()) { setError('名称不能为空'); return }
    if (transport === 'stdio' && !command.trim()) { setError('stdio 模式需要填写启动命令'); return }
    if (transport === 'streamable-http' && !url.trim()) { setError('streamable-http 模式需要填写 URL'); return }

    setSaving(true)
    setError('')
    try {
      const payload: any = {
        display_name: displayName || name,
        description, category, transport, version, author,
        docs_url: docsUrl, install_command: installCommand, enabled,
      }
      if (transport === 'stdio') payload.command = command
      if (transport === 'streamable-http') payload.url = url
      if (!isEdit) payload.name = name
      await onSave(payload, isEdit)
      onClose()
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '保存失败')
    }
    setSaving(false)
  }

  return (
    <div style={overlay} onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div style={dialog}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 20 }}>
          <h2 style={{ margin: 0, fontSize: 18, color: '#e2e8f0' }}>
            {isEdit ? '编辑 MCP 服务' : '注册自定义 MCP 服务'}
          </h2>
          <button onClick={onClose} style={{ background: 'none', border: 'none', color: '#94a3b8', fontSize: 20, cursor: 'pointer' }}>✕</button>
        </div>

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
            <Field label="启动命令 *" fullWidth hint="如：uvx cdp-bridge@latest">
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
          <Field label="文档 URL" fullWidth>
            <input value={docsUrl} onChange={e => setDocsUrl(e.target.value)} style={input} placeholder="https://..." />
          </Field>
          <Field label="安装命令" fullWidth hint="如：pip install xxx 或 uvx xxx@latest">
            <input value={installCommand} onChange={e => setInstallCommand(e.target.value)} style={input} />
          </Field>
          <Field label="">
            <label style={checkboxLabel}>
              <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />
              启用此服务
            </label>
          </Field>
        </div>

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 10, marginTop: 20, paddingTop: 16, borderTop: '1px solid #334155' }}>
          <button onClick={onClose} style={{ ...btnBase, background: '#374151', color: '#e2e8f0' }}>取消</button>
          <button onClick={handleSave} disabled={saving} style={{ ...btnBase, background: '#10b981', color: '#fff' }}>
            {saving ? '保存中...' : isEdit ? '保存' : '注册'}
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
  padding: 28, width: 680, maxWidth: '90vw', maxHeight: '90vh', overflow: 'auto',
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
