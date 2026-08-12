export type TaskProvider = "claude" | "codex" | "opencode"

export interface UserTaskKeyMetadata {
  key_id: number
  name?: string
  key_masked: string
  version?: number
  disabled: boolean
  expires_at?: number | string | null
  usage_limit?: Record<string, number>
}

export interface UserTaskSummary {
  id: string
  user_id?: string
  kind: string
  sub_type?: string | null
  task_role?: string | null
  title?: string | null
  content: string
  summary?: string | null
  status: string
  provider: TaskProvider | string
  cli_name?: string | null
  node_id?: string | null
  node_session_id?: string | null
  project_id?: string | null
  model_id?: string | null
  models?: string[]
  git_identity_id?: string | null
  repo_url?: string | null
  branch?: string | null
  mode?: string | null
  mode_label?: string | null
  workspace_state?: string | null
  api_key_id?: number | null
  parent_api_key_id?: number | null
  api_key?: UserTaskKeyMetadata | null
  usage_limit?: Record<string, number>
  created_at?: string | null
  last_active_at?: string | null
  completed_at?: string | null
}

export interface UserTaskDetail extends UserTaskSummary {
  log_store?: string | null
}

export interface CreateUserTaskPayload {
  content: string
  node_id?: string
  provider?: TaskProvider
  cli_name?: TaskProvider
  model_id?: string
  models?: string[]
  git_identity_id?: string
  repo?: { repo_url?: string; branch?: string; commit?: string }
  extra?: { project_id?: string; issue_id?: string; skill_ids?: string[]; plugin_ids?: string[] }
  mode?: string
  parent_api_key_id?: number
  usage_limit?: Record<string, number>
  expires_at?: number
  expected_client_id?: string
  bootstrap_content?: string
  prompt_id?: string
  skill_config?: Array<Record<string, unknown>>
  mcp_config?: Array<Record<string, unknown>>
  plugin_config?: Array<Record<string, unknown>>
  task_type?: string
  sub_type?: string
  task_role?: string
}

export interface UserTaskList {
  total: number
  page: number
  page_size: number
  rows: UserTaskSummary[]
}

export interface UserTaskStats {
  input_tokens: number
  output_tokens: number
  total_tokens: number
}

export interface UserTaskLog {
  id: number
  request_id?: string
  request_path?: string
  model?: string
  status_code?: number
  total_tokens?: number
  created_at?: string | number
  [key: string]: unknown
}

export interface UserTaskFileResponse {
  path: string
  is_dir: boolean
  entries?: Array<Record<string, unknown>>
  count?: number
  content?: string
  encoding?: "utf-8" | "base64"
  truncated?: boolean
}

export interface UserTaskTerminal {
  id: string
  current_command?: string
  running?: boolean
  created_at?: string | number | null
  [key: string]: unknown
}

async function taskFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    credentials: "include",
    ...init,
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(init?.headers || {}),
    },
  })
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = body?.detail
    throw new Error(typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : `HTTP ${response.status}`)
  }
  return body as T
}

const base = "/api/v1/users/tasks"
const idPath = (taskId: string) => `${base}/${encodeURIComponent(taskId)}`

export function listUserTasks(params: { page?: number; page_size?: number; project_id?: string } = {}): Promise<UserTaskList> {
  const query = new URLSearchParams()
  if (params.page) query.set("page", String(params.page))
  if (params.page_size) query.set("page_size", String(params.page_size))
  if (params.project_id) query.set("project_id", params.project_id)
  return taskFetch(`${base}${query.size ? `?${query}` : ""}`)
}

export function getUserTask(taskId: string): Promise<UserTaskDetail> {
  return taskFetch(idPath(taskId))
}

export function createUserTask(payload: CreateUserTaskPayload): Promise<UserTaskDetail> {
  return taskFetch(base, { method: "POST", body: JSON.stringify(payload) })
}

export function updateUserTask(taskId: string, payload: { title?: string; summary?: string }): Promise<{ ok: boolean }> {
  return taskFetch(idPath(taskId), { method: "PUT", body: JSON.stringify(payload) })
}

export function stopUserTask(taskId: string): Promise<{ ok: boolean }> {
  return taskFetch(`${base}/stop?task_id=${encodeURIComponent(taskId)}`, { method: "PUT" })
}

export function deleteUserTask(taskId: string): Promise<{ deleted: boolean }> {
  return taskFetch(idPath(taskId), { method: "DELETE" })
}

export function sendUserTaskMessage(taskId: string, content: string): Promise<{ accepted: boolean }> {
  return taskFetch(`${idPath(taskId)}/messages`, { method: "POST", body: JSON.stringify({ content }) })
}

export function cancelUserTask(taskId: string): Promise<{ accepted: boolean }> {
  return taskFetch(`${idPath(taskId)}/cancel`, { method: "POST" })
}

export function restartUserTask(taskId: string): Promise<{ restarted: boolean }> {
  return taskFetch(`${idPath(taskId)}/restart`, { method: "POST" })
}

export function getUserTaskStats(taskId: string): Promise<UserTaskStats> {
  return taskFetch(`${idPath(taskId)}/stats`)
}

export function listUserTaskLogs(taskId: string, limit = 100, offset = 0): Promise<{ total?: number; rows?: UserTaskLog[]; logs?: UserTaskLog[] }> {
  return taskFetch(`${idPath(taskId)}/logs?limit=${limit}&offset=${offset}`)
}

export function getUserTaskLog(taskId: string, logId: number): Promise<UserTaskLog> {
  return taskFetch(`${idPath(taskId)}/logs/${logId}`)
}

export function getUserTaskFiles(taskId: string, path = "/"): Promise<UserTaskFileResponse> {
  return taskFetch(`${idPath(taskId)}/files?path=${encodeURIComponent(path)}`)
}

export function listUserTaskTerminals(taskId: string): Promise<{ terminals: UserTaskTerminal[] }> {
  return taskFetch(`${idPath(taskId)}/terminals`)
}

export function deleteUserTaskTerminal(taskId: string, terminalId: string): Promise<unknown> {
  return taskFetch(`${idPath(taskId)}/terminals/${encodeURIComponent(terminalId)}`, { method: "DELETE" })
}

export function disableUserTaskKey(taskId: string): Promise<unknown> {
  return taskFetch(`${idPath(taskId)}/api-key/disable`, { method: "POST" })
}

export function rotateUserTaskKey(taskId: string): Promise<unknown> {
  return taskFetch(`${idPath(taskId)}/api-key/rotate`, { method: "POST" })
}

export function resolveLegacyTaskSession(sessionId: string): Promise<{ task_id: string }> {
  return taskFetch(`${base}/legacy-session/${encodeURIComponent(sessionId)}`)
}

export function userTaskEventsUrl(taskId: string): string {
  return `${idPath(taskId)}/events`
}

export function userTaskTerminalUrl(taskId: string, terminalId?: string): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:"
  const query = terminalId ? `?terminal_id=${encodeURIComponent(terminalId)}` : ""
  return `${protocol}//${window.location.host}${idPath(taskId)}/terminals/connect${query}`
}
