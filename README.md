# model-api

基于 FastAPI 的大模型聚合服务，提供 OpenAI 兼容接口，支持多账号轮询、渠道智能选择、节点管理、内置工具与资源市场。

## 部署

**完整部署文档见** → [docs/DEPLOY.md](docs/DEPLOY.md)

**配置与环境变量清单见** → [docs/ENV_VARS.md](docs/ENV_VARS.md)

### 一句话架构

两个独立 Python 进程，共用同一份 `.env` 与同一套 PostgreSQL / Redis：

| 进程 | 入口 | 端口 | 协议 |
|---|---|---|---|
| 数据服务（对外唯一入口） | `python main.py` | 8001 | uvicorn · HTTP/1.1 + WebSocket + SSE |
| 控制服务（节点内部可达） | `python -m node_server` | 8003 | Hypercorn · h2c |

### 快速开始

```bash
# 1. 装依赖
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 2. 配置（.env 含明文密码已 gitignore，用模板复制）
cp .env.example .env
#   填 PG/Redis 连接、确认 node_control_token（两进程同值；留空首启自动生成）

# 3. 两个终端各起一个进程
python main.py            # 数据服务 :8001
python -m node_server     # 控制服务 :8003
```

或 Docker Compose 一键（覆盖两进程 + PG + Redis）：

```bash
cp .env.example .env
docker compose up -d
```

更多形态（远端 PG/Redis、生产、前端产物构建、切换铁律）见 [docs/DEPLOY.md](docs/DEPLOY.md)。

## API 使用

数据服务暴露 OpenAI 兼容接口，`api_key` 任意值即可（C 端按 user_id 鉴权）。

### 获取模型列表

```bash
curl http://localhost:8001/v1/models
```

### 对话接口

```bash
curl http://localhost:8001/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen3.6-plus",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

### 使用 OpenAI SDK

```python
import openai

client = openai.OpenAI(
    base_url="http://localhost:8001/v1",
    api_key="dummy"
)

stream = client.chat.completions.create(
    model="qwen3.6-plus",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
)
for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

## 注意事项

- 账号密码使用 SHA256 加密传输；多账号自动轮询负载均衡。
- Token 自动获取与刷新。
- 业务配置（渠道/模型/api_keys 等）存 PostgreSQL / Redis，不在 `.env`。
- 默认数据服务端口 8001、控制服务 8003，见 [docs/ENV_VARS.md](docs/ENV_VARS.md)。
