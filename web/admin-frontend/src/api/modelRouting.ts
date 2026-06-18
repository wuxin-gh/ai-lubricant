import request from "./client";
import type { ModelRoutingResponse, ProviderSummary } from "../types/admin";
import { getProviders } from "./providers";

// ==================== 模型路由 API ====================

export type ModelRoutePayload = Record<string, unknown>;
export type ModelGroupPayload = Record<string, unknown>;

/**
 * 获取当前模型路由配置
 * GET /admin/model-routing
 */
export async function getModelRouting(): Promise<ModelRoutingResponse> {
  const response = await request.get<ModelRoutingResponse>("/admin/model-routing");
  return response.data;
}

/**
 * 备用数据：当 /admin/model-routing 不可用时，从 /admin/providers 构造一个
 * 最小化的模型路由结构，用于展示 provider-model 映射。
 */
export async function getModelRoutingFromProviders(): Promise<ModelRoutingResponse> {
  const providers = await getProviders();

  const routeProviders = providers.map((provider) => ({
    name: provider.name,
    remark: provider.remark,
    enabled: provider.enabled,
    accounts: [],
    models: provider.models,
  }));

  return {
    model_routes: { routes: [] },
    model_groups: { groups: {} },
    providers: routeProviders,
    models: [],
    api_keys: [],
  };
}

/**
 * 获取模型路由，优先调用真实 endpoint；失败时降级到 providers 列表。
 */
export async function getModelRoutingWithFallback(): Promise<ModelRoutingResponse> {
  try {
    return await getModelRouting();
  } catch (error) {
    console.warn("[modelRouting] /admin/model-routing 调用失败，降级到 providers 列表", error);
    return getModelRoutingFromProviders();
  }
}

// ==================== 单项模型路由 ====================

export async function createModelRoute(payload: ModelRoutePayload): Promise<void> {
  await request.post("/admin/model-routes", payload);
}

export async function updateModelRoute(
  routeId: string | number,
  payload: ModelRoutePayload,
): Promise<void> {
  await request.put(`/admin/model-routes/${encodeURIComponent(String(routeId))}`, payload);
}

export async function deleteModelRoute(routeId: string | number): Promise<void> {
  await request.delete(`/admin/model-routes/${encodeURIComponent(String(routeId))}`);
}

// ==================== 单项模型组 ====================

export async function createModelGroup(payload: ModelGroupPayload): Promise<void> {
  await request.post("/admin/model-groups", payload);
}

export async function updateModelGroup(name: string, payload: ModelGroupPayload): Promise<void> {
  await request.put(`/admin/model-groups/${encodeURIComponent(name)}`, payload);
}

export async function deleteModelGroup(name: string): Promise<void> {
  await request.delete(`/admin/model-groups/${encodeURIComponent(name)}`);
}

// ==================== 保存模型路由（仅保留兼容，不作为页面主 UX） ====================

/** PUT /admin/model-routing 请求体 */
export interface ModelRoutingSavePayload {
  model_routes: {
    routes: Array<Record<string, unknown>>;
  };
  model_groups: {
    groups: Record<string, unknown>;
  };
}

/**
 * 批量保存模型路由配置（兼容旧调用；页面主流程使用单项接口）
 * PUT /admin/model-routing
 */
export async function updateModelRouting(
  payload: ModelRoutingSavePayload,
): Promise<void> {
  await request.put("/admin/model-routing", payload);
}

export type { ProviderSummary };
