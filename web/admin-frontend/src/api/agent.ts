import { agentRequest, getToken, getAgentBaseURL } from "./client";

// ==================== Agent 实例类型 ====================

export interface AgentLlmRoleMapping {
  llm_model_id: number | null;
  model_name?: string | null;
  llm_config_id?: number | null;
  config_name?: string | null;
  model_enabled?: boolean | null;
  config_enabled?: boolean | null;
}

export interface AgentInstance {
  id: number;
  name: string;
  display_name: string;
  description: string;
  api_key_masked: string;
  model: string;
  system_prompt: string;
  max_turns: number;
  enabled: boolean;
  memory_enabled: boolean;
  skill_auto_learn: boolean;
  scheduler_enabled: boolean;
  mcp_servers: Array<Record<string, unknown>>;
  workspace_root: string;
  allowed_roots: string[];
  denied_patterns: string[];
  guardian_enabled: boolean;
  guardian_interval: number;
  autonomous_enabled: boolean;
  llm_config_id: number | null;
  main_llm_model_id?: number | null;
  subagent_llm_model_id?: number | null;
  thinking_enabled?: boolean;
  reasoning_effort?: string;
  mcp_user_id?: number | null;
  llm_role_mappings?: Record<string, AgentLlmRoleMapping>;
  created_at: string;
  updated_at: string;
  stats?: {
    conversations: number;
    insights: number;
    facts: number;
    skills: number;
    scheduled_tasks: number;
  };
}

export interface CreateAgentPayload {
  name: string;
  display_name?: string;
  description?: string;
  api_key: string;
  model: string;
  system_prompt?: string;
  max_turns?: number;
  enabled?: boolean;
  memory_enabled?: boolean;
  skill_auto_learn?: boolean;
  scheduler_enabled?: boolean;
  mcp_servers?: Array<Record<string, unknown>>;
  workspace_root?: string;
  allowed_roots?: string[];
  denied_patterns?: string[];
  guardian_enabled?: boolean;
  guardian_interval?: number;
  autonomous_enabled?: boolean;
  llm_config_id?: number | null;
  main_llm_model_id?: number | null;
  subagent_llm_model_id?: number | null;
  thinking_enabled?: boolean;
  reasoning_effort?: string;
  mcp_user_id?: number | null;
}

export type UpdateAgentPayload = Partial<Omit<CreateAgentPayload, "name">>;

// ==================== Agent 实例 API ====================

export async function listAgents(): Promise<AgentInstance[]> {
  const { data } = await agentRequest.get("/agent/agents");
  return data;
}

export async function getAgent(agentId: number): Promise<AgentInstance> {
  const { data } = await agentRequest.get(`/agent/agents/${agentId}`);
  return data;
}

export async function createAgent(payload: CreateAgentPayload): Promise<AgentInstance> {
  const { data } = await agentRequest.post("/agent/agents", payload);
  return data;
}

export async function updateAgent(agentId: number, payload: UpdateAgentPayload): Promise<AgentInstance> {
  const { data } = await agentRequest.patch(`/agent/agents/${agentId}`, payload);
  return data;
}

export async function deleteAgent(agentId: number): Promise<void> {
  await agentRequest.delete(`/agent/agents/${agentId}`);
}

export async function toggleAgent(agentId: number): Promise<{ id: number; enabled: boolean }> {
  const { data } = await agentRequest.post(`/agent/agents/${agentId}/toggle`);
  return data;
}

// ==================== 类型定义 ====================

export interface AgentConversation {
  id: string;
  title: string;
  system_prompt: string;
  model: string;
  llm_model_id?: number | null;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface AgentMessage {
  id: number;
  conversation_id: string;
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  tool_calls: unknown[] | null;
  tool_results: unknown[] | null;
  turn_number: number;
  status: "pending" | "streaming" | "done" | "error";
  error: string | null;
  created_at: string;
}

export interface ScheduledTask {
  id: number;
  name: string;
  cron_expression: string;
  task_prompt: string;
  skill_id: number | null;
  enabled: boolean;
  last_run_at: string | null;
  next_run_at: string | null;
  last_result: string | null;
  created_at: string;
}

// ==================== 对话 API ====================

export async function listConversations(limit = 50): Promise<AgentConversation[]> {
  const { data } = await agentRequest.get("/agent/conversations", { params: { limit } });
  return data;
}

export async function createConversation(payload: {
  title?: string;
  system_prompt?: string;
  model?: string;
  llm_model_id?: number | null;
  agent_id?: number;
}): Promise<AgentConversation> {
  const { data } = await agentRequest.post("/agent/conversations", payload);
  return data;
}

export async function getConversation(convId: string): Promise<{
  conversation: AgentConversation;
  messages: AgentMessage[];
}> {
  const { data } = await agentRequest.get(`/agent/conversations/${convId}`);
  return data;
}

export async function deleteConversation(convId: string): Promise<void> {
  await agentRequest.delete(`/agent/conversations/${convId}`);
}

export async function updateConversation(
  convId: string,
  payload: { title?: string; system_prompt?: string; model?: string; llm_model_id?: number | null },
): Promise<AgentConversation> {
  const { data } = await agentRequest.patch(`/agent/conversations/${convId}`, payload);
  return data;
}

export async function abortConversation(convId: string): Promise<void> {
  await agentRequest.post(`/agent/conversations/${convId}/abort`);
}

/**
 * 发送消息并通过 SSE 流式接收 Agent 响应。
 * 返回一个 ReadableStream 读取器，每个 SSE data 行是一个 JSON 事件。
 */
export function sendMessageStream(
  convId: string,
  content: string,
  maxTurns?: number,
): { response: Promise<Response>; abort: () => void } {
  const controller = new AbortController();
  const token = getToken();
  const headers: HeadersInit = { "Content-Type": "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const response = fetch(`${getAgentBaseURL()}/agent/conversations/${convId}/messages`, {
    method: "POST",
    headers,
    body: JSON.stringify({ content, max_turns: maxTurns }),
    signal: controller.signal,
  });

  return { response, abort: () => controller.abort() };
}

// ==================== 定时任务 API ====================

export async function listScheduledTasks(): Promise<ScheduledTask[]> {
  const { data } = await agentRequest.get("/agent/scheduled-tasks");
  return data;
}

export async function createScheduledTask(payload: {
  name: string;
  cron_expression: string;
  task_prompt: string;
  skill_id?: number;
  enabled?: boolean;
}): Promise<{ id: number }> {
  const { data } = await agentRequest.post("/agent/scheduled-tasks", payload);
  return data;
}

export async function updateScheduledTask(
  jobId: number,
  payload: { name?: string; cron_expression?: string; task_prompt?: string; enabled?: boolean },
): Promise<ScheduledTask> {
  const { data } = await agentRequest.patch(`/agent/scheduled-tasks/${jobId}`, payload);
  return data;
}

export async function deleteScheduledTask(jobId: number): Promise<void> {
  await agentRequest.delete(`/agent/scheduled-tasks/${jobId}`);
}

export async function runScheduledTask(jobId: number): Promise<void> {
  await agentRequest.post(`/agent/scheduled-tasks/${jobId}/run`);
}

export async function toggleScheduledTask(jobId: number): Promise<{ id: number; enabled: boolean }> {
  const { data } = await agentRequest.post(`/agent/scheduled-tasks/${jobId}/toggle`);
  return data;
}
