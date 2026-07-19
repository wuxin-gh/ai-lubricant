import request from "./client";

export interface RuntimeModel extends Record<string, unknown> {
  id: string;
  object?: string;
  created?: number;
  owned_by?: string;
  type?: string;
  models?: string[];
  name?: string;
  remark?: string;
  input_modalities?: string[];
  output_modalities?: string[];
}

export interface RuntimeModelsResponse {
  object: string;
  data: RuntimeModel[];
}

/** OpenAI 兼容模型列表；等价于客户端调用 client.models.list() */
export async function getRuntimeModels(): Promise<RuntimeModelsResponse> {
  const response = await request.get<RuntimeModelsResponse>("/v1/models");
  return response.data;
}
