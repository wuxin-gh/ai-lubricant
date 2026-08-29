/**
 * 用户侧「内置工具」API 客户端（CDP 浏览器 / 邮箱账户 / 未来同类）。
 *
 * 直连后端 `/api/v1/users/builtin-tools/*`，用 monkeycode C 端 session cookie
 * 鉴权（`credentials: "include"`），不携带 admin token。后端严格按
 * `owner_user_id == 当前用户` 隔离——用户只能看/改自己拥有的实例。
 *
 * 内置工具是「用户拥有实例 + 面向使用方的 token」的能力，与外部 MCP 市场分开：
 * 一个实例 = 一个浏览器 / 一个邮箱账户；token 分自用（agent/node/user，不显示明文）
 * 与分享外部（external，可复制明文）。token 明文只在签发/轮换时一次性返回。
 */

const BASE = "/api/v1/users/builtin-tools"

async function toolFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`${BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  })
  if (!r.ok) {
    let detail = `HTTP ${r.status}`
    try {
      const data = await r.json()
      detail = data?.detail || data?.message || detail
    } catch {
      // ignore parse error, keep default detail
    }
    throw new Error(detail)
  }
  const text = await r.text()
  return (text ? JSON.parse(text) : {}) as T
}

// ==================== 类型 ====================

export type ToolKind = "cdp" | "mail" | "device"
export type TokenTargetType = "agent" | "node" | "user" | "external"
export type TokenStatus = "active" | "disabled"
export type DetailType = "cdp_client" | "mail_account" | "mail_address" | "device"

export interface BuiltinToolInstance {
  id: number
  tool_kind: ToolKind
  owner_user_id: string
  name: string
  enabled: boolean
  created_at?: string
  updated_at?: string
}

export interface BuiltinToolToken {
  id: number
  instance_id: number | null
  service_id: number | null
  token_hint?: string | null
  target_type: TokenTargetType
  target_id?: string | null
  display_token: boolean
  status: TokenStatus
  expires_at?: string | null
  created_at?: string
  updated_at?: string
}

export interface BuiltinToolDetail {
  id: number
  instance_id: number
  detail_type: DetailType
  revision: number
  _secrets?: Record<string, { state: "set" | "unset" }>
  [key: string]: unknown
}

// ==================== 实例 ====================

export function listInstances(toolKind?: ToolKind): Promise<{ instances: BuiltinToolInstance[] }> {
  const q = toolKind ? `?tool_kind=${encodeURIComponent(toolKind)}` : ""
  return toolFetch(`/instances${q}`)
}

export function createInstance(body: {
  tool_kind: ToolKind
  name: string
  enabled?: boolean
}): Promise<BuiltinToolInstance> {
  return toolFetch(`/instances`, { method: "POST", body: JSON.stringify(body) })
}

export function updateInstance(
  id: number,
  body: { name?: string; enabled?: boolean },
): Promise<BuiltinToolInstance> {
  return toolFetch(`/instances/${id}`, { method: "PUT", body: JSON.stringify(body) })
}

export function deleteInstance(id: number): Promise<{ deleted: boolean }> {
  return toolFetch(`/instances/${id}`, { method: "DELETE" })
}

// ==================== token ====================

export function listTokens(instanceId: number): Promise<{ tokens: BuiltinToolToken[] }> {
  return toolFetch(`/instances/${instanceId}/tokens`)
}

export function issueToken(
  instanceId: number,
  body: {
    target_type: TokenTargetType
    target_id?: string | null
    display_token?: boolean
    expires_at?: string | null
  },
): Promise<{ token: BuiltinToolToken; plaintext: string }> {
  return toolFetch(`/instances/${instanceId}/tokens`, {
    method: "POST",
    body: JSON.stringify(body),
  })
}

export function rotateToken(tokenId: number): Promise<{ token: BuiltinToolToken; plaintext: string }> {
  return toolFetch(`/tokens/${tokenId}/rotate`, { method: "POST" })
}

export function setTokenStatus(tokenId: number, status: TokenStatus): Promise<BuiltinToolToken> {
  return toolFetch(`/tokens/${tokenId}/status`, {
    method: "PUT",
    body: JSON.stringify({ status }),
  })
}

export function deleteToken(tokenId: number): Promise<{ deleted: boolean }> {
  return toolFetch(`/tokens/${tokenId}`, { method: "DELETE" })
}

// ==================== 明细 ====================

export function listDetails(
  instanceId: number,
  detailType?: DetailType,
): Promise<{ details: BuiltinToolDetail[] }> {
  const q = detailType ? `?detail_type=${encodeURIComponent(detailType)}` : ""
  return toolFetch(`/instances/${instanceId}/details${q}`)
}

export function createDetail(
  instanceId: number,
  body: { detail_type: DetailType; data: Record<string, unknown> },
): Promise<BuiltinToolDetail> {
  return toolFetch(`/instances/${instanceId}/details`, {
    method: "POST",
    body: JSON.stringify(body),
  })
}

export function updateDetail(
  detailId: number,
  body: { data: Record<string, unknown>; expected_revision?: number | null },
): Promise<BuiltinToolDetail> {
  return toolFetch(`/details/${detailId}`, { method: "PUT", body: JSON.stringify(body) })
}

export function deleteDetail(detailId: number): Promise<{ deleted: boolean }> {
  return toolFetch(`/details/${detailId}`, { method: "DELETE" })
}

// ==================== CDP 客户端（连接 token 存 cdp_client 明细行） ====================
//
// 一个 CDP 实例 = 一个容器；其下每个 cdp_client 明细 = 一个浏览器客户端。创建客户端
// 即签发一个连接 token（给 Chrome 扩展 WS 首帧 auth protocol 2 用），明文只此一次返回。
// client_id = 明细行 id。轮换/撤销都作用在明细行的 token_hash 上。

/** CDP 客户端明细：cdp_client detail 的展示形状（token_hash 已脱敏，只留 hint）。 */
export interface CdpClient extends BuiltinToolDetail {
  name?: string
  enabled?: boolean
  token_hint?: string
  client_id?: string
  /** 可操作 agent 列表：网页对话面板据此列出该客户端可驱动的 agent。 */
  agent_ids?: number[]
}

export function listCdpClients(instanceId: number): Promise<{ details: CdpClient[] }> {
  return listDetails(instanceId, "cdp_client") as Promise<{ details: CdpClient[] }>
}

export function createCdpClient(
  instanceId: number,
  name: string,
): Promise<{ client: CdpClient; token: string }> {
  return toolFetch(`/instances/${instanceId}/cdp-clients`, {
    method: "POST",
    body: JSON.stringify({ name }),
  })
}

export function rotateCdpToken(detailId: number): Promise<{ client: CdpClient; token: string }> {
  return toolFetch(`/details/${detailId}/rotate-cdp-token`, { method: "POST" })
}

export function revokeCdpToken(detailId: number): Promise<{ client: CdpClient }> {
  return toolFetch(`/details/${detailId}/revoke-cdp-token`, { method: "POST" })
}

/** CDP 连接信息（只读）：给扩展用的桥接 WS 地址 + 扩展下载地址。所有 CDP 实例共用一套。 */
export interface CdpConnectionInfo {
  ws_session_url: string
  extension_download_url: string
  extension_file_name: string
}

export function getCdpConnectionInfo(): Promise<CdpConnectionInfo> {
  return toolFetch(`/cdp/connection-info`)
}

/** CDP 实时会话快照（按实例隔离后只含本实例客户端的 context/clients/pages）。 */
export interface CdpSessionContext {
  context_id?: string
  clients?: Array<{
    client_id: string
    name?: string
    connected: boolean
    pages?: Array<{
      id: string
      url?: string
      title?: string
      active: boolean
      status?: string
    }>
    active_count?: number
  }>
  active_count?: number
}

export function getCdpInstanceSessions(instanceId: number): Promise<{ contexts: CdpSessionContext[] }> {
  return toolFetch(`/instances/${instanceId}/cdp-sessions`)
}

/** 更新 CDP 客户端明细（改名/启停/可操作 agent，走通用 detail update）。 */
export function updateCdpClient(
  detailId: number,
  body: { name?: string; enabled?: boolean; agent_ids?: number[] },
): Promise<CdpClient> {
  return toolFetch(`/details/${detailId}`, { method: "PUT", body: JSON.stringify({ data: body }) })
}

/** 删除 CDP 客户端明细（走通用 detail delete）。 */
export function deleteCdpClient(detailId: number): Promise<{ deleted: boolean }> {
  return toolFetch(`/details/${detailId}`, { method: "DELETE" })
}

// ==================== 邮箱：账户 + 转发别名 ====================
//
// 一个邮箱实例 = 一个容器；其下一条 mail_account 明细 + N 条 mail_address 明细（转发别名）。
// password/secret_key 是 secret 字段，落 secret_data，对外只暴露 _secrets 的 set/unset。

export interface MailAccount extends BuiltinToolDetail {
  display_name?: string
  mailbox_type?: string
  base_url?: string
  username?: string
  mail_suffix?: string
  enabled?: boolean
}

export interface MailAddress extends BuiltinToolDetail {
  address?: string
  source_address?: string
}

export function createMailAccount(
  instanceId: number,
  body: {
    display_name: string
    mailbox_type?: string
    base_url?: string
    username?: string
    mail_suffix?: string
    password?: string
    secret_key?: string
    enabled?: boolean
  },
): Promise<MailAccount> {
  return toolFetch(`/instances/${instanceId}/mail-accounts`, {
    method: "POST",
    body: JSON.stringify(body),
  }) as Promise<MailAccount>
}

export function createMailAddress(
  instanceId: number,
  body: { address: string; source_address?: string },
): Promise<MailAddress> {
  return toolFetch(`/instances/${instanceId}/mail-addresses`, {
    method: "POST",
    body: JSON.stringify(body),
  }) as Promise<MailAddress>
}

// ==================== 邮件实时查询（获取 / 搜索）====================
//
// 用户侧实时查询本邮箱实例的当前邮件（owner 隔离）。逻辑对应旧市场 admin 端的
// query_messages action，但只查自己拥有的实例。字段宽松（对齐上游邮件形状）。

/** 一封邮件的宽松形状（上游字段各异，展示层按需读取）。 */
export type MailMessage = Record<string, unknown>

export interface MailQueryResult {
  requested_address: string
  received_address: string
  messages: MailMessage[]
  count: number
  limit: number
  offset: number
}

export function queryMailMessages(
  instanceId: number,
  body: { address?: string; keyword?: string; limit?: number; offset?: number } = {},
): Promise<MailQueryResult> {
  return toolFetch(`/instances/${instanceId}/mail-query`, {
    method: "POST",
    body: JSON.stringify(body),
  })
}

export interface BuiltinMcpTool {
 name: string
 description: string
 inputSchema: Record<string, unknown>
}

export interface BuiltinMcpResource {
 name: string
 title: string
 cardinality?: string | null
 capabilities: string[]
 ui?: Record<string, unknown>
}

export interface BuiltinMcpIntegration {
 tool_kind: ToolKind
 service_name: string
 display_name: string
 description: string
 transport: "sse"
 sse_url: string
 token_url: string
 config_template: Record<string, unknown>
 tools: BuiltinMcpTool[]
 resources: BuiltinMcpResource[]
 actions: Array<{ name: string; title: string; inputSchema: Record<string, unknown> }>
 views: Array<{ name: string; title: string }>
 runtime_status?: string | null
 enabled: boolean
}

export function getBuiltinMcpIntegration(toolKind: ToolKind): Promise<BuiltinMcpIntegration> {
 return toolFetch(`/mcp-integration/${encodeURIComponent(toolKind)}`)
}

export function formatExternalMcpConfig(
 integration: BuiltinMcpIntegration,
 plaintextToken: string,
): string {
 const config = JSON.parse(JSON.stringify(integration.config_template)) as Record<string, unknown>
 const replace = (value: unknown): unknown => {
 if (typeof value === "string") return value.replaceAll("<TOKEN>", plaintextToken)
 if (Array.isArray(value)) return value.map(replace)
 if (value && typeof value === "object") {
 return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, replace(v)]))
 }
 return value
 }
 return JSON.stringify(replace(config), null,2)
}

// ==================== 对外开放（external MCP 分享）====================
//
// 「对外开放」是把某实例的 MCP 能力开放给外部平台使用：签发 target_type=external
// 的统一 MCP 访问 token（display_token=true，可复制明文），配合接入地址/参数说明。
// 用户侧只创建/管理 external；agent/node/user 由服务自动签发，在管理端可见。

export function listExternalOpenings(instanceId: number): Promise<{ tokens: BuiltinToolToken[] }> {
  return listTokens(instanceId)
}

export function createExternalOpening(
  instanceId: number,
  body?: { target_id?: string | null; expires_at?: string | null },
): Promise<{ token: BuiltinToolToken; plaintext: string }> {
  return issueToken(instanceId, {
    target_type: "external",
    target_id: body?.target_id ?? null,
    display_token: true,
    expires_at: body?.expires_at ?? null,
  })
}

// ==================== 设备控制：配对码 + 在线设备 + 解除配对 ====================
//
// 一个设备实例 = 一个容器；其下每条 device 明细 = 一台已配对的手机。配对码 10 分钟
// 有效、单次使用（Redis GETDEL），明文不落库。配对成功返回 {device_id, token}，App
// 落盘长期 token，下次拨 /mcp/device-control/ws/device 注册。在线态来自 driver 快照。

/** 设备明细：device detail 的展示形状（token_hash 已脱敏，只留 hint）。 */
export interface DeviceRow extends BuiltinToolDetail {
  name?: string
  device_id?: string
  enabled?: boolean
  token_hint?: string
  device_info?: Record<string, unknown>
  // 列表端点（listInstanceDevices）额外注入的运行态字段：
  online?: boolean
  capabilities?: string[]
  last_seen?: string | null
  in_flight?: number
}

export interface DeviceListRow {
  detail_id: number
  device_id: string
  name: string
  enabled: boolean
  token_hint: string
  device_info: Record<string, unknown>
  online: boolean
  capabilities: string[]
  last_seen?: string | null
  in_flight?: number
  // 节点托管设备（node-ios）才有：register 帧带 node_id，服务端 join 出宿主节点摘要。
  // 普通设备（安卓 App / 无节点的独立 host）这两个字段不存在，前端据此分两种渲染。
  node_id?: string
  node?: DeviceHostNode
}

/** 宿主节点摘要：设备控制页据此显示节点名/版本/可升级角标。 */
export interface DeviceHostNode {
  node_id: string
  name: string
  role: string
  online: boolean
  client_version: string
  needs_upgrade: boolean
  can_upgrade: boolean
}

/** 配对码生成结果：明文只此一次返回，10 分钟 TTL、单次使用。 */
export interface PairingCode {
  code: string
  ttl: number
}

export function mintPairingCode(
  instanceId: number,
  label?: string,
): Promise<PairingCode> {
  return toolFetch(`/instances/${instanceId}/pairing-codes`, {
    method: "POST",
    body: JSON.stringify({ label: label ?? "" }),
  })
}

export function listInstanceDevices(instanceId: number): Promise<{ devices: DeviceListRow[] }> {
  return toolFetch(`/instances/${instanceId}/devices`)
}

export function revokeDevice(detailId: number): Promise<{ device: DeviceRow }> {
  return toolFetch(`/details/${detailId}/revoke-device`, { method: "POST" })
}
