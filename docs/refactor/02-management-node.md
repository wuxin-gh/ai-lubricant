# D2 管理节点退役 + 运行时「增加节点」

> 域：management node 退役 + 扁平化 + 运行时页"增加节点"。
> 依赖：D1（协议）；Q3（退役路径）拍板。

## 1. 现状坐标

- `nodes/management/{main,handler,launch}.go`：management 拨 server，持 `NodeService.NodeConnect` 长流；server 推 `CreateExecutionNode` / `DeleteExecutionNode`，它在 host 上 **docker / docker-compose / standalone exec** 拉起 execution 节点。
- `nodes/management/handler.go:64-68`：`ActiveSessionIDs()` / `ActiveToolRuns()` 都返 nil → **自己不跑会话、不在数据路径**。
- **关键约束**：`node_server` 不在目标 host 上，**无法直接接管 launch**。
- 已有种子：`NODE_ROLE_PASSIVE_MANAGEMENT`（`node_server/service.py:467`，纯归属容器/不拨入/不 launch）；自助安装命令生成（`service.py:475 _install_command`）。
- 拆除前置：`user_platform/nodes_service.py:2404 create_group_execution_node` 现要求 group 必须绑 manager，要解耦。

## 2. 目标

扁平化——所有节点**直连节点服务**，不再归入管理节点下；「运行时」页新增"增加节点"入口（对齐 Multica）。

## 3. 改动清单

### 路径 A：自助安装（对齐 Multica daemon "Add a computer"）
1. 「运行时」页点"增加节点" → 显示两条命令（复用现有 install.sh + `_install_command`）。
2. 用户在目标机粘贴 → 节点自行安装 + 拨入 + 注册 → 出现在运行时列表。

### 路径 B2：平台代拉（云节点，对齐 Multica cloud runtime）
3. 把 `nodes/management/launch.go` 的 docker launch 逻辑抽成 `node_server` 内 driver。
4. 「运行时」页选"云节点" → 指定镜像/资源配置 → server 侧 driver 拉起容器 → 拨入注册。

### 退役
5. 解耦 `nodes_service.py:2404` 的 manager 强绑（group 不再必需 manager）。
6. `nodes/management` **不切 WS、直接退役**（Go 包随 D1 协议切换一并删）。
7. 前端「运行时」页：增加节点向导（两形态选择）。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| launch 能力过渡期空缺 | 中 | 路径 A 覆盖本地、B2 覆盖远程，两者并存对冲 |
| group 语义迁移导致存量节点归属乱 | 中 | passive_management 作为过渡容器；迁移脚本逐 group 重挂 |
| 云 driver 的容器安全边界 | 中 | 沿用现有节点镜像 + 资源限制 |

## 5. 验收

- **自助安装**：页面点"增加节点" → 复制命令 → 目标机粘贴 → 节点出现在运行时列表 → 连接成功 → 可派任务。
- **云 driver**：选 docker 能力在线节点 → 下发 launch → 容器拉起 → 注册 → 直连。

## 6. 分期与工作量

P0 自助安装 + 去 manager 前置（3-4d）→ P1 云节点 driver（3-4d）→ P2 peer-launch（后置）→ P3 management Go 包删（1-2d）≈ **8-13 人天**（不含 peer-launch 则 8-11）。