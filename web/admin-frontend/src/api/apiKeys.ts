import request from "./client";
import type {
  ApiKeyConfig,
  ApiKeyUsageItem,
  ApiKey,
  OkResponse,
} from "../types/admin";

// ==================== API Key 管理 API ====================

/**
 * 获取所有 API Key 列表
 * GET /admin/config/api-keys
 */
export async function getApiKeys(): Promise<ApiKeyConfig> {
  const response = await request.get<ApiKeyConfig>("/admin/config/api-keys");
  return response.data;
}

/**
 * 获取 API Key 使用情况
 * GET /admin/config/api-keys/usage
 */
export async function getApiKeyUsage(): Promise<ApiKeyUsageItem[]> {
  const response = await request.get<ApiKeyUsageItem[]>(
    "/admin/config/api-keys/usage",
  );
  return response.data;
}

/**
 * 新增 API Key
 * PUT /admin/config/api-keys/add
 * Body: { name, rate_limit?, provider_whitelist?, provider_blacklist?, thinking_config? }
 */
export async function addApiKey(
  data: Record<string, unknown>,
): Promise<{ ok: boolean; key: ApiKey }> {
  const response = await request.put<{ ok: boolean; key: ApiKey }>(
    "/admin/config/api-keys/add",
    data,
  );
  return response.data;
}

/**
 * 更新 API Key
 * PUT /admin/config/api-keys/{keyId}
 * Body: { name?, rate_limit?, provider_whitelist?, provider_blacklist?, thinking_config? }
 */
export async function updateApiKey(
  keyId: number,
  data: Record<string, unknown>,
): Promise<{ ok: boolean; key: ApiKey }> {
  const response = await request.put<{ ok: boolean; key: ApiKey }>(
    `/admin/config/api-keys/${keyId}`,
    data,
  );
  return response.data;
}

/**
 * 删除 API Key
 * DELETE /admin/config/api-keys/{keyId}
 */
export async function deleteApiKey(keyId: number): Promise<OkResponse> {
  const response = await request.delete<OkResponse>(
    `/admin/config/api-keys/${keyId}`,
  );
  return response.data;
}

/**
 * 切换 API Key 启用/停用状态
 * PUT /admin/config/api-keys/{keyId}/disable?disabled=<bool>
 */
export async function toggleApiKeyDisabled(
  keyId: number,
  disabled: boolean,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    `/admin/config/api-keys/${keyId}/disable`,
    {},
    { params: { disabled } },
  );
  return response.data;
}

/**
 * 切换全局 API Key 认证开关
 * PUT /admin/config/api-keys/enabled?enabled=<bool>
 */
export async function toggleApiKeysEnabled(
  enabled: boolean,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    '/admin/config/api-keys/enabled',
    null,
    { params: { enabled } },
  );
  return response.data;
}
