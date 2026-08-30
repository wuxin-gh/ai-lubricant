# Ai Lubricant

Ai Lubricant 是一个面向团队与个人的 AI 开发平台。它提供统一的大模型网关、渠道与账号治理、Agent 运行时、远程节点、内置工具和管理接口，并兼容常见的 OpenAI API 调用方式。

> **当前仓库仍托管在内部 Git 服务。** 公开发布到 GitHub 前，会将各子仓库切换为对应的公开地址，并使用不包含内部凭据和历史遗留内容的发布历史。

## 文档

面向使用者的完整文档位于 [`docs-site/`](docs-site/)。它是可以独立部署的纯静态文档站，入口为 [`docs-site/index.html`](docs-site/index.html)，覆盖产品能力、部署、环境变量、节点、移动端、API 和运维说明。

仓库中的 `docs/` 保留为开发与历史资料，不作为当前对外使用说明；部署时请以 `docs-site/` 和本 README 为准。

## 架构

主仓库保留 Ai Lubricant 的数据服务、业务层和治理能力；节点、前端和移动端以独立仓库挂载为 submodule：

| 目录 | 作用 | 许可/来源 |
| --- | --- | --- |
| `server/`、`agent/`、`limits/`、`providers/` 等 | 主数据服务、模型聚合、Agent、限流计费和管理 API | 本仓库 BSL 1.1 |
| `node_server/` | 独立节点控制面，接收节点主动连接 | 独立仓库，见其 LICENSE/NOTICE |
| `nodes/` | execution / management 节点客户端与运行时 | 独立仓库，见其 LICENSE/NOTICE |
| `user-frontend/` | 用户门户前端 | 独立仓库，见其 LICENSE/NOTICE |
| `mobile/` | 移动端工程 | 独立仓库 |
| `device-control/` | 设备控制 MCP 与移动设备协议实现 | 独立仓库，见其 LICENSE/NOTICE |

主服务和控制服务仍可按原有方式分别启动，不要求所有子模块都随主程序启动：

| 服务 | 启动命令 | 默认端口 | 用途 |
| --- | --- | --- | --- |
| 数据服务 | `python main.py` | 8001 | 对外 API、管理接口和 WebSocket/SSE |
| 节点控制服务 | `python -m node_server` | 8003 | 节点主动连接与控制 |
| Tunnel Runtime | `python -m tunnel_server` | 8004 | 穿透运行时（按需部署） |

## 快速开始

### 本地运行

需要 Python 3.11、PostgreSQL 16+ 和 Redis 6+。首次使用时复制环境模板并填写连接信息：

```bash
cp .env.example .env
# 编辑 .env，至少填写 PostgreSQL、Redis 以及需要启用的密钥

pip install -r requirements.txt
python main.py
```

节点控制服务在另一个终端启动：

```bash
python -m node_server
```

`.env` 只保存连接、密钥和启动级选项；渠道、模型、账号、API Key 等业务数据存储在 PostgreSQL / Redis。不要把真实 `.env`、`env.ini` 或任何凭据提交到版本库。`env.ini.example` 仅用于兼容旧部署，新的部署优先使用 `.env`。

### Docker Compose

```bash
cp .env.example .env
docker compose up -d
```

Compose 默认启动 PostgreSQL、Redis、数据服务和节点控制服务；Tunnel Runtime 可按部署需要启用。完整端口、持久化卷、生产反向代理和 ClickHouse 配置见 [`docs-site/deploy.html`](docs-site/deploy.html)。

### 桌面版

Windows 桌面壳的构建入口为：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build.ps1
```

桌面版仍使用相同的数据服务和节点控制服务；首次启动向导会写入用户目录中的 `.env`。构建前需要准备 `user-frontend/dist`。

## API 示例

获取模型列表：

```bash
curl http://localhost:8001/v1/models
```

使用 OpenAI SDK：

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8001/v1",
    api_key="your-api-key",
)

response = client.chat.completions.create(
    model="your-model",
    messages=[{"role": "user", "content": "你好"}],
)
print(response.choices[0].message.content)
```

具体的流式响应、错误格式、兼容协议和鉴权方式见 [`docs-site/users-api.html`](docs-site/users-api.html)。

## 发布与许可证

本仓库自研部分采用 **Business Source License 1.1（BSL 1.1）**。在 Change Date 到来前，个人、学习研究、内部评估和非商业使用按 LICENSE 约定进行；商业产品、商业服务、经营性活动或向第三方提供营利服务，需要事先取得著作权人的商业授权。Change Date 和 Change License 以 [`LICENSE`](LICENSE) 为准。

独立 submodule 具有自己的许可证和归属声明，使用或再分发时必须同时遵守各自目录中的 LICENSE、NOTICE 以及上游项目要求。根目录 [`NOTICE`](NOTICE) 记录本仓库与独立组件的来源边界。

## 安全提示

- 不要提交 `.env`、`env.ini`、数据库备份、日志、Token、Cookie 或 API Key。
- 公开发布前必须轮换开发环境中曾经使用过的凭据，并检查 Git 历史、构建产物和截图。
- 节点控制 Token、节点凭据加密密钥和附件签名密钥在多实例部署中必须按文档配置。
- 发现安全问题请通过项目维护者提供的私有渠道报告，不要在公开 issue 中粘贴真实凭据。
