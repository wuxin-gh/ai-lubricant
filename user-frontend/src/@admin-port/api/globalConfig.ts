import request from "./client";
import type {
  ProxyEntry,
  ProxyInput,
} from "./proxyPool";
import type { TestTypeDef } from "../types/admin";
import type {
  TokenizerRule,
  ModelMetadataEntry,
} from "./modelMetadata";

// ==================== 全局配置聚合接口 ====================
//
// 各一级 Tab 各自一对 GET/PUT，保存只提交本 Tab 的 payload，互不覆盖。
// 后端复用既有校验/持久化/热更新/日志 helper，仅在外层聚合。

// ---------- 市场源配置（仓库地址 / 同步策略 / 代理） ----------
//
// 资源中心「配置」Tab 与这里共用同一份配置：市场展示、渠道目录同步、节点程序版本
// 都指向同一个 GitHub 市场仓库，所以只有一份源配置。token 不回明文，只回是否已配。

export interface MarketplaceSourceConfig {
  repo_url: string
  github_branch: string
  modules: string
  index_name: string
  /** 市场拉取（raw / release）使用的代理池条目 id；空表示直连。 */
  proxy_id: string
  auto_sync_enabled: boolean
  sync_interval_minutes: number
  /** token 是否已配置（管理端据此决定「管市场」是否可用），不回明文。 */
  github_token_set: boolean
  default_repo_url: string
  /** 已生效的解析结果（owner/repo/branch/enabled/writable）。 */
  effective: {
    repo_url: string
    owner: string
    repo: string
    branch: string
    modules: string[]
    index_name: string
    enabled: boolean
    writable: boolean
  }
}

export interface MarketplaceSourceInput {
  repo_url?: string
  github_branch?: string
  modules?: string
  index_name?: string
  proxy_id?: string
  auto_sync_enabled?: boolean
  sync_interval_minutes?: number
  /** 空串=不改，null=清除；不回显明文。 */
  github_token?: string | null
}

export async function getMarketplaceSourceConfig(): Promise<MarketplaceSourceConfig> {
  const response = await request.get<MarketplaceSourceConfig>(
    "/api/v1/marketplace/admin/source-config",
  )
  return response.data
}

export async function updateMarketplaceSourceConfig(
  config: MarketplaceSourceInput,
): Promise<MarketplaceSourceConfig> {
  const response = await request.put<{ ok: boolean } & MarketplaceSourceConfig>(
    "/api/v1/marketplace/admin/source-config",
    config,
  )
  return response.data
}

// ---------- 运行模式 ----------

export interface RunModeConfig {
  debug: boolean;
}

/** GET /admin/global-config/run-mode */
export async function getRunModeConfig(): Promise<RunModeConfig> {
  const response = await request.get<RunModeConfig>(
    "/admin/global-config/run-mode",
  );
  return response.data;
}

/** PUT /admin/global-config/run-mode */
export async function updateRunModeConfig(
  config: RunModeConfig,
): Promise<RunModeConfig> {
  const response = await request.put<{ ok: boolean; debug: boolean }>(
    "/admin/global-config/run-mode",
    config,
  );
  return { debug: response.data.debug };
}

// ---------- 代理池 ----------

export interface ProxyPoolTabConfig {
  proxies: ProxyEntry[];
}

/** GET /admin/global-config/proxy-pool */
export async function getProxyPoolTabConfig(): Promise<ProxyPoolTabConfig> {
  const response = await request.get<ProxyPoolTabConfig>(
    "/admin/global-config/proxy-pool",
  );
  return response.data;
}

/**
 * PUT /admin/global-config/proxy-pool —— 全量替换代理列表，保留既有 id 以稳定账号引用。
 */
export async function updateProxyPoolTabConfig(
  proxies: ProxyInput[],
): Promise<{ ok: boolean; count: number }> {
  const response = await request.put<{ ok: boolean; count: number }>(
    "/admin/global-config/proxy-pool",
    proxies,
  );
  return response.data;
}

// ---------- 节点全局 ----------

export interface NodeGlobalConfig {
  revision: string | number;
  ipv4_urls: string[];
  ipv6_urls: string[];
}

/**
 * 节点 RPC 经 connect JSON 透出的是 camelCase（ipv4Urls/ipv6Urls），
 * 这里统一归一成 snake_case，避免调用方按错字段读到 undefined。
 */
function normalizeNodeGlobalConfig(raw: unknown): NodeGlobalConfig {
  const data = (raw ?? {}) as Record<string, unknown>;
  const list = (value: unknown): string[] =>
    Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
  return {
    revision: (data.revision as string | number) ?? 0,
    ipv4_urls: list(data.ipv4_urls ?? data.ipv4Urls),
    ipv6_urls: list(data.ipv6_urls ?? data.ipv6Urls),
  };
}

/** GET /api/v1/admin/global-config/node-global */
export async function getNodeGlobalConfig(): Promise<NodeGlobalConfig> {
  const response = await request.get<unknown>(
    "/api/v1/admin/global-config/node-global",
  );
  return normalizeNodeGlobalConfig(response.data);
}

/** PUT /api/v1/admin/global-config/node-global —— 实时下发到在线节点 */
export async function updateNodeGlobalConfig(
  config: NodeGlobalConfig,
): Promise<NodeGlobalConfig> {
  const response = await request.put<unknown>(
    "/api/v1/admin/global-config/node-global",
    { ipv4_urls: config.ipv4_urls, ipv6_urls: config.ipv6_urls },
  );
  return normalizeNodeGlobalConfig(response.data);
}

// ---------- 渠道配置 ----------

export interface OutputInterceptionRule {
  name: string;
  enabled: boolean;
  match_type: "regex" | "text";
  pattern: string;
}

export interface OutputInterceptionRulesConfig {
  enabled: boolean;
  rules: OutputInterceptionRule[];
}

export interface ChannelTabConfig {
  scheduled: {
    model_refresh: { interval_minutes: number };
    message_delete: { enabled: boolean; interval_minutes: number };
  };
  retry: {
    max_retries: number;
    context_overflow_not_retryable_enabled: boolean;
    output_interception_rules: OutputInterceptionRulesConfig;
  };
  stream: { incomplete_error_enabled: boolean };
  rate_limit: {
    status_codes: number[];
    cooldown_seconds: number;
    exception_cooldown_seconds: number;
  };
  account_test: { types: TestTypeDef[] };
  header_templates: Array<{
    id: string;
    name: string;
    headers: Record<string, string>;
  }>;
}

/** GET /admin/global-config/channels */
export async function getChannelTabConfig(): Promise<ChannelTabConfig> {
  const response = await request.get<ChannelTabConfig>(
    "/admin/global-config/channels",
  );
  return response.data;
}

/** PUT /admin/global-config/channels —— 只改本 Tab 字段，未提供字段保持原值 */
export async function updateChannelTabConfig(
  config: Partial<ChannelTabConfig>,
): Promise<{ ok: boolean }> {
  const response = await request.put<{ ok: boolean }>(
    "/admin/global-config/channels",
    config,
  );
  return response.data;
}

// ---------- 模型配置 ----------

export interface ModelTabConfig {
  tokenizer_rules: TokenizerRule[];
  thinking: {
    reasoning_owned_by: string[];
    thinking_global_enabled: boolean;
    simulated_client_defaults?: {
      reasoning_effort?: string;
      auto_search?: boolean;
    };
    // 只读展示的系统默认值
    thinking_defaults?: Record<string, unknown>;
    reasoning_defaults?: Record<string, unknown>;
  };
  owned_by_options: string[];
  default_metadata: ModelMetadataEntry | null;
}

/** GET /admin/global-config/models */
export async function getModelTabConfig(): Promise<ModelTabConfig> {
  const response = await request.get<ModelTabConfig>(
    "/admin/global-config/models",
  );
  return response.data;
}

/** PUT /admin/global-config/models —— 逐段更新 tokenizer/thinking/default metadata */
export async function updateModelTabConfig(
  config: ModelTabConfig,
): Promise<{ ok: boolean }> {
  const response = await request.put<{ ok: boolean }>(
    "/admin/global-config/models",
    config,
  );
  return response.data;
}
