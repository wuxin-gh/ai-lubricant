# Ai Lubricant 部署指南

本文件是 Ai Lubricant **部署唯一权威文档**。历史 README 里的「Qwen 反向代理 / config.json」叙事已废弃，以本文件为准。

生产裸跑（systemd）的版本升级见 [服务端一键升级](#服务端一键升级releases--current-布局)——管理端点一下即可拉代码、装依赖、切版本、重启，失败自动回切。

## 架构概览

服务由**一个主进程承载一切**（uvicorn，单端口）：

| 进程 | 入口 | 服务器 | 协议 | 端口 | 可达性 |
|---|---|---|---|---|---|
| 数据服务 + 节点控制面 | `python main.py` | uvicorn | HTTP/1.1 + WebSocket + SSE | `8001` | 对外唯一入口 |

> **2026-10-27 变更**：节点控制面不再独立成进程。D1 把 NodeConnect 从 h2c 迁移到 WebSocket
> (`/ws/node`)，控制面路由直接挂载进主进程 lifespan（`node_server.wiring.startup(app)`），
> 与数据服务共用同一个 uvicorn 实例、同一个端口。**部署/重启只需处理 `main` 一个引擎**。

**谁连谁**：

- 浏览器 / App / 终端 / 文件 / 会话客户端 → 主服务（`:8001`）。
- 节点从各自机器拨到主服务（`node_server_public_url`，`:8001`，WS `/ws/node`）。
- 主服务的数据面（`node_client`）与 tunnel-server 都经 `AGENT_COMPOSE_BASE_URL` 调控制面
  （现为本进程回环），用 `node_control_token` 鉴权。

依赖中间件：

| 服务 | 用途 | 必需 |
|---|---|---|
| PostgreSQL | 业务配置（渠道/模型/api_keys 等） | 是 |
| Redis | 运行态/冻结态真相源（账号池、模型级冻结镜像、智能选择评分） | 是 |
| ClickHouse | 请求 payload 双写 | 否（默认关闭） |

### 网关（llm-gateway）：单容器 3 worker

`docker-compose.product.yml` 只起**一份**请求面容器 `llm-gateway`，容器内 uvicorn 默认
`--workers 3`（`LLM_GATEWAY_WORKERS` 可覆盖）。nginx 的 `app_gateway` upstream 只有这一个地址：

| 位置 | 值 |
|---|---|
| compose 服务块 | `llm-gateway`（`expose: 8002`，不映射宿主端口） |
| nginx env | `LLM_GATEWAY_HOSTS=llm-gateway:8002`（单地址） |
| main env | `LLM_GATEWAY_URL=http://nginx:80` |

**为什么 main 的地址写 nginx**：`LLM_GATEWAY_URL` 是**单地址**——main 的 `/v1` 转发
（`main.py` 的 `register_forward_on`）与进程内 agent 直调（`agent_service_v2/api.py` 的
`_gateway_base_url()`）都只认它。写 nginx 而不是网关容器名，以后加减上游只动 nginx 的
`LLM_GATEWAY_HOSTS`，main 不用改。`MAIN_PROXY=false` 时 main 不挂 `/v1`，不存在回环。

取舍与边界：

- 并发上限 = `LLM_GATEWAY_WORKERS`（3 个 worker 进程）。**不再用多容器扩容**：每个 worker
  各自全量 bootstrap 账号池 + 订阅 runtime_sync，副本翻倍会成倍放大 PG/Redis 连接数与启动读。
- 要临时提速只调 `LLM_GATEWAY_WORKERS`。确需多副本时，再加 `llm-gateway-N` 服务块并把
  `LLM_GATEWAY_HOSTS` 改成逗号列表（两处必须一致），`40-gen-upstreams.sh` 会展开成多条
  server 交给 nginx 轮询。
- 单容器即单点：容器重启/升级期间有一个 502 窗口（没有第二副本兜底），而
  `POST /v1/chat/completions` 非幂等、默认不重试——客户端要自带重试。容器靠
  `restart: unless-stopped` + healthcheck 收敛。
- 每进程内存态（`llm/gateway/recent_log.py` 的近期日志 / token 统计）不跨 worker 聚合，
  管理端读的是 PG，功能不受影响。
- **从双副本切过来时**：`docker compose up -d` 不会删除已消失的服务，旧
  `ai-lubricant-llm-gateway-2` 容器会作为 orphan 继续跑并占 8002 之外的资源。
  切换命令用 `docker compose -f docker-compose.product.yml up -d --remove-orphans`
  （或先 `docker rm -f ai-lubricant-llm-gateway-2`），并确认 nginx 已重建
  （它的 `LLM_GATEWAY_HOSTS` 变了，depends_on 会连带重建）。

### 多进程拆分形态下的 `/mcp/*` 路由归属（nginx 入口）

`docker-compose.product.yml`（`MAIN_PROXY=false`，nginx 为唯一入口）下 `/mcp/*` 由**两个进程**承载，
路由表见 `deploy/nginx/ai-lubricant.llm.conf`：

| 路径 | 承载进程 | 内容 |
|---|---|---|
| `/mcp/(catalog\|services\|users\|my-services\|builtin-tools\|runtime\|runtime-settings\|market-settings)/*` | **main**（`mcp/api.py`） | 管理端 REST：服务目录与 CRUD、授权用户/令牌/授权、我的服务、内置工具、运行时版本管理、连接展示设置 |
| `/mcp/{service}/(sse\|messages\|rpc\|session\|ws/*)`、`/mcp/admin/*`、`/mcp/node-hosted/*`、`/mcp/device-control/*`、`/mcp/health` | **mcp-runtime**（`mcp_runtime/`） | 运行期：SSE/WS 网关、插件热加载、设备/浏览器长连接、健康探针 |

匹配顺序：先按运行期 SSE/WS 后缀 regex（`^/mcp/[^/]+/(sse|messages|rpc|session|ws/…)`）分流，再按管理端前缀 regex
分流，其余落 `/mcp/` 兜底到 mcp-runtime。

**注意**：`MAIN_PROXY=false` 时 main 不挂 `/mcp/*` 转发，nginx 必须按上表分流——把整段 `/mcp/`
一股脑转给 mcp-runtime 会让管理端 REST 全部 404（如 `GET /mcp/users`）。在 main 的 `mcp/api_*`
下**新增管理端前缀**时，必须同步在 nginx 路由 regex 里登记，否则线上 404。

**已知降级**（`mcp_runtime/HANDOFF.md` 边界 #2）：拆分形态下管理端的 start/stop/reload/activate
等短路径仍直调 main 进程内的 `mcp_runtime.admin_api.*_core`，操作的是 main 里空掉的 registry，
不会作用到真正服务的 8005 实例；需要时改打 mcp-runtime 的 `/mcp/admin/*`（服务间内部调用）。

### 供应商管理域 → LLM 控制面（辅助网关）

`docker-compose.product.yml` 下，供应商/模型域的管理接口不再由 main 承载，而是由
**LLM 控制面**（`llm-scheduler` 进程内挂的 HTTP，容器端口 8006，仅 compose 网络内可见）
承载，路由表见 `deploy/nginx/ai-lubricant.llm.conf`：

| 路径前缀 | 承载进程 |
|---|---|
| `/admin/providers*`、`/admin/custom-providers*`、`/admin/builtin-providers`、`/admin/fetch-models`、`/admin/channel-catalog*`、`/admin/channel-importers*`、`/admin/model-routing`、`/admin/routing-scoring-matrix`、`/admin/model-groups*`、`/admin/model-metadata*`、`/admin/header-templates`、`/admin/model-rule-templates`、`/admin/accounts/*`、`/admin/config/providers/*` | **llm-scheduler**（控制面，8006） |
| `/admin/provider/{name}`（SPA 页面）、`/admin/login`、`/admin/notifications`、`/admin/config`、`/admin/security`、其它 admin 接口 | **main** |
| `/v1/*`、裸 `/chat/completions` 等 | **llm-gateway** |

鉴权仍在 main：nginx 对控制面路径先发 `auth_request /admin-authz`（打在 main），
200 才放行，并用 `auth_request_set` 把身份头 `X-Authz-User-Id` / `X-Authz-Is-Admin`
注入控制面请求；控制面自身**不验 cookie/token**，只信任这层内网边界
（`LLM_CONTROL_TOKEN` 可加一道内网 token）。控制面端口不映射宿主，nginx 是唯一入口。

同步语义（`server/runtime_handlers.py`）：
- 供应商写操作统一落在控制面，写完广播事件；`llm-gateway` / main / scheduler 各自维护镜像。
- 事件/60s 对账会检测「渠道池缺失」→ 建池；「代码渠道 `code` 指纹变化」→ 重新 exec 换类；
  其余配置就地刷新配置桶 + 账号限额（`rate_limit` 不再等 60s）。
- 限流/冷却/冻结策略（`provider_limit_policies`）变更走 `EVENT_LIMIT_POLICY` 广播 +
  5 分钟节流对账，接收端清策略缓存后回源并应用到运行池。

**单体部署**（`docker-compose.yml`，无控制面进程）不设 `LLM_CONTROL_REMOTE`，
供应商路由继续由 main 承载，行为不变。新增供应商域管理前缀时，必须同时改
`server/control_plane.py` 的 `_PROVIDER_DOMAIN_PREFIXES` 与 nginx 路由 regex，否则线上 404。

## 配置与环境变量

**所有启动依赖配置项与环境变量见** → [ENV_VARS.md](ENV_VARS.md)

优先级铁律：**环境变量 > `.env` 字段 > 内置默认值**。`.env` 含明文密码已 gitignore，用 `.env.example` 作模板复制。

至少要配置：PG 连接（host/port/user/password/database）、Redis 连接（host/port/db/prefix_key/max_connections）、`node_control_token` / `node_credential_encryption_key` / `agent_attachment_signing_key`（**容器创建前必须手填非空值**，生成方式见下方形态 A 第 2 步；留空时控制服务会尝试「生成后写回 `.env`」，在 Docker 单文件挂载上会因文件重命名报 EBUSY 而拒启）。

## 部署形态

### 形态 A：Docker Compose 一键（本机 / 测试，推荐）

`docker-compose.yml` 已覆盖两进程 + PG + Redis（ClickHouse 走 profile，按需启）：

```bash
# 1. 复制配置模板并填值（compose 起本机中间件，PG/Redis 地址用环境变量指向容器服务名）
cp .env.example .env
#   必填：POSTGRES_PASSWORD、AI_LUBRICANT_BOOTSTRAP_ADMIN_EMAIL/_PASSWORD
#   必填：NODE_CONTROL_TOKEN / NODE_CREDENTIAL_ENCRYPTION_KEY / AGENT_ATTACHMENT_SIGNING_KEY
#         （第 2 步生成后填入；留空会导致控制服务写回 .env 失败而拒启）

# 2. 生成三个共享密钥并写入 .env（三选一，任意一种即可，不需要 Python）：
#    a) 有 python：   python script/init_compose_env.py     # 自动写入，幂等
#    b) 有 openssl：  openssl rand -base64 32  → NODE_CONTROL_TOKEN=
#                     openssl rand -hex 32     → NODE_CREDENTIAL_ENCRYPTION_KEY=
#                     openssl rand -base64 48  → AGENT_ATTACHMENT_SIGNING_KEY=
#    c) 都没有：      浏览器搜「random hex generator」生成随机串填入

# 3. 一键起依赖 + 主容器（控制面是其子进程，一起起）
docker compose up -d --build          # postgres + redis + ai-lubricant (+ tunnel-server)
#   改了 .env 必须 up 重建，restart 不重新解析 env_file（改密钥后无效）

# 4.（可选）启用 ClickHouse
docker compose --profile clickhouse up -d
```

compose 内 `ai-lubricant` / `tunnel-server` 共用同一镜像 `ai-lubricant:<TAG>`：**只由 `ai-lubricant` 服务 `build:` 一次**，`tunnel-server` 仅 `image:` 引用（`pull_policy: never`）——避免同 tag 并行构建互踩、以及被当成远程镜像去 pull。节点控制面**不再是独立 compose 服务，也不再是子进程**：D1 起它挂在 `ai-lubricant` 主进程里（单端口 8001，WS `/ws/node` + unary），外部节点拨宿主映射端口进来，`tunnel-server` 经服务名 `ai-lubricant:8001` 调它。PG/Redis 通过环境变量指向容器服务名 `postgres`/`redis`，`node_control_token` 由 .env 传递（容器读同一文件）。

端口映射：宿主 `3006 → 8001`（数据服务 + 节点控制面）、`15432 → 5432`（PG）、`6479 → 6379`（Redis）。远程节点接入时 `AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL` 填宿主可达地址 + 宿主映射端口（默认 `http://<宿主>:3006`）。

#### 国内部署加速（可选）

国内网络直连 Docker Hub / npmjs / Alpine CDN 很慢。在 `.env` 里设：

```bash
MIRROR_MODE=cn                            # 节点镜像 build + 运行时 npm 全走国内源
DOCKER_REGISTRY_PREFIX=docker.1ms.run/    # compose 拉基础镜像走加速器（含结尾 /）
```

- `MIRROR_MODE=cn`：服务端渲染节点安装脚本时自动为节点镜像 build 注入
  `--build-arg`（Alpine 基础镜像 / apk / npm 三层海外源换国内），并给节点进程
  导出 `NPM_CONFIG_REGISTRY`，使其装/升级编辑器 CLI（claude/codex/gemini 等）走
  npmmirror。**无需改节点侧任何配置**。
- `DOCKER_REGISTRY_PREFIX`：compose 的镜像插值不认 `MIRROR_MODE`，所以这一行
  要单独设（主服务 `FROM` + postgres/redis/clickhouse 拉取都吃它）。
- 两行**都留空 = 直连海外**，行为与不开完全一致。

三个地址均可覆盖（指向私有镜像 / 阿里云个人加速器 `<id>.mirror.aliyuncs.com/` /
自建反代）：`DOCKER_REGISTRY_PREFIX` / `NPM_REGISTRY` / `APK_MIRROR`，默认值
`docker.1ms.run/`、`https://registry.npmmirror.com`、`mirrors.aliyun.com`。

> 注意：`docker.1ms.run` 是公共加速器，可用性可能变动；生产建议换成阿里云个人
> 加速器或自建 registry proxy。

### 形态 B：宿主机裸跑（指向远端 PG/Redis）

适合 PG/Redis 已在远端（如内网 `10.x.x.x`）的情况：

```bash
# 1. 装依赖
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 2. 配置 .env 指向远端 PG/Redis
cp .env.example .env
#   [postgres] host=10.x.x.x port=15432 ...
#   [redis]    host=10.x.x.x port=6579 ...

# 3. 起数据服务（控制面在主进程内，一起起）
python main.py            # :8001 同时承载数据服务与节点控制面，无需另开终端
```

中间件也可本机用 compose 起、应用裸跑：`docker compose up -d postgres redis`，再让 `.env` 指向 `127.0.0.1`。

### 形态 C：生产

Linux 容器或 systemd，沿用形态 B 的配置方式（.env 指向生产 PG/Redis）。生产铁律：

- **切换主服务：先停旧再启新**，绝不让两个 Registry 同时对同一批节点下发命令。
- `node_credential_encryption_key` 一旦生成不得轮换，否则已加密节点凭据全部失效；建议在 .env 显式预置。
- `node_control_token` / `node_credential_encryption_key` / `agent_attachment_signing_key` 均须启动前手填非空（生成后不可更改，多实例必须同值）；主进程内控制面会首启写回 token。
- 数据服务前端产物需单独构建（见下），随镜像/部署包分发。

## 服务端一键升级（releases + current 布局）

生产裸跑（systemd）支持在管理端**点一下升级**：拉代码 → 装依赖 → 切版本 → 顺序重启 → 健康检查，失败自动回切。前端产物已随库发布（`publish_github.sh` 第 0.5 步构建 dist），部署机**不需要 Node 工具链**。

Docker Compose 形态不走这条链路（镜像即版本，继续 `docker compose build && up -d`）。

### 目录布局

```
/opt/ai-lubricant/
├── releases/
│   ├── v260909/          # 每个版本一份完整克隆（自带 venv/，含子模块与 dist）
│   └── v260912/
├── current -> releases/v260912   # 原子指针；翻转 = 升级提交点
├── shared/               # 跨版本共享，不随旧 release 被 GC
│   ├── .env              # 真身在此；每个 release 里软链它（附件签名 key 跨版本存续）
│   ├── alb.env           # systemd EnvironmentFile：数据目录覆盖 + APP_VERSION
│   ├── wait-health.sh    # 健康探针（服务单元 ExecStartPost 调用）
│   ├── data/  attachments/  logs/  deleted_backups/  mc-tunnel-bins/
└── /var/lib/alb/         # 升级状态目录（bootstrap 创建；web 进程与 updater 都读写）
    ├── upgrade_target    # 升级标记文件（path unit 盯它）
    └── upgrade_state.json # phase 状态机（管理端轮询）
```

服务单元默认以 root 运行（未设 `User=`），因此 web 进程对 `/var/lib/alb` 天然可写。若改为专用用户运行，需把该目录（及 `shared/`、`releases/`）chown 给该用户，并给 updater 单元 systemctl 权限。

运行时数据全部经 `shared/alb.env` 指到 `shared/`（`GENERIC_AGENT_MEMORY_ROOT` / `GENERIC_AGENT_SOP_SOURCE_ROOT` / `AGENT_RESOURCE_STORE` / `ATTACHMENTS_ROOT` / `DELETED_BACKUPS_DIR` / `LOG_DIR` / `MC_TUNNEL_BIN_DIR`），所以 release 目录随升级 GC 不影响任何状态。

### 一次性安装（部署机 root）

前提：Linux + systemd + `git` + `python3`（含 venv 模块）+ `curl`。

```bash
# 把现有裸跑目录迁到 releases 布局（--source-dir 指现有代码根，用于迁移运行时数据）
bash script/server_upgrade_bootstrap.sh \
  --tag v260912 \
  --repo-url https://github.com/wuxin-gh/ai-lubricant.git \
  --source-dir /path/to/现有代码目录

# 先看要做什么（不落盘、不装单元）
bash script/server_upgrade_bootstrap.sh --tag v260912 --repo-url <url> --dry-run
```

脚本幂等，可重复跑。做四件事：建目录骨架 → 迁移运行时数据到 `shared/` → 生成 `shared/alb.env` → clone 首个 release + 建 venv + 翻指针 → 装并 enable 六个 systemd 单元。

### 升级流程

```
管理端（市场管理 → 服务端）
  ① 登记版本：选 git tag + 写备注（登记即门槛——publish 只是把 tag 推上 GitHub 当源料，
     登记了才可见；draft 状态不推送给用户）
  ② 点「升级到 vX」→ 确认
       ↓
web 进程（数据服务）
  后台 git clone --branch vX（走平台代理池选定代理，只拉 node_server + user-frontend 两子模块）
  → 拉完原子写 /var/lib/alb/upgrade_target
       ↓
宿主侧（systemd，root，独立 cgroup）
  alb-upgrade.path 收到文件变更立即触发 alb-upgrade.service
  （alb-upgrade.timer 每 30s 兜底——path 在 service 运行期间抑制不重复触发）
       ↓
server_updater.sh
  认领标记(mv) → 校验 tag → 预检关键文件 → venv + pip install
  → 翻 current 指针 → 写 APP_VERSION → 重启 alb-main（控制面子进程随它一起换新）
  → 等 :8001/mcp/health（控制面随主服务）→ 重启 alb-tunnel → 健康验证 → 失败回切旧版 → GC（保留 current + 最近 2 版）
```

**为什么执行在宿主侧而不是 web 进程**：systemd 停服务会按 cgroup 杀掉该单元的全部后代，web 进程 spawn 的升级脚本会被一起杀死（checkout 做一半）。且 bash 边读边执行，脚本原件被替换后会读到乱字节。宿主侧独立进程两者都规避。

### 断电安全

| 断电时机 | 结果 |
|---|---|
| clone 中 / venv+pip 中 | `current` 仍在旧版，开机起完整旧版（新 release 是半成品，下次升级自动清理重建） |
| 翻指针后、重启前 | 开机起完整新版（venv 已装毕） |
| 翻指针后、`APP_VERSION` 未写 | 自愈分支（`target == current`）补写 env + 重启收敛 |

### 回滚

管理端对**已登记的旧版本**再点一次升级即可（流程完全复用，updater 切回旧 tag + 重启）。`server_updater.sh` 的健康验证失败也会自动回切。

### 运维

```bash
# 查看状态
systemctl status alb-main alb-tunnel
systemctl list-timers alb-upgrade.timer
curl -s http://127.0.0.1:8001/api/v1/server/config | grep current_version

# 升级日志（管理端「复制日志路径」按钮也是这个）
tail -f /opt/ai-lubricant/shared/logs/upgrade.log

# 预检（不认领标记、不装依赖、不重启）
DRY_RUN=1 bash /opt/ai-lubricant/current/script/server_updater.sh
```

可覆盖的环境变量：`SERVER_RELEASES_DIR` / `SERVER_CURRENT_LINK` / `SERVER_SHARED_DIR` / `SERVER_UPGRADE_STATE_DIR` / `SERVER_UPGRADE_REPO_URL` / `ALB_{NODE,MAIN,TUNNEL}_SERVICE` / `ALB_{MAIN,NODE,TUNNEL}_PORT` / `PIP_INDEX_URL` / `SERVER_UPGRADE_HEALTH_TIMEOUT`。

## 形态 D / E / F：无 Docker 原生启动

`native_deps/` 包可在无 Docker 时首次运行下载并拉起 PostgreSQL / Redis / ClickHouse + 三个 app 服务。三种形态共用同一套下载/初始化/健康检查逻辑：

| 形态 | 入口 | 适用 |
|------|------|------|
| D. exe 内嵌 webview | `AiLubricant.exe`（桌面打包，见 `desktop/README.md`） | Windows 双击 |
| E. supervisord | `bash script/native_launch.sh supervisord-conf && supervisord -c <生成配置> -n` | Linux 生产裸跑 |
| F. Linux 单脚本 | `bash script/native_launch.sh up` | VPS / 单机一键 |

首次运行自动下载 PostgreSQL/Redis/ClickHouse 二进制到用户数据目录（Windows `%LOCALAPPDATA%\AiLubricant\native-deps`、Linux `~/.local/share/ai-lubricant/native-deps`，`NATIVE_DEPS_ROOT` 可覆盖），`initdb` 初始化 PG、生成 Redis/ClickHouse 配置，并写入 `.env` 的连接键（本地 `127.0.0.1` + 非默认端口 15432/6479，避免与系统 PG/Redis 冲突）。

```bash
# 形态 F：Linux 单脚本一键起
bash script/native_launch.sh up        # 下载+起 PG/Redis/CH + main/node/tunnel，前台
# 形态 E：supervisord
bash script/native_launch.sh supervisord-conf   # 生成 conf（含 6 个 program）
supervisord -c <生成的 conf 路径> -n
```

环境变量覆盖（airgapped/镜像/版本锁定）：

| 变量 | 作用 |
|------|------|
| `NATIVE_POSTGRES_VERSION` / `NATIVE_REDIS_VERSION` / `NATIVE_CLICKHOUSE_VERSION` | 锁定版本 |
| `NATIVE_<PG\|REDIS\|CLICKHOUSE>_DOWNLOAD_URL` + `NATIVE_<...>_SHA256` | 覆盖下载源（内网镜像/自建）；必须同时给 SHA256，拒绝无校验下载 |
| `NATIVE_DEPS_PROXY` | 下载走 HTTP 代理（如 `http://127.0.0.1:7890`） |
| `NATIVE_DEPS_ROOT` | 二进制/数据/配置根目录 |
| `CLICKHOUSE_REQUEST_PAYLOAD_ENABLED` | `true` 才下载并拉起 ClickHouse（默认不拉，省 200MB+） |

**Windows Redis 硬约束**：官方无 Redis 6+ Windows 版（本系统强制 RESP3，Redis ≥6.0）。Windows 形态默认走社区 Redis 7 构建（非官方），生产建议 Memurai 或 WSL2。用 `NATIVE_REDIS_DOWNLOAD_URL` + `NATIVE_REDIS_SHA256` 指向你的 Redis 7 Windows zip。检测到 <6.0 会明确报错而非静默起坏实例。

**已知限制**：
- ClickHouse 首次下载 ~200MB+；国内走 `NATIVE_DEPS_PROXY` 或用系统 clickhouse（命中 PATH 则跳下载）。
- Linux supervisord/单脚本在 musl/Alpine 上无法运行官方 glibc 二进制，用 glibc 发行版。
- PG 主版本固定 16（与 compose 一致），不自动跨版本升级。

### 形态 G：托管平台单容器（创空间类）

面向「推送 git 仓库触发构建、跑 Dockerfile、单容器、无 compose、无持久卷、应用须自己绑固定端口」的托管平台（如创空间）。用 [Dockerfile.codespace](Dockerfile.codespace) + [deploy/codespace/entrypoint.sh](deploy/codespace/entrypoint.sh)：一个容器内用 supervisord 拉起 PG + Redis + main + tunnel-server（节点控制面 h2c 是 main 的子进程，由 main 监管），**对外只监听 7860**（平台约定端口，`SERVER_PORT` 驱动 main）。

平台侧配置（对照 ModelScope `deploy_schema.json`）：

```json
{
  "sdk_type": "docker",
  "port": 7860,
  "resource_configuration": "platform/2v-cpu-16g-mem",
  "environment_variables": [
    { "name": "AI_LUBRICANT_BOOTSTRAP_ADMIN_EMAIL", "value": "you@example.com" },
    { "name": "AI_LUBRICANT_BOOTSTRAP_ADMIN_PASSWORD", "value": "<强密码>" }
  ]
}
```

本地验证：

```bash
docker build -f Dockerfile.codespace -t ai-lubricant-codespace .
docker run --rm -p 7860:7860 \
  -e AI_LUBRICANT_BOOTSTRAP_ADMIN_EMAIL=you@example.com \
  -e AI_LUBRICANT_BOOTSTRAP_ADMIN_PASSWORD='<强密码>' \
  ai-lubricant-codespace
```

要点：

- **平台约定**：`sdk_type=docker`、`port` 必须恰为 `7860`（schema 里写死 `const: 7860`）；`resource_configuration` 免费档 `platform/2v-cpu-16g-mem` 即 2 vCPU/16G，足够跑全套。
- **端口**：主服务绑 `SERVER_PORT`（默认 8001，容器内设 7860），节点控制面同端口；穿透 runtime 绑容器内网 `127.0.0.1:8004`，经穿透对外，不需宿主映射。节点拨号地址用 `AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL`（穿透后的公网地址）；节点 hello 里的网关 origin 用 `AI_LUBRICANT_GATEWAY_PUBLIC_URL`（创空间公网域名）显式覆盖。
- **自举幂等**：入口脚本先跑 `python -m native_deps.cli supervisord-conf`（initdb/写 `.env`/生成密钥，全部幂等）再 `exec supervisord -n`。容器 restart 保留文件 → 初始化跳过、PG 数据存活；重建清空 → 重新建库并重种管理员。
- **管理员**：`AI_LUBRICANT_BOOTSTRAP_ADMIN_*` 走平台**运行时**环境变量注入（不烘焙进镜像），应用启动时 `seed_bootstrap_admin` 播种（幂等：邮箱已存在则不重置密码）。变量名见上表；`_NAME` 可选，默认 `admin`。
- **中间件来源**：PG 16 走 PGDG apt 源、Redis 走 Debian apt（`native_deps.binaries.ensure_dep` 先 `which` 命中系统二进制，跳过 `native_deps` 的下载路径——其 Linux PG 二进制 URL 上游已 404、Redis 默认是源码 tarball）。构建期跑一次 `provision` 完成 initdb + 写 `.env`，容器启动不再下载。若坚持用自备二进制，设 `NATIVE_*_DOWNLOAD_URL` + `SHA256`。
- **资源**：单容器内 PG + Redis + 2 个 Python 进程共用内存；16G 档充裕（PG `shared_buffers=128MB`、Redis `noeviction`+`save ""`、ClickHouse 默认关）。2 vCPU 下首次构建较慢属正常。

### 形态 H：把节点跑在创空间里（ModelScope Studio）

形态 G 是「把**服务端**放进创空间」；形态 H 是「把**节点**放进创空间」——平台托管的容器当执行节点的宿主机。两者互不依赖，可只用其一。

入口：管理端「节点」页 → 执行节点 → 待审批行的**部署到创空间**按钮。填创空间仓库地址 + ModelScope 访问令牌即可，**全程无需去 ModelScope 网页操作**：服务端会自动建创空间（若不存在）、推 `Dockerfile`/`start.sh`/`health.js`/`README.md`、把凭据写成创空间环境变量、再调 OpenAPI 触发上线。

驱动这一切的是 ModelScope 官方 OpenAPI：

- **spec**：`https://www.modelscope.cn/.well-known/openapi.json`（OpenAPI 3.1.1）
- **base**：`https://modelscope.cn/openapi/v1`
- **认证**：`Authorization: Bearer <ModelScope API Token>`（访问令牌，`个人中心 → 访问令牌`）
- **客户端**：`user_platform/studio_api.py`

> ⚠ **前缀别搞混**：站点前端用的是 `/api/v1/...`，那套**只认浏览器会话 Cookie**，带令牌调永远返回 `user not logged in`。对外 OpenAPI 是 `/openapi/v1/...`，返回 `InvalidAuthentication: invalid token` 才说明「认令牌、但令牌不对」。两者信封也不同：前者 `{Code, Message}`，后者 `{success, code, message}`。

用到的端点：

| 端点 | 用途 |
| --- | --- |
| `POST /studios` | 自动建创空间（`sdk_type=docker`、`visibility=private`） |
| `POST /studios/{owner}/{repo}/deploy` | 上线 / 重新上线 / 唤醒（可重复调） |
| `POST /studios/{owner}/{repo}/stop` | 停止（释放算力） |
| `GET /studios/{owner}/{repo}` | 详情，含 `runtime.status` 与 `host` |
| `GET /studios/{owner}/{repo}/logs/{type}` | 构建/运行日志（排障） |
| `POST/PUT /studios/{owner}/{repo}/variables` | 写环境变量（凭据的落点） |

平台硬约束（来自 ModelScope 官方文档，决定了实现形状）：

| 约束 | 应对 |
| --- | --- |
| 容器**必须**监听 `0.0.0.0:7860`，端口写死不可改；8080 被平台占用 | 镜像里另起 `health.js` 占住 7860（节点本体只拨出、不监听），同时把它做成**节点状态页** |
| `/mnt/workspace` 是唯一持久卷，**构建期不可用** | runtime（189MB）烘进镜像层 `/opt/agent-compose/state`；会话工作树落 `/mnt/workspace/work` |
| 环境变量**运行时**注入，构建期不支持 | 凭据走 OpenAPI 的 `variables` 接口写入，`start.sh` 只读环境变量并**缺则报错退出** |
| 容器内**无 docker.sock** | 只能做 execution 节点；management 角色拉不起子节点 |
| `RunningInContainer()` 为真 | 自升级（换二进制）与 `env_mode=system` 被自动拒绝，属预期 |
| 免费档闲置**会休眠** | 后台循环查 `runtime.status`，只在 `Sleeping`/`Stopped` 时调 `deploy` 唤醒（`Building`/`Deploying` 时按兵不动，避免叠加构建） |

要点：

- **基础镜像 `node:20-slim`**：`agent-compose-runtime` 的 `package.json` 要求 `node >= 20`，Ubuntu 22.04 自带的 nodejs 是 12，装不上。
- **发行产物地址烘进 `ARG` 默认值**：创空间按仓库构建，**不能传 `--build-arg`**，默认值必须自足。地址来自 release catalog 的当前登记版本（与 docker 形态的 install.sh 同源）。
- **必须预置 runtime + 编辑器 CLI**：审批门禁要求节点注册时上报 `runtime_version` 与至少一个编辑器，而 runtime 平时靠审批后的 `RuntimeUpgrade` 推送——不预置就死锁。
- **凭据不落仓库**：节点 secret 经 `variables` 写进创空间环境变量，仓库文件里没有任何密钥 → 仓库可公开，轮换凭据不必重新部署。账本 `mc_studio_deployments` 另存一份封存的凭据（入驻时下发的只在 Redis 活 30 分钟，过期后「重新部署」就拿不到）。
- **启动方式显示为「创空间」**：节点带 `AGENT_COMPOSE_STARTUP_METHOD=studio` 启动，经 capability label 上报，前端 `STARTUP_METHOD_LABEL` 映射。**不走 protobuf 枚举**（加枚举要重新生成 pb2）。
- **服务端需要 `git`**：根 `Dockerfile` 已 `apt-get install git`；裸跑形态请自行安装。
- **构建期走国内源**：创空间构建机恒在阿里云国内，`Dockerfile` 默认把 apt 指到 `mirrors.aliyun.com`、npm 指到 `registry.npmmirror.com`（`STUDIO_APT_MIRROR` / `STUDIO_NPM_REGISTRY` 可覆盖为空以走官方源）。
- **服务端地址**：节点拨号地址在**入驻时**填一次（入驻弹窗的「服务端地址」，默认预填当前主机 + 主服务端口 8001），创空间侧只读展示。公网创空间必须用公网可达地址，否则节点永远连不上——地址是内网段时部署响应会带 warning。

## 前端产物

数据服务启动时查找 `user-frontend/dist/index.html` 作为用户门户与管理端共用 SPA（挂 `/admin-static`，API 前缀走后端、其余回退 index.html）。没有构建产物时根路径只返回前端构建提示，API 仍可正常运行。

```bash
cd user-frontend
pnpm install && pnpm build    # 产物落到 user-frontend/dist
```

## 启动顺序与切换铁律

1. 起 PG → Redis（或确认远端可达）。
2. 起主服务 `python main.py`（或 compose 的 `ai-lubricant`）——节点控制面 D1 起就在
   这个进程里（lifespan 调 `node_server.wiring.startup(app)` 挂载 WS `/ws/node` +
   unary 路由），**没有独立的控制面进程/端口要管**。
3. 切换版本 / 重启：直接重启主服务即可——单进程单端口，旧 Registry 随进程消失、
   新 Registry 随进程建立，天然满足「绝不让两个 Registry 同时对同一批节点下发」。

## 验证

```bash
# 主服务健康 + 模型列表（控制面与数据服务同端口）
curl http://localhost:8001/v1/models
curl http://localhost:8001/mcp/health
```

主服务有响应即说明 PG/Redis 连通、主链路就绪；控制面（WS `/ws/node`）随之可用。
