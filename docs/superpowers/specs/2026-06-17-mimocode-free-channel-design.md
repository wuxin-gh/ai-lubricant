# MimoCode Free 渠道设计

日期：2026-06-17
状态：已实施

## 1. 背景与目标

本项目已有一个 `xiaomi` 渠道，对接 `https://aistudio.xiaomimimo.com`（小米 AI Studio），走 Cookie 认证和自有会话接口。

本次新增一个独立的 **mimocode-free** 渠道，对接 `https://api.xiaomimimo.com/api/free-ai/...`，使用设备指纹 bootstrap 获取 JWT，通过 OpenAI 兼容的 `/api/free-ai/openai/chat` 端点进行流式聊天。

两者域名同属小米，但认证机制、接口形态、模型能力完全不同，因此作为独立 Provider 实现。

## 2. 需求总结

| 维度 | 约束 |
|---|---|
| Provider 名称 | `mimocode-free` |
| 上游 base URL | `https://api.xiaomimimo.com` |
| 支持模型 | 仅 `mimo-auto` |
| 认证 | 设备指纹 → bootstrap → JWT |
| JWT 有效期 | 约 60 分钟，以 JWT payload 的 `exp` 为准 |
| JWT 缓存 | 存 Redis，TTL = `exp - now` |
| 消息约束 | `messages` 第一个必须是 `system`，否则自动插入默认 system |
| 流式格式 | OpenAI 兼容 SSE，含 `reasoning_content` / `content` / 最终 `usage` |
| 错误处理 | 必须检查 HTTP 状态码，非 2xx 抛异常 |

## 3. 认证流程

### 3.1 设备指纹生成

参考用户提供的示例代码：

```python
import hashlib, platform, os

username = os.getenv('USERNAME', 'unknown')
fingerprint = hashlib.sha256(
    f"{platform.node()}|{platform.system()}|{platform.machine()}|unknown|{username}".encode()
).hexdigest()
```

在本项目中，`username` 来自账号配置字段，用作指纹输入标识。账号可配置 `device_id` 覆盖自动生成的指纹，方便固定设备身份。

### 3.2 Bootstrap 获取 JWT

- 端点：`POST {BASE_URL}/api/free-ai/bootstrap`
- body：`{"client": "<fingerprint>"}`
- 检查 HTTP 状态码，非 2xx 抛 `HTTPException`
- 解析返回 JSON 的 `jwt` 字段

### 3.3 JWT 解析与 Redis 缓存

- Redis key：`mimocode-free:jwt:{fingerprint}`
- 获取 JWT 后，解析 JWT payload（base64 decode 中间段），读取 `exp` 字段
- `exp` 格式为 Unix 时间戳（如 `1781671608`）
- TTL = `max(exp - int(time.time()), 1)`
- 写入 Redis：`JdbcClient.redis.set(key, jwt, ex=ttl)`
- 每次请求前先从 Redis 读 JWT：
  - 命中 → 直接使用
  - 未命中 → 执行 bootstrap，写入 Redis

### 3.4 JWT 失效处理

- 上游返回 401/403 时，删除 Redis 中的 JWT key，抛 `HTTPException`
- 上层 `_chat_with_retry` 的重试逻辑会切换账号或重新进入 `init_auth`，触发重新 bootstrap

## 4. 模型列表

- `fetch_upstream_model_list()` 返回固定列表，只包含 `mimo-auto`
- 格式：
  ```json
  [{"id": "mimo-auto", "name": "mimo-auto", "owned_by": "mimocode-free", "object": "model", "created": <now>}]
  ```
- `auto_update_models` 设为 `False`（无需周期拉取上游模型）

## 5. 消息处理

### 5.1 强制首条 system

- 检查 `messages[0].get("role") == "system"`
- 如果不是，在开头插入默认 system：
  ```python
  {"role": "system", "content": "You are MiMoCode, an interactive CLI tool that helps users with software engineering tasks."}
  ```
- 不提升、不改写已有的非首位 system（用户已确认无需关注客户端行为）

### 5.2 payload 构造

- `model`：强制 `mimo-auto`（忽略调用方传入的 model_id，若非 `mimo-auto` 则在进入 chat 前由路由层过滤）
- `stream`：流式请求强制 `True`；非流式由 provider 内部消费流式结果聚合
- `messages`：经 5.1 处理后的消息列表
- `temperature`、`top_p` 等 kwargs 中的参数透传到 payload（如上游支持）

## 6. 流式聊天实现

### 6.1 请求

- 端点：`POST {BASE_URL}/api/free-ai/openai/chat`
- headers：
  ```python
  {
      "Authorization": f"Bearer {jwt}",
      "X-Mimo-Source": "mimocode-cli-free",
      "x-session-affinity": f"ses_{os.urandom(12).hex()}",
      "Content-Type": "application/json",
  }
  ```
- body：`{"model": "mimo-auto", "stream": True, "messages": [...]}`
- 使用 `self.send_sse_request()` 发送请求（已有状态码检查和 SSE 解帧逻辑）

### 6.2 SSE 解析

逐事件解析 `data: ...` 行：

1. `data: [DONE]` → 结束
2. `choices` 为空数组且有 `usage` → yield `{"usage": ...}`
3. `choices[0].delta` 中：
   - `reasoning_content` 非空 → yield `{"thinking": reasoning_content}`
   - `content` 非空 → yield `{"content": content}`
   - `finish_reason` 非空 → yield `{"finish_reason": finish_reason}`
4. 其他情况跳过

首个事件 yield `{}` 表示连接成功（BaseProvider 约定）。

### 6.3 非流式实现

- 内部调用流式逻辑，聚合 `content`、`thinking`、`usage`
- 返回 OpenAI 格式完整 response dict
- 使用 `self.build_openai_response()` 构建

## 7. 账号配置

```json
{
  "mimocode-free": {
    "enabled": true,
    "type": "builtin",
    "remark": "MiMoCode Free (api.xiaomimimo.com)",
    "accounts": [
      {
        "username": "device-1",
        "proxy": null
      }
    ]
  }
}
```

- `username`：必填，用作设备指纹输入标识
- `proxy`：可选
- `device_id`：可选，覆盖自动生成的指纹

## 8. 文件变更清单

| 文件 | 变更 |
|---|---|
| `providers/mimocode_free.py` | 新增，`MimoCodeFreeProvider` 类 |
| `providers/__init__.py` | 导出 `MimoCodeFreeProvider` |
| `main.py` | 注册 `ModelClientPool.register_provider("mimocode-free", MimoCodeFreeProvider)`，添加默认 provider 配置 |

## 9. Provider 类结构

```
MimoCodeFreeProvider(BaseProvider)
├── PROVIDER_NAME = "mimocode-free"
├── BASE_URL = "https://api.xiaomimimo.com"
├── auto_update_models = False
├── SUPPORTED_MODELS = ["mimo-auto"]
├── DEFAULT_SYSTEM_PROMPT = "You are MiMoCode, ..."
├── __init__(username, password, proxy, device_id=None, **kwargs)
├── _generate_fingerprint() -> str
├── _get_jwt() -> str                      # Redis 缓存 + bootstrap
├── _bootstrap_jwt() -> str                # POST /api/free-ai/bootstrap
├── _parse_jwt_exp(jwt) -> int             # base64 decode payload
├── _ensure_system_message(messages) -> list
├── init_auth(is_check=False) -> bool
├── check_auth() -> bool
├── fetch_upstream_model_list() -> list[dict]
├── _do_stream_chat(model_id, messages, **kwargs) -> AsyncGenerator
├── _do_non_stream_chat(model_id, messages, **kwargs) -> dict
└── _build_chat_headers(jwt) -> dict
```

## 10. 错误处理

| 场景 | 处理 |
|---|---|
| bootstrap 非 2xx | 读 body，抛 `HTTPException(status_code, detail)` |
| bootstrap 返回无 `jwt` | 抛 `HTTPException(502, "bootstrap 未返回 jwt")` |
| JWT 无 `exp` | 抛 `HTTPException(502, "JWT 无 exp 字段")` |
| chat 非 200 | `send_sse_request` 已处理，抛 `HTTPException` |
| chat 返回 401/403 | 删除 Redis JWT key，抛 `HTTPException` |
| 上游返回空流 | BaseProvider 的 `IncompleteStreamError` 兜底 |

## 11. 测试计划

- 单元测试：
  - 设备指纹生成确定性
  - JWT exp 解析和 TTL 计算
  - Redis 命中时不触发 bootstrap
  - Redis 未命中时触发 bootstrap 并写入
  - system 自动插入逻辑
  - SSE 流式解析（reasoning_content / content / usage / finish_reason）
  - 非 200 状态码抛错
- 集成测试：
  - 完整流式请求链路（mock 上游）
  - 非流式聚合
