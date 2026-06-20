# Puter 渠道

对应文件：`providers/puter.py`

## 定位

Puter 渠道对接 `https://api.puter.com/drivers/call`，通过 Puter driver 调用聊天、图片、视频和 TTS 能力。

## 认证和配置

账号配置字段：

- `username`
- `token`
- `proxy`

认证检查目前只判断 token 是否存在。

## 模型列表

`fetch_model_list()` 请求 `/puterai/chat/models/details`，读取模型能力：

- 上下文长度和最大 token。
- 输入/输出模态。
- 是否支持工具调用。
- 是否支持 web_search。
- provider、aliases、puterId。

## 聊天链路

聊天统一请求 `/drivers/call`：

- `interface`: `puter-chat-completion`
- `driver`: `ai-chat`
- `method`: `complete`
- `args`: messages、model、stream、tools 等
- `auth_token`: token

流式响应是按行 JSON，不是标准 SSE。`_parse_stream_line()` 处理 `reasoning`、`text` 和 `tool_use`。

## 多媒体能力

- `generate_image()`：`puter-image-generation`
- `generate_video()`：`puter-video-generation`
- `synthesize_speech()`：`openai-tts`

