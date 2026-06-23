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

/* ---------- Modal ---------- */

function Modal({
  open,
  title,
  onClose,
  children,
  maxWidth = 520,
}: {
  open: boolean
  title: string
  onClose: () => void
  children: React.ReactNode
  maxWidth?: number
}) {
  if (!open) return null
  return (
    <div
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 1000,
        background: 'rgba(0,0,0,0.45)',
        backdropFilter: 'blur(4px)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: '24px',
      }}
      onClick={onClose}
    >
      <div
        style={{
          background: 'var(--bg1)',
          borderRadius: 'var(--radiusL)',
          boxShadow: 'var(--shadow)',
          width: '100%',
          maxWidth,
          maxHeight: '85vh',
          overflowY: 'auto',
          display: 'flex',
          flexDirection: 'column',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            padding: '16px 20px',
            borderBottom: '1px solid var(--border)',
            position: 'sticky',
            top: 0,
            background: 'var(--bg1)',
            zIndex: 1,
          }}
        >
          <span style={{ fontSize: '15px', fontWeight: '700', color: 'var(--text)' }}>{title}</span>
          <button
            onClick={onClose}
            style={{
              background: 'none',
              border: 'none',
              fontSize: '18px',
              cursor: 'pointer',
              color: 'var(--text2)',
              padding: '4px 8px',
              lineHeight: 1,
            }}
          >
            ✕
          </button>
        </div>
        <div style={{ padding: '20px', flex: 1 }}>{children}</div>
      </div>
    </div>
  )
}

/* ---------- Helpers ---------- */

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

/* ---------- Component ---------- */

export function ProxyPool() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [deleteLoadingId, setDeleteLoadingId] = useState<string | null>(null)

  // Modal state
  const [modalMode, setModalMode] = useState<'add' | 'edit' | null>(null)
  const [editingProxy, setEditingProxy] = useState<ProxyEntry | null>(null)
  const [formData, setFormData] = useState<ProxyInput>(EMPTY_PROXY_FORM)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)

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
    setFormData((prev) => ({ ...prev, [field]: value }))
  }

  const openAddModal = () => {
    setModalMode('add')
    setEditingProxy(null)
    setFormData(EMPTY_PROXY_FORM)
    setModalError(null)
  }

  const openEditModal = (proxyId: string) => {
    const proxy = proxies.find((item) => item.id === proxyId)
    if (!proxy) return
    setModalMode('edit')
    setEditingProxy(proxy)
    setFormData({
      name: proxy.name,
      url: proxy.url,
      username: proxy.username,
      password: proxy.password,
    })
    setModalError(null)
  }

  const closeModal = () => {
    setModalMode(null)
    setEditingProxy(null)
    setFormData(EMPTY_PROXY_FORM)
    setModalError(null)
    setSaving(false)
  }

  const handleSave = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setModalError(null)

    const payload: ProxyInput = {
      name: formData.name.trim(),
      url: formData.url.trim(),
      username: formData.username.trim(),
      password: formData.password,
    }

    if (!payload.name || !payload.url) {
      setModalError('名称和 URL 不能为空')
      return
    }

    setSaving(true)
    try {
      if (modalMode === 'add') {
        await addProxy(payload)
      } else if (modalMode === 'edit' && editingProxy) {
        const current = await getProxies()
        await updateProxies(
          current.map((proxy) =>
            proxy.id === editingProxy.id
              ? payload
              : { name: proxy.name, url: proxy.url, username: proxy.username, password: proxy.password }
          )
        )
      }
      await fetchData()
      closeModal()
    } catch (err) {
      const action = modalMode === 'add' ? '添加' : '编辑'
      setModalError(err instanceof Error ? `${action}代理失败: ${err.message}` : `${action}代理失败`)
    } finally {
      setSaving(false)
    }
  }

  const handleDeleteProxy = async (row: ProxyRow) => {
    if (!window.confirm(`确定删除代理 ${row.name}？`)) return

    setDeleteLoadingId(row.id)
    try {
      await deleteProxy(row.id)
      await fetchData()
    } catch (err) {
      alert(err instanceof Error ? `删除代理失败: ${err.message}` : '删除代理失败')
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
          <button onClick={openAddModal} style={btnPrimary}>
            + 添加代理
          </button>
        </>
      }
    >
      <StatGrid columns={3}>
        <StatCard label="代理总数" value={rows.length} tone="blue" />
        <StatCard label="需认证" value={authCount} tone="green" />
        <StatCard label="无认证" value={noAuthCount} tone="yellow" />
      </StatGrid>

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
                const busy = isDeleting || saving
                return (
                  <div style={{ display: 'flex', gap: '6px' }}>
                    <button
                      onClick={() => openEditModal(row.id)}
                      disabled={busy}
                      style={{
                        ...btnGhost,
                        padding: '5px 12px',
                        fontSize: '12px',
                        cursor: busy ? 'not-allowed' : 'pointer',
                        opacity: busy ? 0.6 : 1,
                      }}
                    >
                      编辑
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

      {/* Add / Edit Modal */}
      <Modal
        open={modalMode !== null}
        title={modalMode === 'add' ? '添加代理' : '编辑代理'}
        onClose={closeModal}
      >
        <form onSubmit={handleSave}>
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
                value={formData.name}
                onChange={(event) => updateFormField('name', event.target.value)}
                placeholder="如：本地代理1"
                disabled={saving}
                style={inputStyle}
              />
            </div>
            <div>
              <label style={labelStyle} htmlFor="proxy-url">
                URL *
              </label>
              <input
                id="proxy-url"
                value={formData.url}
                onChange={(event) => updateFormField('url', event.target.value)}
                placeholder="http://127.0.0.1:7890"
                disabled={saving}
                style={inputStyle}
              />
            </div>
            <div>
              <label style={labelStyle} htmlFor="proxy-username">
                用户名
              </label>
              <input
                id="proxy-username"
                value={formData.username}
                onChange={(event) => updateFormField('username', event.target.value)}
                placeholder="代理认证用户名（可选）"
                disabled={saving}
                style={inputStyle}
              />
            </div>
            <div>
              <label style={labelStyle} htmlFor="proxy-password">
                密码
              </label>
              <input
                id="proxy-password"
                value={formData.password}
                onChange={(event) => updateFormField('password', event.target.value)}
                placeholder="代理认证密码（可选）"
                disabled={saving}
                style={inputStyle}
              />
            </div>
          </div>

          {modalMode === 'add' && (
            <div style={{ marginTop: '10px', fontSize: '12px', color: 'var(--text2)' }}>
              用户名/密码会在运行时自动拼入代理 URL；账号只能从代理池绑定代理。
            </div>
          )}

          {modalError && (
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
              {modalError}
            </div>
          )}

          <div style={{ display: 'flex', gap: '8px', marginTop: '16px' }}>
            <button
              type="submit"
              disabled={saving}
              style={{
                ...btnPrimary,
                cursor: saving ? 'not-allowed' : 'pointer',
                opacity: saving ? 0.6 : 1,
              }}
            >
              {saving ? (modalMode === 'add' ? '添加中...' : '保存中...') : modalMode === 'add' ? '添加代理' : '保存'}
            </button>
            <button
              type="button"
              onClick={closeModal}
              disabled={saving}
              style={{
                ...btnGhost,
                cursor: saving ? 'not-allowed' : 'pointer',
                opacity: saving ? 0.6 : 1,
              }}
            >
              取消
            </button>
          </div>
        </form>
      </Modal>
    </AdminPage>
  )
}
