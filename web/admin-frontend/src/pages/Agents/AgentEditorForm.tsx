import { useCallback, useEffect, useMemo, useState } from 'react'
import { Alert, Button, Checkbox, Form, Input, InputNumber, Select, Space, Tabs, Typography } from 'antd'
import type { AgentInstance, CreateAgentPayload, UpdateAgentPayload } from '../../api/agent'
import { getApiKeys } from '../../api/apiKeys'
import { listMcpServices, type McpService } from '../../api/mcp'
import { listLlmModels, type LlmModel } from '../../api/llmConfig'
import { LlmConfigPanel } from './LlmConfigPanel'

interface AgentEditorFormProps {
  agent: AgentInstance | null
  onSave: (payload: CreateAgentPayload | UpdateAgentPayload, isEdit: boolean) => Promise<void>
  onCancel?: () => void
}

const DEFAULT_DENIED_PATTERNS = ['/etc/', '/var/', '.env', '.git/', 'node_modules/']

const BUILTIN_TOOLS = [
  'code_run', 'file_read', 'file_write', 'file_patch',
  'bbs_post', 'bbs_read', 'bbs_reply', 'bbs_claim_task', 'bbs_get_unread',
  'memory_update', 'memory_query',
  'scheduler_create', 'scheduler_list', 'scheduler_cancel', 'scheduler_run_now',
  'ask_user', 'update_working_checkpoint',
]

function slugifyAgentName(value: string) {
  const slug = value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '-')
    .replace(/^-+|-+$/g, '')
  return slug || 'agent'
}

function autoWorkspaceRoot(name: string) {
  return `agent/${slugifyAgentName(name)}-workspace`
}

export function AgentEditorForm({ agent, onSave, onCancel }: AgentEditorFormProps) {
  const isEdit = !!agent
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [mcpServices, setMcpServices] = useState<McpService[]>([])
  const [mcpLoading, setMcpLoading] = useState(false)
  const [mcpSelected, setMcpSelected] = useState<string[]>([])
  const [llmModels, setLlmModels] = useState<LlmModel[]>([])
  const [llmModelLoading, setLlmModelLoading] = useState(false)

  const [name, setName] = useState(agent?.name || '')
  const [displayName, setDisplayName] = useState(agent?.display_name || '')
  const [description, setDescription] = useState(agent?.description || '')
  const [selectedApiKey, setSelectedApiKey] = useState('')
  const [systemPrompt, setSystemPrompt] = useState(agent?.system_prompt || '')
  const [maxTurns, setMaxTurns] = useState(agent?.max_turns || 80)
  const [enabled, setEnabled] = useState(agent?.enabled ?? true)
  const [memoryEnabled, setMemoryEnabled] = useState(agent?.memory_enabled ?? true)
  const [skillAutoLearn, setSkillAutoLearn] = useState(agent?.skill_auto_learn ?? true)
  const [schedulerEnabled, setSchedulerEnabled] = useState(agent?.scheduler_enabled ?? true)
  const [deniedPatterns, setDeniedPatterns] = useState((agent?.denied_patterns || DEFAULT_DENIED_PATTERNS).join(', '))
  const [guardianEnabled, setGuardianEnabled] = useState(agent?.guardian_enabled ?? false)
  const [guardianInterval, setGuardianInterval] = useState(agent?.guardian_interval || 300)
  const [autonomousEnabled, setAutonomousEnabled] = useState(agent?.autonomous_enabled ?? false)
  const [mainLlmModelId, setMainLlmModelId] = useState<number | null>(agent?.main_llm_model_id ?? null)
  const [subagentLlmModelId, setSubagentLlmModelId] = useState<number | null>(agent?.subagent_llm_model_id ?? null)
  const [subagentTouched, setSubagentTouched] = useState(false)

  useEffect(() => {
    setError('')
    setName(agent?.name || '')
    setDisplayName(agent?.display_name || '')
    setDescription(agent?.description || '')
    setSelectedApiKey('')
    setSystemPrompt(agent?.system_prompt || '')
    setMaxTurns(agent?.max_turns || 80)
    setEnabled(agent?.enabled ?? true)
    setMemoryEnabled(agent?.memory_enabled ?? true)
    setSkillAutoLearn(agent?.skill_auto_learn ?? true)
    setSchedulerEnabled(agent?.scheduler_enabled ?? true)
    setDeniedPatterns((agent?.denied_patterns || DEFAULT_DENIED_PATTERNS).join(', '))
    setGuardianEnabled(agent?.guardian_enabled ?? false)
    setGuardianInterval(agent?.guardian_interval || 300)
    setAutonomousEnabled(agent?.autonomous_enabled ?? false)
    setMainLlmModelId(agent?.main_llm_model_id ?? null)
    setSubagentLlmModelId(agent?.subagent_llm_model_id ?? null)
    setSubagentTouched(false)
    // 从 agent.mcp_servers 读取已选 MCP 服务名（兼容数组里存对象或字符串）
    const names = Array.isArray(agent?.mcp_servers)
      ? agent!.mcp_servers.map((s) => (typeof s === 'string' ? s : (s as Record<string, unknown>)?.name as string | undefined))
          .filter((s): s is string => !!s)
      : []
    setMcpSelected(names)
  }, [agent])

  useEffect(() => {
    let cancelled = false
    setMcpLoading(true)
    listMcpServices()
      .then((data) => {
        if (cancelled) return
        setMcpServices(Array.isArray(data) ? data.filter((s) => s.enabled) : [])
      })
      .catch(() => setMcpServices([]))
      .finally(() => { if (!cancelled) setMcpLoading(false) })
    return () => { cancelled = true }
  }, [])

  useEffect(() => {
    let cancelled = false
    setLlmModelLoading(true)
    listLlmModels({ enabled_only: true })
      .then((data) => {
        if (cancelled) return
        const all = Array.isArray(data) ? data : []
        setLlmModels(all)
        if (!mainLlmModelId && agent?.main_llm_model_id) setMainLlmModelId(agent.main_llm_model_id)
      })
      .catch(() => setLlmModels([]))
      .finally(() => { if (!cancelled) setLlmModelLoading(false) })
    return () => { cancelled = true }
  }, [])

  // LLM 配置/模型库存变化后刷新「模型选择」下拉
  const refreshLlmModels = useCallback(() => {
    setLlmModelLoading(true)
    listLlmModels({ enabled_only: true })
      .then((data) => setLlmModels(Array.isArray(data) ? data : []))
      .catch(() => setLlmModels([]))
      .finally(() => setLlmModelLoading(false))
  }, [])

  useEffect(() => {
    let cancelled = false
    getApiKeys()
      .then((data) => {
        if (cancelled) return
        const enabledKeys = (data.keys || []).filter((item) => !item.disabled)
        if (!isEdit && !selectedApiKey && enabledKeys[0]?.key) setSelectedApiKey(enabledKeys[0].key)
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [isEdit])

  const workspaceRoot = isEdit ? (agent?.workspace_root || autoWorkspaceRoot(agent?.name || 'agent')) : autoWorkspaceRoot(name)
  const allowedRoots = isEdit && agent?.allowed_roots?.length ? agent.allowed_roots : [workspaceRoot, `${workspaceRoot}/temp`]

  const selectedMainLlmModel = useMemo(
    () => llmModels.find((item) => item.id === mainLlmModelId) || null,
    [llmModels, mainLlmModelId],
  )
  const selectedSubagentLlmModel = useMemo(
    () => llmModels.find((item) => item.id === subagentLlmModelId) || null,
    [llmModels, subagentLlmModelId],
  )
  const llmModelOptions = useMemo(() => {
    return llmModels.map((item) => ({
      value: item.id,
      label: `${item.config_name || `LLM #${item.llm_config_id}`} / ${item.display_name || item.model_name}`,
    }))
  }, [llmModels])

  const handleSave = async () => {
    const cleanName = name.trim()
    if (!isEdit && !cleanName) { setError('名称不能为空'); return }

    // 主 Agent 模型必须从「LLM 配置」里的模型库存选择
    if (!selectedMainLlmModel) { setError('请在「模型选择」中选择主 Agent 模型；若库存为空，先到「LLM 配置」Tab 添加'); return }
    const mainModelName = selectedMainLlmModel.model_name
    const mainConfigId = selectedMainLlmModel.llm_config_id
    if (!isEdit && !selectedApiKey) { setError('请选择 API Key'); return }

    const denied = deniedPatterns.split(',').map((s) => s.trim()).filter(Boolean)
    const mcpPayload = mcpSelected
      .map((name) => {
        const svc = mcpServices.find((s) => s.name === name)
        return { name, transport: svc?.transport, command: svc?.command ?? null, args: svc?.args ?? [], url: svc?.url ?? null }
      })
      .filter((m) => !!m.name)
    const basePayload = {
      display_name: displayName || cleanName || agent?.name,
      description,
      model: mainModelName,
      llm_config_id: mainConfigId,
      main_llm_model_id: mainLlmModelId,
      system_prompt: systemPrompt,
      max_turns: maxTurns,
      enabled,
      memory_enabled: memoryEnabled,
      skill_auto_learn: skillAutoLearn,
      scheduler_enabled: schedulerEnabled,
      denied_patterns: denied,
      guardian_enabled: guardianEnabled,
      guardian_interval: guardianInterval,
      autonomous_enabled: autonomousEnabled,
      mcp_servers: mcpPayload,
    } as unknown as CreateAgentPayload

    // subagent 显式被操作过才发送，避免每次保存都把 null 误解为“跟随主”
    if (subagentTouched) {
      ;(basePayload as UpdateAgentPayload).subagent_llm_model_id = subagentLlmModelId
    }

    const payload: CreateAgentPayload | UpdateAgentPayload = isEdit
      ? { ...basePayload, ...(selectedApiKey ? { api_key: selectedApiKey } : {}) }
      : {
          ...basePayload,
          name: cleanName,
          api_key: selectedApiKey,
          workspace_root: autoWorkspaceRoot(cleanName),
          allowed_roots: [autoWorkspaceRoot(cleanName), `${autoWorkspaceRoot(cleanName)}/temp`],
        }

    setSaving(true)
    setError('')
    try {
      await onSave(payload, isEdit)
    } catch (e: unknown) {
      const anyErr = e as { response?: { data?: { detail?: string } }; message?: string }
      setError(anyErr?.response?.data?.detail || anyErr?.message || '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const tabItems = [
    {
      key: 'basic',
      label: '基础配置',
      children: (
        <>
          {!isEdit ? (
            <Form.Item
              label="名称"
              required
              extra="唯一标识，创建后不可修改；工作目录会基于此名称自动生成"
            >
              <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="my-agent" />
            </Form.Item>
          ) : null}
          <Form.Item label="显示名">
            <Input value={displayName} onChange={(e) => setDisplayName(e.target.value)} placeholder="我的 Agent" />
          </Form.Item>
          <Form.Item label="描述">
            <Input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="用于代码审查的 Agent" />
          </Form.Item>
          <Form.Item label="最大轮次">
            <InputNumber value={maxTurns} min={1} onChange={(v) => setMaxTurns(Number(v ?? 1))} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="系统提示词">
            <Input.TextArea value={systemPrompt} onChange={(e) => setSystemPrompt(e.target.value)} rows={5} placeholder="You are a helpful assistant..." />
          </Form.Item>
          <Form.Item>
            <Checkbox checked={enabled} onChange={(e) => setEnabled(e.target.checked)}>启用此 Agent</Checkbox>
          </Form.Item>
        </>
      ),
    },
    {
      key: 'llm-config',
      label: 'LLM 配置',
      children: <LlmConfigPanel onChanged={refreshLlmModels} />,
    },
    {
      key: 'model-select',
      label: '模型选择',
      children: (
        <>
          <Form.Item
            label="主 Agent 模型"
            required
            extra="从 LLM 模型库存选择，决定主 Agent 对话与工具调用使用哪个 LLM+模型。"
          >
            <Select
              value={mainLlmModelId ?? undefined}
              options={llmModelOptions}
              loading={llmModelLoading}
              allowClear
              showSearch
              optionFilterProp="label"
              placeholder="选择主 Agent 模型"
              onChange={(value) => {
                const next = typeof value === 'number' ? value : null
                setMainLlmModelId(next)
              }}
            />
          </Form.Item>
          <Form.Item
            label="子 Agent 模型"
            extra="默认跟随主 Agent；选择后，主 Agent 派生子 Agent 时优先使用该模型。"
          >
            <Select
              value={subagentLlmModelId ?? 0}
              loading={llmModelLoading}
              showSearch
              optionFilterProp="label"
              options={[
                { value: 0, label: '跟随主 Agent' },
                ...llmModelOptions,
              ]}
              onChange={(value) => {
                setSubagentTouched(true)
                setSubagentLlmModelId(value === 0 ? null : Number(value))
              }}
            />
          </Form.Item>
          {selectedSubagentLlmModel ? (
            <Alert
              type="info"
              showIcon
              message="子 Agent 将使用独立模型"
              description={`${selectedSubagentLlmModel.config_name || `LLM #${selectedSubagentLlmModel.llm_config_id}`} / ${selectedSubagentLlmModel.model_name}`}
              style={{ marginBottom: 16 }}
            />
          ) : (
            <Alert
              type="info"
              showIcon
              message="子 Agent 当前跟随主 Agent"
              description="如果没有显式代码覆盖，子 Agent 将使用主 Agent 的 LLM 配置和模型。"
              style={{ marginBottom: 16 }}
            />
          )}
        </>
      ),
    },
    {
      key: 'tools',
      label: '工具与 MCP',
      children: (
        <>
          <Form.Item label="内置工具" extra="所有内置工具默认启用，后续可在 Agent 配置中禁用特定工具">
            <Space wrap size={[6, 6]}>
              {BUILTIN_TOOLS.map((t) => (
                <Typography.Text key={t} code style={{ fontSize: 12 }}>{t}</Typography.Text>
              ))}
            </Space>
          </Form.Item>
          <Form.Item label="定时任务">
            <Checkbox checked={schedulerEnabled} onChange={(e) => setSchedulerEnabled(e.target.checked)}>启用定时任务调度</Checkbox>
          </Form.Item>
          <Form.Item label="MCP 服务" extra="从 MCP 市场已启用的服务中挑选；调用时 Agent 会自动拉起对应工具">
            {mcpLoading ? (
              <Typography.Text type="secondary">加载中...</Typography.Text>
            ) : mcpServices.length === 0 ? (
              <Typography.Text type="secondary">暂无已启用的 MCP 服务，可在「MCP 市场」中启用</Typography.Text>
            ) : (
              <Checkbox.Group
                value={mcpSelected}
                onChange={(vals) => setMcpSelected(vals as string[])}
              >
                <Space wrap size={[8, 8]}>
                  {mcpServices.map((svc) => (
                    <Checkbox key={svc.name} value={svc.name}>
                      {svc.display_name || svc.name}
                      <Typography.Text type="secondary" style={{ fontSize: 12, marginLeft: 4 }}>
                        · {svc.transport}
                      </Typography.Text>
                    </Checkbox>
                  ))}
                </Space>
              </Checkbox.Group>
            )}
          </Form.Item>
        </>
      ),
    },
    {
      key: 'security',
      label: '安全',
      children: (
        <>
          <Form.Item label="工作目录" extra="由系统自动生成，不需要用户输入或选择">
            <Typography.Text code>{workspaceRoot}</Typography.Text>
          </Form.Item>
          <Form.Item label="允许路径" extra="随工作目录自动生成">
            <Space wrap size={[6, 6]}>
              {allowedRoots.map((path) => (
                <Typography.Text key={path} code style={{ fontSize: 12 }}>{path}</Typography.Text>
              ))}
            </Space>
          </Form.Item>
          <Form.Item label="禁止模式" extra="逗号分隔的正则表达式">
            <Input value={deniedPatterns} onChange={(e) => setDeniedPatterns(e.target.value)} />
          </Form.Item>
        </>
      ),
    },
    {
      key: 'memory',
      label: '记忆',
      children: (
        <>
          <Form.Item>
            <Checkbox checked={memoryEnabled} onChange={(e) => setMemoryEnabled(e.target.checked)}>启用记忆系统</Checkbox>
          </Form.Item>
          <Form.Item>
            <Checkbox checked={skillAutoLearn} onChange={(e) => setSkillAutoLearn(e.target.checked)}>自动学习技能</Checkbox>
          </Form.Item>
          {agent?.stats ? (
            <Form.Item label="记忆统计">
              <Space size={24}>
                <span>L1 洞察 <b>{agent.stats.insights}</b></span>
                <span>L2 事实 <b>{agent.stats.facts}</b></span>
                <span>L3 技能 <b>{agent.stats.skills}</b></span>
              </Space>
            </Form.Item>
          ) : null}
        </>
      ),
    },
    {
      key: 'guardian',
      label: '守护模式',
      children: (
        <>
          <Form.Item>
            <Checkbox checked={guardianEnabled} onChange={(e) => setGuardianEnabled(e.target.checked)}>启用守护模式</Checkbox>
          </Form.Item>
          <Form.Item label="检查间隔（秒）">
            <InputNumber value={guardianInterval} min={30} onChange={(v) => setGuardianInterval(Number(v ?? 30))} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item>
            <Checkbox checked={autonomousEnabled} onChange={(e) => setAutonomousEnabled(e.target.checked)}>用户离开后自主运行</Checkbox>
          </Form.Item>
        </>
      ),
    },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <div>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {isEdit ? `编辑 ${agent?.display_name || agent?.name}` : '新建 Agent'}
          </Typography.Title>
          <Typography.Text type="secondary">
            {isEdit ? '修改 Agent 的模型、工具、记忆和调度配置' : '创建后工作目录会按 Agent 名称自动生成'}
          </Typography.Text>
        </div>
        <Space>
          {onCancel ? <Button onClick={onCancel}>取消</Button> : null}
          <Button type="primary" loading={saving} onClick={handleSave}>
            {isEdit ? '保存' : '创建'}
          </Button>
        </Space>
      </div>

      {error ? <Alert type="error" showIcon message={error} /> : null}

      <Tabs items={tabItems} />
    </div>
  )
}
