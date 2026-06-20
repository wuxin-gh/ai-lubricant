# Qwen 渠道

对应文件：`providers/qwen.py`

## 定位

Qwen 渠道对接 `https://chat.qwen.ai` Web API，通过账号密码登录获取 token，提供模型列表、流式聊天、非流式聊天、思考参数和会话清理。

## 认证和配置

账号配置字段：

- `username`
- `password`
- `proxy`

认证流程：

1. 密码先做 SHA256。
2. 优先从 Redis 读取 `model-api:qwen:{username}` token。
3. 缓存未命中时请求 `/api/v2/auths/signin`。
4. 登录成功后把 token 写入 Redis，TTL 约 30 天。

## 模型列表

`fetch_model_list()` 请求 `/api/models`，把上游模型转换成 OpenAI 模型对象，并用 `model_metadata.py` 补充能力字段。

记录字段包括：

- `id`
- `name`
- `max_context_tokens`
- `max_tokens`
- `auto_search`
- `auto_thinking`
- `capabilities`
- `multimodal`
- `function_calling`

## 聊天链路

流式和非流式都会：

1. 创建 chat：`/api/v2/chats/new`。
2. 把 OpenAI messages 拼接为单条用户内容。
3. 构造 `feature_config`，包括 thinking/search/research 参数。
4. 请求 `/api/v2/chat/completions`。
5. 解析 SSE 中的 content、thinking、tool_calls、usage。
6. 请求完成后异步删除 chat。

非流式本质上也是消费流式接口并聚合结果。

## 能力

- 支持流式和非流式。
- 支持 thinking summary。
- 支持 auto search 和 research mode 参数透传。
- 工具调用主要通过工具提示词和文本解析兜底。
- 支持会话清理。

