import { useState, useEffect, useCallback } from 'react'
import { AdminPage, SectionCard, InfoList } from '../shared/AdminPage'
import { getMainConfig, updateMainConfig } from '../../api/dashboard'
import type { MainConfig as MainConfigType } from '../../types/admin'

// ── 表单字段路径与标签 ──────────────────────────────────────────────────────
type FieldPath =
  | 'admin.session_duration_hours'
  | 'system.debug'
  | 'model_refresh.interval_minutes'
  | 'message_delete.enabled'
  | 'message_delete.interval_minutes'
  | 'log_retention.max_entries'
  | 'data_retention.log_days'
  | 'retry.max_retries'
  | 'stream.incomplete_error_enabled'
  | 'rate_limit.status_codes'
  | 'rate_limit.cooldown_seconds'
  | 'rate_limit.exception_cooldown_seconds'
  | 'retry.non_retryable_parameter_errors.status_codes'
  | 'retry.non_retryable_parameter_errors.types'
  | 'retry.non_retryable_parameter_errors.codes'
  | 'retry.non_retryable_parameter_errors.params'
  | 'retry.non_retryable_parameter_errors.markers'

type FieldType = 'text' | 'number' | 'toggle' | 'numberArray' | 'textArray'

interface FieldDef {
  path: FieldPath
  label: string
  type: FieldType
  defaultValue: unknown
  suffix?: string
}

interface FieldSection {
  title: string
  description: string
  fields: FieldDef[]
}

const FIELD_SECTIONS: FieldSection[] = [
  {
    title: '基础配置',
    description: '管理后台会话与系统调试开关',
    fields: [
      {
        path: 'admin.session_duration_hours',
        label: '会话时长',
        type: 'number',
        defaultValue: 24,
        suffix: '小时',
      },
      { path: 'system.debug', label: '调试模式', type: 'toggle', defaultValue: false },
    ],
  },
  {
    title: '定时任务',
    description: '模型刷新、消息清理与日志保留策略',
    fields: [
      {
        path: 'model_refresh.interval_minutes',
        label: '模型刷新间隔',
        type: 'number',
        defaultValue: 60,
        suffix: '分钟',
      },
      { path: 'message_delete.enabled', label: '消息删除', type: 'toggle', defaultValue: false },
      {
        path: 'message_delete.interval_minutes',
        label: '消息删除间隔',
        type: 'number',
        defaultValue: 30,
        suffix: '分钟',
      },
      {
        path: 'log_retention.max_entries',
        label: '日志保留条数',
        type: 'number',
        defaultValue: 10000,
        suffix: '条',
      },
      {
        path: 'data_retention.log_days',
        label: '数据保留天数',
        type: 'number',
        defaultValue: 30,
        suffix: '天',
      },
    ],
  },
  {
    title: '全局重试',
    description: '全局请求失败后的重试次数',
    fields: [
      {
        path: 'retry.max_retries',
        label: '失败重试次数',
        type: 'number',
        defaultValue: 3,
        suffix: '次',
      },
    ],
  },
  {
    title: '流式响应完整性',
    description: '流式响应不完整时是否返回错误',
    fields: [
      {
        path: 'stream.incomplete_error_enabled',
        label: '不完整响应错误',
        type: 'toggle',
        defaultValue: false,
      },
    ],
  },
  {
    title: '全局限频',
    description: '上游限频状态码与全局冷却时间',
    fields: [
      {
        path: 'rate_limit.status_codes',
        label: '触发状态码',
        type: 'numberArray',
        defaultValue: [429],
      },
      {
        path: 'rate_limit.cooldown_seconds',
        label: '冷却时间',
        type: 'number',
        defaultValue: 60,
        suffix: '秒',
      },
      {
        path: 'rate_limit.exception_cooldown_seconds',
        label: '异常冷却',
        type: 'number',
        defaultValue: 300,
        suffix: '秒',
      },
    ],
  },
  {
    title: '不可重试上游错误',
    description: '参数类错误命中这些特征时不再重试',
    fields: [
      {
        path: 'retry.non_retryable_parameter_errors.status_codes',
        label: '状态码',
        type: 'numberArray',
        defaultValue: [],
      },
      {
        path: 'retry.non_retryable_parameter_errors.types',
        label: '错误类型',
        type: 'textArray',
        defaultValue: [],
      },
      {
        path: 'retry.non_retryable_parameter_errors.codes',
        label: '错误代码',
        type: 'textArray',
        defaultValue: [],
      },
      {
        path: 'retry.non_retryable_parameter_errors.params',
        label: '参数名',
        type: 'textArray',
        defaultValue: [],
      },
      {
        path: 'retry.non_retryable_parameter_errors.markers',
        label: '错误标记',
        type: 'textArray',
        defaultValue: [],
      },
    ],
  },
]

const EDITABLE_FIELDS = FIELD_SECTIONS.flatMap((section) => section.fields)

// ── 深拷贝 helper ───────────────────────────────────────────────────────────
function deepClone<T>(obj: T): T {
  return JSON.parse(JSON.stringify(obj))
}

// ── 按 dotted path 读取嵌套值 ──────────────────────────────────────────────
function getByPath(obj: Record<string, unknown>, path: string): unknown {
  const parts = path.split('.')
  let cur: unknown = obj
  for (const p of parts) {
    if (cur == null || typeof cur !== 'object') return undefined
    cur = (cur as Record<string, unknown>)[p]
  }
  return cur
}

// ── 按 dotted path 写入嵌套值（不可变） ────────────────────────────────────
function setByPath(
  obj: Record<string, unknown>,
  path: string,
  value: unknown,
): Record<string, unknown> {
  const parts = path.split('.')
  const root = deepClone(obj)
  let cur: Record<string, unknown> = root
  for (let i = 0; i < parts.length - 1; i++) {
    const p = parts[i]
    if (cur[p] == null || typeof cur[p] !== 'object') {
      cur[p] = {}
    }
    cur = cur[p] as Record<string, unknown>
  }
  cur[parts[parts.length - 1]] = value
  return root
}

function createDraftConfig(data: MainConfigType): Record<string, unknown> {
  let draft = deepClone(data) as Record<string, unknown>
  for (const field of EDITABLE_FIELDS) {
    if (getByPath(draft, field.path) === undefined) {
      draft = setByPath(draft, field.path, deepClone(field.defaultValue))
    }
  }
  return draft
}

function arrayToText(value: unknown): string {
  return Array.isArray(value) ? value.join(', ') : ''
}

function parseNumberArray(value: string): number[] {
  return value
    .split(',')
    .map((item) => Number(item.trim()))
    .filter((item) => Number.isFinite(item))
}

function parseTextArray(value: string): string[] {
  return value
    .split(',')
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
}

function formatReadOnlyValue(field: FieldDef, value: unknown): string {
  if (field.type === 'toggle') {
    return value ? '启用' : '禁用'
  }
  if (field.type === 'numberArray' || field.type === 'textArray') {
    const text = arrayToText(value)
    return text.length > 0 ? text : '无'
  }
  const text = String(value ?? field.defaultValue)
  return field.suffix ? `${text} ${field.suffix}` : text
}

function getReadOnlyTone(field: FieldDef, value: unknown): 'default' | 'muted' | 'blue' | 'green' | 'yellow' | 'red' {
  if (field.type === 'toggle') return value ? 'green' : 'muted'
  if (field.type === 'numberArray' || field.type === 'textArray') {
    return Array.isArray(value) && value.length > 0 ? 'default' : 'muted'
  }
  return 'default'
}

// ── 内联表单输入样式 ────────────────────────────────────────────────────────
const inputStyle: React.CSSProperties = {
  width: '100%',
  padding: '8px 12px',
  fontSize: '14px',
  fontWeight: '500',
  color: 'var(--text)',
  background: 'var(--bg2)',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  outline: 'none',
  transition: 'border-color 0.12s',
}

const labelStyle: React.CSSProperties = {
  fontSize: '12px',
  fontWeight: '700',
  color: 'var(--text2)',
  textTransform: 'uppercase',
  letterSpacing: '0.4px',
  marginBottom: '6px',
  display: 'block',
}

const toggleContainerStyle: React.CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  gap: '10px',
}

const toggleStyle = (active: boolean): React.CSSProperties => ({
  position: 'relative',
  width: '42px',
  height: '24px',
  borderRadius: '999px',
  border: '1px solid var(--border)',
  background: active ? 'var(--green)' : 'var(--bg3)',
  cursor: 'pointer',
  transition: 'background 0.15s',
  flexShrink: 0,
})

const toggleKnobStyle: React.CSSProperties = {
  position: 'absolute',
  top: '2px',
  left: '2px',
  width: '18px',
  height: '18px',
  borderRadius: '50%',
  background: 'var(--textH)',
  transition: 'transform 0.15s',
}

// ── 表单行布局 ──────────────────────────────────────────────────────────────
const formGridStyle: React.CSSProperties = {
  display: 'grid',
  gridTemplateColumns: '1fr 1fr',
  gap: '16px',
}

const formFieldStyle: React.CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  padding: '12px',
  background: 'var(--surface2)',
  borderRadius: 'var(--radius)',
  border: '1px solid var(--border)',
}

// ── 按钮 ────────────────────────────────────────────────────────────────────
const btnBase: React.CSSProperties = {
  padding: '8px 16px',
  fontSize: '13px',
  fontWeight: '600',
  border: '1px solid var(--border)',
  borderRadius: 'var(--radius)',
  cursor: 'pointer',
  transition: 'all 0.12s',
}

const btnPrimary: React.CSSProperties = {
  ...btnBase,
  background: 'var(--blue)',
  color: 'var(--bg)',
  border: '1px solid var(--blue)',
}

const btnSecondary: React.CSSProperties = {
  ...btnBase,
  background: 'var(--bg3)',
  color: 'var(--text)',
}

// ── Toast ───────────────────────────────────────────────────────────────────
const toastStyle: React.CSSProperties = {
  position: 'fixed',
  bottom: '24px',
  right: '24px',
  padding: '12px 20px',
  fontSize: '14px',
  fontWeight: '600',
  color: 'var(--bg)',
  background: 'var(--green)',
  borderRadius: 'var(--radius)',
  boxShadow: 'var(--shadow)',
  zIndex: 9999,
  animation: 'fadeIn 0.2s ease',
}

// ============================================================================
// MainConfig 组件
// ============================================================================

export function MainConfig() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [config, setConfig] = useState<MainConfigType | null>(null)
  const [formData, setFormData] = useState<Record<string, unknown> | null>(null)
  const [editing, setEditing] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  const fetchConfig = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getMainConfig()
      setConfig(data)
      setFormData(createDraftConfig(data))
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载配置失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void fetchConfig()
  }, [fetchConfig])

  // Toast 自动消失
  useEffect(() => {
    if (toast) {
      const timer = setTimeout(() => setToast(null), 3000)
      return () => clearTimeout(timer)
    }
  }, [toast])

  const handleEnterEdit = () => {
    if (config) {
      setFormData(createDraftConfig(config))
      setSaveError(null)
      setEditing(true)
    }
  }

  const handleCancel = () => {
    setFormData(config ? createDraftConfig(config) : null)
    setSaveError(null)
    setEditing(false)
  }

  const handleFieldChange = (path: FieldPath, value: unknown) => {
    if (!formData) return
    setFormData(setByPath(formData, path, value))
  }

  const handleSave = async () => {
    if (!formData) return
    setSaving(true)
    setSaveError(null)
    try {
      await updateMainConfig(formData)
      // 保存成功后用返回数据更新本地状态
      const fresh = await getMainConfig()
      setConfig(fresh)
      setFormData(createDraftConfig(fresh))
      setEditing(false)
      setToast('配置保存成功')
    } catch (err) {
      const msg =
        err instanceof Error
          ? err.message
          : typeof err === 'object' && err !== null && 'response' in err
            ? // axios error
              `保存失败: ${
                (err as { response?: { data?: { detail?: string } } }).response?.data
                  ?.detail ?? '服务器错误'
              }`
            : '保存配置失败'
      setSaveError(msg)
    } finally {
      setSaving(false)
    }
  }

  // ── 加载中 ─────────────────────────────────────────────────────────────
  if (loading && !config) {
    return (
      <AdminPage title="全局配置" description="集中查看与编辑服务运行所需的核心参数">
        <SectionCard title="加载中" description="正在获取配置数据...">
          <div style={{ padding: '40px', textAlign: 'center', color: 'var(--text2)' }}>
            <div style={{ fontSize: '14px' }}>加载中...</div>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  // ── 加载失败 ───────────────────────────────────────────────────────────
  if (error) {
    return (
      <AdminPage
        title="全局配置"
        description="集中查看与编辑服务运行所需的核心参数"
        actions={
          <button onClick={() => void fetchConfig()} style={btnSecondary}>
            重试
          </button>
        }
      >
        <SectionCard title="加载失败" description="无法获取配置数据">
          <div style={{ padding: '20px', color: 'var(--red)' }}>
            <div style={{ fontSize: '14px', marginBottom: '8px' }}>错误信息：</div>
            <div style={{ fontSize: '13px', fontFamily: 'var(--fontM)' }}>{error}</div>
          </div>
        </SectionCard>
      </AdminPage>
    )
  }

  // ── 渲染表单输入控件 ──────────────────────────────────────────────────
  const renderField = (field: FieldDef) => {
    const value = formData ? getByPath(formData, field.path) : field.defaultValue

    if (field.type === 'toggle') {
      const active = Boolean(value)
      return (
        <div style={formFieldStyle}>
          <span style={labelStyle}>{field.label}</span>
          <div style={toggleContainerStyle}>
            <div
              style={toggleStyle(active)}
              onClick={() => handleFieldChange(field.path, !active)}
              role="switch"
              aria-checked={active}
            >
              <div
                style={{
                  ...toggleKnobStyle,
                  transform: active ? 'translateX(18px)' : 'translateX(0)',
                }}
              />
            </div>
            <span style={{ fontSize: '14px', color: 'var(--text)', fontWeight: '600' }}>
              {active ? '启用' : '未启用'}
            </span>
          </div>
        </div>
      )
    }

    if (field.type === 'numberArray' || field.type === 'textArray') {
      return (
        <div style={formFieldStyle}>
          <span style={labelStyle}>{field.label}</span>
          <input
            type="text"
            value={arrayToText(value)}
            onChange={(e) =>
              handleFieldChange(
                field.path,
                field.type === 'numberArray'
                  ? parseNumberArray(e.target.value)
                  : parseTextArray(e.target.value),
              )
            }
            placeholder="使用英文逗号分隔"
            style={inputStyle}
          />
        </div>
      )
    }

    return (
      <div style={formFieldStyle}>
        <span style={labelStyle}>{field.label}</span>
        <input
          type={field.type}
          value={field.type === 'number' ? Number(value ?? field.defaultValue) : String(value ?? '')}
          onChange={(e) =>
            handleFieldChange(
              field.path,
              field.type === 'number' ? Number(e.target.value) : e.target.value,
            )
          }
          style={inputStyle}
        />
      </div>
    )
  }

  const renderSection = (section: FieldSection) => {
    const draft = formData ?? (config ? createDraftConfig(config) : null)

    return (
      <SectionCard
        key={section.title}
        title={section.title}
        description={section.description}
        toolbar={
          editing ? (
            <span style={{ fontSize: '12px', color: 'var(--blue)', fontWeight: '700' }}>
              编辑模式
            </span>
          ) : undefined
        }
      >
        {editing ? (
          <div style={formGridStyle}>
            {section.fields.map((field) => (
              <div key={field.path}>{renderField(field)}</div>
            ))}
          </div>
        ) : (
          <InfoList
            layout={section.fields.length > 3 ? undefined : 'horizontal'}
            items={section.fields.map((field) => {
              const value = draft ? getByPath(draft, field.path) : field.defaultValue
              return {
                label: field.label,
                value: formatReadOnlyValue(field, value),
                tone: getReadOnlyTone(field, value),
              }
            })}
          />
        )}
      </SectionCard>
    )
  }

  return (
    <>
      <AdminPage
        title="全局配置"
        description="集中查看与编辑服务运行所需的核心参数"
        actions={
          editing ? (
            <div style={{ display: 'flex', gap: '8px' }}>
              <button
                onClick={handleSave}
                disabled={saving}
                style={{
                  ...btnPrimary,
                  cursor: saving ? 'not-allowed' : 'pointer',
                  opacity: saving ? 0.6 : 1,
                }}
              >
                {saving ? '保存中...' : '保存配置'}
              </button>
              <button
                onClick={handleCancel}
                disabled={saving}
                style={{
                  ...btnSecondary,
                  cursor: saving ? 'not-allowed' : 'pointer',
                  opacity: saving ? 0.6 : 1,
                }}
              >
                取消
              </button>
            </div>
          ) : (
            <div style={{ display: 'flex', gap: '8px' }}>
              <button onClick={handleEnterEdit} style={btnPrimary}>
                编辑配置
              </button>
              <button
                onClick={() => void fetchConfig()}
                disabled={loading}
                style={{
                  ...btnSecondary,
                  cursor: loading ? 'not-allowed' : 'pointer',
                  opacity: loading ? 0.6 : 1,
                }}
              >
                {loading ? '刷新中...' : '重新加载'}
              </button>
            </div>
          )
        }
      >
        {/* 保存错误提示 */}
        {saveError && (
          <div
            style={{
              padding: '12px 16px',
              borderRadius: 'var(--radius)',
              background: 'rgba(251, 113, 133, 0.1)',
              border: '1px solid var(--red)',
              color: 'var(--red)',
              fontSize: '13px',
              fontWeight: '600',
            }}
          >
            保存失败：{saveError}
          </div>
        )}

        {FIELD_SECTIONS.map((section) => renderSection(section))}
      </AdminPage>

      {/* Toast */}
      {toast && <div style={toastStyle}>{toast}</div>}
    </>
  )
}
