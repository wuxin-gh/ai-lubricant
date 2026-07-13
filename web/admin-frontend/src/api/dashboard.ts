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
  api_key?: string;
  account?: string;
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

export interface ArchiveLogsResponse {
  ok: boolean;
  keep_entries: number;
  started: boolean;
  detail?: string;
}

/**
 * 立即归档日志（全局保留最新 N 条完整日志，超出的元数据搬入归档表 + 主表删整行）
 * POST /admin/config/main/archive-logs
 * 后台异步执行，立即返回；完成结果见控制台日志 / 通知中心。
 */
export async function archiveLogsNow(): Promise<ArchiveLogsResponse> {
  const response = await request.post<ArchiveLogsResponse>(
    "/admin/config/main/archive-logs",
  );
  return response.data;
}

// 兼容旧命名
export type TrimLogsResponse = ArchiveLogsResponse;
export const trimLogsNow = archiveLogsNow;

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
      api_key: params.api_key || undefined,
      account: params.account || undefined,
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

// ==================== 通知中心 API ====================

export interface Notification {
  id: number;
  severity: string;
  kind: string;
  title: string;
  body?: string;
  status: string;
  created_at: string;
}

export interface NotificationSummary {
  total: number;
  unread: number;
  by_severity?: Record<string, number>;
}

export interface NotificationsResponse {
  items: Notification[];
  total: number;
  page: number;
  page_size: number;
  unread_count: number;
}

/**
 * 查询通知列表
 * GET /admin/notifications
 */
export async function getNotifications(params: {
  page?: number;
  page_size?: number;
  status?: string;
  severity?: string;
  kind?: string;
  q?: string;
} = {}): Promise<NotificationsResponse> {
  const response = await request.get<NotificationsResponse>("/admin/notifications", {
    params: {
      page: params.page ?? 1,
      page_size: params.page_size ?? 20,
      status: params.status || undefined,
      severity: params.severity || undefined,
      kind: params.kind || undefined,
      q: params.q || undefined,
    },
  });
  return response.data;
}

/**
 * 获取通知统计摘要
 * GET /admin/notifications/summary
 */
export async function getNotificationSummary(): Promise<NotificationSummary> {
  const response = await request.get<NotificationSummary>("/admin/notifications/summary");
  return response.data;
}

/**
 * 标记所有通知为已读
 * PUT /admin/notifications/read-all
 */
export async function markAllNotificationsRead(): Promise<void> {
  await request.put("/admin/notifications/read-all");
}

/**
 * 标记单条通知为已读
 * PUT /admin/notifications/:id/read
 */
export async function markNotificationRead(id: number): Promise<void> {
  await request.put(`/admin/notifications/${id}/read`);
}