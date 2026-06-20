# Zenmux 渠道

对应文件：`providers/zenmux.py`

## 定位

Zenmux 渠道对接 `https://zenmux.ai/api`，支持多模型路由、模型别名、白名单、OpenAI 风格聊天和图片生成。

## 认证和配置

账号配置字段：

- `username`
- `token`
- `cookie`
- `headers`
- `providers`
- `model_aliases`
- `model_whitelist`
- `proxy`

初始化会生成 `ctoken`，并尝试写入 cookie。

## 模型列表

`fetch_upstream_model_list()` 请求 `/frontend/model/available/list`。

模型处理：

- 真实 ID 来自 `slug` 或 `provider_model_name`。
- 公开 ID 优先使用配置别名，否则去掉 `provider/` 前缀。
- 维护 alias 到真实 ID、原始模型数据、provider slug 映射。
- 根据 `supported_parameters` 判断 function calling。

## 聊天链路

1. 先通过 `/frontend/chat/add` 创建会话，获取 chatId。
2. 构造 OpenAI-like payload，请求 `/v1/chat/completions`。
3. Header 中根据 chatId 调整 Referer。
4. 流式解析 SSE 中的 `choices.delta`、`reasoning_content`、`tool_calls`、`usage`。
5. 非流式返回上游 OpenAI 格式，或将非标准响应包装为 OpenAI 格式。

## 图片生成

`generate_image()` 对接 `/v1/publishers/openai/models/{model}:predict`，将 OpenAI 的 `size`、`quality`、`n`、`response_format` 映射到 Zenmux 参数。

## 能力

- 支持流式和非流式。
- 支持 OpenAI tools，并会清理非法 JSON Schema 字段。
- 支持 reasoning 内容。
- 支持图片生成。
- 支持 provider routing。

