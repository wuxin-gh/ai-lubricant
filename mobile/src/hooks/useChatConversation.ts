/**
 * 聊天会话状态：历史回放 + OpenAI 兼容 SSE 流式收发。
 *
 * 与 Agent 会话（useAgentConversation，跑 agent loop 带工具调用）不同：聊天是纯 LLM
 * 文本对话，走 /agent/chat/* 接口。历史只存 user/assistant 文本，没有工具卡。
 *
 * 发送流程：先 POST /agent/chat/conversations/{id}/messages 把 user 消息落库，
 * 再 POST /agent/chat/send 流式拿 assistant 回复，收完后把 assistant 文本落库。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  appendChatMessage,
  chatSendOnce,
  chatSendStream,
  createChatConversation,
  getChatConversation,
  listChatConversations,
  listChatModels,
  listUsableKeys,
  updateChatConversation,
  type AvailableModel,
  type ChatConversation,
  type ChatStoredMessage,
  type RuntimeKeyItem,
} from '@/api/agent';
import { ApiError } from '@/api/client';
import type { ChatMessage } from '@/messages/handler';

let seq = 0;
const nextId = () => `c${(seq += 1)}`;

/** 落库历史 → 渲染消息。聊天只关心 user/assistant 文本与错误。 */
function historyToMessages(stored: ChatStoredMessage[]): ChatMessage[] {
  return stored
    .filter((m) => m.role === 'user' || m.role === 'assistant')
    .map((m) => {
      if (m.role === 'user') return { id: nextId(), kind: 'user' as const, text: m.content || '' };
      if (m.status === 'error') return { id: nextId(), kind: 'error' as const, text: m.error || m.content || '出错' };
      return { id: nextId(), kind: 'agent' as const, text: m.content || '' };
    });
}

export interface UseChatOptions {
  /** 新建会话需要的默认参数：选中的 key / 模型。 */
  apiKeyId: number | null;
  model: string;
}

export interface ChatConversationState {
  conversation: ChatConversation | null;
  messages: ChatMessage[];
  loading: boolean;
  streaming: boolean;
  error: string;
  send: (text: string) => void;
  abort: () => void;
  reload: () => Promise<void>;
  updateContext: (patch: { system_prompt?: string; model?: string; chat_settings?: Record<string, unknown> }) => Promise<void>;
}

export function useChatConversation(
  convId: string | undefined,
  opts: UseChatOptions,
): ChatConversationState {
  const [conversation, setConversation] = useState<ChatConversation | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [loading, setLoading] = useState(true);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState('');
  const sendHandleRef = useRef<{ cancel: () => void } | null>(null);
  const optsRef = useRef(opts);
  optsRef.current = opts;

  const reload = useCallback(async () => {
    if (!convId) return;
    try {
      const { conversation: conv, messages: stored } = await getChatConversation(convId);
      setConversation(conv);
      setMessages(historyToMessages(stored));
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载对话失败');
    } finally {
      setLoading(false);
    }
  }, [convId]);

  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => () => sendHandleRef.current?.cancel(), []);

  const send = useCallback(
    (text: string) => {
      const content = text.trim();
      if (!convId || !content || streaming) return;
      const { apiKeyId, model } = optsRef.current;
      if (!apiKeyId || !model) {
        setError('请先选择 API Key 和模型');
        return;
      }
      setError('');
      setStreaming(true);

      // 乐观插入用户消息 + 空 assistant 占位。
      const userMsg: ChatMessage = { id: nextId(), kind: 'user', text: content };
      const assistantId = nextId();
      const assistantMsg: ChatMessage = { id: assistantId, kind: 'agent', text: '' };
      setMessages((prev) => [...prev, userMsg, assistantMsg]);

      // 落库 user 消息（失败不阻塞流，历史最终以 reload 为准）。
      void appendChatMessage(convId, { role: 'user', content }).catch(() => undefined);

      // OpenAI 历史格式：已有 assistant 占位（空文本）会被当成一条空 assistant turn。
      // 这里只把已稳定的 assistant 文本带上，避免空 turn 干扰。
      const context = conversation?.system_prompt?.trim();
      const history: { role: 'system' | 'user' | 'assistant'; content: string }[] = context ? [{ role: 'system', content: context }] : [];
      for (const m of messages) {
        if (m.id === assistantId) continue;
        if (m.kind === 'user' && m.text) history.push({ role: 'user', content: m.text });
        else if (m.kind === 'agent' && m.text) history.push({ role: 'assistant', content: m.text });
      }
      history.push({ role: 'user', content });

      let acc = '';
      const chatSettings = (conversation?.chat_settings ?? {}) as { temperature?: number; maxTokens?: number; max_tokens?: number; stream?: boolean };
      const payload = {
        api_key_id: apiKeyId,
        model,
        messages: history,
        temperature: chatSettings.temperature,
        max_tokens: chatSettings.maxTokens ?? chatSettings.max_tokens,
      };
      const useStream = chatSettings.stream !== false;
      const handle = useStream
        ? chatSendStream(payload, (delta) => {
            acc += delta;
            setMessages((prev) => prev.map((m) => (m.id === assistantId && m.kind === 'agent' ? { ...m, text: acc } : m)));
          })
        : {
            cancel: () => undefined,
            done: chatSendOnce(payload).then((result) => {
              const choices = result.choices as { message?: { content?: string } }[] | undefined;
              acc = choices?.[0]?.message?.content || '';
              setMessages((prev) => prev.map((m) => (m.id === assistantId && m.kind === 'agent' ? { ...m, text: acc } : m)));
            }),
          };
      sendHandleRef.current = handle;

      handle.done
        .then(async () => {
          if (acc) await appendChatMessage(convId, { role: 'assistant', content: acc, status: 'done' }).catch(() => undefined);
        })
        .catch((e) => {
          const msg = e instanceof ApiError ? e.message : '发送失败';
          setMessages((prev) => prev.map((m) => (m.id === assistantId && m.kind === 'agent' ? { id: nextId(), kind: 'error', text: msg } : m)));
          setError(msg);
        })
        .finally(() => {
          sendHandleRef.current = null;
          setStreaming(false);
        });
    },
    [convId, streaming, messages, conversation?.system_prompt, conversation?.chat_settings],
  );

  const abort = useCallback(() => {
    sendHandleRef.current?.cancel();
    sendHandleRef.current = null;
    setStreaming(false);
  }, []);

  const updateContext = useCallback(async (patch: { system_prompt?: string; model?: string; chat_settings?: Record<string, unknown> }) => {
    if (!convId) return;
    const updated = await updateChatConversation(convId, patch);
    setConversation(updated);
  }, [convId]);

  return { conversation, messages, loading, streaming, error, send, abort, reload, updateContext };
}

// ==================== 聊天列表 / 新建 / 选项预取 ====================

export function useChatList() {
  const [items, setItems] = useState<ChatConversation[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const reload = useCallback(async () => {
    try {
      setItems(await listChatConversations());
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载聊天失败');
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void reload(); }, [reload]);
  return { items, loading, error, reload };
}

export function useChatModelOptions() {
  const [keys, setKeys] = useState<RuntimeKeyItem[]>([]);
  const [models, setModels] = useState<AvailableModel[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    (async () => {
      try {
        const k = await listUsableKeys();
        setKeys(k);
        if (k.length) {
          const m = await listChatModels(k[0].id).catch(() => [] as AvailableModel[]);
          setModels(m);
        }
      } finally {
        setLoading(false);
      }
    })();
  }, []);

  const loadModelsFor = useCallback(async (apiKeyId: number) => {
    setModels(await listChatModels(apiKeyId).catch(() => [] as AvailableModel[]));
  }, []);

  return { keys, models, loading, loadModelsFor };
}

/** 建聊天会话后返回 id，供页面跳转。 */
export async function createChat(opts: {
  apiKeyId: number;
  model: string;
  title?: string;
  systemPrompt?: string;
  temperature?: number;
  maxTokens?: number;
  stream?: boolean;
}): Promise<string | null> {
  const conv = await createChatConversation({
    title: opts.title?.trim() || undefined,
    system_prompt: opts.systemPrompt?.trim() || undefined,
    model: opts.model,
    chat_settings: {
      mode: 'chat',
      model: opts.model,
      apiKeyId: opts.apiKeyId,
      temperature: opts.temperature ?? 0.7,
      maxTokens: opts.maxTokens ?? 4096,
      stream: opts.stream ?? true,
      systemPrompt: opts.systemPrompt?.trim() || '',
    } as Record<string, unknown>,
  }).catch(() => null);
  return conv?.id ?? null;
}
