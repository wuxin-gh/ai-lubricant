import { agentRequest } from "./client";

// ==================== 聊天页（操练场/聊天）类型 ====================
// 复用后端 agent_conversations（kind='chat'）/agent_messages 表。
// 流式/图片/视频/语音发送由前端直连 /v1/* 端点，此处仅做历史持久化 CRUD。

export type ChatMode = "chat" | "image" | "video" | "tts";

export interface ChatMediaItem {
  type: "image" | "video" | "audio";
  url?: string;
  b64?: string;
  mimeType?: string;
}

export interface ChatSettings {
  mode: ChatMode;
  model: string;
  apiKey: string;
  temperature: number;
  maxTokens: number;
  stream: boolean;
  systemPrompt: string;
  imageSize: string;
  imageN: number;
  videoSize: string;
  videoSeconds: number;
  ttsVoice: string;
  ttsFormat: string;
  ttsSpeed: number;
}

export interface ChatConversation {
  id: string;
  title: string;
  system_prompt: string;
  model: string;
  status: string;
  kind: string;
  chat_settings: ChatSettings | null;
  created_at: string;
  updated_at: string;
}

export interface ChatMessage {
  id: number;
  conversation_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  status: "pending" | "streaming" | "done" | "error";
  error: string | null;
  media: ChatMediaItem[] | null;
  created_at: string;
}

// ==================== 聊天对话 API ====================

export async function listChatConversations(limit = 50): Promise<ChatConversation[]> {
  const { data } = await agentRequest.get("/agent/chat/conversations", { params: { limit } });
  return data;
}

export async function createChatConversation(payload: {
  title?: string;
  system_prompt?: string;
  model?: string;
  chat_settings?: ChatSettings;
}): Promise<ChatConversation> {
  const { data } = await agentRequest.post("/agent/chat/conversations", payload);
  return data;
}

export async function getChatConversation(convId: string): Promise<{
  conversation: ChatConversation;
  messages: ChatMessage[];
}> {
  const { data } = await agentRequest.get(`/agent/chat/conversations/${convId}`);
  return data;
}

export async function deleteChatConversation(convId: string): Promise<void> {
  await agentRequest.delete(`/agent/chat/conversations/${convId}`);
}

export async function updateChatConversation(
  convId: string,
  payload: { title?: string; system_prompt?: string; model?: string; chat_settings?: ChatSettings },
): Promise<ChatConversation> {
  const { data } = await agentRequest.patch(`/agent/chat/conversations/${convId}`, payload);
  return data;
}

export async function appendChatMessage(
  convId: string,
  payload: {
    role: string;
    content: string;
    status?: string;
    error?: string | null;
    media?: ChatMediaItem[] | null;
  },
): Promise<ChatMessage> {
  const { data } = await agentRequest.post(`/agent/chat/conversations/${convId}/messages`, payload);
  return data;
}
