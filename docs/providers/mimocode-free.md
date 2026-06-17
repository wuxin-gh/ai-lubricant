# MimoCode Free 渠道

对应文件：`providers/mimocode_free.py`

## 定位

对接 `https://api.xiaomimimo.com` 的免费 AI 接口，使用设备指纹 bootstrap 获取 JWT。

## 认证和配置

账号配置字段：

- `username`：必填，用作设备指纹输入标识。
- `proxy`：可选。
- `device_id`：可选，覆盖自动生成的设备指纹。

JWT 缓存：

- 首次请求时 POST `/api/free-ai/bootstrap` 获取 JWT。
- 解析 JWT payload 的 `exp`，写入 Redis key `mimocode-free:jwt:{fingerprint}`，TTL = `exp - now`。
- 后续请求优先从 Redis 读取，过期后自动重新 bootstrap。

## 模型列表

固定返回 `mimo-auto`。

## 聊天链路

1. 检查 Redis 是否有 JWT，否则 bootstrap。
2. 确保 `messages` 第一条为 system，否则自动插入默认 system。
3. POST `/api/free-ai/openai/chat`，使用 OpenAI 兼容流式格式。
4. 解析 SSE，映射 `reasoning_content` -> `thinking`，`content` -> `content`，`usage` -> `usage`。

## 能力

- 支持流式和非流式。
- 支持 reasoning content。
- 仅支持 `mimo-auto` 模型。
- 检查 HTTP 状态码，非 2xx 抛错。
