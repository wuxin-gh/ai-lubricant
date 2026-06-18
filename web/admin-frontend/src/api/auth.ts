import request, { saveToken, clearToken } from "./client";

// ==================== 类型定义 ====================

export interface LoginRequest {
  password: string;
}

export interface LoginResponse {
  token: string;
  expires_in: number;
}

export interface LogoutResponse {
  ok: boolean;
}

// ==================== 认证 API ====================

/**
 * 管理员登录
 * POST /admin/login
 * Body: { password: string }
 * Returns: { token: string, expires_in: number }
 */
export async function login(password: string): Promise<LoginResponse> {
  const response = await request.post<LoginResponse>("/admin/login", {
    password,
  });
  const { token } = response.data;
  saveToken(token);
  return response.data;
}

/**
 * 退出登录
 * POST /admin/logout
 * Headers: Authorization: Bearer <token>
 * Returns: { ok: true }
 */
export async function logout(): Promise<LogoutResponse> {
  try {
    const response = await request.post<LogoutResponse>("/admin/logout");
    return response.data;
  } finally {
    clearToken();
  }
}
