# D10 页面重构三区域 IA

> 域：废六模式 → 三区域二级菜单 + Multica 交互。
> 依赖：D5（会话合并）/ D14（自动化）；Q7（顺序）。

## 1. 现状坐标

- 现六模式 IA：`user-frontend/src/config/modes.ts`（`ModeId` llm/devices/networking/coding/agent/testing/kb/resources/ops/workflow）+ `ModeSwitcher` + `ConsoleNav` + 8 个按模式 gating 的 nav 组件（`user-sidebar.tsx`）。
- 面包屑第一段 = 模式名；`ModeDef.items` 驱动导航项。
- 任务/Squad 临时入口：`work-task-squad-nav.tsx`（重构后删）。

## 2. 目标

**废模式** → 三区域二级菜单 + 右下角统计/设置。

## 3. 改动清单

### 侧栏结构（逐字按用户口径）
- **区域1 我相关**：我的任务（/my/tasks）、聊天/会话（/chats）、收件箱（/inbox）。
- **区域2 工作**：任务（/tasks）、版本（/versions → 版本需求收纳 测试/知识库/编程）、自动化（/automations → 定时任务 + 图工作流；添加时画布式"类似工作流"）。
- **区域3 AI团队**：智能体（/agents）、小队（/squads）、资源（/resources，缩二级）、设备（/devices，缩二级）、运行时（/runtimes，原执行节点）。
- **右下角**：统计（/stats → 项目统计 + 消费统计两 tab）、设置（/settings → 网络代理 / 运维 / 平台配置三组）。

### 交互（对齐 Multica）
- agent 会话与编程会话合并 `/chats`（D5 承接）。
- 任务五视图：list / board / table / gantt / swimlane。
- Side preview：点卡片右侧滑出面板，J/K 切上下条、H/L 切列、Esc 关。
- 详情右栏：执行日志（transcript/stop/retry）+ Deliverables（版本化）+ Relations。
- Create with agent + Agent 三步创建向导。

### 迁移
- 废 `modes.ts` / `ModeSwitcher` / 模式面包屑。
- 旧路径**全量 Navigate 重定向**（/agent-mode/*→/chats*、/coding/task/:id→/chats/:id、/workflow→/automations/flows、/ops/notifications→/inbox、/devices/nodes→/runtimes、/llm/*、/testing/*→/versions、/kb/*→versions 知识库入口）。
- 8 个 nav 组件换"**当前上下文 provider**"（替代模式判定）。
- 临时入口 `work-task-squad-nav.tsx` 删。

## 4. 风险

| # | 风险 | 级 | 对策 |
|---|---|---|---|
| R11 | 8 个按模式 gating 的 nav 组件重构面大 | 中 | 逐组件迁移表；换"当前上下文 provider" |
| R14 | 页面与后端并行互相等 | 中 | **静态壳先行**（不依赖后端的部分先做） |
| — | /versions 聚合需 kb/编程域补 version_id | 中 | 只读投影，不改数据归属（D8） |

## 5. 验收

- 侧栏三区域 + 右下角统计/设置；旧路径 /agent-mode/*、/coding/task/:id 等均**重定向不 404**。
- 任务 board 拖拽改状态；Side preview J/K 切条。

## 6. 分期与工作量

侧栏结构 + chats 合并 + 任务 list/board（4-6d）→ Side preview + 详情右栏 + 三步向导（5-7d）→ table/swimlane/Deliverables/Relations/Create-with-agent（5-7d）→ Gantt/Agent Builder/移动端（后置）≈ **14-20 人天**。