# Ai Lubricant

Ai Lubricant 是面向团队与个人的 AI 开发平台。它以统一的大模型网关为底座，把模型聚合、Agent 运行时、开发工作区、远程节点、移动端与安全治理整合为一套可私有化部署的系统，并提供 OpenAI / Anthropic 兼容接口。

## 核心能力

- **统一模型网关**：多渠道、多账号统一接入，渠道智能选路、冻结与双层重试、用量归一；支持网络代理、URL 前缀代理、直连和节点出口四种模式，代理池可统一管理并按账号绑定。
- **Agent 运行时**：主 Agent、子 Agent、终端 Agent、网页内 Agent、邮箱 Agent、记忆增强与定时任务。Agent 能力随数据服务运行，不需要额外的 Agent 进程。
- **编辑器接入**：支持 Claude Code、Codex、OpenCode 等主流 CLI；提供项目与任务上下文、多任务隔离，以及编辑器工作区文件和终端能力。
- **远程节点**：节点主动连接平台，无需公网 IP 和 SSH；支持 execution、management、passive management 角色，以及 PTY、主机命令、文件服务和 HTTP 代理出口，节点凭据使用 TOTP 封存。
- **浏览器控制**：MV3 扩展连接真实 Chrome，提供 CDP 工具集、网页内 Agent 和任务级会话隔离。
- **手机控制**：device-control 通过配对码接入 Android 真机，支持无障碍读屏、截图和指令下发；iOS 使用 node-ios 通道。
- **移动端 App**：iOS / Android 客户端支持远程跟踪、创建和操控任务，以及语音转写、附件和版本升级。
- **MCP、技能与插件生态**：提供 MCP、技能、插件、渠道模板和提示词市场，支持 Git 仓库分发、安装、版本管理和权限治理。
- **安全治理**：覆盖 API Key 生命周期、子 Key 权限收窄、令牌哈希存储、节点凭据封存、审计日志和请求级观测。

## 文档

面向使用者的完整文档位于 [`docs-site/`](docs-site/)。这是可以独立部署的纯静态文档站，入口为 [`docs-site/index.html`](docs-site/index.html)，覆盖产品能力、部署、环境变量、节点、移动端、API 和运维说明。

## 架构

主仓库保留 Ai Lubricant 的数据服务、业务层和治理能力；节点、前端和移动端以独立仓库挂载为 submodule：

| 目录 | 作用 | 许可/来源 |
| --- | --- | --- |
| `server/`、`agent/`、`limits/`、`providers/` 等 | 主数据服务、模型聚合、Agent、限流计费和管理 API | 本仓库 BSL 1.1 |
| `node_server/` | 独立节点控制面，接收节点主动连接 | 独立仓库，见其 LICENSE/NOTICE |
| `nodes/` | execution / management 节点客户端与运行时 | 独立仓库，见其 LICENSE/NOTICE |
| `user-frontend/` | 用户门户前端 | 独立仓库，见其 LICENSE/NOTICE |
| `mobile/` | 移动端工程 | 独立仓库，见其 LICENSE/NOTICE |
| `device-control/` | 设备控制 MCP 与移动设备协议实现 | 独立仓库，见其 LICENSE/NOTICE |

主服务和控制服务仍可按原有方式分别启动：

| 服务 | 启动命令 | 默认端口 | 用途 |
| --- | --- | --- | --- |
| 数据服务（含 Agent 运行时） | `python main.py` | 8001 | 对外 API、管理接口、Agent 和 MCP runtime |
| 节点控制服务 | `python -m node_server` | 8003 | 节点主动连接与控制 |
| Tunnel Runtime（按需） | `python -m tunnel_server` | 8004 | 内网穿透运行时 |

## 快速开始

### 本地运行

需要 Python 3.11、PostgreSQL 16+ 和 Redis 6+。首次使用时复制环境模板并填写连接信息：

```bash
cp .env.example .env
pip install -r requirements.txt
python main.py
```

需要节点时，在另一个终端启动节点控制服务：

```bash
python -m node_server
```

需要内网穿透时，再启动 Tunnel Runtime：

```bash
python -m tunnel_server
```

`.env` 只保存连接、密钥和启动级选项；渠道、模型、账号、API Key 等业务数据存储在 PostgreSQL / Redis。`env.ini.example` 仅用于兼容旧部署，新部署优先使用 `.env`。

### Docker Compose

```bash
cp .env.example .env
docker compose up -d
```

Compose 可统一启动 PostgreSQL、Redis、数据服务、节点控制服务和 Tunnel Runtime。具体端口、持久化卷、生产反向代理和 ClickHouse 配置见 [`docs-site/deploy.html`](docs-site/deploy.html)。

### 桌面版

Windows 桌面壳的构建入口为：

```powershell
powershell -ExecutionPolicy Bypass -File desktop/build.ps1
```

桌面版与本地服务使用相同的数据服务、节点控制服务和 Tunnel Runtime；构建前需要准备 `user-frontend/dist`。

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

GitHub 发布使用 [`script/publish_github.sh`](script/publish_github.sh) 生成快照。内部开发仓库保留完整历史，公开仓库只接收选定版本的发布快照。

独立 submodule 具有自己的许可证和归属声明，使用或再分发时必须同时遵守各自目录中的 LICENSE、NOTICE 以及上游项目要求。根目录 [`NOTICE`](NOTICE) 记录本仓库与独立组件的来源边界。
