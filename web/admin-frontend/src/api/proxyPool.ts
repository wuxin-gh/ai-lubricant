import request from "./client";

// ==================== 类型定义 ====================

/** 代理配置条目（/admin/config/proxies 返回数组） */
export interface ProxyEntry extends Record<string, unknown> {
  id: string;
  name: string;
  url: string;
  username: string;
  password: string;
}

/** 新增代理时的输入数据（id 由后端自动生成） */
export interface ProxyInput extends Record<string, unknown> {
  name: string;
  url: string;
  username: string;
  password: string;
}

// ==================== 代理池 API ====================

/**
 * 获取代理池列表
 * GET /admin/config/proxies
 */
export async function getProxies(): Promise<ProxyEntry[]> {
  const response = await request.get<ProxyEntry[]>("/admin/config/proxies");
  return response.data;
}

/**
 * 全量更新代理池
 * PUT /admin/config/proxies
 * 后端无专用新增/删除端点，新增/删除需先读取列表再全量 PUT。
 */
export async function updateProxies(
  proxies: ProxyInput[],
): Promise<{ ok: boolean; count: number }> {
  const response = await request.put<{ ok: boolean; count: number }>(
    "/admin/config/proxies",
    proxies,
  );
  return response.data;
}

function toProxyInput(proxy: ProxyEntry): ProxyInput {
  return {
    name: proxy.name,
    url: proxy.url,
    username: proxy.username,
    password: proxy.password,
  };
}

/** 添加代理（读取当前列表 → 追加 → 全量 PUT） */
export async function addProxy(data: ProxyInput): Promise<void> {
  const current = await getProxies();
  await updateProxies([...current.map(toProxyInput), data]);
}

/** 删除代理（读取当前列表 → 过滤 → 全量 PUT） */
export async function deleteProxy(id: string): Promise<void> {
  const current = await getProxies();
  await updateProxies(
    current.filter((proxy) => proxy.id !== id).map(toProxyInput),
  );
}
