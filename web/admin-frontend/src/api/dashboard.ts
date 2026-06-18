import request from "./client";
import type {
  MainConfig,
  ProviderStatItem,
  TokenStatsEntry,
  RecentLog,
  DashboardStats,
} from "../types/admin";

// ==================== 类型定义 ====================

export interface StatsResponse {
  providers: ProviderStatItem[];
  models_count: number;
  total_requests: number;
  token_stats?: TokenStatsEntry;
}

export interface DashboardStatsParams {
  start: number;
  end: number;
  grain?: "hour" | "day" | "week";
  section?: "all" | "summary" | "by_provider" | "by_model" | "series";
  provider?: string;
  model?: string;
}

// ==================== 仪表盘 API ====================

/**
 * 获取概览统计
 * GET /admin/stats?include_token_stats=<bool>
 */
export async function getStats(
  includeTokenStats = false,
): Promise<StatsResponse> {
  const response = await request.get<StatsResponse>("/admin/stats", {
    params: { include_token_stats: includeTokenStats },
  });
  return response.data;
}

/**
 * 获取主配置（config.json）
 * GET /admin/config/main
 */
export async function getMainConfig(): Promise<MainConfig> {
  const response = await request.get<MainConfig>("/admin/config/main");
  return response.data;
}

/**
 * 更新主配置（config.json）
 * PUT /admin/config/main — 接受完整 config 对象
 */
export async function updateMainConfig(
  data: Record<string, unknown>,
): Promise<MainConfig> {
  const response = await request.put<MainConfig>("/admin/config/main", data);
  return response.data;
}

/**
 * 获取仪表盘统计
 * GET /admin/dashboard-stats?start=<unix>&end=<unix>&section=<section>
 */
export async function getDashboardStats(
  params: DashboardStatsParams,
): Promise<DashboardStats> {
  const response = await request.get<DashboardStats>("/admin/dashboard-stats", {
    params: {
      start: params.start,
      end: params.end,
      grain: params.grain,
      section: params.section ?? "all",
      provider: params.provider || undefined,
      model: params.model || undefined,
    },
  });
  return response.data;
}

/**
 * 获取最近请求日志
 * GET /admin/recent-logs?limit=<limit>
 */
export async function getRecentLogs(limit = 50): Promise<RecentLog[]> {
  const response = await request.get<RecentLog[]>("/admin/recent-logs", {
    params: { limit },
  });
  return response.data;
}