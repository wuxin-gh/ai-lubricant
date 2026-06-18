import request from "./client";
import type {
  RelayApiKey,
  RelaySite,
  RelaySiteAccount,
  RelaySiteChannelBinding,
  RelaySiteDetail,
} from "../types/admin";

// ==================== 中转站 API ====================

/**
 * 获取所有中转站列表
 * GET /admin/relay-sites
 */
export async function getRelaySites(): Promise<RelaySite[]> {
  const response = await request.get<RelaySite[]>("/admin/relay-sites");
  return response.data;
}

/**
 * 获取单个中转站详情
 * GET /admin/relay-sites/{siteId}
 */
export async function getRelaySiteDetail(siteId: number): Promise<RelaySiteDetail> {
  const response = await request.get<RelaySiteDetail>(
    `/admin/relay-sites/${encodeURIComponent(siteId)}`,
  );
  return response.data;
}

/**
 * 获取中转站下的 API Key 列表
 * GET /admin/relay-sites/{siteId}/relay-api-keys
 */
export async function getRelayApiKeys(siteId: number): Promise<RelayApiKey[]> {
  const response = await request.get<RelayApiKey[]>(
    `/admin/relay-sites/${encodeURIComponent(siteId)}/relay-api-keys`,
  );
  return response.data;
}

/**
 * 获取中转站下的账号列表
 * GET /admin/relay-sites/{siteId}/accounts
 */
export async function getRelayAccounts(siteId: number): Promise<RelaySiteAccount[]> {
  const response = await request.get<RelaySiteAccount[]>(
    `/admin/relay-sites/${encodeURIComponent(siteId)}/accounts`,
  );
  return response.data;
}

/**
 * 获取中转站下的渠道绑定列表
 * GET /admin/relay-sites/{siteId}/channel-bindings
 */
export async function getRelayChannelBindings(
  siteId: number,
): Promise<RelaySiteChannelBinding[]> {
  const response = await request.get<RelaySiteChannelBinding[]>(
    `/admin/relay-sites/${encodeURIComponent(siteId)}/channel-bindings`,
  );
  return response.data;
}
