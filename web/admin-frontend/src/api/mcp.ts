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
  install_command?: string | null;
  source: string | null;
  template: boolean;
  builtin: boolean;
  enabled: boolean;
  kind?: string | null;
  expose?: string | null;
  active_version_id?: number | null;
  runtime_status?: string | null;
  runtime_last_error?: string | null;
  runtime_restarts?: number | null;
  runtime_last_ping?: string | null;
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

export interface McpEnvVar {
  id?: number;
  key: string;
  value: string;
  secret: boolean;
  description?: string;
  masked?: boolean;
  updated_at?: string | null;
}

export interface McpClientConfigUser {
  user_id: number;
  name: string;
  token: string;
  sse_url: string;
  configs: Record<string, unknown>;
}

export interface McpClientConfig {
  service_id: number;
  service_name: string;
  transport: string;
  sse_url: string;
  ws_session_url?: string;
  token_template?: string;
  auth_enabled?: boolean;
  authorized_tokens?: string[];
  users?: McpClientConfigUser[];
  runtime_status?: string | null;
  enabled?: boolean;
  configs: Record<string, unknown>;
}

export interface McpUser {
  id: number;
  name: string;
  token: string;
  enabled: boolean;
  chat_enabled: boolean;
  description: string;
  masked?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface McpServiceUsers {
  service_id: number;
  user_ids: number[];
  auth_enabled: boolean;
}

export interface McpRuntimeActionResult {
  ok: boolean;
  status?: string;
  tools?: number;
  error?: string;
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

// ==================== Agent 侧可配置参数 schema ====================

export type McpConfigFieldType = "string" | "integer" | "number" | "boolean";

export interface McpConfigField {
  key: string;
  label: string;
  type: McpConfigFieldType;
  default: unknown;
  description: string;
  required: boolean;
  enum: unknown[] | null;
  secret: boolean;
  /** 字段来源：manifest / config_json */
  source: string;
}

export interface McpAgentConfigSchema {
  service_name: string;
  fields: McpConfigField[];
}

export async function getMcpAgentConfigSchema(id: number): Promise<McpAgentConfigSchema> {
  const { data } = await request.get(`/mcp/services/${id}/agent-config-schema`);
  return data;
}

export async function listMcpEnvVars(id: number): Promise<McpEnvVar[]> {
  const { data } = await request.get(`/mcp/services/${id}/env-vars`);
  return Array.isArray(data) ? data : [];
}

export async function saveMcpEnvVars(id: number, items: McpEnvVar[]): Promise<McpEnvVar[]> {
  const { data } = await request.put(`/mcp/services/${id}/env-vars`, { items });
  return Array.isArray(data) ? data : [];
}

export async function deleteMcpEnvVar(id: number, key: string): Promise<void> {
  await request.delete(`/mcp/services/${id}/env-vars/${encodeURIComponent(key)}`);
}

export async function startMcpService(id: number): Promise<McpRuntimeActionResult> {
  const { data } = await request.post(`/mcp/runtime/services/${id}/start`);
  return data;
}

export async function stopMcpService(id: number): Promise<McpRuntimeActionResult> {
  const { data } = await request.post(`/mcp/runtime/services/${id}/stop`);
  return data;
}

export async function getMcpClientConfig(id: number): Promise<McpClientConfig> {
  const { data } = await request.get(`/mcp/runtime/services/${id}/client-config`);
  return data;
}

// ==================== MCP 用户体系 + 服务鉴权 ====================

export async function listMcpUsers(): Promise<McpUser[]> {
  const { data } = await request.get("/mcp/users");
  return Array.isArray(data) ? data : [];
}

export async function createMcpUser(payload: {
  name: string;
  token?: string;
  enabled?: boolean;
  chat_enabled?: boolean;
  description?: string;
}): Promise<McpUser> {
  const { data } = await request.post("/mcp/users", payload);
  return data;
}

export async function updateMcpUser(
  id: number,
  payload: { name?: string; token?: string; enabled?: boolean; chat_enabled?: boolean; description?: string },
): Promise<McpUser> {
  const { data } = await request.patch(`/mcp/users/${id}`, payload);
  return data;
}

export async function deleteMcpUser(id: number): Promise<void> {
  await request.delete(`/mcp/users/${id}`);
}

export async function rotateMcpUserToken(id: number): Promise<McpUser> {
  const { data } = await request.post(`/mcp/users/${id}/rotate-token`);
  return data;
}

export async function getServiceUsers(id: number): Promise<McpServiceUsers> {
  const { data } = await request.get(`/mcp/services/${id}/users`);
  return data;
}

export async function setServiceUsers(id: number, userIds: number[]): Promise<McpServiceUsers> {
  const { data } = await request.put(`/mcp/services/${id}/users`, { user_ids: userIds });
  return data;
}

export async function setServiceAuthEnabled(id: number, authEnabled: boolean): Promise<{ service_id: number; auth_enabled: boolean }> {
  const { data } = await request.put(`/mcp/services/${id}/auth`, { auth_enabled: authEnabled });
  return data;
}

// ==================== Manifest / 附件 / 热重载 / 客户端快照 ====================

export interface McpManifestAsset {
  id: string;
  label: string;
  file_name: string;
  description?: string;
  kind: "file" | "directory_zip";
  source: string;
  mime?: string;
  download_url?: string;
}

export interface McpManifestHelpSection {
  heading: string;
  body: string;
}

export interface McpManifestHelp {
  title: string;
  sections: McpManifestHelpSection[];
}

export interface McpManifestPanelStorage {
  type: "api";
  list?: string;
  create?: string;
  update?: string;
  delete?: string;
  rotate_token?: string;
  get?: string;
  get_users?: string;
  save_users?: string;
  save_auth?: string;
  get_grants?: string;
  save_grants?: string;
}

export interface McpManifestPanel {
  kind: "users" | "clients" | "config" | "tools" | "env" | "info";
  read_only: boolean;
  storage?: McpManifestPanelStorage;
  reload_after_save?: boolean;
  copyable?: boolean;
  refresh?: { manual?: boolean; interval_seconds?: number };
}

export interface McpManifestAction {
  id: string;
  label: string;
  icon?: string;
  panel: string;
}

export interface McpBuiltinRules {
  default_installed?: boolean;
  removable?: boolean;
  editable_fields?: string[];
}

export interface McpServiceManifest {
  schema?: number;
  name: string;
  display_name?: string;
  description?: string;
  icon?: string | null;
  category?: string;
  builtin_rules?: McpBuiltinRules;
  agent_config?: { fields?: McpConfigField[] };
  assets?: McpManifestAsset[];
  help?: McpManifestHelp;
  home_actions?: McpManifestAction[];
  panels?: Record<string, McpManifestPanel>;
}

export interface McpServiceManifestEntry {
  service: McpService;
  manifest: McpServiceManifest;
}

export interface McpServiceClients {
  service_name: string;
  contexts: McpClientContext[];
  note?: string;
}

export interface McpClientSession {
  id: string;
  url: string;
  title: string;
  type: string;
  connected_at?: number;
  connect_at: number;
  disconnect_at?: number | null;
  active: boolean;
}

export interface McpClientContext {
  token: string;
  user_name?: string | null;
  default_session_id?: string | null;
  latest_session_id?: string | null;
  created_at: number;
  last_active: number;
  sessions: McpClientSession[];
  active_count: number;
}

export interface McpServiceAssets {
  service_name: string;
  assets: McpManifestAsset[];
}

export async function listMcpServiceManifests(): Promise<McpServiceManifestEntry[]> {
  const { data } = await request.get("/mcp/services/manifests");
  return Array.isArray(data) ? data : data?.manifests ?? [];
}

export async function listMcpServiceAssets(serviceName: string): Promise<McpServiceAssets> {
  const { data } = await request.get(`/mcp/services/${serviceName}/assets`);
  return data;
}

export function getMcpServiceAssetDownloadUrl(serviceName: string, assetId: string): string {
  return `/mcp/services/${serviceName}/assets/${encodeURIComponent(assetId)}/download`;
}

export async function reloadMcpService(id: number): Promise<McpRuntimeActionResult> {
  const { data } = await request.post(`/mcp/services/${id}/reload`);
  return data;
}

export async function getMcpServiceClients(serviceName: string): Promise<McpServiceClients> {
  const { data } = await request.get(`/mcp/runtime/services/${serviceName}/clients`);
  return data;
}

// ==================== SOP：内置服务 sop/*.md 在线编辑 ====================

export interface McpSopFile {
  name: string;
  content: string;
}

export interface McpServiceSop {
  service_name: string;
  files: McpSopFile[];
}

export async function getMcpServiceSop(serviceName: string): Promise<McpServiceSop> {
  const { data } = await request.get(`/mcp/services/${serviceName}/sop`);
  return data;
}

export async function saveMcpServiceSop(
  serviceName: string,
  files: McpSopFile[],
): Promise<{ service_name: string; updated: { name: string; bytes: number }[] }> {
  const { data } = await request.put(`/mcp/services/${serviceName}/sop`, { files });
  return data;
}

// ==================== CDP 会话分配：把浏览器会话分配给用户控制 ====================

export interface McpSessionGrant {
  session_id: string;
  user_id: number | null;
}

export interface McpServiceSessionGrants {
  service_id: number;
  service_name: string;
  grants: McpSessionGrant[];
  clients: McpServiceClients;
}

export async function getSessionGrants(serviceId: number): Promise<McpServiceSessionGrants> {
  const { data } = await request.get(`/mcp/services/${serviceId}/session-grants`);
  return data;
}

export async function setSessionGrants(
  serviceId: number,
  grants: McpSessionGrant[],
): Promise<{ service_id: number; service_name: string; grants: McpSessionGrant[] }> {
  const { data } = await request.put(`/mcp/services/${serviceId}/session-grants`, { grants });
  return data;
}