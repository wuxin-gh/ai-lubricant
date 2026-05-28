# Model API 平台说明

Model API 是一个多渠道、多协议的模型代理平台。平台对外提供 OpenAI 兼容接口，并兼容 Anthropic Messages、OpenAI Responses、图片生成、模型列表、用量查询等接口；对内通过渠道适配器、账号池、模型路由、限流和请求日志，将不同上游模型服务统一到一个可管理的入口。

## 核心能力

- **统一 API 入口**：支持 `/v1/chat/completions`、`/v1/messages`、`/v1/responses`、`/v1/models` 等常见接口。
- **多渠道接入**：内置 Qwen、Xiaomi、EaiChat、Jiekou、Zenmux、Puter、Gemini、Tabbit、ModelScope、Kimi AI 等渠道，并支持自定义 OpenAI / Anthropic / Responses 兼容渠道。
- **模型路由**：可将对外模型名路由到指定 provider、账号和上游模型 ID，支持模型组与多账号调度。
- **账号池与重试**：按渠道维护账号池，支持账号级限流、异常冷却、全局重试次数和渠道级重试次数。
- **API Key 管理**：可启用 API Key 鉴权，并配置模型、渠道和速率限制。
- **管理后台**：访问 `/admin` 管理渠道、账号、模型、API Key、限流、系统配置和请求日志。
- **请求观测**：记录请求体、路由信息、上游响应、用量统计、响应头、状态码和错误信息。

## 对外接口

| 接口 | 说明 |
| --- | --- |
| `GET /` | 平台说明首页 |
| `GET /project-docs` | 项目文档查看器 |
| `GET /v1/models` / `GET /models` | 模型列表 |
| `POST /v1/chat/completions` / `POST /chat/completions` | OpenAI Chat Completions 兼容接口 |
| `POST /v1/messages` / `POST /messages` | Anthropic Messages 兼容接口 |
| `POST /v1/responses` / `POST /responses` | OpenAI Responses 兼容接口 |
| `POST /v1/token/count` / `POST /token/count` | Token 估算接口 |
| `GET /v1/dashboard/billing/usage` | 用量查询 |
| `GET /admin` | 管理后台 |

## 渠道与协议

平台内部以统一消息结构调度 provider。自定义渠道可配置为：

- `openai`：调用 `/v1/chat/completions` 风格上游。
- `anthropic`：调用 `/v1/messages` 风格上游。
- `responses`：调用 `/v1/responses` 风格上游。

同协议路径尽量保持原始语义，跨协议路径才做字段映射。Anthropic 相关字段如 thinking、cache_control、context_management 等应避免被默认值污染。

## 流式响应完整性策略

平台会过滤上游 SSE 心跳/注释事件（例如 `: `），不会将这类无意义事件作为模型输出转发给下游。

对于 OpenAI 兼容流，平台会检测是否收到协议完成信号：

- `data: [DONE]`
- 或任一 chunk 中的 `choices[].finish_reason`

如果上游连接在消息未完整结束时断开，且全局“流式响应完整性检测”已开启，平台会向下游返回流式错误，而不是伪造成正常结束。Claude Code、OpenAI SDK、Anthropic SDK 等客户端会将该响应视为异常，并可按客户端自身策略自动重试。

如果上游以 `finish_reason: "stop"` 完整结束，但没有任何内容、推理内容或工具调用，并且 `completion_tokens` / `output_tokens` 为 0，平台也会将其视为异常空输出。流式请求会返回流式错误，非流式请求会在平台内部切换账号/渠道重试，重试耗尽后才向客户端返回错误。工具调用、长度截断等非 `stop` 结束不按空输出处理。

这类情况包括：

- 只收到 SSE heartbeat/comment 后连接结束。
- 只收到 `delta.role=assistant` 这类 role-only chunk 后连接结束。
- 已收到部分内容，但没有 `[DONE]` 或 `finish_reason` 就断开。

如果上游明确发送了 `[DONE]` 或 `finish_reason`，即使内容为空，也被视为协议完整结束；是否将空内容视为业务异常，可作为独立策略处理。

## 全局配置

主要配置通过管理后台写入主配置存储。常用配置包括：

- `retry.max_retries`：渠道未单独配置时使用的全局最大重试次数。
- `stream.incomplete_error_enabled`：上游流未完整结束时是否向下游返回异常。
- `rate_limit.status_codes`：认定为限频的上游状态码。
- `rate_limit.cooldown_seconds`：限频冷却时间。
- `rate_limit.exception_cooldown_seconds`：异常冷却时间。
- `system.debug`：是否记录更完整的调试信息。

管理后台路径：`/admin/page/main-config`。

## 运维入口

- 文档首页：`/`
- 项目文档：`/project-docs`
- 管理后台：`/admin`
- 模型列表：`/v1/models`
- 请求日志：管理后台的请求日志页面

## 推荐阅读

- [系统架构](./architecture.md)
- [公共 API 与应用入口](./modules/main-app.md)
- [管理端](./modules/admin.md)
- [Provider 层](./modules/providers-layer.md)
- [路由、限流和账号池](./modules/routing-rate-limit.md)
- [配置系统](./modules/config-storage.md)
