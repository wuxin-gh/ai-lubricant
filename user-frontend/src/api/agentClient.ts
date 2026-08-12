/**
 * 用户侧 Agent / 聊天 API 客户端。
 *
 * 直连后端 `/agent/*` 路由（vite 开发期 proxy，生产同源），用 monkeycode
 * C 端 session cookie 鉴权（`credentials: "include"`），不携带 admin token。
 * 后端 `get_agent_caller` 依赖据此把数据按 user_id 隔离：普通用户只看/管自己的
 * Agent、对话，以及平台公共 Agent（user_id 为空）。
 *
 * 聊天/媒体发送不再直连 `/v1/*`，也不暴露 api key 明文：前端只传 api_key_id
 * （整数），后端校验该 key 归属当前用户后取明文调主链路。
 */

const AGENT_BASE = "/agent"

async function agentFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`${AGENT_BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  })
  if (!r.ok) {
    let detail = `HTTP ${r.status}`
    try {
      const data = await r.json()
      detail = data?.detail || data?.message || detail
    } catch {
      // ignore parse error, keep default detail
    }
    throw new Error(detail)
  }
  // 204 / 空响应容错
  const text = await r.text()
  return (text ? JSON.parse(text) : {}) as T
}

// ==================== 类型 ====================

export interface AgentInstance {
  id: number
  name: string
  display_name: string
  description: string
  api_key_masked?: string
  model: string
  system_prompt: string
  max_turns: number
  enabled: boolean
  memory_enabled: boolean
  skill_auto_learn: boolean
  scheduler_enabled: boolean
  mcp_servers: Array<Record<string, unknown>>
  workspace_root: string
  allowed_roots: string[]
  denied_patterns: string[]
  guardian_enabled: boolean
  guardian_interval: number
  autonomous_enabled: boolean
  thinking_enabled?: boolean
  reasoning_effort?: string
  // 网关秘钥绑定：主/子 Agent 各自的网关 api_keys.id + 模型名（LLM 走网关闭环）。
  main_api_key_id?: number | null
  main_model?: string
  subagent_api_key_id?: number | null
  subagent_model?: string
  user_id?: string | null
  created_at: string
  updated_at: string
  stats?: {
    conversations: number
    insights: number
    facts: number
    skills: number
    scheduled_tasks: number
  }
}

export interface CreateAgentPayload {
  name: string
  display_name?: string
  description?: string
  system_prompt?: string
  max_turns?: number
  enabled?: boolean
  memory_enabled?: boolean
  skill_auto_learn?: boolean
  scheduler_enabled?: boolean
  mcp_servers?: Array<Record<string, unknown>>
  workspace_root?: string
  allowed_roots?: string[]
  denied_patterns?: string[]
  guardian_enabled?: boolean
  guardian_interval?: number
  autonomous_enabled?: boolean
  main_api_key_id?: number | null
  main_model?: string
  subagent_api_key_id?: number | null
  subagent_model?: string
  thinking_enabled?: boolean
  reasoning_effort?: string
  mcp_user_id?: number | null
}

export type UpdateAgentPayload = Partial<Omit<CreateAgentPayload, "name">>

export interface AgentConversation {
  id: string
  title: string
  system_prompt: string
  model: string
  llm_model_id?: number | null
  /** Agent bound when the conversation was created; used to build agent submenus. */
  agent_id?: number | null
  status: string
  created_at: string
  updated_at: string
}

export interface AgentMessage {
  id: number
  conversation_id: string
  role: "user" | "assistant" | "system" | "tool"
  content: string
  tool_calls: unknown[] | null
  tool_results: unknown[] | null
  turn_number: number
  status: "pending" | "streaming" | "done" | "error"
  error: string | null
  /** 该条消息实际使用的模型；历史消息可能为空 */
  model?: string
  created_at: string
}

export type ChatMode = "chat" | "image" | "video" | "tts"

export interface ChatMediaItem {
  type: "image" | "video" | "audio"
  url?: string
  b64?: string
  mimeType?: string
}

export interface ChatSettings {
  mode: ChatMode
  model: string
  apiKeyId: number | null
  temperature: number
  maxTokens: number
  stream: boolean
  systemPrompt: string
  imageSize: string
  imageN: number
  videoSize: string
  videoSeconds: number
  ttsVoice: string
  ttsFormat: string
  ttsSpeed: number
}

/**
 * 聊天会话的默认参数。聊天页与「智能任务」快捷入口共用：快捷入口建会话时要写入
 * 完整的 chat_settings（ChatSettings 是全量字段），只覆盖用户选中的 Key/模型。
 */
export const DEFAULT_CHAT_SETTINGS: ChatSettings = {
  mode: "chat",
  model: "",
  apiKeyId: null,
  temperature: 0.7,
  maxTokens: 4096,
  stream: true,
  systemPrompt: "",
  imageSize: "1024x1024",
  imageN: 1,
  videoSize: "1280x720",
  videoSeconds: 8,
  ttsVoice: "alloy",
  ttsFormat: "mp3",
  ttsSpeed: 1.0,
}

export interface ChatConversation {
  id: string
  title: string
  system_prompt: string
  model: string
  status: string
  kind: string
  chat_settings: ChatSettings | null
  created_at: string
  updated_at: string
}

export interface ChatMessage {
  id: number
  conversation_id: string
  role: "user" | "assistant" | "system"
  content: string
  status: "pending" | "streaming" | "done" | "error"
  error: string | null
  media: ChatMediaItem[] | null
  /** 该条消息实际使用的模型；历史消息可能为空 */
  model?: string
  created_at: string
}

export interface AvailableModel {
  id: string
  object?: string
  owned_by?: string
  type?: string
  models?: string[]
  name?: string
  remark?: string
  /** 后端合成的一段说明（上下文窗口 + 能力），用于模型 ID 下方展示。 */
  description?: string
  input_modalities?: string[]
  output_modalities?: string[]
  [k: string]: unknown
}

export interface RuntimeKeyItem {
  id: number
  key_masked: string
  name: string
  vm_id: string | null
  disabled: boolean
  created_at: number | null
}

// ==================== Agent CRUD ====================

export function listAgents(): Promise<AgentInstance[]> {
  return agentFetch<AgentInstance[]>("/agents")
}

export function getAgent(agentId: number): Promise<AgentInstance> {
  return agentFetch<AgentInstance>(`/agents/${agentId}`)
}

export function createAgent(payload: CreateAgentPayload): Promise<AgentInstance> {
  return agentFetch<AgentInstance>("/agents", { method: "POST", body: JSON.stringify(payload) })
}

export function updateAgent(agentId: number, payload: UpdateAgentPayload): Promise<AgentInstance> {
  return agentFetch<AgentInstance>(`/agents/${agentId}`, { method: "PATCH", body: JSON.stringify(payload) })
}

export function deleteAgent(agentId: number): Promise<{ ok: boolean }> {
  return agentFetch<{ ok: boolean }>(`/agents/${agentId}`, { method: "DELETE" })
}

export function toggleAgent(agentId: number): Promise<{ id: number; enabled: boolean }> {
  return agentFetch<{ id: number; enabled: boolean }>(`/agents/${agentId}/toggle`, { method: "POST" })
}

// ==================== Agent 对话 ====================

export function listConversations(limit = 50): Promise<AgentConversation[]> {
  return agentFetch<AgentConversation[]>(`/conversations?limit=${limit}`)
}

export function createConversation(payload: {
  title?: string
  system_prompt?: string
  model?: string
  llm_model_id?: number | null
  agent_id?: number
  node_id?: string
}): Promise<AgentConversation> {
  return agentFetch<AgentConversation>("/conversations", { method: "POST", body: JSON.stringify(payload) })
}

export function getConversation(convId: string): Promise<{
  conversation: AgentConversation
  messages: AgentMessage[]
}> {
  return agentFetch(`/conversations/${convId}`)
}

export function deleteConversation(convId: string): Promise<{ deleted: boolean }> {
  return agentFetch(`/conversations/${convId}`, { method: "DELETE" })
}

export function updateConversation(
  convId: string,
  payload: { title?: string; system_prompt?: string; model?: string; llm_model_id?: number | null },
): Promise<AgentConversation> {
  return agentFetch<AgentConversation>(`/conversations/${convId}`, { method: "PATCH", body: JSON.stringify(payload) })
}

export function abortConversation(convId: string): Promise<{ aborted: boolean }> {
  return agentFetch(`/conversations/${convId}/abort`, { method: "POST" })
}

/**
 * 发送 Agent 消息并通过 SSE 流式接收响应。每个 SSE data 行是一个 JSON 事件。
 * 返回 fetch Response promise + abort。
 */
export function sendMessageStream(
  convId: string,
  content: string,
  maxTurns?: number,
  terminalContext?: { cwd?: string; terminal_id?: string; recent_lines?: string[] },
): { response: Promise<Response>; abort: () => void } {
  const controller = new AbortController()
  const response = fetch(`${AGENT_BASE}/conversations/${convId}/messages`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content, max_turns: maxTurns, terminal_context: terminalContext }),
    signal: controller.signal,
  })
  return { response, abort: () => controller.abort() }
}

// ==================== 节点命令审批 ====================

/** 一条挂起中的节点命令审批（后端 approval_registry 的投影）。 */
export interface NodeApproval {
  confirmation_id: string
  conversation_id: string
  node_id: string
  tool_name: string
  command: string
  command_hash: string
  requester: string | null
  created_at: number
  expires_at: number
  resolved: string | null
}

/** 批准或拒绝一条挂起的节点命令；command_hash 防止批准到被改写的命令。 */
export function resolveApproval(
  convId: string,
  confirmationId: string,
  result: "allow" | "deny",
  commandHash?: string,
): Promise<{ ok: boolean; confirmation_id: string; result: string }> {
  return agentFetch(`/conversations/${convId}/approvals/${confirmationId}`, {
    method: "POST",
    body: JSON.stringify({ result, command_hash: commandHash || "" }),
  })
}

/** 断线重连后取回仍挂起的审批。 */
export function listApprovals(convId: string): Promise<{ approvals: NodeApproval[] }> {
  return agentFetch(`/conversations/${convId}/approvals`)
}

// ==================== 聊天历史（kind='chat'）====================

export function listChatConversations(limit = 50): Promise<ChatConversation[]> {
  return agentFetch<ChatConversation[]>(`/chat/conversations?limit=${limit}`)
}

export function createChatConversation(payload: {
  title?: string
  system_prompt?: string
  model?: string
  chat_settings?: ChatSettings
}): Promise<ChatConversation> {
  return agentFetch<ChatConversation>("/chat/conversations", { method: "POST", body: JSON.stringify(payload) })
}

export function getChatConversation(convId: string): Promise<{
  conversation: ChatConversation
  messages: ChatMessage[]
}> {
  return agentFetch(`/chat/conversations/${convId}`)
}

export function deleteChatConversation(convId: string): Promise<{ deleted: boolean }> {
  return agentFetch(`/chat/conversations/${convId}`, { method: "DELETE" })
}

export function updateChatConversation(
  convId: string,
  payload: { title?: string; system_prompt?: string; model?: string; chat_settings?: ChatSettings },
): Promise<ChatConversation> {
  return agentFetch<ChatConversation>(`/chat/conversations/${convId}`, { method: "PATCH", body: JSON.stringify(payload) })
}

export function appendChatMessage(
  convId: string,
  payload: {
    role: string
    content: string
    status?: string
    error?: string | null
    media?: ChatMediaItem[] | null
    model?: string
  },
): Promise<ChatMessage> {
  return agentFetch<ChatMessage>(`/chat/conversations/${convId}/messages`, {
    method: "POST",
    body: JSON.stringify(payload),
  })
}

// ==================== 可用模型（按 api_key_id 过滤，含自定义模型）====================

export async function listChatModels(apiKeyId: number): Promise<AvailableModel[]> {
  const data = await agentFetch<{ object: string; data: AvailableModel[] }>(
    `/chat/models?api_key_id=${apiKeyId}`,
  )
  return data.data || []
}

// ==================== 聊天发送（服务端调主链路，前端只传 api_key_id）====================

/**
 * 文本对话流式发送。前端传 api_key_id（整数），不碰明文 key。
 * 返回 fetch Response promise + abort，SSE 与 OpenAI /v1/chat/completions 一致。
 */
export function chatSendStream(payload: {
  api_key_id: number
  model: string
  messages: Array<{ role: string; content: string }>
  temperature?: number
  max_tokens?: number
}): { response: Promise<Response>; abort: () => void } {
  const controller = new AbortController()
  const response = fetch(`${AGENT_BASE}/chat/send`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...payload, stream: true }),
    signal: controller.signal,
  })
  return { response, abort: () => controller.abort() }
}

/** 非流式文本对话（一次性 JSON）。 */
export function chatSendOnce(payload: {
  api_key_id: number
  model: string
  messages: Array<{ role: string; content: string }>
  temperature?: number
  max_tokens?: number
}): Promise<Record<string, unknown>> {
  return agentFetch("/chat/send", {
    method: "POST",
    body: JSON.stringify({ ...payload, stream: false }),
  })
}

/** 图片 / 视频 / 语音生成。 */
export function chatMedia(payload: {
  api_key_id: number
  mode: "image" | "video" | "tts"
  model: string
  prompt?: string
  input?: string
  size?: string
  n?: number
  seconds?: number
  voice?: string
  response_format?: string
  speed?: number
}): Promise<Record<string, unknown>> {
  return agentFetch("/chat/media", { method: "POST", body: JSON.stringify(payload) })
}

// ==================== 用户 LLM 模型（Agent 用，供 Agent 管理选模型）====================
// 复用 admin 的 /agent/llm-models（enabled_only）；用户侧 Agent 管理用它选主/子模型。

export interface LlmModelOption {
  id: number
  llm_config_id: number
  model_name: string
  display_name?: string
  enabled: boolean
  config_name?: string
  config_enabled?: boolean
}

export function listLlmModels(enabledOnly = true): Promise<LlmModelOption[]> {
  return agentFetch<LlmModelOption[]>(`/llm-models?enabled_only=${enabledOnly}`)
}

// ==================== Agent 可挂载的 MCP 服务（按来源分组）====================

export type AvailableMcpSource = "builtin" | "admin" | "upstream"

export interface AvailableMcpItem {
  id: number
  name: string
  display_name: string
  source: AvailableMcpSource
  kind: string
  tool_count: number
  enabled: boolean
  description: string
}

export interface AvailableMcpResponse {
  builtin: AvailableMcpItem[]
  admin: AvailableMcpItem[]
  upstream: AvailableMcpItem[]
}

export function listAvailableMcp(): Promise<AvailableMcpResponse> {
  return agentFetch<AvailableMcpResponse>("/available-mcp")
}

// ==================== 可用 API Key（只返回 id + 脱敏，供选择器）====================
// 复用 monkeycode 已有端点 /api/v1/users/model-gateway/runtime-keys。

export async function listRuntimeKeys(): Promise<RuntimeKeyItem[]> {
  const r = await fetch("/api/v1/users/model-gateway/runtime-keys", {
    credentials: "include",
    headers: { "Content-Type": "application/json" },
  })
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  const data = await r.json()
  return Array.isArray(data) ? data : data?.data || data?.rows || []
}

// 平台代配的系统 Key（user_id 为 NULL，靠分组绑定授权给成员使用）。这些 Key
// 不属于个人，故不在 runtime-keys（WHERE user_id=? ）里，需单独拉取后并入选择器。
export async function listSystemKeys(): Promise<RuntimeKeyItem[]> {
  const r = await fetch("/api/v1/users/model-gateway/system-keys", {
    credentials: "include",
    headers: { "Content-Type": "application/json" },
  })
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  const data = await r.json()
  const rows: Array<Record<string, unknown>> = Array.isArray(data) ? data : data?.data || data?.rows || []
  // SystemKeyItem 只有 id/key_masked/name/disabled，补齐 RuntimeKeyItem 缺省字段。
  return rows.map((row) => ({
    id: Number(row.id),
    key_masked: String(row.key_masked ?? ""),
    name: String(row.name ?? ""),
    vm_id: null,
    disabled: Boolean(row.disabled),
    created_at: null,
  }))
}

// 选择器可用的全部 Key：自有 runtime key + 分组授权的系统 key（按 id 去重）。
export async function listUsableKeys(): Promise<RuntimeKeyItem[]> {
  const [own, system] = await Promise.all([
    listRuntimeKeys().catch(() => [] as RuntimeKeyItem[]),
    listSystemKeys().catch(() => [] as RuntimeKeyItem[]),
  ])
  const byId = new Map<number, RuntimeKeyItem>()
  for (const k of [...own, ...system]) {
    if (!byId.has(k.id)) byId.set(k.id, k)
  }
  return Array.from(byId.values())
}
