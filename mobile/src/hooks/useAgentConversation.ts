/**
 * Agent 对话状态：历史回放 + SSE 增量。
 *
 * 复用 `messages/handler` 的 ChatMessage 类型，这样 `components/StreamBlocks` 里现成的
 * 气泡/思考块/工具卡渲染可以直接用（那套原本是给任务 ACP 流写的，消息形状通用）。
 * Agent 侧事件来自 `agent/agent_loop.py` 的 on_event：content / tool_call / tool_result /
 * turn_* / done / retry / error。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  abortAgentConversation,
  getAgentConversation,
  sendAgentMessage,
  type AgentConversation,
  type AgentStoredMessage,
  type AgentStreamEvent,
  type SendMessageHandle,
} from '@/api/agent';
import { ApiError } from '@/api/client';
import type { ChatMessage } from '@/messages/handler';

let seq = 0;
const nextId = () => `a${(seq += 1)}`;

/** 工具结果转成可读文本（后端 data 可能是任意结构）。 */
function resultText(data: unknown): string {
  if (data == null) return '';
  if (typeof data === 'string') return data;
  try {
    return JSON.stringify(data, null, 2);
  } catch {
    return String(data);
  }
}

/** ClickHouse JSON 字段在不同驱动版本下可能是数组或 JSON 文本，统一归一后再渲染。 */
function asArray(value: unknown): unknown[] {
  if (Array.isArray(value)) return value;
  if (typeof value === 'string' && value.trim()) {
    try { const parsed = JSON.parse(value); return Array.isArray(parsed) ? parsed : []; } catch { return []; }
  }
  return [];
}

/** 落库的历史消息 → 渲染用消息列表。 */
function historyToMessages(stored: AgentStoredMessage[]): ChatMessage[] {
  const out: ChatMessage[] = [];
  for (const m of stored) {
    if (m.role === 'user') {
      if (m.content) out.push({ id: nextId(), kind: 'user', text: m.content });
      continue;
    }
    if (m.role === 'system') continue; // system prompt 不展示
    // assistant：先放工具调用（执行顺序在正文之前），再放正文
    const calls = asArray(m.tool_calls) as Array<{ name?: string; args?: unknown; status?: string }>;
    const results = asArray(m.tool_results);
    calls.forEach((c, i) => {
      out.push({
        id: nextId(),
        kind: 'tool',
        toolCallId: `${m.id}-${i}`,
        title: c.name || '工具调用',
        status: c.status === 'done' ? 'completed' : c.status,
        rawInput: c.args,
        rawOutput: results[i],
      });
    });
    if (m.content) out.push({ id: nextId(), kind: 'agent', text: m.content });
    if (m.status === 'error' && m.error) out.push({ id: nextId(), kind: 'error', text: m.error });
  }
  return out;
}

export interface AgentConversationState {
  conversation: AgentConversation | null;
  messages: ChatMessage[];
  loading: boolean;
  /** 正在跑一轮（SSE 未结束） */
  streaming: boolean;
  error: string;
  send: (text: string) => void;
  abort: () => void;
  reload: () => Promise<void>;
}

export function useAgentConversation(convId: string | undefined): AgentConversationState {
  const [conversation, setConversation] = useState<AgentConversation | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loading, setLoading] = useState(true);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState('');
  const handleRef = useRef<SendMessageHandle | null>(null);
  // 本轮 tool_call 的下标 → 消息 id，用于把 tool_result 回填到对应工具卡。
  const toolIdxRef = useRef<Map<number, string>>(new Map());

  const reload = useCallback(async () => {
    if (!convId) return;
    try {
      const raw = await getAgentConversation(convId);
      const conv = raw?.conversation ?? ((raw as unknown as AgentConversation)?.id ? raw as unknown as AgentConversation : null);
      const stored = Array.isArray(raw?.messages) ? raw.messages : [];
      if (!conv) throw new ApiError('对话不存在或无权访问');
      setConversation(conv);
      setMessages(historyToMessages(stored));
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error)?.message || '加载对话失败');
    } finally {
      setLoading(false);
    }
  }, [convId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  // 离开页面时只断开本地读取；服务端那一轮继续跑，回来 reload 能看到完整结果。
  useEffect(() => () => handleRef.current?.cancel(), []);

  const applyEvent = useCallback((ev: AgentStreamEvent) => {
    setMessages((prev) => {
      switch (ev.type) {
        case 'content': {
          const text = typeof ev.text === 'string' ? ev.text : '';
          if (!text) return prev;
          const last = prev[prev.length - 1];
          // 增量拼接必须换新对象，否则 React.memo 比较不出文本增长。
          if (last?.kind === 'agent') return [...prev.slice(0, -1), { ...last, text: last.text + text }];
          return [...prev, { id: nextId(), kind: 'agent', text }];
        }
        case 'tool_call': {
          const id = nextId();
          if (typeof ev.index === 'number') toolIdxRef.current.set(ev.index, id);
          return [
            ...prev,
            {
              id,
              kind: 'tool',
              toolCallId: id,
              title: ev.name || '工具调用',
              status: 'in_progress',
              rawInput: ev.args,
            },
          ];
        }
        case 'tool_result': {
          const id = typeof ev.index === 'number' ? toolIdxRef.current.get(ev.index) : undefined;
          if (!id) return prev;
          return prev.map((m) =>
            m.id === id && m.kind === 'tool'
              ? { ...m, status: 'completed', rawOutput: ev.data, content: resultText(ev.data) }
              : m,
          );
        }
        case 'retry': {
          const msg = ev.message ? `模型调用失败，正在重试：${ev.message}` : '模型调用失败，正在重试';
          return [...prev, { id: nextId(), kind: 'system', text: msg }];
        }
        case 'error':
          return [...prev, { id: nextId(), kind: 'error', text: String(ev.message || '执行出错') }];
        default:
          return prev; // turn_start / turn_end / done / question 暂不单独渲染
      }
    });
  }, []);

  const send = useCallback(
    (text: string) => {
      const content = text.trim();
      if (!convId || !content || streaming) return;
      setError('');
      setMessages((prev) => [...prev, { id: nextId(), kind: 'user', text: content }]);
      setStreaming(true);
      toolIdxRef.current.clear();

      const handle = sendAgentMessage(convId, content, applyEvent);
      handleRef.current = handle;
      handle.done
        .catch((e) => setError(e instanceof ApiError ? e.message : '发送失败'))
        .finally(() => {
          handleRef.current = null;
          setStreaming(false);
          // 流里未落库的收尾状态（标题、最终内容）以服务端为准。
          void reload();
        });
    },
    [convId, streaming, applyEvent, reload],
  );

  const abort = useCallback(() => {
    if (!convId) return;
    handleRef.current?.cancel();
    handleRef.current = null;
    setStreaming(false);
    abortAgentConversation(convId).catch(() => undefined);
  }, [convId]);

  return { conversation, messages, loading, streaming, error, send, abort, reload };
}
