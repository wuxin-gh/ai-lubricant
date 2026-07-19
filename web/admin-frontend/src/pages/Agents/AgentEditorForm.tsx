import { useCallback, useEffect, useMemo, useState, type ReactElement } from 'react'
import { Alert, Button, Checkbox, Collapse, Form, Input, InputNumber, Select, Space, Switch, Tabs, Tag, Typography } from 'antd'
import type { AgentInstance, CreateAgentPayload, UpdateAgentPayload } from '../../api/agent'
import { getApiKeys } from '../../api/apiKeys'
import { listMcpServices, listMcpUsers, getMcpAgentConfigSchema, type McpService, type McpConfigField, type McpUser } from '../../api/mcp'
import { listLlmModels, type LlmModel } from '../../api/llmConfig'
import { LlmConfigPanel } from './LlmConfigPanel'

interface AgentEditorFormProps {
  agent: AgentInstance | null
  onSave: (payload: CreateAgentPayload | UpdateAgentPayload, isEdit: boolean) => Promise<void>
  onCancel?: () => void
}

const DEFAULT_DENIED_PATTERNS = ['/etc/', '/var/', '.env', '.git/', 'node_modules/']

// 内置服务：builtin=true 或 kind==='builtin'。内置默认挂给每个 agent，可 per-agent 取消。
function isBuiltinService(svc: McpService): boolean {
  return !!svc.builtin || svc.kind === 'builtin'
}

// 从 per-agent config 里取字段当前值：命中 key 用存值，否则回退 schema 默认值。
function fieldValue(config: Record<string, unknown>, field: McpConfigField): unknown {
  return Object.prototype.hasOwnProperty.call(config, field.key) ? config[field.key] : field.default
}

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
  // agent.mcp_servers 里被显式关闭的服务名（enabled===false）。内置默认勾选，
  // 只有出现在此集合里才取消；重建 mcpSelected 时用来把内置从默认勾选里剔除。
  const [mcpExplicitDisabled, setMcpExplicitDisabled] = useState<string[]>([])
  // agent.mcp_servers 里被显式选择的服务名（enabled!==false）。用于服务加载后
  // 与内置默认勾选合并出最终 mcpSelected。
  const [mcpStoredSelected, setMcpStoredSelected] = useState<string[]>([])
  // per-agent per-service 配置：{ [serviceName]: { [key]: value } }。
  // 来自 agent.mcp_servers 条目的 config 字段；保存时写回勾选服务的 config。
  const [mcpConfig, setMcpConfig] = useState<Record<string, Record<string, unknown>>>({})
  // 服务可配置参数 schema 缓存：{ [serviceId]: McpAgentConfigSchema }。
  const [mcpSchemaCache, setMcpSchemaCache] = useState<Record<number, McpConfigField[]>>({})
  const [llmModels, setLlmModels] = useState<LlmModel[]>([])
  const [llmModelLoading, setLlmModelLoading] = useState(false)
  const [mcpUsers, setMcpUsers] = useState<McpUser[]>([])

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
  const [thinkingEnabled, setThinkingEnabled] = useState(agent?.thinking_enabled ?? false)
  const [reasoningEffort, setReasoningEffort] = useState(agent?.reasoning_effort || 'medium')
  const [mcpUserId, setMcpUserId] = useState<number | null>(agent?.mcp_user_id ?? null)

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
    setThinkingEnabled(agent?.thinking_enabled ?? false)
    setReasoningEffort(agent?.reasoning_effort || 'medium')
    setMcpUserId(agent?.mcp_user_id ?? null)
    // 把 agent.mcp_servers 拆成「显式选择」与「显式关闭」两组服务名。
    // 兼容数组里存对象或字符串；内置默认勾选，只有显式 enabled===false 才取消，
    // 因此关闭标记需要单独保留，留到服务列表加载后做合并。
    const selected: string[] = []
    const disabled: string[] = []
    // per-agent per-service config：从 mcp_servers 条目的 config 字段读回（老数据无 config → 空）。
    const config: Record<string, Record<string, unknown>> = {}
    if (Array.isArray(agent?.mcp_servers)) {
      for (const raw of agent!.mcp_servers) {
        if (typeof raw === 'string') {
          selected.push(raw)
          continue
        }
        const item = raw as Record<string, unknown> | undefined
        if (!item) continue
        const name = item.name as string | undefined
        if (!name) continue
        if (item.enabled === false) disabled.push(name)
        else selected.push(name)
        const cfg = item.config
        if (cfg && typeof cfg === 'object' && !Array.isArray(cfg)) {
          config[name] = cfg as Record<string, unknown>
        }
      }
    }
    setMcpStoredSelected(selected)
    setMcpExplicitDisabled(disabled)
    setMcpConfig(config)
    // 服务加载后再由合并 effect 重建 mcpSelected；这里先清空，避免残留旧 agent 选择。
    setMcpSelected([])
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

  // MCP 用户列表：用于「绑定 MCP 用户（cdp 客户端）」下拉。
  useEffect(() => {
    let cancelled = false
    listMcpUsers()
      .then((data) => { if (!cancelled) setMcpUsers(Array.isArray(data) ? data : []) })
      .catch(() => { if (!cancelled) setMcpUsers([]) })
    return () => { cancelled = true }
  }, [])

  // 合并：非内置按 agent 显式勾选；内置默认勾选，除非显式 enabled===false。
  // 依赖 mcpServices 与两组解析名，确保切换 agent / 服务加载后都重建正确勾选。
  useEffect(() => {
    const selectedSet = new Set(mcpStoredSelected)
    const disabledSet = new Set(mcpExplicitDisabled)
    const merged = mcpServices
      .map((svc) => svc.name)
      .filter((name) => {
        const svc = mcpServices.find((s) => s.name === name)
        const isBuiltin = svc ? isBuiltinService(svc) : false
        if (isBuiltin) return !disabledSet.has(name)
        return selectedSet.has(name)
      })
    setMcpSelected(merged)
  }, [mcpServices, mcpStoredSelected, mcpExplicitDisabled])

  // 选中服务后按 id 拉「可配置参数 schema」；命中缓存就跳过，避免重复请求。
  useEffect(() => {
    let cancelled = false
    const selectedServices = mcpServices.filter((s) => mcpSelected.includes(s.name))
    selectedServices.forEach((svc) => {
      if (!svc.id || mcpSchemaCache[svc.id]) return
      getMcpAgentConfigSchema(svc.id)
        .then((schema) => {
          if (cancelled) return
          setMcpSchemaCache((prev) => ({ ...prev, [svc.id]: schema?.fields ?? [] }))
        })
        .catch(() => {})
    })
    return () => { cancelled = true }
  }, [mcpServices, mcpSelected, mcpSchemaCache])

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
    // 勾选的服务：内置写 {name, builtin:true, enabled:true}；非内置保留连接信息。
    const selectedSet = new Set(mcpSelected)
    const mcpPayload = mcpSelected
      .map((name) => {
        const svc = mcpServices.find((s) => s.name === name)
        // per-agent config：仅在非空时写入，保持老数据向后兼容（无 config 键 = 空配置）。
        const cfg = mcpConfig[name]
        const configPart = cfg && Object.keys(cfg).length > 0 ? { config: cfg } : {}
        if (svc && isBuiltinService(svc)) {
          return { name, builtin: true, enabled: true, ...configPart }
        }
        return { name, transport: svc?.transport, command: svc?.command ?? null, args: svc?.args ?? [], url: svc?.url ?? null, ...configPart }
      })
      .filter((m) => !!m.name)
    // 未勾选的内置服务：写显式关闭标记，后端 resolve_effective_services 据此跳过。
    for (const svc of mcpServices) {
      if (isBuiltinService(svc) && !selectedSet.has(svc.name)) {
        mcpPayload.push({ name: svc.name, builtin: true, enabled: false })
      }
    }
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
      thinking_enabled: thinkingEnabled,
      reasoning_effort: thinkingEnabled ? reasoningEffort : '',
      mcp_servers: mcpPayload,
      mcp_user_id: mcpUserId,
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

  // 表单改单个字段 → 直接写回 mcpConfig。
  const setConfigField = (serviceName: string, key: string, value: unknown) => {
    setMcpConfig((prev) => {
      const svcCfg = { ...(prev[serviceName] ?? {}), [key]: value }
      return { ...prev, [serviceName]: svcCfg }
    })
  }

  // 渲染单个 schema 字段的输入控件（按 type / enum）。
  const renderConfigField = (serviceName: string, field: McpConfigField) => {
    const cfg = mcpConfig[serviceName] ?? {}
    const value = fieldValue(cfg, field)
    const label = (
      <Space size={4}>
        <span>{field.label || field.key}</span>
        {field.description ? null : <Typography.Text type="secondary" style={{ fontSize: 12 }}>({field.key})</Typography.Text>}
      </Space>
    )
    let control: ReactElement
    if (Array.isArray(field.enum) && field.enum.length > 0) {
      control = (
        <Select
          allowClear
          value={value as string | number | undefined}
          style={{ width: '100%' }}
          options={field.enum.map((v) => ({ value: v as string | number, label: String(v) }))}
          onChange={(v) => setConfigField(serviceName, field.key, v ?? undefined)}
        />
      )
    } else if (field.type === 'boolean') {
      control = <Switch checked={!!value} onChange={(v) => setConfigField(serviceName, field.key, v)} />
    } else if (field.type === 'integer' || field.type === 'number') {
      control = (
        <InputNumber
          value={typeof value === 'number' ? value : undefined}
          style={{ width: '100%' }}
          onChange={(v) => setConfigField(serviceName, field.key, v ?? undefined)}
        />
      )
    } else if (field.secret) {
      control = (
        <Input.Password
          value={typeof value === 'string' ? value : ''}
          placeholder={field.description || field.key}
          onChange={(e) => setConfigField(serviceName, field.key, e.target.value)}
        />
      )
    } else {
      control = (
        <Input
          value={typeof value === 'string' ? value : value == null ? '' : String(value)}
          placeholder={field.description || field.key}
          onChange={(e) => setConfigField(serviceName, field.key, e.target.value)}
        />
      )
    }
    return (
      <Form.Item key={field.key} label={label} extra={field.description || undefined} style={{ marginBottom: 12 }}>
        {control}
      </Form.Item>
    )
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
          <Form.Item
            label="思考模式"
            extra="开启后向 LLM 请求注入 reasoning_effort（仅 OpenAI/Chat/Responses 协议生效）。"
          >
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Checkbox
                checked={thinkingEnabled}
                onChange={(e) => {
                  setThinkingEnabled(e.target.checked)
                  if (e.target.checked && !reasoningEffort) setReasoningEffort('medium')
                }}
              >
                启用思考模式
              </Checkbox>
              <Select
                value={reasoningEffort}
                disabled={!thinkingEnabled}
                style={{ width: 200 }}
                options={[
                  { value: 'low', label: 'low' },
                  { value: 'medium', label: 'medium' },
                  { value: 'high', label: 'high' },
                  { value: 'xhigh', label: 'xhigh' },
                ]}
                onChange={(v) => setReasoningEffort(v)}
              />
            </Space>
          </Form.Item>
        </>
      ),
    },
    {
      key: 'tools',
      label: '工具',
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
        </>
      ),
    },
    {
      key: 'mcp',
      label: 'MCP',
      children: (
        <>
          <Form.Item
            label="绑定 MCP 用户（cdp 客户端）"
            extra="绑定后：该用户浏览器扩展的网页对话面板可选到本 Agent；Agent 运行 cdp-bridge 工具时固定用该用户 token，操作打开面板的那个浏览器会话。"
          >
            <Select
              allowClear
              value={mcpUserId ?? undefined}
              placeholder="不绑定（默认）"
              onChange={(v) => setMcpUserId(v ?? null)}
              options={mcpUsers.map((u) => ({ value: u.id, label: `${u.name}${u.chat_enabled ? '' : '（未开启对话）'}` }))}
            />
          </Form.Item>
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            message="为本 Agent 启用的 MCP 服务"
            description="每个服务一个开关：内置默认启用可关闭，其它服务默认关闭可启用。展开可配置该服务的参数（注入到工具描述供 LLM 调用参考，不修改服务本身）。"
          />
          {mcpLoading ? (
            <Typography.Text type="secondary">加载中...</Typography.Text>
          ) : mcpServices.length === 0 ? (
            <Typography.Text type="secondary">暂无已安装的 MCP 服务，可在「MCP 市场」中安装后回到此处启用。</Typography.Text>
          ) : (
            <Collapse
              items={mcpServices.map((svc) => {
                const enabled = mcpSelected.includes(svc.name)
                const fields = svc.id ? mcpSchemaCache[svc.id] : undefined
                return {
                  key: svc.name,
                  label: (
                    <Space size={6}>
                      <span>{svc.display_name || svc.name}</span>
                      {isBuiltinService(svc) ? <Tag color="blue" style={{ marginInlineEnd: 0 }}>内置</Tag> : null}
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>· {svc.transport}</Typography.Text>
                    </Space>
                  ),
                  extra: (
                    // 开关独立于折叠展开/收起：点击不冒泡到 Collapse 头部。
                    <span onClick={(e) => e.stopPropagation()}>
                      <Switch
                        checked={enabled}
                        size="small"
                        onChange={(checked) => {
                          setMcpSelected((prev) => checked
                            ? (prev.includes(svc.name) ? prev : [...prev, svc.name])
                            : prev.filter((n) => n !== svc.name))
                        }}
                      />
                    </span>
                  ),
                  children: enabled ? (
                    fields === undefined ? (
                      <Typography.Text type="secondary">加载参数 schema...</Typography.Text>
                    ) : fields.length === 0 ? (
                      <Typography.Text type="secondary">该 MCP 未声明 Agent 侧配置项，启用即可使用。</Typography.Text>
                    ) : (
                      fields.map((field) => renderConfigField(svc.name, field))
                    )
                  ) : (
                    <Typography.Text type="secondary">该服务未对本 Agent 启用，点击右侧开关启用。</Typography.Text>
                  ),
                }
              })}
            />
          )}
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
