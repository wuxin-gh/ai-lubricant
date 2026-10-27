# 管理节点（management node）改造方案

> 目的：把"管理节点"作为节点拓扑层级的地位去掉，所有节点直连 node_server；其唯一实质能力（在远程 host 上 launch execution 节点）收敛为「运行时」页的"增加节点"入口（自助安装 + 平台代拉两种形态，对齐 Multica）。只出方案，不改代码。

## 0. 结论先行

1. **management node 的唯一实质用途 = 远程 launch 编排器**：在它所在 host 上 `docker / docker-compose / standalone exec` 拉起 execution 二进制。它**自己不跑会话、不在数据路径**（`ActiveSessionIDs()` / `ActiveToolRuns()` 都返 nil）。
2. **node_server 永远无法"直接接管" launch**——它不在目标 host 上，不能替别人起进程/容器。所以"扁平化"的正确含义不是 server 接管 launch，而是 **launch 不再是 management 节点的职责**，改为：① 人/脚本自助安装（贴命令，对齐 Multica daemon start）；② 平台代拉容器化云节点（对齐 Multica cloud runtime）。
3. **代码已有种子**：`NODE_ROLE_PASSIVE_MANAGEMENT`（`node_server/service.py:467 _is_passive_manager`）= 纯归属容器、不拨入、不 launch。这就是扁平化的雏形——把所有节点视作直连 execution + group 归属即可。
4. management role **随协议重构一起退役**，不切 WS。

## 1. 现状逐帧职责（带代码坐标）

| 帧/能力 | 处理方 | 文件:函数 | node_server 能否接管 |
|---|---|---|---|
| CreateExecutionNode | management launch | `nodes/management/launch.go:launchExecutionNode` / `launchExecutionNodeDocker` | ❌ 必须本地执行 |
| DeleteExecutionNode | management launch | `nodes/management/handler.go:HandleFrame` → launch registry | ❌ 同上 |
| Terminal | management terminal mgr | `nodes/management/handler.go`（terminals 字段） | ❌ 本地 shell |
| host 上报 / capabilities | common/agent（两 role 共用） | `nodes/common/agent/{client,sysinfo}.go` | 与 role 无关 |
| iOS 设备帧 | ios_host role（独立） | `nodes/ios*` | 与 management 无关 |
| 会话帧（task/tool） | execution role | `nodes/execution` | 与 management 无关 |

server 侧下发 launch 的入口：
- `node_server/service.py:_dispatch_create_execution_node`（1591 行）/ `_dispatch_delete_execution_node`（1564 行）——向**在线且 approved 且非 passive** 的 manager 发 `NodeDownstreamFrame.create_execution_node`。
- `_is_passive_manager`（service.py:467）：`role == NODE_ROLE_PASSIVE_MANAGEMENT` 或 `management 且无 secret` = 纯归属容器，跳过 dispatch。
- 已有**自助安装命令生成**：`node_server/service.py:475 _install_command` —— `AGENT_COMPOSE_NODE_ID=… AGENT_COMPOSE_NODE_SECRET=… bash <(curl -fsSL install.sh)`。这就是 Multica "Add a computer, paste two commands" 的等价物，已存在。

创建路由：
- `user_platform/routes_nodes.py:1028 team_create_management_node` / `:1057 team_create_execution_node` → `nodes_service.create_group_management_node`（nodes_service.py:2471）/ `create_group_execution_node`（:2404）。
- 关键约束：`create_group_execution_node` 要求 group 已绑 manager（`_group_manager_node_ids` 为空就抛 `no_manage_rights`）——**这就是"扁平化"要拆掉的前置**。

role 常量：`node_server/service.py:36-38` —— `NODE_ROLE_EXECUTION / NODE_ROLE_MANAGEMENT / NODE_ROLE_PASSIVE_MANAGEMENT`。

## 2. 扁平化方案（两条路径，并存）

### 路径 A：自助安装为主（对齐 Multica daemon）
- 「运行时」页"增加节点"→ 生成 `NODE_ID/SECRET` + install 命令（复用 `_install_command`），用户粘到目标机。
- 目标机装好 execution 二进制后直连 node_server，**不经过任何 management**。
- 拆掉 `create_group_execution_node` 的 manager 绑定前置；`onboard_node(role="execution")` 直接发命令。
- 落地：分组归属改由 group 自身承载（或 `PASSIVE_MANAGEMENT` 容器保留只读），不再要 manager 当 launcher。

### 路径 B：平台代拉（容器化云节点，对齐 Multica cloud runtime）
关键决策是"谁来当拉容器的宿主"——三个子选项，可组合：
- **B2（推荐先做）：server 侧 docker launch driver**。把 `nodes/management/launch.go` 的 docker 启动逻辑抽成 node_server 内一个 driver（用 docker SDK / CLI over unix socket）。覆盖"单机云节点"——平台自己拉一个 execution 容器并注册。简单，但 execution 与 server 同机，故障域耦合。
- **B3（后置）：peer-launch**。让任意 execution 节点声明"我具备 docker 能力"（capability），server 把"再拉一个兄弟 execution 节点"的指令下发给它。覆盖分布式。信任边界：要校验声明的 docker 能力真实（探测帧）。
- **B1（不推荐）：server 自己当唯一宿主**。等于 B2 的退化，单点。

**推荐 B2 先行 + B3 后置**。management 的 launch.go 逻辑不浪费——抽出来变成 server 侧 driver（B2）和 peer-launch handler（B3）。

### 与 passive_management 的关系
`PASSIVE_MANAGEMENT` 正式化为"分组归属容器"的唯一语义。所有节点（execution）挂 group 下，group 不再需要 management 节点当 launcher：
- `create_group_management_node` 路由废弃（或转成"创建分组"语义）。
- `create_group_execution_node` 去掉 manager 前置。
- 存量 management 节点转 `PASSIVE_MANAGEMENT`（只读归属），不强制删除。

## 3. 「运行时」页"增加节点"入口设计

入口位置：`/runtimes`（运行时页，原 `/devices/nodes`）顶部"增加节点"按钮，弹框二选一：

- **① 自助安装（默认）**：
  - 显示 `NODE_ID/SECRET` + 一条 `bash <(curl -fsSL install.sh)` 命令（复用 `_install_command`）。
  - 二维码可选（手机/平板扫）。
  - 节点连上后自动出现在列表（已有注册流）。
  - 对齐 Multica：daemon 由 desktop/CLI 装，页面"Add a computer"显示两条命令粘到目标机终端。

- **② 平台代拉（云节点）**：
  - 表单：docker 镜像（默认 `ai-lubricant-node:local`）、资源规格（CPU/内存，对齐 `node_default_session_cpu/memory`）、出口代理（proxy_config_id）、节点名。
  - 点"创建"→ server 侧 launch driver（B2）拉容器→注册→出现在列表。
  - 对齐 Multica cloud runtime：UI 上按需拉起一个 runtime。

后端：复用 `nodes_service.onboard_node` + `save_node_bootstrap`；新增 `nodes_service.launch_cloud_node`（B2 driver 调用）。

## 4. 与节点协议重构（h2c→WS）的协同

- **management role 不切 WS**——它直接退役，没有需要迁移的客户端。
- **execution role（含 ios_host 如果走同一条 NodeConnect）切 WS**。
- 退役顺序：
  1. 先落扁平化（路径 A 自助安装 + 去 manager 前置）。
  2. 存量 management 节点转 `PASSIVE_MANAGEMENT`（只读）。
  3. 协议切换时 management 不参与——`nodes/management` 整个 Go 包随协议切换一并退役（launch 逻辑已抽走）。

## 5. 风险 / 工作量 / 分期

### 风险
| # | 风险 | 级 | 缓解 |
|---|---|---|---|
| 1 | 存量 group 依赖 manager 绑定才能建 execution | 中 | 拆前置前，把"分组归属"语义迁到 group 自身或 PASSIVE_MANAGEMENT；存量 group 一次性补归属 |
| 2 | 平台代拉 docker driver：出口代理/资源限额/清理 | 中 | driver 复用现有 `node_default_session_*` 限额；容器生命周期挂节点 delete 审计 |
| 3 | peer-launch（B3）信任边界：execution 声明 docker 能力不真实 | 中 | 探测帧校验 + 仅对 approved 节点开放 peer-launch 权限 |
| 4 | management 退役影响存量节点拓扑展示 | 低 | 前端 nodes-page 把 management 节点显示为"归属容器（只读）"；不强制删 |

### 工作量
- 路径 A（自助安装为主 + 去 manager 前置）：2-3d
- 路径 B2（server 侧 docker driver）：4-6d
- 路径 B3（peer-launch）：5-8d（可后置）
- management role 退役 + 文档：2d
- **合计 8-13d**（不含 B3 则 8-11d）

### 分期
- **P0**：自助安装入口 + 去 manager 前置（立刻扁平化，存量 management 转 passive）。
- **P1**：server 侧 docker launch driver（云节点形态落地）。
- **P2**：peer-launch（分布式云节点）。
- **P3**：management role 彻底退役（随协议 WS 切换一并删 `nodes/management` 包）。

---
*产出：docs/management-node-plan.md。基于本轮代码探查（nodes/management/*.go、node_server/service.py、user_platform/{routes_nodes,nodes_service}.py）。只读调研，未改代码、未提交。*
