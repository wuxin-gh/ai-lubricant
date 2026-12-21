# gateway-lite

一个独立、轻量、可先测试后生产的 LLM 网关。

## 当前能力

- OpenAI 兼容：`/v1/chat/completions`、`/v1/responses`、`/v1/embeddings`、`/v1/models`。
- Anthropic 原生路径：`/v1/messages`（当前只做原样 JSON 转发）。
- 流式 SSE 原样透传。
- 多渠道 / 多账号轮换；429、5xx、连接失败自动尝试下一个候选。
- API Key 鉴权；按 Key 限制模型和渠道。
- 不依赖 PostgreSQL、Redis、ClickHouse，也不导入 `ai-lubricant` 现有代码。

## 运行

```bash
cd gateway-lite
../.venv-test/bin/python -m gateway_lite
```

默认读取当前目录 `config.json`；也可以：

```bash
GATEWAY_LITE_CONFIG=/absolute/path/config.json ../.venv-test/bin/python -m gateway_lite
```

## 配置

见 [`config.example.json`](./config.example.json)。

- `server.require_api_key=true` 时客户端必须带 `Authorization: Bearer <key>` 或 `x-api-key`。
- 上游 `api_key`、客户端 `key` 支持 `env:ENV_NAME`，不要把真实密钥提交进 JSON。
- `channels.<name>.models` 是该渠道可服务的模型列表；空列表表示不声明任何模型（轻量服务不做自动模型发现）。
- `model_map` 可把对外模型名映射为上游模型名。
- `protocol=anthropic` 会使用 `x-api-key` 和 `anthropic-version`。

## 验证结果

```text
11 passed
```

测试包含：鉴权、模型列表、模型白名单、未知模型、JSON 转发、SSE 转发、上游鉴权头、5xx 错误、失败渠道回退。

## 生产前必须补的验证

1. 用真实上游 API Key 配置一个 staging 渠道。
2. 用 `curl` 验证 `/health`、`/v1/models`、非流式和流式请求。
3. 用真实并发做超时、429、5xx、长上下文和多账号轮换验证。
4. 在反向代理后运行；只暴露 HTTPS，不把上游 Key 返回给客户端。
5. 再决定是否增加持久化、请求日志、额度、路由策略等功能。

## 与原项目关系

这是隔离的新服务，不修改也不依赖原来的 `main.py`、`llm/gateway/`、`server/` 或数据库。
验证通过后，再单独设计迁移/切流，不直接替换生产入口。