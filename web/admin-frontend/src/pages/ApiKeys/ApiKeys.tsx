import { useState, useEffect, useCallback } from 'react'
import {
  AdminPage,
  SectionCard,
  StatGrid,
  StatCard,
  InfoList,
  SimpleTable,
} from '../shared/AdminPage'
import {
  getApiKeys,
  getApiKeyUsage,
  addApiKey,
  updateApiKey,
  deleteApiKey,
  toggleApiKeyDisabled,
  toggleApiKeysEnabled,
} from '../../api/apiKeys'
import type { ApiKeyConfig, ApiKeyUsageItem, ApiKey } from '../../types/admin'

interface ApiKeyRow extends Record<string, unknown> {
  id: number
  name: string
  keyPreview: string
  disabled: boolean
  rateLimit: string
  whitelist: string
  blacklist: string
  rpm: string
  tpm: string
}

// ── 表单数据 ──────────────────────────────────────────────────────────────

interface KeyFormData {
  name: string
  rateLimitJson: string
  whitelist: string
  blacklist: string
}

const EMPTY_FORM: KeyFormData = {
  name: '',
  rateLimitJson: '',
  whitelist: '',
  blacklist: '',
}

function keyToFormData(key: ApiKey): KeyFormData {
  return {
    name: key.name,
    rateLimitJson:
      Object.keys(key.rate_limit).length > 0
        ? JSON.stringify(key.rate_limit, null, 2)
        : '',
    whitelist: key.provider_whitelist.join(', '),
    blacklist: key.provider_blacklist.join(', '),
  }
}

function formDataToPayload(data: KeyFormData): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    name: data.name.trim(),
  }

  const trimmedJson = data.rateLimitJson.trim()
  if (trimmedJson) {
    payload.rate_limit = JSON.parse(trimmedJson)
  } else {
    payload.rate_limit = {}
  }

  payload.provider_whitelist = data.whitelist
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s.length > 0)

  payload.provider_blacklist = data.blacklist
    .split(',')
    .map((s) => s.trim())
    .filter((s) => s.length > 0)

  return payload
}

// ── 辅助函数 ──────────────────────────────────────────────────────────────

function maskKey(key: string): string {
  if (!key) return '-'
  if (key.length <= 12) return '****'
  return `${key.slice(0, 8)}****${key.slice(-4)}`
}

function formatRateLimit(rateLimit: Record<string, unknown>): string {
  const entries = Object.entries(rateLimit)
  if (entries.length === 0) return '-'
  return entries.map(([k, v]) => `${k}: ${v}`).join(', ')
}

function formatProviderList(list: string[] | undefined): string {
  if (!list || list.length === 0) return '-'
  return list.join(', ')
}

// ── 按钮样式常量 ────────────────────────────────────────────────────────────

const btnBase: React.CSSProperties = {
  padding: '6px 12px',
  fontSize: '12px',
  fontWeight: '600',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  cursor: 'pointer',
  transition: 'all 0.12s',
  whiteSpace: 'nowrap',
}

const btnPrimary: React.CSSProperties = {
  ...btnBase,
  background: 'var(--blue)',
  color: '#fff',
  border: '1px solid var(--blue)',
}

const btnGhost: React.CSSProperties = {
  ...btnBase,
  background: 'var(--bg3)',
  color: 'var(--text)',
}

const btnDanger: React.CSSProperties = {
  ...btnBase,
  background: 'transparent',
  color: 'var(--red)',
  borderColor: 'var(--red)',
}

const btnDangerSolid: React.CSSProperties = {
  ...btnBase,
  background: 'var(--red)',
  color: '#fff',
  border: '1px solid var(--red)',
}

const inputStyle: React.CSSProperties = {
  width: '100%',
  padding: '8px 12px',
  fontSize: '13px',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  background: 'var(--bg2)',
  color: 'var(--text)',
  outline: 'none',
  transition: 'border-color 0.12s',
  boxSizing: 'border-box',
  fontFamily: 'var(--font)',
}

const labelStyle: React.CSSProperties = {
  display: 'block',
  marginBottom: '6px',
  fontSize: '13px',
  fontWeight: '600',
  color: 'var(--text2)',
}

// ── KeyModal 组件 ───────────────────────────────────────────────────────────

function KeyModal({
  open,
  editingKey,
  saving,
  error,
  newKey,
  onSave,
  onClose,
}: {
  open: boolean
  editingKey: ApiKey | null
  saving: boolean
  error: string | null
  newKey: string | null
  onSave: (data: KeyFormData) => void
  onClose: () => void
}) {
  const [formData, setFormData] = useState<KeyFormData>(EMPTY_FORM)
  const [jsonError, setJsonError] = useState<string | null>(null)

  useEffect(() => {
    if (open) {
      setFormData(editingKey ? keyToFormData(editingKey) : EMPTY_FORM)
      setJsonError(null)
    }
  }, [open, editingKey])

  if (!open) return null

  const isEdit = editingKey !== null
  const showSuccess = newKey !== null

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault()
    setJsonError(null)
    try {
      const payload = formDataToPayload(formData)
      onSave({
        ...formData,
        rateLimitJson:
          payload.rate_limit &&
          Object.keys(payload.rate_limit as Record<string, unknown>).length > 0
            ? JSON.stringify(payload.rate_limit, null, 2)
            : formData.rateLimitJson,
      })
    } catch {
      setJsonError('速率限制 JSON 格式无效')
    }
  }

  return (
    <div
      onClick={onClose}
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 1000,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'rgba(0, 0, 0, 0.5)',
        backdropFilter: 'blur(4px)',
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          width: '560px',
          maxWidth: '90vw',
          maxHeight: '85vh',
          overflowY: 'auto',
          background: 'var(--surface)',
          border: '1px solid var(--border)',
          borderRadius: 'var(--radiusL)',
          boxShadow: 'var(--shadow)',
        }}
      >
        {/* Header */}
        <div
          style={{
            padding: '18px 24px',
            borderBottom: '1px solid var(--border)',
            background: 'linear-gradient(135deg, var(--surface2) 0%, var(--surface) 100%)',
          }}
        >
          <h2
            style={{
              margin: 0,
              fontSize: '16px',
              fontWeight: '750',
              color: 'var(--textH)',
            }}
          >
            {showSuccess ? '密钥创建成功' : isEdit ? '编辑密钥' : '新建密钥'}
          </h2>
        </div>

        {/* Body */}
        <div style={{ padding: '24px' }}>
          {showSuccess ? (
            <div>
              <p
                style={{
                  fontSize: '13px',
                  color: 'var(--text2)',
                  margin: '0 0 12px 0',
                }}
              >
                请立即复制并妥善保存以下密钥，此后将无法再次查看完整内容：
              </p>
              <div
                style={{
                  padding: '12px 16px',
                  background: 'var(--bg2)',
                  border: '1px solid var(--border)',
                  borderRadius: 'var(--radius)',
                  fontFamily: 'var(--fontM)',
                  fontSize: '13px',
                  color: 'var(--green)',
                  wordBreak: 'break-all',
                  lineHeight: 1.6,
                }}
              >
                {newKey}
              </div>
              <div style={{ marginTop: '20px', display: 'flex', justifyContent: 'flex-end' }}>
                <button style={btnPrimary} onClick={onClose}>
                  关闭
                </button>
              </div>
            </div>
          ) : (
            <form onSubmit={handleSubmit}>
              <div style={{ marginBottom: '16px' }}>
                <label htmlFor="key-name" style={labelStyle}>
                  名称 <span style={{ color: 'var(--red)' }}>*</span>
                </label>
                <input
                  id="key-name"
                  type="text"
                  required
                  value={formData.name}
                  onChange={(e) =>
                    setFormData({ ...formData, name: e.target.value })
                  }
                  placeholder="例如：生产环境密钥"
                  style={inputStyle}
                  autoFocus
                />
              </div>

              <div style={{ marginBottom: '16px' }}>
                <label htmlFor="key-ratelimit" style={labelStyle}>
                  速率限制 (JSON)
                </label>
                <textarea
                  id="key-ratelimit"
                  value={formData.rateLimitJson}
                  onChange={(e) =>
                    setFormData({ ...formData, rateLimitJson: e.target.value })
                  }
                  placeholder={'{\n  "rpm": 60,\n  "tpm": 100000,\n  "rpd": 10000\n}'}
                  rows={5}
                  style={{
                    ...inputStyle,
                    fontFamily: 'var(--fontM)',
                    fontSize: '12px',
                    resize: 'vertical',
                    lineHeight: 1.5,
                  }}
                />
                <div style={{ fontSize: '11px', color: 'var(--text2)', marginTop: '4px' }}>
                  可选字段：rpm, tpm, rpd, tpw, concurrent 等。留空表示不限制。
                </div>
              </div>

              <div style={{ marginBottom: '16px' }}>
                <label htmlFor="key-whitelist" style={labelStyle}>
                  渠道白名单
                </label>
                <input
                  id="key-whitelist"
                  type="text"
                  value={formData.whitelist}
                  onChange={(e) =>
                    setFormData({ ...formData, whitelist: e.target.value })
                  }
                  placeholder="留空表示允许所有渠道，例如：provider1, provider2"
                  style={inputStyle}
                />
              </div>

              <div style={{ marginBottom: '16px' }}>
                <label htmlFor="key-blacklist" style={labelStyle}>
                  渠道黑名单
                </label>
                <input
                  id="key-blacklist"
                  type="text"
                  value={formData.blacklist}
                  onChange={(e) =>
                    setFormData({ ...formData, blacklist: e.target.value })
                  }
                  placeholder="用逗号分隔，例如：provider3, provider4"
                  style={inputStyle}
                />
              </div>

              {(jsonError || error) && (
                <div
                  style={{
                    marginBottom: '16px',
                    padding: '10px 14px',
                    background: 'rgba(251, 113, 133, 0.1)',
                    border: '1px solid var(--red)',
                    borderRadius: 'var(--radius)',
                    fontSize: '13px',
                    color: 'var(--red)',
                  }}
                >
                  {jsonError || error}
                </div>
              )}

              <div
                style={{
                  display: 'flex',
                  justifyContent: 'flex-end',
                  gap: '10px',
                  marginTop: '8px',
                }}
              >
                <button
                  type="button"
                  style={btnGhost}
                  onClick={onClose}
                  disabled={saving}
                >
                  取消
                </button>
                <button type="submit" style={btnPrimary} disabled={saving}>
                  {saving ? '保存中...' : isEdit ? '保存修改' : '创建密钥'}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  )
}

// ── 主组件 ──────────────────────────────────────────────────────────────────

export function ApiKeys() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [config, setConfig] = useState<ApiKeyConfig | null>(null)
  const [usage, setUsage] = useState<ApiKeyUsageItem[]>([])

  // Modal state
  const [modalOpen, setModalOpen] = useState(false)
  const [editingKey, setEditingKey] = useState<ApiKey | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)
  const [newKey, setNewKey] = useState<string | null>(null)

  // Action state
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null)
  const [deletingId, setDeletingId] = useState<number | null>(null)
  const [togglingId, setTogglingId] = useState<number | null>(null)
  const [togglingGlobal, setTogglingGlobal] = useState(false)
  const [globalToggleError, setGlobalToggleError] = useState<string | null>(null)

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [configData, usageData] = await Promise.all([
        getApiKeys(),
        getApiKeyUsage(),
      ])
      setConfig(configData)
      setUsage(usageData)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchData()
  }, [fetchData])

  // ── CRUD handlers ────────────────────────────────────────────────────────

  const handleCreate = () => {
    setEditingKey(null)
    setModalError(null)
    setNewKey(null)
    setModalOpen(true)
  }

  const handleEdit = (key: ApiKey) => {
    setEditingKey(key)
    setModalError(null)
    setNewKey(null)
    setModalOpen(true)
  }

  const handleSave = async (data: KeyFormData) => {
    setSaving(true)
    setModalError(null)
    try {
      const payload = formDataToPayload(data)
      if (editingKey) {
        await updateApiKey(editingKey.id, payload)
        setModalOpen(false)
      } else {
        const result = await addApiKey(payload)
        setNewKey(result.key.key)
      }
      await fetchData()
    } catch (err) {
      setModalError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (id: number) => {
    setDeletingId(id)
    try {
      await deleteApiKey(id)
      setConfirmDeleteId(null)
      await fetchData()
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败')
    } finally {
      setDeletingId(null)
    }
  }

  const handleToggle = async (key: ApiKey) => {
    setTogglingId(key.id)
    try {
      await toggleApiKeyDisabled(key.id, !key.disabled)
      await fetchData()
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换状态失败')
    } finally {
      setTogglingId(null)
    }
  }

  const handleToggleGlobal = async () => {
    if (!config) return
    setTogglingGlobal(true)
    setGlobalToggleError(null)
    try {
      await toggleApiKeysEnabled(!config.enabled)
      await fetchData()
    } catch (err) {
      setGlobalToggleError(err instanceof Error ? err.message : '切换总开关失败')
    } finally {
      setTogglingGlobal(false)
    }
  }

  // ── 渲染 ──────────────────────────────────────────────────────────────────

  if (loading && !config) {
    return (
      <AdminPage title="API Keys" description="管理 OpenAI 兼容接口的访问密钥">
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
        title="API Keys"
        description="管理 OpenAI 兼容接口的访问密钥"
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

  const keys = config?.keys ?? []
  const totalKeys = keys.length
  const enabledKeys = keys.filter((k) => !k.disabled).length
  const disabledKeys = keys.filter((k) => k.disabled).length

  const usageMap = new Map<number, ApiKeyUsageItem>()
  usage.forEach((u) => usageMap.set(u.id, u))

  const rows: ApiKeyRow[] = keys.map((key) => {
    const u = usageMap.get(key.id)
    return {
      id: key.id,
      name: key.name,
      keyPreview: maskKey(key.key),
      disabled: key.disabled,
      rateLimit: formatRateLimit(key.rate_limit),
      whitelist: formatProviderList(key.provider_whitelist),
      blacklist: formatProviderList(key.provider_blacklist),
      rpm: u?.usage?.rpm != null ? String(u.usage.rpm) : '-',
      tpm: u?.usage?.tpm != null ? String(u.usage.tpm) : '-',
    }
  })

  // 获取原始 key 对象用于编辑和切换
  const keyById = new Map<number, ApiKey>(keys.map((k) => [k.id, k]))

  return (
    <AdminPage
      title="API Keys"
      description="管理 OpenAI 兼容接口的访问密钥"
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
          <button onClick={handleCreate} style={btnPrimary}>
            + 新建密钥
          </button>
        </>
      }
    >
      <StatGrid columns={3}>
        <StatCard label="密钥总数" value={totalKeys} tone="blue" />
        <StatCard label="已启用" value={enabledKeys} tone="green" />
        <StatCard
          label="已停用"
          value={disabledKeys}
          tone={disabledKeys > 0 ? 'yellow' : 'default'}
        />
      </StatGrid>

      <SectionCard
        title="API Key 认证总开关"
        description={
          config?.enabled
            ? '当前所有兼容接口请求都需要有效 API Key'
            : '当前未强制校验 API Key'
        }
        toolbar={
          <span
            style={{
              fontSize: '12px',
              fontWeight: 600,
              color: config?.enabled ? 'var(--green)' : 'var(--text2)',
            }}
          >
            {config?.enabled ? '已启用' : '未启用'}
          </span>
        }
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: '16px',
            flexWrap: 'wrap',
          }}
        >
          <label
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: '10px',
              cursor: togglingGlobal ? 'not-allowed' : 'pointer',
              color: 'var(--text)',
              fontSize: '14px',
              fontWeight: 600,
              opacity: togglingGlobal ? 0.7 : 1,
            }}
          >
            <input
              type="checkbox"
              checked={Boolean(config?.enabled)}
              disabled={togglingGlobal}
              onChange={handleToggleGlobal}
              style={{ width: '16px', height: '16px', cursor: togglingGlobal ? 'not-allowed' : 'pointer' }}
            />
            API Key 认证总开关
          </label>
          <button
            onClick={handleToggleGlobal}
            disabled={togglingGlobal}
            style={{
              ...btnGhost,
              color: config?.enabled ? 'var(--yellow)' : 'var(--green)',
              borderColor: config?.enabled ? 'var(--yellow)' : 'var(--green)',
              cursor: togglingGlobal ? 'not-allowed' : 'pointer',
              opacity: togglingGlobal ? 0.6 : 1,
            }}
          >
            {togglingGlobal ? '切换中...' : config?.enabled ? '关闭认证' : '启用认证'}
          </button>
        </div>
        {globalToggleError && (
          <div
            style={{
              marginTop: '12px',
              padding: '10px 14px',
              background: 'rgba(251, 113, 133, 0.1)',
              border: '1px solid var(--red)',
              borderRadius: 'var(--radius)',
              fontSize: '13px',
              color: 'var(--red)',
            }}
          >
            {globalToggleError}
          </div>
        )}
      </SectionCard>

      <SectionCard
        title="密钥列表"
        description={
          config?.enabled ? 'API Key 认证已启用' : 'API Key 认证未启用'
        }
        toolbar={
          <span style={{ fontSize: '12px', color: 'var(--text2)' }}>
            共 {totalKeys} 个密钥
          </span>
        }
      >
        <SimpleTable<ApiKeyRow>
          columns={[
            { key: 'name', label: '名称', width: '140px' },
            { key: 'keyPreview', label: 'Key 预览', width: '160px' },
            {
              key: 'disabled',
              label: '状态',
              width: '70px',
              render: (value) => {
                const disabled = value as boolean
                return (
                  <span
                    style={{
                      color: disabled ? 'var(--text2)' : 'var(--green)',
                    }}
                  >
                    {disabled ? '停用' : '启用'}
                  </span>
                )
              },
            },
            { key: 'rateLimit', label: '速率限制', width: '180px' },
            { key: 'whitelist', label: '渠道白名单', width: '140px' },
            { key: 'blacklist', label: '渠道黑名单', width: '140px' },
            { key: 'rpm', label: 'RPM', width: '70px' },
            { key: 'tpm', label: 'TPM', width: '70px' },
            {
              key: 'actions',
              label: '操作',
              width: '180px',
              render: (_value, row) => {
                const keyObj = keyById.get(row.id)
                const isDeleting = deletingId === row.id
                const isToggling = togglingId === row.id
                const isConfirming = confirmDeleteId === row.id

                return (
                  <div style={{ display: 'flex', gap: '6px', alignItems: 'center' }}>
                    {/* Toggle */}
                    <button
                      onClick={() => keyObj && handleToggle(keyObj)}
                      disabled={isToggling}
                      style={{
                        ...btnGhost,
                        padding: '4px 10px',
                        fontSize: '11px',
                        color: row.disabled ? 'var(--green)' : 'var(--yellow)',
                        borderColor: row.disabled ? 'var(--green)' : 'var(--yellow)',
                        cursor: isToggling ? 'not-allowed' : 'pointer',
                        opacity: isToggling ? 0.6 : 1,
                      }}
                    >
                      {isToggling ? '...' : row.disabled ? '启用' : '停用'}
                    </button>

                    {/* Edit */}
                    <button
                      onClick={() => keyObj && handleEdit(keyObj)}
                      style={{
                        ...btnGhost,
                        padding: '4px 10px',
                        fontSize: '11px',
                        color: 'var(--blue)',
                        borderColor: 'var(--blue)',
                      }}
                    >
                      编辑
                    </button>

                    {/* Delete / Confirm */}
                    {isConfirming ? (
                      <>
                        <button
                          onClick={() => handleDelete(row.id)}
                          disabled={isDeleting}
                          style={{
                            ...btnDangerSolid,
                            padding: '4px 10px',
                            fontSize: '11px',
                            cursor: isDeleting ? 'not-allowed' : 'pointer',
                            opacity: isDeleting ? 0.6 : 1,
                          }}
                        >
                          {isDeleting ? '删除中' : '确认删除'}
                        </button>
                        <button
                          onClick={() => setConfirmDeleteId(null)}
                          disabled={isDeleting}
                          style={{
                            ...btnGhost,
                            padding: '4px 10px',
                            fontSize: '11px',
                          }}
                        >
                          取消
                        </button>
                      </>
                    ) : (
                      <button
                        onClick={() => setConfirmDeleteId(row.id)}
                        style={{
                          ...btnDanger,
                          padding: '4px 10px',
                          fontSize: '11px',
                        }}
                      >
                        删除
                      </button>
                    )}
                  </div>
                )
              },
            },
          ]}
          rows={rows}
          emptyText="暂无 API Key"
        />
      </SectionCard>

      <SectionCard title="安全策略" description="密钥生命周期和访问控制">
        <InfoList
          items={[
            {
              label: 'Key 认证',
              value: config?.enabled ? '已启用' : '未启用',
              tone: config?.enabled ? 'green' : 'muted',
            },
            {
              label: '默认权限',
              value: '仅允许调用 chat 与 models 接口',
              tone: 'default',
            },
            { label: '轮换建议', value: '生产 Key 每 30 天轮换一次', tone: 'yellow' },
            { label: '泄露处理', value: '停用后立即拒绝新请求', tone: 'green' },
            {
              label: '审计记录',
              value: '记录来源、模型、Token 用量与响应状态',
              tone: 'blue',
            },
          ]}
        />
      </SectionCard>

      <KeyModal
        open={modalOpen}
        editingKey={editingKey}
        saving={saving}
        error={modalError}
        newKey={newKey}
        onSave={handleSave}
        onClose={() => setModalOpen(false)}
      />
    </AdminPage>
  )
}
