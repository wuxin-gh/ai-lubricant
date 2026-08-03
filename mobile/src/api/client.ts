/**
 * 轻量 HTTP 客户端。
 *
 * 鉴权沿用 Web 端的会话 Cookie（monkeycode_ai_session）。React Native 的原生网络层
 * （iOS NSURLSession / Android OkHttp）会自动持久化并回传 Cookie，因此登录成功后
 * 后续请求无需手动携带 token。
 */
import type {
  AddGitIdentityReq,
  ApiEnvelope,
  CheckModelResp,
  CreateModelReq,
  CreateProjectReq,
  CreateTaskReq,
  GitIdentity,
  ListProjectResp,
  ListTaskResp,
  Model,
  Node,
  Project,
  ProjectTask,
  ProviderModelItem,
  Skill,
  UpdateGitIdentityReq,
  UpdateModelReq,
  UserStatus,
} from './types';
import { base64Encode } from '@/messages/base64';
import { normalizeData } from './endpointMap';

export const DEFAULT_BASE_URL = 'https://monkeycode-ai.com';

let baseUrl = DEFAULT_BASE_URL;
let basicAuth = ''; // 形如 "user:pass"，用于连接带 HTTP Basic Auth 的测试环境（反向代理层鉴权）
let onUnauthorized: (() => void) | null = null;

export function setBaseUrl(url: string) {
  baseUrl = url.replace(/\/+$/, '');
}
export function getBaseUrl() {
  return baseUrl;
}

export function setBasicAuth(v: string) {
  basicAuth = (v || '').trim();
}
export function getBasicAuth() {
  return basicAuth;
}
/** 测试环境的 Basic Auth 头（未设置时为空对象，可安全展开）。 */
export function authHeaders(): Record<string, string> {
  if (!basicAuth) return {};
  // 用应用自带的 base64（不依赖 btoa —— Hermes 上 btoa 可能缺失，会让 Basic Auth 头静默丢失，
  // 表现为 Android 下载 401 而 iOS 因系统凭据缓存仍可用）。
  return { Authorization: `Basic ${base64Encode(basicAuth)}` };
}
/** 拆出 Basic Auth 的用户名/密码（给 WebView 的 basicAuthCredential 用）。 */
export function basicAuthCredential(): { username: string; password: string } | undefined {
  if (!basicAuth) return undefined;
  const i = basicAuth.indexOf(':');
  return i < 0 ? { username: basicAuth, password: '' } : { username: basicAuth.slice(0, i), password: basicAuth.slice(i + 1) };
}

/**
 * 建一个带 Basic Auth 头的 WebSocket。
 * RN 的 WebSocket 支持第三个 options 参数透传请求头（TS 类型未声明，故 cast）；
 * 没设置 Basic Auth 时 headers 为空对象，无副作用。
 */
export function openWebSocket(url: string): WebSocket {
  const WS = WebSocket as unknown as { new (url: string, protocols: undefined, options: { headers: Record<string, string> }): WebSocket };
  return new WS(url, undefined, { headers: authHeaders() });
}

/**
 * 把可能是相对路径的资源地址（头像等）解析成绝对地址。
 * 浏览器里相对地址会按同源自动补全，但 RN 的 <Image> 必须是绝对地址。
 */
export function resolveAssetUrl(url?: string | null): string | undefined {
  const u = (url || '').trim();
  if (!u) return undefined;
  if (/^(https?:)?\/\//i.test(u) || u.startsWith('data:')) return u; // 已是绝对地址 / data URI
  const b = baseUrl.replace(/\/+$/, '');
  return u.startsWith('/') ? `${b}${u}` : `${b}/${u}`;
}
export function setUnauthorizedHandler(fn: (() => void) | null) {
  onUnauthorized = fn;
}

export class ApiError extends Error {
  constructor(
    message: string,
    public code?: number,
    public status?: number,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

type Query = Record<string, string | number | boolean | undefined | null>;

function buildQuery(query?: Query): string {
  if (!query) return '';
  const parts: string[] = [];
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null || v === '') continue;
    parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`);
  }
  return parts.length ? `?${parts.join('&')}` : '';
}

interface RequestOpts {
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
  query?: Query;
  body?: unknown;
}

export async function request<T = unknown>(
  path: string,
  opts: RequestOpts = {},
): Promise<ApiEnvelope<T>> {
  const { method = 'GET', query, body } = opts;
  const url = `${baseUrl}${path}${buildQuery(query)}`;

  const headers: Record<string, string> = { ...authHeaders() };
  if (body) headers['Content-Type'] = 'application/json';

  let res: Response;
  try {
    res = await fetch(url, {
      method,
      credentials: 'include',
      headers: Object.keys(headers).length ? headers : undefined,
      body: body != null ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    throw new ApiError((e as Error)?.message || '网络错误');
  }

  if (res.status === 401) {
    onUnauthorized?.();
    throw new ApiError('登录已过期，请重新登录', undefined, 401);
  }

  let json: unknown = null;
  try {
    json = await res.json();
  } catch {
    // 某些接口（如登出）成功时无 JSON 体；解析失败按状态码处理
    if (!res.ok) {
      throw new ApiError(`请求失败（${res.status}）`, undefined, res.status);
    }
    return { code: 0 } as ApiEnvelope<T>;
  }

  // 后端 FastAPI 的 C 端接口大多返回裸 REST JSON（{rows,total,...} 或裸对象/数组），
  // 只有 /status、/oidc/default-team 仍返回 {code,message,data} 信封。
  // 这里统一：信封里的错误码照旧抛；否则把裸体包成 {code:0, data: body}，
  // 再按 path 套 transform 重映射成 wrapper 期望的形状（见 endpointMap.ts）。
  if (json && typeof json === 'object' && typeof (json as any).code === 'number' && (json as any).code !== 0) {
    throw new ApiError((json as any).message || '请求失败', (json as any).code, res.status);
  }
  if (!res.ok) {
    const detail = (json as any)?.detail || (json as any)?.message;
    throw new ApiError(typeof detail === 'string' && detail ? detail : `请求失败（${res.status}）`, undefined, res.status);
  }
  const data = normalizeData(method, path, json);
  return { code: 0, message: '', data } as ApiEnvelope<T>;
}

/* ----------------------------- 具体接口 ----------------------------- */

export function login(email: string, password: string, captchaToken: string) {
  return request<UserStatus>('/api/v1/users/password-login', {
    method: 'POST',
    body: { email, password, captcha_token: captchaToken },
  });
}

export function logout() {
  return request('/api/v1/users/logout', { method: 'POST' }).catch(() => undefined);
}

export async function getUserStatus(): Promise<UserStatus> {
  const resp = await request<{ user?: UserStatus }>('/api/v1/users/status');
  return resp.data?.user ?? {};
}

/** 任务数（读 page_info.total）。传 project_id 即为该项目下的任务数，可再按 status 过滤。 */
export async function getTaskCount(params: { project_id?: string; status?: string } = {}): Promise<number> {
  const resp = await request<ListTaskResp>('/api/v1/users/tasks', { query: { page: 1, page_size: 1, ...params } });
  const pi = resp.data?.page_info;
  return pi?.total_count ?? pi?.total ?? resp.data?.tasks?.length ?? 0;
}

export async function listTasks(params: {
  page?: number;
  page_size?: number;
  status?: string;
  project_id?: string;
}): Promise<ProjectTask[]> {
  const resp = await request<ListTaskResp>('/api/v1/users/tasks', { query: params });
  return resp.data?.tasks ?? [];
}

export async function listProjects(params: {
  page?: number;
  page_size?: number;
} = {}): Promise<{ projects: Project[]; hasMore: boolean }> {
  const resp = await request<ListProjectResp>('/api/v1/users/projects', { query: params });
  return {
    projects: resp.data?.projects ?? [],
    hasMore: !!resp.data?.page?.has_more,
  };
}

export async function getProjectDetail(id: string): Promise<Project | null> {
  const resp = await request<Project>(`/api/v1/users/projects/${id}`);
  return resp.data ?? null;
}

/** 创建项目（关联一个已绑定的 Git 身份 + 仓库）。对齐 Web add-project。 */
export async function createProject(req: CreateProjectReq): Promise<Project | null> {
  const resp = await request<Project>('/api/v1/users/projects', { method: 'POST', body: req });
  return resp.data ?? null;
}

/* ----------------------------- Git 身份 ----------------------------- */

/** 当前用户的 Git 身份列表（过滤系统内部身份，与 Web data-provider 一致）。 */
export async function listGitIdentities(): Promise<GitIdentity[]> {
  const resp = await request<GitIdentity[]>('/api/v1/users/git-identities');
  return (resp.data ?? []).filter((i) => i.platform !== 'internal');
}

/** 单个 Git 身份详情，含 authorized_repositories；flush=true 刷新远端仓库缓存。 */
export async function getGitIdentity(id: string, flush = false): Promise<GitIdentity | null> {
  const resp = await request<GitIdentity>(`/api/v1/users/git-identities/${id}`, { query: { flush } });
  return resp.data ?? null;
}

/** 手动绑定 Git 身份（填写 Access Token 方式）。 */
export async function addGitIdentity(req: AddGitIdentityReq): Promise<GitIdentity | null> {
  const resp = await request<GitIdentity>('/api/v1/users/git-identities', { method: 'POST', body: req });
  return resp.data ?? null;
}

/** 更新 Git 身份（只传需变更的字段；platform/base_url 不可改，access_token 留空表示不动）。 */
export function updateGitIdentity(id: string, req: UpdateGitIdentityReq) {
  return request(`/api/v1/users/git-identities/${id}`, { method: 'PUT', body: req });
}

/** 移除 Git 身份。被项目占用时后端返回 409。 */
export function deleteGitIdentity(id: string) {
  return request(`/api/v1/users/git-identities/${id}`, { method: 'DELETE' });
}

export async function getTaskDetail(id: string): Promise<ProjectTask | null> {
  const resp = await request<ProjectTask>(`/api/v1/users/tasks/${id}`);
  return resp.data ?? null;
}

export async function listModels(): Promise<Model[]> {
  const resp = await request<{ models?: Model[] }>('/api/v1/users/models');
  return resp.data?.models ?? [];
}

/** 创建当前用户的自有模型配置。 */
export async function createModel(req: CreateModelReq): Promise<Model | null> {
  const resp = await request<Model>('/api/v1/users/models', { method: 'POST', body: req });
  return resp.data ?? null;
}

export function updateModel(id: string, req: UpdateModelReq) {
  return request(`/api/v1/users/models/${id}`, { method: 'PUT', body: req });
}

export function deleteModel(id: string) {
  return request(`/api/v1/users/models/${id}`, { method: 'DELETE' });
}

/** 按配置做健康检查（不落库），保存前校验配置可用性。 */
export async function checkModelConfig(req: Pick<CreateModelReq, 'provider' | 'model' | 'base_url' | 'api_key' | 'interface_type'>): Promise<CheckModelResp> {
  const resp = await request<CheckModelResp>('/api/v1/users/models/health-check', { method: 'POST', body: req });
  return resp.data ?? {};
}

/** 拉取供应商支持的模型列表（拉不到时由调用方回退为手动输入）。 */
export async function listProviderModels(params: { api_key: string; base_url: string; provider: string }): Promise<ProviderModelItem[]> {
  const resp = await request<{ models?: ProviderModelItem[]; error?: { message?: string } }>('/api/v1/users/models/providers', { query: params });
  return resp.data?.models ?? [];
}

/**
 * 当前用户可用的执行节点（聚合自其所属分组绑定的 agent-compose 节点）。
 * 任务运行时已从 host+image 改为节点：建任务时从这里挑一个空闲节点传 ``node_id``。
 */
export async function listNodes(): Promise<Node[]> {
  const resp = await request<{ nodes?: Node[] }>('/api/v1/teams/my-nodes');
  return resp.data?.nodes ?? [];
}

export async function listSkills(): Promise<Skill[]> {
  const resp = await request<Skill[]>('/api/v1/skills');
  return (resp.data as Skill[]) ?? [];
}

export async function createTask(req: CreateTaskReq): Promise<ProjectTask | null> {
  const resp = await request<ProjectTask>('/api/v1/users/tasks', { method: 'POST', body: req });
  return resp.data ?? null;
}

export function stopTask(id: string) {
  // 后端 ``PUT /users/tasks/stop`` 用 query 参数 task_id（不是 body）。
  return request('/api/v1/users/tasks/stop', { method: 'PUT', query: { task_id: id } });
}

export function deleteTask(id: string) {
  return request(`/api/v1/users/tasks/${id}`, { method: 'DELETE' });
}
