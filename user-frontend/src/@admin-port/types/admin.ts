// ==================== 认证 ====================

export interface LoginResponse {
  token: string;
  expires_in: number;
}

export interface CheckAuthResponse {
  ok: boolean;
}

// ==================== 主配置 /admin/config/main ====================

/** config.json 顶层结构（部分字段） */
export interface MainConfig {
  accounts?: Array<{
    username: string;
    password?: string;
    proxy?: string | null;
    switch?: boolean;
  }>;
  server?: {
    host?: string;
    port?: number;
  };
  admin?: {
    password_hash?: string;
    password_salt?: string;
    session_duration_hours?: number;
  };
  api_keys?: {
    enabled?: boolean;
  };
  retry?: {
    max_retries?: number;
    non_retryable_parameter_errors?: {
      status_codes?: number[];
      types?: string[];
      codes?: string[];
      params?: string[];
      markers?: string[];
    };
  };
  stream?: {
    incomplete_error_enabled?: boolean;
  };
  rate_limit?: {
    status_codes?: number[];
    cooldown_seconds?: number;
    exception_cooldown_seconds?: number;
  };
  logging?: {
    level?: string;
  };
  model_refresh?: {
    interval_minutes?: number;
  };
  message_delete?: {
    enabled?: boolean;
    interval_minutes?: number;
  };
  log_retention?: {
    max_entries?: number;
  };
  data_retention?: {
    log_days?: number;
    archive_keep_entries?: number;
    keep_full_entries_per_provider?: number;
    cleanup_hour?: number;
  };
  proxies?: Array<{
    id?: string;
    name: string;
    mode?: "network" | "url_prefix" | "direct";
    url: string;
    username?: string;
    password?: string;
  }>;
  system?: {
    debug?: boolean;
  };
  model_routes?: {
    routes?: Array<Record<string, unknown>>;
  };
  model_groups?: {
    groups?: Record<string, unknown>;
  };
  tokenizer?: {
    rules?: Array<Record<string, unknown>>;
  };
  account_test?: {
    types?: TestTypeDef[];
  };
  [key: string]: unknown;
}

// 账号测试类型（可配置）。每项 = 一组消息 + 附加 body 字段；
// operation 非空表示媒体类型（image / video / tts_generation），messages 为空。
export interface TestTypeDef {
  key: string;
  label: string;
  operation?: string | null;
  messages?: Array<Record<string, unknown>>;
  body?: Record<string, unknown>;
}

// ==================== 全局思考配置 /admin/config/thinking-global ====================

export interface ThinkingGlobalConfig {
  reasoning_owned_by: string[];
  thinking_global_enabled: boolean;
  thinking_defaults: Record<string, unknown>;
  reasoning_defaults: Record<string, unknown>;
  simulated_client_defaults?: {
    reasoning_effort?: string;
    auto_search?: boolean;
  };
}

// ==================== 渠道（Provider） ====================

export interface BuiltinProviderInfo {
  name: string;
  remark: string;
  description: string;
  created: boolean;
  doc_url?: string;
}

export interface ProviderLite {
  id: string;
  name: string;
  enabled: boolean;
  remark: string;
  tags: string[];
  custom_channel: boolean;
  builtin_type: string;
  protocol: string | null;
  models: string[];
}

export interface ProviderSummary extends Record<string, unknown> {
  id: string;
  name: string;
  enabled: boolean;
  remark: string;
  tags: string[];
  type: "custom" | "builtin";
  custom_channel: boolean;
  builtin_type: string;
  protocol: string | null;
  base_url: string | null;
  account_count: number;
  enabled_account_count: number;
  auth_account_count: number;
  auth_failed_account_count: number;
  checking_account_count: number;
  supports_token_auto_refresh: boolean;
  requesting_account_count: number;
  cooldown_account_count: number;
  disabled_account_count: number;
  retry_count?: number | null;
  extra_retry_status_codes?: number[];
  updated_at_ts: number;
  models: string[];
}

export interface ChatProtocolConfig {
  id?: string;
  enabled?: boolean;
  protocol: string;
  path: string;
  upstream_stream?: boolean | 'auto';
  client_preset?: string;
  header_template?: string;
  system_type?: string;
  /** openai 协议行专用：是否把 assistant.reasoning_content 透传给上游。默认 true。 */
  send_reasoning_content?: boolean;
  models?: string[];
}

export interface TemplateChatProtocolConfig extends ChatProtocolConfig {
  /** GitHub 模板只携带可移植名称；打开创建弹窗时解析为本地 header_template id。 */
  header_template_name?: string;
}

export interface ProviderCreatePreset {
  remark?: string;
  tags?: string[];
  enabled?: boolean;
  protocol?: string | null;
  base_url?: string;
  chat_path?: string | null;
  models_path?: string | null;
  image_path?: string | null;
  video_path?: string | null;
  speech_path?: string | null;
  timeout?: number;
  retry_count?: number | null;
  extra_retry_status_codes?: number[];
  billing_mode?: "token" | "request";
  chat_protocols?: TemplateChatProtocolConfig[];
  rate_limit?: RateLimitConfig;
  freeze_policy?: ProviderLimitPolicy["freeze_policy"];
  account_priority?: number;
  account_weight?: number;
  auto_update_models?: boolean;
  models?: Array<string | ProviderModelEntry>;
  accounts?: Array<{ api_key?: string; username?: string }>;
  template_warnings?: string[];
}

export interface ChannelCatalogEntry {
  id: string;
  name: string;
  description: string;
  category?: string;
  tags: string[];
  icon?: string;
  builtin_type?: string;
  preset: ProviderCreatePreset;
}

export interface ChannelCatalogResponse {
  items: ChannelCatalogEntry[];
  updated_at: string;
  stale: boolean;
  ok?: boolean;
  error?: string;
}

export interface ChannelTemplateManifestV1 {
  schema: "model-api.channel-template/v1";
  id: string;
  kind: "channel_template";
  name: string;
  display_name: string;
  summary: string;
  version: string;
  status?: string;
  publisher?: string;
  category?: string;
  tags?: string[];
  resource: {
    type: "channel_template";
    channel: ProviderCreatePreset;
    freeze_policy: ProviderLimitPolicy["freeze_policy"];
  };
}

export interface HeaderTemplate {
  id: string;
  name: string;
  headers: Record<string, string>;
}

export interface ProviderBaseConfig {
  id: string;
  name: string;
  enabled: boolean;
  rate_limit: RateLimitConfig;
  clear_conversation: Record<string, unknown>;
  remark: string;
  tags: string[];
  type: "custom" | "builtin";
  custom_channel: boolean;
  builtin_type: string;
  protocol: string | null;
  base_url: string | null;
  chat_path: string | null;
  models_path: string | null;
  image_path: string | null;
  video_path: string | null;
  speech_path?: string | null;
  chat_protocols?: ChatProtocolConfig[];
  chat_protocols_error?: string; // 后端标注：为空表示未配置对话协议行，需在页面提示且禁止保存
  endpoint_configs?: ChatProtocolConfig[]; // 兼容旧字段，由后端镜像 chat_protocols
  supports_image_generation: boolean;
  supports_video_generation: boolean;
  supports_tts?: boolean;
  account_priority: number;
  account_weight: number;
  auto_update_models: boolean;
  timeout: number;
  retry_count?: number | null;
  extra_retry_status_codes?: number[];
  health_check: HealthCheckConfig;
  billing_mode?: "token" | "request" | string;
  balance?: Record<string, unknown>;
  models: string[];
  model_rows?: ProviderModelEntry[];
}

export interface ProviderModelLite {
  upstream_model_id: string;
  model_id: string;
}

export interface ProviderModelEntry extends Record<string, unknown> {
  upstream_model_id?: string;
  model_id?: string;
  id?: string;
  name?: string;
  account_tpm?: number | null;
  tpm_per_account?: number | null;
  extra_config?: Record<string, unknown>;
}

export interface ProviderModelsResponse {
  ok: boolean;
  provider: string;
  models: ProviderModelEntry[];
}

export interface ProviderModelsSaveResponse extends OkResponse {
  count?: number | null;
  skipped?: boolean;
}

export interface ProviderLimitFreezeRule {
  condition: "status_code" | "headers" | "exception" | "error_type" | "body";
  key: string;
  operator: "in" | "==" | "!=" | "<=" | ">=" | "<" | ">" | "exists" | "contains" | "";
  value: string;
  freeze_mode: "no_freeze" | "account_daily" | "account_model_daily" | "account_permanent" | "fixed_duration" | "account_model_fixed" | "account_model_weekly" | "account_model_monthly" | "channel_fixed" | "channel_model_fixed";
  freeze_seconds: number;
}

export interface ProviderLimitPolicy {
  provider_name?: string;
  name: string;
  enabled: boolean;
  account_rpm: number;
  account_tpm: number;
  model_tpm: number;
  account_concurrent: number;
  cooldown_policy: Record<string, string>;
  freeze_policy: {
    enabled: boolean;
    rules: ProviderLimitFreezeRule[];
  };
  extra?: Record<string, unknown>;
}

export interface ProviderLimitPolicyResponse extends OkResponse {
  policy: ProviderLimitPolicy;
}

export interface ProviderAccountPayload extends Record<string, unknown> {
  username: string;
  password?: string;
  api_key?: string;
  key?: string;
  proxy?: string | null;
  switch?: boolean;
  priority?: number;
  weight?: number;
  rpm_limit?: number;
  tpm_limit?: number;
  concurrent_limit?: number;
  /** 账号备注 / 价格说明 */
  price_remark?: string;
  /** Cloudflare Workers AI 渠道：Account ID */
  account_id?: string;
  /** EdgeOne AI：二级域名 name */
  name?: string;
  /** EdgeOne AI：本系统对外模型名 */
  model_name?: string;
  /** Tabbit：OAuth client_id */
  client_id?: string;
  /** Tabbit：OAuth client_secret */
  client_secret?: string;
  /** Tabbit：refresh_token，用于刷新 access_token */
  refresh_token?: string;
  /** Tabbit：access_token */
  access_token?: string;
  /** Tabbit：access_token 过期时间（Unix 秒） */
  access_token_expires_at?: number;
  add_method?: string;
  metadata?: Record<string, unknown>;
  /** 额外字段（任意未识别字段的兜底存储） */
  extra?: Record<string, unknown>;
}

export type AccountSchemaFieldType = "text" | "password" | "number" | "textarea" | "select" | "checkbox" | "datetime";

export interface AccountSchemaField extends Record<string, unknown> {
  key: string;
  label: string;
  type?: AccountSchemaFieldType;
  required?: boolean;
  readonly?: boolean;
  secret?: boolean;
  placeholder?: string;
  help_text?: string;
  section?: string;
  span?: number;
  default?: unknown;
  default_value?: unknown;
  options?: Array<{ label: string; value: string | number | boolean }>;
}

export interface ProviderAccountSchema extends Record<string, unknown> {
  provider_name: string;
  display_name?: string;
  add_methods: string[];
  fields: AccountSchemaField[];
  auth_start?: {
    enabled?: boolean;
    label?: string;
    description?: string;
    mode?: "popup" | "device_code" | string;
  };
  add_guidance?: string;
  metadata_badges?: string[];
}

export interface ProviderAccountAuthStartResponse extends OkResponse {
  state?: string;
  redirect_uri?: string;
  auth_url?: string;
  verification_uri?: string;
  login_url?: string;
  user_code?: string;
  expires_in?: number;
  interval?: number;
  mode?: string;
  poll_status?: boolean;
  poll_interval?: number;
  message?: string;
}

export type ProviderAccountAuthStatus =
  | "idle"
  | "pending"
  | "authorized"
  | "completed"
  | "error"
  | "expired"
  | "cancelled";

export interface ProviderAccountAuthStatusResponse {
  status: ProviderAccountAuthStatus;
  state?: string;
  user_code?: string;
  verification_uri?: string;
  expires_in?: number;
  elapsed?: number;
  username?: string;
  account?: Record<string, unknown>;
  message?: string;
  error?: string;
}

export interface ProviderUpstreamModelItem {
  upstream_model_id?: string;
  model_id?: string;
  name?: string;
  tracked?: boolean;
  current_model_id?: string;
  raw?: unknown;
}

export interface ProviderUpstreamModelsResponse extends OkResponse {
  provider?: string;
  upstream_models?: ProviderUpstreamModelItem[];
  /** @deprecated 已弃用：服务端不会返回该字段；保留以兼容旧调用方，请读取 upstream_models */
  models?: Array<string | ProviderModelEntry>;
  error?: string;
}

export interface ProviderAccountsActionResponse extends OkResponse {
  username?: string;
  message?: string;
}

export interface ProviderAccountsTestResponse extends OkResponse {
  accounts?: Array<Record<string, unknown>>;
  results?: Array<Record<string, unknown>>;
}

export interface DetectModelResult {
  username: string
  ok: boolean
  /** 本次实际构造并发送的目标窗口大小（字符近似） */
  target_tokens: number
  target_size?: string
  /** 请求成功时等于 target_tokens */
  verified_tokens?: number
  /** metadata 声明窗口，仅供对照，不参与测试大小计算 */
  declared_limit?: number | null
  error_message?: string
  sample?: string
  duration_ms: number
}

export interface DetectModelResponse extends OkResponse {
  results: DetectModelResult[]
}

export interface RateLimitConfig {
  status_codes?: number[];
  rpm_per_account?: number;
  tpm_per_account?: number;
  tpm_per_model?: number;
  concurrent_per_account?: number;
  requests_per_minute_per_account?: number;
}

export interface HealthCheckConfig {
  enabled: boolean;
  interval_minutes: number;
  test_model: string;
}

/** 账号冷却状态 */
export interface ModelCooldown {
  model: string;
  remaining: number;
  until: number;
  reason: string;
}

/** 账号级冻结状态（来自 /accounts/status） */
export interface AccountCooldownStatus {
  remaining: number;
  until: number;
  reason: string;
}

/** 账号冻结状态项 */
export interface ProviderAccountStatus {
  username: string;
  cooldown: boolean;
  cooldown_scope: "none" | "account" | "model" | "mixed";
  cooldown_reason: string;
  cooldown_remaining: number;
  cooldown_until: number;
  account_cooldown: AccountCooldownStatus | null;
  model_cooldowns: ModelCooldown[];
}

export interface ProviderAccountStatusResponse {
  ok: boolean;
  provider: string;
  accounts: ProviderAccountStatus[];
}

/** 账号可用性诊断项（按目标模型 / 模型组） */
export interface AccountAvailability {
  username: string;
  status: string;
  reason: string;
  retry_after: number;
  cooldown_scope: "none" | "account" | "model" | "mixed";
}

export interface ProviderAccountsAvailabilityResponse {
  ok: boolean;
  provider: string;
  model: string;
  is_group: boolean;
  member_models: string[];
  accounts: AccountAvailability[];
}

export interface ProviderAccountLite {
  username: string;
  switch: boolean;
  cooldown: boolean;
}

export interface ProviderAccountCopy {
  username: string;
  password?: string;
  api_key?: string;
  key?: string;
}

export interface ProviderAccount extends ProviderAccountPayload {
  username: string;
  switch: boolean;
  auth: boolean | null;
  auth_checked_at: number | null;
  auth_error: string | null;
  rpm_limit: number;
  tpm_limit: number;
  concurrent_limit: number;
  concurrent_used: number;
  rpm_used: number;
  rpm_available: number;
  tpm_used: number;
  tpm_available: number;
  rpd_limit: number;
  rpd_used: number;
  rpd_available: number;
  disabled: boolean;
  disable_reason: string | null;
  priority: number;
  weight: number;
  cooldown: boolean;
  cooldown_reason: string;
  cooldown_remaining: number;
  cooldown_until: number;
  cooldown_scope: "none" | "account" | "model" | "mixed";
  model_cooldowns: ModelCooldown[];
  has_access_token?: boolean;
  token_expires_at?: number;
  has_cookies?: boolean;
  proxy_url?: string;
}

// ==================== API Keys /admin/config/api-keys ====================

export interface ApiKey {
  id: number;
  key: string;
  name: string;
  rate_limit: Record<string, unknown>;
  provider_whitelist: string[];
  provider_blacklist: string[];
  editor_provider_whitelist: string[];
  editor_provider_blacklist: string[];
  model_whitelist: string[];
  model_blacklist: string[];
  selection_strategy: string;
  thinking_config: Record<string, unknown>;
  disabled: boolean;
  created_at: number;
  /** 该系统 Key 授权给哪些 C 端分组使用（TeamGroup UUID）；空=全局可用 */
  group_ids?: string[];
  /** 编辑器子 Key 的父 Key */
  parent_id?: number | null;
  expires_at?: number | null;
  usage_limit?: Record<string, unknown>;
  version?: number;
  label?: string;
  scope?: string;
  editor_id?: string | null;
  editor_name?: string | null;
}

export interface ApiKeyConfig {
  enabled: boolean;
  keys: ApiKey[];
}

export interface ApiKeyUsageItem extends ApiKey {
  ledger_usage?: {
    requests?: number;
    total_tokens?: number;
    [key: string]: unknown;
  };
  usage: {
    rpm?: number;
    tpm?: number;
    rpm_used?: number;
    rpm_limit?: number;
    rpd_used?: number;
    rpd_limit?: number;
    rp5h_used?: number;
    rp5h_limit?: number;
    rpw_used?: number;
    rpw_limit?: number;
    tpm_used?: number;
    tpm_limit?: number;
    tpd_used?: number;
    tpd_limit?: number;
    tpw_used?: number;
    tpw_limit?: number;
    concurrent_used?: number;
    concurrent_limit?: number;
    [key: string]: unknown;
  };
}

// ==================== 请求日志 ====================

export interface RequestLogProxyInfo {
  mode: "direct" | "network" | "url_prefix" | "node" | string;
  proxy_config_id?: string;
  proxy_url?: string;
  url_prefix?: string;
  node_id?: string;
  target_host?: string;
}

export interface RequestLog {
  id: number;
  request_id: string;
  attempt_key: string;
  attempt_no: number;
  time: number;
  api_key_name: string;
  provider_name: string;
  // 后端按 provider_name 从渠道配置快照补的备注/显示名；渠道已删除时为空，
  // 前端回落显示 provider_name（即渠道 id）。请求日志页因此不再查渠道列表。
  provider_remark?: string;
  account_username: string;
  model: string;
  requested_model: string;
  actual_model: string;
  upstream_returned_model: string | null;
  endpoint: string;
  success: boolean;
  status: string;
  stream: boolean;
  duration_ms: number | null;
  first_token_ms: number | null;
  client_type: string | null;
  session_id: string | null;
  editor_id?: string | null;
  editor_session_id?: string | null;
  api_key_version?: number | null;
  upstream_status: string | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
  cached_tokens: number | null;
  cache_creation_tokens: number | null;
  has_error: boolean;
  error_preview: string;
  // 队列压力分级降级时，writer 会剥离大字段并置此标记，前端需提示"正文已省略"
  payload_truncated?: boolean;
  payload_truncation_reason?: string;
  route_duration_ms?: number;
  candidate_collect_ms?: number;
  strategy_select_ms?: number;
  account_reserve_ms?: number;
  routing_redis_degraded?: boolean;
  redis_timeout_stage?: string;
  routing_detail?: {
    model_group_check_ms?: number;
    strategy_config_ms?: number;
    candidate_group_members_ms?: number;
    candidate_metadata_ms?: number;
    provider_filter_ms?: number;
    candidate_tpm_check_ms?: number;
    candidate_operation_check_ms?: number;
    candidate_volume_factor_ms?: number;
    candidate_scan_ms?: number;
    outer_retry_index?: number;
    inner_retry_index?: number;
    inner_retry_limit?: number;
  };
  // 实际出站代理：由 ProxyManager 在真正发请求处写入，反映真实路由（非上层配置引用）
  proxy_info?: RequestLogProxyInfo;
}

export interface RequestLogDetail extends RequestLog {
  request_body: Record<string, unknown>;
  request_headers: Record<string, unknown>;
  router_request_body: Record<string, unknown>;
  router_request_headers: Record<string, unknown>;
  router_request_path: string | null;
  router_response_body: unknown;
  response_body: Record<string, unknown>;
  response_headers: Record<string, unknown>;
  attempts: RequestLogAttempt[];
  channel_retry_attempts?: ChannelRetryAttempt[];
  total_duration_ms?: number;
  actual_attempt_count?: number;
  security_events?: RequestLogSecurityEvent[];
  // 归档态：archived=true 表示该日志已归档，仅保留元数据，7 个大字段为空 {}
  archived?: boolean;
  source?: "live" | "archive";
}

export interface RequestLogSecurityEvent {
  id: number;
  request_id?: string;
  event_type?: string;
  severity?: string;
  tag?: string;
  detail?: Record<string, unknown>;
  api_key?: string;
  model?: string;
  source_ip?: string;
  event_time?: number;
}

export interface ChannelRetryAttempt {
  attempt_no: number;
  started_at: number;
  finished_at: number;
  duration_ms: number;
  status: "success" | "error" | string;
  upstream_status?: number | string | null;
  error?: string;
}

export interface RequestLogAttempt {
  id: number;
  request_id: string;
  attempt_key: string;
  attempt_no: number;
  time: number;
  provider_name: string;
  provider_remark?: string;
  account_username: string;
  model: string;
  actual_model: string | null;
  upstream_returned_model: string | null;
  endpoint: string;
  success: boolean;
  status: string;
  stream: boolean;
  duration_ms: number | null;
  first_token_ms: number | null;
  client_type: string | null;
  session_id: string | null;
  upstream_status: string | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
  cached_tokens: number | null;
  cache_creation_tokens: number | null;
  has_error: boolean;
  error_preview: string;
  channel_retry_attempts?: ChannelRetryAttempt[];
  request_body: Record<string, unknown>;
  router_request_body: Record<string, unknown>;
  router_request_path: string | null;
  router_response_body: unknown;
  response_body: Record<string, unknown>;
  router_request_headers: Record<string, unknown>;
  response_headers: Record<string, unknown>;
  // 该 attempt 是否来自归档表（无 body）；以及是否因队列压力被剥离正文
  source?: "live" | "archive";
  archived?: boolean;
  payload_truncated?: boolean;
  payload_truncation_reason?: string;
  route_duration_ms?: number;
  candidate_collect_ms?: number;
  strategy_select_ms?: number;
  account_reserve_ms?: number;
  routing_redis_degraded?: boolean;
  redis_timeout_stage?: string;
  routing_detail?: {
    model_group_check_ms?: number;
    strategy_config_ms?: number;
    candidate_group_members_ms?: number;
    candidate_metadata_ms?: number;
    provider_filter_ms?: number;
    candidate_tpm_check_ms?: number;
    candidate_operation_check_ms?: number;
    candidate_volume_factor_ms?: number;
    candidate_scan_ms?: number;
    outer_retry_index?: number;
    inner_retry_index?: number;
    inner_retry_limit?: number;
  };
  // 实际出站代理：由 ProxyManager 在真正发请求处写入，反映真实路由（非上层配置引用）
  proxy_info?: RequestLogProxyInfo;
}

export interface PaginatedRequestLogs {
  total: number;
  rows: RequestLog[];
}

// ==================== 最近日志 /admin/recent-logs ====================

export interface RecentLog extends Record<string, unknown> {
  time: number;
  api_key: string;
  api_key_name: string;
  model: string;
  endpoint: string;
  status: string;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
  duration_ms: number | null;
  error: string | null;
  client_type: string | null;
}

// ==================== 概览统计 /admin/stats ====================

export interface ProviderStatItem {
  name: string;
  total_accounts: number;
  auth_ok: number;
  cooldown: number;
}

export interface TokenStatsEntry {
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cache_creation_tokens: number;
  requests: number;
}

export interface DashboardRankingItem {
  name: string;
  requests: number;
  tokens: number;
  token_share?: number;
  request_share?: number;
  success_rate?: number;
  failure_rate?: number;
  avg_duration_ms?: number;
  cache_hit_rate?: number;
  cached_tokens?: number;
  prompt_tokens?: number;
  success_requests?: number;
}

export interface DashboardRankings {
  model_usage_top?: DashboardRankingItem[];
  provider_usage_top?: DashboardRankingItem[];
  model_requests_top?: DashboardRankingItem[];
  provider_requests_top?: DashboardRankingItem[];
  provider_success_rate_top?: DashboardRankingItem[];
  model_failure_rate_top?: DashboardRankingItem[];
  provider_failure_rate_top?: DashboardRankingItem[];
  model_speed_top?: DashboardRankingItem[];
  provider_speed_top?: DashboardRankingItem[];
  model_cache_hit_top?: DashboardRankingItem[];
  provider_cache_hit_top?: DashboardRankingItem[];
  // 账号维度占比榜：按 account_username 聚合，过滤空账号。
  // 传 provider 过滤时即该渠道下各账号占比；不传为全平台账号占比。
  account_usage_top?: DashboardRankingItem[];
  account_requests_top?: DashboardRankingItem[];
  // 自定义模型（客户端请求名/模型组别名）占用榜，次要指标，可选展示。
  custom_model_usage_top?: DashboardRankingItem[];
}

export interface DashboardStats {
  grain: string;
  summary?: {
    requests: number;
    total_tokens: number;
    prompt_tokens: number;
    completion_tokens: number;
    cached_tokens: number;
    cache_creation_tokens: number;
    reasoning_tokens?: number;
    reasoning_requests?: number;
    reasoning_request_rate?: number;
    avg_duration_ms: number;
    error_count: number;
    retry_count: number;
    avg_prm: number;
    avg_tpm: number;
  };
  by_provider?: Array<{
    name: string;
    requests: number;
    tokens: number;
  }>;
  by_model?: Array<{
    name: string;
    requests: number;
    tokens: number;
  }>;
  rankings?: DashboardRankings;
  series?: Record<string, DashboardSeriesItem[]>;
}

export interface DashboardSeriesItem {
  bucket: number;
  name: string;
  value: number;
  problem?: string;
}

// ==================== 模型路由 ====================

export interface ModelRouteProvider extends Record<string, unknown> {
  name: string;
  remark: string;
  enabled: boolean;
  tags: string[];
  accounts: string[];
  models: string[];
}

export interface ModelGroupConfig extends Record<string, unknown> {
  name?: string;
  kind?: "custom" | "real";
  enabled?: boolean;
  remark?: string;
  models?: string[];
  aliases?: string[];
  provider_whitelist?: string[];
  provider_blacklist?: string[];
  selection_strategy?: string;
  backup_group?: string;
  backup_model_group?: string;
  response_model?: string;
  metadata_model?: string;
  metadata?: Record<string, unknown>;
  schemes?: Array<Record<string, unknown>>;
  active_scheme?: string;
  created_at?: number;
}

export interface ModelRoutingResponse {
  /** 专线已废弃；保留为可选以兼容旧响应或降级数据 */
  model_routes?: {
    routes: Array<Record<string, unknown>>;
  };
  model_groups: {
    groups: Record<string, ModelGroupConfig>;
  };
  providers: ModelRouteProvider[];
  models: Array<Record<string, unknown>>;
  api_keys?: Array<Record<string, unknown>>;
}

// ==================== 中转站（Relay） ====================

export interface RelaySite {
  id: number;
  name: string;
  base_url: string;
  framework: string;
  enabled?: boolean;
  username?: string;
  password?: string;
  access_token?: string;
  user_id?: string;
  session?: Record<string, unknown>;
  config?: Record<string, unknown>;
  last_checkin?: Record<string, unknown>;
  last_balance?: Record<string, unknown>;
  linked_provider_name?: string;
  created_at?: number;
  updated_at?: number;
  tasks?: RelayTask[];
  accounts?: RelaySiteAccount[];
  api_keys?: RelayApiKey[];
  bindings?: RelaySiteChannelBinding[];
  [key: string]: unknown;
}

export interface RelaySiteDetail extends RelaySite {
  accounts: RelaySiteAccount[];
  api_keys: RelayApiKey[];
  bindings: RelaySiteChannelBinding[];
  tasks: RelayTask[];
}

export interface RelayTask {
  id?: number;
  relay_site_id?: number;
  task_type?: string;
  enabled?: boolean;
  interval_minutes?: number;
  last_run_at?: number;
  last_result?: Record<string, unknown>;
  created_at?: number;
  updated_at?: number;
  [key: string]: unknown;
}

export interface RelaySiteAccount {
  id: number;
  relay_site_id?: number;
  access_token?: string;
  user_id?: string;
  balance?: Record<string, unknown>;
  checkin_status?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  created_at?: number;
  updated_at?: number;
  [key: string]: unknown;
}

export interface RelayApiKey {
  id: number;
  relay_site_id?: number;
  account_id?: number;
  relay_token_id?: string;
  name?: string;
  api_key?: string;
  metadata?: Record<string, unknown>;
  created_at?: number;
  updated_at?: number;
  [key: string]: unknown;
}

export interface RelaySiteChannelBinding {
  id: number;
  relay_site_id?: number;
  api_key_id: number;
  provider_name: string;
  channel_base_url?: string;
  models_path?: string;
  remark?: string;
  metadata?: Record<string, unknown>;
  created_at?: number;
  updated_at?: number;
  [key: string]: unknown;
}

// ==================== 通知 ====================

export interface Notification {
  id: number;
  title?: string;
  message?: string;
  status?: string;
  severity?: string;
  kind?: string;
  created_at?: number;
  [key: string]: unknown;
}

export interface PaginatedNotifications {
  items: Notification[];
  total: number;
  page: number;
  page_size: number;
  unread_count: number;
}

// ==================== 模型元数据 ====================

export interface ModelMetadata {
  name?: string;
  owned_by?: string;
  object?: string;
  created?: number;
  max_tokens?: number;
  max_context_tokens?: number;
  input_modalities?: string[];
  output_modalities?: string[];
  multimodal?: string[];
  function_calling?: boolean;
  auto_search?: boolean;
  auto_thinking?: boolean;
  capabilities?: Record<string, unknown>;
  icon_url?: string;
}

// ==================== 账号每日用量 ====================

export interface AccountDailyUsageResponse {
  ok: boolean;
  usage: Array<Record<string, unknown>>;
  daily_remaining: number | null;
  daily_limit: number | null;
  model_daily_remaining: Record<string, number>;
  model_daily_quota: Record<string, { limit: number; remaining: number; used: number }>;
  provider_name: string | null;
}

// ==================== 公用操作响应 ====================

export interface OkResponse {
  ok: boolean;
}

/**
 * 创建渠道响应：后端 POST /admin/custom-providers 返回 { ok, name }
 * name 为服务端自动生成/去重后的渠道名，用于后续按名保存 limit policy 等二级资源。
 */
export interface CreateProviderResponse extends OkResponse {
  name: string;
}

// ==================== 安全模块 ====================

export interface SecurityConfig {
  enabled: boolean;
  block_on_high: boolean;
  masking_enabled: boolean;
  detectors: {
    credential_leak: boolean;
    prompt_injection: boolean;
    input_validation: boolean;
  };
  input_limits: {
    max_message_size_bytes: number;
    max_messages: number;
  };
}

export interface SecurityEvent {
  id: number;
  request_id?: string;
  event_time?: string;
  event_type?: string;
  severity?: string;
  tag?: string;
  detail?: Record<string, unknown>;
  api_key?: string;
  model?: string;
  source_ip?: string;
}

export interface SecurityEventsResponse {
  items: SecurityEvent[];
  total: number;
  page: number;
  page_size: number;
}

export interface SecurityStats {
  total: number;
  by_severity: Record<string, number>;
  by_tag: Record<string, number>;
  recent: SecurityEvent[];
  hours: number;
}

export interface SensitiveRule {
  id: string;
  label: string;
  pattern: string;
  ignorecase: boolean;
  severity: 'high' | 'warn' | 'info';
  detect_enabled: boolean;
  mask_enabled: boolean;
  fake: string;
  group: number | null;
  enabled: boolean;
  builtin: boolean;
}

export interface RuleTestFragment {
  match: string;
  start: number;
  end: number;
}

export interface RuleTestMatch {
  rule_id: string;
  label: string;
  severity: string;
  fragments: RuleTestFragment[];
}

export interface RuleTestResponse {
  ok?: boolean;
  matches: RuleTestMatch[];
}