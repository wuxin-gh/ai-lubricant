// 通用 API 响应类型

/**
 * 后端返回的标准 JSON 响应结构
 * FastAPI JSONResponse 默认直接序列化，不包裹 {code, data}
 * 但前端封装一个通用类型便于统一处理
 */
export interface ApiResponse {
  ok?: boolean;
  detail?: string;
  [key: string]: unknown;
}

/**
 * 通用分页列表响应
 */
export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

/**
 * 错误响应
 */
export interface ErrorResponse {
  detail: string;
}
