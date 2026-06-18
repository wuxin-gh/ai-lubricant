import type { ReactNode } from 'react'
import styles from './AdminPage.module.css'

// ============================================================================
// AdminPage - 管理后台页面壳
// ============================================================================

interface AdminPageProps {
  title: string
  description?: string
  actions?: ReactNode
  children: ReactNode
}

export function AdminPage({ title, description, actions, children }: AdminPageProps) {
  return (
    <div className={styles.adminPage}>
      <div className={styles.pageHeader}>
        <div className={styles.pageHeaderMain}>
          <h1 className={styles.pageTitle}>{title}</h1>
          {description && <p className={styles.pageDesc}>{description}</p>}
        </div>
        {actions && <div className={styles.pageActions}>{actions}</div>}
      </div>
      <div className={styles.pageBody}>{children}</div>
    </div>
  )
}

// ============================================================================
// SectionCard - 功能区块卡片
// ============================================================================

interface SectionCardProps {
  title: string
  description?: string
  toolbar?: ReactNode
  children: ReactNode
}

export function SectionCard({ title, description, toolbar, children }: SectionCardProps) {
  return (
    <div className={styles.sectionCard}>
      <div className={styles.sectionHeader}>
        <div className={styles.sectionHeaderMain}>
          <h2 className={styles.sectionTitle}>{title}</h2>
          {description && <p className={styles.sectionDesc}>{description}</p>}
        </div>
        {toolbar && <div className={styles.sectionToolbar}>{toolbar}</div>}
      </div>
      <div className={styles.sectionBody}>{children}</div>
    </div>
  )
}

// ============================================================================
// StatGrid & StatCard - 统计数据展示
// ============================================================================

interface StatGridProps {
  children: ReactNode
  columns?: 2 | 3 | 4
}

export function StatGrid({ children, columns = 4 }: StatGridProps) {
  return (
    <div className={styles.statGrid} data-columns={columns}>
      {children}
    </div>
  )
}

interface StatCardProps {
  label: string
  value: string | number
  tone?: 'default' | 'blue' | 'green' | 'red' | 'yellow'
  trend?: {
    value: string
    direction: 'up' | 'down' | 'neutral'
  }
  icon?: ReactNode
}

export function StatCard({ label, value, tone = 'default', trend, icon }: StatCardProps) {
  return (
    <div className={styles.statCard} data-tone={tone}>
      <div className={styles.statCardHeader}>
        <span className={styles.statLabel}>{label}</span>
        {icon && <span className={styles.statIcon}>{icon}</span>}
      </div>
      <div className={styles.statValue}>{value}</div>
      {trend && (
        <div className={styles.statTrend} data-direction={trend.direction}>
          <span className={styles.statTrendIndicator}>
            {trend.direction === 'up' ? '↑' : trend.direction === 'down' ? '↓' : '→'}
          </span>
          <span className={styles.statTrendValue}>{trend.value}</span>
        </div>
      )}
    </div>
  )
}

// ============================================================================
// InfoList - 键值对列表
// ============================================================================

interface InfoItem {
  label: string
  value: ReactNode
  tone?: 'default' | 'blue' | 'green' | 'red' | 'yellow' | 'muted'
}

interface InfoListProps {
  items: InfoItem[]
  layout?: 'vertical' | 'horizontal'
}

export function InfoList({ items, layout = 'vertical' }: InfoListProps) {
  return (
    <dl className={styles.infoList} data-layout={layout}>
      {items.map((item, index) => (
        <div key={index} className={styles.infoItem}>
          <dt className={styles.infoLabel}>{item.label}</dt>
          <dd className={styles.infoValue} data-tone={item.tone || 'default'}>
            {item.value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

// ============================================================================
// SimpleTable - 简易数据表格
// ============================================================================

interface Column<T = Record<string, unknown>> {
  key: string
  label: string
  width?: string
  render?: (value: unknown, row: T, index: number) => ReactNode
}

interface SimpleTableProps<T = Record<string, unknown>> {
  columns: Column<T>[]
  rows: T[]
  emptyText?: string
}

export function SimpleTable<T extends Record<string, unknown>>({
  columns,
  rows,
  emptyText = '暂无数据',
}: SimpleTableProps<T>) {
  return (
    <div className={styles.tableWrapper}>
      <table className={styles.simpleTable}>
        <thead>
          <tr>
            {columns.map((col) => (
              <th key={col.key} style={{ width: col.width }}>
                {col.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 ? (
            <tr>
              <td colSpan={columns.length} className={styles.tableEmpty}>
                {emptyText}
              </td>
            </tr>
          ) : (
            rows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {columns.map((col) => (
                  <td key={col.key}>
                    {col.render ? col.render(row[col.key], row, rowIndex) : String(row[col.key] ?? '')}
                  </td>
                ))}
              </tr>
            ))
          )}
        </tbody>
      </table>
    </div>
  )
}
