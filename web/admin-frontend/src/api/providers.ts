import request from "./client";
import type {
  AccountDailyUsageResponse,
  OkResponse,
  ProviderAccount,
  ProviderAccountPayload,
  ProviderAccountsActionResponse,
  ProviderAccountsTestResponse,
  ProviderBaseConfig,
  ProviderLimitPolicy,
  ProviderLimitPolicyResponse,
  ProviderModelEntry,
  ProviderModelsResponse,
  ProviderModelsSaveResponse,
  ProviderSummary,
  ProviderUpstreamModelsResponse,
} from "../types/admin";

// ==================== 渠道 API ====================

/**
 * 获取所有渠道列表
 * GET /admin/providers
 */
export async function getProviders(): Promise<ProviderSummary[]> {
  const response = await request.get<ProviderSummary[]>("/admin/providers");
  return response.data;
}

/**
 * 获取单个渠道基本信息
 * GET /admin/providers/{name}/base
 */
export async function getProviderDetail(
  name: string,
): Promise<ProviderBaseConfig> {
  const response = await request.get<ProviderBaseConfig>(
    `/admin/providers/${encodeURIComponent(name)}/base`,
  );
  return response.data;
}

/**
 * 获取渠道账号列表
 * GET /admin/providers/{name}/accounts
 */
export async function getProviderAccounts(
  name: string,
): Promise<ProviderAccount[]> {
  const response = await request.get<ProviderAccount[]>(
    `/admin/providers/${encodeURIComponent(name)}/accounts`,
  );
  return response.data;
}

/**
 * 获取渠道模型列表
 * GET /admin/providers/{name}/models
 */
export async function getProviderModels(
  name: string,
): Promise<ProviderModelEntry[]> {
  const response = await request.get<ProviderModelsResponse>(
    `/admin/providers/${encodeURIComponent(name)}/models`,
  );
  return response.data.models;
}

/**
 * 整体保存渠道模型列表
 * PUT /admin/providers/{name}/models
 */
export async function replaceProviderModels(
  name: string,
  models: ProviderModelEntry[],
): Promise<ProviderModelsSaveResponse> {
  const response = await request.put<ProviderModelsSaveResponse>(
    `/admin/providers/${encodeURIComponent(name)}/models`,
    { models },
  );
  return response.data;
}

/**
 * 新增/更新单个模型
 * POST /admin/providers/{name}/models
 */
export async function upsertProviderModel(
  name: string,
  model: ProviderModelEntry,
): Promise<OkResponse> {
  const response = await request.post<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/models`,
    model,
  );
  return response.data;
}

/**
 * 删除单个模型
 * DELETE /admin/providers/{name}/models/{upstreamModelId}
 */
export async function deleteProviderModel(
  name: string,
  upstreamModelId: string,
): Promise<OkResponse> {
  const response = await request.delete<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/models/${encodeURIComponent(upstreamModelId)}`,
  );
  return response.data;
}

/**
 * 手动刷新渠道模型
 * POST /admin/providers/{name}/refresh-models
 */
export async function refreshProviderModels(
  name: string,
): Promise<ProviderUpstreamModelsResponse> {
  const response = await request.post<ProviderUpstreamModelsResponse>(
    `/admin/providers/${encodeURIComponent(name)}/refresh-models`,
  );
  return response.data;
}

/**
 * 拉取渠道上游模型
 * GET /admin/providers/{name}/upstream-models
 */
export async function getProviderUpstreamModels(
  name: string,
): Promise<ProviderUpstreamModelsResponse> {
  const response = await request.get<ProviderUpstreamModelsResponse>(
    `/admin/providers/${encodeURIComponent(name)}/upstream-models`,
  );
  return response.data;
}

/**
 * 获取渠道限流策略
 * GET /admin/providers/{name}/limit-policy
 */
export async function getProviderLimitPolicy(
  name: string,
): Promise<ProviderLimitPolicy> {
  const response = await request.get<ProviderLimitPolicy>(
    `/admin/providers/${encodeURIComponent(name)}/limit-policy`,
  );
  return response.data;
}

/**
 * 更新渠道限流策略
 * PUT /admin/providers/{name}/limit-policy
 */
export async function updateProviderLimitPolicy(
  name: string,
  payload: ProviderLimitPolicy,
): Promise<ProviderLimitPolicyResponse> {
  const response = await request.put<ProviderLimitPolicyResponse>(
    `/admin/providers/${encodeURIComponent(name)}/limit-policy`,
    payload,
  );
  return response.data;
}

/**
 * 获取渠道原始配置
 * GET /admin/config/providers/{name}
 */
export async function getProviderRawConfig(
  name: string,
): Promise<Record<string, unknown>> {
  const response = await request.get<Record<string, unknown>>(
    `/admin/config/providers/${encodeURIComponent(name)}`,
  );
  return response.data;
}

/**
 * 更新渠道基础配置
 * PUT /admin/providers/{name}/custom
 */
export async function updateProviderCustomConfig(
  name: string,
  payload: Record<string, unknown>,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/custom`,
    payload,
  );
  return response.data;
}

/**
 * 更新清理会话策略
 * PUT /admin/providers/{name}/clear-conversation
 */
export async function updateProviderClearConversation(
  name: string,
  enabled: boolean,
  maxAgeHours: number,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/clear-conversation`,
    null,
    { params: { enabled, max_age_hours: maxAgeHours } },
  );
  return response.data;
}

/**
 * 手动执行健康检查
 * POST /admin/providers/{name}/health-check
 */
export async function runProviderHealthCheck(
  name: string,
): Promise<ProviderAccountsTestResponse> {
  const response = await request.post<ProviderAccountsTestResponse>(
    `/admin/providers/${encodeURIComponent(name)}/health-check`,
  );
  return response.data;
}

export async function deleteProvider(name: string): Promise<OkResponse> {
  const response = await request.delete<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}`,
  );
  return response.data;
}

/**
 * 启用/禁用渠道
 * PUT /admin/providers/{name}/enabled?enabled=<bool>
 */
export async function updateProviderEnabled(
  name: string,
  enabled: boolean,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/enabled`,
    null,
    { params: { enabled } },
  );
  return response.data;
}

/**
 * 添加渠道账号
 * PUT /admin/providers/{name}/accounts/add
 */
export async function addProviderAccount(
  name: string,
  payload: ProviderAccountPayload,
): Promise<ProviderAccountsActionResponse> {
  const response = await request.put<ProviderAccountsActionResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/add`,
    payload,
  );
  return response.data;
}

/**
 * 更新渠道账号
 * PUT /admin/providers/{name}/accounts/{username}
 */
export async function updateProviderAccount(
  name: string,
  username: string,
  payload: ProviderAccountPayload,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}`,
    payload,
  );
  return response.data;
}

/**
 * 删除渠道账号
 * DELETE /admin/providers/{name}/accounts/{username}
 */
export async function deleteProviderAccount(
  name: string,
  username: string,
): Promise<OkResponse> {
  const response = await request.delete<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}`,
  );
  return response.data;
}

/**
 * 切换账号开关
 * PUT /admin/providers/{name}/accounts/{username}/switch
 */
export async function updateProviderAccountSwitch(
  name: string,
  username: string,
  enabled: boolean,
): Promise<OkResponse> {
  const response = await request.put<OkResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}/switch`,
    null,
    { params: { switch: enabled } },
  );
  return response.data;
}

/**
 * 触发账号检查
 * POST /admin/providers/{name}/check-accounts
 */
export async function checkProviderAccounts(
  name: string,
): Promise<ProviderAccountsActionResponse> {
  const response = await request.post<ProviderAccountsActionResponse>(
    `/admin/providers/${encodeURIComponent(name)}/check-accounts`,
  );
  return response.data;
}

/**
 * 测试账号
 * POST /admin/providers/{name}/accounts/test
 */
export async function testProviderAccounts(
  name: string,
  payload: { username?: string; model?: string; test_type?: string },
): Promise<ProviderAccountsTestResponse> {
  const response = await request.post<ProviderAccountsTestResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/test`,
    payload,
  );
  return response.data;
}

/**
 * 初始化账号
 * POST /admin/providers/{name}/accounts/{username}/init
 */
export async function initProviderAccount(
  name: string,
  username: string,
): Promise<ProviderAccountsActionResponse> {
  const response = await request.post<ProviderAccountsActionResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}/init`,
  );
  return response.data;
}

/**
 * 清除账号冷却
 * POST /admin/providers/{name}/accounts/{username}/clear-cooldown
 */
export async function clearProviderAccountCooldown(
  name: string,
  username: string,
): Promise<ProviderAccountsActionResponse> {
  const response = await request.post<ProviderAccountsActionResponse>(
    `/admin/providers/${encodeURIComponent(name)}/accounts/${encodeURIComponent(username)}/clear-cooldown`,
  );
  return response.data;
}

/**
 * 获取账号每日用量
 * GET /admin/accounts/{username}/daily-usage
 */
export async function getAccountDailyUsage(
  username: string,
  providerName?: string,
): Promise<AccountDailyUsageResponse> {
  const response = await request.get<AccountDailyUsageResponse>(
    `/admin/accounts/${encodeURIComponent(username)}/daily-usage`,
    { params: providerName ? { provider_name: providerName } : undefined },
  );
  return response.data;
}

// ==================== 自定义渠道创建 API ====================

/**
 * 创建自定义渠道
 * POST /admin/custom-providers
 */
export async function createCustomProvider(payload: {
  name: string;
  remark?: string;
  protocol: string;
  base_url: string;
  accounts: Array<{ api_key?: string; password?: string; username?: string }>;
  models: string[];
}): Promise<OkResponse> {
  const response = await request.post<OkResponse>(
    "/admin/custom-providers",
    payload,
  );
  return response.data;
}

/**
 * 检测自定义渠道协议
 * POST /admin/custom-providers/detect
 */
export async function detectCustomProvider(
  raw: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const response = await request.post<Record<string, unknown>>(
    "/admin/custom-providers/detect",
    raw,
  );
  return response.data;
}

/**
 * 预览自定义渠道上游模型
 * POST /admin/custom-providers/upstream-models
 */
export async function previewCustomProviderModels(payload: {
  protocol: string;
  base_url: string;
  api_key?: string;
}): Promise<ProviderUpstreamModelsResponse> {
  const response = await request.post<ProviderUpstreamModelsResponse>(
    "/admin/custom-providers/upstream-models",
    payload,
  );
  return response.data;
}
