import request from "./client";

// ==================== 节点类型 ====================

/**
 * agent-compose 节点角色（列表投影后的顶层角色）。
 *
 * 后端把 passive_management 和 management 都投影成 "management"，两类管理节点
 * 靠 {@link NodeInfo.is_passive} 区分，所以列表里只会出现 execution / management。
 */
export type NodeRole = "execution" | "management" | "";

/**
 * onboard 时发给后端的角色线值。比 {@link NodeRole} 多一个 passive_management：
 * 「新建分组容器」发 passive_management、「新建管理节点」发 management、
 * 「添加执行节点」发 execution。
 */
export type OnboardRole = "execution" | "management" | "passive_management";
/** agent-compose 节点状态 */
export type NodeStatus = "pending" | "approved" | "revoked" | "unknown" | "";
/** 节点安装方式 */
export type NodeStartupMethod =
  | "standalone"
  | "systemd"
  | "docker"
  | "docker-compose";

/** daemon 已知的一个节点（ListNodes 归一后的形状） */
export interface NodeInfo {
  node_id: string;
  node_name: string;
  status: NodeStatus;
  role: NodeRole;
  /**
   * 管理节点是否为「纯分组容器」（passive_management）：只归拢执行节点、方便按
   * 分组授权，本身不是客户端、无凭证、不拨号。带客户端的管理节点为 false。
   * 执行节点恒为 false。role 已把两类管理节点都投影成 "management"，本字段是
   * 前端区分两者的唯一依据。
   */
  is_passive?: boolean;
  startup_method: NodeStartupMethod | "";
  manager_node_id: string;
  connected: boolean;
  last_heartbeat_at: string;
  active_session_ids: string[];
  capabilities: Record<string, string>;
}

/** OnboardNode 返回：节点 TOTP secret + 安装命令（secret 仅此一次可见） */
export interface OnboardResult {
  node_id: string;
  /** 节点专属 TOTP 凭证（base32），仅入驻时返回一次。 */
  secret: string;
  /** 标准 otpauth:// URI，可扫入验证器（可选）。 */
  otpauth_uri: string;
  install_command: string;
  script_url: string;
  launched: boolean;
  node: NodeInfo;
}

/** 管理端托管的节点运行程序（agent-compose-agent 跨平台构建） */
export interface NodeBinary {
  name: string;
  size: number;
  os: string;
  arch: string;
  url: string;
}

/** 分组绑定的节点（本地 GroupNode + daemon 实时状态） */
export interface GroupNodeBinding {
  group_id: string;
  node_id: string;
  node_name: string;
  node_role: NodeRole;
  status: NodeStatus;
  connected: boolean;
  manager_node_id: string;
  last_heartbeat_at: string;
  bound_at: number;
}

export interface OnboardNodePayload {
  role?: OnboardRole;
  startup_method?: NodeStartupMethod;
  node_name?: string;
  manager_node_id?: string;
  labels?: Record<string, string>;
}

/** 团队分组精简信息（用于「分配给分组」下拉） */
export interface TeamGroupLite {
  id: string;
  name: string;
}

// ==================== 节点控制面（管理后台，代理 daemon）====================

/** GET /api/v1/admin/nodes?status= */
export async function listNodes(status?: NodeStatus): Promise<NodeInfo[]> {
  const response = await request.get<{ nodes: NodeInfo[] }>(
    "/api/v1/admin/nodes",
    { params: status ? { status } : undefined },
  );
  return response.data.nodes ?? [];
}

/** POST /api/v1/admin/nodes/onboard */
export async function onboardNode(
  payload: OnboardNodePayload,
): Promise<OnboardResult> {
  const response = await request.post<OnboardResult>(
    "/api/v1/admin/nodes/onboard",
    payload,
  );
  return response.data;
}

/** POST /api/v1/admin/nodes/{nodeId}/approve */
export async function approveNode(nodeId: string): Promise<NodeInfo> {
  const response = await request.post<NodeInfo>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/approve`,
  );
  return response.data;
}

/** POST /api/v1/admin/nodes/{nodeId}/revoke */
export async function revokeNode(nodeId: string): Promise<NodeInfo> {
  const response = await request.post<NodeInfo>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/revoke`,
  );
  return response.data;
}

/** DELETE /api/v1/admin/nodes/{nodeId} —— 硬删除（从列表消失，不可恢复） */
export async function deleteNode(nodeId: string): Promise<{ deleted: boolean }> {
  const response = await request.delete<{ deleted: boolean }>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}`,
  );
  return response.data;
}

/** DELETE /api/v1/admin/nodes/{nodeId}/onboard —— 撤销入驻（未注册删记录/已注册吊销） */
export async function revokeOnboardNode(
  nodeId: string,
): Promise<{ deleted: boolean; revoked: boolean; node: NodeInfo }> {
  const response = await request.delete<{
    deleted: boolean;
    revoked: boolean;
    node: NodeInfo;
  }>(`/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/onboard`);
  return response.data;
}

/** POST /api/v1/admin/nodes/{nodeId}/move —— 把执行节点挪到另一管理节点下 */
export async function moveNode(
  nodeId: string,
  managerNodeId: string,
): Promise<NodeInfo> {
  const response = await request.post<NodeInfo>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/move`,
    { manager_node_id: managerNodeId },
  )
  return response.data
}

/** ManageEditor 返回：节点执行安装/升级后回报的编辑器版本。 */
export interface ManageEditorResult {
  node_id: string
  editor: string
  action: "install" | "upgrade"
  version: string
}

/** POST /api/v1/admin/nodes/{nodeId}/editors/{editor}/install —— 在线安装编辑器 CLI */
export async function installNodeEditor(
  nodeId: string,
  editor: string,
): Promise<ManageEditorResult> {
  const response = await request.post<ManageEditorResult>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/editors/${encodeURIComponent(editor)}/install`,
    undefined,
    { timeout: 620000 },
  )
  return response.data
}

/** POST /api/v1/admin/nodes/{nodeId}/editors/{editor}/upgrade —— 在线升级编辑器 CLI */
export async function upgradeNodeEditor(
  nodeId: string,
  editor: string,
): Promise<ManageEditorResult> {
  const response = await request.post<ManageEditorResult>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/editors/${encodeURIComponent(editor)}/upgrade`,
    undefined,
    { timeout: 620000 },
  )
  return response.data
}

/** 节点自升级结果：服务端下发升级命令后节点回报「已接受」。 */
export interface SelfUpgradeResult {
  node_id: string
  target_version: string
  download_url: string
  accepted: boolean
}

/** GET /api/v1/admin/nodes/latest-version —— 当前服务端托管的节点二进制版本 */
export async function getLatestNodeVersion(): Promise<string> {
  const response = await request.get<{ version: string }>(
    "/api/v1/admin/nodes/latest-version",
  )
  return response.data.version ?? ""
}

/** POST /api/v1/admin/nodes/{nodeId}/self-upgrade —— 令节点下载最新二进制并重启 */
export async function selfUpgradeNode(nodeId: string): Promise<SelfUpgradeResult> {
  const response = await request.post<SelfUpgradeResult>(
    `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/self-upgrade`,
    undefined,
    { timeout: 90000 },
  )
  return response.data
}

// ==================== 节点终端（宿主机 shell，仅管理员）====================

/**
 * 节点终端 WebSocket 路径 —— 管理端控制页连它开宿主机 shell。
 *
 * 返回相对路径，交给通用 `Terminal` 组件自行拼 ws/wss（它按当前页协议决定）。
 * 鉴权走 C 端 session cookie（WebSocket 握手会自动带上），所以 URL 里不放任何
 * 令牌——终端等价于宿主机 shell 权限，不该把凭据暴露在地址栏/日志里。
 */
export function nodeTerminalWsPath(nodeId: string): string {
  return `/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/terminal`;
}

export interface NodeHostFileEntry {
  name: string
  path: string
  is_dir: boolean
  size: number
}

export async function nodeHostFile(
  nodeId: string,
  payload: { path: string; operation: string; content?: string; destination?: string },
): Promise<{ path: string; entries?: NodeHostFileEntry[]; content?: string; truncated?: boolean; ok?: boolean }> {
  const response = await request.post(`/api/v1/admin/nodes/${encodeURIComponent(nodeId)}/files`, payload)
  return response.data
}


/** GET /api/v1/admin/nodes/binaries —— 列出可下载的 agent-compose-agent 构建 */
export async function listNodeBinaries(): Promise<NodeBinary[]> {
  const response = await request.get<{ binaries: NodeBinary[] }>(
    "/api/v1/admin/nodes/binaries",
  );
  return response.data.binaries ?? [];
}

/**
 * 下载一个节点运行程序（或 checksums 文件）。
 *
 * 走 axios 以带上 session cookie / Bearer；拿到 blob 后触发浏览器另存为。
 * 直接 ``<a href>`` 会丢鉴权头导致 401。
 */
export async function downloadNodeBinary(name: string): Promise<void> {
  const response = await request.get<Blob>(
    `/api/v1/admin/nodes/binaries/${encodeURIComponent(name)}`,
    { responseType: "blob", timeout: 120000 },
  );
  const blob = response.data;
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}

// ==================== 节点 ↔ 分组绑定（管理后台）====================

/** GET /api/v1/admin/groups/{groupId}/nodes */
export async function listGroupNodes(
  groupId: string,
): Promise<GroupNodeBinding[]> {
  const response = await request.get<{ nodes: GroupNodeBinding[] }>(
    `/api/v1/admin/groups/${encodeURIComponent(groupId)}/nodes`,
  );
  return response.data.nodes ?? [];
}

/** POST /api/v1/admin/groups/{groupId}/nodes —— 分配节点给分组 */
export async function bindGroupNode(
  groupId: string,
  nodeId: string,
): Promise<GroupNodeBinding> {
  const response = await request.post<GroupNodeBinding>(
    `/api/v1/admin/groups/${encodeURIComponent(groupId)}/nodes`,
    { node_id: nodeId },
  );
  return response.data;
}

/** DELETE /api/v1/admin/groups/{groupId}/nodes/{nodeId} */
export async function unbindGroupNode(
  groupId: string,
  nodeId: string,
): Promise<void> {
  await request.delete(
    `/api/v1/admin/groups/${encodeURIComponent(groupId)}/nodes/${encodeURIComponent(nodeId)}`,
  );
}

/** GET /api/v1/teams/groups —— 团队分组列表（用于分配下拉） */
export async function listGroups(): Promise<TeamGroupLite[]> {
  const response = await request.get<{ groups: Array<{ id: string; name: string }> }>(
    "/api/v1/teams/groups",
  );
  return (response.data.groups ?? []).map((g) => ({ id: g.id, name: g.name }));
}
