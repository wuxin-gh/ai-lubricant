# Tabbit 渠道

对应文件：`providers/tabbit.py`

## 定位

Tabbit 渠道对接 `https://web.tabbit-ai.com`，使用 refresh token 换取 access token，通过 Tabbit Web 接口创建聊天会话并消费事件流。

## 认证和配置

账号配置字段：

- `username`
- `client_id`
- `client_secret`
- `refresh_token`
- `access_token`
- `expires_at`
- `user_id`
- `model_aliases`
- `model_whitelist`
- `proxy`

认证流程：

1. 优先从 Provider 配置中读取缓存的 access token。
2. 未命中或过期时用 refresh token 请求 `/proxy/v0/oauth/token`。
3. 解码 JWT 获取过期时间。
4. 请求 `/api/v0/user/base-info` 获取 user_id。
5. 将 access token、refresh token、user_id 写回配置。

## 模型列表

`fetch_upstream_model_list()` 请求 `/proxy/v1/model_config/models?a=0`。

模型处理：

- 使用 `display_name` 作为真实模型 ID。
- `model_aliases[display_name]` 可配置公开别名。
- 维护 `_alias_to_real`。
- 支持白名单过滤。

## 聊天链路

1. 初始化或刷新 token。
2. 通过 Next.js RSC 请求 `/chat/new` 提取真实 session_id。
3. 构造聊天请求 `/api/v1/chat/completion`。
4. 将 messages 拼成单文本 content。
5. 流式读取 `event:` + `data:` 格式事件。
6. 处理 `thinking` 和 `message_chunk`。
7. 非流式通过聚合流式结果生成。

## 能力

- 支持流式和非流式。
- 支持 thinking。
- 工具调用通过 XML prompt 让模型输出，再由基类解析。
- 支持模型别名和白名单。

