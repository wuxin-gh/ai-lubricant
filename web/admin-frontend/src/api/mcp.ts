import request from "./client";

// ==================== 类型定义 ====================

export interface McpService {
  id: number;
  name: string;
  display_name: string;
  description: string;
  category: string;
  transport: string;
  command: string | null;
  args: string[];
  env_template: Record<string, string>;
  url: string | null;
  icon: string | null;
  version: string | null;
  author: string | null;
  docs_url: string | null;
  install_command: string | null;
  source: string | null;
  template: boolean;
  builtin: boolean;
  enabled: boolean;
  tools_cache: McpTool[] | null;
  tools_cached_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface McpTool {
  name: string;
  description: string;
  input_schema: Record<string, unknown>;
  service_name: string;
}

export interface CreateMcpPayload {
  name: string;
  display_name?: string;
  description?: string;
  category?: string;
  transport?: string;
  command?: string | null;
  args?: string[];
  env_template?: Record<string, string>;
  url?: string | null;
  version?: string;
  author?: string;
  docs_url?: string;
  install_command?: string;
  source?: string | null;
  template?: boolean;
  enabled?: boolean;
}

export type UpdateMcpPayload = Partial<Omit<CreateMcpPayload, "name">>;

// ==================== API ====================

export async function listMcpCatalog(): Promise<McpService[]> {
  const { data } = await request.get("/mcp/catalog");
  return Array.isArray(data) ? data : data?.services ?? [];
}

export async function listMcpServices(): Promise<McpService[]> {
  const { data } = await request.get("/mcp/services");
  return Array.isArray(data) ? data : data?.services ?? [];
}

export async function getMcpService(id: number): Promise<McpService> {
  const { data } = await request.get(`/mcp/services/${id}`);
  return data;
}

export async function createMcpService(payload: CreateMcpPayload): Promise<McpService> {
  const { data } = await request.post("/mcp/services", payload);
  return data;
}

export async function updateMcpService(id: number, payload: UpdateMcpPayload): Promise<McpService> {
  const { data } = await request.patch(`/mcp/services/${id}`, payload);
  return data;
}

export async function deleteMcpService(id: number): Promise<void> {
  await request.delete(`/mcp/services/${id}`);
}

export async function toggleMcpService(id: number): Promise<{ id: number; enabled: boolean }> {
  const { data } = await request.post(`/mcp/services/${id}/toggle`);
  return data;
}

export async function testMcpService(id: number): Promise<{ ok: boolean; message?: string; error?: string }> {
  const { data } = await request.post(`/mcp/services/${id}/test`);
  return data;
}

export async function getMcpServiceTools(id: number): Promise<McpTool[]> {
  const { data } = await request.get(`/mcp/services/${id}/tools`);
  return data;
}
