# Gemini 渠道

对应文件：`providers/gemini.py`

## 定位

Gemini 渠道使用第三方 `gemini_webapi` 包封装 Google Gemini Web 体验，提供模型列表、流式/非流式聊天和多模态提示词拼接。

## 认证和配置

账号配置字段：

- `username`
- `secure_1psid`
- `secure_1psidts`
- `proxy`

认证流程：

1. 使用 Cookie 创建 `GeminiClient`。
2. `client.init(auto_refresh=True)` 开启 cookie 自动刷新。
3. `check_auth()` 通过 `client.list_models()` 判断是否可用。

## 模型列表

`fetch_model_list()` 使用 `client.list_models()`，生成模型字段：

- `id`
- `name`
- `max_tokens`
- `max_context_tokens`
- `function_calling`
- `auto_search`
- `auto_thinking`
- `input_modalities`
- `output_modalities`

## 聊天链路

1. 获取或初始化 `GeminiClient`。
2. 将 system message 和 generation notes 拼入 prompt。
3. 将多轮消息转成文本 prompt。
4. 流式调用 `generate_content_stream()`，非流式调用 `generate_content()`。
5. 从 response 中提取 `text` / `text_delta` 和 `thoughts`。
6. 对文本工具调用做兜底解析。

## 能力

- 支持流式和非流式。
- 支持 Gemini thoughts 到 reasoning 输出。
- 支持文本、图像、音频、视频输入的元数据标记。
- 不主动清理 Gemini 历史会话。

