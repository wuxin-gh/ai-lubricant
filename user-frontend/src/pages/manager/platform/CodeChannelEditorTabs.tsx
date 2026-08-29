/**
 * 代码渠道「源码」区的四子 Tab：代码 / 使用说明 / 使用样例 / agent 生成。
 *
 * 由原 CodeChannelHelpDialog 演化而来：说明与样例原本是弹框，现在直接内嵌成子 Tab，
 * 与代码编辑器并排。agent 生成子 Tab 用与市场管理气泡同款 AgentConversation（非模态、
 * 不抢焦点），context=code_channel 触发服务端 code_channel 场景：agent 按代码渠道编写
 * 规则生成 spec 源码，产在对话里，不自动写入编辑器——用户自行复制到「代码」子 Tab。
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import AceEditor from 'react-ace'
import '@/utils/ace-theme'
import 'ace-builds/src-noconflict/mode-python'
import { Markdown } from '@/components/common/markdown'
import { getCodeChannelDocs } from '@/@admin-port/api/providers'
import type { CodeChannelSample } from '@/@admin-port/types/admin'
import { AgentConversation } from '@/components/console/agent/agent-conversation'
import { listAgents, type AgentInstance } from '@/api/agentClient'
import { useAppRuntime } from '@/components/app-runtime-provider'
import AgentManagerDialog from '@/pages/console/user/agent-manager-dialog'
import { toast } from 'sonner'

type SubTab = 'code' | 'doc' | 'samples' | 'agent'

const SUB_TABS: { key: SubTab; label: string }[] = [
  { key: 'code', label: '代码' },
  { key: 'doc', label: '使用说明' },
  { key: 'samples', label: '使用样例' },
  { key: 'agent', label: 'agent 生成' },
]

const AGENT_EMPTY_HINT = {
  title: '自定义渠道 spec 生成',
  desc: '描述上游形态（兼容接口 / OAuth 设备码 / 账密登录 / 非标 SSE 等）与你要的钩子，Agent 按自定义渠道编写规则生成 spec 源码。产出在对话里，不自动写入编辑器——自己复制到「代码」Tab。',
}

const subTabBtn = (active: boolean): React.CSSProperties => ({
  padding: '6px 14px',
  fontSize: '13px',
  fontWeight: active ? 700 : 500,
  color: active ? 'var(--text)' : 'var(--text2)',
  background: active ? 'var(--bg3)' : 'transparent',
  border: '1px solid ' + (active ? 'var(--border)' : 'transparent'),
  borderRadius: '8px',
  cursor: 'pointer',
})

export function CodeChannelEditorTabs({
  value,
  onChange,
}: {
  value: string
  onChange: (v: string) => void
}) {
  const [subTab, setSubTab] = useState<SubTab>('code')

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, gap: '12px' }}>
      <div style={{ display: 'flex', gap: '6px', flex: '0 0 auto' }}>
        {SUB_TABS.map((t) => (
          <button
            key={t.key}
            type="button"
            onClick={() => setSubTab(t.key)}
            style={subTabBtn(subTab === t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div style={{ flex: '1 1 auto', minHeight: 0 }}>
        {subTab === 'code' && (
          <div style={{ height: '100%', border: '1px solid var(--border)', borderRadius: 'var(--radius)', overflow: 'hidden' }}>
            <AceEditor
              mode="python"
              theme="monkeycode"
              name="code-channel-source"
              value={value}
              onChange={onChange}
              width="100%"
              height="100%"
              fontSize={13}
              showPrintMargin={false}
              setOptions={{ useWorker: false, tabSize: 4, useSoftTabs: true }}
              editorProps={{ $blockScrolling: true }}
            />
          </div>
        )}
        {subTab === 'doc' && <DocPane />}
        {subTab === 'samples' && <SamplesPane onUseSample={onChange} />}
        {subTab === 'agent' && <AgentPane />}
      </div>
    </div>
  )
}

// ---- 使用说明 ----

function DocPane() {
  const [doc, setDoc] = useState('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError('')
    getCodeChannelDocs()
      .then((data) => {
        if (cancelled) return
        setDoc(data.doc || '')
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : '加载说明失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => { cancelled = true }
  }, [])

  if (loading) return <div style={centerMuted}>加载中…</div>
  if (error) return <div style={{ ...centerMuted, color: 'var(--red)' }}>{error}</div>
  return (
    <div style={{ height: '100%', overflowY: 'auto', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '16px 24px' }}>
      {/* 文档里的相对链接（./samples/xxx.py）在管理端点不开；allowInternalLink=false 让它们不劫持路由。 */}
      <Markdown allowInternalLink={false}>{doc}</Markdown>
    </div>
  )
}

// ---- 使用样例 ----

function SamplesPane({ onUseSample }: { onUseSample: (code: string) => void }) {
  const [samples, setSamples] = useState<CodeChannelSample[]>([])
  const [activeId, setActiveId] = useState('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError('')
    getCodeChannelDocs()
      .then((data) => {
        if (cancelled) return
        setSamples(data.samples || [])
        setActiveId((cur) => {
          const rows = data.samples || []
          return rows.some((item) => item.id === cur) ? cur : (rows[0]?.id || '')
        })
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : '加载样例失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => { cancelled = true }
  }, [])

  const current = useMemo(
    () => samples.find((s) => s.id === activeId) || samples[0],
    [samples, activeId],
  )

  if (loading) return <div style={centerMuted}>加载中…</div>
  if (error) return <div style={{ ...centerMuted, color: 'var(--red)' }}>{error}</div>
  if (!current) return <div style={centerMuted}>（暂无样例）</div>

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(current.code)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      setCopied(false)
    }
  }

  return (
    <div style={{ display: 'flex', height: '100%', border: '1px solid var(--border)', borderRadius: 'var(--radius)', overflow: 'hidden' }}>
      <div style={{ width: '272px', flex: '0 0 272px', borderRight: '1px solid var(--border)', overflowY: 'auto', padding: '12px' }}>
        {samples.map((s) => (
          <button
            key={s.id}
            onClick={() => setActiveId(s.id)}
            style={{
              display: 'block',
              width: '100%',
              textAlign: 'left',
              marginBottom: '8px',
              padding: '10px 12px',
              borderRadius: '10px',
              border: '1px solid ' + (s.id === activeId ? 'var(--blue)' : 'var(--border)'),
              background: s.id === activeId ? 'var(--bg3)' : 'transparent',
              cursor: 'pointer',
            }}
          >
            <div style={{ fontSize: '13px', fontWeight: 700, color: 'var(--text)', marginBottom: '4px' }}>{s.title}</div>
            <div style={{ fontSize: '11.5px', color: 'var(--text2)', lineHeight: 1.6 }}>{s.summary}</div>
          </button>
        ))}
      </div>
      <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column' }}>
        <div style={{ borderBottom: '1px solid var(--border)', padding: '12px 16px', display: 'flex', alignItems: 'flex-start', gap: '12px' }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: '12px', color: 'var(--text2)', marginBottom: '6px' }}>用到的钩子</div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '5px' }}>
              {current.hooks.map((h) => (
                <code key={h} style={{ fontSize: '11px', padding: '2px 7px', borderRadius: '5px', background: 'var(--bg3)', color: 'var(--text)', fontFamily: 'var(--fontM, monospace)' }}>{h}</code>
              ))}
            </div>
          </div>
          <div style={{ display: 'flex', gap: '8px', flex: '0 0 auto' }}>
            <button onClick={copy} style={sampleBtnGhost}>{copied ? '已复制' : '复制源码'}</button>
            <button
              onClick={() => onUseSample(current.code)}
              style={sampleBtnPrimary}
            >
              填入编辑器
            </button>
          </div>
        </div>
        <pre style={{ flex: '1 1 auto', minHeight: 0, overflow: 'auto', margin: 0, padding: '14px 16px', fontSize: '12px', lineHeight: 1.6, fontFamily: 'var(--fontM, monospace)', color: 'var(--text)', background: 'var(--bg1)', whiteSpace: 'pre' }}>
          {current.code || '（源码文件未随镜像发布，请在仓库 docs/providers/samples/ 下查看）'}
        </pre>
      </div>
    </div>
  )
}

const sampleBtnGhost: React.CSSProperties = {
  padding: '6px 12px',
  fontSize: '12px',
  borderRadius: '8px',
  border: '1px solid var(--border)',
  background: 'var(--bg2)',
  color: 'var(--text)',
  cursor: 'pointer',
}

const sampleBtnPrimary: React.CSSProperties = {
  padding: '6px 12px',
  fontSize: '12px',
  fontWeight: 600,
  borderRadius: '8px',
  border: '1px solid var(--blue)',
  background: 'var(--blue)',
  color: '#fff',
  cursor: 'pointer',
}

// ---- agent 生成 ----

function AgentPane() {
  const { auth } = useAppRuntime()
  const isAdmin = auth.user?.role === 'admin'
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [selectedAgentId, setSelectedAgentId] = useState<number | null>(null)
  const [managerOpen, setManagerOpen] = useState(false)

  const reloadAgents = useCallback(() => {
    return listAgents()
      .then((list) => {
        const usable = isAdmin ? list : []
        setAgents(usable)
        setSelectedAgentId((current) => {
          if (current && usable.some((a) => a.id === current && a.enabled)) return current
          return null
        })
      })
      .catch((error) => toast.error(error instanceof Error ? error.message : String(error)))
  }, [isAdmin])

  useEffect(() => {
    void reloadAgents()
  }, [reloadAgents])

  return (
    <div style={{ height: '100%', border: '1px solid var(--border)', borderRadius: 'var(--radius)', overflow: 'hidden' }}>
      <AgentConversation
        agents={agents}
        selectedAgentId={selectedAgentId}
        onSelectedAgentIdChange={setSelectedAgentId}
        onManageAgents={() => setManagerOpen(true)}
        getCreateConversationPayload={() => ({ context: 'code_channel', title: '自定义渠道 spec 生成' })}
        emptyHint={AGENT_EMPTY_HINT}
        className="h-full"
      />
      <AgentManagerDialog
        open={managerOpen}
        onOpenChange={setManagerOpen}
        initialAgentId={selectedAgentId}
        showAgentList
        onChanged={() => { void reloadAgents() }}
      />
    </div>
  )
}

const centerMuted: React.CSSProperties = {
  height: '100%',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  fontSize: '13px',
  color: 'var(--text2)',
}
