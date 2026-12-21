# Custom 渠道

对应文件：`providers/custom.py`

## 定位

Custom 渠道是可配置的 OpenAI/Anthropic 兼容渠道，供管理端动态创建第三方 API 通道。

## 配置字段

常用字段：

- `provider_name` / `channel_name`
- `protocol`: `openai` 或 `anthropic`
- `base_url`
- `chat_path`
- `models_path`
- `model_source`: `api` 或 `custom`
- `custom_models`
- `model_redirects` / `model_aliases`
- `model_whitelist`
- `upstream_stream`
- `auto_update_models`
- `test_model`
- `advanced_headers`
- `balance`
- `api_key` / `key`

账号字段：

- `username`
- `password`，可作为 API Key 兜底
- `proxy`

## 认证和健康检查

`init_auth()` 主要检查 `api_key` 和 `base_url` 是否存在。`check_auth()` 调用 `health_check()`，通过一次小 token chat 请求判断可用性。

## 模型列表

模型来源：

- `model_source=custom`：使用配置中的 `custom_models`。
- 默认从 `models_path` 请求上游模型 API。
- 如果 API 模型列表为空但配置了 `custom_models`，使用自定义模型兜底。

模型会经过 alias/redirect 和 whitelist 处理。

## 聊天链路

OpenAI 协议：

- 构造 OpenAI payload。
- 请求 `chat_path`。
- 流式读取 SSE 或非流式 JSON。

Anthropic 协议：

- 将 OpenAI payload 转成 Anthropic request。
- 解析 Anthropic SSE 或 JSON。
- 转回 OpenAI response。

## 请求/响应中间件（渠道级）

渠道配置（原始配置 JSON）里加下面任意键即启用；不加 = 零开销、行为不变。

- `param_override`：New API 同款参数覆盖。扁平表逐个 `set`；`{"operations": [...]}` 顺序执行，
  支持 `path`（gjson 精简路径：`a.b.0`、`messages.-1`、`tools.*.name`；反斜杠转义点号）、
  `mode`（set/delete/move/copy/prepend/append/trim_prefix/trim_suffix/ensure_prefix/
  `ensure_suffix/trim_space/to_lower/to_upper/replace/regex_replace/return_error`）、
  `conditions`（full/prefix/suffix/contains/gt/gte/lt/lte + invert，`logic` OR/AND）。
  条件里的 `model`/`protocol`/`stream`/`request_path` 取本次请求上下文。
- `system_prompt`：字符串，或 `{"text": "...", "override": true, "position": "append|prepend"}`。
  按出站协议落到 system/developer 消息、Anthropic `system`、Responses `instructions`、
  Gemini `systemInstruction`。已有提示词且 `override=false` 时不动。
- `sensitive_words`：`{"words": [...], "patterns": ["正则"], "action": "reject|mask"}`。
  只检查请求体里的 content/text/instructions/system/input/prompt 文本字段；reject 回 400，
  mask 打码后继续发。
- `required_array`：`true` 时为工具参数 schema 补显式 `required: []`（部分中转缺它直接 400）。
- `think_tags`：`true` 或 `{"mode": "strip"}`，剥离回复里的 `think`/`thinking`/`thought` 块；
  流式跨 chunk 安全（半截标签会缓冲到闭合），非流式在统一聚合出口处理。

实现：`providers/channel_middleware.py`；请求侧接入 `CustomProvider._build_protocol_payload()`，
代码渠道 spec 的 `payload` 钩子返回体同样会经过一次，响应侧接入 `BaseProvider.chat()`。

## 余额检查

`check_balance()` 根据配置访问余额接口，并通过 `response_path` 从 JSON 中提取余额，低于 `min_balance` 时禁用账号。

