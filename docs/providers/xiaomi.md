# Xiaomi 渠道

对应文件：`providers/xiaomi.py`

## 定位

Xiaomi 渠道对接 `https://aistudio.xiaomimimo.com`，通过 Cookie 使用小米 AI Studio 的聊天接口，支持模型列表、流式/非流式聊天、thinking 内容、工具调用文本解析和会话清理。

## 认证和配置

账号配置字段：

- `username`
- `password`
- `cookies`
- `proxy`

认证流程：

1. 如果配置中已有 `cookies`，从 Cookie 中提取 `xiaomichatbot_ph`。
2. 如果没有 Cookie，调用 `AutoTool.get_aistudio_cookies(username, password)` 获取。
3. 获取后写回 Provider 配置。
4. 通过 `/open-apis/user/mi/get` 检查认证。

## 模型列表

`fetch_model_list()` 请求 `/open-apis/bot/config`，读取 `modelConfigListNg`，为每个模型生成：

- `id`
- `name`
- `max_tokens`
- `max_context_tokens`
- `auto_search`
- `auto_thinking`
- `multimodal`
- `function_calling`

代码内置了部分模型的默认最大 token 映射。

## 聊天链路

1. 初始化认证。
2. 创建会话 `/open-apis/chat/conversation/save`。
3. 将 messages 和 tools prompt 拼为 `query`。
4. 请求 `/open-apis/bot/chat`。
5. 解析 SSE：`message` 事件输出内容，`usage` 事件输出用量。
6. 使用 `\u0000` 分隔 thinking 和普通内容。
7. 完成后生成标题并异步删除会话。

## 能力

- 支持流式和非流式。
- 支持 thinking。
- 工具调用依赖 XML prompt 和文本解析。
- 支持会话批量清理。
- 支持图片/视频等模型元数据展示，但聊天请求当前主要按文本 query 处理。

