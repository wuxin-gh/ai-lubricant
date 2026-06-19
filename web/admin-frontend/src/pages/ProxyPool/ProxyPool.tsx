import { useState, useEffect } from 'react'
import type { CSSProperties, FormEvent } from 'react'
import {
  AdminPage,
  SectionCard,
  StatGrid,
  StatCard,
  InfoList,
  SimpleTable,
} from '../shared/AdminPage'
import { addProxy, deleteProxy, getProxies, updateProxies } from '../../api/proxyPool'
import type { ProxyEntry, ProxyInput } from '../../api/proxyPool'

const EMPTY_PROXY_FORM: ProxyInput = {
  name: '',
  url: '',
  username: '',
  password: '',
}

const btnBase: CSSProperties = {
  padding: '8px 16px',
  fontSize: '13px',
  fontWeight: '600',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  cursor: 'pointer',
  transition: 'all 0.12s',
  whiteSpace: 'nowrap',
}

const btnPrimary: CSSProperties = {
  ...btnBase,
  background: 'var(--blue)',
  color: '#fff',
  borderColor: 'var(--blue)',
}

const btnGhost: CSSProperties = {
  ...btnBase,
  background: 'var(--bg3)',
  color: 'var(--text)',
}

const btnDanger: CSSProperties = {
  ...btnBase,
  padding: '5px 12px',
  fontSize: '12px',
  background: 'transparent',
  color: 'var(--red)',
  borderColor: 'var(--red)',
}

const inputStyle: CSSProperties = {
  width: '100%',
  padding: '8px 12px',
  fontSize: '13px',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  background: 'var(--bg2)',
  color: 'var(--text)',
  outline: 'none',
  boxSizing: 'border-box',
  fontFamily: 'var(--font)',
}

const labelStyle: CSSProperties = {
  display: 'block',
  marginBottom: '6px',
  fontSize: '13px',
  fontWeight: '600',
  color: 'var(--text2)',
}

/** 从 URL 提取协议 */
function extractProtocol(url: string): string {
  const match = url.match(/^([a-z]+):\/\//i)
  return match ? match[1].toUpperCase() : 'HTTP'
}

/** 表格行类型 */
interface ProxyRow extends Record<string, unknown> {
  name: string
  url: string
  protocol: string
  auth: boolean
  id: string
}

export function ProxyPool() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [showAddForm, setShowAddForm] = useState(false)
  const [proxyForm, setProxyForm] = useState<ProxyInput>(EMPTY_PROXY_FORM)
  const [addLoading, setAddLoading] = useState(false)
  const [deleteLoadingId, setDeleteLoadingId] = useState<string | null>(null)
  const [editId, setEditId] = useState<string | null>(null)
  const [editForm, setEditForm] = useState<ProxyInput>(EMPTY_PROXY_FORM)
  const [editLoading, setEditLoading] = useState(false)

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
    fetchData()
  }, [])

  const updateFormField = (field: keyof ProxyInput, value: string) => {
    setProxyForm((prev) => ({ ...prev, [field]: value }))
  }

  const updateEditFormField = (field: keyof ProxyInput, value: string) => {
    setEditForm((prev) => ({ ...prev, [field]: value }))
  }

  const resetAddForm = () => {
    setProxyForm(EMPTY_PROXY_FORM)
    setShowAddForm(false)
    setActionError(null)
  }

  const resetEditForm = () => {
    setEditId(null)
    setEditForm(EMPTY_PROXY_FORM)
    setActionError(null)
  }

  const startEditProxy = (proxyId: string) => {
    const proxy = proxies.find((item) => item.id === proxyId)
    if (!proxy) return

    setEditId(proxy.id)
    setEditForm({
      name: proxy.name,
      url: proxy.url,
      username: proxy.username,
      password: proxy.password,
    })
    setShowAddForm(false)
    setActionError(null)
  }

  const handleAddProxy = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setActionError(null)

    const payload: ProxyInput = {
      name: proxyForm.name.trim(),
      url: proxyForm.url.trim(),
      username: proxyForm.username.trim(),
      password: proxyForm.password,
    }

    if (!payload.name || !payload.url) {
      setActionError('名称和 URL 不能为空')
      return
    }

    setAddLoading(true)
    try {
      await addProxy(payload)
      await fetchData()
      resetAddForm()
    } catch (err) {
      setActionError(err instanceof Error ? `添加代理失败: ${err.message}` : '添加代理失败')
    } finally {
      setAddLoading(false)
    }
  }

  const handleEditProxy = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!editId) return

    setActionError(null)

    const payload: ProxyInput = {
      name: editForm.name.trim(),
      url: editForm.url.trim(),
      username: editForm.username.trim(),
      password: editForm.password,
    }

    if (!payload.name || !payload.url) {
      setActionError('名称和 URL 不能为空')
      return
    }

    setEditLoading(true)
    try {
      const current = await getProxies()
      await updateProxies(
        current.map((proxy) =>
          proxy.id === editId ? payload : { name: proxy.name, url: proxy.url, username: proxy.username, password: proxy.password }
        )
      )
      await fetchData()
      resetEditForm()
    } catch (err) {
      setActionError(err instanceof Error ? `编辑代理失败: ${err.message}` : '编辑代理失败')
    } finally {
      setEditLoading(false)
    }
  }

  const handleDeleteProxy = async (row: ProxyRow) => {
    if (!window.confirm(`确定删除代理 ${row.name}？`)) return

    setActionError(null)
    setDeleteLoadingId(row.id)
    try {
      await deleteProxy(row.id)
      await fetchData()
    } catch (err) {
      setActionError(err instanceof Error ? `删除代理失败: ${err.message}` : '删除代理失败')
    } finally {
      setDeleteLoadingId(null)
    }
  }

  if (loading && proxies.length === 0) {
    return (
      <AdminPage title="代理池" description="管理账号访问上游时的代理服务器">
        <SectionCard title="加载中" description="正在获取数据...">
          <div style={{ padding: '40px', textAlign: 'center', color: 'var(--text2)' }}>
            <div style={{ fontSize: '14px' }}>加载中...</div>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  if (error) {
    return (
      <AdminPage
        title="代理池"
        description="管理账号访问上游时的代理服务器"
        actions={
          <button onClick={fetchData} style={btnGhost}>
            重试
          </button>
        }
      >
        <SectionCard title="加载失败" description="无法获取数据">
          <div style={{ padding: '20px', color: 'var(--red)' }}>
            <div style={{ fontSize: '14px', marginBottom: '8px' }}>错误信息：</div>
            <div style={{ fontSize: '13px', fontFamily: 'monospace' }}>{error}</div>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  const rows: ProxyRow[] = proxies.map((p) => ({
    name: p.name,
    url: p.url,
    protocol: extractProtocol(p.url),
    auth: !!p.username,
    id: p.id,
  }))

  const authCount = rows.filter((r) => r.auth).length
  const noAuthCount = rows.length - authCount

  return (
    <AdminPage
      title="代理池"
      description="管理账号访问上游时的代理服务器"
      actions={
        <>
          <button
            onClick={fetchData}
            disabled={loading}
            style={{
              ...btnGhost,
              cursor: loading ? 'not-allowed' : 'pointer',
              opacity: loading ? 0.6 : 1,
            }}
          >
            {loading ? '刷新中...' : '刷新数据'}
          </button>
          <button
            onClick={() => {
              setShowAddForm((prev) => !prev)
              setActionError(null)
            }}
            disabled={addLoading}
            style={{
              ...btnPrimary,
              cursor: addLoading ? 'not-allowed' : 'pointer',
              opacity: addLoading ? 0.6 : 1,
            }}
          >
            {showAddForm ? '收起表单' : '+ 添加代理'}
          </button>
        </>
      }
    >
      <StatGrid columns={3}>
        <StatCard label="代理总数" value={rows.length} tone="blue" />
        <StatCard label="需认证" value={authCount} tone="green" />
        <StatCard label="无认证" value={noAuthCount} tone="yellow" />
      </StatGrid>

      {showAddForm && (
        <SectionCard title="添加代理" description="填写代理服务器地址与可选认证信息">
          <form onSubmit={handleAddProxy}>
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
                gap: '14px',
              }}
            >
              <div>
                <label style={labelStyle} htmlFor="proxy-name">
                  名称 *
                </label>
                <input
                  id="proxy-name"
                  value={proxyForm.name}
                  onChange={(event) => updateFormField('name', event.target.value)}
                  placeholder="如：本地代理1"
                  disabled={addLoading}
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={labelStyle} htmlFor="proxy-url">
                  URL *
                </label>
                <input
                  id="proxy-url"
                  value={proxyForm.url}
                  onChange={(event) => updateFormField('url', event.target.value)}
                  placeholder="http://127.0.0.1:7890"
                  disabled={addLoading}
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={labelStyle} htmlFor="proxy-username">
                  用户名
                </label>
                <input
                  id="proxy-username"
                  value={proxyForm.username}
                  onChange={(event) => updateFormField('username', event.target.value)}
                  placeholder="代理认证用户名（可选）"
                  disabled={addLoading}
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={labelStyle} htmlFor="proxy-password">
                  密码
                </label>
                <input
                  id="proxy-password"
                  value={proxyForm.password}
                  onChange={(event) => updateFormField('password', event.target.value)}
                  placeholder="代理认证密码（可选）"
                  disabled={addLoading}
                  style={inputStyle}
                />
              </div>
            </div>

            <div style={{ marginTop: '10px', fontSize: '12px', color: 'var(--text2)' }}>
              用户名/密码会在运行时自动拼入代理 URL；账号只能从代理池绑定代理。
            </div>

            {actionError && (
              <div
                style={{
                  marginTop: '14px',
                  padding: '10px 12px',
                  border: '1px solid var(--red)',
                  borderRadius: 'var(--radius)',
                  color: 'var(--red)',
                  background: 'var(--surface2)',
                  fontSize: '13px',
                }}
              >
                {actionError}
              </div>
            )}

            <div style={{ display: 'flex', gap: '8px', marginTop: '16px' }}>
              <button
                type="submit"
                disabled={addLoading}
                style={{
                  ...btnPrimary,
                  cursor: addLoading ? 'not-allowed' : 'pointer',
                  opacity: addLoading ? 0.6 : 1,
                }}
              >
                {addLoading ? '添加中...' : '添加代理'}
              </button>
              <button
                type="button"
                onClick={resetAddForm}
                disabled={addLoading}
                style={{
                  ...btnGhost,
                  cursor: addLoading ? 'not-allowed' : 'pointer',
                  opacity: addLoading ? 0.6 : 1,
                }}
              >
                取消
              </button>
            </div>
          </form>
        </SectionCard>
      )}

      {!showAddForm && actionError && (
        <SectionCard title="操作失败" description="请检查后重试">
          <div style={{ color: 'var(--red)', fontSize: '13px' }}>{actionError}</div>
        </SectionCard>
      )}

      {editId && (
        <SectionCard title="编辑代理" description="修改代理服务器地址与认证信息">
          <form onSubmit={handleEditProxy}>
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
                gap: '14px',
              }}
            >
              <div>
                <label style={labelStyle} htmlFor="edit-proxy-name">
                  名称 *
                </label>
                <input
                  id="edit-proxy-name"
                  value={editForm.name}
                  onChange={(event) => updateEditFormField('name', event.target.value)}
                  placeholder="如：本地代理1"
                  disabled={editLoading}
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={labelStyle} htmlFor="edit-proxy-url">
                  URL *
                </label>
                <input
                  id="edit-proxy-url"
                  value={editForm.url}
                  onChange={(event) => updateEditFormField('url', event.target.value)}
                  placeholder="http://127.0.0.1:7890"
                  disabled={editLoading}
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={labelStyle} htmlFor="edit-proxy-username">
                  用户名
                </label>
                <input
                  id="edit-proxy-username"
                  value={editForm.username}
                  onChange={(event) => updateEditFormField('username', event.target.value)}
                  placeholder="代理认证用户名（可选）"
                  disabled={editLoading}
                  style={inputStyle}
                />
              </div>
              <div>
                <label style={labelStyle} htmlFor="edit-proxy-password">
                  密码
                </label>
                <input
                  id="edit-proxy-password"
                  value={editForm.password}
                  onChange={(event) => updateEditFormField('password', event.target.value)}
                  placeholder="代理认证密码（可选）"
                  disabled={editLoading}
                  style={inputStyle}
                />
              </div>
            </div>

            {actionError && (
              <div
                style={{
                  marginTop: '14px',
                  padding: '10px 12px',
                  border: '1px solid var(--red)',
                  borderRadius: 'var(--radius)',
                  color: 'var(--red)',
                  background: 'var(--surface2)',
                  fontSize: '13px',
                }}
              >
                {actionError}
              </div>
            )}

            <div style={{ display: 'flex', gap: '8px', marginTop: '16px' }}>
              <button
                type="submit"
                disabled={editLoading}
                style={{
                  ...btnPrimary,
                  cursor: editLoading ? 'not-allowed' : 'pointer',
                  opacity: editLoading ? 0.6 : 1,
                }}
              >
                {editLoading ? '保存中...' : '保存'}
              </button>
              <button
                type="button"
                onClick={resetEditForm}
                disabled={editLoading}
                style={{
                  ...btnGhost,
                  cursor: editLoading ? 'not-allowed' : 'pointer',
                  opacity: editLoading ? 0.6 : 1,
                }}
              >
                取消
              </button>
            </div>
          </form>
        </SectionCard>
      )}

      <SectionCard
        title="代理列表"
        description="从 config.json 读取的代理配置"
        toolbar={
          <span style={{ fontSize: '12px', color: 'var(--text2)' }}>
            共 {rows.length} 个代理
          </span>
        }
      >
        <SimpleTable<ProxyRow>
          columns={[
            { key: 'name', label: '名称', width: '160px' },
            { key: 'url', label: '端点', width: '320px' },
            { key: 'protocol', label: '协议', width: '80px' },
            {
              key: 'auth',
              label: '认证',
              width: '100px',
              render: (value) => (
                <span style={{ color: value ? 'var(--green)' : 'var(--text2)' }}>
                  {value ? '已配置' : '无认证'}
                </span>
              ),
            },
            { key: 'id', label: 'ID' },
            {
              key: 'actions',
              label: '操作',
              width: '150px',
              render: (_value, row) => {
                const isDeleting = deleteLoadingId === row.id
                const isEditing = editId === row.id
                const busy = isDeleting || addLoading || editLoading
                return (
                  <div style={{ display: 'flex', gap: '6px' }}>
                    <button
                      onClick={() => startEditProxy(row.id)}
                      disabled={busy}
                      style={{
                        ...btnGhost,
                        padding: '5px 12px',
                        fontSize: '12px',
                        cursor: busy ? 'not-allowed' : 'pointer',
                        opacity: busy ? 0.6 : 1,
                      }}
                    >
                      {isEditing ? '编辑中' : '编辑'}
                    </button>
                    <button
                      onClick={() => handleDeleteProxy(row)}
                      disabled={busy}
                      style={{
                        ...btnDanger,
                        cursor: busy ? 'not-allowed' : 'pointer',
                        opacity: busy ? 0.6 : 1,
                      }}
                    >
                      {isDeleting ? '删除中...' : '删除'}
                    </button>
                  </div>
                )
              },
            },
          ]}
          rows={rows}
          emptyText="暂无代理配置"
        />
      </SectionCard>

      <SectionCard title="配置说明" description="代理与账号的关联方式">
        <InfoList
          layout="horizontal"
          items={[
            { label: '代理来源', value: 'config.json → proxies', tone: 'blue' },
            { label: '账号绑定', value: '在账号配置中选择代理池中的代理', tone: 'default' },
            { label: '认证方式', value: '用户名/密码自动拼入代理 URL', tone: 'default' },
            { label: '协议支持', value: 'HTTP / SOCKS5（由 URL scheme 决定）', tone: 'green' },
          ]}
        />
      </SectionCard>
    </AdminPage>
  )
}
