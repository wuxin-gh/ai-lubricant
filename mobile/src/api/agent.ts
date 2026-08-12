/**
 * Agent / 聊天 API 客户端 —— 与 Web 端 `user-frontend/src/api/agentClient.ts` 同构。
 *
 * 直连后端 `/agent/*` 路由，用 monkeycode C 端 session cookie 鉴权
 * （`credentials: 'include'`）。这些路由返回**裸 JSON**（不是 `{code,message,data}`
 * 信封），所以不走 `client.ts` 的 `request()` —— 那层会按信封语义处理。这里照 Web 的
 * `agentFetch` 写法：!ok 时读 `detail`/`message` 抛错；成功时空响应容错。
 *
 * 唯一比 Web 多的一点：测试环境的 HTTP Basic Auth 头（authHeaders()），Web 同源不需要。
 */
import { ApiError, authHeaders, getBaseUrl } from './client';
import { IncrementalSseParser } from './sse';

/** 与 Web agentFetch 等价：裸 JSON + cookie 鉴权 + detail 错误提取。 */
async function agentFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const url = `${getBaseUrl()}/agent${path}`;
  let r: Response;
  try {
    r = await fetch(url, {
      ...init,
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', ...authHeaders(), ...(init?.headers || {}) },
    });
  } catch (e) {
    throw new ApiError((e as Error)?.message || '网络错误');
  }
  if (!r.ok) {
    let detail = `HTTP ${r.status}`;
    try {
      const data = (await r.json()) as { detail?: string; message?: string };
      detail = data?.detail || data?.message || detail;
    } catch {
      /* 解析失败保留默认 detail */
    }
    throw new ApiError(detail, undefined, r.status);
  }
  // 204 / 空响应容错（与 Web 一致）
  const text = await r.text();
  return (text ? JSON.parse(text) : {}) as T;
}

// ==================== 类型（对齐 Web agentClient） ====================

export interface AgentDef {
  id: number;
  name?: string;
  display_name?: string;
  description?: string;
  enabled?: boolean;
  system_prompt?: string;
  max_turns?: number;
  memory_enabled?: boolean;
  skill_auto_learn?: boolean;
  scheduler_enabled?: boolean;
  workspace_root?: string;
  allowed_roots?: string[];
  denied_patterns?: string[];
  guardian_enabled?: boolean;
  guardian_interval?: number;
  autonomous_enabled?: boolean;
  thinking_enabled?: boolean;
  reasoning_effort?: string;
  main_api_key_id?: number | null;
  main_model?: string;
  subagent_api_key_id?: number | null;
  subagent_model?: string;
  mcp_user_id?: number | null;
  model?: string;
  user_id?: string | null;
}

export interface AgentConversation {
  id: string;
  title?: string;
  system_prompt?: string;
  model?: string;
  agent_id?: number | null;
  status?: string;
  created_at?: string;
  updated_at?: string;
}

/** 落库消息（与 SSE 事件不同：历史回放用这个）。 */
export interface AgentStoredMessage {
  id: number | string;
  conversation_id?: string;
  role: 'user' | 'assistant' | 'system' | 'tool';
  content?: string;
  tool_calls?: { name?: string; args?: unknown; status?: string }[] | string | null;
  tool_results?: unknown[] | string | null;
  turn_number?: number;
  status?: 'pending' | 'streaming' | 'done' | 'error';
  error?: string | null;
  created_at?: string;
}

/** 聊天会话（kind='chat'，与 Agent 会话隔离）。 */
export interface ChatConversation {
  id: string;
  title?: string;
  system_prompt?: string;
  model?: string;
  status?: string;
  kind?: string;
  chat_settings?: Record<string, unknown> | null;
  created_at?: string;
  updated_at?: string;
}

export interface ChatStoredMessage {
  id: number | string;
  conversation_id?: string;
  role: 'user' | 'assistant' | 'system';
  content?: string;
  status?: 'pending' | 'streaming' | 'done' | 'error';
  error?: string | null;
  media?: { type: string; url?: string; b64?: string; mimeType?: string }[] | null;
  created_at?: string;
}

/** 可用网关 Key（聊天发送必须带 api_key_id）。 */
export interface RuntimeKeyItem {
  id: number;
  key_masked: string;
  name: string;
  vm_id: string | null;
  disabled: boolean;
  created_at: number | null;
}

export interface AvailableModel {
  id: string;
  name?: string;
  remark?: string;
  description?: string;
  [k: string]: unknown;
}

// ==================== Agent 定义 ====================

export function listAgents(): Promise<AgentDef[]> {
  return agentFetch<AgentDef[]>('/agents');
}

export interface AgentPayload {
  name: string;
  display_name?: string;
  description?: string;
  system_prompt?: string;
  max_turns?: number;
  enabled?: boolean;
  memory_enabled?: boolean;
  skill_auto_learn?: boolean;
  scheduler_enabled?: boolean;
  workspace_root?: string;
  allowed_roots?: string[];
  denied_patterns?: string[];
  guardian_enabled?: boolean;
  guardian_interval?: number;
  autonomous_enabled?: boolean;
  thinking_enabled?: boolean;
  reasoning_effort?: string;
  main_api_key_id?: number | null;
  main_model?: string;
  subagent_api_key_id?: number | null;
  subagent_model?: string;
  mcp_user_id?: number | null;
}

export function getAgent(id: number): Promise<AgentDef> { return agentFetch(`/agents/${id}`); }
export function createAgent(payload: AgentPayload): Promise<AgentDef> { return agentFetch('/agents', { method: 'POST', body: JSON.stringify(payload) }); }
export function updateAgent(id: number, payload: Partial<Omit<AgentPayload, 'name'>>): Promise<AgentDef> { return agentFetch(`/agents/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }); }
export function deleteAgent(id: number): Promise<{ ok?: boolean }> { return agentFetch(`/agents/${id}`, { method: 'DELETE' }); }
export function toggleAgent(id: number): Promise<{ id: number; enabled: boolean }> { return agentFetch(`/agents/${id}/toggle`, { method: 'POST' }); }

// ==================== Agent 对话（kind='agent'，跑 agent loop） ====================

export function listAgentConversations(limit = 50): Promise<AgentConversation[]> {
  return agentFetch<AgentConversation[]>(`/conversations?limit=${limit}`);
}

export function getAgentConversation(convId: string): Promise<{
  conversation: AgentConversation;
  messages: AgentStoredMessage[];
}> {
  return agentFetch(`/conversations/${convId}`);
}

export function createAgentConversation(payload: {
  title?: string;
  system_prompt?: string;
  model?: string;
  agent_id?: number | null;
}): Promise<AgentConversation> {
  return agentFetch<AgentConversation>('/conversations', { method: 'POST', body: JSON.stringify(payload) });
}

export function deleteAgentConversation(convId: string): Promise<{ deleted: boolean }> {
  return agentFetch(`/conversations/${convId}`, { method: 'DELETE' });
}

export function abortAgentConversation(convId: string): Promise<{ aborted: boolean }> {
  return agentFetch(`/conversations/${convId}/abort`, { method: 'POST' });
}

// ==================== 聊天历史（kind='chat'，纯 LLM 对话） ====================

export function listChatConversations(limit = 50): Promise<ChatConversation[]> {
  return agentFetch<ChatConversation[]>(`/chat/conversations?limit=${limit}`);
}

export function getChatConversation(convId: string): Promise<{
  conversation: ChatConversation;
  messages: ChatStoredMessage[];
}> {
  return agentFetch(`/chat/conversations/${convId}`);
}

export function createChatConversation(payload: {
  title?: string;
  system_prompt?: string;
  model?: string;
  chat_settings?: Record<string, unknown>;
}): Promise<ChatConversation> {
  return agentFetch<ChatConversation>('/chat/conversations', { method: 'POST', body: JSON.stringify(payload) });
}

export function deleteChatConversation(convId: string): Promise<{ deleted: boolean }> {
  return agentFetch(`/chat/conversations/${convId}`, { method: 'DELETE' });
}

export function updateChatConversation(
  convId: string,
  payload: { title?: string; system_prompt?: string; model?: string; chat_settings?: Record<string, unknown> },
): Promise<ChatConversation> {
  return agentFetch(`/chat/conversations/${convId}`, { method: 'PATCH', body: JSON.stringify(payload) });
}

/** 追加一条聊天消息到历史（发送流本身不落库，前端收完后补写）。 */
export function appendChatMessage(
  convId: string,
  payload: { role: string; content: string; status?: string; error?: string | null },
): Promise<ChatStoredMessage> {
  return agentFetch<ChatStoredMessage>(`/chat/conversations/${convId}/messages`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

/** 该 Key 下可用模型（含自定义模型）。 */
export async function listChatModels(apiKeyId: number): Promise<AvailableModel[]> {
  const data = await agentFetch<{ object?: string; data?: AvailableModel[] }>(`/chat/models?api_key_id=${apiKeyId}`);
  return data.data || [];
}

// ==================== 流式发送 ====================

/** agent_runner_loop 通过 SSE 吐出的事件（见 agent/agent_loop.py 的 on_event）。 */
export interface AgentStreamEvent {
  type:
    | 'turn_start'
    | 'turn_end'
    | 'content'
    | 'tool_call'
    | 'tool_result'
    | 'done'
    | 'retry'
    | 'question'
    | 'error'
    | string;
  text?: string;
  name?: string;
  args?: unknown;
  data?: unknown;
  index?: number;
  id?: string;
  turn?: number;
  message?: string;
  usage?: Record<string, unknown>;
  [k: string]: unknown;
}

export interface SendMessageHandle {
  /** 流结束（正常收完或被 abort）后 resolve。 */
  done: Promise<void>;
  /** 断开本地读取（不等于服务端停止，服务端需另调 abortAgentConversation）。 */
  cancel: () => void;
}

/**
 * Agent 发消息 + SSE 流式接收。与 Web `sendMessageStream` 同构：
 * POST /agent/conversations/{id}/messages，返回 text/event-stream。
 * 唯一差别：Web 把 Response 交回上层自行读流；移动端在这里读完并逐帧回调，
 * 因为上层 hook 不想关心 ReadableStream。
 *
 * 注意这里仍用全局 fetch（不是 expo/fetch）—— 与 Web 同一个 fetch，行为一致，
 * 避免 cookie jar 不共享导致的 401。
 */
export function sendAgentMessage(
  convId: string,
  content: string,
  onEvent: (event: AgentStreamEvent) => void,
  opts: { maxTurns?: number } = {},
): SendMessageHandle {
  const controller = new AbortController();

  const done = (async () => {
    let res: Response;
    try {
      res = await fetch(`${getBaseUrl()}/agent/conversations/${convId}/messages`, {
        method: 'POST',
        credentials: 'include',
        headers: { ...authHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ content, max_turns: opts.maxTurns }),
        signal: controller.signal,
      });
    } catch (e) {
      if (controller.signal.aborted) return;
      throw new ApiError((e as Error)?.message || '网络错误');
    }

    if (!res.status || !res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const data = (await res.json()) as { detail?: string; message?: string };
        detail = data?.detail || data?.message || detail;
      } catch {
        /* ignore */
      }
      throw new ApiError(detail, undefined, res.status);
    }

    const body = res.body;
    if (!body) throw new ApiError('当前环境不支持流式响应');

    const reader = body.getReader();
    const decoder = new TextDecoder();
    const parser = new IncrementalSseParser(({ data }) => {
      try {
        onEvent(JSON.parse(data) as AgentStreamEvent);
      } catch {
        /* 跳过坏帧，不中断整条流 */
      }
    });
    try {
      for (;;) {
        const { done: eof, value } = await reader.read();
        if (eof) break;
        parser.push(decoder.decode(value, { stream: true }));
      }
      parser.push(decoder.decode());
      parser.finish();
    } finally {
      reader.cancel().catch(() => undefined);
    }
  })();

  return { done, cancel: () => controller.abort() };
}

// ==================== 聊天流式发送（OpenAI 兼容 SSE） ====================

export interface ChatSendHandle {
  /** 流结束（收到 [DONE] 或被 abort）后 resolve。 */
  done: Promise<void>;
  /** 断开本地读取。 */
  cancel: () => void;
}

/**
 * 聊天文本对话流式发送：POST /agent/chat/send，stream=true。
 * 与 Web chatSendStream 同构，但移动端在这里读完流并逐增量回调。
 * 输出是 OpenAI /v1/chat/completions 的 SSE：每帧 `data: {json}`，结尾 `data: [DONE]`。
 * 增量文本在 `choices[0].delta.content`。
 */
export function chatSendOnce(
  payload: { api_key_id: number; model: string; messages: Array<{ role: string; content: string }>; temperature?: number; max_tokens?: number },
): Promise<Record<string, unknown>> {
  return agentFetch('/chat/send', { method: 'POST', body: JSON.stringify({ ...payload, stream: false }) });
}

export function chatSendStream(
  payload: { api_key_id: number; model: string; messages: Array<{ role: string; content: string }>; temperature?: number; max_tokens?: number },
  onDelta: (text: string) => void,
): ChatSendHandle {
  const controller = new AbortController();

  const done = (async () => {
    let res: Response;
    try {
      res = await fetch(`${getBaseUrl()}/agent/chat/send`, {
        method: 'POST',
        credentials: 'include',
        headers: { ...authHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, stream: true }),
        signal: controller.signal,
      });
    } catch (e) {
      if (controller.signal.aborted) return;
      throw new ApiError((e as Error)?.message || '网络错误');
    }

    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const data = (await res.json()) as { detail?: string; message?: string; error?: { message?: string } };
        detail = data?.detail || data?.message || data?.error?.message || detail;
      } catch {
        /* ignore */
      }
      throw new ApiError(detail, undefined, res.status);
    }

    const body = res.body;
    if (!body) throw new ApiError('当前环境不支持流式响应');

    const reader = body.getReader();
    const decoder = new TextDecoder();
    let streamDone = false;
    const parser = new IncrementalSseParser(({ data }) => {
      if (data === '[DONE]') {
        streamDone = true;
        parser.stop();
        return;
      }
      try {
        const chunk = JSON.parse(data) as { choices?: Array<{ delta?: { content?: string } }> };
        const text = chunk?.choices?.[0]?.delta?.content;
        if (typeof text === 'string' && text) onDelta(text);
      } catch {
        /* 跳过坏帧 */
      }
    });
    try {
      for (;;) {
        const { done: eof, value } = await reader.read();
        if (eof || streamDone) break;
        parser.push(decoder.decode(value, { stream: true }));
      }
      if (!streamDone) {
        parser.push(decoder.decode());
        parser.finish();
      }
    } finally {
      reader.cancel().catch(() => undefined);
    }
  })();

  return { done, cancel: () => controller.abort() };
}

/** 可用网关 Key：自有 runtime key + 分组授权的系统 key（与 Web listUsableKeys 同构）。 */
export async function listUsableKeys(): Promise<RuntimeKeyItem[]> {
  const pull = async (path: string): Promise<Record<string, unknown>[]> => {
    const r = await fetch(`${getBaseUrl()}${path}`, {
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
    });
    if (!r.ok) throw new ApiError(`HTTP ${r.status}`, undefined, r.status);
    const data = await r.json();
    return Array.isArray(data) ? data : (data?.data ?? data?.rows ?? []);
  };
  const [own, system] = await Promise.all([
    pull('/api/v1/users/model-gateway/runtime-keys').catch(() => [] as Record<string, unknown>[]),
    pull('/api/v1/users/model-gateway/system-keys').catch(() => [] as Record<string, unknown>[]),
  ]);
  const byId = new Map<number, RuntimeKeyItem>();
  for (const row of [...own, ...system]) {
    const id = Number(row.id);
    if (byId.has(id)) continue;
    byId.set(id, {
      id,
      key_masked: String(row.key_masked ?? ''),
      name: String(row.name ?? ''),
      vm_id: (row.vm_id as string | null) ?? null,
      disabled: Boolean(row.disabled),
      created_at: (row.created_at as number | null) ?? null,
    });
  }
  return Array.from(byId.values());
}
