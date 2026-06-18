import axios, { type AxiosInstance } from "axios";

/** Token 在 localStorage 中的 key（避免与 Zustand persist 'auth_token' 冲突） */
const TOKEN_KEY = "admin_access_token";

/**
 * 从 localStorage 读取 token
 */
export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

/**
 * 保存 token 到 localStorage
 */
export function saveToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}

/**
 * 清除 token
 */
export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
}

/**
 * 创建 Axios 实例
 */
const request: AxiosInstance = axios.create({
  baseURL: "", // 开发环境通过 Vite proxy 转发
  timeout: 15000,
  headers: {
    "Content-Type": "application/json",
  },
});

/** 请求拦截器：自动携带 token */
request.interceptors.request.use((config) => {
  const token = getToken();
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

/** 响应拦截器：401 时清除 token 并跳转登录 */
request.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      clearToken();
      // 只在非登录页时跳转，避免循环重定向
      if (!window.location.pathname.includes("/login")) {
        window.location.href = "/login";
      }
    }
    return Promise.reject(error);
  },
);

export default request;
