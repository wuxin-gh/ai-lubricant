/**
 * Console-side node types.
 *
 * The task runtime is a chosen agent-compose node (hosts/images/VMs were
 * removed). Users see the nodes their groups were granted via the read-only
 * aggregate endpoint ``GET /api/v1/teams/my-nodes`` (mapped to the
 * ``v1UsersNodesList`` method in endpointMap). The shape mirrors the backend
 * ``_binding_dict`` from ``nodes_service``.
 *
 * This is distinct from the admin-port ``@/@admin-port/api/nodes`` client,
 * which speaks the admin axios instance and the daemon control-plane shape;
 * here we only consume the user-facing binding view through ``apiRequest``.
 */

/** A node bound to one of the user's groups, enriched with live daemon state. */
export interface NodeInfo {
  group_id: string;
  node_id: string;
  node_name: string;
  /** Snapshot of the node role at bind time: execution | management. */
  node_role: string;
  /**
   * A management node with no dial-in client (pure grouping container):
   * surfaced so the tree view can distinguish it from a manageable management
   * client. Execution nodes are always false.
   */
  is_passive?: boolean;
  /** Live daemon status: pending | approved | revoked | unknown. */
  status: string;
  connected: boolean;
  manager_node_id: string;
  last_heartbeat_at: string;
  /** Live machine labels (os/arch/cpu/memory/providers/client_version/…). */
  capabilities?: Record<string, string>;
  /**
   * Operator-configured placement capacity (max concurrent sessions +
   * allocatable CPU cores / memory bytes). Absent/empty = unlimited.
   */
  capacity?: { max_sessions?: number; cpu_total?: number; memory_total?: number };
  /** Live count of sessions currently placed on this node (concurrency). */
  active_sessions?: number;
  /** Static count of non-deleted editors assigned to this node. */
  editor_occupancy?: number;
  bound_at: number;
  /**
   * Display-only tree context: a management node surfaced ONLY so its granted
   * execution child has a visible parent row. The user was NOT granted this
   * management node — it carries no binding and no management rights, so the UI
   * must render it as read-only grouping context, never as a controllable node.
   */
  display_only?: boolean;
}

/**
 * A node is selectable for a session only when it is an execution node that is
 * approved, currently connected, and (when the operator configured a capacity)
 * still has a free concurrent-session slot. Display-only management context
 * rows are never selectable.
 */
export function isNodeUsable(node: NodeInfo): boolean {
  if (node.node_role !== "execution" || node.status !== "approved" || !node.connected) return false;
  if (node.display_only) return false;
  const maxSessions = node.capacity?.max_sessions || 0;
  if (maxSessions > 0 && (node.active_sessions || 0) >= maxSessions) return false;
  return true;
}

/** Node role → human label (execution/management). */
export const NODE_ROLE_LABEL: Record<string, string> = {
  execution: "执行节点",
  management: "管理节点",
};

/** "占用 n / 容量 m" for an execution node; "" when no capacity configured. */
export function nodeCapacityLabel(node: NodeInfo): string {
  const maxSessions = node.capacity?.max_sessions || 0
  const active = node.active_sessions || 0
  if (maxSessions > 0) return `会话 ${active}/${maxSessions}`
  return active > 0 ? `会话 ${active}` : ""
}

/** "编辑器 n" occupancy label; "" when no editor is assigned. */
export function nodeEditorOccupancyLabel(node: NodeInfo): string {
  const count = node.editor_occupancy || 0
  return count > 0 ? `编辑器 ${count}` : ""
}

/** Live daemon status → badge label + tone className. */
export const NODE_STATUS_META: Record<string, { label: string; className: string }> = {
  pending: { label: "待审批", className: "text-orange-600 dark:text-orange-400" },
  approved: { label: "已审批", className: "text-green-600 dark:text-green-400" },
  revoked: { label: "已吊销", className: "text-muted-foreground" },
  unknown: { label: "未知", className: "text-muted-foreground" },
};
