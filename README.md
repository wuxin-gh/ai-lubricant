# Qwen API 反向代理服务

基于 FastAPI 的 Qwen 大模型反向代理，提供 OpenAI 兼容接口。

## 功能特性

- ✅ OpenAI 兼容的 API 接口
- ✅ 支持流式和非流式响应
- ✅ 支持思考内容输出（reasoning_content）
- ✅ 多账号轮询负载均衡
- ✅ 自动登录获取 Token
- ✅ 自动获取模型列表

## 快速开始

### 1. 配置账号

编辑 `config.json` 文件，添加你的 Qwen 账号：

```json
{
  "accounts": [
    {
      "username": "your_email@example.com",
      "password": "your_password",
      "proxy": null
    },
    {
      "username": "another@example.com",
      "password": "password",
      "proxy": "http://127.0.0.1:7890"
    }
  ],
  "server": {
    "host": "0.0.0.0",
    "port": 8000
  }
}
```

### 2. 安装依赖

```bash
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 3. 运行服务

本服务由两个独立进程组成，共用同一份 `env.ini` 与同一套 PostgreSQL / Redis：

```bash
# 数据服务（对外唯一入口，uvicorn，HTTP/1.1 + WebSocket + SSE，:8001）
python main.py

# 节点控制服务（仅节点与数据服务内部可达，Hypercorn + h2c，:8003）
python -m node_server
```

浏览器 / App / 终端 / 文件 / 会话客户端一律连数据服务（:8001），不直连控制服务。
节点则从各自机器拨到控制服务（`node_server_public_url`）。

两台机器部署时，数据服务和控制服务分别读取对应的配置，但 `node_control_token` 必须在两边使用同一个值：

- `node_control_token` — 数据服务→控制服务的内部 Bearer token；控制服务用同一值校验
- `node_credential_encryption_key` — 节点 TOTP 凭据的 AES-256 加密密钥，仅控制服务使用，不能随意轮换
- `node_server_public_url` — 节点拨号地址
- `agent_compose_base_url` — 数据面→控制面地址

切换铁律：先停旧控制进程再启新进程，绝不让两个 Registry 同时对同一批节点下发命令。

### Docker 运行

```bash
# 构建镜像
docker build -t qwen-proxy .

# 运行容器
docker run -d -p 8000:8000 -v $(pwd)/config.json:/app/config.json --name qwen-proxy qwen-proxy
```

或使用 docker-compose：

```bash
docker-compose up -d
```

## API 使用

### 获取模型列表

```bash
curl http://localhost:8000/v1/models
```

### 对话接口（非流式）

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen3.6-plus",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

### 对话接口（流式）

```bash
curl http://localhost:8000/v1/chat/completions \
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
    base_url="http://localhost:8000/v1",
    api_key="dummy"  # 任意值即可
)

# 非流式
response = client.chat.completions.create(
    model="qwen3.6-plus",
    messages=[{"role": "user", "content": "你好"}]
)
print(response.choices[0].message.content)

# 流式
stream = client.chat.completions.create(
    model="qwen3.6-plus",
    messages=[{"role": "user", "content": "你好"}],
    stream=True
)
for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

## 支持的模型

- `qwen3.6-plus`（默认）
- `qwen-plus`
- `qwen-turbo`
- `qwen-max`

## 配置说明

在 `main.py` 中修改以下配置：

```python
TOKEN = "your_token_here"  # 你的 Qwen token
USER_AGENT = "..."         # User-Agent
BASE_URL = "https://chat.qwen.ai/api/v2"  # API 基础地址
```

## 环境变量（可选）

可以通过环境变量配置：

```bash
export QWEN_TOKEN="your_token_here"
export QWEN_PORT=8000
```

然后在代码中读取：
```python
import os
TOKEN = os.getenv("QWEN_TOKEN", "default_token")
```

## 注意事项

- 账号密码使用 SHA256 加密传输
- 多账号自动轮询负载均衡
- Token 自动获取和刷新
- 建议在生产环境中使用环境变量管理敏感信息
- 默认端口为 8000，可在 `config.json` 中修改
