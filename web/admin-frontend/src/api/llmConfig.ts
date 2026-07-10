import { agentRequest } from "./client";

// ==================== LLM 配置类型 ====================

export interface LlmModel {
  id: number;
  llm_config_id: number;
  model_name: string;
  display_name?: string | null;
  description: string;
  enabled: boolean;
  sort_order: number;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  config_name?: string;
  config_enabled?: boolean;
  base_url?: string;
  chat_path?: string;
  protocol?: string;
}

export interface LlmConfig {
  id: number;
  name: string;
  base_url: string;
  chat_path: string;
  api_key_masked: string;
  has_api_key: boolean;
  models: string[];
  model_items?: LlmModel[];
  protocol: string;
  enabled: boolean;
  timeout_seconds: number;
  max_retries: number;
  created_at: string;
  updated_at: string;
}

export interface CreateLlmConfigPayload {
  name: string;
  base_url: string;
  chat_path?: string;
  api_key: string;
  models?: string[];
  protocol?: string;
  enabled?: boolean;
  timeout_seconds?: number;
  max_retries?: number;
}

export type UpdateLlmConfigPayload = Partial<
  Omit<CreateLlmConfigPayload, "name"> & { name: string }
>;

export interface CreateLlmModelPayload {
  model_name: string;
  display_name?: string | null;
  description?: string;
  enabled?: boolean;
  sort_order?: number;
  metadata?: Record<string, unknown>;
}

export type UpdateLlmModelPayload = Partial<CreateLlmModelPayload>;

// ==================== LLM 配置 API ====================

export async function listLlmConfigs(): Promise<LlmConfig[]> {
  const { data } = await agentRequest.get("/agent/llm-configs");
  return data;
}

export async function getLlmConfig(id: number): Promise<LlmConfig> {
  const { data } = await agentRequest.get(`/agent/llm-configs/${id}`);
  return data;
}

export async function createLlmConfig(payload: CreateLlmConfigPayload): Promise<LlmConfig> {
  const { data } = await agentRequest.post("/agent/llm-configs", payload);
  return data;
}

export async function updateLlmConfig(id: number, payload: UpdateLlmConfigPayload): Promise<LlmConfig> {
  const { data } = await agentRequest.patch(`/agent/llm-configs/${id}`, payload);
  return data;
}

export async function deleteLlmConfig(id: number): Promise<void> {
  await agentRequest.delete(`/agent/llm-configs/${id}`);
}

export async function toggleLlmConfig(id: number): Promise<{ id: number; enabled: boolean }> {
  const { data } = await agentRequest.post(`/agent/llm-configs/${id}/toggle`);
  return data;
}

// ==================== LLM 模型库存 API ====================

export async function listLlmModels(params?: { config_id?: number; enabled_only?: boolean }): Promise<LlmModel[]> {
  const { data } = await agentRequest.get("/agent/llm-models", { params });
  return data;
}

export async function listLlmConfigModels(configId: number): Promise<LlmModel[]> {
  const { data } = await agentRequest.get(`/agent/llm-configs/${configId}/models`);
  return data;
}

export async function fetchLlmConfigModels(configId: number): Promise<{ models: string[]; count: number }> {
  const { data } = await agentRequest.post(`/agent/llm-configs/${configId}/fetch-models`);
  return data;
}

export async function createLlmModel(configId: number, payload: CreateLlmModelPayload): Promise<LlmModel> {
  const { data } = await agentRequest.post(`/agent/llm-configs/${configId}/models`, payload);
  return data;
}

export async function updateLlmModel(modelId: number, payload: UpdateLlmModelPayload): Promise<LlmModel> {
  const { data } = await agentRequest.patch(`/agent/llm-models/${modelId}`, payload);
  return data;
}

export async function deleteLlmModel(modelId: number): Promise<void> {
  await agentRequest.delete(`/agent/llm-models/${modelId}`);
}

export async function toggleLlmModel(modelId: number): Promise<{ id: number; enabled: boolean }> {
  const { data } = await agentRequest.post(`/agent/llm-models/${modelId}/toggle`);
  return data;
}
