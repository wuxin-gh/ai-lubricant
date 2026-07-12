# EaiChat 渠道

对应文件：`providers/eaichat.py`

## 定位

EaiChat 渠道对接天翼 EAI Chat Web/API。它包含较复杂的登录、ticket 授权、租户信息、模型 key 映射、签名请求、文件上传、聊天和会话清理。

## 认证和配置

账号配置字段：

- `username`
- `password`
- `proxy`

认证流程：

1. 从 Redis 尝试读取 ticket、token、ssid。
2. 如果缓存有效，使用 `/ai/portal/v1/user/queryUserInfo` 检查。
3. 缓存无效时请求 desk 登录接口获取 IAM ticket。
4. 使用 ticket 调用 `/sso/login/v2/iam/ticketAuthorize` 获取 `YL-Token` 和 `YL-Ssid`。
5. 获取租户 ID：`/ai/portal/v2/user/queryUserTenantInfo`。

## 模型列表

`fetch_upstream_model_list()` 请求 `/ai/portal/v2/openai/chat/queryModels`，并维护类级别 `_model_key_map`。

模型处理特点：

- 上游模型即渠道模型：直接使用 `data[].model` 字段作为模型 ID，不做别名映射 / 拆分（别名映射交由管理端 `provider_models` 负责）。
- 记录 `model -> key_model` 映射，聊天时使用 `key_model` 而不是公开 ID。

## 聊天链路

1. 初始化 token、ssid、tenantId。
2. 根据公开模型 ID 查找 `key_model`。
3. 请求 `/ai/portal/v3/openai/chat/completions`。
4. 传入 `messages`、`tools`、`web_search`、`enable_thinking` 和 tenantId。
5. 解析 SSE 中的 `delta.content`、`delta.type=thinking`、`reasoning_content` 和 `tool_calls`。
6. 请求完成后删除 conversation。

非流式同样通过消费 SSE 聚合结果。

## 能力

- 支持流式和非流式。
- 支持 thinking。
- 支持原生或近似 OpenAI 的 tool_calls。
- 支持 web_search 参数。
- 支持文件上传到向量存储。
- 支持会话清理。

