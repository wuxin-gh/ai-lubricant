# Jiekou 渠道

对应文件：`providers/jiekou.py`

## 定位

Jiekou 渠道对接 `jiekou.ai` 的 free-trial 接口，使用 token 调用模型列表和聊天接口。

## 认证和配置

账号配置字段：

- `username`
- `token`
- `proxy`

`password` 不参与主要认证。`check_auth()` 请求 `https://api-server.jiekou.ai/v1/user/info`。

## 模型列表

`fetch_model_list()` 请求 `/v1/free-trial/models`，仅保留 `hasQuota` 为 true 的模型，并记录：

- `id`
- `rpm_limit`
- `has_quota`

## 聊天链路

1. 将 OpenAI messages 转换为 Jiekou `parts` 格式。
2. 将 OpenAI tools 转换成 Jiekou tools。
3. 请求 `https://jiekou.ai/api/free-trial/chat`。
4. 手工读取 SSE。
5. 根据事件类型处理：
   - `text-start`
   - `text-delta`
   - `text-end`
   - `tool-input-*`
   - `tool-call`
   - `error`

非流式通过消费流式输出聚合结果。

## 能力

- 支持流式和非流式。
- 支持 thinking。
- 支持工具调用事件。
- 支持图片输入格式转换。
- 不支持会话清理。

